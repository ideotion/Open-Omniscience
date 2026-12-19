"""UCDP's country codes (Gleditsch and Ward's list of independent states) to ISO 3166-1 alpha-2 (row 1149, S08-01 S1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

UCDP names the country of each event by its Gleditsch-Ward number (``country_id``), the code UCDP's own codebook uses. The
rest of this app names countries by ISO alpha-2, so the dossier can only join an event to a country through this table.

WHAT IT REFUSES TO GUESS. A state that no longer exists (the German Democratic Republic, South Yemen, the Republic of Vietnam,
Czechoslovakia) has no ISO code of today: it maps to nothing, and its events keep UCDP's own country name and code and join no
country rail. A successor that continues the same number in Gleditsch and Ward's list (260 Germany, 345 Serbia as the
continuation of Yugoslavia, 365 Russia, 678 Yemen, 816 Vietnam) maps to today's state, as UCDP codes it. A code this table
does not know maps to nothing and is counted, never matched by name.

A NUMBER THAT ONCE COVERED MORE THAN TODAY'S STATE. 365 is the Soviet Union until 26 December 1991, 345 is Yugoslavia until
27 April 1992 and 530 is Ethiopia with Eritrea until 24 May 1993: an event dated before those days happened in the larger
state (a 1990 event in Georgia carries 365), so it maps to nothing and is counted with the former states, never put on
Russia's, Serbia's or Ethiopia's rail. From those days on the number is today's state. Stated limit: 345 from 1992 to 2006 is
Serbia and Montenegro, and its events map to Serbia.
"""

from __future__ import annotations

#: Gleditsch-Ward state number -> ISO 3166-1 alpha-2, for the states that exist today.
GW_TO_ISO2: dict[int, str] = {
    2: "US", 20: "CA", 31: "BS", 40: "CU", 41: "HT", 42: "DO", 51: "JM", 52: "TT", 53: "BB", 54: "DM", 55: "GD", 56: "LC",
    57: "VC", 58: "AG", 60: "KN", 70: "MX", 80: "BZ", 90: "GT", 91: "HN", 92: "SV", 93: "NI", 94: "CR", 95: "PA", 100: "CO",
    101: "VE", 110: "GY", 115: "SR", 130: "EC", 135: "PE", 140: "BR", 145: "BO", 150: "PY", 155: "CL", 160: "AR", 165: "UY",
    200: "GB", 205: "IE", 210: "NL", 211: "BE", 212: "LU", 220: "FR", 221: "MC", 223: "LI", 225: "CH", 230: "ES", 232: "AD",
    235: "PT", 255: "DE", 260: "DE", 290: "PL", 305: "AT", 310: "HU", 316: "CZ", 317: "SK", 325: "IT", 331: "SM",
    338: "MT", 339: "AL", 340: "RS",
    341: "ME", 343: "MK", 344: "HR", 345: "RS", 346: "BA", 347: "XK", 349: "SI", 350: "GR", 352: "CY", 355: "BG", 359: "MD",
    360: "RO", 365: "RU", 366: "EE", 367: "LV", 368: "LT", 369: "UA", 370: "BY", 371: "AM", 372: "GE", 373: "AZ", 375: "FI",
    380: "SE", 385: "NO", 390: "DK", 395: "IS", 402: "CV", 403: "ST", 404: "GW", 411: "GQ", 420: "GM", 432: "ML", 433: "SN",
    434: "BJ", 435: "MR", 436: "NE", 437: "CI", 438: "GN", 439: "BF", 450: "LR", 451: "SL", 452: "GH", 461: "TG", 471: "CM",
    475: "NG", 481: "GA", 482: "CF", 483: "TD", 484: "CG", 490: "CD", 500: "UG", 501: "KE", 510: "TZ", 516: "BI", 517: "RW",
    520: "SO", 522: "DJ", 530: "ET", 531: "ER", 540: "AO", 541: "MZ", 551: "ZM", 552: "ZW", 553: "MW", 560: "ZA", 565: "NA",
    570: "LS", 571: "BW", 572: "SZ", 580: "MG", 581: "KM", 590: "MU", 591: "SC", 600: "MA", 615: "DZ", 616: "TN", 620: "LY",
    625: "SD", 626: "SS", 630: "IR", 640: "TR", 645: "IQ", 651: "EG", 652: "SY", 660: "LB", 663: "JO", 666: "IL", 670: "SA",
    678: "YE", 690: "KW", 692: "BH", 694: "QA", 696: "AE", 698: "OM", 700: "AF", 701: "TM", 702: "TJ", 703: "KG", 704: "UZ",
    705: "KZ", 710: "CN", 712: "MN", 713: "TW", 731: "KP", 732: "KR", 740: "JP", 750: "IN", 760: "BT", 770: "PK", 771: "BD",
    775: "MM", 780: "LK", 781: "MV", 790: "NP", 800: "TH", 811: "KH", 812: "LA", 816: "VN", 820: "MY", 830: "SG", 835: "BN",
    840: "PH", 850: "ID", 860: "TL", 900: "AU", 910: "PG", 920: "NZ", 935: "VU", 940: "SB", 946: "KI", 947: "TV", 950: "FJ",
    955: "TO", 970: "NR", 983: "MH", 986: "PW", 987: "FM", 990: "WS",
}

#: States in the list that no longer exist: known, and deliberately mapped to nothing (counted apart from unknown codes).
FORMER_STATES: frozenset[int] = frozenset({265, 315, 680, 817})


#: The numbers that named a larger, former state until a date (ISO, exclusive): before it they map to nothing.
PREDECESSOR_UNTIL: dict[int, str] = {365: "1991-12-26", 345: "1992-04-27", 530: "1993-05-24"}


def iso2_for(gw: int | None, date_start: str | None = None) -> str | None:
    """The ISO alpha-2 code of today's state for a Gleditsch-Ward number on ``date_start``, or ``None`` (a former state, an
    event before the day its number became today's state, an event of such a number with no date, or an unknown code)."""
    if gw is None:
        return None
    until = PREDECESSOR_UNTIL.get(gw)
    if until is not None and (not date_start or date_start < until):
        return None
    return GW_TO_ISO2.get(gw)
