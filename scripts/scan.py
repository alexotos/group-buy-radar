#!/usr/bin/env python3
"""Group Buy Radar scanner.

Reads vendors.json and data.json, fetches each vendor's Shopify products.json
feed, and writes candidates.json: products that look like group buys,
pre-orders, interest checks or coming-soon launches and aren't on the Radar
yet, plus photos for Radar items that lack one, extra vendors for items
already on the Radar, and the vendors whose feed couldn't be read.

It never edits data.json: deciding what goes on the Radar is left to the
reviewer (Claude), who opens product pages only for real candidates.

Usage:
  python3 scripts/scan.py                 # since data.json "updated" - 1 day
  python3 scripts/scan.py --days 90       # full pass
  python3 scripts/scan.py --only novelkeys.com,kbdfans.com
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; GroupBuyRadar/1.0)"
LIMIT = 250
TIMEOUT = 25

KW = re.compile(
    r"group[\s-]?buy|\bgb\b|\[gb\]|pre[\s-]?order|\bpo\b|interest[\s-]?check|\[ic\]|\bic\b"
    r"|coming[\s-]?soon|in[\s-]?production", re.I)
SOON = re.compile(r"coming[\s-]?soon|interest[\s-]?check|\[ic\]|\bic\b", re.I)
ADDON = re.compile(r"add[\s-]?ons?\b|accessor|spare|extras?\b|\bparts?\b|\bpcbs?\b|\bplates?\b|weights?\b|foam|stabili[sz]er|cable|\bkabel|c[aâ]ble", re.I)
NOISE = re.compile(r"keyboard|tastatur|custom|kit|barebones?|keycaps?|keycap set|\bset\b|abs|pbt|double[\s-]?shot|doubleshot|\bmx\b|\balps\b|\buk\b|\biso\b|\bansi\b|edition|\bcyl\b", re.I)
DONE = re.compile(r"complete|ended|closed|fulfilled|shipped|in[\s-]?stock", re.I)
MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
DATE = re.compile(
    rf"\b\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}\b|\b{MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTHS}|\b\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?\b", re.I)
# Shops whose pre-orders are skipped unless another shop also carries the product
# (Prototypist keeps extras for sets already in production listed for months).
PREORDER_SKIP = {"Prototypist"}
GB_IC = re.compile(r"group[\s-]?buy|\bgb\b|\[gb\]|interest[\s-]?check|\[ic\]|\bic\b", re.I)
DATE_CTX = re.compile(r"start|begin|open|end|clos|run|until|till|through|deadline|ship|eta|fulfil", re.I)


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def norm_img(src):
    if not src:
        return None
    if src.startswith("//"):
        src = "https:" + src
    src = re.sub(r"^http://", "https://", src)
    p = urllib.parse.urlsplit(src)
    path = re.sub(r"_(\d+x\d*|\d*x\d+)(?=\.[a-z0-9]+$)", "", p.path, flags=re.I)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if k not in ("width", "height", "crop")]
    q.append(("width", "700"))
    return urllib.parse.urlunsplit((p.scheme, p.netloc, path, urllib.parse.urlencode(q), ""))


def norm_name(s):
    s = s.lower()
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", s)
    s = re.sub(r"group[\s-]?buy|pre[\s-]?order|interest check|coming soon|keycaps?|keycap set|set|kit|\bgb\b|\bic\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def similar(a, b):
    """Same product name: equal, or one contains the other and they're close in length."""
    if not a or not b or min(len(a), len(b)) < 5:
        return False
    return a == b or ((a in b or b in a) and min(len(a), len(b)) / max(len(a), len(b)) >= 0.6)


def group_key(title):
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)|[\u2013\u2014-]\s.*$", " ", title.lower())
    t = re.sub(r"group[\s-]?buy|pre[\s-]?order|interest check|coming soon|\bgb\b|\bic\b", " ", t)
    return re.sub(r"[^a-z0-9]+", "", NOISE.sub(" ", t))


def host(u):
    return urllib.parse.urlsplit(u).netloc.lower().removeprefix("www.")


def handle_of(u):
    m = re.search(r"/products/([^/?#]+)", u)
    return urllib.parse.unquote(m.group(1)).lower() if m else None


def text_of(body):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body or "", flags=re.S | re.I)
    t = re.sub(r"<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", t, flags=re.I)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"[ \t\xa0]+", " ", t)


def date_hints(body):
    out = []
    for line in re.split(r"[\n.;]", text_of(body)):
        line = line.strip()
        if 6 < len(line) < 220 and DATE.search(line) and DATE_CTX.search(line):
            if line not in out:
                out.append(line)
        if len(out) == 4:
            break
    return out


PAGE_CTX = re.compile(r"group[\s-]?buy|pre[\s-]?order|\bgb\b|start|begin|open|end|clos|until|through|deadline|last day|ship|eta|arriv|deliver|fulfil", re.I)


