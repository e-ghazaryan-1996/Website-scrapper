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
import argparse, concurrent.futures as cf, html, json, re, sys, time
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

def fetch(url):
    host = urllib.parse.urlsplit(url).hostname
    for attempt in (1, 2):
        try:
            return _open(url)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and attempt == 1:
                wait = e.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 30) if wait.isdigit() else 5)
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
    return urllib.parse.urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", ""))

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
}
SOURCES = {k: v for k, v in SOURCES.items() if k not in CFG.get("skip_sources", [])}
HOSTS = sorted({urllib.parse.urlsplit(u).hostname for s in SOURCES.values() for _, u, _ in s})

def collect(name):
    jobs, errors = {}, []
    for n, (get, url, parse) in enumerate(SOURCES[name]):
        if n:
            time.sleep(1.5)
        try:
            found = parse(get(url))
            if not found:
                errors.append(f"{name}: no jobs found at {url} (page layout may have changed)")
        except FetchError as e:
            errors.append(f"{name}: {e}")
            if "network settings" in str(e):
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
OPEN = re.compile(rf"\b{re.escape(HOME)}\b|worldwide|\bworld\b|anywhere|global|all countries|international|\bany\b", re.I)
REGION = re.compile(r"\b(europe|emea|asia|apac|cis|caucasus|eurasia|remote)\b", re.I)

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
    if loc.startswith("On-site") and HOME not in loc:
        return "no", f"on-site or hybrid outside {HOME}"
    if re.search(r"\bhybrid\b|\bon-?site\b", t, re.I) and not j["local"]:
        return "no", f"on-site or hybrid outside {HOME}"
    if j["local"]:
        return ("good", "") if "(remote)" not in loc else ("check", "remote job on staff.am")
    if OPEN.search(loc):
        return "good", ""
    if not loc or REGION.search(loc):
        return "check", f"{HOME} not confirmed"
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

DETAILS = {"RemoteYeah": 1.0, "Djinni": 1.0}   # boards whose lists lack dates or locations: seconds between job pages

def add_details(jobs):
    """Fill in date, location and text from the job pages of one board. Returns a problem or None."""
    failed = 0
    for n, j in enumerate(jobs):
        if n:
            time.sleep(DETAILS[j["source"]])
        try:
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
            j["posted"] = j["posted"] or when(p.get("datePosted"))
            if not j["location"]:
                j["location"] = posting_location(p)

def dedupe(jobs):
    """Same company and title on several boards: keep the first, note the others."""
    by = {}
    for j in jobs:
        key = re.sub(r"\W", "", (j["company"] + "|" + j["title"]).lower()) if j["company"] else j["url"]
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
    seen, now = load(SEEN, {}), datetime.now(UTC)
    with cf.ThreadPoolExecutor(8) as ex:
        results = dict(zip(names, ex.map(collect, names)))
    groups, counts, errors = {"good": [], "check": [], "no": []}, {}, []
    for n, (jobs, errs) in results.items():
        errors += errs
        fresh = [j for j in jobs if (a.all or j["url"] not in seen) and not (j["posted"] and j["posted"] < now - timedelta(days=a.days))]
        counts[n] = (len(jobs), len(fresh))
        for j in fresh:
            g, j["why"] = judge(j)
            groups[g].append(j)
    thin = {}
    for j in groups["good"] + groups["check"]:
        if j["source"] in DETAILS and not (j["posted"] and j["location"]):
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
    for g in last["jobs"].values():
        for j in g:
            for u in [j["url"], *j.get("also", [])]:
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
