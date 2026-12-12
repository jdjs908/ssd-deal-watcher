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
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

# ----------------------- SETTINGS (edit these) -----------------------
MAX_PER_TB = 100.0            # max dollars per terabyte...
MAX_TOTAL_PRICE = 220.0       # ...OR any drive (MIN_TB or bigger) at or under this total price
MIN_DEAL_SCORE_OVER_CAP = 0.0 # optional: drives over the $/TB cap (let in by the total price) need at least this deal score
MIN_TB = 1.0                  # smallest drive size to consider
MAX_ALERTS_PER_RUN = 15       # keeps the first run from flooding Discord
ALLOW_NVME = True             # M.2 NVMe SSDs (plug straight into the motherboard)
ALLOW_SATA_SSD = True         # 2.5" SATA SSDs (uses the SATA cables in the PC box)
ALLOW_HDD = False            # 3.5" hard drives - OFF (SSDs only)
ALLOW_UNKNOWN_BRANDS = False  # False = only alert on models from the quality lists below

MAX_BACKTEST_ALERTS = 20      # how many sample deals a backtest posts to Discord
MAX_DEAL_AGE_HOURS = 48       # ignore deal posts older than this (Slickdeals / Reddit)

# eBay safety rules (only used if eBay keys are set): brand-new items from proven sellers only
EBAY_MIN_FEEDBACK_PCT = 99.0
EBAY_MIN_FEEDBACK_COUNT = 1000
EBAY_REQUIRE_TOP_RATED = True
EBAY_MIN_PLAUSIBLE_PER_TB = 25.0   # cheaper than this per TB on eBay looks like a fake/scam

# "Typical" street price per TB for each drive type. A drive priced at this level
# scores about 5/10 on deal quality; half this price scores about 7.5/10.
# These are starting guesses - adjust them as you learn what prices are normal.
TYPICAL_PER_TB = {"nvme": 110.0, "sata_ssd": 110.0, "hdd": 30.0}
# ---------------------------------------------------------------------

WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
BESTBUY_KEY = os.environ.get("BESTBUY_API_KEY", "")
SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")      # optional: Google Shopping (Amazon, Walmart, Newegg...)
BACKTEST = os.environ.get("BACKTEST", "0") == "1"       # one-time test mode (see main)
EBAY_ID = os.environ.get("EBAY_CLIENT_ID", "")           # optional: eBay Browse API
EBAY_SECRET = os.environ.get("EBAY_CLIENT_SECRET", "")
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
    r"\b\d[- ]?pack\b|bundle|22110|\bused\b|for parts|parts only|not working|broken|"
    r"as.is|untested|damaged|pre.?owned|expired",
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
BAD_STORES = re.compile(r"aliexpress|temu|alibaba|dhgate|wish\.com|mercari|offerup", re.I)
# Google Shopping results are only accepted from these established retailers / manufacturers.
TRUSTED_STORES = re.compile(
    r"amazon|walmart|best ?buy|newegg|b ?& ?h|micro ?center|costco|target|adorama|"
    r"crucial|samsung|western digital|wd store|sandisk|kingston|seagate|corsair|dell", re.I)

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


NEAR_MISSES = []      # quality drives priced just over your cap (shown in the backtest report)
QUALITY_MISSES = []   # cheap enough, but not on the quality list (shown in the backtest report)