def page_hints(url):
    """Date sentences from the product page itself: many shops show GB dates in theme sections or
    metafields that aren't in the feed's description."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            t = r.read().decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return None
    out = []
    # Some shops (e.g. Mode Designs) only put the ship date in a script as a Unix timestamp.
    stamps = sorted({int(x) for x in re.findall(r'[Ee]stimatedShipDate = "(\d{9,11})"', t)})
    if stamps:
        days = sorted({dt.datetime.fromtimestamp(x, dt.timezone.utc).date().isoformat() for x in stamps})
        out.append("Estimated ship date (from page data): " + ", ".join(days[:3]))
    t = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", t, flags=re.S | re.I)
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))
    for m in DATE.finditer(t):
        s = t[max(0, m.start() - 90):m.end() + 40].strip()
        if PAGE_CTX.search(s) and not re.search(r"©|copyright|meetup|briefing|new arrival|reviews?\b", s, re.I):
            if not any(s[20:60] in o for o in out):
                out.append(s)
        if len(out) == 4:
            break
    return out


def price_of(p):
    prices = []
    for v in p.get("variants") or []:
        try:
            x = float(v.get("price") or 0)
        except ValueError:
            continue
        if x > 0:
            prices.append(x)
    return f"{min(prices):.2f}" if prices else None


def tags_of(p):
    t = p.get("tags") or []
    return [x.strip() for x in (t.split(",") if isinstance(t, str) else t) if x.strip()]


def scan_vendor(v):
    url = f"https://{v['d']}/products.json?limit={LIMIT}"
    try:
        data = fetch_json(url)
        prods = data.get("products")
        if not isinstance(prods, list):
            return v, None, "no products list (probably not Shopify)"
        # Shops that keep group buys open as pre-orders for months (e.g. Unikeys) list them in
        # dedicated collections: everything there is treated as a group buy / pre-order, whatever its age.
        gb = set()
        for c in v.get("gb_collections") or []:
            try:
                cp = fetch_json(f"https://{v['d']}/collections/{c}/products.json?limit={LIMIT}").get("products") or []
            except Exception:  # noqa: BLE001
                continue
            gb |= {(x.get("handle") or "").lower() for x in cp}
            have = {(x.get("handle") or "").lower() for x in prods}
            prods = prods + [x for x in cp if (x.get("handle") or "").lower() not in have]
        for x in prods:
            x["_gb"] = (x.get("handle") or "").lower() in gb
        return v, prods, None
    except urllib.error.HTTPError as e:
        return v, None, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return v, None, f"{type(e).__name__}: {str(e)[:120]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, help="look back this many days (default: since data.json updated - 1)")
    ap.add_argument("--only", help="comma-separated domains to scan")
    ap.add_argument("--tier", type=int, help="only this tier")
    ap.add_argument("--out", default="candidates.json")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()

    vendors = json.load(open("vendors.json", encoding="utf-8"))["vendors"]
    radar = json.load(open("data.json", encoding="utf-8"))
    if a.only:
        want = {d.strip().lower().removeprefix("www.") for d in a.only.split(",")}
        vendors = [v for v in vendors if host("https://" + v["d"]) in want]
    if a.tier:
        vendors = [v for v in vendors if v.get("tier") == a.tier]

    today = dt.datetime.now(dt.timezone.utc).date()
    if a.days:
        since = today - dt.timedelta(days=a.days)
    else:
        since = dt.date.fromisoformat(radar.get("updated", str(today))) - dt.timedelta(days=1)

    kw_days = a.days if a.days else 14
    kw_since = min(since, today - dt.timedelta(days=kw_days))

    known = {}  # (host, handle) -> item id
    names = {}  # normalized name -> item id
    for it in radar["items"]:
        names[norm_name(it["name"])] = it["id"]
        names[group_key(it["name"])] = it["id"]
        for vv in it.get("vendors", []):
            h = handle_of(vv.get("u", ""))
            if h:
                known[(host(vv["u"]), h)] = it["id"]
    by_id = {it["id"]: it for it in radar["items"]}

    res = {"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "since": str(since), "keyword_since": None, "vendors_total": len(vendors), "vendors_ok": 0,
           "failed": [], "candidates": [], "extra_vendors": [], "img_fill": [],
           "recent_other": [], "gone": []}

    with cf.ThreadPoolExecutor(a.workers) as ex:
        results = list(ex.map(scan_vendor, vendors))

    for v, prods, err in results:
        if err:
            res["failed"].append({"n": v["n"], "d": v["d"], "error": err})
            continue
        res["vendors_ok"] += 1
        h = host("https://" + v["d"])
        seen = set()
        other = 0
        for p in prods:
            handle = (p.get("handle") or "").lower()
            seen.add(handle)
            title = p.get("title") or ""
            tags = tags_of(p)
            pub = (p.get("published_at") or p.get("created_at") or "")[:10]
            purl = f"https://{v['d']}/products/{p.get('handle')}"
            img = norm_img(((p.get("images") or [{}])[0] or {}).get("src"))
            blob = " ".join([title, handle.replace("-", " "), " ".join(tags)])
            kid = known.get((h, handle))
            if kid:
                if img and not by_id[kid].get("img"):
                    res["img_fill"].append({"id": kid, "img": img, "from": purl})
                continue
            gbc = bool(p.get("_gb"))
            kw = gbc or bool(KW.search(blob))
            done = bool(DONE.search(" ".join(tags))) and not re.search(r"pre[\s-]?order|group[\s-]?buy\s*(live|open)", " ".join(tags), re.I)
            recent = pub >= str(since)
            soon = bool(SOON.search(blob))
            available = any(x.get("available") for x in p.get("variants") or [])
            if not available and not soon:
                continue
            if not soon and not price_of(p):  # $0.00 placeholder pages (e.g. colorway/layout pickers)
                continue
            if ADDON.search(title) and not re.search(r"group[\s-]?buy|\bgb\b|pre[\s-]?order", title, re.I):
                continue
            if done or not (kw or recent):
                continue
            match = None
            for nn in (norm_name(title), group_key(title)):
                match = match or next((iid for n, iid in names.items() if similar(n, nn)), None)
            entry = {"vendor": v["n"], "r": v.get("r"), "title": title, "url": purl,
                     "published": pub, "new": recent, "tags": tags[:12], "img": img}
            if match and v["n"] in {x["n"] for x in by_id[match].get("vendors", [])}:
                continue
            if not match and not (recent or gbc or pub >= str(kw_since)):
                continue
            if match:
                entry["item_id"] = match
                res["extra_vendors"].append(entry)
                continue
            if not kw:
                if other < 15:
                    res["recent_other"].append({"vendor": v["n"], "title": title, "url": purl, "published": pub})
                    other += 1
                continue
            entry["price_raw"] = price_of(p)  # number in the shop's currency, no symbol
            entry["date_hints"] = date_hints(p.get("body_html"))
            res["candidates"].append(entry)
        if len(prods) < LIMIT:  # complete feed: report Radar items no longer listed
            for (kh, kh_handle), iid in known.items():
                if kh == h and kh_handle not in seen:
                    res["gone"].append({"id": iid, "vendor": v["n"], "handle": kh_handle})

    # Group the same product across shops: one entry per product, many vendors.
    groups = {}
    for c in res["candidates"]:
        k = group_key(c["title"]) or c["url"]
        hit = next((g for gk, g in groups.items() if similar(k, gk)), None)
        if hit is None:
            hit = groups.setdefault(k, {"name": c["title"], "new": False, "published": c["published"],
                                        "img": c["img"], "date_hints": [], "vendors": []})
        hit["new"] = hit["new"] or c["new"]
        hit["published"] = max(hit["published"], c["published"])
        hit["img"] = hit["img"] or c["img"]
        for d in c["date_hints"]:
            if d not in hit["date_hints"] and len(hit["date_hints"]) < 4:
                hit["date_hints"].append(d)
        hit["vendors"].append({k2: c[k2] for k2 in ("vendor", "r", "title", "url", "price_raw", "published", "tags")})
    groups = {k: g for k, g in groups.items()
              if not (all(x["vendor"] in PREORDER_SKIP for x in g["vendors"])
                      and not any(GB_IC.search(x["title"] + " " + " ".join(x["tags"])) for x in g["vendors"]))}
    jobs = [(g, x) for g in groups.values() for x in g["vendors"][:3]]
    with cf.ThreadPoolExecutor(a.workers) as ex:
        for (g, x), hints in zip(jobs, ex.map(lambda j: page_hints(j[1]["url"]), jobs)):
            if hints:
                x["page_hints"] = hints
    res["no_end_dates"] = []
    scanned = {host("https://" + v["d"]) for v in vendors}
    todo = [(it, vv) for it in radar["items"] if not it.get("end")
            for vv in it.get("vendors", []) if host(vv.get("u", "")) in scanned and "/products/" in vv.get("u", "")]
    with cf.ThreadPoolExecutor(a.workers) as ex:
        found = {}
        for (it, vv), hints in zip(todo, ex.map(lambda j: page_hints(j[1]["u"]), todo)):
            if hints:
                found.setdefault(it["id"], []).append({"vendor": vv["n"], "url": vv["u"], "page_hints": hints})
    res["no_end_dates"] = [{"id": k, "vendors": v} for k, v in found.items()]
    res["candidates"] = sorted(groups.values(), key=lambda g: (len(g["vendors"]), g["published"]), reverse=True)
    res["keyword_since"] = str(kw_since)
    res["candidates"].sort(key=lambda c: not c["new"])
    json.dump(res, open(a.out, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    print(f"{res['vendors_ok']}/{res['vendors_total']} vendors ok, {len(res['candidates'])} candidates, "
          f"{len(res['extra_vendors'])} extra vendors, {len(res['img_fill'])} photos, {len(res['failed'])} failed",
          file=sys.stderr)


if __name__ == "__main__":
    main()
