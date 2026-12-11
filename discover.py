#!/usr/bin/env python3
"""Pokemon TCG retailer discovery for munchlaxbot.

Finds new online retailers, tests https://DOMAIN/products.json?limit=1, classifies them,
keeps a persistent registry in ./data, and writes data/approved_stores.json -- a plain list
of store root URLs that bot.py appends to SHOPIFY_STORES (see the 6-line patch in bot.py).

Run:   python discover.py                 # one discovery pass
       python discover.py --approve DOMAIN   # promote a pending store
       python discover.py --reject DOMAIN    # remove a store from the bot's list
       python discover.py --status

Search needs an API (BRAVE_API_KEY and/or GOOGLE_CSE_KEY + GOOGLE_CSE_ID). Scraping search-engine
HTML is against their terms, so it is not done. Without a key the link-crawl, seed-page and
manual-domain sources still work.
"""
import argparse, ast, json, os, random, re, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
BOT_FILE = ROOT / "bot.py"

# ---- tunables (env overrides) -------------------------------------------------------------
def _i(name, default): return int(os.getenv(name, default))

QUERIES_PER_RUN = _i("DISCOVERY_QUERIES_PER_RUN", 7)
MAX_TEST_PER_RUN = _i("DISCOVERY_MAX_TEST", 40)       # new domains tested per run
MAX_RECHECK_PER_RUN = _i("DISCOVERY_MAX_RECHECK", 10)
CRAWL_PER_RUN = _i("DISCOVERY_CRAWL_PER_RUN", 4)      # known stores whose outbound links are scanned
MONTHLY_SEARCH_CAP = _i("DISCOVERY_MONTHLY_SEARCH_CAP", 900)  # Brave free tier = 1000/month; stop before it
MAX_APPROVED = _i("DISCOVERY_MAX_APPROVED", 40)       # cap on discovered stores handed to the bot
RUN_BUDGET_SEC = _i("DISCOVERY_BUDGET_SEC", 780)
MIN_POKEMON_PRODUCTS = _i("DISCOVERY_MIN_POKEMON", 5)
MIN_SEALED_PRODUCTS = _i("DISCOVERY_MIN_SEALED", 2)
HOST_DELAY = 2.0                                      # seconds between requests to one host
GLOBAL_DELAY = 1.0
APPROVED_CURRENCIES = {"USD"}  # bot compares raw prices to USD limits, so non-USD stores would misfire
UA = "PKMNDiscoveryBot/1.0 (+https://github.com/smaronalt/munchlaxbot)"

POKE = re.compile(r"pok.{1,2}mon", re.I)
SEALED = re.compile(r"booster|elite trainer|\betb\b|display|collection box|bundle|\btin\b|premium collection|blister", re.I)

GENERAL_QUERIES = [
    "pokemon tcg online store", "buy pokemon booster box online", "pokemon sealed product shop usa",
    "japanese pokemon booster box buy", "korean pokemon booster box buy", "japanese pokemon cards sealed shop",
    "pokemon card shop ships to usa", "independent trading card game store online pokemon",
    "tcg singles and sealed online store pokemon magic yugioh", "pokemon booster pack online shop in stock",
    "japanese pokemon card imports store", "pokemon elite trainer box in stock online",
]
SETS_EN = ["Prismatic Evolutions", "Surging Sparks", "Stellar Crown", "Twilight Masquerade", "Temporal Forces",
           "Paldean Fates", "Obsidian Flames", "Crown Zenith", "Scarlet & Violet 151", "Paradox Rift"]
SETS_JP = ["Shiny Treasure ex", "Terastal Festival ex", "Stellar Miracle", "Super Electric Breaker", "Battle Partners",
           "Night Wanderer", "Mask of Change", "Cyber Judge", "Wild Force", "Crimson Haze", "Raging Surf",
           "Clay Burst", "Snow Hazard", "Triplet Beat", "Ancient Roar", "Future Flash"]
TEMPLATES_EN = ["{} booster box", "{} pokemon sealed in stock", "{} elite trainer box buy"]
TEMPLATES_JP = ["{} japanese booster box", "{} pokemon box buy", "{} japanese pokemon sealed shop"]

