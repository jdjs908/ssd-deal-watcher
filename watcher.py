#!/usr/bin/env python3
"""
Drive deal watcher -> Discord
Alerts on quality INTERNAL drives (1TB+, under $X per TB) that fit a PowerSpec G541.
Sources: Best Buy API + Slickdeals RSS.
"""
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

# ----------------------- SETTINGS (edit these) -----------------------
MAX_PER_TB = 100.0            # max dollars per terabyte
MIN_TB = 1.0                  # smallest drive size to consider
MAX_ALERTS_PER_RUN = 15       # keeps the first run from flooding Discord
ALLOW_NVME = True             # M.2 NVMe SSDs (plug straight into the motherboard)
ALLOW_SATA_SSD = True         # 2.5" SATA SSDs (uses the SATA cables in the PC box)
ALLOW_HDD = True              # 3.5" hard drives (cheapest per TB, needs a free 3.5" bay)
ALLOW_UNKNOWN_BRANDS = False  # False = only alert on models from the quality lists below

# "Typical" street price per TB for each drive type. A drive priced at this level
# scores about 5/10 on deal quality; half this price scores about 7.5/10.
# These are starting guesses - adjust them as you learn what prices are normal.
TYPICAL_PER_TB = {"nvme": 110.0, "sata_ssd": 110.0, "hdd": 30.0}
# ---------------------------------------------------------------------

WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
BESTBUY_KEY = os.environ.get("BESTBUY_API_KEY", "")
SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")      # optional: Google Shopping (Amazon, Walmart, Newegg...)
SERPAPI_RUN = os.environ.get("SERPAPI_RUN", "0") == "1"  # only true on the few scheduled runs that use it
SEEN_FILE = Path("seen.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (drive-deal-bot)"}

ALLOWED = {"nvme": ALLOW_NVME, "sata_ssd": ALLOW_SATA_SSD, "hdd": ALLOW_HDD}

# Models/lines considered "high quality" (lowercase substrings).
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
    "hdd": [
        "ironwolf", "exos", "red plus", "red pro", "wd gold", "wd black",
        "n300", "x300", "ultrastar", "barracuda pro",
    ],
}

# Budget lines to always skip (DRAM-less / QLC / low endurance).
AVOID = re.compile(
    r"\bnv[23]\b|\bp(?:2|3|310)(?: plus)?\b|\bsn(?:350|570|580)\b|\ba400\b|\bbx500\b"
    r"|\bsa400\b|\bssd plus\b|\bq3\b|dram.?less|\bqlc\b|\bqvo\b",
    re.I,
)

# Things that are not internal drives for a desktop.
EXCLUDE = re.compile(
    r"external|portable|usb|passport|elements|expansion|backup plus|game drive|refurb|"
    r"renewed|recertified|open.?box|laptop|notebook|enclosure|dock|xbox|steam deck|"
    r"skyhawk|surveillance|micro ?sd|sd card|flash drive|thumb|\bcable\b|adapter|"
    r"\b\d[- ]?pack\b|bundle",
    re.I,
)

# Drive performance score, 0-10 (first match wins, so list specific names first).
# 10 = fastest consumer PCIe 5.0 drives, ~5 = good SATA SSD, ~3 = fast hard drive.
# These are my estimates from each model's rated speeds, not benchmark results.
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
    "hdd": [
        ("ironwolf pro", 3.5), ("exos", 3.5), ("wd black", 3.5), ("red pro", 3.5),
        ("wd gold", 3.5), ("n300", 3.5), ("x300", 3.5), ("ultrastar", 3.5),
        ("barracuda pro", 3.5), ("ironwolf", 3), ("red plus", 2.5),
    ],
}
DEFAULT_PERF = {"nvme": 6, "sata_ssd": 4.5, "hdd": 2.5}

# Skip marketplaces where fake or gray-market SSDs are common.
BAD_STORES = re.compile(r"ebay|aliexpress|temu|alibaba|dhgate|wish\.com|mercari|offerup", re.I)

FIT_NOTE = {
    "nvme": "M.2 NVMe (2280) - board has 3 M.2 slots: Gen5x4, Gen4x4, Gen3x2. Fast drives want a Gen5/Gen4 slot",
    "sata_ssd": '2.5" SATA SSD - uses the SATA cables included with the PC',
    "hdd": '3.5" hard drive - needs a free 3.5" bay + SATA cable/power',
}
LABEL = {"nvme": "M.2 NVMe SSD", "sata_ssd": "SATA SSD", "hdd": "Hard drive"}
COLOR = {"nvme": 0x3498DB, "sata_ssd": 0x2ECC71, "hdd": 0xE67E22}


