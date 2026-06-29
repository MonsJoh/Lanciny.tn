"""
Tunisia Company Contacts Scraper
=================================
Builds a master database of Tunisian IT companies with direct contacts.

Sources:
  1. Kompass Tunisia     — tn.kompass.com
  2. TechBehemoths       — techbehemoths.com/companies/tunisia
  3. Tech216             — tech216.de  (German-Tunisian IT network)
  4. Facebook groups     — printed guide (can't auto-scrape FB)

Fixes applied:
  ✅ RESUME          — crashes/interruptions are safe, already-done companies are skipped
  ✅ EMAIL GUESS     — generated even when NO website is found (slug from company name)
  ✅ SAVING FIX      — companies with only guessed emails now saved to companies.json
                       (previously fell through to no_contacts.json)
  ✅ SMART CAREERS   — scans homepage nav/footer for career-keyword links
  ✅ NO-WEBSITE PATH — enrich_company no longer skips guessing when website lookup fails
"""

import asyncio
import json
import re
import random
import argparse
from datetime import datetime
from urllib.parse import urlparse, quote_plus, unquote
from playwright.async_api import async_playwright


# ─────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────
CONFIG = {
    "output_file":       "companies.json",
    "no_contacts_file":  "no_contacts.json",
    "progress_file":     "scrape_progress.json",
    "delay_min":         2.0,
    "delay_max":         4.5,
    "max_per_source":    200,
}

FIXED_PAGES = [
    "/contact", "/contact-us", "/about", "/about-us",
    "/nous-contacter", "/equipe", "/team",
]

CAREER_KEYWORDS = [
    "career", "careers", "jobs", "job", "hiring", "join us", "join-us",
    "work with us", "we're hiring", "recrutement", "emploi", "rejoignez",
    "rejoindre", "offres", "postes", "vacances", "vacancies", "open positions",
]

EMAIL_BLACKLIST = [
    "noreply", "no-reply", "donotreply", "example.com",
    "w3.org", "schema.org", "googleapis.com", "cloudflare",
    "sentry.io", "privacy@", "legal@", "abuse@", "security@",
]

GOOGLE_SKIP_DOMAINS = [
    "linkedin.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "wikipedia.org", "glassdoor.com",
    "indeed.com", "crunchbase.com", "bloomberg.com", "forbes.com",
    "kompass.com", "techbehemoths.com", "tech216.de",
    "google.com", "bing.com", "yahoo.com", "trustpilot.com",
    "zoominfo.com", "dnb.com", "angel.co", "wellfound.com",
]

SOCIAL_PATTERNS = {
    "linkedin":  r"https?://(?:www\.)?linkedin\.com/(?:company|in)/[^\s\"'<>]+",
    "facebook":  r"https?://(?:www\.)?facebook\.com/[^\s\"'<>]+",
    "twitter":   r"https?://(?:www\.)?(?:twitter|x)\.com/[^\s\"'<>]+",
    "instagram": r"https?://(?:www\.)?instagram\.com/[^\s\"'<>]+",
    "whatsapp":  r"https?://(?:wa\.me|api\.whatsapp\.com)/[^\s\"'<>]+",
    "telegram":  r"https?://(?:www\.)?t\.me/[^\s\"'<>]+",
    "github":    r"https?://(?:www\.)?github\.com/[^\s\"'<>]+",
}

PHONE_REGEX = re.compile(
    r'(?<!\d)'
    r'(\+?(?:216|1|44|33|49|971|966|212|20)?[\s\-.]?)'
    r'(\(?\d{2,4}\)?[\s\-.]?)'
    r'(\d{2,4}[\s\-.]?)'
    r'(\d{2,4}[\s\-.]?)'
    r'(\d{0,4})'
    r'(?!\d)',
    re.MULTILINE
)
PHONE_BLACKLIST = [str(y) for y in range(2000, 2027)]

HR_PREFIXES = ["hr", "careers", "recrutement", "jobs", "recruiting",
               "talent", "contact", "info", "hello", "rh"]


# ─────────────────────────────────────────────
#  RESUME / PROGRESS HELPERS
# ─────────────────────────────────────────────

