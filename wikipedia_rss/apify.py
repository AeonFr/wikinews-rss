"""Link previews of apnews.com through the Apify Actor "theo/ap-news-scraper", a site fallback (see
sources._run_site_fallbacks): AP blocks bots (Cloudflare) and its robot isn't let in by Iframely either.

Optional, like Iframely: without a token nothing is created, and an `ApifyArticles` that is out of allowance,
refused or broken just answers "skipped" (nothing recorded, nothing retried in the run). It never raises and never
logs the token (sent as a Bearer header, never in the URL).

The free plan has a monthly allowance in USD, which Apify reports (GET /users/me/limits), together with the end of the
billing cycle. So:
- before each run, the remaining allowance is read; under MIN_REMAINING_USD nothing is asked, and the run itself gets
  a hard cap (`maxTotalChargeUsd`) of at most RUN_BUDGET_USD;
- when the allowance is spent, whether seen before a run, after it or as the HTTP 402 of starting one, `state/apify.json`
  ({"blocked_until": "<end of the billing cycle>"}) is written and *nothing is asked again until then*, in any run.
  Other 402s (too much memory, too many runs at once) are not about the month: the run just skips this time.
"""
import datetime
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import state as st
from .config import APIFY_ACTOR, SOURCES_USER_AGENT
from .sources import BLOCK_TITLES, SKIPPED, Transient, _clean

log = logging.getLogger(__name__)

API = "https://api.apify.com/v2"
TIMEOUT = 30                # seconds per API request
MAX_BYTES = 5_000_000
MIN_REMAINING_USD = 0.50    # under this, the month is considered over
RUN_BUDGET_USD = 0.50       # cap of what a run may cost
# The Actor is published with full permissions: the account owner has to approve it once in the Apify Console
# (until then, starting a run is refused with a 403 and costs nothing). Running it with limited permissions
# (forcePermissionLevel) doesn't work: it metamorphs into another Actor, which a restricted token can't do.
RUN_TIMEOUT = 420           # seconds the Actor may run (Apify stops it)
RUN_DEADLINE = 480          # seconds we wait for it (then we abort it)
TERMINAL = ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED")
SITE = "AP News"
# AP's Cloudflare lets only some of the Actor's requests through (about one in five from the default proxies), so a URL
# that got nothing is asked again, in the next run, up to MAX_ATTEMPTS times in total; and the Actor goes through
# Apify's residential proxy group, a setting of the Actor's own input. (No browser, and no Googlebot headers.)
MAX_ATTEMPTS = 3
RETRY_AFTER = datetime.timedelta(hours=11)
PROXY = {"useApifyProxy": True, "apifyProxyGroups": ["RESIDENTIAL"]}
# Tested on the same 20 AP articles (found / cost of the batch): default proxy 2 of 40; residential proxy 23 of 40 (~$0.05);
# residential + the Actor's own browser mode 18 of 20 (~$0.49, slower); with a page wait of 3 s, no better (16 of 20).
# So the first attempt is the cheap one, and the browser (slower, ten times the price) only for what that missed.
BROWSER = {"useBrowser": True}
BATCH_FRESH = 20            # URLs of the first attempt per call
BATCH_RETRY = 10            # URLs of the browser attempts per call
RETRY_TIMEOUT = 600         # seconds the Actor may run in browser mode (Apify stops it)
RETRY_DEADLINE = 660        # seconds we wait for it


def _key(url):
    """host + path, to match a scraped item with the URL asked for."""
    try:
        parts = urllib.parse.urlparse(url)
    except Exception:
        return None
    if not parts.netloc:
        return None
    return re.sub(r"^www\.", "", parts.netloc.lower()) + parts.path.rstrip("/").lower()


def _http(url):
    return isinstance(url, str) and urllib.parse.urlparse(url).scheme in ("http", "https")


def _first_image(item):
    for name in ("image", "imageUrl", "thumbnail", "images"):
        value = item.get(name)
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, dict):
            value = value.get("url") or value.get("src")
        if _http(value):
            return value.strip()
    return None


def parse_item(item):
    """A dataset item of the Actor -> {"title", "description"?, "image"?, "site"} or None without a title."""
    if not isinstance(item, dict):
        return None
    title = _clean(item.get("title") or item.get("softTitle"), 300)
    if not title or any(b in title.lower() for b in BLOCK_TITLES):
        return None
    preview = {"title": title}
    description = _clean(item.get("description"), 400)
    if description:
        preview["description"] = description
    image = _first_image(item)
    if image:
        preview["image"] = image
    preview["site"] = SITE
    return preview


