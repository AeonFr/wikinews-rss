"""Link previews through Iframely (https://iframely.com/docs/iframely-api), a second chance for the sources
whose page can't be fetched directly (see sources.update_cache, its `fallback`).

Iframely is only an optimisation, so everything here fails soft: without a key nothing is created, and an
`Iframely` that runs out of budget, is refused by the service or can't be reached just answers "skipped"
(nothing asked, update_cache stops asking) or a failure reason. It never raises and never logs the key.

The plan has a monthly limit of requests, so every request is counted *before* it is made, in
`state/iframely.json` (committed with the rest of the state): {"month": "2026-12", "used": 37}. The count
starts again each calendar month (UTC), never goes over `monthly_limit` (below the plan's) nor `run_limit`
in one run, and counts failed requests too, although Iframely doesn't bill them. If the service says the
plan's limit is reached the month is closed for good; if the file can't be read, nothing is asked.
"""
import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

from . import state as st
from .config import IFRAMELY_MONTHLY_LIMIT, IFRAMELY_RUN_LIMIT, SOURCES_USER_AGENT
from .sources import BLOCK_TITLES, SKIPPED, Transient, _clean

log = logging.getLogger(__name__)

ENDPOINT = "https://iframe.ly/api/iframely"
TIMEOUT = 20            # seconds per request
MAX_BYTES = 1_000_000
MAX_TRANSIENT_STREAK = 3   # this many failures in a row (network, 5xx) and Iframely is left alone for the run

# Codes that mean the plan's allowance is spent: the month is over for us.
QUOTA_CODES = ("account.plan.", "account.spending.")


def _http(url):
    return isinstance(url, str) and urllib.parse.urlparse(url).scheme in ("http", "https")


def _thumbnail(links):
    """The widest image among `links.thumbnail` (else `links.image`); an entry alone comes without the list."""
    for rel in ("thumbnail", "image"):
        found = (links or {}).get(rel) or []
        if isinstance(found, dict):
            found = [found]
        best, best_width = None, -1
        for item in found:
            if not isinstance(item, dict) or not _http(item.get("href")):
                continue
            width = (item.get("media") or {}).get("width")
            width = width if isinstance(width, (int, float)) else 0
            if width > best_width:
                best, best_width = item["href"].strip(), width
        if best:
            return best
    return None


def parse_response(data):
    """The JSON of an /api/iframely response -> (preview, error). Exactly one is None.

    `error` is {"code", "retryable"} for the error Iframely reports (at the top level, answered with HTTP 200),
    or {"code": "no title", "retryable": False}.
    """
    if not isinstance(data, dict):
        return None, {"code": "bad response", "retryable": False}
    err = data["error"] if isinstance(data.get("error"), dict) else data
    if err.get("code"):
        return None, {"code": str(err["code"]), "retryable": bool(err.get("retryable"))}
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    title = _clean(meta.get("title"), 300)
    if not title or any(b in title.lower() for b in BLOCK_TITLES):
        return None, {"code": "no title", "retryable": False}
    preview = {"title": title}
    description = _clean(meta.get("description"), 400)
    if description:
        preview["description"] = description
    image = _thumbnail(data.get("links"))
    if image:
        preview["image"] = image
    site = _clean(meta.get("site"), 100)
    if site:
        preview["site"] = site
    return preview, None


