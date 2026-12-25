"""Row 1365: what reading a country will take, said before it starts: about how long, and how much disk.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

TWO PARTS, because the reader works that way. Most of a continent's file is other countries: it is gone through, and that time follows
the FILE. The country's own part is decoded, placed and stored, and that time and the disk follow the COUNTRY.

WHERE THE FIGURES COME FROM. The speeds and the disk were measured on the test computer (:data:`METHOD` says which), on real data. How
much of the planet's data each country holds is :data:`SHARE_PPM`, sampled from the planet file itself. Once this computer has read a
country, its own times correct the speeds. All of it is an estimate and is labelled so.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

#: When the shares below were sampled, and the file they were sampled from (registered in configs/external_artifacts.yml).
OSM_COUNTRY_SHARE_AS_OF = "2026-12"
PLANET_BYTES = 96_463_946_993

#: Bytes of a file gone through in a second by one reader (test computer: 6.3 GB of France and its neighbours, 2 readers).
SKIP_PER_READER = 3_100_000
#: Seconds for one byte of the country's own data (test computer, Luxembourg and Austria): to decode, place and store it, then to prepare
#: its search and its map; and the most disk it takes at any moment of the read, the work files included.
READ_SECONDS_PER_BYTE = 1.4e-6
INDEX_SECONDS_PER_BYTE = 1.7e-6
STORED_PER_BYTE = 8.0
#: What is left of each of the three when the country's buildings are left out (test computer, Luxembourg read both ways side by side).
WITHOUT_BUILDINGS = {"read": 0.9, "index": 0.65, "disk": 0.75}

METHOD = (
    "Estimated from reads on a test computer (4 processor cores, 15 GB of memory, solid-state disk) and from how much OpenStreetMap "
    "data each country holds, sampled from the planet file of December 2026. Corrected by this computer's own reads once there are some."
)

#: Parts per million of the planet file's node bytes that lie inside each country (its border from the shipped polygons), from 2,500 evenly
#: spread ranges of 6 MB of the planet of 2026-12-17. A small country rests on few of them: :data:`LEAST_OWN_BYTES` is its floor.
SHARE_PPM: dict[str, int] = {
    "ad": 21, "ae": 773, "af": 1703, "ag": 1, "ai": 1, "al": 711, "am": 620, "ao": 1191, "aq": 339, "ar": 5424, "as": 1,
    "at": 8496, "au": 10757, "aw": 44, "ax": 40, "az": 417, "ba": 2392, "bb": 20, "bd": 5715, "be": 6589, "bf": 1327, "bg": 1953, "bh": 21,
    "bi": 828, "bj": 668, "bm": 1, "bn": 18, "bo": 2473, "br": 25760, "bs": 8, "bt": 324, "bw": 1298, "by": 3754, "bz": 207, "ca": 71274,
    "cd": 5711, "cf": 2075, "cg": 344, "ch": 5594, "ci": 1045, "cl": 4740, "cm": 3516, "cn": 18260, "co": 4268, "cr": 379, "cu": 478,
    "cv": 62, "cw": 98, "cy": 269, "cz": 9355, "de": 43759, "dj": 67, "dk": 4035, "dm": 5, "do": 332, "dz": 3529, "ec": 1625, "ee": 1203,
    "eg": 1838, "eh": 6, "er": 633, "es": 15543, "et": 2609, "fi": 7581, "fj": 172, "fk": 130, "fm": 2, "fo": 24, "fr": 52266, "ga": 542,
    "gb": 20395, "gd": 34, "ge": 1134, "gg": 2, "gh": 1535, "gl": 294, "gm": 151, "gn": 2016, "gq": 28, "gr": 3033, "gs": 4, "gt": 1682,
    "gu": 22, "gw": 115, "gy": 126, "hk": 216, "hn": 982, "hr": 1677, "ht": 637, "hu": 2896, "id": 19504, "ie": 3531, "il": 656, "im": 39,
    "in": 21200, "iq": 1143, "ir": 2151, "is": 1118, "it": 25096, "je": 7, "jm": 509, "jo": 315, "jp": 28278, "ke": 5424, "kg": 1180,
    "kh": 402, "ki": 4, "km": 30, "kn": 1, "kp": 1386, "kr": 2936, "kw": 76, "ky": 1, "kz": 2487, "la": 823, "lb": 607, "lc": 20, "li": 10,
    "lk": 1490, "lr": 497, "ls": 2017, "lt": 2372, "lu": 386, "lv": 1838, "ly": 895, "ma": 2732, "md": 1761, "me": 305, "mg": 5673,
    "mk": 310, "ml": 2325, "mm": 3756, "mn": 949, "mp": 5, "mr": 321, "mt": 29, "mu": 81, "mw": 2407, "mx": 6267, "my": 2026, "mz": 3739,
    "na": 805, "nc": 90, "ne": 1523, "nf": 2, "ng": 10176, "ni": 836, "nl": 12962, "no": 16710, "np": 5488, "nr": 1, "nz": 5149, "om": 212,
    "pa": 407, "pe": 3838, "pf": 247, "pg": 706, "ph": 6475, "pk": 1828, "pl": 21910, "pm": 8, "pn": 4, "pr": 1000, "ps": 271, "pt": 4022,
    "pw": 2, "py": 2024, "qa": 155, "ro": 4312, "rs": 2369, "ru": 55495, "rw": 1004, "sa": 1240, "sb": 60, "sc": 2, "sd": 2556, "se": 12150,
    "sg": 167, "sh": 1, "si": 3760, "sk": 4068, "sl": 599, "sm": 26, "sn": 1340, "so": 2369, "sr": 226, "ss": 2390, "st": 12, "sv": 361,
    "sx": 14, "sy": 1172, "sz": 406, "td": 2130, "tf": 39, "tg": 908, "th": 3916, "tj": 669, "tl": 147, "tm": 243, "tn": 858, "to": 6,
    "tr": 8639, "tt": 98, "tw": 4722, "tz": 9933, "ua": 9429, "ug": 5667, "us": 152283, "uy": 561, "uz": 1363, "vc": 25, "ve": 1822,
    "vi": 22, "vn": 3403, "vu": 9, "wf": 3, "ws": 4, "xk": 251, "ye": 419, "za": 7932, "zm": 3400, "zw": 3618,
}
LEAST_OWN_BYTES = 2_000_000


def own_bytes(cc: str) -> int | None:
    """About how many bytes of a compressed extract are this country's own; None where the sample holds too little to say."""
    ppm = SHARE_PPM.get((cc or "").lower())
    return None if ppm is None else max(LEAST_OWN_BYTES, round(PLANET_BYTES * ppm / 1_000_000))


