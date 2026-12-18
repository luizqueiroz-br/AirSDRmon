"""Offline Mode-S ICAO country, airline, general aviation, and military identification."""

from __future__ import annotations

from typing import Any

# Official ICAO 24-bit hex address allocations (start_int, end_int, country_pt)
ICAO_RANGES: list[tuple[int, int, str]] = [
    (0xE40000, 0xE49FFF, "Brasil"),
    (0xE00000, 0xE3FFFF, "Argentina"),
    (0xE80000, 0xE80FFF, "Chile"),
    (0xE90000, 0xE90FFF, "Uruguai"),
    (0xE88000, 0xE88FFF, "Paraguai"),
    (0xE94000, 0xE94FFF, "Bolívia"),
    (0xE84000, 0xE84FFF, "Equador"),
    (0xE8C000, 0xE8CFFF, "Peru"),
    (0x0AC000, 0x0ACFFF, "Colômbia"),
    (0x0D8000, 0x0DFFFF, "Venezuela"),
    (0x0D0000, 0x0D7FFF, "México"),
    (0x0C2000, 0x0C2FFF, "Panamá"),
    (0xA00000, 0xAFFFFF, "EUA"),
    (0xC00000, 0xC3FFFF, "Canadá"),
    (0x490000, 0x497FFF, "Portugal"),
    (0x340000, 0x37FFFF, "Espanha"),
    (0x380000, 0x3BFFFF, "França"),
    (0x3C0000, 0x3FFFFF, "Alemanha"),
    (0x300000, 0x33FFFF, "Itália"),
    (0x400000, 0x43FFFF, "Reino Unido"),
    (0x480000, 0x487FFF, "Países Baixos"),
    (0x4B0000, 0x4B7FFF, "Suíça"),
    (0x440000, 0x447FFF, "Áustria"),
    (0x448000, 0x44FFFF, "Bélgica"),
    (0x008000, 0x00FFFF, "África do Sul"),
    (0x090000, 0x090FFF, "Angola"),
    (0x896000, 0x896FFF, "Emirados Árabes"),
    (0x06A000, 0x06A3FF, "Catar"),
    (0x4BA000, 0x4BAFFF, "Turquia"),
    (0x780000, 0x7BFFFF, "China"),
    (0x840000, 0x87FFFF, "Japão"),
    (0x7C0000, 0x7FFFFF, "Austrália"),
]

# Common 3-letter ICAO airline callsign prefixes operating in Brazil / South America
AIRLINES: dict[str, str] = {
    "GLO": "GOL Linhas Aéreas",
    "AZU": "Azul Linhas Aéreas",
    "TAM": "LATAM Brasil",
    "LAN": "LATAM Airlines",
    "LPE": "LATAM Perú",
    "LCO": "LATAM Cargo",
    "LTG": "LATAM Cargo Brasil",
    "PTB": "Voepass",
    "SID": "Sideral Cargo",
    "TTL": "Total Linhas Aéreas",
    "MWM": "Modern Logistics",
    "OMI": "Omni Táxi Aéreo",
    "ABJ": "Abaeté Aviação",
    "NHG": "NHT / Passaredo",
    "FAB": "Força Aérea Brasileira",
    "BRS": "Força Aérea Brasileira (GOV)",
    "ARG": "Aerolíneas Argentinas",
    "FBZ": "Flybondi",
    "JAT": "JetSMART",
    "JES": "JetSMART Argentina",
    "SKU": "Sky Airline",
    "SKX": "Sky Airline Perú",
    "AVA": "Avianca",
    "CMP": "Copa Airlines",
    "BOA": "Boliviana de Aviación",
    "TAP": "TAP Air Portugal",
    "AFR": "Air France",
    "KLM": "KLM",
    "BAW": "British Airways",
    "DLH": "Lufthansa",
    "IBE": "Iberia",
    "AEA": "Air Europa",
    "SWR": "SWISS",
    "ITY": "ITA Airways",
    "AAL": "American Airlines",
    "UAL": "United Airlines",
    "DAL": "Delta Air Lines",
    "ACA": "Air Canada",
    "AMX": "Aeroméxico",
    "UAE": "Emirates",
    "QTR": "Qatar Airways",
    "THY": "Turkish Airlines",
    "ETH": "Ethiopian Airlines",
    "SAA": "South African Airways",
    "DTA": "TAAG Angola",
    "UPS": "UPS Airlines",
    "FDX": "FedEx Express",
    "GTI": "Atlas Air",
    "RCH": "US Air Force",
    "CNV": "US Navy",
    "NAF": "Netherlands Air Force",
}

BRAZIL_GA_PREFIXES = ("PT", "PR", "PP", "PS", "PU")
MILITARY_CALLSIGN_PREFIXES = ("FAB", "BRS", "FORCA", "MAR", "RCH", "CNV", "NAF")


def lookup_country(icao: str | None) -> str:
    if not icao or len(icao.strip()) != 6:
        return "Desconhecido"
    try:
        val = int(icao.strip(), 16)
    except ValueError:
        return "Desconhecido"
    for start, end, name in ICAO_RANGES:
        if start <= val <= end:
            return name
    return "Outro"


def lookup_aircraft_info(icao: str | None, callsign: str | None) -> dict[str, Any]:
    """Return offline enrichment {country, airline, is_military} for an aircraft."""
    clean_icao = (icao or "").strip().upper()
    clean_cs = (callsign or "").strip().upper()
    country = lookup_country(clean_icao)
    airline = ""
    is_military = False

    # FAB / Brazilian military ICAO block (E40000 - E403FF)
    try:
        val = int(clean_icao, 16)
        if 0xE40000 <= val <= 0xE403FF:
            is_military = True
            airline = "Força Aérea Brasileira"
    except ValueError:
        pass

    if clean_cs:
        prefix3 = clean_cs[:3]
        if prefix3 in AIRLINES:
            airline = AIRLINES[prefix3]
        elif clean_cs[:2] in BRAZIL_GA_PREFIXES and (len(clean_cs) == 5 or "-" in clean_cs):
            airline = "Aviação Geral (BR)"

        if any(clean_cs.startswith(p) for p in MILITARY_CALLSIGN_PREFIXES):
            is_military = True

    return {
        "country": country,
        "airline": airline,
        "is_military": is_military,
    }