BLOCKED = {  # marketplaces, big-box, social, news/wikis, infra. Matched as domain or any subdomain.
    "amazon.com", "ebay.com", "walmart.com", "target.com", "bestbuy.com", "gamestop.com", "costco.com",
    "tcgplayer.com", "cardmarket.com", "mercari.com", "etsy.com", "aliexpress.com", "alibaba.com", "temu.com",
    "shein.com", "facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com", "youtube.com",
    "reddit.com", "discord.com", "discord.gg", "pinterest.com", "google.com", "bing.com", "duckduckgo.com",
    "wikipedia.org", "fandom.com", "bulbapedia.net", "serebii.net", "pokemon.com", "pokellector.com",
    "pricecharting.com", "shopify.com", "apple.com", "paypal.com", "stripe.com", "klaviyo.com",
    "cloudflare.com", "github.com", "linkedin.com", "medium.com", "wordpress.com", "blogspot.com", "tumblr.com",
    "yelp.com", "trustpilot.com", "ign.com", "polygon.com", "kotaku.com", "gamespot.com", "dexerto.com",
    "pokebeach.com", "limitlesstcg.com", "tcgcollector.com", "mapquest.com", "goo.gl", "bit.ly", "w3.org",
    "googleusercontent.com", "gstatic.com", "googleapis.com", "mailchimp.com", "yotpo.com", "judge.me",
    "shopifycdn.com", "klarna.com", "afterpay.com", "affirm.com", "ebayimg.com", "snapchat.com", "twitch.tv",
}

# ---- small helpers ------------------------------------------------------------------------
def today(): return date.today().isoformat()
def now_iso(): return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_domain(x):
    x = x.strip().lower()
    if "//" not in x:
        x = "//" + x
    return (urlparse(x).hostname or "").rstrip(".").removeprefix("www.")


def is_blocked(domain):
    return not domain or "." not in domain or any(domain == b or domain.endswith("." + b) for b in BLOCKED)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def save_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False, sort_keys=False))
    tmp.replace(path)


def read_lines(path):
    try:
        return [l.strip() for l in Path(path).read_text().splitlines() if l.strip() and not l.startswith("#")]
    except Exception:
        return []


def bot_domains():
    """Domains already in bot.py's SHOPIFY_STORES (read statically; bot.py is never imported or modified)."""
    try:
        tree = ast.parse(BOT_FILE.read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "SHOPIFY_STORES" for t in node.targets):
                return {norm_domain(u) for u in ast.literal_eval(node.value)}
    except Exception:
        pass
    return set()


# ---- polite HTTP --------------------------------------------------------------------------
class Http:
    BLOCK_CODES = {401, 403, 429, 503}

    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.last, self.robots = {}, {}

    def _wait(self, host):
        gap = HOST_DELAY - (time.time() - self.last.get(host, 0))
        if gap > 0:
            time.sleep(gap)
        self.last[host] = time.time()

    def allowed(self, url):
        host = urlparse(url).netloc
        if host not in self.robots:
            rp = RobotFileParser()
            try:
                self._wait(host)
                r = self.s.get(f"https://{host}/robots.txt", timeout=15)
                if r.status_code >= 500:
                    rp = None                      # server trouble: don't guess, skip this run
                elif r.status_code >= 400:
                    rp.parse([])                   # no robots.txt (or unreadable): nothing disallowed
                else:
                    rp.parse(r.text.splitlines())
            except requests.RequestException:
                rp = None
            self.robots[host] = rp
        rp = self.robots[host]
        return bool(rp and rp.can_fetch(UA, url))

    def get(self, url, **kw):
        """-> (response or None, error string or None). Never retries or works around blocks."""
        self._wait(urlparse(url).netloc)
        try:
            r = self.s.get(url, timeout=20, **kw)
        except requests.exceptions.SSLError:
            return None, "ssl_error"
        except requests.exceptions.ConnectionError:
            return None, "unreachable"
        except requests.RequestException as e:
            return None, type(e).__name__
        if r.status_code in self.BLOCK_CODES or "cf-mitigated" in r.headers:
            return r, "blocked"
        return r, None