def _parse_time(text):
    try:
        text = re.sub(r"(\.\d{3})\d+", r"\1", str(text)).replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(text).astimezone(datetime.timezone.utc)
    except (ValueError, TypeError):
        return None


def _next_month(now):
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + datetime.timedelta(days=32)).replace(day=1)


def _iso(when):
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApifyArticles:
    """A site fallback for apnews.com: `fetch_many(urls)` -> {url: (preview, reason)}, in one Actor run."""

    name = "apify"
    max_batch = BATCH_FRESH + BATCH_RETRY
    max_attempts = MAX_ATTEMPTS
    retry_after = RETRY_AFTER

    def __init__(self, token, state_path, now, urlopen=urllib.request.urlopen, timeout=TIMEOUT, clock=time.monotonic,
                 run_budget=RUN_BUDGET_USD, run_timeout=RUN_TIMEOUT, run_deadline=RUN_DEADLINE,
                 retry_timeout=RETRY_TIMEOUT, retry_deadline=RETRY_DEADLINE):
        self._token = token
        self.state_path = state_path
        self.now = now
        self.urlopen = urlopen
        self.timeout = timeout
        self.clock = clock
        self.run_budget = run_budget
        self.run_timeout = run_timeout
        self.run_deadline = run_deadline
        self.retry_timeout = retry_timeout
        self.retry_deadline = retry_deadline
        self.disabled = None      # why nothing is asked any more in this run
        self.blocked_until = None
        self.cycle_end = None
        self.remaining = None     # USD of the allowance, as last seen
        self.last_run = None      # the run object, to see what it cost (manual test)
        self.last_items = []
        self._load()

    def __repr__(self):  # never show the token
        return "ApifyArticles(disabled=%r)" % (self.disabled,)

    # -- state ---------------------------------------------------------------------------

    def _load(self):
        if not self.state_path:
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                until = _parse_time(json.load(f).get("blocked_until"))
        except FileNotFoundError:
            return
        except Exception:  # unreadable: whether the allowance is spent is unknown
            self.disabled = "the file %s can't be read" % self.state_path
            log.warning("apify: %s; not used in this run", self.disabled)
            return
        if until and self.now < until:
            self.blocked_until = until
            self.disabled = "the monthly allowance is spent; nothing is asked until %s" % _iso(until)
            log.info("apify: %s", self.disabled)

    def _block(self, reason):
        """The allowance is over: don't ask again until the billing cycle ends (else the next calendar month)."""
        until = self.cycle_end if self.cycle_end and self.cycle_end > self.now else _next_month(self.now)
        self.blocked_until = until
        if self.state_path:
            st.write_atomic(self.state_path, json.dumps({"blocked_until": _iso(until)}, indent=1) + "\n")
        self._disable("%s; nothing is asked until %s" % (reason, _iso(until)))

    def _disable(self, reason):
        if not self.disabled:
            self.disabled = reason
            log.warning("apify: %s; not used in this run", reason)

    # -- the API -------------------------------------------------------------------------

    def _request(self, method, path, params=None, body=None, text=False):
        """(status, parsed JSON or None; with `text`, the body as text). Raises only for network errors."""
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(), headers={
            "Authorization": "Bearer " + self._token, "Accept": "application/json",
            "Content-Type": "application/json", "User-Agent": SOURCES_USER_AGENT})
        try:
            with self.urlopen(req, timeout=self.timeout) as resp:
                status, payload = getattr(resp, "status", 200), resp.read(MAX_BYTES)
        except urllib.error.HTTPError as e:
            status, payload = e.code, e.read(MAX_BYTES)
        if text:
            return status, payload.decode("utf-8", "replace")
        try:
            return status, json.loads(payload) if payload else None
        except ValueError:
            return status, None

    def _read_limits(self):
        """Remaining allowance and end of the cycle, from the account. False if the token is refused."""
        status, data = self._request("GET", "/users/me/limits")
        if status in (401, 403):
            self._disable("the token is refused (HTTP %d)" % status)
            return False
        try:
            d = data["data"]
            self.remaining = d["limits"]["maxMonthlyUsageUsd"] - d["current"]["monthlyUsageUsd"]
            self.cycle_end = _parse_time(d["monthlyUsageCycle"]["endAt"])
        except (TypeError, KeyError):  # not verifiable: the run's own cap and the 402 still protect
            self.remaining = None
        return True

    def available(self):
        return not self.disabled

    def handles(self, url):
        key = _key(url) or ""
        return key.startswith("apnews.com/")

    # -- a run ---------------------------------------------------------------------------

    def fetch_many(self, urls, attempts=None):
        """{url: (preview, reason)} for the given apnews.com URLs. Never raises.

        `attempts` is how many times each URL has been tried already: those never tried go through the residential proxy
        (BATCH_FRESH at most), the others, which it didn't get through, through the Actor's browser mode too (BATCH_RETRY at most).
        What doesn't fit in a call is left out (SKIPPED) for the next one.
        """
        urls = list(urls)
        attempts = attempts or {}
        fresh = [u for u in urls if not attempts.get(u)][:BATCH_FRESH]
        retry = [u for u in urls if attempts.get(u)][:BATCH_RETRY]
        results = {u: (None, SKIPPED) for u in urls}
        for batch, browser in ((fresh, False), (retry, True)):
            try:
                results.update(self._run_batch(batch, browser))
            except Exception as e:
                log.warning("apify: failed (%s)", type(e).__name__)
        return results

    def _run_batch(self, urls, browser):
        skipped = {u: (None, SKIPPED) for u in urls}
        if self.disabled or not urls:
            return skipped
        if not self._read_limits():
            return skipped
        if self.remaining is not None and self.remaining < MIN_REMAINING_USD:
            self._block("the monthly allowance is spent ($%.2f left)" % self.remaining)
            return skipped
        cap = self.run_budget if self.remaining is None else min(self.run_budget, self.remaining)
        status, data = self._request("POST", "/actors/%s/runs" % APIFY_ACTOR, {
            "timeout": self.retry_timeout if browser else self.run_timeout, "maxTotalChargeUsd": "%.2f" % cap},
            self._input(urls, browser))
        if status != 201 and status != 200:
            return self._start_failed(status, data, skipped)
        run = (data or {}).get("data") or {}
        run = self._wait(run, self.retry_deadline if browser else self.run_deadline)
        items = self._items(run, len(urls))
        self.last_run, self.last_items = run, items
        self._read_limits()    # what it cost; also how much is left
        if self.remaining is not None and self.remaining < MIN_REMAINING_USD:
            self._block("the monthly allowance is spent ($%.2f left)" % self.remaining)
        log.info("apify: %s run %s (%s), %d urls asked, %d items, cost $%s, $%s left",
                 "browser" if browser else "proxy", run.get("status"), run.get("statusMessage"), len(urls), len(items),
                 "%.3f" % run["usageTotalUsd"] if isinstance(run.get("usageTotalUsd"), (int, float)) else "?",
                 "%.2f" % self.remaining if self.remaining is not None else "?")
        if not items:
            # Nothing at all: the Actor itself failed, not these URLs. They are not marked, and no more is asked in this run.
            self._log_tail(run)
            self._disable("the Actor returned nothing (%s)" % run.get("status"))
            return skipped
        # The names only, never the values: what the Actor returns, to adjust parse_item.
        log.info("apify: item fields: %s", ", ".join(sorted({k for i in items if isinstance(i, dict) for k in i})))
        where = {}
        for i in items:
            if isinstance(i, dict):
                key = "%s/depth %s" % (i.get("domain") or _key(i.get("url") or "") or "?", i.get("depth", "?"))
                where[key] = where.get(key, 0) + 1
        log.info("apify: items by domain: %s", ", ".join("%s=%d" % kv for kv in sorted(where.items())))
        results = self._match(urls, items, run)
        reasons = {}
        for _, reason in results.values():
            reasons[str(reason) or "found"] = reasons.get(str(reason) or "found", 0) + 1
        log.info("apify: results: %s", ", ".join("%s=%d" % kv for kv in sorted(reasons.items())))
        return results

    def _log_tail(self, run, lines=25, chars=2500):
        """The end of the Actor's own log, to see why it failed (it holds the pages it visited, not the token)."""
        try:
            status, text = self._request("GET", "/actor-runs/%s/log" % run.get("id"), text=True)
        except Exception:
            return
        if status == 200 and text:
            tail = "\n".join(text.strip().splitlines()[-lines:])[-chars:]
            log.warning("apify: end of the Actor's log:\n%s", tail)

    @staticmethod
    def _input(urls, browser=False):
        """The Actor's input. It is a crawler: `startUrls` are pages to crawl for articles, so the articles themselves go
        in `articleUrls` (of the Smart Article Extractor it hands over to: "direct URLs of the articles, no extra pages are
        crawled"). The wrapper's own schema asks for `startUrls`, so one is given, with at most one article taken from it.
        """
        return {"startUrls": [{"url": urls[0]}], "articleUrls": [{"url": u} for u in urls],
                "maxArticlesPerStartUrl": 1, "maxArticlesPerCrawl": len(urls) + 1, "onlyNewArticlesPerDomain": False,
                "proxyConfiguration": PROXY, **(BROWSER if browser else {})}

    def _start_failed(self, status, data, skipped):
        error = (data or {}).get("error") if isinstance(data, dict) else None
        kind = str((error or {}).get("type") or "")
        if status == 403 and kind == "full-permission-actor-not-approved":
            self._disable("the Actor needs full permissions that haven't been approved: open theo/ap-news-scraper in the "
                          "Apify Console, start it once and approve its permissions")
        elif status in (401, 403):
            self._disable("the token is refused (HTTP %d %s)" % (status, kind))
        elif status == 402 and not re.search(r"memory|concurren|too-many", kind):
            self._block("the monthly allowance is spent (%s)" % (kind or "HTTP 402"))
        else:  # memory or concurrent runs, rate limit, server trouble: not about the month
            log.warning("apify: the run did not start (HTTP %s %s); skipped this time", status, kind)
        return skipped

    def _wait(self, run, deadline):
        """Poll the run until it ends; abort it if it takes longer than the deadline (seconds)."""
        run_id = run.get("id")
        stop_at = self.clock() + deadline
        while run_id and run.get("status") not in TERMINAL:
            if self.clock() > stop_at:
                self._request("POST", "/actor-runs/%s/abort" % run_id)
                log.warning("apify: the run took more than %d s; aborted", deadline)
                break
            status, data = self._request("GET", "/actor-runs/%s" % run_id, {"waitForFinish": 60})
            if status == 200 and isinstance(data, dict) and data.get("data"):
                run = data["data"]
            else:
                time.sleep(2)
        return run

    def _items(self, run, count):
        dataset = run.get("defaultDatasetId")
        if not dataset:
            return []
        status, data = self._request("GET", "/datasets/%s/items" % dataset, {
            "format": "json", "clean": "true", "omit": "text,html", "limit": count * 3})
        return data if status == 200 and isinstance(data, list) else []

    def _match(self, urls, items, run):
        found = {}
        wanted = {_key(u): u for u in urls}
        for item in items:
            if not isinstance(item, dict):
                continue
            fields = ["url", "loadedUrl", "canonicalLink"]
            if not item.get("depth"):   # the page asked for (a redirect may have changed its URL), not one the crawler followed
                fields.append("startUrl")
            for field in fields:
                url = wanted.get(_key(item.get(field)))
                if url and url not in found:
                    found[url] = item
                    break
        results = {}
        for u in urls:
            if u not in found:
                results[u] = (None, Transient("apify no item (%s)" % run.get("status")))
                continue
            preview = parse_item(found[u])
            results[u] = (preview, "") if preview else (None, "apify no title")
        return results


