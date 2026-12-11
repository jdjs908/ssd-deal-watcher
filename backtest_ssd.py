#!/usr/bin/env python3
"""
One-time backtest for PowerSpec G541 SSD deal filters.
Fetches current feed items, evaluates SSD criteria, and prints a summary table
without writing seen.json or posting to Discord.
"""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
import re
import time
import xml.etree.ElementTree as ET

import requests

# ----------------------- BACKTEST SETTINGS -----------------------
MAX_PER_TB = 100.0
MIN_TB = 1.0
BACKTEST_MAX_AGE_HOURS = 0.0   # 0.0 = inspect all returned feed ages; set e.g. 48.0 to test cutoff
ALLOW_NVME = True
ALLOW_SATA_SSD = True
ALLOW_UNKNOWN_BRANDS = False
TYPICAL_PER_TB = {"nvme": 110.0, "sata_ssd": 110.0}
PRINT_TOP_N = 25
# -----------------------------------------------------------------

SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")
HEADERS = {"User-Agent": "Mozilla/5.0 (drive-deal-bot-backtest)"}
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
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def classify(n):
    if re.search(r"m\.?2", n) and "sata" in n and "nvme" not in n:
        return None
    if re.search(r"\bssd\b|solid state|nvme|m\.2", n):
        if re.search(r"nvme|m\.2|pcie", n):
            return "nvme"
        return "sata_ssd"
    return None


def capacity_tb(name):
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(tb|gb)\b", name, re.I):
        val = float(m.group(1))
        tb = val if m.group(2).lower() == "tb" else val / 1000.0
        if tb >= 0.5:
            return tb
    return None


def is_quality(kind, n):
    if AVOID.search(n):
        return False
    if ALLOW_UNKNOWN_BRANDS:
        return True
    return any(k in n for k in GOOD[kind])


def deal_score(kind, per_tb, price, regular):
    ratio = per_tb / TYPICAL_PER_TB[kind]
    score = 10 - 5 * ratio
    if regular and regular > price:
        score += min(2.5, (regular - price) / regular * 10)
    return round(max(0.0, min(10.0, score)), 1)


def perf_score(kind, n):
    for key, val in PERF[kind]:
        if key in n:
            return float(val)
    return float(DEFAULT_PERF[kind])


def evaluate_backtest(item, now_dt):
    name = item["name"]
    n = name.lower()
    price = item.get("price")
    if not price or price <= 0:
        return None, "missing_or_zero_price"
    if EXCLUDE.search(n):
        return None, "excluded_keyword"
    if BAD_STORES.search(item.get("store", "")):
        return None, "bad_store"
    kind = classify(n)
    if kind is None or not ALLOWED[kind]:
        return None, "not_allowed_ssd"
    published_dt = item.get("published_dt")
    age_hours = (
        round((now_dt - published_dt).total_seconds() / 3600.0, 1)
        if published_dt else None
    )
    if BACKTEST_MAX_AGE_HOURS > 0 and age_hours is not None and age_hours > BACKTEST_MAX_AGE_HOURS:
        return None, "stale_age"
    tb = capacity_tb(name)
    if tb is None or tb < MIN_TB:
        return None, "capacity_below_min"
    if not is_quality(kind, n):
        return None, "not_in_quality_list"
    per_tb = price / tb
    if per_tb > MAX_PER_TB:
        return None, "over_max_per_tb"
    deal = deal_score(kind, per_tb, price, item.get("regular"))
    perf = perf_score(kind, n)
    return {
        **item,
        "kind": kind,
        "tb": tb,
        "per_tb": per_tb,
        "deal": deal,
        "perf": perf,
        "age_hours": age_hours,
        "rank": deal * 0.6 + perf * 0.4,
    }, "matched"