# ---- discovery sources --------------------------------------------------------------------
def build_queries():
    qs = list(GENERAL_QUERIES)
    qs += [t.format(s) for s in SETS_EN for t in TEMPLATES_EN]
    qs += [t.format(s) for s in SETS_JP for t in TEMPLATES_JP]
    qs += read_lines(DATA / "queries.txt")  # your own extra queries, one per line
    return list(dict.fromkeys(qs))


def pick_queries(state, n):
    """Oldest/never-run first, with a bonus for queries that previously surfaced new domains."""
    stats = state.setdefault("queries", {})
    def score(q):
        st = stats.get(q)
        if not st:
            return 10_000 + random.random()
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(st["last_run"])).total_seconds() / 3600
        return age * (1 + st.get("new_domains", 0)) + random.random()
    return sorted(build_queries(), key=score, reverse=True)[:n]


def search(http, q, page):
    """Search APIs only. Returns result URLs."""
    urls = []
    brave, gkey, gcx = os.getenv("BRAVE_API_KEY"), os.getenv("GOOGLE_CSE_KEY"), os.getenv("GOOGLE_CSE_ID")
    try:
        if brave:
            time.sleep(1.1)
            r = http.s.get("https://api.search.brave.com/res/v1/web/search", timeout=20,
                           params={"q": q, "count": 20, "offset": page, "country": "us"},
                           headers={"X-Subscription-Token": brave, "Accept": "application/json"})
            if r.ok:
                urls += [x["url"] for x in r.json().get("web", {}).get("results", [])]
            else:
                print(f"brave {r.status_code} for '{q}'")
        if gkey and gcx:
            time.sleep(1.1)
            r = http.s.get("https://www.googleapis.com/customsearch/v1", timeout=20,
                           params={"key": gkey, "cx": gcx, "q": q, "start": 1 + 10 * page, "gl": "us"})
            if r.ok:
                urls += [x["link"] for x in r.json().get("items", [])]
            else:
                print(f"google cse {r.status_code} for '{q}'")
    except Exception as e:
        print(f"search failed '{q}': {e}")
    return urls


LINK_RE = re.compile(r"""href=["'](https?://[^"'#\s>]+)""", re.I)


def outbound_domains(http, page_url):
    if not http.allowed(page_url):
        return set()
    r, err = http.get(page_url)
    if err or r is None or not r.ok:
        return set()
    own = norm_domain(page_url)
    found = {norm_domain(u) for u in LINK_RE.findall(r.text)}
    return {d for d in found if d != own and not is_blocked(d)}


def gather_candidates(http, state, known, deadline):
    cands = {}  # domain -> source

    def offer(domain, source):
        if domain and not is_blocked(domain) and domain not in known and domain not in cands:
            cands[domain] = source

    for d in read_lines(DATA / "manual_domains.txt"):
        offer(norm_domain(d), "manual")

    month = date.today().strftime("%Y-%m")
    usage = state.setdefault("search_usage", {})
    if "month" not in usage or usage["month"] != month:
        usage.clear(); usage.update(month=month, count=0)
    for q in pick_queries(state, QUERIES_PER_RUN):
        if time.time() > deadline:
            break
        if usage["count"] >= MONTHLY_SEARCH_CAP:
            print(f"monthly search cap reached ({usage['count']}); skipping search this run")
            break
        usage["count"] += 1
        st = state["queries"].setdefault(q, {"runs": 0, "new_domains": 0, "last_run": now_iso()})
        before = len(cands)
        for u in search(http, q, st["runs"] % 5):   # go one result page deeper each time a query is reused
            offer(norm_domain(u), "search")
        st["runs"] += 1
        st["last_run"] = now_iso()
        st["new_domains"] += len(cands) - before

    for page in read_lines(DATA / "seed_pages.txt"):  # directories / community lists you trust
        if time.time() > deadline:
            break
        for d in outbound_domains(http, page):
            offer(d, "directory")

    crawled = state.setdefault("crawled", {})        # outbound links from known retailers
    pool = sorted(known_store_hosts(), key=lambda d: crawled.get(d, ""))
    for d in pool[:CRAWL_PER_RUN]:
        if time.time() > deadline:
            break
        for out in outbound_domains(http, f"https://{d}/"):
            offer(out, "link_crawl")
        crawled[d] = now_iso()
    return cands


