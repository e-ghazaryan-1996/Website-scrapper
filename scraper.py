#!/usr/bin/env python3
"""Reads remote job boards directly, through their APIs, RSS feeds and public pages.

  scraper.py search                 new jobs since the last mark-seen (default window: 3 days)
  scraper.py search --days 7 --all  wider window, ignore the seen list
  scraper.py search --only himalayas,djinni
  scraper.py mark-seen              after results are posted: remember what the last search listed
  scraper.py read URL [URL ...]     print one job page as clean text

What to look for is set in config.json (copy config.example.json).
Needs beautifulsoup4 and lxml. Prefers official APIs and RSS feeds, sends one request
at a time per site, identifies itself honestly, and obeys robots.txt for web pages.
"""
import argparse, concurrent.futures as cf, html, json, math, re, sys, time
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
SEEN, LAST = HERE / "seen.json", HERE / "last-search.json"
CONFIG = next(p for p in (HERE / "config.json", HERE / "config.example.json") if p.exists())
CFG = json.loads(CONFIG.read_text())
UA = "PersonalJobSearch/1.0 (low-volume personal job search script)"
UTC = timezone.utc

# ---------- fetching ----------

class FetchError(Exception):
    pass

def _open(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")

def network_reason(host, e):
    if "403" in str(e) and "unnel" in str(e):
        return f"{host} is not allowed by this environment's network settings"
    return f"{host}: {e}"

def fetch(url, tries=2):
    host = urllib.parse.urlsplit(url).hostname
    for attempt in range(1, tries + 1):
        try:
            return _open(url)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and attempt < tries:
                wait = e.headers.get("Retry-After", "")
                if wait.isdigit() and int(wait) > 120:      # a used-up quota, not a short pause
                    raise FetchError(f"{host} answered HTTP {e.code}, asks to wait {int(wait) // 60} minutes")
                time.sleep(min(int(wait), 60) if wait.isdigit() and int(wait) else 30 if e.code == 429 else 5)
                continue
            raise FetchError(f"{host} answered HTTP {e.code}")
        except OSError as e:
            if attempt == 1 and "unnel" not in str(e):
                time.sleep(3)
                continue
            raise FetchError(network_reason(host, e))

_robots = {}

def robots_allows(url, text=None):
    """Longest matching rule wins; * and $ wildcards are supported (urllib's parser lacks them)."""
    p = urllib.parse.urlsplit(url)
    if text is None:
        if p.netloc not in _robots:
            try:
                _robots[p.netloc] = _open(f"{p.scheme}://{p.netloc}/robots.txt")
            except urllib.error.HTTPError as e:
                _robots[p.netloc] = "" if 400 <= e.code < 500 else "User-agent: *\nDisallow: /"
            except OSError as e:
                raise FetchError(network_reason(p.hostname, e))
        text = _robots[p.netloc]
    groups, agents, in_rules = {}, [], False
    for line in text.splitlines():
        key, _, val = line.split("#")[0].partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(val.lower())
        elif key in ("allow", "disallow"):
            in_rules = True
            for a in agents:
                groups.setdefault(a, []).append((key == "allow", val))
    target = (p.path or "/") + ("?" + p.query if p.query else "")
    best = (0, True)
    for allow, pat in groups.get("personaljobsearch", groups.get("*", [])):
        rx = re.escape(pat).replace(r"\*", ".*")
        rx = rx[:-2] + "$" if rx.endswith(r"\$") else rx
        if pat and re.match(rx, target):
            best = max(best, (len(pat), allow))
    return best[1]

def fetch_page(url):
    if not robots_allows(url):
        raise FetchError(f"robots.txt does not allow {url}")
    return fetch(url)

# ---------- helpers ----------

def text_of(markup):
    return re.sub(r"\s+", " ", BeautifulSoup(markup or "", "lxml").get_text(" ")).strip()

def when(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, UTC)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        d = parsedate_to_datetime(v)
    return d if d.tzinfo else d.replace(tzinfo=UTC)

def clean_url(u):
    p = urllib.parse.urlsplit(u)
    keep = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if k in ("id", "job_id", "gh_jid")]   # parameters that name the job
    return urllib.parse.urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip("/"), urllib.parse.urlencode(keep), ""))

def job(source, title, company, url, location, posted=None, body="", tags="", note="", local=False):
    return dict(source=source, title=" ".join(html.unescape(title).split()), company=html.unescape(company or "").strip(),
                url=clean_url(url), location=re.sub(r"[\U0001F000-\U0001FAFF\s]+", " ", location or "").strip(), posted=when(posted), body=text_of(body),
                tags=tags or "", note=note, local=local)

