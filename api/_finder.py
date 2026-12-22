"""
Business phone-number finder with an AI research agent.

API keys are NOT stored on the server. The web app sends them with each request
(cfg dict): {"google", "anthropic", "serpapi", "model"}. At least one of
google / anthropic is needed.

Sources:
  1. Google Maps (Places API)            cfg["google"]
  2. Official website scrape             (website found via Google Maps)
  3. Web search (SerpAPI, optional)      cfg["serpapi"]
  4. AI agent (Claude + web search)      cfg["anthropic"]
     JustDial, IndiaMART, Sulekha, TradeIndia, Facebook, Instagram, LinkedIn, ...
Every number is normalised, validated and scored by how many sources agree.
Agent numbers are re-checked by opening the cited page and looking for the digits.
"""
import re, json, time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FTimeout
from urllib.parse import urljoin, urlparse

import requests
import phonenumbers
from bs4 import BeautifulSoup

REGION = "IN"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BusinessNumberFinder/1.0)"}
MODELS = {"claude-haiku-5-5", "claude-sonnet-5-5"}
DEFAULT_MODEL = "claude-haiku-5-5"
ANTHROPIC_VERSION = "2026-10-21"
AGENT_BUDGET_SECONDS = 36   # keeps the whole request inside Vercel's 60 s limit


def make_cfg(keys):
    keys = keys if isinstance(keys, dict) else {}
    g = lambda k: str(keys.get(k, "") or "").strip()[:300]
    model = g("model")
    return {"google": g("google"), "anthropic": g("anthropic"), "serpapi": g("serpapi"),
            "model": model if model in MODELS else DEFAULT_MODEL}


def api_error(r):
    try:
        return str(r.json().get("error", {}).get("message", ""))[:140]
    except Exception:
        return ""


def anthropic_post(cfg, payload, timeout):
    return requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": cfg["anthropic"], "anthropic-version": ANTHROPIC_VERSION,
                 "content-type": "application/json"},
        json=payload, timeout=timeout)


def norm(raw):
    """Return E.164 string or None."""
    try:
        n = phonenumbers.parse(raw, REGION)
        if phonenumbers.is_possible_number(n):
            return phonenumbers.format_number(n, phonenumbers.PhoneNumberFormat.E164)
    except phonenumbers.NumberParseException:
        pass
    return None


def extract(text):
    return {phonenumbers.format_number(m.number, phonenumbers.PhoneNumberFormat.E164)
            for m in phonenumbers.PhoneNumberMatcher(text, REGION)}


def tokens(s):
    return set(re.findall(r"[a-z0-9]{3,}", s.lower()))


def domain(url):
    try:
        return urlparse(url).netloc.replace("www.", "") or "web"
    except Exception:
        return "web"


# ---------- sources 1-3: Google Maps, official website, SerpAPI ----------
def google_places(brand, address, key):
    r = requests.post(
        "https://places.googleapis.com/v1/places:searchText",
        headers={"X-Goog-Api-Key": key,
                 "X-Goog-FieldMask": "places.displayName,places.formattedAddress,"
                                     "places.nationalPhoneNumber,places.internationalPhoneNumber,"
                                     "places.websiteUri"},
        json={"textQuery": f"{brand} {address}", "regionCode": REGION}, timeout=15)
    if not r.ok:
        raise RuntimeError(api_error(r) or f"HTTP {r.status_code}")
    found, sites = {}, []
    addr_tokens = tokens(address)
    for p in r.json().get("places", []):
        overlap = len(addr_tokens & tokens(p.get("formattedAddress", "")))
        name_ok = tokens(brand) & tokens(p.get("displayName", {}).get("text", ""))
        if overlap < 2 or not name_ok:
            continue
        for k in ("internationalPhoneNumber", "nationalPhoneNumber"):
            n = norm(p.get(k, "")) if p.get(k) else None
            if n:
                found[n] = "google_maps"
        if p.get("websiteUri"):
            sites.append(p["websiteUri"])
    return found, sites


def scrape_site(url):
    nums = set()
    for path in ("", "contact", "contact-us", "about-us"):
        try:
            r = requests.get(urljoin(url if url.endswith("/") else url + "/", path),
                             headers=HEADERS, timeout=6)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.select('a[href^="tel:"]'):
                n = norm(a["href"][4:])
                if n:
                    nums.add(n)
            nums |= extract(soup.get_text(" "))
        except requests.RequestException:
            continue
    return nums