_known_hosts_cache = {}
def known_store_hosts():
    return _known_hosts_cache.get("hosts", [])


# ---- testing + classification -------------------------------------------------------------
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
OGNAME_RE = re.compile(r"""<meta[^>]+property=["']og:site_name["'][^>]+content=["']([^"']+)""", re.I)
CURRENCY_RE = re.compile(r"""Shopify\.currency\s*=\s*\{[^}]*?"active"\s*:\s*"([A-Z]{3})""")
PLATFORMS = (("shopify", r"cdn\.shopify\.com|Shopify\.theme"), ("woocommerce", r"woocommerce"),
             ("bigcommerce", r"bigcommerce"), ("magento", r"magento|mage/"), ("squarespace", r"squarespace"),
             ("wix", r"wixstatic|wix\.com"), ("prestashop", r"prestashop"))


def store_name(html, domain):
    m = OGNAME_RE.search(html) or TITLE_RE.search(html)
    name = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    name = re.split(r"\s[|\u2013\u2014-]\s", name)[0].strip() if name else ""
    return name[:80] or domain


def blank(domain, source):
    return {"domain": domain, "store_name": domain, "platform": "unknown", "base_url": f"https://{domain}",
            "products_endpoint": f"https://{domain}/products.json", "endpoint_working": False, "http_status": None,
            "product_count": 0, "pokemon_product_count": 0, "sealed_product_count": 0, "currency": None,
            "pokemon_retailer": False, "status": "pending", "reason": "", "discovery_source": source,
            "date_discovered": today(), "last_checked": None, "next_check": None, "failures": 0}


def schedule(rec, days):
    rec["last_checked"] = now_iso()
    rec["next_check"] = (date.today() + timedelta(days=days)).isoformat()


def test_domain(http, domain, source, prev=None):
    rec = prev or blank(domain, source)
    ep = f"https://{domain}/products.json"
    rec["products_endpoint"] = ep

    if not http.allowed(ep):
        rec.update(status="rejected", reason="robots_disallow_or_unreachable", endpoint_working=False)
        schedule(rec, 14)
        return rec

    r, err = http.get(ep, params={"limit": 1})
    rec["http_status"] = r.status_code if r is not None else None
    if err == "blocked":
        rec.update(status="blocked", reason="access_restricted (not bypassed)", endpoint_working=False)
        schedule(rec, 30)
        return rec
    if err in ("unreachable", "ssl_error"):
        rec["failures"] += 1
        rec.update(status="dead", reason=err, endpoint_working=False)
        schedule(rec, 7 * rec["failures"])
        return rec

    products = None
    if r is not None and r.ok:
        try:
            d = r.json()
            products = d.get("products") if isinstance(d, dict) else None
        except ValueError:
            pass
    shopify_ok = isinstance(products, list) and (not products or isinstance(products[0], dict) and "variants" in products[0])
    rec["endpoint_working"] = bool(shopify_ok)
    if shopify_ok:
        rec["platform"] = "shopify"
        rec["base_url"] = "{0.scheme}://{0.netloc}".format(urlparse(r.url))
        full, err2 = http.get(ep, params={"limit": 250})   # one page, for classification only
        try:
            items = full.json()["products"] if full is not None and full.ok and not err2 else []
        except (ValueError, KeyError):
            items = []
        poke = [p for p in items if POKE.search(" ".join([p.get("title", ""), p.get("vendor", ""), p.get("product_type", ""), str(p.get("tags", ""))]))]
        rec["product_count"] = len(items)
        rec["pokemon_product_count"] = len(poke)
        rec["sealed_product_count"] = sum(1 for p in poke if SEALED.search(p.get("title", "")))

    home, herr = http.get(rec["base_url"] + "/") if http.allowed(rec["base_url"] + "/") else (None, "robots")
    html = home.text[:400_000] if home is not None and home.ok and not herr else ""
    if html:
        rec["store_name"] = store_name(html, domain)
        m = CURRENCY_RE.search(html)
        rec["currency"] = m.group(1) if m else rec["currency"]
        if not shopify_ok:
            rec["platform"] = next((n for n, pat in PLATFORMS if re.search(pat, html, re.I)), "unknown")

    if shopify_ok:
        ok_poke = rec["pokemon_product_count"] >= MIN_POKEMON_PRODUCTS and rec["sealed_product_count"] >= MIN_SEALED_PRODUCTS
        rec["pokemon_retailer"] = ok_poke
        if not ok_poke:
            rec.update(status="rejected", reason="not_enough_pokemon_sealed_products")
        elif rec["currency"] in APPROVED_CURRENCIES:
            rec.update(status="approved", reason="")
        else:
            rec.update(status="pending", reason=f"currency_{rec['currency'] or 'unknown'}_needs_review")
        schedule(rec, 30 if ok_poke else 60)
    else:
        sells = bool(html) and bool(POKE.search(html)) and bool(re.search(r"add to cart|/cart|shopping cart|checkout", html, re.I))
        rec["pokemon_retailer"] = sells
        rec.update(status="non_shopify_candidate" if sells else "rejected",
                   reason="" if sells else ("products_json_unavailable_and_no_pokemon_store_signals"))
        schedule(rec, 30)
    return rec


