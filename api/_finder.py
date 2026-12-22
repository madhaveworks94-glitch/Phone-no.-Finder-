"""
Business phone-number finder with an AI research agent.

Sources (all optional except Google Places):
  1. Google Maps  (Places API)            GOOGLE_PLACES_KEY
  2. Official website scrape              (found via Google Maps)
  3. Web search   (SerpAPI)               SERPAPI_KEY
  4. AI agent     (Claude + web search)   ANTHROPIC_API_KEY, optional AGENT_MODEL
     searches JustDial, IndiaMART, Sulekha, TradeIndia, Facebook, Instagram,
     LinkedIn, news/PDF pages and anything else it can find.

Every number is normalised, validated, scored by how many sources agree, and
numbers from the agent are re-checked by opening the cited page and looking
for the digits.
"""
import os, re, csv, json, time, argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FTimeout
from urllib.parse import urljoin, urlparse

import requests
import phonenumbers
from bs4 import BeautifulSoup

REGION = "IN"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BusinessNumberFinder/1.0)"}
PLACES_KEY = os.getenv("GOOGLE_PLACES_KEY")
SERPAPI_KEY = os.getenv("SERPAPI_KEY")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY")
AGENT_MODEL = os.getenv("AGENT_MODEL", "claude-haiku-5-5")
TWILIO_SID, TWILIO_TOKEN = os.getenv("TWILIO_SID"), os.getenv("TWILIO_TOKEN")

AGENT_BUDGET_SECONDS = 36   # keeps the whole request inside Vercel's 60 s limit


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


# ---------- source 1 and 2: Google Maps + official website ----------
def google_places(brand, address):
    if not PLACES_KEY:
        return {}, []
    r = requests.post(
        "https://places.googleapis.com/v1/places:searchText",
        headers={"X-Goog-Api-Key": PLACES_KEY,
                 "X-Goog-FieldMask": "places.displayName,places.formattedAddress,"
                                     "places.nationalPhoneNumber,places.internationalPhoneNumber,"
                                     "places.websiteUri"},
        json={"textQuery": f"{brand} {address}", "regionCode": REGION}, timeout=15)
    r.raise_for_status()
    found, sites = {}, []
    addr_tokens = tokens(address)
    for p in r.json().get("places", []):
        overlap = len(addr_tokens & tokens(p.get("formattedAddress", "")))
        name_ok = tokens(brand) & tokens(p.get("displayName", {}).get("text", ""))
        if overlap < 2 or not name_ok:
            continue
        for key in ("internationalPhoneNumber", "nationalPhoneNumber"):
            n = norm(p.get(key, "")) if p.get(key) else None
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


# ---------- source 3: SerpAPI web search ----------
def web_search(brand, address):
    if not SERPAPI_KEY:
        return {}
    r = requests.get("https://serpapi.com/search.json", timeout=15, params={
        "engine": "google", "q": f'"{brand}" {address} phone number',
        "api_key": SERPAPI_KEY, "num": 10})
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


def classic(brand, address):
    """Sources 1-3. Returns (sources dict, labels dict, errors list)."""
    sources, errors = defaultdict(set), []
    sites = []
    try:
        maps_nums, sites = google_places(brand, address)
        for n in maps_nums:
            sources[n].add("google_maps")
    except Exception:
        errors.append("Google Maps lookup failed (check GOOGLE_PLACES_KEY and that Places API (New) is enabled)")
    for site in set(sites):
        for n in scrape_site(site):
            sources[n].add("official_website")
    try:
        for n, s in web_search(brand, address).items():
            sources[n] |= s
    except Exception:
        errors.append("SerpAPI web search failed")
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
    """Download a page and return its text with separators removed, or None."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=5)
        if r.status_code != 200:
            return None
        text = BeautifulSoup(r.text, "html.parser").get_text(" ") + " " + r.text
        return re.sub(r"[\s\-\.\(\)]", "", text)
    except requests.RequestException:
        return None


def agent_search(brand, address):
    """Returns (sources dict, labels dict, errors list)."""
    if not ANTHROPIC_KEY:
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
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2026-10-21",
                         "content-type": "application/json"},
                json={"model": AGENT_MODEL, "max_tokens": 1500, "system": AGENT_SYSTEM,
                      "messages": messages, "tools": tools},
                timeout=remaining)
            if not r.ok:
                try:
                    msg = r.json().get("error", {}).get("message", "")[:160]
                except Exception:
                    msg = ""
                return {}, {}, [f"AI agent error {r.status_code}: {msg}"]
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

    # Re-check every cited page for the digits, so a made-up number cannot score high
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


# ---------- verification and scoring ----------
def verify(e164):
    n = phonenumbers.parse(e164)
    info = {
        "valid": phonenumbers.is_valid_number(n),
        "type": str(phonenumbers.number_type(n)).split(".")[-1],
        "region": phonenumbers.region_code_for_number(n),
        "carrier_check": "",
    }
    if TWILIO_SID and info["valid"]:
        try:
            r = requests.get(f"https://lookups.twilio.com/v2/PhoneNumbers/{e164}",
                             params={"Fields": "line_type_intelligence"},
                             auth=(TWILIO_SID, TWILIO_TOKEN), timeout=8)
            if r.ok:
                lti = r.json().get("line_type_intelligence") or {}
                info["carrier_check"] = lti.get("type") or ("valid" if r.json().get("valid") else "invalid")
        except requests.RequestException:
            pass
    return info


def confidence(sources, info):
    if not info["valid"]:
        return 0
    strength = sum(0.5 if s.startswith("agent_unverified") else 1 for s in sources)
    score = 40 + int(20 * min(strength, 3))
    if "google_maps" in sources:
        score += 10
    return min(score, 100)


# ---------- pipeline ----------
def run(brand, address):
    """Returns (rows, warnings)."""
    warnings, sources, labels = [], defaultdict(set), {}
    ex = ThreadPoolExecutor(max_workers=2)
    jobs = {"classic": ex.submit(classic, brand, address),
            "agent": ex.submit(agent_search, brand, address)}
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

    if not ANTHROPIC_KEY:
        warnings.append("AI agent is off (ANTHROPIC_API_KEY not set), so only Maps, website and search were used")

    rows = []
    for n, s in sources.items():
        info = verify(n)
        rows.append({"brand": brand, "address": address, "number": n,
                     "confidence": confidence(s, info), "sources": "; ".join(sorted(s)),
                     "label": labels.get(n, ""), **info, "human_call_status": ""})
    rows.sort(key=lambda r: -r["confidence"])
    return rows, warnings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand"); ap.add_argument("--address")
    ap.add_argument("--csv"); ap.add_argument("--out", default="numbers_found.csv")
    a = ap.parse_args()
    jobs = []
    if a.csv:
        with open(a.csv, newline="", encoding="utf-8") as f:
            jobs = [(r["brand"], r["address"]) for r in csv.DictReader(f)]
    elif a.brand and a.address:
        jobs = [(a.brand, a.address)]
    else:
        ap.error("give --brand and --address, or --csv")
    all_rows = []
    for brand, address in jobs:
        rows, warnings = run(brand, address)
        print(f"{brand}: {len(rows)} number(s) found", *warnings, sep="\n  ")
        all_rows += rows
    if all_rows:
        with open(a.out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            w.writeheader(); w.writerows(all_rows)
        print("Saved ->", a.out)


if __name__ == "__main__":
    main()