def _part(what: str, leave_out: Iterable[str]) -> float:
    return WITHOUT_BUILDINGS[what] if "building" in leave_out else 1.0


def _seconds(file_bytes: int, own: int, readers: int, leave_out: Iterable[str] = ()) -> float:
    """The read alone, without the search and the map: what a country's row keeps as its own time (``ingest_seconds``)."""
    return file_bytes / (SKIP_PER_READER * max(1, readers)) + own * READ_SECONDS_PER_BYTE * _part("read", leave_out)


def speed_here(readers: int) -> float | None:
    """How this computer's finished reads compare with the estimate (2.0 = twice as long); None before the first one."""
    from src.osm.block_read import READER_NAME, left_out
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    if not store.lane_exists("osm"):
        return None
    with store.lane_session("osm") as s:
        rows = [
            (r.alpha2, r.extract_bytes, r.ingest_seconds, left_out(r))
            for r in s.query(OsmCountry).filter_by(status="complete", reader=READER_NAME)
        ]
    took = expected = 0.0
    for cc, size, seconds, without in rows:
        own = own_bytes(cc or "")
        if own and size and seconds:
            took += seconds
            expected += _seconds(size, min(own, size), readers, without)
    return took / expected if expected else None


def estimate(
    cc: str, file_bytes: int | None, *, readers: int, speed: float | None, leave_out: Iterable[str] = ()
) -> dict[str, Any] | None:
    """``{"seconds", "disk_bytes", "method"}`` for one country out of a file of ``file_bytes``; None when either size is not known."""
    own = own_bytes(cc)
    if own is None or not file_bytes:
        return None
    own = min(own, file_bytes)
    index = own * INDEX_SECONDS_PER_BYTE * _part("index", leave_out)
    return {
        "seconds": round((_seconds(file_bytes, own, readers, leave_out) + index) * (speed or 1.0)),
        "index_seconds": round(index * (speed or 1.0)),  # the last part of "seconds", whatever was read before a stop
        "disk_bytes": round(own * STORED_PER_BYTE * _part("disk", leave_out)),
        "method": METHOD,
    }
