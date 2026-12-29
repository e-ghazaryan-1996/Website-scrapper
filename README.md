# Job board scraper

Reads eight job boards directly and lists only new jobs that fit your filters. It uses no paid scraping service and no API keys.

| Source | How it is read |
|---|---|
| Himalayas, Jobicy, Remotive, Remote OK | public JSON API |
| We Work Remotely | public RSS feed |
| Djinni | public RSS feed, plus the list page for company and location |
| RemoteYeah, staff.am | public list pages |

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
- It doesn't read sites that forbid or block scraping, such as LinkedIn.
- "Worldwide" labels on job boards are often wrong, so check the posting itself.

## Being a good guest

The script sends few requests, says what it is in its user agent, and follows robots.txt for web pages. The boards ask you to link back to them as the source, to not repost their listings on other job sites, and to fetch only a few times a day.
