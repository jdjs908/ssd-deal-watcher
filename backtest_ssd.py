#!/usr/bin/env python3
"""
One-time broad backtest for PowerSpec G541 SSD deal filters.
Broadens MAX_PER_TB and removes the deal age cap so you can inspect all current
Slickdeals + r/buildapcsales SSD listings without touching seen.json or Discord.
"""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
import re
import time
import xml.etree.ElementTree as ET

import requests

# ----------------------- BROAD BACKTEST SETTINGS -----------------------
MAX_PER_TB = 160.0             # broadened from 100.0 so near-miss SSD deals show up
MIN_TB = 1.0
BACKTEST_MAX_AGE_HOURS = 0.0   # 0.0 = no age limit (includes all feed ages)
ALLOW_NVME = True
ALLOW_SATA_SSD = True
ALLOW_UNKNOWN_BRANDS = False
TYPICAL_PER_TB = {"nvme": 110.0, "sata_ssd": 110.0}
PRINT_TOP_N = 40
# -----------------------------------------------------------------------

SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")
HEADERS = {"User-Agent": "python:power-spec-g541-ssd-watcher:v1.0 (by /u/jdjs908)"}
ALLOWED = {"nvme": ALLOW_NVME, "sata_ssd": ALLOW_SATA_SSD}

GOOD = {
    "nvme": [
        "990 pro", "990 evo plus", "980 pro", "9100 pro",
        "sn850", "sn7100", "sn8100",
        "t500", "t700", "t705", "p5 plus",
        "p41", "p51",
        "kc3000", "fury renegade",
        "firecuda 530", "firecuda 540", "firecuda 520",
        "mp600", "mp700", "nm790", "nm800",
    ],
    "sata_ssd": ["870 evo", "mx500", "kc600", "ultra 3d"],
}

AVOID = re.compile(
    r"\bnv[23]\b|\bp(?:2|3|310)(?: plus)?\b|\bsn(?:350|570|580)\b|\ba400\b|\bbx500\b"
    r"|\bsa400\b|\bssd plus\b|\bq3\b|dram.?less|\bqlc\b|\bqvo\b",
    re.I,
)

EXCLUDE = re.compile(
    r"external|portable|usb|passport|elements|expansion|backup plus|game drive|refurb|"
    r"renewed|recertified|open.?box|laptop|notebook|enclosure|dock|xbox|steam deck|"
    r"skyhawk|surveillance|micro ?sd|sd card|flash drive|thumb|\bcable\b|adapter|"
    r"\b\d[- ]?pack\b|bundle|\bhdd\b|hard drive|hard disk|\d{4}\s*rpm",
    re.I,
)

PERF = {
    "nvme": [
        ("9100 pro", 10), ("t705", 10), ("sn8100", 10),
        ("p51", 9.5), ("t700", 9.5), ("firecuda 540", 9.5), ("mp700", 9.5),
        ("990 pro", 9), ("sn850", 9), ("firecuda 530", 9), ("nm800", 9),
        ("p41", 8.5), ("980 pro", 8.5), ("kc3000", 8.5), ("nm790", 8.5),
        ("fury renegade", 8.5), ("mp600", 8.5),
        ("t500", 8), ("sn7100", 8), ("p5 plus", 8), ("firecuda 520", 8),
        ("990 evo plus", 7.5),
    ],
    "sata_ssd": [("870 evo", 5.5), ("mx500", 5), ("kc600", 5), ("ultra 3d", 4.5)],
}
DEFAULT_PERF = {"nvme": 6, "sata_ssd": 4.5}
BAD_STORES = re.compile(r"ebay|aliexpress|temu|alibaba|dhgate|wish\.com|mercari|offerup", re.I)


def parse_feed_time(raw):
    if not raw:
        return None
    s = raw.strip()
    try:
        dt = parsedate_to_datetime(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo
