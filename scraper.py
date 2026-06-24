"""
scraper.py — CareerBot data engine (Session 1 rewrite)

Sources:
  1A  Internshala — Indian fresher/intern roles (HTML)
  1B  Remotive    — Remote tech jobs (free JSON API)
  1C  Arbeitnow   — International tech (free JSON API)
  2   60 company career pages (MNCs / startups / banks / govt)

Flow: DB-first → live scrape if stale → upsert → return
"""

import json, time, random, re, hashlib, logging
from datetime import datetime
from urllib.parse import urljoin, quote_plus

import requests, cloudscraper
from bs4 import BeautifulSoup
from fake_useragent import UserAgent

from database import init_db, upsert_jobs, query_jobs, get_db_stats, mark_stale, log_scrape

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# ── HTML parser ───────────────────────────────────────────────────────────────
try:
    import lxml; HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"
    logger.warning("lxml not installed — using html.parser")

# ── User-agent ────────────────────────────────────────────────────────────────
FALLBACK_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
try:    _ua = UserAgent()
except: _ua = None

def _headers():
    try:
        a = _ua.random if _ua else FALLBACK_UA
        if not a or "Mozilla" not in a: a = FALLBACK_UA
    except: a = FALLBACK_UA
    return {"User-Agent": a,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive", "Cache-Control": "no-cache"}

def safe_get(url, use_cs=False, timeout=20):
    try:
        if use_cs:
            s = cloudscraper.create_scraper(
                browser={"browser":"chrome","platform":"windows","mobile":False})
            r = s.get(url, headers=_headers(), timeout=timeout)
        else:
            r = requests.Session().get(url, headers=_headers(),
                                        timeout=timeout, allow_redirects=True)
        return (r, None) if r.status_code == 200 else (None, f"HTTP {r.status_code}")
    except Exception as e:
        return None, str(e)

def _delay(lo=0.8, hi=2.0): time.sleep(random.uniform(lo, hi))

# ── Salary ────────────────────────────────────────────────────────────────────
def salary_lpa(text):
    if not text: return None
    t = text.lower().replace(",","")
    m = re.search(r'(\d+(\.\d+)?)\s*-?\s*\d*(\.\d+)?\s*lpa', t)
    if m: return float(m.group(1))
    m = re.search(r'₹\s*(\d+(\.\d+)?)\s*l', t)
    if m: return float(m.group(1))
    m = re.search(r'(\d[\d,]*)\s*/\s*month', t)
    if m: return round(int(m.group(1).replace(",",""))*12/100000, 2)
    return None

# ── Role relevance ────────────────────────────────────────────────────────────
_KEYWORDS = {
    "software engineer":      {"i":["software engineer","software developer","swe","sde"],          "e":[]},
    "python developer":       {"i":["python"],                                                        "e":[]},
    "java developer":         {"i":["java"],                                                          "e":["javascript","node"]},
    "full stack developer":   {"i":["full stack","fullstack","full-stack"],                           "e":[]},
    "frontend developer":     {"i":["frontend","front end","front-end","react developer","ui developer"],"e":["backend","back-end"]},
    "backend developer":      {"i":["backend","back end","back-end","api developer","server side"],   "e":["frontend","front-end"]},
    "data analyst":           {"i":["data analyst","analytics","bi analyst"],                        "e":["data scientist"]},
    "data scientist":         {"i":["data scientist","data science","ml scientist"],                  "e":[]},
    "ai/ml engineer":         {"i":["machine learning","ml engineer","ai engineer","llm","nlp","deep learning"],"e":[]},
    "devops engineer":        {"i":["devops","site reliability","sre","platform engineer"],           "e":[]},
    "cloud engineer":         {"i":["cloud engineer","cloud architect","aws engineer","azure engineer"],"e":[]},
    "cybersecurity engineer": {"i":["security engineer","cybersecurity","infosec","penetration"],     "e":[]},
    "qa/test engineer":       {"i":["qa engineer","test engineer","quality assurance","sdet","automation tester"],"e":[]},
    "business analyst":       {"i":["business analyst","business analysis","product analyst"],        "e":["data analyst"]},
    "mobile app developer":   {"i":["mobile","android","ios","flutter","react native"],               "e":[]},
}

def _matches(title: str, role: str) -> bool:
    t = (title or "").lower(); r = role.lower().strip()
    spec = _KEYWORDS.get(r)
    if not spec:
        words = [w for w in r.replace("/"," ").split() if len(w)>2]
        return all(w in t for w in words) if words else True
    if spec["e"] and any(ex in t for ex in spec["e"]): return False
    return any(inc in t for inc in spec["i"])

def filter_role(jobs, role): return [j for j in jobs if _matches(j.get("title",""), role)]

# ── Load data ─────────────────────────────────────────────────────────────────
with open("data.json") as _f: _D = json.load(_f)
_COMPANIES  = _D["companies"]
_INS_CAT    = _D["internshala"]["category_map"]
_INS_LOC    = _D["internshala"]["location_map"]
_REM_CAT    = _D["remotive_categories"]

DEPT_ROLE = {
    "CSE":"Software Engineer","CSE (AIML)":"AI/ML Engineer","CSE (DS)":"Data Scientist",
    "ECE":"Embedded Systems Engineer","EEE":"Electrical Engineer",
    "MECH":"Mechanical Engineer","CIVIL":"Civil Engineer","IT":"IT Support Engineer",
}

# ─────────────────────────────────────────────────────────────────────────────
# Stage 1A — Internshala
# ─────────────────────────────────────────────────────────────────────────────
def scrape_internshala(role, location, opp_type, stats):
    jobs = []
    cat      = _INS_CAT.get(role, "computer-science")
    loc_slug = _INS_LOC.get(location, location.lower().replace(" ","-"))
    is_int   = "intern" in opp_type.lower()

    urls = ([f"https://internshala.com/internships/{cat}-internship-in-{loc_slug}/",
             f"https://internshala.com/internships/internship-in-{loc_slug}/"] if is_int
            else
            [f"https://internshala.com/fresher-jobs/{cat}-jobs-in-{loc_slug}/",
             f"https://internshala.com/jobs/{cat}-jobs-in-{loc_slug}/",
             f"https://internshala.com/fresher-jobs/{cat}-jobs/"])

    resp = used_url = None
    for url in urls:
        logger.info("[Internshala] %s", url)
        r, err = safe_get(url, use_cs=True)
        stats["pages_scraped"] += 1
        if r and len(r.text) > 2000: resp = r; used_url = url; break
        if err:
            stats.setdefault("debug_notes",[]).append(f"Internshala {role}@{location}: {err}")
        _delay(0.4, 0.9)

    stats["portals_searched"] += 1
    if not resp: return jobs

    soup  = BeautifulSoup(resp.text, HTML_PARSER)
    cards = (soup.select("div.internship_meta") or
             soup.select("div.individual_internship") or
             soup.select(".individual_job_card"))

    if not cards:
        note = (f"Internshala 200 OK, 0 cards for '{role}' in {location} "
                f"(page title: {soup.title.get_text(strip=True) if soup.title else '?'})")
        logger.warning(note)
        stats.setdefault("debug_notes",[]).append(note)
        return jobs

    for card in cards:
        try:
            # title / link
            t_el = (card.select_one("a.view_detail_button") or
                    card.select_one(".profile a") or
                    card.select_one("a[href*='/internship/detail/']") or
                    card.select_one("a[href*='/job/detail/']"))
            if not t_el: continue
            title = t_el.get_text(strip=True) or role

            # company
            c_el = (card.select_one("a.link_display_like_text") or
                    card.select_one(".company-name"))
            company = " ".join(c_el.get_text(strip=True).split()) if c_el else "Company on Internshala"

            # location
            l_el = card.select_one("#location_names") or card.select_one(".location_link")
            loc  = l_el.get_text(strip=True) if l_el else location

            # stipend
            s_el = (card.select_one("span.stipend") or card.select_one("[class*='stipend']"))
            stip = s_el.get_text(strip=True) if s_el else None

            # link — must be a specific detail page, never a generic fallback
            link = ""
            if t_el.name == "a" and t_el.has_attr("href"): link = t_el["href"]
            if not link:
                a = card.select_one("a[href*='/internship/detail/'], a[href*='/job/detail/']")
                link = a["href"] if a else None
            if not link: continue
            if not link.startswith("http"): link = urljoin("https://internshala.com", link)

            jobs.append({
                "title": title, "company": company, "location": loc,
                "employment_type": "Internship" if is_int else "Full-time",
                "work_mode": "Remote" if "work from home" in loc.lower() else "On-site",
                "experience": "Internship" if is_int else "Fresher",
                "salary_lpa": salary_lpa(stip), "salary_text": stip or "Not Disclosed",
                "source": "Internshala", "company_type": "Aggregator",
                "application_link": link, "company_logo": None,
                "description": f"{title} at {company} — Internshala.",
                "domain": "Software_Product_Engineering",
                "posted_date": datetime.now().strftime("%Y-%m-%d"),
                "role_matched": role,
            })
        except Exception as e:
            logger.debug("Internshala card: %s", e)

    logger.info("  → %d from Internshala — '%s' in %s", len(jobs), role, location)
    return jobs


# ─────────────────────────────────────────────────────────────────────────────
# Stage 1B — Remotive
# ─────────────────────────────────────────────────────────────────────────────
def scrape_remotive(role, stats, n=60):
    cat  = _REM_CAT.get(role, "software-dev")
    url  = f"https://remotive.com/api/remote-jobs?category={cat}&limit={n}"
    logger.info("[Remotive] role='%s' cat='%s'", role, cat)
    resp, err = safe_get(url)
    stats["pages_scraped"] += 1; stats["portals_searched"] += 1
    if err:
        stats.setdefault("debug_notes",[]).append(f"Remotive {role}: {err}")
        return []
    try: listings = resp.json().get("jobs", [])
    except: return []
    jobs = []
    for item in listings:
        link = item.get("url")
        if not link: continue
        sal = item.get("salary","") or ""
        jobs.append({
            "title": item.get("title", role), "company": item.get("company_name","Remote Company"),
            "location": "Remote", "employment_type": "Full-time", "work_mode": "Remote",
            "experience": "Fresher", "salary_lpa": salary_lpa(sal), "salary_text": sal or "Not Disclosed",
            "source": "Remotive", "company_type": "Product Company",
            "application_link": link, "company_logo": item.get("company_logo"),
            "description": (item.get("description","") or "")[:300],
            "domain": "Software_Product_Engineering",
            "posted_date": (item.get("publication_date") or datetime.now().strftime("%Y-%m-%d"))[:10],
            "role_matched": role,
        })
    logger.info("  → %d raw Remotive for '%s'", len(jobs), role)
    return jobs


# ─────────────────────────────────────────────────────────────────────────────
# Stage 1C — Arbeitnow
# ─────────────────────────────────────────────────────────────────────────────
def scrape_arbeitnow(role, stats, n=30):
    url = f"https://www.arbeitnow.com/api/job-board-api?search={quote_plus(role)}&page=1"
    logger.info("[Arbeitnow] role='%s'", role)
    resp, err = safe_get(url)
    stats["pages_scraped"] += 1; stats["portals_searched"] += 1
    if err:
        stats.setdefault("debug_notes",[]).append(f"Arbeitnow {role}: {err}")
        return []
    try: items = resp.json().get("data", [])
    except: return []
    jobs = []
    for item in items[:n]:
        link = item.get("url")
        if not link: continue
        try:    pd = datetime.fromtimestamp(item["created_at"]).strftime("%Y-%m-%d")
        except: pd = datetime.now().strftime("%Y-%m-%d")
        jobs.append({
            "title": item.get("title", role), "company": item.get("company_name","Company"),
            "location": item.get("location","International"),
            "employment_type": "Full-time",
            "work_mode": "Remote" if item.get("remote") else "On-site",
            "experience": "Fresher", "salary_lpa": None, "salary_text": "Not Disclosed",
            "source": "Arbeitnow", "company_type": "Product Company",
            "application_link": link, "company_logo": None,
            "description": (item.get("description","") or "")[:300],
            "domain": "Software_Product_Engineering",
            "posted_date": pd, "role_matched": role,
        })
    logger.info("  → %d Arbeitnow for '%s'", len(jobs), role)
    return jobs


# ─────────────────────────────────────────────────────────────────────────────
# Stage 2 — Company career pages
# ─────────────────────────────────────────────────────────────────────────────
def scrape_company(company, role, location, opp_type, stats):
    is_int = "intern" in opp_type.lower()
    url = (company["careers_url"]
           .replace("{role}", quote_plus(role))
           .replace("{location}", quote_plus(location)))
    stats["companies_searched"] += 1; stats["pages_scraped"] += 1
    resp, err = safe_get(url, use_cs=True)
    if err: return []
    soup  = BeautifulSoup(resp.text, HTML_PARSER)
    cards = soup.select(".job,.position,.opening,.career-item,li.job-listing")[:10]
    jobs  = []
    for card in cards:
        try:
            t_el = card.select_one("h2,h3,h4,.title,.position-title,a")
            l_el = card.select_one("a[href]")
            if not t_el or not l_el: continue
            title = t_el.get_text(strip=True)
            link  = l_el["href"]
            if not link.startswith("http"): link = urljoin(url, link)
            d_el = card.select_one("p,.desc,.summary")
            desc = d_el.get_text(strip=True) if d_el else f"{title} at {company['name']}."
            jobs.append({
                "title": title, "company": company["name"], "location": location,
                "employment_type": "Internship" if is_int else "Full-time",
                "work_mode": "Hybrid", "experience": "Internship" if is_int else "Fresher",
                "salary_lpa": None, "salary_text": "Not Disclosed",
                "source": company["name"]+" Careers",
                "company_type": company.get("company_type","MNC"),
                "application_link": link, "company_logo": company.get("logo"),
                "description": desc[:400], "domain": company.get("domain","Software_Product_Engineering"),
                "posted_date": datetime.now().strftime("%Y-%m-%d"), "role_matched": role,
            })
        except Exception as e:
            logger.debug("Company card %s: %s", company["name"], e)
    return jobs


# ─────────────────────────────────────────────────────────────────────────────
# Filters
# ─────────────────────────────────────────────────────────────────────────────
def apply_filters(jobs, f):
    out = []
    emp  = set(f.get("employment_types",[]))
    mode = set(f.get("work_modes",[]))
    ct   = set(f.get("company_types",[]))
    msal = f.get("min_salary_lpa")
    nd   = f.get("salary_not_disclosed_ok", True)
    unp  = f.get("include_unpaid", True)
    for j in jobs:
        if emp  and j.get("employment_type") not in emp:  continue
        if mode and j.get("work_mode")        not in mode: continue
        if ct   and j.get("company_type")     not in ct:   continue
        sal = j.get("salary_lpa")
        if sal is None:
            if not nd: continue
        elif msal is not None and sal < msal: continue
        if not unp and j.get("employment_type")=="Internship" and not sal: continue
        out.append(j)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Background full refresh (called by APScheduler every 6 h)
# ─────────────────────────────────────────────────────────────────────────────
def full_refresh(roles=None, locations=None):
    init_db()
    roles     = roles     or _D["roles"]
    locations = locations or ["Hyderabad","Bengaluru","Chennai","Remote","Mumbai","Pune"]
    start = time.time(); total = 0

    for role in roles:
        rj = []
        for loc in locations:
            rj.extend(scrape_internshala(role, loc, "Fresher Jobs",
                                         {"pages_scraped":0,"portals_searched":0}))
            _delay()
        rj.extend(scrape_remotive(role, {"pages_scraped":0,"portals_searched":0}))
        _delay(0.3,0.7)
        rj.extend(scrape_arbeitnow(role, {"pages_scraped":0,"portals_searched":0}))
        _delay(0.3,0.7)
        rj    = filter_role(rj, role)
        total += upsert_jobs(rj)

    # Tier-A companies, priority roles only
    for co in [c for c in _COMPANIES if c.get("tier")=="A"]:
        for role in ["Software Engineer","AI/ML Engineer","Data Scientist",
                     "Full Stack Developer","DevOps Engineer"]:
            cj = scrape_company(co, role, "Hyderabad", "Fresher Jobs",
                                {"companies_searched":0,"pages_scraped":0})
            upsert_jobs(filter_role(cj, role))
            _delay(0.4, 0.9)

    mark_stale(72)
    dur = round(time.time()-start, 1)
    log_scrape("full_refresh", total, dur)
    logger.info("Full refresh: %d new jobs in %ss", total, dur)
    return {"new_jobs": total, "duration_s": dur}


# ─────────────────────────────────────────────────────────────────────────────
# Main orchestrator — called by every /api/search request
# ─────────────────────────────────────────────────────────────────────────────
def run_scraper(filters: dict, max_results) -> dict:
    init_db()
    t0    = time.time()
    is_ul = str(max_results).lower() in ("unlimited","-1","all") or max_results == -1
    target = 10_000 if is_ul else max(1, int(max_results))

    roles = filters.get("roles") or []
    if not roles:
        roles = [DEPT_ROLE.get(filters.get("department","CSE"), "Software Engineer")]

    opp_type  = filters.get("opportunity_type","Fresher Jobs")
    locations = filters.get("locations") or ["Hyderabad"]

    stats = {
        "portals_searched":0, "companies_searched":0,
        "pages_scraped":0,    "jobs_found":0,
        "duration_seconds":0, "stage_reached":0,
        "domains_mapped": _D["domains"][:2],
        "roles_searched": roles, "is_unlimited": is_ul,
        "debug_notes":[], "db_stats":{},
        "source_counts": {},
    }

    # ── DB-first ──────────────────────────────────────────────────────────────
    db_jobs = query_jobs(
        roles=roles, locations=locations,
        employment_types=filters.get("employment_types",[]),
        work_modes=filters.get("work_modes",[]),
        company_types=filters.get("company_types",[]),
        min_salary=filters.get("min_salary_lpa"),
        salary_nd_ok=filters.get("salary_not_disclosed_ok",True),
        include_unpaid=filters.get("include_unpaid",True),
        limit=target if not is_ul else 5000,
    )
    stats["db_stats"] = get_db_stats()

    if len(db_jobs) >= min(target, 15) and not is_ul:
        final = db_jobs[:target]
        stats["jobs_found"] = len(final)
        stats["duration_seconds"] = round(time.time()-t0, 1)
        stats["stage_reached"] = 0
        stats["source_counts"] = _count_sources(final)
        logger.info("DB cache hit: %d jobs", len(final))
        return {"jobs": final, "stats": stats}

    # ── Live scrape ───────────────────────────────────────────────────────────
    all_jobs = list(db_jobs)
    stats["stage_reached"] = 1

    for role in roles:
        rj = []
        for loc in locations:
            rj.extend(scrape_internshala(role, loc, opp_type, stats))
            _delay()
        rj.extend(scrape_remotive(role, stats))
        _delay(0.3, 0.7)
        rj.extend(scrape_arbeitnow(role, stats))
        _delay(0.3, 0.7)
        rj = filter_role(rj, role)
        upsert_jobs(rj)
        all_jobs.extend(rj)
        if len(all_jobs) >= target and not is_ul: break

    if is_ul or len(all_jobs) < target:
        stats["stage_reached"] = 2
        cap = len(_COMPANIES) if is_ul else min(len(_COMPANIES), 20)
        for role in roles:
            cj = []
            for co in _COMPANIES[:cap]:
                cj.extend(scrape_company(co, role, locations[0], opp_type, stats))
                _delay(0.4, 0.8)
            cj = filter_role(cj, role)
            upsert_jobs(cj)
            all_jobs.extend(cj)
            if len(all_jobs) >= target and not is_ul: break

    stats["stage_reached"] = 3

    # dedup
    seen, unique = set(), []
    for j in all_jobs:
        fp = hashlib.md5(f"{j.get('title','').lower()}|{j.get('company','').lower()}".encode()).hexdigest()
        if fp not in seen: seen.add(fp); unique.append(j)

    unique = apply_filters(unique, filters)
    final  = unique if is_ul else unique[:target]

    stats["jobs_found"]       = len(final)
    stats["duration_seconds"] = round(time.time()-t0, 1)
    stats["source_counts"]    = _count_sources(final)
    return {"jobs": final, "stats": stats}


def _count_sources(jobs):
    c = {}
    for j in jobs:
        s = j.get("source","?")
        c[s] = c.get(s, 0) + 1
    return c