class Iframely:
    """`iframely(url) -> (preview, reason)`, within a budget. Thread-safe.

    `state_path` is where the budget is kept (None: not kept, for a manual test).
    """

    def __init__(self, api_key, state_path, now, monthly_limit=IFRAMELY_MONTHLY_LIMIT, run_limit=IFRAMELY_RUN_LIMIT,
                 urlopen=urllib.request.urlopen, timeout=TIMEOUT):
        self._key = api_key
        self.state_path = state_path
        self.month = now.strftime("%Y-%m")
        self.monthly_limit = monthly_limit
        self.run_limit = run_limit
        self.urlopen = urlopen
        self.timeout = timeout
        self.used = 0          # this month, counting earlier runs
        self.run_used = 0
        self.disabled = None   # why nothing is asked any more in this run
        self._streak = 0
        self._lock = threading.Lock()
        self._load()

    def __repr__(self):  # never show the key
        return "Iframely(month=%s, used=%d/%d)" % (self.month, self.used, self.monthly_limit)

    def _load(self):
        if not self.state_path:
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("month") == self.month:
                self.used = int(data["used"])
        except FileNotFoundError:
            pass
        except Exception:  # unreadable: the usage is unknown, so nothing is spent
            self.disabled = "the budget file %s can't be read" % self.state_path
            log.warning("iframely: %s; not used in this run", self.disabled)

    def _save(self):
        if self.state_path:
            data = json.dumps({"month": self.month, "used": self.used}, indent=1, sort_keys=True) + "\n"
            st.write_atomic(self.state_path, data)

    def remaining(self):
        return max(0, min(self.monthly_limit - self.used, self.run_limit - self.run_used))

    def _disable(self, reason):
        if not self.disabled:
            self.disabled = reason
            log.warning("iframely: %s; not used in this run", reason)

    def _reserve(self):
        with self._lock:
            if self.disabled:
                return False
            if self.remaining() <= 0:
                self._disable("limit reached (%d this month, %d this run)" % (self.used, self.run_used))
                return False
            self.used += 1
            self.run_used += 1
            self._save()  # before the request: a crash must not hide a request that was made
            return True

    def _fail(self, error):
        """Turn Iframely's error into (None, reason), and act on those that concern the account or the key."""
        code = error["code"]
        with self._lock:
            self._streak = 0
            if code.startswith(QUOTA_CODES):
                self.used = max(self.used, self.monthly_limit)
                self._save()
                self._disable("the plan's limit is reached (%s)" % code)
            elif code.startswith(("api.", "account.")):  # key, settings...: nothing will work
                self._disable("the service refuses the requests (%s)" % code)
        reason = "iframely " + code
        return None, Transient(reason) if error["retryable"] else reason

    def _transient(self, reason):
        with self._lock:
            self._streak += 1
            if self._streak >= MAX_TRANSIENT_STREAK:
                self._disable("the service fails (%s)" % reason)
        return None, Transient("iframely " + reason)

    def __call__(self, url):
        try:
            return self._call(url)
        except Exception as e:  # optional: whatever happens, the run goes on
            return None, Transient("iframely " + type(e).__name__)

    def _call(self, url):
        if not _http(url):
            return None, "not an http(s) url"
        if not self._reserve():
            return None, SKIPPED
        query = urllib.parse.urlencode({"url": url, "api_key": self._key, "iframe": "0"})
        req = urllib.request.Request(ENDPOINT + "?" + query, headers={
            "User-Agent": SOURCES_USER_AGENT, "Accept": "application/json", "Accept-Encoding": "identity"})
        try:
            with self.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read(MAX_BYTES)
        except urllib.error.HTTPError as e:
            try:  # the account can be set to answer errors with their own HTTP status
                preview, error = parse_response(json.loads(e.read(MAX_BYTES)))
            except Exception:
                return self._transient("HTTP %d" % e.code)
            return self._fail(error) if error else self._transient("HTTP %d" % e.code)
        except Exception as e:  # network errors, timeouts...
            return self._transient(type(e).__name__)
        try:
            data = json.loads(body)
        except ValueError:
            return self._transient("bad response")
        preview, error = parse_response(data)
        if error:
            if error["code"] == "no title":
                return None, "iframely no title"
            return self._fail(error)
        with self._lock:
            self._streak = 0
        return preview, ""


if __name__ == "__main__":  # python3 -m wikipedia_rss.iframely URL: one request, to try the key (it counts as a hit)
    import datetime
    import sys

    from .config import IFRAMELY_KEY_ENV
    key = os.environ.get(IFRAMELY_KEY_ENV, "").strip()
    if not key or len(sys.argv) != 2:
        sys.exit("usage: %s=... python3 -m wikipedia_rss.iframely URL" % IFRAMELY_KEY_ENV)
    result = Iframely(key, None, datetime.datetime.now(datetime.timezone.utc))(sys.argv[1])
    print(json.dumps({"preview": result[0], "reason": result[1]}, ensure_ascii=False, indent=1))
