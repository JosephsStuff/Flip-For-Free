"""Market price check: what similar items are listed for on eBay right now, and what you've sold this for before.

Live comps come from eBay's Browse API (the active listings Terapeak also shows), searched with your own eBay app
keys. eBay doesn't offer other sellers' sold prices to apps like this (its Marketplace Insights API is for big
partners only, and Terapeak has no API), so "sold" here means your own sales history.

Used by the relist automation's "Match the market" price mode, which can raise prices as well as lower them, always
within the limits you set (floor, cost, biggest change per relist).
"""
import json
import re
import statistics
from datetime import datetime, timedelta, timezone

import markets
from db import now_iso, write_lock

CACHE_HOURS = 24
MIN_COMPS = 5
SEARCH_LIMIT = 50

# Words that say nothing about what the item is (they'd only narrow the search to other sellers' wording)
FILLER = {
    "free", "post", "postage", "p&p", "pp", "fast", "quick", "uk", "delivery", "dispatch", "shipping", "ship",
    "l@@k", "look", "wow", "bargain", "cheap", "genuine", "authentic", "official", "brand", "great", "good",
    "excellent", "condition", "used", "new", "boxed", "box", "with", "and", "the", "for", "of", "in", "a", "an",
    "to", "x", "&", "-", "/", "+", "item", "items", "sale", "offers", "offer", "bundle", "job", "lot", "joblot",
    "tested", "working", "works", "fully", "vgc", "bnib", "bnwt", "rare", "vintage", "retro",
}


def keywords(title: str, limit: int = 8) -> list[str]:
    """The words that identify the item, in order: 'Samsung 870 EVO 1TB SSD SATA - FREE POST' ->
    ['samsung', '870', 'evo', '1tb', 'ssd', 'sata']."""
    out = []
    for w in re.split(r"[\s,;:|()\[\]{}\"'!?*]+", (title or "").lower()):
        w = w.strip(".-/#~")
        if len(w) < 2 and not w.isdigit():
            continue
        if w in FILLER or w in out:
            continue
        out.append(w)
    return out[:limit]


def _relevance(words: list[str], title: str) -> float:
    t = (title or "").lower()
    if not words:
        return 0.0
    return sum(1 for w in words if w in t) / len(words)


def _total(c: dict) -> float | None:
    """What a buyer pays for a comp: price plus the cheapest postage it shows."""
    try:
        price = float(c["price"]["value"])
    except (KeyError, TypeError, ValueError):
        return None
    ship = 0.0
    opts = c.get("shippingOptions") or []
    costs = []
    for o in opts:
        try:
            costs.append(float((o.get("shippingCost") or {}).get("value", 0)))
        except (TypeError, ValueError):
            pass
    if costs:
        ship = min(costs)
    return round(price + ship, 2)


def _country() -> str:
    return markets.site_id().split("_", 1)[1]


def search(client, words: list[str], condition_id: str | None = None, category_id: str | None = None) -> list[dict]:
    """Active fixed-price listings like yours, in your country and currency."""
    filters = ["buyingOptions:{FIXED_PRICE}", f"itemLocationCountry:{_country()}",
               f"priceCurrency:{markets.SITES[markets.site_id()]['currency']}"]
    if condition_id:
        filters.append(f"conditionIds:{{{condition_id}}}")
    params = {"q": " ".join(words), "limit": SEARCH_LIMIT, "filter": ",".join(filters)}
    if category_id:
        params["category_ids"] = category_id
    data = client.browse_search(params)
    return data.get("itemSummaries") or []


def analyse(words: list[str], raw: list[dict], own_ids: set[str]) -> dict:
    """Keep close matches, drop your own listings and outliers, and work out the typical price."""
    comps = []
    for c in raw:
        lid = str(c.get("legacyItemId") or ((c.get("itemId") or "").split("|") + ["", ""])[1])
        if lid in own_ids:
            continue
        total = _total(c)
        rel = _relevance(words, c.get("title"))
        if total is None or rel < 0.6:
            continue
        comps.append({"title": c.get("title"), "total": total, "price": float(c["price"]["value"]),
                      "condition": c.get("condition"), "url": c.get("itemWebUrl"), "relevance": round(rel, 2),
                      "image": (c.get("image") or {}).get("imageUrl"), "id": lid})
    comps.sort(key=lambda c: c["total"])
    totals = [c["total"] for c in comps]
    kept = totals
    if len(totals) >= 4:
        q1, _, q3 = statistics.quantiles(totals, n=4)
        iqr = q3 - q1
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        kept = [t for t in totals if lo <= t <= hi]
        for c in comps:
            c["outlier"] = not (lo <= c["total"] <= hi)
    stats = {"count": len(kept), "found": len(raw), "matched": len(comps)}
    if kept:
        stats.update(median=round(statistics.median(kept), 2), low=min(kept), high=max(kept))
        if len(kept) >= 4:
            q = statistics.quantiles(kept, n=4)
            stats.update(p25=round(q[0], 2), p75=round(q[2], 2))
    return {"stats": stats, "comps": comps}