def ld_postings(markup):
    out = []
    for s in BeautifulSoup(markup, "lxml").find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "", strict=False)
        except ValueError:
            continue
        out += [x for x in (data if isinstance(data, list) else [data])
                if isinstance(x, dict) and x.get("@type") == "JobPosting"]
    return out

def ld_places(p, key):
    """Country, region or city names from a schema.org location field."""
    v, out = p.get(key) or [], []
    for x in v if isinstance(v, list) else [v]:
        a = x.get("address") or {}
        parts = [x.get("name"), a.get("addressRegion"), a.get("addressCountry")]
        out += [str(y) for y in parts if y]
    return ", ".join(dict.fromkeys(out))

# ---------- sources: urls() lists what to fetch, parse(text) returns jobs ----------

def parse_himalayas(t):
    return [job("Himalayas", j["title"], j["companyName"], j["guid"],
                ", ".join(x["name"] if isinstance(x, dict) else x for x in j["locationRestrictions"]) or "Worldwide",
                j["pubDate"], j["description"], " ".join(j.get("categories") or []))
            for j in json.loads(t)["jobs"]]

def parse_djinni_rss(t):
    return [job("Djinni", i.findtext("title"), "", i.findtext("link"), "", i.findtext("pubDate"), i.findtext("description"))
            for i in ET.fromstring(t.encode()).iter("item")]

def posting_location(p):
    loc = ld_places(p, "applicantLocationRequirements")
    if p.get("jobLocationType") == "TELECOMMUTE":
        return loc or "Worldwide"
    return "On-site or hybrid: " + (ld_places(p, "jobLocation") or loc or "?")

def parse_djinni_page(t):
    return [job("Djinni", p["title"], (p.get("hiringOrganization") or {}).get("name"), p["url"], posting_location(p),
                None, p.get("description")) for p in ld_postings(t)]

def parse_staff(t):
    out = []
    for c in BeautifulSoup(t, "lxml").select("article.jc-card"):
        a, g = c.select_one("a.jc-title"), lambda q: (c.select_one(q).get_text(" ", strip=True) if c.select_one(q) else "")
        if a:
            remote = "remote" in g(".jc-remote").lower()
            out.append(job("staff.am", a.get_text(strip=True), g(".jc-company"), urllib.parse.urljoin("https://staff.am", a["href"]),
                           f"{g('.jc-city')} (remote)" if remote else f"{g('.jc-city')}, Armenia",
                           note="apply by " + g(".jc-date"), local=HOME == "Armenia"))
    return out

def parse_remoteyeah(t):
    out = []
    for c in BeautifulSoup(t, "lxml").select("article.job-card"):
        a, comp = c.select_one("a.job-card-title"), c.select_one(".job-card-company")
        name = c.select_one(".job-card-title-text") or a
        if a:
            out.append(job("RemoteYeah", name.get_text(" ", strip=True), comp.get_text(" ", strip=True) if comp else "", a["href"],
                           ", ".join(x.get_text(" ", strip=True) for x in c.select(".job-card-tag-location")),
                           tags=" ".join(x.get_text(" ", strip=True) for x in c.select(".job-card-tag-skill"))))
    return out

def parse_wwr(t):
    out = []
    for i in ET.fromstring(t.encode()).iter("item"):
        company, _, title = (i.findtext("title") or "").partition(":")
        if not title:
            company, title = "", company
        loc = re.sub(r"[\U0001F1E6-\U0001F1FF]", "", i.findtext("country") or "") or i.findtext("region") or ""
        out.append(job("We Work Remotely", title, company, i.findtext("guid") or i.findtext("link"), loc,
                       i.findtext("pubDate"), i.findtext("description"), i.findtext("skills")))
    return out

def parse_jobicy(t):
    return [job("Jobicy", j["jobTitle"], j["companyName"], j["url"], j.get("jobGeo"), j["pubDate"], j.get("jobDescription"))
            for j in json.loads(t).get("jobs", [])]

def parse_remoteok(t):
    return [job("Remote OK", j["position"], j["company"], j["url"], j.get("location"), j["date"], j.get("description"),
                " ".join(j.get("tags") or [])) for j in json.loads(t) if j.get("position")]

def parse_workable(t):
    return [job("Workable", j["title"], (j.get("company") or {}).get("title"), j["url"],
                ", ".join(x for x in j.get("locations") or [] if x != "TELECOMMUTE") if j.get("workplace") == "remote"
                else "On-site or hybrid: " + ", ".join(j.get("locations") or ["?"]),
                j["created"], j.get("description", "") + " " + (j.get("requirementsSection") or "")) for j in json.loads(t)["jobs"]]

def parse_remotefirst(t):
    return [job("Remote First Jobs", j["title"], j["company_name"], j["url"], ", ".join(j.get("locations") or []),
                j["published_at"], j.get("description")) for j in json.loads(t)["jobs"]]

