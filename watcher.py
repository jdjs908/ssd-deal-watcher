#!/usr/bin/env python3
"""
SSD deal watcher -> Discord
Alerts on quality INTERNAL SSDs (1TB+, under $X per TB) that fit a PowerSpec G541.
Sources: Slickdeals RSS + r/buildapcsales + optional eBay Browse API + optional Google Shopping.
"""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

# ----------------------- SETTINGS (edit these) -----------------------
MAX_PER_TB = 100.0            # max dollars per terabyte
MIN_TB = 1.0                  # smallest SSD size to consider
MAX_ALERTS_PER_RUN = 15       # keeps runs from flooding Discord
MAX_DEAL_AGE_HOURS = 48.0     # skip feed items older than this (set to 0 to disable age filter)
ALLOW_NVME = True             # M.2 NVMe SSDs (plug straight into the motherboard)
ALLOW_SATA_SSD = True         # 2.5" SATA SSDs (uses the SATA cables in the PC box)
ALLOW_UNKNOWN_BRANDS = False  # False = only alert on models from the quality lists below

# eBay reputation & listing guardrails (used when EBAY_OAUTH_TOKEN is set)
MIN_EBAY_FEEDBACK_PCT = 99.5
MIN_EBAY_FEEDBACK_SCORE = 250

# "Typical" street price per TB for each SSD type. A drive priced at this level
# scores about 5/10 on deal quality; half this price scores about 7.5/10.
TYPICAL_PER_TB = {"nvme": 110.0, "sata_ssd": 110.0}
# ---------------------------------------------------------------------

WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")      # optional: Google Shopping (Amazon, Walmart, Newegg...)
SERPAPI_RUN = os.environ.get("SERPAPI_RUN", "0") == "1"  # only true on the scheduled runs that use it
EBAY_OAUTH_TOKEN = os.environ.get("EBAY_OAUTH_TOKEN", "")
EBAY_RUN = os.environ.get("EBAY_RUN", "0") == "1"
SEEN_FILE = Path("seen.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (drive-deal-bot)"}

ALLOWED = {"nvme": ALLOW_NVME, "sata_ssd": ALLOW_SATA_SSD}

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
}

# Budget lines to always skip (DRAM-less / QLC / low endurance).
AVOID = re.compile(
    r"\bnv[23]\b|\bp(?:2|3|310)(?: plus)?\b|\bsn(?:350|570|580)\b|\ba400\b|\bbx500\b"
    r"|\bsa400\b|\bssd plus\b|\bq3\b|dram.?less|\bqlc\b|\bqvo\b",
    re.I,
)

# Things that are not internal SSDs for a desktop.
EXCLUDE = re.compile(
    r"external|portable|usb|passport|elements|expansion|backup plus|game drive|refurb|"
    r"renewed|recertified|open.?box|laptop|notebook|enclosure|dock|xbox|steam deck|"
    r"skyhawk|surveillance|micro ?sd|sd card|flash drive|thumb|\bcable\b|adapter|"
    r"\b\d[- ]?pack\b|bundle|\bhdd\b|hard drive|hard disk|\d{4}\s*rpm",
    re.I,
)

# Extra title screen for non-retail / defective / gray-market listings on marketplaces.
BAD_EBAY_TITLE = re.compile(
    r"\bfor parts\b|\bas.?is\b|\bnot working\b|\bbroken\b|\bdefective\b|"
    r"\bdamaged\b|\btray\b|\bbulk\b|\bno warranty\b|\bimport\b",
    re.I,
)

# SSD performance score, 0-10 (first match wins, so list specific names first).
# 10 = fastest consumer PCIe 5.0 drives, ~5 = good SATA SSD.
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

# Skip marketplaces where fake or gray-market SSDs are common.
BAD_STORES = re.compile(r"aliexpress|temu|alibaba|dhgate|wish\.com|mercari|offerup", re.I)

FIT_NOTE = {
    "nvme": "M.2 NVMe (2280) - board has 3 M.2 slots: Gen5x4, Gen4x4, Gen3x2. Fast drives want a Gen5/Gen4 slot",
    "sata_ssd": '2.5" SATA SSD - uses the SATA cables included with the PC',
}
LABEL = {"nvme": "M.2 NVMe SSD", "sata_ssd": "SATA SSD"}
COLOR = {"nvme": 0x3498DB, "sata_ssd": 0x2ECC71}


# ----------------------------- time & parsing -----------------------------
def parse_feed_time(raw):
    """Parse RFC-2822 or ISO-8601 feed timestamp into a timezone-aware UTC datetime."""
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