def fetch_slickdeals():
    queries = ["nvme ssd", "internal ssd 2tb", "sata ssd"]
    out = []
    for q in queries:
        try:
            r = requests.get(
                "https://slickdeals.net/newsearch.php",
                params={"mode": "frontpage", "searcharea": "deals", "searchin": "first", "rss": "1", "q": q},
                headers=HEADERS,
                timeout=30,
            )
            r.raise_for_status()
            root = ET.fromstring(r.content)
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                pub_raw = (it.findtext("pubDate") or "").strip()
                m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
                if not m:
                    continue
                out.append({
                    "name": title,
                    "price": float(m.group(1).replace(",", "")),
                    "regular": None,
                    "url": link,
                    "source": "Slickdeals",
                    "store": "",
                    "published_dt": parse_feed_time(pub_raw),
                })
        except Exception as e:
            print(f"Slickdeals query failed ({q}): {e}")
        time.sleep(0.5)
    return out


def fetch_reddit():
    out = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        r = requests.get(
            "https://www.reddit.com/r/buildapcsales/new.rss?limit=100",
            headers=HEADERS,
            timeout=30,
        )
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for e in root.findall("a:entry", ns):
            title = (e.findtext("a:title", "", ns) or "").strip()
            link_el = e.find("a:link", ns)
            link = link_el.get("href") if link_el is not None else ""
            updated_raw = (e.findtext("a:updated", "", ns) or e.findtext("a:published", "", ns) or "").strip()
            m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
            if not m:
                continue
            store = ""
            sm = re.search(r"(?:@|\(|\[)\s*([A-Za-z0-9 .&'-]{2,25})\s*[)\]]?\s*$", title)
            if sm:
                store = sm.group(1).strip()
            out.append({
                "name": title,
                "price": float(m.group(1).replace(",", "")),
                "regular": None,
                "url": link,
                "source": "r/buildapcsales",
                "store": store,
                "published_dt": parse_feed_time(updated_raw),
            })
    except Exception as ex:
        print(f"Reddit feed failed: {ex}")
    return out


def fetch_google_shopping():
    if not SERPAPI_KEY:
        return []
    queries = ["2TB NVMe SSD", "4TB NVMe SSD", "2TB SATA SSD", "4TB SATA SSD"]
    out = []
    for q in queries:
        try:
            r = requests.get(
                "https://serpapi.com/search.json",
                params={"engine": "google_shopping", "q": q, "gl": "us", "hl": "en", "api_key": SERPAPI_KEY},
                timeout=60,
            )
            r.raise_for_status()
            for p in r.json().get("shopping_results", []):
                price = p.get("extracted_price")
                if not price:
                    continue
                out.append({
                    "name": p.get("title", ""),
                    "price": float(price),
                    "regular": p.get("extracted_old_price"),
                    "url": p.get("product_link") or p.get("link", ""),
                    "source": "Google Shopping",
                    "store": p.get("source", ""),
                    "published_dt": None,
                })
        except Exception as ex:
            print(f"Google Shopping query failed ({q}): {ex}")
        time.sleep(1)
    return out


def main():
    now_dt = datetime.now(timezone.utc)
    items = fetch_slickdeals() + fetch_reddit() + fetch_google_shopping()
    print(f"Fetched {len(items)} raw items at {now_dt.strftime('%Y-%m-%d %H:%M UTC')}")

    reasons = {}
    matched = []
    for it in items:
        res, reason = evaluate_backtest(it, now_dt)
        reasons[reason] = reasons.get(reason, 0) + 1
        if res:
            matched.append(res)

    matched.sort(key=lambda d: d["rank"], reverse=True)
    print(f"Matched {len(matched)} SSD deals (showing top {min(PRINT_TOP_N, len(matched))}):\n")

    for i, d in enumerate(matched[:PRINT_TOP_N], start=1):
        age_str = f"{d['age_hours']}h ago" if d["age_hours"] is not None else "no timestamp"
        print(
            f"{i:2d}. [{d['kind'].upper()}] ${d['price']:.2f} (${d['per_tb']:.2f}/TB) | "
            f"{d['tb']:g}TB | rank={d['rank']:.2f} (deal={d['deal']}, perf={d['perf']:g}) | "
            f"{d['source']} | {age_str}\n    {d['name']}"
        )

    print("\nFilter breakdown:", reasons)


if __name__ == "__main__":
    main()