# ----------------------------- parsing -----------------------------
def classify(n):
    """Return 'nvme', 'sata_ssd', 'hdd' or None. n is lowercase."""
    if re.search(r"m\.?2", n) and "sata" in n and "nvme" not in n:
        return None  # M.2 SATA: compatibility unclear, skip
    if re.search(r"\bssd\b|solid state|nvme|m\.2", n):
        if re.search(r"nvme|m\.2|pcie", n):
            return "nvme"
        return "sata_ssd"
    if re.search(
        r"\bhdd\b|hard drive|hard disk|\d{4}\s*rpm|ironwolf|exos|barracuda|"
        r"red (?:plus|pro)|\bn300\b|\bx300\b|ultrastar",
        n,
    ):
        return "hdd"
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
    score = 10 - 5 * ratio                      # typical price = 5, half price = 7.5
    if regular and regular > price:
        score += min(2.5, (regular - price) / regular * 10)   # up to +2.5 for big discounts
    return round(max(0.0, min(10.0, score)), 1)


def perf_score(kind, n):
    for key, val in PERF[kind]:
        if key in n:
            return float(val)
    return float(DEFAULT_PERF[kind])


def evaluate(item):
    name = item["name"]
    n = name.lower()
    price = item.get("price")
    if not price or price <= 0 or EXCLUDE.search(n):
        return None
    if BAD_STORES.search(item.get("store", "")):
        return None
    kind = classify(n)
    if kind is None or not ALLOWED[kind]:
        return None
    tb = capacity_tb(name)
    if tb is None or tb < MIN_TB:
        return None
    if not is_quality(kind, n):
        return None
    per_tb = price / tb
    if per_tb > MAX_PER_TB:
        return None
    deal = deal_score(kind, per_tb, price, item.get("regular"))
    perf = perf_score(kind, n)
    # sort key: mostly deal quality, with performance as a tiebreaker
    return {**item, "kind": kind, "tb": tb, "per_tb": per_tb,
            "deal": deal, "perf": perf, "rank": deal * 0.6 + perf * 0.4}


# ----------------------------- sources -----------------------------
def fetch_bestbuy():
    if not BESTBUY_KEY:
        print("No BESTBUY_API_KEY set - skipping Best Buy.")
        return []
    searches = [
        "nvme&search=ssd", "internal&search=ssd", "internal&search=hard&search=drive",
        "ironwolf", "wd&search=red&search=plus", "exos", "toshiba&search=n300",
    ]
    out = []
    for s in searches:
        url = (
            f"https://api.bestbuy.com/v1/products(search={s}"
            f"&salePrice>=40&salePrice<=900&onlineAvailability=true)"
        )
        params = {
            "apiKey": BESTBUY_KEY,
            "format": "json",
            "pageSize": 100,
            "sort": "salePrice.asc",
            "show": "sku,name,salePrice,regularPrice,url,customerReviewAverage,customerReviewCount",
        }
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=30)
            r.raise_for_status()
            for p in r.json().get("products", []):
                out.append({
                    "id": f"bb-{p['sku']}",
                    "name": p.get("name", ""),
                    "price": p.get("salePrice"),
                    "regular": p.get("regularPrice"),
                    "url": p.get("url"),
                    "source": "Best Buy", "store": "Best Buy",
                    "rating": p.get("customerReviewAverage"),
                })
        except Exception as e:  # keep going if one source/query fails
            print(f"Best Buy query failed ({s}): {e}")
        time.sleep(0.5)
    return out


def fetch_slickdeals():
    queries = ["nvme ssd", "internal ssd 2tb", "internal hard drive", "ironwolf", "wd red plus", "exos"]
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
                guid = (it.findtext("guid") or link).strip()
                m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
                if not m:
                    continue
                out.append({
                    "id": f"sd-{guid}",
                    "name": title,
                    "price": float(m.group(1).replace(",", "")),
                    "regular": None,
                    "url": link,
                    "source": "Slickdeals", "store": "",
                    "rating": None,
                })
        except Exception as e:
            print(f"Slickdeals query failed ({q}): {e}")
        time.sleep(0.5)
    return out


def fetch_reddit():
    """r/buildapcsales: deal posts for Amazon, Newegg, Walmart, B&H, Micro Center, etc."""
    out = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        r = requests.get("https://www.reddit.com/r/buildapcsales/new.rss?limit=100",
                         headers=HEADERS, timeout=30)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for e in root.findall("a:entry", ns):
            title = (e.findtext("a:title", "", ns) or "").strip()
            link_el = e.find("a:link", ns)
            link = link_el.get("href") if link_el is not None else ""
            m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
            if not m:
                continue
            store = ""
            sm = re.search(r"(?:@|\(|\[)\s*([A-Za-z0-9 .&'-]{2,25})\s*[)\]]?\s*$", title)
            if sm:
                store = sm.group(1).strip()
            out.append({
                "id": f"rd-{e.findtext('a:id', link, ns)}",
                "name": title, "price": float(m.group(1).replace(",", "")),
                "regular": None, "url": link, "source": "r/buildapcsales",
                "store": store, "rating": None,
            })
    except Exception as ex:
        print(f"Reddit feed failed: {ex}")
    return out