def load_progress() -> set:
    try:
        with open(CONFIG["progress_file"], "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("done", []))
    except Exception:
        return set()


def mark_done(company_name: str):
    done = load_progress()
    done.add(company_name.lower().strip())
    with open(CONFIG["progress_file"], "w", encoding="utf-8") as f:
        json.dump({"done": list(done), "updated_at": datetime.now().isoformat()}, f, indent=2)


def reset_progress():
    for f in [CONFIG["progress_file"], CONFIG["output_file"], CONFIG["no_contacts_file"]]:
        try:
            import os; os.remove(f)
        except FileNotFoundError:
            pass
    print("🗑️  Progress reset — next run will start from scratch.")


# ─────────────────────────────────────────────
#  GENERIC HELPERS
# ─────────────────────────────────────────────

def rdelay(a=None, b=None):
    return random.uniform(a or CONFIG["delay_min"], b or CONFIG["delay_max"])


def extract_emails(text):
    pat = r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
    return list(set(re.findall(pat, text)))


def valid_email(e):
    return not any(b in e.lower() for b in EMAIL_BLACKLIST)


def prioritize_emails(emails):
    hi = ["hr@", "job", "career", "recruit", "talent", "hiring", "contact@", "hello@", "info@"]
    top, rest = [], []
    for e in emails:
        (top if any(k in e.lower() for k in hi) else rest).append(e)
    return top + rest


def extract_phones(text):
    phones = set()
    for m in PHONE_REGEX.findall(text):
        p = re.sub(r'[\s\-]{2,}', ' ', "".join(m).strip()).strip(" -.")
        digits = re.sub(r'\D', '', p)
        if 7 <= len(digits) <= 15 and digits not in PHONE_BLACKLIST:
            phones.add(p)
    return list(phones)


def whatsapp_links_from_phones(phones):
    links = []
    for p in phones:
        digits = re.sub(r'\D', '', p)
        if digits.startswith("216") and len(digits) == 11:
            links.append(f"https://wa.me/{digits}")
        elif len(digits) == 8:
            links.append(f"https://wa.me/216{digits}")
    return links


def extract_socials(text, html):
    socials = {}
    src = text + " " + html
    for platform, pat in SOCIAL_PATTERNS.items():
        hits = re.findall(pat, src)
        if hits:
            clean = [u.rstrip("/\"'") for u in set(hits) if len(u) > 25]
            if clean:
                socials[platform] = clean[0] if len(clean) == 1 else clean
    return socials


def is_skippable(url):
    try:
        host = urlparse(url).netloc.lower().lstrip("www.")
        return any(host == s or host.endswith("." + s) for s in GOOGLE_SKIP_DOMAINS)
    except Exception:
        return False


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_json(data, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def append_company(company, filepath):
    data = load_json(filepath)
    if not isinstance(data, list):
        data = []
    existing_names = {c.get("name", "").lower() for c in data}
    if company.get("name", "").lower() not in existing_names:
        data.append(company)
        save_json(data, filepath)


# ─────────────────────────────────────────────
#  EMAIL PATTERN GUESSER
# ─────────────────────────────────────────────

def detect_email_pattern(emails: list, domain: str) -> str | None:
    same_domain = [e for e in emails if e.split("@")[-1].lower() == domain.lower()]
    if not same_domain:
        return None
    prefixes = [e.split("@")[0].lower() for e in same_domain]
    single_word = [p for p in prefixes if re.match(r'^[a-z]+$', p)]
    if single_word:
        return "prefix@" + domain
    dotted = [p for p in prefixes if re.match(r'^[a-z]+\.[a-z]+$', p)]
    if dotted:
        return "name.name@" + domain
    return "prefix@" + domain


def guess_emails(domain: str, suffix: str = "") -> list:
    """
    Generate HR email guesses for a domain.
    All guesses are marked (guessed) so they're never mistaken for real emails.
    """
    if not domain:
        return []
    label = f"(guessed{' — ' + suffix if suffix else ''})"
    return [f"{prefix}@{domain} {label}" for prefix in HR_PREFIXES]


def derive_domain_from_name(company_name: str) -> list:
    """
    Turn a company name into candidate domains.
    e.g. 'Vermeg Tunisia SARL' → ['vermeg.com', 'vermeg.tn', 'vermeg.net']
    """
    if not company_name:
        return []
    slug = company_name.lower()
    for noise in ["tunisia", "tunisie", "tn", "sarl", "s.a.r.l", "sa", "s.a",
                  "ltd", "inc", "sas", "group", "groupe", "technologies",
                  "technology", "tech", "solutions", "digital", "consulting",
                  "services", "informatique", "systems", "systemes"]:
        slug = slug.replace(noise, " ")
    slug = re.sub(r'[^a-z0-9]', '', slug.replace(" ", ""))
    if len(slug) < 3:
        return []
    return [f"{slug}.com", f"{slug}.tn", f"{slug}.net"]


def smart_guess_from_pattern(real_emails: list, domain: str) -> list:
    """
    If real emails exist but none are HR-focused,
    use the detected pattern to generate targeted HR guesses.
    """
    hr_keywords = ["hr", "career", "recruit", "talent", "hiring", "job", "rh"]
    has_hr_email = any(any(k in e for k in hr_keywords) for e in real_emails)
    if has_hr_email:
        return []
    pattern = detect_email_pattern(real_emails, domain)
    if not pattern:
        return []
    guesses = []
    if pattern.startswith("prefix@"):
        for prefix in ["hr", "careers", "recrutement", "jobs", "talent"]:
            guesses.append(f"{prefix}@{domain} (guessed — HR prefix inferred from email pattern)")
    elif pattern.startswith("name.name@"):
        guesses.append(f"hr.recruiter@{domain} (guessed — pattern: firstname.lastname)")
    return guesses


# ─────────────────────────────────────────────
#  SMART CAREER PAGE DETECTOR
# ─────────────────────────────────────────────

async def find_career_page_url(page, base_url: str) -> str | None:
    try:
        nav_footer_links = await page.locator(
            "nav a, header a, footer a, "
            "[class*='nav'] a, [class*='menu'] a, [class*='footer'] a, "
            "[id*='nav'] a, [id*='menu'] a, [id*='footer'] a"
        ).all()

        for link in nav_footer_links:
            try:
                text = (await link.inner_text()).lower().strip()
                href = (await link.get_attribute("href") or "").strip()

                if not href or href.startswith("#") or href.startswith("mailto"):
                    continue

                combined = text + " " + href.lower()
                if any(kw in combined for kw in CAREER_KEYWORDS):
                    if href.startswith("http"):
                        full_url = href
                    elif href.startswith("/"):
                        parsed = urlparse(base_url)
                        full_url = f"{parsed.scheme}://{parsed.netloc}{href}"
                    else:
                        full_url = base_url.rstrip("/") + "/" + href

                    if not is_skippable(full_url):
                        return full_url
            except Exception:
                continue
    except Exception:
        pass
    return None


# ─────────────────────────────────────────────
#  GOOGLE / DDG WEBSITE FINDER
# ─────────────────────────────────────────────

async def find_website(page, company_name):
    if not company_name:
        return None
    query = quote_plus(f"{company_name} Tunisia official website")

    try:
        await page.goto(
            f"https://www.google.com/search?q={query}&hl=en&num=10",
            wait_until="domcontentloaded", timeout=20000
        )
        await asyncio.sleep(rdelay(1.5, 3.0))
        for anchor in await page.locator("#search a[href^='http']").all():
            href = await anchor.get_attribute("href")
            if href and not is_skippable(href):
                href = re.sub(r"[?&].*$", "", href)
                if href.startswith("http") and not is_skippable(href):
                    return href
    except Exception:
        pass

    try:
        await page.goto(
            f"https://html.duckduckgo.com/html/?q={query}",
            wait_until="domcontentloaded", timeout=20000
        )
        await asyncio.sleep(rdelay(1.5, 2.5))
        for anchor in await page.locator("a.result__a").all():
            href = await anchor.get_attribute("href") or ""
            m = re.search(r"uddg=([^&]+)", href)
            if m:
                href = unquote(m.group(1))
            if href.startswith("http") and not is_skippable(href):
                return href
    except Exception:
        pass

    return None


# ─────────────────────────────────────────────
#  CONTACT SCRAPER
# ─────────────────────────────────────────────

async def scrape_contacts(page, website_url: str) -> dict:
    result = {"emails": [], "phones": [], "whatsapp_links": [],
              "social_media": {}, "career_page": None}
    if not website_url:
        return result

    try:
        parsed = urlparse(website_url)
        base   = f"{parsed.scheme}://{parsed.netloc}"
        domain = parsed.netloc.lower()
        if domain.startswith("www."): domain = domain[4:]
        if not parsed.netloc:
            return result
    except Exception:
        return result

    all_emails, all_phones, all_socials = set(), set(), {}
    career_page_url = None
    visited = set()

    # Step 1: homepage
    try:
        resp = await page.goto(website_url, wait_until="domcontentloaded", timeout=15000)
        if resp and resp.status < 400:
            body = await page.inner_text("body")
            html = await page.content()
            for e in extract_emails(body):
                if valid_email(e): all_emails.add(e.lower())
            for ph in extract_phones(body): all_phones.add(ph)
            for plat, link in extract_socials(body, html).items():
                if plat not in all_socials: all_socials[plat] = link
            career_page_url = await find_career_page_url(page, website_url)
            if career_page_url:
                result["career_page"] = career_page_url
                print(f"     🎯 Career page detected: {career_page_url}")
        visited.add(website_url)
        await asyncio.sleep(rdelay(0.8, 1.5))
    except Exception:
        pass

    # Step 2: fixed subpages
    for path in FIXED_PAGES:
        purl = base + path
        if purl in visited:
            continue
        visited.add(purl)
        try:
            resp = await page.goto(purl, wait_until="domcontentloaded", timeout=12000)
            if resp and resp.status < 400:
                body = await page.inner_text("body")
                html = await page.content()
                for e in extract_emails(body):
                    if valid_email(e): all_emails.add(e.lower())
                for ph in extract_phones(body): all_phones.add(ph)
                for plat, link in extract_socials(body, html).items():
                    if plat not in all_socials: all_socials[plat] = link
            await asyncio.sleep(rdelay(0.5, 1.2))
        except Exception:
            continue

    # Step 3: career page
    if career_page_url and career_page_url not in visited:
        visited.add(career_page_url)
        try:
            resp = await page.goto(career_page_url, wait_until="domcontentloaded", timeout=15000)
            if resp and resp.status < 400:
                body = await page.inner_text("body")
                html = await page.content()
                for e in extract_emails(body):
                    if valid_email(e): all_emails.add(e.lower())
                for ph in extract_phones(body): all_phones.add(ph)
                for plat, link in extract_socials(body, html).items():
                    if plat not in all_socials: all_socials[plat] = link
            await asyncio.sleep(rdelay(0.8, 1.5))
        except Exception:
            pass

    real_emails = prioritize_emails(list(all_emails))

    # Step 4: email guessing
    guessed = []
    if not real_emails:
        guessed = guess_emails(domain, "no emails on site")
        if guessed:
            print(f"     🤔 No emails found — generated {len(guessed)} guesses for {domain}")
    else:
        extra_guesses = smart_guess_from_pattern(real_emails, domain)
        if extra_guesses:
            guessed = extra_guesses
            print(f"     🤔 No HR email found — guessed {len(guessed)} HR addresses")

    result["emails"]         = real_emails + guessed
    result["phones"]         = list(all_phones)
    result["whatsapp_links"] = whatsapp_links_from_phones(list(all_phones))
    result["social_media"]   = all_socials
    return result


# ─────────────────────────────────────────────
#  ENRICHMENT PIPELINE  ← FIXED
# ─────────────────────────────────────────────

async def enrich_company(page, comp: dict) -> dict:
    name = comp.get("name", "Unknown")

    # Step 1: find website if missing
    if not comp.get("website"):
        print(f"  🔎 Finding website for: {name}")
        website = await find_website(page, name)
        comp["website"] = website
        print(f"     → {website or 'not found'}")

    # Step 2: scrape contacts if website found
    if comp.get("website"):
        print(f"  📧 Scraping: {comp['website']}")
        contacts = await scrape_contacts(page, comp["website"])
        comp["emails"]         = contacts["emails"]
        comp["phones"]         = contacts["phones"]
        comp["whatsapp_links"] = contacts["whatsapp_links"]
        comp["social_media"]   = contacts["social_media"]
        comp["career_page"]    = contacts["career_page"]

        real    = [e for e in contacts["emails"] if "(guessed)" not in e]
        guessed = [e for e in contacts["emails"] if "(guessed)" in e]
        if real:
            print(f"     ✉️  Real emails   : {real[:3]}")
        if guessed:
            print(f"     🤔 Guessed emails: {guessed[:3]}")
        if contacts["whatsapp_links"]:
            print(f"     💬 WhatsApp      : {contacts['whatsapp_links']}")
        if contacts["phones"] and not contacts["whatsapp_links"]:
            print(f"     📞 Phones        : {contacts['phones'][:2]}")
        if contacts["career_page"]:
            print(f"     🎯 Career page   : {contacts['career_page']}")

    else:
        # ── ✅ FIXED: No website found — still attempt email guessing ──────────
        comp["phones"]         = []
        comp["whatsapp_links"] = []
        comp["social_media"]   = {}
        comp["career_page"]    = None

        guessed = []

        # Strategy: guess domain from company name slug
        candidate_domains = derive_domain_from_name(name)

        if candidate_domains:
            # Generate guesses for top 2 domain candidates
            for domain in candidate_domains[:2]:
                suffix = f"no website found — guessed domain from '{name}'"
                guessed += guess_emails(domain, suffix)
            print(f"     🤔 No website — generated {len(guessed)} email guesses "
                  f"({', '.join(candidate_domains[:2])})")
        else:
            print(f"     ❌ Could not generate any guesses for '{name}'")

        comp["emails"] = guessed

    comp["enriched_at"] = datetime.now().isoformat()
    return comp


# ─────────────────────────────────────────────
#  SOURCE 1 — KOMPASS TUNISIA
# ─────────────────────────────────────────────

KOMPASS_IT_URLS = [
    "https://tn.kompass.com/s/informatique-internet-r-d/12/",
    "https://tn.kompass.com/a/logiciels-de-developpement-informatique/5744008/",
    "https://tn.kompass.com/a/services-informatiques-aux-entreprises/57440/",
    "https://tn.kompass.com/a/services-internet/574640/",
    "https://tn.kompass.com/a/materiel-informatique-logiciels-materiel-de-bureau-commerce/8125040/",
    "https://tn.kompass.com/a/formation-professionnelle-en-informatique-internet-et-multimedia/86520/",
]

KOMPASS_PAGE_TEMPLATE = "{base}page-{n}/"


async def scrape_kompass(page, max_companies):
    print("\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print("📦 SOURCE 1: Kompass Tunisia")
    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    companies = []
    seen_names = set()

    for category_url in KOMPASS_IT_URLS:
        if len(companies) >= max_companies:
            break
        page_num = 1
        while len(companies) < max_companies:
            url = category_url if page_num == 1 else \
                  KOMPASS_PAGE_TEMPLATE.format(base=category_url.rstrip("/") + "/", n=page_num)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(rdelay(2, 3.5))

                company_links = await page.locator(
                    "a[href*='/firm/'], a[href*='/find/company-details/'], "
                    "a.company-name-link, h2 a, h3 a"
                ).all()

                if not company_links:
                    print(f"  ⚠️  No results on {url} — moving to next category")
                    break

                new_this_page = 0
                for link in company_links:
                    try:
                        name = (await link.inner_text()).strip()
                        href = await link.get_attribute("href") or ""
                        if not name or len(name) < 3 or len(name) > 120:
                            continue
                        if any(s in name.lower() for s in ["kompass", "accueil", "connexion", "recherche", "menu"]):
                            continue
                        if name.lower() in seen_names:
                            continue
                        seen_names.add(name.lower())
                        detail_url = href if href.startswith("http") else "https://tn.kompass.com" + href
                        companies.append({"name": name, "source": "kompass",
                                          "source_url": detail_url, "website": None})
                        new_this_page += 1
                        print(f"  + {name}")
                    except Exception:
                        continue

                print(f"  Page {page_num}: +{new_this_page} companies (total {len(companies)})")
                if new_this_page == 0:
                    break
                page_num += 1
                await asyncio.sleep(rdelay())
            except Exception as e:
                print(f"  ⚠️  Kompass error: {e}")
                break

    for comp in companies:
        if comp.get("website") or not comp.get("source_url"):
            continue
        try:
            await page.goto(comp["source_url"], wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(rdelay(1, 2))
            web_el = page.locator(
                "a[data-field='website'], a.website-link, a[rel='nofollow'][target='_blank']"
            ).first
            if await web_el.count():
                comp["website"] = await web_el.get_attribute("href")
        except Exception:
            pass

    print(f"\n  ✅ Kompass: collected {len(companies)} companies")
    return companies


# ─────────────────────────────────────────────
#  SOURCE 2 — TECHBEHEMOTHS
# ─────────────────────────────────────────────

async def scrape_techbehemoths(page, max_companies):
    print("\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print("🦁 SOURCE 2: TechBehemoths — IT companies Tunisia")
    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    companies = []
    seen = set()
    base = "https://techbehemoths.com"
    page_num = 1

    while len(companies) < max_companies:
        url = f"{base}/companies/tunisia?page={page_num}"
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(rdelay(2, 3.5))

            cards = await page.locator(
                "div.company-card, article.company, div[class*='company-item'], "
                "li[class*='company'], div.agency-card"
            ).all()

            if not cards:
                links = await page.locator("a[href*='/company/']").all()
                if not links:
                    print(f"  ⚠️  No more results at page {page_num}")
                    break
                for link in links:
                    href = await link.get_attribute("href") or ""
                    if "/company/" not in href:
                        continue
                    name = (await link.inner_text()).strip()
                    if not name or name.lower() in seen:
                        continue
                    seen.add(name.lower())
                    full_url = href if href.startswith("http") else base + href
                    companies.append({"name": name, "source": "techbehemoths",
                                      "source_url": full_url, "website": None})
                page_num += 1
                continue

            new_this_page = 0
            for card in cards:
                try:
                    name_el = card.locator("h2, h3, .company-name, a[href*='/company/']").first
                    name = (await name_el.inner_text()).strip() if await name_el.count() else ""
                    if not name or name.lower() in seen:
                        continue
                    seen.add(name.lower())

                    link_el = card.locator("a[href*='/company/']").first
                    href = await link_el.get_attribute("href") if await link_el.count() else ""
                    profile_url = (href if href.startswith("http") else base + href) if href else ""

                    website = None
                    try:
                        web_el = card.locator("a[target='_blank']:not([href*='techbehemoths'])").first
                        if await web_el.count():
                            w = await web_el.get_attribute("href")
                            if w and not is_skippable(w):
                                website = w
                    except Exception:
                        pass

                    companies.append({"name": name, "source": "techbehemoths",
                                      "source_url": profile_url, "website": website})
                    new_this_page += 1
                    print(f"  + {name}")
                except Exception:
                    continue

            print(f"  Page {page_num}: +{new_this_page} companies (total {len(companies)})")
            if new_this_page == 0:
                break
            page_num += 1
            await asyncio.sleep(rdelay())
        except Exception as e:
            print(f"  ⚠️  TechBehemoths error at page {page_num}: {e}")
            break

    print(f"\n  🔗 Extracting websites from {len(companies)} profile pages...")
    for i, comp in enumerate(companies):
        if comp.get("website") or not comp.get("source_url"):
            continue
        try:
            await page.goto(comp["source_url"], wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(rdelay(1, 2))
            web_el = page.locator(
                "a[data-click='website'], a.btn-website, "
                "a[rel='nofollow noopener'][target='_blank']"
            ).first
            if await web_el.count():
                href = await web_el.get_attribute("href")
                if href and not is_skippable(href):
                    comp["website"] = href
                    print(f"  [{i+1}] {comp['name']} → {href}")
        except Exception:
            pass

    print(f"\n  ✅ TechBehemoths: collected {len(companies)} companies")
    return companies


# ─────────────────────────────────────────────
#  SOURCE 3 — TECH216
# ─────────────────────────────────────────────

async def scrape_tech216(page, max_companies):
    print("\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print("🇩🇪 SOURCE 3: Tech216 — German-Tunisian IT network")
    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    companies = []
    seen = set()

    urls_to_try = [
        "https://tech216.de/companies", "https://tech216.de/it-companies",
        "https://tech216.de/partners",  "https://tech216.de/tunisian-it-companies",
        "https://tech216.de/directory",
    ]

    found_page = False
    for start_url in urls_to_try:
        try:
            await page.goto(start_url, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(rdelay(2, 3))
            cards = await page.locator(
                "div.company, article.company, div[class*='partner'], "
                "div[class*='member'], li[class*='company']"
            ).all()
            links = await page.locator("a[href*='/company/'], a[href*='/partner/']").all()
            if cards or links:
                found_page = True
                print(f"  ✅ Found listing at: {start_url}")
                break
        except Exception:
            continue

    if not found_page:
        try:
            await page.goto("https://tech216.de", wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(rdelay(2, 3))
            all_links = await page.locator("a[href]").all()
            for link in all_links:
                href = await link.get_attribute("href") or ""
                text = (await link.inner_text()).strip()
                if any(k in href.lower() for k in ["/company", "/partner", "/member", "/client"]):
                    if text and text.lower() not in seen:
                        seen.add(text.lower())
                        full_url = href if href.startswith("http") else "https://tech216.de" + href
                        companies.append({"name": text, "source": "tech216",
                                          "source_url": full_url, "website": None})
                        print(f"  + {text}")
            if companies:
                found_page = True
        except Exception as e:
            print(f"  ⚠️  Tech216 main page error: {e}")

    if not found_page:
        print("  ⚠️  Tech216 JS-rendered — trying Google site search...")
        try:
            query = quote_plus("site:tech216.de Tunisian IT company")
            await page.goto(
                f"https://www.google.com/search?q={query}&num=20",
                wait_until="domcontentloaded", timeout=20000
            )
            await asyncio.sleep(rdelay(2, 3))
            results = await page.locator("#search a[href*='tech216.de']").all()
            for r in results:
                href = await r.get_attribute("href") or ""
                text = (await r.inner_text()).strip()
                if text and text.lower() not in seen and "tech216.de" in href:
                    seen.add(text.lower())
                    companies.append({"name": text, "source": "tech216",
                                      "source_url": href, "website": None})
                    print(f"  + {text}")
        except Exception as e:
            print(f"  ⚠️  Google fallback error: {e}")

    print(f"\n  ✅ Tech216: collected {len(companies)} companies")
    return companies


# ─────────────────────────────────────────────
#  SOURCE 4 — FACEBOOK
# ─────────────────────────────────────────────

FB_GROUPS_GUIDE = """
📘 Facebook Groups — monitor these manually for recruiter WhatsApp numbers:

  1. "Offres d'emploi Tunisie"          → search on Facebook
  2. "Recrutement IT Tunisie"            → search on Facebook
  3. "Emploi Informatique Tunisie"       → search on Facebook
  4. "Développeurs Web Tunisie"          → search on Facebook
  5. "Python Tunisia"                    → search on Facebook
  6. "Tunisia Tech Jobs"                 → search on Facebook
  7. "Startup Tunisia"                   → search on Facebook
  8. "Freelance IT Tunisie"              → search on Facebook

💡 What to look for in each group:
  - Posts: "envoyez votre CV sur WhatsApp: +216XXXXXXXX"
  - Company page links → add them to facebook_pages.txt and run:
      python tunisia_contacts.py --fb-pages facebook_pages.txt
"""


def print_facebook_guide():
    print("\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print("📘 SOURCE 4: Facebook")
    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print(FB_GROUPS_GUIDE)


async def scrape_facebook_page(page, fb_url: str) -> dict:
    result = {"emails": [], "phones": [], "whatsapp_links": [], "website": None}
    if not fb_url:
        return result

    fb_url = fb_url.rstrip("/")
    about_url = fb_url + "/about" if not fb_url.endswith("/about") else fb_url
    all_emails, all_phones = set(), set()

    for visit_url in [about_url, fb_url]:
        try:
            await page.goto(visit_url, wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(rdelay(2.5, 4.0))

            for dismiss_sel in [
                "div[aria-label='Close'] div[role='button']",
                "div[data-testid='cookie-policy-manage-dialog-accept-button']",
                "button[data-cookiebanner='accept_button']",
                "[aria-label='Allow all cookies']",
            ]:
                try:
                    btn = page.locator(dismiss_sel).first
                    if await btn.is_visible():
                        await btn.click()
                        await asyncio.sleep(1)
                        break
                except Exception:
                    pass

            body = await page.inner_text("body")
            for e in extract_emails(body):
                if valid_email(e): all_emails.add(e.lower())
            for ph in extract_phones(body): all_phones.add(ph)

            if not result["website"]:
                try:
                    ext_links = await page.locator(
                        "a[href*='l.facebook.com/l.php'], "
                        "a[href*='//']:not([href*='facebook.com'])"
                    ).all()
                    for link in ext_links:
                        href = await link.get_attribute("href") or ""
                        if "l.facebook.com/l.php" in href:
                            m = re.search(r"u=([^&]+)", href)
                            if m: href = unquote(m.group(1))
                        if href.startswith("http") and not is_skippable(href) and "facebook" not in href:
                            result["website"] = href
                            break
                except Exception:
                    pass

            await asyncio.sleep(rdelay(1, 2))
        except Exception:
            continue

    result["emails"]         = prioritize_emails(list(all_emails))
    result["phones"]         = list(all_phones)
    result["whatsapp_links"] = whatsapp_links_from_phones(list(all_phones))
    return result


async def enrich_from_facebook_pages(page, companies: list) -> int:
    enriched_count = 0
    candidates = [
        c for c in companies
        if c.get("social_media", {}).get("facebook")
        and not any("(guessed)" not in e for e in c.get("emails", []))
    ]

    if not candidates:
        return 0

    print(f"\n  📘 Checking Facebook pages for {len(candidates)} companies with no real email...")

    for comp in candidates:
        fb_url = comp["social_media"]["facebook"]
        if isinstance(fb_url, list): fb_url = fb_url[0]
        print(f"  → {comp['name']} : {fb_url}")
        try:
            fb_data = await scrape_facebook_page(page, fb_url)
            updated = False
            if fb_data["emails"]:
                # Replace guesses with real FB emails if found
                comp["emails"] = fb_data["emails"]
                updated = True
                print(f"     ✉️  FB emails: {fb_data['emails'][:2]}")
            if fb_data["phones"] and not comp.get("phones"):
                comp["phones"] = fb_data["phones"]
                comp["whatsapp_links"] = fb_data["whatsapp_links"]
                updated = True
                print(f"     📞 FB phones: {fb_data['phones'][:2]}")
            if fb_data["website"] and not comp.get("website"):
                comp["website"] = fb_data["website"]
                updated = True
                print(f"     🌐 FB website: {fb_data['website']}")
                # Now that we have a website, generate domain-based guesses
                # if still no real emails
                real = [e for e in comp.get("emails", []) if "(guessed)" not in e]
                if not real:
                    domain = urlparse(fb_data["website"]).netloc.lower()
                    if domain.startswith("www."): domain = domain[4:]
                    comp["emails"] = guess_emails(domain, "domain from Facebook page")
            if updated:
                enriched_count += 1
        except Exception as e:
            print(f"     ⚠️  FB scrape failed: {e}")
        await asyncio.sleep(rdelay(3, 5))

    return enriched_count


async def scrape_fb_pages_from_file(page, filepath: str) -> list:
    try:
        with open(filepath, "r") as f:
            urls = [line.strip() for line in f if line.strip().startswith("http")]
    except FileNotFoundError:
        print(f"❌ File not found: {filepath}")
        return []

    print(f"\n📘 Scraping {len(urls)} Facebook pages from {filepath}...")
    results = []
    for i, url in enumerate(urls, 1):
        print(f"  [{i}/{len(urls)}] {url}")
        data = await scrape_facebook_page(page, url)
        data["source_url"] = url
        data["source"] = "facebook"
        data["name"] = url.rstrip("/").split("/")[-1]
        results.append(data)
        if data["emails"] or data["phones"]:
            print(f"     ✅ Found: emails={data['emails'][:2]} phones={data['phones'][:1]}")
        else:
            print(f"     ⚠️  Nothing found")
        await asyncio.sleep(rdelay(3, 6))
    return results


# ─────────────────────────────────────────────
#  MAIN RUN
# ─────────────────────────────────────────────

async def run(source_filter=None):
    max_per  = CONFIG["max_per_source"]
    done_set = load_progress()

    if done_set:
        print(f"\n♻️  Resuming — {len(done_set)} companies already done, skipping them.")

    all_companies = []
    no_contacts   = []

    print_facebook_guide()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
            locale="en-US",
        )
        page = await context.new_page()
        await page.route(
            "**/*.{png,jpg,jpeg,gif,svg,webp,woff,woff2,ttf,mp4,mp3}",
            lambda route: route.abort()
        )

        # Collect raw company lists
        raw = []
        if not source_filter or source_filter == "kompass":
            raw += await scrape_kompass(page, max_per)
        if not source_filter or source_filter == "techbehemoths":
            raw += await scrape_techbehemoths(page, max_per)
        if not source_filter or source_filter == "tech216":
            raw += await scrape_tech216(page, max_per)

        # Deduplicate
        seen_names = set()
        unique = []
        for c in raw:
            key = c.get("name", "").lower().strip()
            if key and key not in seen_names:
                seen_names.add(key)
                unique.append(c)

        to_process = [c for c in unique if c.get("name", "").lower().strip() not in done_set]
        skipped    = len(unique) - len(to_process)

        print(f"\n\n{'━'*42}")
        print(f"🔍 {len(unique)} unique companies found")
        if skipped:
            print(f"⏭️  {skipped} skipped (already enriched)")
        print(f"▶️  {len(to_process)} to process now")
        print(f"{'━'*42}\n")

        for i, comp in enumerate(to_process, 1):
            print(f"\n[{i}/{len(to_process)}] {comp['name']} (source: {comp['source']})")
            try:
                enriched = await enrich_company(page, comp)
            except Exception as e:
                print(f"  ⚠️  Enrichment failed: {e}")
                enriched = comp
                enriched["enriched_at"] = datetime.now().isoformat()

            # ── ✅ FIXED: saving condition — guessed emails count ──────────────
            has_emails   = bool(enriched.get("emails"))      # real OR guessed
            has_phones   = bool(enriched.get("phones"))
            has_social   = bool(enriched.get("social_media"))
            has_whatsapp = bool(enriched.get("whatsapp_links"))
            has_website  = bool(enriched.get("website"))     # website alone is useful

            has_any = has_emails or has_phones or has_social or has_whatsapp or has_website

            if has_any:
                all_companies.append(enriched)
                append_company(enriched, CONFIG["output_file"])
            else:
                # Truly nothing at all — no website, no socials, no emails
                no_contacts.append(enriched)
                print(f"  ⚠️  Nothing found for '{enriched.get('name')}' → no_contacts.json")
            # ─────────────────────────────────────────────────────────────────

            mark_done(comp["name"])
            await asyncio.sleep(rdelay())

        # Facebook enrichment pass
        fb_enriched = await enrich_from_facebook_pages(page, all_companies)
        if fb_enriched:
            print(f"\n  📘 Facebook enriched {fb_enriched} additional companies")
            save_json(all_companies, CONFIG["output_file"])

        await browser.close()

    if no_contacts:
        save_json(no_contacts, CONFIG["no_contacts_file"])

    # Summary
    with_real_email  = sum(1 for c in all_companies
                           if any("(guessed)" not in e for e in c.get("emails", [])))
    with_guessed     = sum(1 for c in all_companies
                           if any("(guessed)" in e for e in c.get("emails", []))
                           and not any("(guessed)" not in e for e in c.get("emails", [])))
    with_both        = sum(1 for c in all_companies
                           if any("(guessed)" not in e for e in c.get("emails", []))
                           and any("(guessed)" in e for e in c.get("emails", [])))
    with_whatsapp    = sum(1 for c in all_companies if c.get("whatsapp_links"))
    with_phone       = sum(1 for c in all_companies if c.get("phones"))
    with_career_page = sum(1 for c in all_companies if c.get("career_page"))

    print(f"\n{'━'*42}")
    print(f"🎉 Done!")
    print(f"   📁 Saved to companies.json  : {len(all_companies)}")
    print(f"   ✉️  Real emails only         : {with_real_email}")
    print(f"   ✉️+🤔 Real + guessed         : {with_both}")
    print(f"   🤔 Guessed emails only       : {with_guessed}")
    print(f"   💬 WhatsApp links            : {with_whatsapp}")
    print(f"   📞 Phones                    : {with_phone}")
    print(f"   🎯 Career pages found        : {with_career_page}")
    print(f"   ❌ No contacts at all        : {len(no_contacts)} → {CONFIG['no_contacts_file']}")
    print(f"\n💡 To start fresh: python tunisia_contacts.py --reset")
    print(f"💡 Scrape FB pages: python tunisia_contacts.py --fb-pages facebook_pages.txt")
    print(f"{'━'*42}")


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────

# ═════════════════════════════════════════════
#  FACEBOOK GRAPH API — JOB POST FETCHER
#  Legal path: official Graph API v22.0
#  Reads public Page feeds, filters job posts,
#  extracts phone / WhatsApp / email from text.
#
#  Setup (one-time):
#   1. developers.facebook.com → New App → Business
#   2. Add product: Facebook Login
#   3. Request: pages_read_engagement permission
#      + "Page Public Content Access" via App Review
#      (~5 business days, free)
#   4. Graph API Explorer → Get User Token
#      → GET /me/accounts → copy Page token
#   5. python tunisia_contacts.py --fb-token SHORT_TOKEN
#      → paste printed long-lived token below
# ═════════════════════════════════════════════

import requests as _requests
from datetime import timedelta as _timedelta

FB_CONFIG = {
    "app_id":            "YOUR_APP_ID",
    "app_secret":        "YOUR_APP_SECRET",
    # Long-lived Page Access Token (~60 days, renewable)
    # Run: python tunisia_contacts.py --fb-token YOUR_SHORT_TOKEN
    "page_access_token": "YOUR_LONG_LIVED_PAGE_ACCESS_TOKEN",
    "api_version":       "v22.0",
    "output_file":       "fb_jobs.json",
    "max_posts_per_page": 100,
    "lookback_days":      30,
}

# ── Tunisian recruitment & IT Pages ──────────────────────────────────────────
# To find a numeric page ID:
#   GET /{page-username}?fields=id&access_token=YOUR_TOKEN
# Or run: python tunisia_contacts.py --fb-pages-list
FB_TARGET_PAGES = [
    {"id": "TunisieEmploiOfficiel",   "name": "Tunisie Emploi"},
    {"id": "TanitJobsOfficiel",       "name": "Tanitjobs"},
    {"id": "OptimismeEmploiTunisie",  "name": "Optimisme Emploi"},
    {"id": "KeyessTunisia",           "name": "Keyess Tunisia"},
    {"id": "TunisiaJobs",             "name": "Tunisia Jobs"},
    {"id": "emploiTunisiee",          "name": "Emploi Tunisie"},
    {"id": "SiliconTunisia",          "name": "Silicon Tunisia"},
    {"id": "StartupTunisia",          "name": "Startup Tunisia"},
]

_FB_JOB_KW = [
    "recrut", "recrutement", "recrute", "embauche", "offre d'emploi",
    "offre emploi", "cherche", "poste", "candidature", "cv",
    "développeur", "developer", "ingénieur", "engineer",
    "python", "backend", "frontend", "fullstack", "full stack",
    "cdi", "cdd", "stage", "internship", "alternance",
    "postuler", "envoyer", "whatsapp", "télétravail", "remote",
    "hiring", "job opening", "apply now", "position", "opportunity",
    "software", "send cv", "join our team", "looking for",
]

_WA_REGEX = re.compile(
    r'(?:wa\.me|api\.whatsapp\.com|whatsapp[:\s]+)\s*\+?(\d[\d\s\-]{6,})',
    re.IGNORECASE
)


def _is_fb_job_post(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in _FB_JOB_KW)


def _extract_whatsapp_fb(text: str) -> list:
    links = []
    for num in re.findall(r'https?://wa\.me/\+?(\d+)', text):
        links.append(f"https://wa.me/{num}")
    for num in _WA_REGEX.findall(text):
        digits = re.sub(r'\D', '', num)
        if 8 <= len(digits) <= 12:
            if not digits.startswith("216") and len(digits) == 8:
                digits = "216" + digits
            links.append(f"https://wa.me/{digits}")
    return list(set(links))


def _parse_fb_post(post: dict, page_name: str) -> dict:
    msg      = post.get("message") or post.get("story") or ""
    phones   = extract_phones(msg)
    emails   = extract_emails(msg)
    whatsapp = _extract_whatsapp_fb(msg)
    return {
        "source":         "facebook_api",
        "post_id":        post.get("id"),
        "page_name":      page_name,
        "url":            post.get("permalink_url"),
        "name":           page_name,
        "description":    msg,
        "phones":         phones,
        "emails":         emails,
        "whatsapp_links": whatsapp,
        "social_media":   {},
        "career_page":    None,
        "website":        None,
        "has_contact":    bool(phones or emails or whatsapp),
        "created_time":   post.get("created_time", ""),
        "enriched_at":    datetime.now().isoformat(),
    }


class _FBGraph:
    BASE = "https://graph.facebook.com"

    def __init__(self, token: str, version: str = "v22.0"):
        self._s         = _requests.Session()
        self._s.params  = {"access_token": token}  # type: ignore
        self.version    = version

    def get(self, endpoint: str, params: dict = None) -> dict:
        url  = f"{self.BASE}/{self.version}/{endpoint.lstrip('/')}"
        resp = self._s.get(url, params=params or {}, timeout=20)
        data = resp.json()
        if "error" in data:
            raise RuntimeError(
                f"Graph API {data['error'].get('code')}: {data['error'].get('message')}"
            )
        return data

    def resolve(self, pid: str) -> dict:
        return self.get(pid, {"fields": "id,name,fan_count"})

    def feed(self, pid: str, limit=100, since=None, after=None) -> dict:
        p = {"fields": "id,message,story,created_time,permalink_url",
             "limit": min(limit, 100)}
        if since: p["since"] = since
        if after: p["after"] = after
        return self.get(f"{pid}/feed", p)


def fetch_facebook_job_posts(
    pages: list = None,
    lookback_days: int = None,
    max_posts: int = None,
    output_file: str = None,
) -> list:
    """
    Fetch job-offer posts from Tunisian recruitment Pages via Facebook Graph API.
    Results saved to fb_jobs.json (same schema as companies.json).

    Requirements:
      - FB_CONFIG['page_access_token'] must be set
      - 'Page Public Content Access' must be approved in App Review
        to read pages you don't own
    """
    token = FB_CONFIG.get("page_access_token", "")
    if not token or "YOUR" in token:
        print("\nℹ️  Facebook API skipped — no token set.")
        print("   Run: python tunisia_contacts.py --fb-token YOUR_SHORT_TOKEN")
        return []

    pages       = pages       or FB_TARGET_PAGES
    lookback    = lookback_days or FB_CONFIG["lookback_days"]
    max_posts   = max_posts   or FB_CONFIG["max_posts_per_page"]
    output_file = output_file or FB_CONFIG["output_file"]
    since_ts    = int((datetime.now() - _timedelta(days=lookback)).timestamp())

    api      = _FBGraph(token, FB_CONFIG["api_version"])
    all_jobs = []

    print(f"\n{'━'*42}")
    print(f"📘 Facebook Graph API — fetching job posts")
    print(f"   Pages     : {len(pages)}")
    print(f"   Lookback  : {lookback} days")
    print(f"{'━'*42}")

    for page_info in pages:
        pid  = page_info["id"]
        name = page_info["name"]
        print(f"\n  📄 {name} ({pid})")

        try:
            resolved = api.resolve(pid)
            numeric  = resolved.get("id", pid)
            print(f"     ✅ ID: {numeric} | Fans: {resolved.get('fan_count', '?'):,}")
        except RuntimeError as e:
            print(f"     ⚠️  Could not resolve page: {e}")
            if "190" in str(e) or "permission" in str(e).lower():
                print("        → Submit for 'Page Public Content Access' in App Review")
            continue

        page_jobs, after, fetched = [], None, 0
        while fetched < max_posts:
            try:
                batch = api.feed(numeric,
                                 limit=min(100, max_posts - fetched),
                                 since=since_ts, after=after)
            except RuntimeError as e:
                print(f"     ⚠️  Feed error: {e}")
                break

            posts = batch.get("data", [])
            if not posts:
                break

            new = 0
            for post in posts:
                fetched += 1
                msg = post.get("message") or post.get("story") or ""
                if not msg or not _is_fb_job_post(msg):
                    continue
                job = _parse_fb_post(post, name)
                page_jobs.append(job)
                append_company(job, output_file)
                new += 1
                if job["has_contact"]:
                    print(f"     ✅ [{post.get('created_time','')[:10]}] job post with contact")
                    if job["whatsapp_links"]: print(f"        💬 {job['whatsapp_links']}")
                    if job["emails"]:         print(f"        ✉️  {job['emails']}")
                    if job["phones"]:         print(f"        📞 {job['phones']}")

            print(f"     Batch: {len(posts)} posts → {new} job posts")
            paging = batch.get("paging", {})
            after  = paging.get("cursors", {}).get("after")
            if not after or not paging.get("next"):
                break
            import time as _time; _time.sleep(1)

        all_jobs.extend(page_jobs)
        print(f"     Total job posts from {name}: {len(page_jobs)}")
        import time as _time; _time.sleep(2)

    with_contact = sum(1 for j in all_jobs if j.get("has_contact"))
    print(f"\n  📘 Facebook API done — {len(all_jobs)} job posts, {with_contact} with contact info")
    print(f"     Saved → {output_file}")
    return all_jobs


def fb_exchange_token(short_token: str) -> str:
    """Exchange a short-lived FB token for a long-lived one. Run once, paste result into FB_CONFIG."""
    url  = f"https://graph.facebook.com/{FB_CONFIG['api_version']}/oauth/access_token"
    resp = _requests.get(url, params={
        "grant_type":        "fb_exchange_token",
        "client_id":         FB_CONFIG["app_id"],
        "client_secret":     FB_CONFIG["app_secret"],
        "fb_exchange_token": short_token,
    }, timeout=15)
    data = resp.json()
    if "access_token" in data:
        print(f"✅ Long-lived token (~{data.get('expires_in',0)//86400} days):")
        print(f"   {data['access_token']}")
        print(f"\n👉 Paste into FB_CONFIG['page_access_token'] in tunisia_contacts.py")
        return data["access_token"]
    raise RuntimeError(f"Token exchange failed: {data}")


def fb_list_pages(token: str):
    """List pages you manage — find numeric IDs for FB_TARGET_PAGES."""
    api  = _FBGraph(token, FB_CONFIG["api_version"])
    data = api.get("me/accounts", {"fields": "id,name,fan_count,category"})
    print(f"\n📄 Your managed pages ({len(data.get('data', []))}):")
    for p in data.get("data", []):
        print(f"   {p['name']:<40} ID: {p['id']}  |  {p.get('category','')}")


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Tunisia IT Company Contacts Scraper")
    parser.add_argument("--source", choices=["kompass", "techbehemoths", "tech216"],
                        default=None, help="Run only one source (default: all)")
    parser.add_argument("--reset", action="store_true",
                        help="Wipe all progress and output files, start fresh")
    parser.add_argument("--fb-pages", metavar="FILE", default=None,
                        help="Scrape Facebook page URLs from a .txt file (one per line)")
    parser.add_argument("--fb",          action="store_true",
                        help="Fetch job posts from FB_TARGET_PAGES via Graph API")
    parser.add_argument("--fb-token",    metavar="SHORT_TOKEN",
                        help="Exchange short-lived FB token for long-lived one (run once)")
    parser.add_argument("--fb-pages-list", action="store_true",
                        help="List your managed Facebook pages (to find page IDs)")
    parser.add_argument("--fb-lookback", type=int, default=30,
                        help="Days to look back for FB posts (default: 30)")
    args = parser.parse_args()

    if args.reset:
        reset_progress()
    elif args.fb_token:
        fb_exchange_token(args.fb_token)
    elif args.fb_pages_list:
        token = FB_CONFIG.get("page_access_token", "")
        if "YOUR" in token:
            print("❌ Set FB_CONFIG['page_access_token'] first")
        else:
            fb_list_pages(token)
    elif args.fb:
        fetch_facebook_job_posts(lookback_days=args.fb_lookback)
    elif args.fb_pages:
        async def run_fb_only():
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-blink-features=AutomationControlled"]
                )
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1280, "height": 800},
                )
                page = await context.new_page()
                results = await scrape_fb_pages_from_file(page, args.fb_pages)
                await browser.close()
            if results:
                save_json(results, "facebook_contacts.json")
                print(f"\n✅ Saved {len(results)} entries → facebook_contacts.json")
        asyncio.run(run_fb_only())
    else:
        asyncio.run(run(source_filter=args.source))