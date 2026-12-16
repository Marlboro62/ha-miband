"""Annonces Bluetooth du bracelet : fréquence cardiaque lue sans connexion.

Bracelet « visible » (réglage du bracelet), il ajoute à ses annonces Bluetooth un bloc de données fabricant
Huami (identifiant 0x0157). Le 4e octet y donne la fréquence cardiaque du moment, en bpm :

    02 02 01 4a ff ff … ff 02 c6 07 8e 3d fc 0d
             ^^ 74 bpm                ^^^^^^^^^^^^^^^^^ adresse du bracelet

Les proxys Bluetooth ne font qu'écouter : le bracelet reste connecté au téléphone (Gadgetbridge, Zepp Life).
0x00 et 0xFF veulent dire « pas de mesure » (bracelet non porté, mesure en cours).
"""

from __future__ import annotations

HUAMI_COMPANY_ID = 0x0157
HEART_RATE_INDEX = 3
# Bornes de vraisemblance : hors de ces bornes, l'octet n'est pas une fréquence cardiaque
MIN_BPM = 25
MAX_BPM = 230


def parse_advertised_heart_rate(manufacturer_data: dict[int, bytes]) -> int | None:
    """Fréquence cardiaque annoncée par le bracelet, ou None si l'annonce n'en donne pas."""
    data = manufacturer_data.get(HUAMI_COMPANY_ID)
    if not data or len(data) <= HEART_RATE_INDEX:
        return None
    bpm = data[HEART_RATE_INDEX]
    return bpm if MIN_BPM <= bpm <= MAX_BPM else None