def parse_nomads(t):
    return [job("Working Nomads", j["title"], j["company_name"], j["url"], j.get("location"), j["pub_date"],
                j.get("description"), j.get("tags")) for j in json.loads(t)]

def rss_items(t):
    t = re.sub(r"&(?!#?\w+;)", "&amp;", re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t))
    return ET.fromstring(t.encode()).iter("item")

def parse_rwfa(t):
    out = []
    for i in rss_items(t):
        title, _, company = (i.findtext("title") or "").rpartition(" at ")
        out.append(job("Real Work From Anywhere", title or company, company if title else "", i.findtext("link"), "Worldwide",
                       i.findtext("pubDate"), i.findtext("description")))
    return out

def parse_cryptojobs(t):
    return [job("Crypto Jobs List", i.findtext("title"), i.findtext("{http://purl.org/dc/elements/1.1/}creator"), i.findtext("link"),
                i.findtext("location"), i.findtext("pubDate"), i.findtext("description")) for i in rss_items(t)]

def parse_web3(t):
    out = []
    for r in BeautifulSoup(t, "lxml").select("tr[data-jobid]"):
        title, comp, date = r.select_one("h2"), r.select_one("h3"), r.select_one("time[datetime]")
        link = r.get("data-link") or (title and title.find_parent("a") or {}).get("href")
        if title and link:
            out.append(job("Web3 Career", title.get_text(" ", strip=True), comp.get_text(" ", strip=True) if comp else "",
                           urllib.parse.urljoin("https://web3.career", link),
                           ", ".join(a.get_text(" ", strip=True) for a in r.select(".job-location-mobile a")), date["datetime"] if date else None,
                           tags=" ".join(a.get_text(" ", strip=True) for a in r.select(".cell-tags a"))))
    return out

def ago(text):
    m = re.search(r"(\d+|an?)\s*(min|hour|day|week|month)", text or "")
    if not m:
        return None
    n = int(m[1]) if m[1].isdigit() else 1
    return (datetime.now(UTC) - timedelta(minutes=n * {"min": 1, "hour": 60, "day": 1440, "week": 10080, "month": 43200}[m[2]])).isoformat()

def parse_dailyremote(t):
    out = []
    for c in BeautifulSoup(t, "lxml").select("article.lst-card"):
        a, pill, date = c.select_one(".lst-card__title a"), c.select_one(".lst-pill[title]"), c.select_one("[data-posted]")
        if a:
            out.append(job("DailyRemote", a.get_text(" ", strip=True), "", urllib.parse.urljoin("https://dailyremote.com", a["href"]),
                           pill["title"] if pill else HOME, ago(date["data-posted"]) if date else None))
    return out

def parse_hn(t):
    """Top-level comments of the monthly 'Who is hiring?' thread: Company | Role | Location | ..."""
    out = []
    for h in json.loads(t)["hits"]:
        if h.get("parent_id") != h.get("story_id"):
            continue
        parts = [text_of(x) for x in re.split(r"<p>", h.get("comment_text") or "")[0].split("|")]
        remote = next((x for x in parts if re.search(r"\bremote\b", x, re.I)), None)
        role = next((x for x in parts[1:] if re.search(r"engineer|developer|full.?stack|front.?end|back.?end", x, re.I)), None)
        if remote and role:
            out.append(job("Hacker News", role[:120], parts[0][:60], f"https://news.ycombinator.com/item?id={h['objectID']}",
                           remote[:120], h["created_at"], h["comment_text"]))
    return out

def parse_hram(t):
    out = []
    for c in BeautifulSoup(t, "lxml").select(".tile"):
        a, g = c.select_one("a.tile__title"), lambda q: (c.select_one(q).get_text(" ", strip=True) if c.select_one(q) else "")
        if a:
            out.append(job("hr.am", a.get_text(" ", strip=True), g(".tile__company-name"), urllib.parse.urljoin("https://www.hr.am", a["href"]),
                           g(".tile__locations") or HOME, note="listed " + g(".tile__dates"), local=HOME == "Armenia"))
    return out

def parse_ijob(t):
    out = []
    for c in BeautifulSoup(t, "lxml").select("li.job_listing"):
        a, g = c.select_one("a[href]"), lambda q: (c.select_one(q).get_text(" ", strip=True) if c.select_one(q) else "")
        title = g(".job_listing-title")
        if a and title:
            out.append(job("iJob.am", title, g(".job_listing-company strong") or g(".job_listing-company"), a["href"],
                           g(".job_listing-location") or HOME, local=HOME == "Armenia"))
    return out