# ---- outputs ------------------------------------------------------------------------------
PUBLIC = ("domain", "store_name", "platform", "products_endpoint", "endpoint_working", "pokemon_retailer",
          "discovery_source", "http_status", "product_count", "pokemon_product_count", "sealed_product_count",
          "currency", "status", "reason", "date_discovered", "last_checked", "base_url")


def export(reg, new_domains, failed_now):
    recs = sorted(reg.values(), key=lambda r: (r["date_discovered"], r["domain"]), reverse=True)
    save_json(DATA / "discovered_stores.json", [{k: r[k] for k in PUBLIC} for r in recs])
    approved = sorted((r for r in reg.values() if r["status"] == "approved"),
                      key=lambda r: (r["sealed_product_count"], r["pokemon_product_count"]), reverse=True)
    save_json(DATA / "approved_stores.json", [r["base_url"] for r in approved[:MAX_APPROVED]])
    save_json(DATA / "new_domains.json", new_domains)
    save_json(DATA / "failed_endpoints.json", [{k: r[k] for k in ("domain", "http_status", "status", "reason", "failures", "last_checked", "discovery_source")}
                                               for r in recs if not r["endpoint_working"] and r["status"] in ("dead", "blocked", "rejected", "non_shopify_candidate")])
    save_json(DATA / "non_shopify_candidates.json", [{k: r[k] for k in PUBLIC} for r in recs if r["status"] == "non_shopify_candidate"])


def _post(hook, content):
    try:
        r = requests.post(hook, json={"username": "PKMN Discovery", "content": content}, timeout=20)
        if r.status_code == 429:
            time.sleep(min(float(r.json().get("retry_after", 2)), 30))
            requests.post(hook, json={"username": "PKMN Discovery", "content": content}, timeout=20)
    except (requests.RequestException, ValueError) as e:
        print(f"webhook failed: {e}")


