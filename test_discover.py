import json, sys, types
sys.path.insert(0, "/home/claude/munchlaxbot")
import discover as d
from pathlib import Path
import tempfile
d.DATA = Path(tempfile.mkdtemp())
d.HOST_DELAY = 0; d.GLOBAL_DELAY = 0

class R:
    def __init__(s, code=200, text="", js=None, url=None, headers=None):
        s.status_code, s.text, s._js, s.url, s.headers = code, text, js, url, headers or {}
    @property
    def ok(s): return s.status_code < 400
    def json(s):
        if s._js is None: raise ValueError
        return s._js

def prod(t): return {"title": t, "vendor": "x", "product_type": "", "tags": [], "variants": [{"id": 1, "price": "50", "available": True}]}
GOOD = {"products": [prod("Pokemon Booster Box A"), prod("Pokemon Elite Trainer Box"), prod("Pokemon Booster Bundle"), prod("Pokemon Tin"), prod("Pokemon Booster Pack"), prod("Pokemon Display")]}
HOME_USD = '<title>Good Cards | Home</title><script>Shopify.currency = {"active":"USD","rate":"1.0"};</script>'
HOME_EUR = '<title>Euro Cards</title><script>Shopify.currency = {"active":"EUR","rate":"1.0"};</script>'
WOO = '<title>Woo Poke</title> woocommerce pokemon cards add to cart'

def fake_get(self, url, **kw):
    host = url.split("/")[2]; path = "/" + url.split("/", 3)[3] if url.count("/") > 2 else "/"
    if path == "/robots.txt": return R(404)
    if host == "dead.com": raise d.requests.exceptions.ConnectionError()
    if host == "cf.com": return R(403, headers={"cf-mitigated": "challenge"})
    if host in ("good.com", "euro.com"):
        if path == "/products.json": return R(200, js=GOOD if kw["params"]["limit"] == 250 else {"products": GOOD["products"][:1]}, url=url)
        return R(200, HOME_USD if host == "good.com" else HOME_EUR)
    if host == "woo.com":
        return R(404) if path == "/products.json" else R(200, WOO)
    if host == "news.com":
        return R(404) if path == "/products.json" else R(200, "<title>News</title> pokemon news")
    return R(404)

d.requests.Session.get = fake_get
http = d.Http()
for dom in ["good.com", "euro.com", "dead.com", "cf.com", "woo.com", "news.com"]:
    r = d.test_domain(http, dom, "test")
    print(dom, r["status"], r["reason"], r["store_name"], r["currency"], r["pokemon_product_count"], r["platform"])
assert d.is_blocked("www.amazon.com") and d.is_blocked("x.ebay.com") and not d.is_blocked("goodguytcg.myshopify.com")
assert d.norm_domain("https://www.Foo.com/a?b") == "foo.com"
print("bot domains:", sorted(d.bot_domains())[:3], len(d.bot_domains()))
q = d.pick_queries({}, 5); print(len(d.build_queries()), "queries;", q[:2])
(d.DATA / "manual_domains.txt").write_text("good.com\ndead.com\nnews.com\n")
d.run()
for f in ["approved_stores.json","new_domains.json","failed_endpoints.json","non_shopify_candidates.json"]:
    print(f, (d.DATA/f).read_text()[:160].replace("\n"," "))
print(json.loads((d.DATA/"discovered_stores.json").read_text())[0])