def own_sold(conn, listing: dict) -> dict:
    """Your own sales of the same item (by inventory record, else exact title) in the last year."""
    since = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")
    if listing.get("item_id"):
        rows = conn.execute("""SELECT item_price, quantity, delivery_charged, sold_at FROM sales
                               WHERE item_id=? AND sold_at>=? AND COALESCE(status,'') NOT IN ('cancelled', 'refunded')""",
                            (listing["item_id"], since)).fetchall()
    else:
        rows = []
    if not rows:
        rows = conn.execute("""SELECT item_price, quantity, delivery_charged, sold_at FROM sales
                               WHERE lower(title)=lower(?) AND sold_at>=? AND COALESCE(status,'') NOT IN ('cancelled', 'refunded')""",
                            (listing.get("title") or "", since)).fetchall()
    prices = [(r["item_price"] or 0) / max(r["quantity"] or 1, 1) for r in rows if r["item_price"]]
    out = {"count": len(prices)}
    if prices:
        out.update(median=round(statistics.median(prices), 2), last=max(rows, key=lambda r: r["sold_at"])["sold_at"])
    return out


def check(conn, listing: dict, client=None, refresh: bool = False, fetch: bool = True) -> dict | None:
    """The market check for one listing, cached for a day. fetch=False only reads the cache."""
    lid = listing["legacy_item_id"]
    row = conn.execute("SELECT data, checked_at FROM price_checks WHERE legacy_item_id=?", (lid,)).fetchone()
    if row and not refresh:
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"].replace("Z", "+00:00"))
            if age < timedelta(hours=CACHE_HOURS):
                return json.loads(row["data"])
        except ValueError:
            pass
    if not fetch:
        return None
    import crosslist
    if crosslist._demo():
        result = _demo_check(conn, listing)
    else:
        from ebay_api import EbayClient
        client = client or EbayClient()
        details = {}
        try:
            details = crosslist.listing_details(conn, listing)
        except Exception:  # noqa: BLE001 - search by title alone if eBay won't give the details
            details = {}
        words = keywords(listing.get("title"))
        own_ids = {r[0] for r in conn.execute("SELECT legacy_item_id FROM listings")}
        raw = search(client, words, details.get("condition_id"), details.get("category_id"))
        if len(raw) < MIN_COMPS and details.get("condition_id"):
            raw = search(client, words, None, details.get("category_id"))          # widen: any condition
        result = analyse(words, raw, own_ids)
        result.update(query=" ".join(words), condition=details.get("condition"),
                      your_postage=details.get("postage"))
    result["own_sold"] = own_sold(conn, listing)
    result["checked_at"] = now_iso()
    with write_lock():
        conn.execute("INSERT INTO price_checks(legacy_item_id, data, checked_at) VALUES (?,?,?) "
                     "ON CONFLICT(legacy_item_id) DO UPDATE SET data=excluded.data, checked_at=excluded.checked_at",
                     (lid, json.dumps(result), result["checked_at"]))
        conn.commit()
    return result


def suggest(listing: dict, result: dict | None, cfg: dict, floor: float) -> tuple[float | None, str]:
    """(new price or None to keep it, reason). Aims at the market median plus your offset, moves at most
    max_change_pct per relist, only goes up if allowed, and never below the floor."""
    cur = listing.get("price") or 0
    stats = (result or {}).get("stats") or {}
    if not result or stats.get("count", 0) < MIN_COMPS or not stats.get("median"):
        n = stats.get("count", 0)
        return None, f"only {n} similar listing{'s' if n != 1 else ''} found, so the price wasn't changed by the market"
    postage = (result.get("your_postage") or 0)
    target = stats["median"] * (1 + (cfg.get("market_offset_pct") or 0) / 100) - postage
    step = (cfg.get("max_change_pct") or 15) / 100
    lo, hi = cur * (1 - step), cur * (1 + step) if cfg.get("allow_increase", True) else cur
    new = round(min(max(target, lo), hi), 2)
    new = max(new, floor)
    why = (f"market median {markets.money(stats['median'])} from {stats['count']} similar listings"
           + (f", your postage {markets.money(postage)}" if postage else ""))
    if abs(new - cur) < max(0.5, cur * 0.01):
        return None, why + ": already in line"
    return new, why


def _demo_check(conn, listing: dict) -> dict:
    """Believable fake comps for the demo and showcase (no eBay calls)."""
    import random
    rnd = random.Random(listing["legacy_item_id"])
    base = (listing.get("price") or 10) * rnd.uniform(0.85, 1.2)
    words = keywords(listing.get("title"))
    raw = []
    for i in range(rnd.randint(8, 20)):
        p = round(base * rnd.uniform(0.75, 1.3), 2)
        raw.append({"legacyItemId": f"9{rnd.randint(10**10, 10**11)}", "title": f"{listing.get('title')} ({i + 1})",
                    "price": {"value": str(p)}, "shippingOptions": [{"shippingCost": {"value": rnd.choice(["0", "2.99", "3.50"])}}],
                    "condition": rnd.choice(["Used", "Very Good", "Good"]), "itemWebUrl": "https://www.ebay.co.uk/"})
    out = analyse(words, raw, set())
    out.update(query=" ".join(words), condition="Used", your_postage=0, demo=True)
    return out
