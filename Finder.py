"""
Business phone-number finder.
Input : brand / trademark name + business address
Output: CSV of every number found, with sources, validity and a confidence score.

Setup:
    pip install requests phonenumbers beautifulsoup4
    set GOOGLE_PLACES_KEY=...      (required - Google Cloud > Places API (New))
    set SERPAPI_KEY=...            (optional - web search)
    set TWILIO_SID / TWILIO_TOKEN  (optional - carrier/line validation)

Usage:
    python find_numbers.py --brand "Acme Sweets" --address "MG Road, Indore 452001"
    python find_numbers.py --csv businesses.csv      (columns: brand,address)
"""
import os, re, csv, argparse
from collections import defaultdict
from urllib.parse import urljoin

import requests
import phonenumbers
from bs4 import BeautifulSoup

REGION = "IN"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BusinessNumberFinder/1.0)"}
PLACES_KEY = os.getenv("GOOGLE_PLACES_KEY")
SERPAPI_KEY = os.getenv("SERPAPI_KEY")
TWILIO_SID, TWILIO_TOKEN = os.getenv("TWILIO_SID"), os.getenv("TWILIO_TOKEN")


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


# ---------- sources ----------
def google_places(brand, address):
    """Official Google Maps data. Returns (numbers, website_urls)."""
    if not PLACES_KEY:
        return {}, []
    r = requests.post(
        "https://places.googleapis.com/v1/places:searchText",
        headers={"X-Goog-Api-Key": PLACES_KEY,
                 "X-Goog-FieldMask": "places.displayName,places.formattedAddress,"
                                     "places.nationalPhoneNumber,places.internationalPhoneNumber,"
                                     "places.websiteUri"},
        json={"textQuery": f"{brand} {address}", "regionCode": REGION}, timeout=20)
    r.raise_for_status()
    found, sites = {}, []
    addr_tokens = tokens(address)
    for p in r.json().get("places", []):
        # keep only places whose address overlaps the one given (pincode, area, road)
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
    for path in ("", "contact", "contact-us", "about", "about-us"):
        try:
            r = requests.get(urljoin(url if url.endswith("/") else url + "/", path),
                             headers=HEADERS, timeout=15)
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


def web_search(brand, address):
    """Optional: SerpAPI. Only trust pages/snippets that mention the brand."""
    if not SERPAPI_KEY:
        return {}
    r = requests.get("https://serpapi.com/search.json", timeout=25, params={
        "engine": "google", "q": f'"{brand}" {address} phone number',
        "api_key": SERPAPI_KEY, "num": 10})
    found = defaultdict(set)
    for res in r.json().get("organic_results", []):
        blob = f'{res.get("title","")} {res.get("snippet","")}'
        if not tokens(brand) & tokens(blob):
            continue
        for n in extract(blob):
            found[n].add("search_snippet")
        try:
            page = requests.get(res["link"], headers=HEADERS, timeout=15).text
            text = BeautifulSoup(page, "html.parser").get_text(" ")
            if brand.lower() in text.lower():
                for n in extract(text):
                    found[n].add("web:" + res["link"].split("/")[2])
        except requests.RequestException:
            pass
    return found


# ---------- verification ----------
def verify(e164):
    n = phonenumbers.parse(e164)
    info = {
        "valid": phonenumbers.is_valid_number(n),
        "type": str(phonenumbers.number_type(n)).split(".")[-1],  # MOBILE / FIXED_LINE ...
        "region": phonenumbers.region_code_for_number(n),
        "carrier_check": "",
    }
    if TWILIO_SID and info["valid"]:
        r = requests.get(f"https://lookups.twilio.com/v2/PhoneNumbers/{e164}",
                         params={"Fields": "line_type_intelligence"},
                         auth=(TWILIO_SID, TWILIO_TOKEN), timeout=15)
        if r.ok:
            lti = r.json().get("line_type_intelligence") or {}
            info["carrier_check"] = lti.get("type") or ("valid" if r.json().get("valid") else "invalid")
    return info


def confidence(sources, info):
    if not info["valid"]:
        return 0
    score = 40 + 20 * min(len(sources), 3)
    if "google_maps" in sources:
        score += 10
    return min(score, 100)


# ---------- pipeline ----------
def run(brand, address):
    sources = defaultdict(set)
    maps_nums, sites = google_places(brand, address)
    for n in maps_nums:
        sources[n].add("google_maps")
    for site in set(sites):
        for n in scrape_site(site):
            sources[n].add("official_website")
    for n, s in web_search(brand, address).items():
        sources[n] |= s

    rows = []
    for n, s in sources.items():
        info = verify(n)
        rows.append({"brand": brand, "address": address, "number": n,
                     "sources": "; ".join(sorted(s)), **info,
                     "confidence": confidence(s, info),
                     "human_call_status": ""})   # fill in after a manual check call
    return sorted(rows, key=lambda r: -r["confidence"])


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
        rows = run(brand, address)
        print(f"{brand}: {len(rows)} number(s) found")
        all_rows += rows

    if all_rows:
        with open(a.out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            w.writeheader(); w.writerows(all_rows)
        print("Saved ->", a.out)


if __name__ == "__main__":
    main()