def fetch_google_shopping():
    """Optional: Google Shopping via SerpAPI - covers Amazon, Walmart, Newegg, B&H, etc.
    Uses paid-tier search credits, so it only runs on the scheduled runs flagged SERPAPI_RUN=1."""
    if not (SERPAPI_KEY and SERPAPI_RUN):
        return []
    queries = ["2TB NVMe SSD", "4TB NVMe SSD", "internal hard drive 8TB", "IronWolf 8TB", "WD Red Plus 4TB"]
    out = []
    for q in queries:
        try:
            r = requests.get("https://serpapi.com/search.json",
                             params={"engine": "google_shopping", "q": q, "gl": "us", "hl": "en",
                                     "api_key": SERPAPI_KEY}, timeout=60)
            r.raise_for_status()
            for p in r.json().get("shopping_results", []):
                price = p.get("extracted_price")
                if not price:
                    continue
                out.append({
                    "id": f"gs-{p.get('product_id') or (p.get('title','') + '|' + p.get('source',''))}",
                    "name": p.get("title", ""), "price": float(price),
                    "regular": p.get("extracted_old_price"),
                    "url": p.get("product_link") or p.get("link", ""),
                    "source": "Google Shopping", "store": p.get("source", ""),
                    "rating": p.get("rating"),
                })
        except Exception as ex:
            print(f"Google Shopping query failed ({q}): {ex}")
        time.sleep(1)
    return out


# ----------------------------- state + Discord -----------------------------
def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text())
    except Exception:
        return {}


def save_seen(seen):
    if len(seen) > 3000:  # keep the file small
        seen = dict(list(seen.items())[-3000:])
    SEEN_FILE.write_text(json.dumps(seen, indent=0))


def is_new(deal, seen):
    old = seen.get(deal["id"])
    return old is None or deal["price"] <= old * 0.90  # new listing, or 10%+ price drop


def post_to_discord(deal):
    fields = [
        {"name": "Price", "value": f"${deal['price']:,.2f}", "inline": True},
        {"name": "Per TB", "value": f"${deal['per_tb']:,.2f}", "inline": True},
        {"name": "Deal score", "value": f"{deal['deal']}/10", "inline": True},
        {"name": "Performance", "value": f"{deal['perf']:g}/10", "inline": True},
        {"name": "Type", "value": LABEL[deal["kind"]], "inline": True},
        {"name": "Size", "value": f"{deal['tb']:g} TB", "inline": True},
        {"name": "Store", "value": deal.get("store") or deal["source"], "inline": True},
        {"name": "Fits your G541?", "value": FIT_NOTE[deal["kind"]], "inline": False},
    ]
    if deal.get("regular") and deal["regular"] > deal["price"]:
        fields.insert(1, {"name": "Was", "value": f"${deal['regular']:,.2f}", "inline": True})
    if deal.get("rating"):
        fields.append({"name": "Reviews", "value": f"{deal['rating']}/5", "inline": True})
    embed = {
        "title": deal["name"][:250],
        "url": deal["url"],
        "color": COLOR[deal["kind"]],
        "fields": fields,
    }
    if not WEBHOOK:
        print("DRY RUN (no DISCORD_WEBHOOK_URL):", deal["name"], deal["price"], f"${deal['per_tb']:.0f}/TB")
        return False
    for _ in range(3):
        r = requests.post(WEBHOOK, json={"embeds": [embed]}, timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        return r.status_code < 300
    return False


def main():
    seen = load_seen()
    items = fetch_bestbuy() + fetch_slickdeals() + fetch_reddit() + fetch_google_shopping()
    print(f"Fetched {len(items)} listings")

    deals = {}
    for it in items:
        d = evaluate(it)
        if d:
            deals[d["id"]] = d
    print(f"{len(deals)} match your criteria")

    new = [d for d in deals.values() if is_new(d, seen)]
    new.sort(key=lambda d: d["rank"], reverse=True)
    print(f"{len(new)} are new")

    for d in new[:MAX_ALERTS_PER_RUN]:
        if post_to_discord(d):
            seen[d["id"]] = d["price"]
        time.sleep(1)
    save_seen(seen)


if __name__ == "__main__":
    main()
