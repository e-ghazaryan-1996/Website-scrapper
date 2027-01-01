# Job board scraper

Reads job boards, company job feeds and careers pages directly and lists only new jobs that fit your filters. It uses no paid scraping service and no API keys.

| Kind | Sources |
|---|---|
| Public API or feed | Himalayas, Workable, Remote First Jobs, Jobicy, Remote OK, We Work Remotely, Working Nomads, Real Work From Anywhere, Crypto Jobs List, Djinni, Hacker News "Who is hiring?" |
| Public list pages | RemoteYeah, DailyRemote, Web3 Career, Built In, and the Armenian boards staff.am, hr.am and iJob.am |
| Company job feeds | any company on Greenhouse, Lever or Ashby: put its board name in the config |
| Careers pages | any page that lists jobs as plain links: put its address and a pattern for job links in the config |

Some lists lack dates, locations or full text, so `search` also opens the pages of new candidates. A first run with many companies takes a few minutes; later runs are quicker once you use `mark-seen`.

## Use

```
pip install -r requirements.txt
cp config.example.json config.json    # then set your country, stack and filters
python3 scraper.py search             # new jobs from the last 3 days
python3 scraper.py mark-seen          # don't list those again
python3 scraper.py read URL           # one job page as clean text
python3 -m unittest discover tests
```

`search` exits with code 1 and lists the problem when a source could not be read. The filter values in the config are regular expressions.

## Limits

- It doesn't run JavaScript, so careers pages that build their list in the browser can't be read.
- Himalayas refuses scripts on its job pages, so `read` shows the text its API sent in the last search.
- Remotive is left out: its robots.txt disallows the API path and the public feed is small and old.
- Workable lists a remote job under one place, often the company's office. Jobs listed elsewhere are shown only when their text says they accept any country, and always as "check".
- Some boards show no posting date. Their jobs are listed until you use `mark-seen`.
- It doesn't read sites that forbid or block scraping, such as LinkedIn, Indeed, Glassdoor and hh.ru.
- "Worldwide" labels on job boards are often wrong, so check the posting itself.

## Being a good guest

The script sends few requests, says what it is in its user agent, and follows robots.txt for web pages. The boards ask you to link back to them as the source, to not repost their listings on other job sites, and to fetch only a few times a day.