def evaluate_reason(item):
    """Returns (deal, "match") or (None, why-it-was-rejected)."""
    name = item["name"]
    n = name.lower()
    price = item.get("price")
    if not price or price <= 0:
        return None, "no price found"
    if EXCLUDE.search(n):
        return None, "excluded keyword (external / used / parts / etc.)"
    store = item.get("store", "") or ""
    if BAD_STORES.search(store):
        return None, "store not allowed"
    if item.get("source") == "Google Shopping" and not TRUSTED_STORES.search(store):
        return None, "store not on trusted list"
    if re.search("ebay", store, re.I) and item.get("source") != "eBay":
        return None, "eBay listing not from vetted-seller search"
    kind = classify(n)
    if kind is None:
        return None, "not an internal SSD"
    if not ALLOWED[kind]:
        return None, "drive type turned off"
    tb = capacity_tb(name)
    if tb is None:
        return None, "no capacity found in title"
    if tb < MIN_TB:
        return None, "under minimum size"
    per_tb = price / tb
    quality = is_quality(kind, n)
    within_cap = per_tb <= MAX_PER_TB or price <= MAX_TOTAL_PRICE
    if not within_cap:
        if quality:
            NEAR_MISSES.append((per_tb, name, price, item.get("source")))
        return None, "over both the $/TB cap and the total-price cap"
    if not quality:
        QUALITY_MISSES.append((per_tb, name, price, item.get("source")))
        return None, "not on quality list"
    if item.get("source") == "eBay" and per_tb < EBAY_MIN_PLAUSIBLE_PER_TB:
        return None, "eBay price too good to be true"
    deal = deal_score(kind, per_tb, price, item.get("regular"))
    if per_tb > MAX_PER_TB and deal < MIN_DEAL_SCORE_OVER_CAP:
        return None, "over the $/TB cap with a low deal score"
    perf = perf_score(kind, n)
    # sort key: mostly deal quality, with performance as a tiebreaker
    return {**item, "kind": kind, "tb": tb, "per_tb": per_tb,
            "deal": deal, "perf": perf, "rank": deal * 0.6 + perf * 0.4}, "match"


def evaluate(item):
    return evaluate_reason(item)[0]


# ----------------------------- sources -----------------------------
def fetch_bestbuy():
    if not BESTBUY_KEY:
        print("No BESTBUY_API_KEY set - skipping Best Buy.")
        return []
    searches = ["nvme&search=ssd", "internal&search=ssd", "m.2&search=ssd"]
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
                    "source": "Best Buy", "store": "Best Buy", "posted": None,
                    "rating": p.get("customerReviewAverage"),
                })
        except Exception as e:  # keep going if one source/query fails
            print(f"Best Buy query failed ({s}): {e}")
        time.sleep(0.5)
    return out


def fetch_slickdeals():
    queries = ["nvme ssd", "internal ssd 2tb", "internal ssd 4tb", "sata ssd 2tb"]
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
                posted = None
                try:
                    posted = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
                except Exception:
                    pass
                m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
                if not m:
                    continue
                out.append({
                    "id": f"sd-{guid}",
                    "name": title,
                    "price": float(m.group(1).replace(",", "")),
                    "regular": None,
                    "url": link,
                    "source": "Slickdeals", "store": "", "posted": posted,
                    "rating": None,
                })
        except Exception as e:
            print(f"Slickdeals query failed ({q}): {e}")
        time.sleep(0.5)
    return out


def fetch_reddit(url="https://www.reddit.com/r/buildapcsales/new.rss?limit=100"):
    """r/buildapcsales: deal posts for Amazon, Newegg, Walmart, B&H, Micro Center, etc."""
    out = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for e in root.findall("a:entry", ns):
            title = (e.findtext("a:title", "", ns) or "").strip()
            link_el = e.find("a:link", ns)
            link = link_el.get("href") if link_el is not None else ""
            m = re.search(r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)", title)
            if not m:
                continue
            posted = None
            stamp = e.findtext("a:published", "", ns) or e.findtext("a:updated", "", ns)
            try:
                posted = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
            store = ""
            sm = re.search(r"(?:@|\(|\[)\s*([A-Za-z0-9 .&'-]{2,25})\s*[)\]]?\s*$", title)
            if sm:
                store = sm.group(1).strip()
            out.append({
                "id": f"rd-{e.findtext('a:id', link, ns)}",
                "name": title, "price": float(m.group(1).replace(",", "")),
                "regular": None, "url": link, "source": "r/buildapcsales",
                "store": store, "rating": None, "posted": posted,
            })
    except Exception as ex:
        print(f"Reddit feed failed: {ex}")
    return out


