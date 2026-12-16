"""Fréquence cardiaque lue dans les annonces Bluetooth (sans connexion)."""

from __future__ import annotations

from protocol.advert import HUAMI_COMPANY_ID, parse_advertised_heart_rate

# Annonces réelles d'un Xiaomi Smart Band 7 vues par un proxy ESPHome
BAND_74 = bytes.fromhex("0202014a" + "ff" * 13 + "02c6078e3dfc0d")
BAND_77 = bytes.fromhex("0202014d" + "ff" * 13 + "02c6078e3dfc0d")


def test_heart_rate_from_advertisement() -> None:
    assert parse_advertised_heart_rate({HUAMI_COMPANY_ID: BAND_74}) == 74
    assert parse_advertised_heart_rate({HUAMI_COMPANY_ID: BAND_77}) == 77


def test_no_measure() -> None:
    for value in (0x00, 0xFF):
        data = bytearray(BAND_74)
        data[3] = value
        assert parse_advertised_heart_rate({HUAMI_COMPANY_ID: bytes(data)}) is None


def test_other_or_short_data() -> None:
    assert parse_advertised_heart_rate({}) is None
    assert parse_advertised_heart_rate({0x0065: BAND_74}) is None
    assert parse_advertised_heart_rate({HUAMI_COMPANY_ID: b"\x02\x02\x01"}) is None