def notify(new_approved, new_pending, new_nonshop, summary):
    """Post new finds to Discord (DISCOVERY_WEBHOOK_URL). Silent when a run finds nothing new."""
    hook = os.getenv("DISCOVERY_WEBHOOK_URL", "").strip()
    if not hook or not (new_approved or new_pending or new_nonshop):
        return
    def line(r):
        return f"- {r['store_name']} <{r['base_url']}> | {r['pokemon_product_count']} Pokemon items | {r['currency'] or 'currency?'} | via {r['discovery_source']}"
    blocks = []
    if new_approved:
        blocks.append("**Added to the bot (approved):**\n" + "\n".join(line(r) for r in new_approved))
        paste = "\n".join(f'    "{r["base_url"]}",' for r in new_approved)
        blocks.append("Paste into SHOPIFY_STORES if you manage the list by hand:\n```\n" + paste + "\n```")
    if new_pending:
        blocks.append("**Needs review (not added; usually non-USD):**\n" + "\n".join(line(r) for r in new_pending))
    if new_nonshop:
        blocks.append("**Possible non-Shopify retailers (future integration):**\n" + "\n".join(line(r) for r in new_nonshop))
    blocks.append(summary)
    msg = ""
    for b in blocks:                      # Discord limit is 2000 chars per message
        for chunk in [b[i:i + 1800] for i in range(0, len(b), 1800)]:
            if len(msg) + len(chunk) + 2 > 1900:
                _post(hook, msg); time.sleep(1); msg = ""
            msg += chunk + "\n\n"
    if msg.strip():
        _post(hook, msg)


# ---- main ---------------------------------------------------------------------------------
def run():
    t0 = time.time()
    deadline = t0 + RUN_BUDGET_SEC
    http = Http()
    reg = load_json(DATA / "stores.json", {})
    state = load_json(DATA / "state.json", {})
    in_bot = bot_domains()
    known = set(reg) | in_bot
    _known_hosts_cache["hosts"] = sorted(in_bot | {d for d, r in reg.items() if r["status"] == "approved"})

    cands = gather_candidates(http, state, known, deadline)
    print(f"candidates: {len(cands)} new domains")

    # Dead/blocked/non-Shopify stores are not discarded; they are retested on a schedule.
    due = [d for d, r in reg.items() if (r.get("next_check") or "") <= today()][:MAX_RECHECK_PER_RUN]
    queue = [(d, s, None) for d, s in list(cands.items())[:MAX_TEST_PER_RUN]] + [(d, reg[d]["discovery_source"], reg[d]) for d in due]

    new_domains, new_approved, new_pending, new_nonshop = [], [], [], []
    for domain, source, prev in queue:
        if time.time() > deadline:
            print("time budget reached; remaining candidates wait for the next run")
            break
        was = prev["status"] if prev else None
        rec = test_domain(http, domain, source, prev)
        reg[domain] = rec
        save_json(DATA / "stores.json", reg)
        print(f"{rec['status']:<22} {domain} ({rec['http_status']}) poke={rec['pokemon_product_count']} cur={rec['currency']}")
        if prev is None:
            new_domains.append({k: rec[k] for k in PUBLIC})
        if rec["status"] == "approved" and was != "approved":
            new_approved.append(rec)
        elif rec["status"] == "pending" and was != "pending":
            new_pending.append(rec)
        elif rec["status"] == "non_shopify_candidate" and was != "non_shopify_candidate":
            new_nonshop.append(rec)
    state["last_run"] = now_iso()
    save_json(DATA / "state.json", state)
    export(reg, new_domains, [])
    approved_n = sum(1 for r in reg.values() if r["status"] == "approved")
    summary = f"Run summary: {len(new_domains)} new domains tested, {len(new_approved)} approved, {approved_n} approved total, {len(reg)} in registry."
    notify(new_approved, new_pending, new_nonshop, summary)
    print("done: " + summary)


def set_status(domain, status):
    reg = load_json(DATA / "stores.json", {})
    d = norm_domain(domain)
    if d not in reg:
        sys.exit(f"{d} not in registry")
    reg[d]["status"] = status
    reg[d]["reason"] = "manual"
    reg[d]["next_check"] = (date.today() + timedelta(days=36500)).isoformat() if status == "rejected" else reg[d]["next_check"]
    save_json(DATA / "stores.json", reg)
    export(reg, [], [])
    print(f"{d} -> {status}")


def show_status():
    reg = load_json(DATA / "stores.json", {})
    counts = {}
    for r in reg.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(json.dumps(counts, indent=1))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--approve"); ap.add_argument("--reject"); ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if a.approve: set_status(a.approve, "approved")
    elif a.reject: set_status(a.reject, "rejected")
    elif a.status: show_status()
    else: run()
