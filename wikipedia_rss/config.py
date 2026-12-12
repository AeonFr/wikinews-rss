"""Configuration of the source portal (English Wikipedia's Portal:Current events)."""
from dataclasses import dataclass, field
from typing import Dict, List
from urllib.parse import quote

DEFAULT_USER_AGENT = "wikipedia-noticias-rss/0.1 (your_email_here)"
USER_AGENT_ENV = "WIKIPEDIA_RSS_USER_AGENT"

# Used to fetch the news sites' pages (link previews). Deliberately generic, with no
# contact details: those belong to the Wikipedia user agent above, not to third parties.
SOURCES_USER_AGENT = "Mozilla/5.0 (compatible; wikipedia-noticias-link-preview/0.1)"
SOURCES_USER_AGENT_ENV = "WIKIPEDIA_RSS_SOURCES_USER_AGENT"

# Iframely (https://iframely.com) is an optional second chance for the sources whose page can't be fetched
# directly (bots blocked, paywalls...). Everything works without it: with no key, or once the limit is
# reached, the failing sources simply have no preview. The key is a secret: only ever read from the
# environment (a GitHub Actions secret). The limit is kept under the plan's (2,000 requests a month on the
# free plan) to leave room for the requests we can't see; the budget spent is committed in state/iframely.json.
IFRAMELY_KEY_ENV = "IFRAMELY_API_KEY"
IFRAMELY_LIMIT_ENV = "IFRAMELY_MONTHLY_LIMIT"
IFRAMELY_MONTHLY_LIMIT = 1800
IFRAMELY_RUN_LIMIT = 60     # requests per run, so a bad run can't spend the month

# Apify (https://apify.com) runs the "theo/ap-news-scraper" Actor for the one site that blocks both us and
# Iframely: apnews.com. Optional too. The token is a secret read only from the environment (the name keeps
# the spelling of the GitHub secret). The free plan has a monthly allowance in USD, read from the API; the
# state (state/apify.json) only remembers that it ran out, until the end of the billing cycle.
APIFY_TOKEN_ENV = "AP_NEWS_SCRAPPER_API_TOKEN"
APIFY_ACTOR = "theo~ap-news-scraper"

# Map and location of the stories' articles (their infobox): one request per article, at most this
# many per run (the rest waits for the next run), and an article is looked at again after this many
# days (sooner if it had nothing, since an editor may add a map). The feature is optional, so it is
# kept cheap and polite: those requests are never retried, the whole phase gets a wall-clock budget,
# and it stops at once if Wikipedia says it is throttling or overloaded (HTTP 429/503, maxlag).
MAX_ARTICLE_FETCHES = 25
ARTICLE_RECHECK_DAYS_NO_MAP = 14
ARTICLE_RECHECK_DAYS_MAP = 60
ARTICLE_FETCH_DELAY = 1.0   # seconds between two of those requests
ARTICLE_FETCH_BUDGET = 90   # seconds (wall clock) for the whole phase; then it stops quietly

LICENSE_NAME = "CC BY-SA 4.0"
LICENSE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"

# News older than this many days is deleted from the state, the feed and the website.
RETENTION_DAYS = 183  # about 6 months


@dataclass
class WikiConfig:
    code: str  # also the name of the feed (feeds/<code>.xml) and of the state file
    host: str
    portal: str
    daily_title: str  # e.g. "Portal:Current events/{year} {month} {day}"
    month_names: List[str]
    # Sections ("<p><b>" in the daily pages) to skip, case-insensitive prefix match.
    skip_sections: List[str] = field(default_factory=list)
    # Link namespaces that are never articles (images, categories...).
    ignore_namespaces: List[str] = field(default_factory=list)
    # Fetch article intro extracts (shown in the card of the story page).
    use_extracts: bool = False
    strings: Dict[str, str] = field(default_factory=dict)

    def url(self, title):
        return "https://%s/wiki/%s" % (self.host, quote(title.replace(" ", "_"), safe="/:(),'!*"))

    def history_url(self, title):
        return "https://%s/w/index.php?title=%s&action=history" % (self.host, quote(title.replace(" ", "_"), safe="/:"))


WIKI = WikiConfig(
    code="en",
    host="en.wikipedia.org",
    portal="Portal:Current events",
    daily_title="Portal:Current events/{year} {month} {day}",
    month_names=["January", "February", "March", "April", "May", "June", "July",
                 "August", "September", "October", "November", "December"],
    ignore_namespaces=["File", "Image", "Category"],
    use_extracts=True,
    strings={
        "title": "Wikipedia Current events",
        "description": "News items from Wikipedia's Portal:Current events, one item per entry of the daily pages.",
        "sources": "Sources",
        "topics": "Topics",
        "attribution": "From Wikipedia's {page} ({history}). Text licensed under {license}.",
        "history": "history",
        "copyright": "Text from Wikipedia contributors, licensed under CC BY-SA 4.0 (https://creativecommons.org/licenses/by-sa/4.0/).",
    },
)
