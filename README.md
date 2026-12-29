# Job board scraper

Reads seven job boards directly and lists only new jobs that fit your filters. It uses no paid scraping service and no API keys.

| Source | How it is read |
|---|---|
| Himalayas, Jobicy, Remote OK | public JSON API |
| We Work Remotely | public RSS feed |
| Djinni | public RSS feed, plus the list page for company and location |
| RemoteYeah, staff.am | public list pages |

RemoteYeah's list has no dates and Djinni's feed often has no location, so `search` also opens the job pages of new candidates there. The first run takes a minute or two; later runs are quicker once you use `mark-seen`.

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

- It doesn't run JavaScript. All the sources above send complete pages without it.
- Himalayas refuses scripts on its job pages, so `read` shows the text its API sent in the last search.
- Remotive is left out: its robots.txt disallows the API path and the public feed is small and old.
- staff.am shows a closing date, not a posting date.
- It doesn't read sites that forbid or block scraping, such as LinkedIn.
- "Worldwide" labels on job boards are often wrong, so check the posting itself.

## Being a good guest

The script sends few requests, says what it is in its user agent, and follows robots.txt for web pages. The boards ask you to link back to them as the source, to not repost their listings on other job sites, and to fetch only a few times a day.