def parse_builtin(t):
    out = []
    for c in BeautifulSoup(t, "lxml").select('[data-id="job-card"]'):
        a, co = c.select_one('a[data-id="job-card-title"]'), c.select_one('[data-id="company-title"]')
        if a:
            text = c.get_text(" ", strip=True)
            out.append(job("Built In", a.get_text(" ", strip=True), co.get_text(" ", strip=True) if co else "",
                           urllib.parse.urljoin("https://builtin.com", a["href"]), HOME, ago((re.search(r"(\d+|an?) \w+ ago", text, re.I) or [""])[0].lower())))
    return out

# Company job boards. Greenhouse, Lever and Ashby offer public job feeds for each company.

def parse_greenhouse(t):
    out = []
    for j in json.loads(t)["jobs"]:
        x = job("Greenhouse", j["title"], j.get("company_name"), j["absolute_url"], (j.get("location") or {}).get("name"),
                j.get("first_published") or j.get("updated_at"))
        out.append({**x, "id": j["id"]})
    return out

def on_board(board):
    return lambda t: [{**j, "board": board} for j in parse_greenhouse(t)]

def parse_lever(t):
    out = []
    for j in json.loads(t):
        c = j.get("categories") or {}
        loc = ", ".join(dict.fromkeys([c.get("location") or "", *(c.get("allLocations") or [])])).strip(", ")
        remote = j.get("workplaceType") == "remote"
        out.append(job("Lever", j["text"], "", j["hostedUrl"], loc if remote or re.search("remote", loc, re.I) else "On-site or hybrid: " + (loc or "?"),
                       j["createdAt"] / 1000, j.get("descriptionPlain", "") + " " + " ".join(x.get("content", "") for x in j.get("lists") or [])))
    return out

def parse_ashby(t):
    out = []
    for j in json.loads(t)["jobs"]:
        loc = ", ".join(dict.fromkeys([j.get("location") or "", *(x.get("location") or "" for x in j.get("secondaryLocations") or [])])).strip(", ")
        out.append(job("Ashby", j["title"], "", j["jobUrl"], loc if j.get("isRemote") else "On-site or hybrid: " + (loc or "?"),
                       j.get("publishedAt"), j.get("descriptionPlain") or j.get("descriptionHtml")))
    return out

def named(parse, company):
    def run(t):
        return [{**j, "company": j["company"] or company} for j in parse(t)]
    return run

def career_page(c):
    """Any page that lists jobs as plain links. c: name, url, link (regex for job links), location."""
    def run(t):
        out = {}
        for a in BeautifulSoup(t, "lxml").select("a[href]"):
            u, title = urllib.parse.urljoin(c["url"], a["href"]), a.get_text(" ", strip=True)
            if title and len(title) < 150 and re.search(c["link"], u):
                out.setdefault(u, job(c.get("source", "Company site"), title, c.get("company", ""), u, c.get("location", HOME),
                                      local=c.get("location", HOME) == HOME))
        return list(out.values())
    return run

