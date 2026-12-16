"""Coordinateur : connexion périodique au bracelet et calcul des valeurs."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUTH_KEY,
    CONF_CONNECT_SYNC,
    CONF_SCAN_INTERVAL,
    CONF_SET_TIME,
    DEFAULT_CONNECT_SYNC,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SET_TIME,
    DOMAIN,
    FIRST_SYNC_DEPTH,
    HISTORY_KEEP,
    LIVE_HR_MAX_AGE,
    LIVE_HR_REFRESH,
    SAVE_DELAY,
    STORAGE_VERSION,
)
from .protocol.advert import parse_advertised_heart_rate
from .protocol.client import MiBandAuthError, MiBandClient, MiBandError, parse_auth_key
from .protocol.parsers import (
    ActivitySample,
    HeartRateStats,
    SleepSummary,
    heart_rate_stats,
    last_sleep_session,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 30
SYNC_TIMEOUT = 180
# Une seule tentative de connexion par synchro : des essais rapprochés à travers un proxy ESPHome arrivent
# pendant que le proxy termine le précédent (« gatt_connect wrong state »), et le proxy coupe alors sa liaison
# avec Home Assistant. La synchro suivante prend le relais.
CONNECT_ATTEMPTS = 1
# Après des échecs, la synchro suivante est espacée : 1, 2, 4 puis 6 fois l'intervalle choisi (60 min au plus)
BACKOFF_FACTORS = (1, 2, 4, 6)
MAX_BACKOFF = timedelta(minutes=60)
# Bracelet pas vu depuis ce délai par un adaptateur ou un proxy : pas de tentative de connexion
SEEN_RECENTLY = 600  # secondes


@dataclass
class MiBandData:
    """Valeurs exposées aux entités."""

    last_sync: datetime | None = None
    firmware: str | None = None
    battery: int | None = None
    charging: bool | None = None
    steps: int | None = None
    distance_m: int | None = None
    calories_kcal: int | None = None
    heart_rate: HeartRateStats | None = None
    sleep: SleepSummary | None = None
    asleep: bool | None = None
    worn: bool | None = None
    # fréquence cardiaque du moment, lue dans les annonces Bluetooth (sans connexion)
    live_heart_rate: int | None = None
    live_heart_rate_time: datetime | None = None

    def current_heart_rate(self) -> tuple[int | None, datetime | None, str | None]:
        """Fréquence cardiaque la plus récente : annonce Bluetooth récente, sinon dernière mesure de la synchro."""
        live_time = self.live_heart_rate_time
        if self.live_heart_rate is not None and live_time and dt_util.utcnow() - live_time < LIVE_HR_MAX_AGE:
            return self.live_heart_rate, live_time, "advertisement"
        if self.heart_rate is not None and self.heart_rate.last is not None:
            return self.heart_rate.last, self.heart_rate.last_time, "sync"
        return None, None, None


class MiBandCoordinator(DataUpdateCoordinator[MiBandData]):
    """Écoute les annonces du bracelet (fréquence cardiaque) et, si l'option est active, s'y connecte
    à intervalle régulier puis se déconnecte (pas, sommeil, batterie…)."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        minutes = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        connect = entry.options.get(CONF_CONNECT_SYNC, DEFAULT_CONNECT_SYNC)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.data[CONF_ADDRESS]}",
            # sans synchro par connexion : pas de mise à jour planifiée, seules les annonces arrivent
            update_interval=timedelta(minutes=minutes) if connect else None,
        )
        self._connect: bool = connect
        self._force = False
        self.address: str = entry.data[CONF_ADDRESS]
        # Ajouté « annonces seulement » : pas de clé, donc jamais de connexion au bracelet
        key = entry.data.get(CONF_AUTH_KEY) or ""
        self._auth_key: bytes | None = parse_auth_key(key) if key else None
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._samples: dict[int, ActivitySample] = {}
        self._last_sample_ts: int | None = None
        self._lock = asyncio.Lock()
        self._state = MiBandData()
        self._failures = 0
        self._next_attempt: datetime | None = None

    @property
    def samples(self) -> dict[int, ActivitySample]:
        return self._samples

    @property
    def connect_enabled(self) -> bool:
        """Synchro par connexion possible : option active et clé connue."""
        return self._connect and self._auth_key is not None

    # ------------------------------------------------------ annonces Bluetooth

    @callback
    def async_start_passive(self) -> CALLBACK_TYPE:
        """Écoute les annonces du bracelet, sans connexion ; renvoie de quoi arrêter l'écoute."""
        return bluetooth.async_register_callback(
            self.hass,
            self._async_advertisement,
            BluetoothCallbackMatcher(address=self.address, connectable=False),
            BluetoothScanningMode.PASSIVE,
        )

    @callback
    def _async_advertisement(self, info: BluetoothServiceInfoBleak, change: BluetoothChange) -> None:
        """Annonce reçue : fréquence cardiaque du moment, si le bracelet la donne."""
        bpm = parse_advertised_heart_rate(info.manufacturer_data)
        if bpm is None:
            return
        state = self._state
        now = dt_util.utcnow()
        last = state.live_heart_rate_time
        # Plusieurs annonces par seconde, souvent identiques : on n'écrit qu'un changement, ou une fois par minute
        if bpm == state.live_heart_rate and last is not None and now - last < LIVE_HR_REFRESH:
            return
        state.live_heart_rate = bpm
        state.live_heart_rate_time = now
        # Pas async_set_updated_data : il repousserait sans fin la synchro par connexion planifiée
        self.data = state
        self.async_update_listeners()

    # ---------------------------------------------------------------- persistance

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        for values in stored.get("samples", []):
            try:
                sample = ActivitySample.from_list(values)
            except TypeError:
                continue
            self._samples[sample.timestamp] = sample
        self._last_sample_ts = stored.get("last_sample_ts")
        state = stored.get("state", {})
        self._state = MiBandData(
            last_sync=dt_util.parse_datetime(state["last_sync"]) if state.get("last_sync") else None,
            firmware=state.get("firmware"),
            battery=state.get("battery"),
            charging=state.get("charging"),
            steps=state.get("steps"),
            distance_m=state.get("distance_m"),
            calories_kcal=state.get("calories_kcal"),
        )
        if self._state.last_sync is not None:
            self._compute(self._state)
            self.async_set_updated_data(self._state)

    def _data_to_store(self) -> dict[str, Any]:
        state = self._state
        return {
            "last_sample_ts": self._last_sample_ts,
            "samples": [s.as_list() for s in sorted(self._samples.values(), key=lambda s: s.timestamp)],
            "state": {
                "last_sync": state.last_sync.isoformat() if state.last_sync else None,
                "firmware": state.firmware,
                "battery": state.battery,
                "charging": state.charging,
                "steps": state.steps,
                "distance_m": state.distance_m,
                "calories_kcal": state.calories_kcal,
            },
        }

    # ------------------------------------------------------------------ synchro

    async def _async_update_data(self) -> MiBandData:
        # Synchro par connexion désactivée : rien à faire, sauf demande à la main (bouton)
        if not self._connect and not self._force:
            return self._state
        if self._auth_key is None:
            if self._connect:
                # synchro par connexion activée sans clé : Home Assistant propose de la saisir
                raise ConfigEntryAuthFailed("Clé d'authentification nécessaire pour se connecter au bracelet")
            raise UpdateFailed("Bracelet ajouté sans clé : seule la fréquence cardiaque des annonces est lue")
        # Échecs récents : attendre le moment prévu avant de solliciter de nouveau le proxy
        if self._next_attempt is not None and dt_util.utcnow() < self._next_attempt:
            raise UpdateFailed(
                f"Synchronisation en attente après {self._failures} échec(s), prochaine tentative à "
                f"{dt_util.as_local(self._next_attempt):%H:%M}"
            )

        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            self._record_failure()
            raise UpdateFailed(
                f"Bracelet {self.address} hors de portée de tout adaptateur ou proxy Bluetooth actif"
            )
        info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
        if info is not None and time.monotonic() - info.time > SEEN_RECENTLY:
            self._record_failure()
            raise UpdateFailed(
                f"Bracelet {self.address} pas vu depuis {int((time.monotonic() - info.time) // 60)} min "
                "par un adaptateur ou un proxy Bluetooth : pas de tentative de connexion"
            )

        async with self._lock:
            try:
                async with asyncio.timeout(SYNC_TIMEOUT):
                    await self._sync(ble_device)
            except MiBandAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except (MiBandError, BleakError, TimeoutError) as err:
                self._record_failure()
                raise UpdateFailed(f"Synchronisation impossible : {err}") from err

        self._failures = 0
        self._next_attempt = None
        self._store.async_delay_save(self._data_to_store, SAVE_DELAY)
        return self._state

    async def async_sync_now(self) -> None:
        """Synchro demandée à la main (bouton) : sans attendre la fin de l'espacement après un échec."""
        self._next_attempt = None
        self._force = True
        try:
            await self.async_refresh()
        finally:
            self._force = False

    def _record_failure(self) -> None:
        """Échec : la prochaine tentative est repoussée de plus en plus (jusqu'à MAX_BACKOFF)."""
        self._failures += 1
        factor = BACKOFF_FACTORS[min(self._failures, len(BACKOFF_FACTORS)) - 1]
        delay = min((self.update_interval or timedelta(minutes=10)) * factor, MAX_BACKOFF)
        # moins une minute : la synchro planifiée qui tombe juste après l'échéance n'est pas sautée
        self._next_attempt = dt_util.utcnow() + delay - timedelta(minutes=1)

    async def _sync(self, ble_device: Any) -> None:
        client = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            self.address,
            max_attempts=CONNECT_ATTEMPTS,
            timeout=CONNECT_TIMEOUT,
        )
        try:
            band = MiBandClient(client, self._auth_key)
            await band.connect()
            state = self._state

            if state.firmware is None:
                state.firmware = await band.get_firmware()
            self._update_device_firmware(state.firmware)

            now = dt_util.now()
            if self.config_entry.options.get(CONF_SET_TIME, DEFAULT_SET_TIME):
                try:
                    await band.set_time(now)
                except (BleakError, MiBandError) as err:
                    _LOGGER.debug("Mise à l'heure impossible : %s", err)

            battery = await band.get_battery()
            if battery is not None:
                state.battery = battery.level
                state.charging = battery.charging

            steps = await band.get_steps()
            if steps is not None:
                state.steps = steps.steps
                state.distance_m = steps.distance_m
                state.calories_kcal = steps.calories_kcal

            since = now - FIRST_SYNC_DEPTH
            if self._last_sample_ts is not None:
                since = max(since, dt_util.as_local(dt_util.utc_from_timestamp(self._last_sample_ts + 60)))
            if since < now - timedelta(minutes=1):
                samples = await band.fetch_activity(since, now)
                self._merge(samples)
                _LOGGER.debug("%s minutes d'historique récupérées", len(samples))

            state.last_sync = dt_util.utcnow()
            self._compute(state)
        finally:
            try:
                await client.disconnect()
            except BleakError:
                pass

    def _update_device_firmware(self, firmware: str | None) -> None:
        if firmware:
            dr.async_get(self.hass).async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, self.address)},
                sw_version=firmware,
            )

    def _merge(self, samples: list[ActivitySample]) -> None:
        for sample in samples:
            self._samples[sample.timestamp] = sample
        if samples:
            last = max(s.timestamp for s in samples)
            self._last_sample_ts = max(self._last_sample_ts or 0, last)
        cutoff = int((dt_util.utcnow() - HISTORY_KEEP).timestamp())
        for ts in [ts for ts in self._samples if ts < cutoff]:
            del self._samples[ts]

    def _compute(self, state: MiBandData) -> None:
        samples = list(self._samples.values())
        midnight = dt_util.start_of_local_day()
        state.heart_rate = heart_rate_stats(samples, int(midnight.timestamp()))
        state.sleep = last_sleep_session(samples)
        if samples:
            latest = max(samples, key=lambda s: s.timestamp)
            fresh = (dt_util.utcnow().timestamp() - latest.timestamp) < 20 * 60
            state.asleep = latest.is_sleep if fresh else None
            state.worn = latest.is_worn if fresh else None
        else:
            state.asleep = None
            state.worn = None