def fetch_google_shopping():
    """Optional: Google Shopping via SerpAPI - covers Amazon, Walmart, Newegg, B&H, etc.
    Uses paid-tier search credits, so it only runs on the scheduled runs flagged SERPAPI_RUN=1."""
    if not (SERPAPI_KEY and SERPAPI_RUN):
        return []
    queries = ["1TB NVMe SSD", "2TB NVMe SSD", "4TB NVMe SSD", "2TB SATA SSD"]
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
                    "source": "Google Shopping", "store": p.get("source", ""), "posted": None,
                    "rating": p.get("rating"),
                })
        except Exception as ex:
            print(f"Google Shopping query failed ({q}): {ex}")
        time.sleep(1)
    return out


def fetch_ebay():
    """Optional: eBay Browse API. Brand-new, fixed-price items from top-rated, high-feedback sellers only."""
    if not (EBAY_ID and EBAY_SECRET):
        return []
    out = []
    try:
        t = requests.post(
            "https://api.ebay.com/identity/v1/oauth2/token",
            auth=(EBAY_ID, EBAY_SECRET),
            data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
            timeout=30,
        )
        t.raise_for_status()
        token = t.json()["access_token"]
    except Exception as ex:
        print(f"eBay login failed: {ex}")
        return []
    for q in ["1TB NVMe SSD", "2TB NVMe SSD", "4TB NVMe SSD", "2TB SATA SSD"]:
        try:
            r = requests.get(
                "https://api.ebay.com/buy/browse/v1/item_summary/search",
                headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
                params={
                    "q": q, "limit": 100, "sort": "price",
                    "filter": "conditionIds:{1000},buyingOptions:{FIXED_PRICE},deliveryCountry:US,"
                              "priceCurrency:USD,price:[40..900]",
                },
                timeout=30,
            )
            r.raise_for_status()
            for p in r.json().get("itemSummaries", []):
                seller = p.get("seller") or {}
                try:
                    pct = float(seller.get("feedbackPercentage", "0"))
                    cnt = int(seller.get("feedbackScore", 0))
                    price = float(p["price"]["value"])
                except Exception:
                    continue
                if pct < EBAY_MIN_FEEDBACK_PCT or cnt < EBAY_MIN_FEEDBACK_COUNT:
                    continue
                if EBAY_REQUIRE_TOP_RATED and not p.get("topRatedBuyingExperience"):
                    continue
                if (p.get("condition") or "").strip().lower() != "new":
                    continue
                # Buy It Now only: skip anything that is, or can become, an auction
                bo = p.get("buyingOptions") or []
                if "FIXED_PRICE" not in bo or "AUCTION" in bo:
                    continue
                ship = 0.0
                opts = p.get("shippingOptions") or []
                if opts and opts[0].get("shippingCost"):
                    try:
                        ship = float(opts[0]["shippingCost"].get("value", 0) or 0)
                    except Exception:
                        ship = 0.0
                out.append({
                    "id": f"eb-{p.get('itemId')}", "name": p.get("title", ""), "price": price + ship,
                    "regular": None, "url": p.get("itemWebUrl", ""), "source": "eBay",
                    "store": f"eBay seller {seller.get('username', '?')} ({pct:g}%, {cnt:,} feedback)",
                    "rating": None, "posted": None,
                })
        except Exception as ex:
            print(f"eBay query failed ({q}): {ex}")
        time.sleep(0.5)
    return out