def fetch_hn(url):
    hits = json.loads(fetch(url))["hits"]
    story = next(h["objectID"] for h in hits if "who is hiring" in h["title"].lower())
    return fetch(f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{story}&hitsPerPage=1000")

WINDOW = {"days": 3}   # set by search --days

def fetch_workable(url, pages=3):
    """Recent jobs, a few pages per query. Its request limit is tight, so this waits and retries more than elsewhere."""
    url += f"&day_range={max(1, math.ceil(WINDOW['days']))}"
    jobs, token = [], ""
    for n in range(pages):
        if n:
            time.sleep(PAUSE["workable"])
        d = json.loads(fetch(url + (token and "&pageToken=" + urllib.parse.quote(token)), tries=5))
        jobs += d["jobs"]
        token = d.get("nextPageToken")
        if not token:
            break
    return json.dumps({"jobs": jobs})

HIM = "https://himalayas.app/jobs/api/search?country={}&sort=recent&q="
RY = "https://remoteyeah.com/remote-{}jobs-in-{}"
WWR = "https://weworkremotely.com/categories/remote-{}-programming-jobs.rss"
# name: [(fetcher, url, parser), ...]. fetch is for documented APIs and feeds, fetch_page for web pages.
SOURCES = {
    "himalayas": [(fetch, HIM.format(CFG["country_code"]) + urllib.parse.quote(q), parse_himalayas) for q in CFG["himalayas_queries"]],
    "djinni": [(fetch, "https://djinni.co/jobs/rss/?primary_keyword=" + k, parse_djinni_rss) for k in CFG["djinni_keywords"]]
            + [(fetch_page, "https://djinni.co/jobs/?primary_keyword=" + k, parse_djinni_page) for k in CFG["djinni_keywords"]],
    "staff.am": [(fetch_page, "https://staff.am/en/jobs/software-development", parse_staff)],
    "remoteyeah": [(fetch_page, RY.format(x and x + "-", CFG["country"].lower().replace(" ", "-")), parse_remoteyeah)
                   for x in ["", *CFG["remoteyeah_roles"]]],
    "wwr": [(fetch, WWR.format(x), parse_wwr) for x in CFG["wwr_categories"]],
    "jobicy": [(fetch, "https://jobicy.com/api/jobs?count=200&industry=engineering", parse_jobicy)],
    "remoteok": [(fetch, "https://remoteok.com/api", parse_remoteok)],
    "workable": [(fetch_workable, "https://jobs.workable.com/api/v1/jobs?" + q, parse_workable)     # all jobs at home, then remote ones anywhere
                 for q in ["location=" + urllib.parse.quote(CFG["country"]),
                           *("workplace=remote&query=" + urllib.parse.quote(q) for q in CFG.get("workable_remote_queries", []))]],
    "remotefirstjobs": [(fetch, "https://remotefirstjobs.com/api/search-jobs?query=" + urllib.parse.quote(q), parse_remotefirst)
                        for q in CFG["himalayas_queries"]],
    "workingnomads": [(fetch, "https://www.workingnomads.com/api/exposed_jobs/", parse_nomads)],
    "realworkfromanywhere": [(fetch, "https://www.realworkfromanywhere.com/rss.xml", parse_rwfa)],
    "cryptojobslist": [(fetch, "https://cryptojobslist.com/jobs.rss", parse_cryptojobs)],
    "web3career": [(fetch_page, f"https://web3.career/{x}-jobs", parse_web3) for x in CFG.get("web3_tags", [])],
    "dailyremote": [(fetch_page, "https://dailyremote.com/remote-software-development-jobs-in-" + CFG["country"].lower().replace(" ", "-"), parse_dailyremote)],
    "hackernews": [(fetch_hn, "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=6", parse_hn)],
    "builtin": [(fetch_page, "https://builtin.com/jobs?country=" + x, parse_builtin) for x in CFG.get("builtin_country", [])],
    "hr.am": [(fetch_page, "https://www.hr.am/en/search-posting?q=" + urllib.parse.quote(q), parse_hram) for q in CFG.get("search_words", []) if "." not in q],
    "ijob.am": [(fetch_page, "https://ijob.am/job-category/information-technology/", parse_ijob)],
    "greenhouse": [(fetch, f"https://boards-api.greenhouse.io/v1/boards/{c}/jobs", on_board(c)) for c in CFG.get("greenhouse", [])],
    "lever": [(fetch, f"https://api.lever.co/v0/postings/{c}?mode=json", named(parse_lever, c)) for c in CFG.get("lever", [])],
    "ashby": [(fetch, f"https://api.ashbyhq.com/posting-api/job-board/{c}", named(parse_ashby, c)) for c in CFG.get("ashby", [])],
    "careerpages": [(fetch_page, c["url"], career_page(c)) for c in CFG.get("career_pages", [])],
}
PAUSE = {"workable": 15, "greenhouse": .3, "ashby": .3, "lever": 1, "careerpages": 0}   # seconds between requests, 1.5 elsewhere
MAY_BE_EMPTY = {"greenhouse", "lever", "ashby", "careerpages", "workable", "hr.am", "builtin"}
SOURCES = {k: v for k, v in SOURCES.items() if v and k not in CFG.get("skip_sources", [])}
HOSTS = sorted({urllib.parse.urlsplit(u).hostname for s in SOURCES.values() for _, u, _ in s})

def collect(name):
    jobs, errors = {}, []
    for n, (get, url, parse) in enumerate(SOURCES[name]):
        if n:
            time.sleep(PAUSE.get(name, 1.5))
        try:
            found = parse(get(url))
            if not found and name not in MAY_BE_EMPTY:
                errors.append(f"{name}: no jobs found at {url} (page layout may have changed)")
        except FetchError as e:
            errors.append(f"{name}: {e}")
            if re.search("network settings|HTTP 429", str(e)):
                break
            continue
        except Exception as e:
            errors.append(f"{name}: could not read {url} ({type(e).__name__}: {e})")
            continue
        for j in found:
            old = jobs.setdefault(j["url"], j)
            for k in ("company", "location", "posted", "body", "tags"):   # merge feed and page data
                old[k] = old[k] or j[k]
    return list(jobs.values()), errors

# ---------- filtering ----------

def rx(key):
    return re.compile("|".join(CFG[key]) or r"(?!)", re.I)

ROLE, MINE, NOT_ROLE, OTHER, FLAG = map(rx, ("role_titles", "my_stack", "skip_titles", "other_stacks", "flag_phrases"))
HOME = CFG["country"]
ELSEWHERE = re.compile("|".join(CFG.get("skip_title_places", [])) or r"(?!)")
HOME_RX = re.compile("|".join(rf"\b{re.escape(x)}\b" for x in [HOME, *CFG.get("home_cities", [])]), re.I)
OPEN = re.compile(rf"{HOME_RX.pattern}|worldwide|\bworld\b|anywhere|global|all countries|international|\bany\b", re.I)
REGION = re.compile(r"(remote|fully|only|europe|european union|eu|eea|emea|asia|apac|cis|caucasus|eurasia|[\s.:]|\bin\b|\d)+", re.I)
WIDE = re.compile(r"\b(emea|europe|cis|caucasus|eurasia)\b", re.I)

SAYS_OPEN = re.compile(rf"{HOME_RX.pattern}|\b(work|working|remote|remotely|hire|hiring|based|located|live|candidates)\b[^.]{{0,40}}"
                       r"\b(anywhere(?! in (the )?(US|U\.S|United States|UK|Canada|LATAM|Latin|India|Brazil|Mexico))|worldwide|globally|any country|any location)\b"
                       r"|\banywhere in the world\b", re.I)

def maybe_open(loc, source):
    """True when a location could include HOME: only regions named, or a wide region among several places."""
    parts = [x for x in re.split(r"[,;/|()\[\]–—&+-]+|\bor\b|\band\b", loc) if x.strip()]
    if all(REGION.fullmatch(x.strip()) for x in parts):
        return True
    if source == "RemoteYeah":          # it lists the continent of each allowed country, so named countries are the limit
        return False
    return any(WIDE.search(x) and REGION.fullmatch(x.strip()) for x in parts)

def judge(j):
    """Return (group, reason): 'good', 'check' (eligibility unclear) or 'no'."""
    t = j["title"]
    if NOT_ROLE.search(t):
        return "no", "different kind of role"
    if not ROLE.search(t):
        return "no", "title doesn't match"
    if OTHER.search(t) and not MINE.search(t):
        return "no", "other main stack"
    about = f"{t} {j['tags']} {j['body']}"
    if len(j["body"]) > 400 and not MINE.search(about):
        return "no", "your stack isn't in the posting"
    loc = j["location"]
    if loc.startswith("On-site"):
        return ("good", "") if HOME_RX.search(loc) else ("no", f"on-site or hybrid outside {HOME}")
    if re.search(r"\bhybrid\b|\bon-?site\b", t, re.I) and not j["local"]:
        return "no", f"on-site or hybrid outside {HOME}"
    if ELSEWHERE.search(t):
        return "no", "title names another country"
    if j["local"]:
        return ("good", "") if "(remote)" not in loc else ("check", "remote job on staff.am")
    if OPEN.search(loc):
        return "good", ""
    if not loc or maybe_open(loc, j["source"]):
        return "check", f"{HOME} not confirmed"
    said = SAYS_OPEN.search(j["body"]) if j["source"] == "Workable" else None    # its location is often just the company's office
    if said:
        return "check", f"listed under {loc[:60]}, but the posting says: {said.group(0)}"
    return "no", "limited to " + (loc if len(loc) < 60 else f"{loc.count(',') + 1} countries without {HOME}")

def notes(j):
    out = [j["note"]] if j["note"] else []
    if len(re.findall(r"[а-яіїєґ]", j["body"], re.I)) > len(j["body"]) * .3:
        out.append("posting not in English")
    m = FLAG.search(j["body"])
    if m:
        out.append("mentions: " + m.group(0))
    if j["body"] and OTHER.search(j["title"]):
        out.append("other stack in title")
    return "; ".join(out)

DETAILS = {"RemoteYeah": 1.0, "Djinni": 1.0, "DailyRemote": 1.0, "Web3 Career": 1.0, "Greenhouse": .3}   # lists lack date, location or text: seconds between job pages

NEEDS_TEXT = {"Greenhouse", "Web3 Career"}   # open the job page even when the list shows a date and place

def greenhouse_text(j):
    return html.unescape(json.loads(fetch(f"https://boards-api.greenhouse.io/v1/boards/{j['board']}/jobs/{j['id']}"))["content"])

def add_details(jobs):
    """Fill in date, location and text from the job pages of one board. Returns a problem or None."""
    failed = 0
    for n, j in enumerate(jobs):
        if n:
            time.sleep(DETAILS[j["source"]])
        try:
            if j["source"] == "Greenhouse":
                j["body"] = text_of(greenhouse_text(j))
                continue
            found = ld_postings(fetch_page(j["url"]))
        except FetchError as e:
            failed += 1
            if re.search(r"HTTP (401|403|429)|network settings|robots", str(e)) or failed == 3:
                return f"{j['source']}: stopped opening job pages, {len(jobs) - n} left unchecked ({e})"
            continue
        if found:
            p = found[0]
            j["company"] = j["company"] or (p.get("hiringOrganization") or {}).get("name") or ""
            j["body"] = text_of(p.get("description")) or j["body"]
            if j["source"] == "Web3 Career":       # its list shows the last refresh and often just "Remote"
                j["posted"] = when(p.get("datePosted")) or j["posted"]
                j["location"] = ld_places(p, "applicantLocationRequirements") or j["location"]
            j["posted"] = j["posted"] or when(p.get("datePosted"))
            if not j["location"]:
                j["location"] = posting_location(p)

def job_key(j):
    company = re.sub(r"\b(inc|llc|ltd|gmbh|limited|corp|co)\b\.?", "", j["company"].lower())
    return re.sub(r"[^\w|]", "", company + "|" + j["title"].lower()) if j["company"] else j["url"]

def dedupe(jobs):
    """Same company and title on several boards: keep the first, note the others."""
    by = {}
    for j in jobs:
        key = job_key(j)
        if key in by and by[key]["url"] != j["url"]:
            by[key].setdefault("also", []).append(j["url"])
        else:
            by.setdefault(key, j)
    return list(by.values())

# ---------- commands ----------

def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default

def cmd_search(a):
    names = a.only.split(",") if a.only else list(SOURCES)
    bad = [n for n in names if n not in SOURCES]
    if bad:
        sys.exit(f"Unknown source {bad}. Choose from: {', '.join(SOURCES)}")
    WINDOW["days"] = a.days
    seen, now = load(SEEN, {}), datetime.now(UTC)
    with cf.ThreadPoolExecutor(len(names)) as ex:
        results = dict(zip(names, ex.map(collect, names)))
    groups, counts, errors = {"good": [], "check": [], "no": []}, {}, []
    for n, (jobs, errs) in results.items():
        errors += errs
        fresh = [j for j in jobs if (a.all or not (j["url"] in seen or job_key(j) in seen)) and not (j["posted"] and j["posted"] < now - timedelta(days=a.days))]
        counts[n] = (len(jobs), len(fresh))
        for j in fresh:
            g, j["why"] = judge(j)
            groups[g].append(j)
    thin = {}
    for j in groups["good"] + groups["check"]:
        if j["source"] in DETAILS and not (j["posted"] and j["location"] and (j["body"] or j["source"] not in NEEDS_TEXT)):
            thin.setdefault(j["source"], []).append(j)
    with cf.ThreadPoolExecutor(8) as ex:
        errors += [e for e in ex.map(add_details, thin.values()) if e]
    for j in [j for js in thin.values() for j in js]:
        old = next(g for g in groups if any(x is j for x in groups[g]))
        g, j["why"] = judge(j)
        if j["posted"] and j["posted"] < now - timedelta(days=a.days):
            g, j["why"] = "no", "older than the search window"
        groups[old] = [x for x in groups[old] if x is not j]
        groups[g].append(j)
    for g in groups:
        groups[g] = dedupe(groups[g])
    listed = {job_key(j) for j in groups["good"]}
    groups["check"] = [j for j in groups["check"] if job_key(j) not in listed]
    if not any(jobs for jobs, _ in results.values()):
        sys.exit("Nothing could be read, so the previous results were kept.\n" + "\n".join("- " + e for e in errors))
    for j in groups["no"]:
        if j["source"] != "Himalayas":
            j["body"] = ""
    LAST.write_text(json.dumps({"at": now.isoformat(), "jobs": groups}, default=str, ensure_ascii=False, indent=1))

    print(f"# Direct job search, {now:%Y-%m-%d %H:%M} UTC\n")
    for g, head in (("good", f"Fits, open to {HOME} by its label"), ("check", f"Fits, but check whether {HOME} is accepted")):
        print(f"## {head} ({len(groups[g])})\n")
        for j in sorted(groups[g], key=lambda j: j["posted"] or now, reverse=True):
            extra = "; ".join(x for x in (j["why"], notes(j)) if x)
            print(f"- {j['title']} | {j['company'] or 'company not shown'} | {j['location'][:80] or 'location not shown'} | "
                  f"{j['posted'].strftime('%b %d %H:%M') if j['posted'] else 'no date'} | {j['source']}\n  {j['url']}" + (f"\n  ({extra})" if extra else ""))
            for u in j.get("also", []):
                print(f"  also: {u}")
        print()
    why = {}
    for j in groups["no"]:
        w = "limited to other countries" if j["why"].startswith("limited") else j["why"]
        why[w] = why.get(w, 0) + 1
    print(f"## Filtered out ({len(groups['no'])}): " + (", ".join(f"{k} {v}" for k, v in sorted(why.items(), key=lambda x: -x[1])) or "none"))
    print(f"Titles and reasons are in {LAST.name}.\n")
    print("Read per source (total, new in window): " + ", ".join(f"{k} {t}/{f}" for k, (t, f) in counts.items()))
    if errors:
        print("\n## PROBLEMS: these were not read\n" + "\n".join("- " + e for e in errors))
    return 1 if errors else 0

def cmd_mark_seen(_):
    last = load(LAST, None)
    if not last:
        sys.exit("No search to mark. Run search first.")
    now = datetime.now(UTC)
    seen = {u: d for u, d in load(SEEN, {}).items() if when(d) > now - timedelta(days=90)}
    before = len(seen)
    for name, g in last["jobs"].items():
        for j in g:
            for u in [*([job_key(j)] if name != "no" else []), j["url"], *j.get("also", [])]:
                seen.setdefault(u, now.isoformat())
    SEEN.write_text(json.dumps(seen, indent=0))
    print(f"{len(seen) - before} new links remembered, {len(seen)} in total.")

def page_text(markup):
    """Job page to plain text: structured job data first, then the page's own text."""
    out = []
    for p in ld_postings(markup)[:1]:
        for label, v in (("Title", p.get("title")), ("Company", (p.get("hiringOrganization") or {}).get("name")),
                         ("Posted", p.get("datePosted")), ("Closes", p.get("validThrough")), ("Type", p.get("employmentType")),
                         ("Workplace", p.get("jobLocationType")), ("Applicants from", ld_places(p, "applicantLocationRequirements")),
                         ("Location", ld_places(p, "jobLocation")), ("Salary", p.get("baseSalary"))):
            if v:
                out.append(f"{label}: {v if isinstance(v, str) else json.dumps(v)}")
    s = BeautifulSoup(markup, "lxml")
    for x in s(["script", "style", "noscript", "svg", "nav", "header", "footer", "form", "button", "aside", "iframe"]):
        x.decompose()
    body = s.find("main") or s.body or s
    for p in ld_postings(markup)[:1]:
        if len(p.get("description") or "") > 600:      # the full posting is in the structured data
            body = BeautifulSoup(p["description"], "lxml")
    for li in body.find_all("li"):
        li.insert(0, "- ")
    for h in body.find_all(["h1", "h2", "h3", "h4"]):
        h.insert(0, "\n## ")
    for b in body.find_all(["p", "li", "br", "div", "h1", "h2", "h3", "h4", "tr", "section"]):
        b.append("\n")
    lines = [re.sub(r"[ \t\xa0]+", " ", l).strip() for l in body.get_text().splitlines()]
    return "\n".join(out) + "\n\n" + re.sub(r"\n{3,}", "\n\n", "\n".join(l for l in lines if l not in ("-", "##"))).strip()

NO_PAGES = {"himalayas.app"}   # refuses scripts on job pages, but its API sends the full posting

def saved_text(url):
    """The posting as the board's own API or feed sent it during the last search."""
    for js in load(LAST, {"jobs": {}})["jobs"].values():
        for j in js:
            if clean_url(url) in [j["url"], *j.get("also", [])] and j["body"]:
                return (f"Title: {j['title']}\nCompany: {j['company']}\nPosted: {j['posted']}\n"
                        f"Location: {j['location']}\n(text from the last search)\n\n{j['body']}")

def cmd_read(a):
    code = 0
    for u in a.urls:
        print(f"=== {u}")
        if urllib.parse.urlsplit(u).hostname in NO_PAGES:
            t = saved_text(u)
            print(t[:a.max] if t else "NOT READ: this board refuses scripts on job pages, and the last search didn't return this job")
            code = code if t else 1
            continue
        try:
            t = page_text(fetch_page(u))
            print(t[:a.max] + ("\n[cut, use --max for more]" if len(t) > a.max else ""))
            if len(t) < 300:
                print("[very little text: the page may need a browser, use Firecrawl for this one]")
        except FetchError as e:
            print(f"NOT READ: {e}")
            code = 1
    return code

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.set_defaults(f=cmd_search)
    s.add_argument("--days", type=float, default=3); s.add_argument("--only"); s.add_argument("--all", action="store_true")
    sub.add_parser("mark-seen").set_defaults(f=cmd_mark_seen)
    r = sub.add_parser("read"); r.set_defaults(f=cmd_read)
    r.add_argument("urls", nargs="+"); r.add_argument("--max", type=int, default=9000)
    a = ap.parse_args()
    sys.exit(a.f(a) or 0)

if __name__ == "__main__":
    main()