def web_search(brand, address, key):
    r = requests.get("https://serpapi.com/search.json", timeout=15, params={
        "engine": "google", "q": f'"{brand}" {address} phone number', "api_key": key, "num": 10})
    found = defaultdict(set)
    for res in r.json().get("organic_results", [])[:6]:
        blob = f'{res.get("title","")} {res.get("snippet","")}'
        if not tokens(brand) & tokens(blob):
            continue
        for n in extract(blob):
            found[n].add("search_snippet")
        try:
            page = requests.get(res["link"], headers=HEADERS, timeout=6).text
            text = BeautifulSoup(page, "html.parser").get_text(" ")
            if brand.lower() in text.lower():
                for n in extract(text):
                    found[n].add("web:" + domain(res["link"]))
        except requests.RequestException:
            pass
    return found


def classic(brand, address, cfg):
    """Returns (sources, labels, errors)."""
    sources, errors, sites = defaultdict(set), [], []
    if cfg["google"]:
        try:
            maps_nums, sites = google_places(brand, address, cfg["google"])
            for n in maps_nums:
                sources[n].add("google_maps")
        except Exception as e:
            errors.append(f"Google Maps failed: {e}")
        for site in set(sites):
            for n in scrape_site(site):
                sources[n].add("official_website")
    if cfg["serpapi"]:
        try:
            for n, s in web_search(brand, address, cfg["serpapi"]).items():
                sources[n] |= s
        except Exception:
            errors.append("SerpAPI search failed (check the key)")
    return sources, {}, errors


# ---------- source 4: AI research agent ----------
AGENT_SYSTEM = """You are a research agent that finds publicly listed phone numbers for ONE specific business.

Search broadly and across many kinds of sources: the official website, Google Business / Maps listings, JustDial, IndiaMART, Sulekha, TradeIndia, Facebook and Instagram business pages, LinkedIn company pages, marketplaces, local directories, news and PDF pages. Try several query styles (brand + city, brand + pincode, brand + 'contact', brand + 'phone', old and alternate spellings).

Rules:
- Report only numbers you literally saw on a page that is clearly about THIS business (the name AND the location or address must match). Never guess, complete, or reconstruct a number.
- Only numbers published for the business itself (listings, websites, business profiles). Ignore personal numbers of private individuals that are not presented as business contact details.
- If a page is about a different branch or a different city, skip it.
- Give the exact URL of the page where each number appeared.

Reply with ONLY this JSON and nothing else:
{"numbers":[{"number":"+91XXXXXXXXXX","source_url":"https://...","label":"short note such as customer care, shop landline, sales, branch"}]}
If you found nothing, reply {"numbers":[]}."""


def page_flat(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=5)
        if r.status_code != 200:
            return None
        text = BeautifulSoup(r.text, "html.parser").get_text(" ") + " " + r.text
        return re.sub(r"[\s\-\.\(\)]", "", text)
    except requests.RequestException:
        return None


def agent_search(brand, address, cfg):
    """Returns (sources, labels, errors)."""
    if not cfg["anthropic"]:
        return {}, {}, []
    deadline = time.time() + AGENT_BUDGET_SECONDS
    messages = [{"role": "user", "content":
                 f"Business brand / trade name: {brand}\nAddress: {address}\n\n"
                 "Find every publicly listed phone number for this exact business."}]
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 6}]
    content = []
    try:
        for _ in range(3):
            remaining = deadline - time.time()
            if remaining < 8:
                break
            r = anthropic_post(cfg, {"model": cfg["model"], "max_tokens": 1500, "system": AGENT_SYSTEM,
                                     "messages": messages, "tools": tools}, remaining)
            if not r.ok:
                return {}, {}, [f"AI agent error {r.status_code}: {api_error(r)}"]
            data = r.json()
            content = data.get("content", [])
            if data.get("stop_reason") == "pause_turn":
                messages.append({"role": "assistant", "content": content})
                continue
            break
    except requests.RequestException:
        return {}, {}, ["AI agent timed out or could not be reached"]

    text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}, {}, []
    try:
        items = json.loads(m.group(0)).get("numbers", [])
    except Exception:
        return {}, {}, ["AI agent returned an unreadable answer"]

    found = []
    for it in items:
        if not isinstance(it, dict):
            continue
        n = norm(str(it.get("number", "")))
        url = str(it.get("source_url", ""))
        if n and url.startswith("http"):
            found.append((n, url, str(it.get("label", ""))[:60]))

    urls = list({u for _, u, _ in found})[:8]
    with ThreadPoolExecutor(max_workers=4) as ex:
        pages = dict(zip(urls, ex.map(page_flat, urls)))

    sources, labels = defaultdict(set), {}
    for n, url, label in found:
        flat = pages.get(url)
        ok = bool(flat) and n[-10:] in flat
        sources[n].add(("agent_verified:" if ok else "agent_unverified:") + domain(url))
        if label and n not in labels:
            labels[n] = label
    return sources, labels, []