def is_fresh(item):
    """Deal posts (Slickdeals / Reddit) older than MAX_DEAL_AGE_HOURS are ignored."""
    posted = item.get("posted")
    return posted is None or (time.time() - posted) <= MAX_DEAL_AGE_HOURS * 3600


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
    posted = deal.get("posted")
    if posted:
        when_val = f"<t:{int(posted)}:f> (<t:{int(posted)}:R>)"
        when_name = "Deal went active"
    else:
        ts = int(deal.get("detected", time.time()))
        when_val = f"<t:{ts}:f> (<t:{ts}:R>)"
        when_name = "Live price first seen"
    fields.append({"name": when_name, "value": when_val, "inline": False})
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


def post_text(text):
    print(text)
    if not WEBHOOK:
        return
    try:
        requests.post(WEBHOOK, json={"content": text[:1900]}, timeout=30)
    except Exception as ex:
        print(f"Could not post report: {ex}")


def build_report(stats):
    lines = ["**BACKTEST REPORT** (old deals allowed, seen-list ignored, nothing saved)"]
    for src, c in sorted(stats.items()):
        fetched, matched = c["fetched"], c["match"]
        rejects = [(k, v) for k, v in c.most_common() if k not in ("fetched", "match")]
        why = "; ".join(f"{v} {k}" for k, v in rejects[:4]) or "none"
        lines.append(f"- **{src}**: {fetched} listings, **{matched} matched**. Rejected: {why}")
    if not stats:
        lines.append("- No listings came back from any source. Check your secrets and the Actions log.")
    if QUALITY_MISSES:
        lines.append("\nCheap SSDs skipped for not being on the quality list (is the list too strict?):")
        for per_tb, name, price, src in sorted(QUALITY_MISSES)[:5]:
            lines.append(f"  - ${price:,.0f} (${per_tb:.0f}/TB) {name[:70]} [{src}]")
    if NEAR_MISSES:
        lines.append("\nQuality drives just over your price caps (are they too tight?):")
        for per_tb, name, price, src in sorted(NEAR_MISSES)[:5]:
            lines.append(f"  - ${price:,.0f} (${per_tb:.0f}/TB) {name[:70]} [{src}]")
    return "\n".join(lines)


def main():
    seen = {} if BACKTEST else load_seen()
    items = fetch_bestbuy() + fetch_slickdeals() + fetch_reddit() + fetch_google_shopping() + fetch_ebay()
    if BACKTEST:  # also pull the last month of r/buildapcsales SSD posts
        items += fetch_reddit("https://www.reddit.com/r/buildapcsales/search.rss"
                              "?q=ssd&restrict_sr=on&sort=new&t=month&limit=100")
    print(f"Fetched {len(items)} listings")

    if BACKTEST:
        fresh = items  # keep old posts on purpose
    else:
        fresh = [it for it in items if is_fresh(it)]
        print(f"{len(items) - len(fresh)} old deal posts ignored")

    stats, deals = {}, {}
    for it in fresh:
        c = stats.setdefault(it.get("source", "?"), Counter())
        c["fetched"] += 1
        d, reason = evaluate_reason(it)
        c[reason] += 1
        if d:
            deals[d["id"]] = d
    print(f"{len(deals)} match your criteria")

    now = time.time()
    if BACKTEST:
        post_text(build_report(stats))
        top = sorted(deals.values(), key=lambda d: d["rank"], reverse=True)[:MAX_BACKTEST_ALERTS]
        for d in top:
            d["detected"] = now
            d["name"] = "[BACKTEST] " + d["name"]
            post_to_discord(d)
            time.sleep(1)
        print("Backtest finished - nothing was saved to seen.json.")
        return

    new = [d for d in deals.values() if is_new(d, seen)]
    new.sort(key=lambda d: d["rank"], reverse=True)
    print(f"{len(new)} are new")

    for d in new[:MAX_ALERTS_PER_RUN]:
        d["detected"] = now
        if post_to_discord(d):
            seen[d["id"]] = d["price"]
        time.sleep(1)
    save_seen(seen)


if __name__ == "__main__":
    main()