def is_stale(published_dt, now_dt):
    if MAX_DEAL_AGE_HOURS <= 0 or published_dt is None:
        return False
    age_hours = (now_dt - published_dt).total_seconds() / 3600.0
    return age_hours > MAX_DEAL_AGE_HOURS


def format_active_since(dt):
    """Format a UTC datetime for Discord display (both relative and UTC)."""
    unix_ts = int(dt.timestamp())
    return f"<t:{unix_ts}:R> ({dt.strftime('%Y-%m-%d %H:%M UTC')})"


def classify(n):
    """Return 'nvme', 'sata_ssd', or None. n is lowercase."""
    if re.search(r"m\.?2", n) and "sata" in n and "nvme" not in n:
        return None  # M.2 SATA: compatibility unclear, skip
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
    score = 10 - 5 * ratio                      # typical price = 5, half price = 7.5
    if regular and regular > price:
        score += min(2.5, (regular - price) / regular * 10)   # up to +2.5 for big discounts
    return round(max(0.0, min(10.0, score)), 1)


def perf_score(kind, n):
    for key, val in PERF[kind]:
        if key in n:
            return float(val)
    return float(DEFAULT_PERF[kind])


def evaluate(item, now_dt):
    name = item["name"]
    n = name.lower()
    price = item.get("price")
    if not price or price <= 0 or EXCLUDE.search(n):
        return None
    if BAD_STORES.search(item.get("store", "")):
        return None
    published_dt = item.get("published_dt")
    if is_stale(published_dt, now_dt):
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
    return {
        **item,
        "kind": kind,
        "tb": tb,
        "per_tb": per_tb,
        "deal": deal,
        "perf": perf,
        "published_dt": published_dt or now_dt,
        "rank": deal * 0.6 + perf * 0.4,
    }


# ----------------------------- sources -----------------------------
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
                guid = (it.findtext("guid") or link).strip()
                pub_raw = (it.findtext("pubDate") or "").strip()
                m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
                if not m:
                    continue
                out.append({
                    "id": f"sd-{guid}",
                    "name": title,
                    "price": float(m.group(1).replace(",", "")),
                    "regular": None,
                    "url": link,
                    "source": "Slickdeals",
                    "store": "",
                    "rating": None,
                    "published_dt": parse_feed_time(pub_raw),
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
                "id": f"rd-{e.findtext('a:id', link, ns)}",
                "name": title,
                "price": float(m.group(1).replace(",", "")),
                "regular": None,
                "url": link,
                "source": "r/buildapcsales",
                "store": store,
                "rating": None,
                "published_dt": parse_feed_time(updated_raw),
            })
    except Exception as ex:
        print(f"Reddit feed failed: {ex}")
    return out


def fetch_ebay():
    """Optional: eBay Browse API filtered to brand-new FIXED_PRICE items from reputable sellers."""
    if not (EBAY_OAUTH_TOKEN and EBAY_RUN):
        return []

    queries = ["2TB NVMe SSD", "4TB NVMe SSD", "2TB SATA SSD", "4TB SATA SSD"]
    headers = {
        **HEADERS,
        "Authorization": f"Bearer {EBAY_OAUTH_TOKEN}",
        "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
    }
    out = []

    for q in queries:
        params = {
            "q": q,
            "filter": "conditionIds:{1000},buyingOptions:{FIXED_PRICE},deliveryCountry:US",
            "limit": "50",
        }
        try:
            r = requests.get(
                "https://api.ebay.com/buy/browse/v1/item_summary/search",
                params=params,
                headers=headers,
                timeout=30,
            )
            r.raise_for_status()
            for it in r.json().get("itemSummaries", []):
                title = (it.get("title") or "").strip()
                if BAD_EBAY_TITLE.search(title):
                    continue

                seller = it.get("seller") or {}
                username = seller.get("username", "")
                try:
                    fb_pct = float(seller.get("feedbackPercentage", 0))
                    fb_score = int(seller.get("feedbackScore", 0))
                except (TypeError, ValueError):
                    continue

                if fb_pct < MIN_EBAY_FEEDBACK_PCT or fb_score < MIN_EBAY_FEEDBACK_SCORE:
                    continue

                price_info = it.get("price") or {}
                try:
                    price = float(price_info["value"])
                except (KeyError, TypeError, ValueError):
                    continue

                item_web_url = it.get("itemWebUrl", "")
                out.append({
                    "id": f"eb-{it.get('itemId') or item_web_url}",
                    "name": title,
                    "price": price,
                    "regular": None,
                    "url": item_web_url,
                    "source": "eBay",
                    "store": f"eBay ({username})" if username else "eBay",
                    "rating": None,
                    "published_dt": None,
                })
        except Exception as e:
            print(f"eBay query failed ({q}): {e}")
        time.sleep(0.5)

    return out