if __name__ == "__main__":  # python3 -m wikipedia_rss.apify URL...: one Actor run, to try the token (it costs credits)
    import os
    import sys

    from .config import APIFY_TOKEN_ENV
    token = os.environ.get(APIFY_TOKEN_ENV, "").strip()
    if not token or len(sys.argv) < 2:
        sys.exit("usage: %s=... python3 -m wikipedia_rss.apify URL [URL...]" % APIFY_TOKEN_ENV)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    apify = ApifyArticles(token, None, datetime.datetime.now(datetime.timezone.utc))
    results = apify.fetch_many(sys.argv[1:])
    run = apify.last_run or {}
    print(json.dumps({
        "results": {u: {"preview": p, "reason": str(r)} for u, (p, r) in results.items()},
        "run": {k: run.get(k) for k in ("id", "status", "statusMessage", "usageTotalUsd")},
        "remaining_usd": apify.remaining, "cycle_end": apify.cycle_end and _iso(apify.cycle_end),
        # The Actor's output fields (what the parser reads), without the text of the articles.
        "item_keys": sorted({k for item in apify.last_items if isinstance(item, dict) for k in item}),
        "first_item": {k: (v[:120] if isinstance(v, str) else v) for k, v in (apify.last_items[0] if apify.last_items else {}).items()
                       if k not in ("text", "html")},
    }, ensure_ascii=False, indent=1, default=str))
