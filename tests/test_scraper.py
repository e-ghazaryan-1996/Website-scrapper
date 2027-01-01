import json, sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import scraper as S

HOME = S.HOME
STACK = "node.js react typescript python django"

def j(title="Backend Software Engineer", loc="Worldwide", body="", tags=STACK, **k):
    return S.job("Test", title, "Acme", "https://example.com/jobs/1?utm=x", loc, body=body, tags=tags, **k)

class Parsers(unittest.TestCase):
    def test_himalayas(self):
        r = {"title": "Engineer", "companyName": "Acme", "guid": "https://himalayas.app/x", "locationRestrictions": [],
             "pubDate": 1767225600, "description": "<p>Hi</p>"}
        a = S.parse_himalayas(json.dumps({"jobs": [r, {**r, "locationRestrictions": [{"name": "Spain"}]}]}))
        self.assertEqual([x["location"] for x in a], ["Worldwide", "Spain"])
        self.assertEqual((a[0]["body"], a[0]["posted"].year), ("Hi", 2026))

    def test_rss_boards(self):
        d = S.parse_djinni_rss("<rss><channel><item><title>Dev</title><link>https://djinni.co/jobs/1-dev/</link>"
                               "<pubDate>Tue, 29 Dec 2026 15:49:03 +0200</pubDate></item></channel></rss>")[0]
        self.assertEqual((d["url"], d["posted"].hour), ("https://djinni.co/jobs/1-dev", 15))
        w = S.parse_wwr("<rss><channel><item><title>Acme: Dev: Core</title><region>Anywhere in the World</region><country></country>"
                        "<guid>https://weworkremotely.com/a</guid></item></channel></rss>")[0]
        self.assertEqual((w["company"], w["title"], w["location"]), ("Acme", "Dev: Core", "Anywhere in the World"))

    def test_djinni_page(self):
        ld = [{"@type": "JobPosting", "title": "A", "url": "https://djinni.co/jobs/1-a/", "jobLocationType": "TELECOMMUTE"},
              {"@type": "JobPosting", "title": "B", "url": "https://djinni.co/jobs/2-b/",
               "jobLocation": {"address": {"addressCountry": "Poland"}}}]
        r = S.parse_djinni_page(f'<script type="application/ld+json">{json.dumps(ld)}</script>')
        self.assertEqual([x["location"] for x in r], ["Worldwide", "On-site or hybrid: Poland"])

    def test_cards(self):
        s = S.parse_staff('<article class="jc-card"><a class="jc-title" href="/en/jobs/x/dev">Dev</a><a class="jc-company">Acme</a>'
                          '<span class="jc-city">Gyumri</span><span class="jc-date">1 May</span></article>')[0]
        self.assertEqual((s["url"], s["location"]), ("https://staff.am/en/jobs/x/dev", "Gyumri, Armenia"))
        r = S.parse_remoteyeah('<article class="job-card"><a class="job-card-title" href="https://remoteyeah.com/jobs/a">'
                               '<span class="job-card-title-text">Dev</span></a><span class="job-card-company">Acme</span>'
                               '<a class="job-card-tag-location">🌍 Worldwide</a></article>')[0]
        self.assertEqual((r["title"], r["company"], r["location"]), ("Dev", "Acme", "Worldwide"))

    def test_company_boards(self):
        g = S.on_board("acme")(json.dumps({"jobs": [{"id": 7, "title": "Dev", "company_name": "Acme", "location": {"name": "Remote"},
                               "absolute_url": "https://acme.example/jobs?gh_jid=7&utm=x", "first_published": "2026-12-01T00:00:00Z"}]}))[0]
        self.assertEqual((g["url"], g["board"], g["id"]), ("https://acme.example/jobs?gh_jid=7", "acme", 7))
        a = S.named(S.parse_ashby, "acme")(json.dumps({"jobs": [
            {"title": "A", "jobUrl": "https://jobs.ashbyhq.com/acme/1", "location": "Europe", "isRemote": True},
            {"title": "B", "jobUrl": "https://jobs.ashbyhq.com/acme/2", "location": "Oslo", "isRemote": False}]}))
        self.assertEqual([(x["company"], x["location"]) for x in a], [("acme", "Europe"), ("acme", "On-site or hybrid: Oslo")])
        l = S.parse_lever(json.dumps([{"text": "Dev", "hostedUrl": "https://jobs.lever.co/a/1", "createdAt": 1767225600000,
                                       "workplaceType": "remote", "categories": {"location": "Spain", "allLocations": ["Spain", "Italy"]}}]))[0]
        self.assertEqual((l["location"], l["posted"].year), ("Spain, Italy", 2026))

    def test_web3_rows(self):
        r = S.parse_web3('<table><tr data-jobid="7" data-link="/dev-acme/7"><td><a href="/dev-acme/7"><h2> Dev </h2></a><h3>Acme</h3>'
                         '<span class="job-location-mobile"><a>Remote</a></span><time datetime="2027-01-01 18:01:55+07:00">2h</time></td>'
                         '<td class="cell-tags"><a>react</a></td></tr></table>')[0]
        self.assertEqual((r["title"], r["company"], r["url"], r["location"], r["tags"], r["posted"].hour),
                         ("Dev", "Acme", "https://web3.career/dev-acme/7", "Remote", "react", 18))

    def test_workable_remote_pages(self):
        pages = [json.dumps({"jobs": [{"id": 1}], "nextPageToken": "a+b"}), json.dumps({"jobs": [{"id": 2}]})]
        with mock.patch.object(S, "fetch", side_effect=pages) as f, mock.patch.object(S.time, "sleep"):
            self.assertEqual(len(json.loads(S.fetch_workable("https://x.example/jobs?query=q"))["jobs"]), 2)
        self.assertIn("query=q&day_range=3", f.call_args_list[0].args[0])
        self.assertTrue(f.call_args_list[1].args[0].endswith("&pageToken=a%2Bb"))

    def test_workable_office_location(self):
        def group(body, loc="Athens, Greece"):
            return S.judge({**j(loc=loc, body=body), "source": "Workable"})[0]
        self.assertEqual(group("You can work from anywhere in the world."), "check")
        self.assertEqual(group("Work from anywhere in the US."), "no")
        self.assertEqual(group("Join our Athens team."), "no")
        self.assertEqual(group("Work from anywhere.", "On-site or hybrid: Athens, Greece"), "no")

    def test_hacker_news(self):
        h = {"story_id": 1, "created_at": "2026-12-01T00:00:00Z"}
        r = S.parse_hn(json.dumps({"hits": [
            {**h, "parent_id": 1, "objectID": "5", "comment_text": "Acme | Backend Engineer | REMOTE (EU)<p>Text"},
            {**h, "parent_id": 1, "objectID": "6", "comment_text": "Beta | Backend Engineer | Oslo"},
            {**h, "parent_id": 5, "objectID": "7", "comment_text": "Reply | Engineer | remote"}]}))
        self.assertEqual([(x["title"], x["company"], x["location"], x["url"]) for x in r],
                         [("Backend Engineer", "Acme", "REMOTE (EU)", "https://news.ycombinator.com/item?id=5")])

    def test_career_page(self):
        r = S.career_page({"company": "Acme", "url": "https://acme.example/careers", "link": "/careers/v/"})(
            '<a href="/careers/v/1-dev">Dev</a><a href="/about">Developers</a>')
        self.assertEqual([(x["title"], x["url"]) for x in r], [("Dev", "https://acme.example/careers/v/1-dev")])