def fetch_google_shopping():
    """Optional: Google Shopping via SerpAPI - covers Amazon, Walmart, Newegg, B&H, etc.
    Uses paid-tier search credits, so it only runs on the scheduled runs flagged SERPAPI_RUN=1."""
    if not (SERPAPI_KEY and SERPAPI_RUN):
        return []
    queries = ["2TB NVMe SSD", "4TB NVMe SSD", "2TB SATA SSD", "4TB SATA SSD"]
    out = []
    for q in queries:
        try:
            r = requests.get(
                "https://serpapi.com/search.json",
                params={
                    "engine": "google_shopping",
                    "q": q,
                    "gl": "us",
                    "hl": "en",
                    "api_key": SERPAPI_KEY,
                },
                timeout=60,
            )
            r.raise_for_status()
            for p in r.json().get("shopping_results", []):
                price = p.get("extracted_price")
                if not price:
                    continue
                out.append({
                    "id": f"gs-{p.get('product_id') or (p.get('title','') + '|' + p.get('source',''))}",
                    "name": p.get("title", ""),
                    "price": float(price),
                    "regular": p.get("extracted_old_price"),
                    "url": p.get("product_link") or p.get("link", ""),
                    "source": "Google Shopping",
                    "store": p.get("source", ""),
                    "rating": p.get("rating"),
                    "published_dt": None,
                })
        except Exception as ex:
            print(f"Google Shopping query failed ({q}): {ex}")
        time.sleep(1)
    return out


# ----------------------------- state + Discord -----------------------------
def load_seen():
    try:
        raw = json.loads(SEEN_FILE.read_text())
        if not isinstance(raw, dict):
            return {}
        normalized = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                normalized[k] = v
            else:
                normalized[k] = {"price": float(v), "first_seen": None}
        return normalized
    except Exception:
        return {}


def save_seen(seen):
    if len(seen) > 3000:
        seen = dict(list(seen.items())[-3000:])
    SEEN_FILE.write_text(json.dumps(seen, indent=0))


def is_new(deal, seen):
    entry = seen.get(deal["id"])
    if not entry or entry.get("price") is None:
        return True
    return deal["price"] <= float(entry["price"]) * 0.90  # new listing, or 10%+ price drop


def active_since_display(deal, seen):
    entry = seen.get(deal["id"]) or {}
    saved_ts = parse_feed_time(entry.get("first_seen"))
    dt = deal.get("published_dt") or saved_ts or datetime.now(timezone.utc)
    return format_active_since(dt)


def post_to_discord(deal, seen):
    fields = [
        {"name": "Price", "value": f"${deal['price']:,.2f}", "inline": True},
        {"name": "Per TB", "value": f"${deal['per_tb']:,.2f}", "inline": True},
        {"name": "Deal score", "value": f"{deal['deal']}/10", "inline": True},
        {"name": "Performance", "value": f"{deal['perf']:g}/10", "inline": True},
        {"name": "Type", "value": LABEL[deal["kind"]], "inline": True},
        {"name": "Size", "value": f"{deal['tb']:g} TB", "inline": True},
        {"name": "Store", "value": deal.get("store") or deal["source"], "inline": True},
        {"name": "Active since", "value": active_since_display(deal, seen), "inline": False},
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
    now_dt = datetime.now(timezone.utc)
    seen = load_seen()
    items = fetch_slickdeals() + fetch_reddit() + fetch_ebay() + fetch_google_shopping()
    print(f"Fetched {len(items)} listings")

    deals = {}
    for it in items:
        d = evaluate(it, now_dt)
        if d:
            deals[d["id"]] = d
    print(f"{len(deals)} match your criteria")

    new = [d for d in deals.values() if is_new(d, seen)]
    new.sort(key=lambda d: d["rank"], reverse=True)
    print(f"{len(new)} are new")

    for d in new[:MAX_ALERTS_PER_RUN]:
        if post_to_discord(d, seen):
            existing = seen.get(d["id"]) or {}
            first_seen = existing.get("first_seen") or d["published_dt"].isoformat()
            seen[d["id"]] = {"price": d["price"], "first_seen": first_seen}
        time.sleep(1)
    save_seen(seen)


if __name__ == "__main__":
    main()