# ---------- AI: work out which columns are name / address ----------
DETECT_SYSTEM = """You look at the top rows of a spreadsheet that lists businesses and say which columns hold what. Column names can be in any spelling, language or abbreviation, and the file may have no header row at all.

Reply with ONLY this JSON:
{"header_row": <0-based index among the rows shown of the header row, or -1 if there is no header row>,
 "brand_columns": [<0-based column indexes in order of preference: trade name / brand / firm / shop name first, then legal or registered name as a fallback>],
 "address_columns": [<0-based column indexes that together make up the address, in reading order, e.g. building, street, area, city, state, pincode>]}

Ignore columns such as GSTIN, PAN, phone, email, dates, status, serial numbers."""


def detect_columns(rows, cfg):
    """rows: list of lists (first rows of the file). Returns dict or None."""
    if not cfg["anthropic"] or not rows:
        return None
    ncols = max(len(r) for r in rows)
    sample = [[str(c)[:80] for c in r] for r in rows[:8]]
    try:
        r = anthropic_post({**cfg}, {"model": DEFAULT_MODEL, "max_tokens": 300, "system": DETECT_SYSTEM,
                                     "messages": [{"role": "user", "content": json.dumps(sample, ensure_ascii=False)}]}, 25)
        if not r.ok:
            return None
        text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        d = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except Exception:
        return None
    ok = lambda i: isinstance(i, int) and not isinstance(i, bool) and 0 <= i < ncols
    brand = [i for i in d.get("brand_columns", []) if ok(i)]
    addr = [i for i in d.get("address_columns", []) if ok(i)]
    hr = d.get("header_row", 0)
    hr = hr if isinstance(hr, int) and -1 <= hr < len(sample) else 0
    if not brand or not addr:
        return None
    return {"header_row": hr, "brand_columns": brand, "address_columns": addr}


# ---------- key check ----------
def check_keys(cfg):
    out = {}
    if cfg["google"]:
        try:
            r = requests.post("https://places.googleapis.com/v1/places:searchText",
                              headers={"X-Goog-Api-Key": cfg["google"], "X-Goog-FieldMask": "places.id"},
                              json={"textQuery": "coffee shop", "maxResultCount": 1}, timeout=15)
            out["google"] = "ok" if r.ok else (api_error(r) or f"HTTP {r.status_code}")
        except requests.RequestException:
            out["google"] = "could not reach Google"
    if cfg["anthropic"]:
        try:
            r = anthropic_post(cfg, {"model": DEFAULT_MODEL, "max_tokens": 5,
                                     "messages": [{"role": "user", "content": "Reply OK"}],
                                     "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}]}, 25)
            out["anthropic"] = "ok" if r.ok else (api_error(r) or f"HTTP {r.status_code}")
        except requests.RequestException:
            out["anthropic"] = "could not reach Anthropic"
    if cfg["serpapi"]:
        try:
            r = requests.get("https://serpapi.com/account.json", params={"api_key": cfg["serpapi"]}, timeout=15)
            out["serpapi"] = "ok" if r.ok else "key not accepted"
        except requests.RequestException:
            out["serpapi"] = "could not reach SerpAPI"
    return out


# ---------- verification and scoring ----------
def verify(e164):
    n = phonenumbers.parse(e164)
    return {"valid": phonenumbers.is_valid_number(n),
            "type": str(phonenumbers.number_type(n)).split(".")[-1],
            "region": phonenumbers.region_code_for_number(n)}


def confidence(sources, info):
    if not info["valid"]:
        return 0
    strength = sum(0.5 if s.startswith("agent_unverified") else 1 for s in sources)
    score = 40 + int(20 * min(strength, 3))
    if "google_maps" in sources:
        score += 10
    return min(score, 100)


def run(brand, address, cfg):
    """Returns (rows, warnings)."""
    warnings, sources, labels = [], defaultdict(set), {}
    ex = ThreadPoolExecutor(max_workers=2)
    jobs = {"classic": ex.submit(classic, brand, address, cfg),
            "agent": ex.submit(agent_search, brand, address, cfg)}
    for name, fut in jobs.items():
        try:
            s, lab, errs = fut.result(timeout=52)
            for n, v in s.items():
                sources[n] |= v
            labels.update(lab)
            warnings += errs
        except FTimeout:
            warnings.append(f"{name} sources timed out")
        except Exception:
            warnings.append(f"{name} sources failed")
    ex.shutdown(wait=False)

    if not cfg["anthropic"]:
        warnings.append("AI agent is off (no Anthropic key), so only Maps, website and search were used")

    rows = []
    for n, s in sources.items():
        info = verify(n)
        rows.append({"brand": brand, "address": address, "number": n,
                     "confidence": confidence(s, info), "sources": "; ".join(sorted(s)),
                     "label": labels.get(n, ""), **info, "human_call_status": ""})
    rows.sort(key=lambda r: -r["confidence"])
    return rows, warnings