class Rules(unittest.TestCase):
    def test_regions(self):
        for loc, source, want in (("Remote", "Ashby", True), ("Remote - EMEA", "Ashby", True), ("Remote, Spain", "Ashby", False),
                                  ("US Remote", "Ashby", False), ("Remote (Americas or Europe)", "Hacker News", True),
                                  ("Europe, Poland", "RemoteYeah", False)):
            self.assertEqual(S.maybe_open(loc, source), want, loc)

    def test_repeat_on_another_board_has_same_key(self):
        a, b = j(title="Backend Engineer"), j(title="Backend engineer")
        a["company"], b["company"] = "Acme Inc.", "ACME"
        self.assertEqual(S.job_key(a), S.job_key(b))

    def test_location(self):
        for loc, want in (("Worldwide", "good"), (f"Japan, {HOME}", "good"), ("", "check"), ("Europe", "check"), ("Japan", "no"),
                          ("On-site or hybrid: Japan", "no")):
            self.assertEqual(S.judge(j(loc=loc))[0], want, loc)

    def test_title(self):
        self.assertEqual(S.judge(j(title="Marketing Lead"))[0], "no")
        self.assertEqual(S.judge(j(title="Backend Developer (Java)"))[0], "no")
        self.assertEqual(S.judge(j(title="Backend Developer (hybrid)"))[0], "no")
        self.assertEqual(S.judge(j(body="Haskell " * 80, tags=""))[0], "no")

    def test_same_job_on_two_boards(self):
        a, b = j(), {**j(), "url": "https://other.example/1"}
        r = S.dedupe([a, b])
        self.assertEqual((len(r), r[0]["also"]), (1, ["https://other.example/1"]))

    def test_details_fill_gaps(self):
        page = '<script type="application/ld+json">' + json.dumps({"@type": "JobPosting", "datePosted": "2026-10-01T00:00:00Z",
               "jobLocationType": "TELECOMMUTE", "hiringOrganization": {"name": "Beta"}, "description": "Full text"}) + "</script>"
        x = S.job("Djinni", "Dev", "", "https://djinni.co/jobs/1", "")
        with mock.patch.object(S, "fetch_page", return_value=page):
            self.assertIsNone(S.add_details([x]))
        self.assertEqual((x["company"], x["location"], x["posted"].month, x["body"]), ("Beta", "Worldwide", 10, "Full text"))

    def test_details_stop_when_refused(self):
        xs = [S.job("RemoteYeah", "Dev", "", f"https://remoteyeah.com/jobs/{n}", "") for n in range(3)]
        with mock.patch.object(S, "fetch_page", side_effect=S.FetchError("remoteyeah.com answered HTTP 403")) as f:
            self.assertIn("3 left unchecked", S.add_details(xs))
        self.assertEqual(f.call_count, 1)

    def test_robots(self):
        t = "User-agent: BadBot\nDisallow: /\n\nUser-agent: *\nDisallow: /*?\nAllow: /*?page=\nDisallow: /private\n"
        for path, want in (("/jobs", True), ("/jobs?x=1", False), ("/jobs?page=2", True), ("/private/a", False)):
            self.assertEqual(S.robots_allows("https://a.example" + path, t), want, path)

    def test_page_text(self):
        t = S.page_text("<nav>Menu</nav><main><h1>Dev</h1><ul><li>One</li></ul><script>x()</script></main>")
        self.assertIn("## Dev", t); self.assertIn("- One", t); self.assertNotIn("Menu", t); self.assertNotIn("x()", t)

if __name__ == "__main__":
    unittest.main()
