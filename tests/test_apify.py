import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse

from wikipedia_rss import apify, sources

UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
CYCLE_END = "2026-12-31T23:59:59.999Z"
AP1 = "https://apnews.com/article/serbia-election-students-vucic-fdf5def8a20aebc8ae139fd719478775"
AP2 = "https://apnews.com/article/thailand-bangkok-explosion-oil-facility-e8098146bfb994dffc14448b1027c5d1"
AP3 = "https://apnews.com/article/uk-palestine-action-us-embassy-protest-arrests-181ab108a671bcabf5433863608949bc"
TOKEN = "apify_api_SECRET"


def limits(used=1.0, maximum=5.0, end=CYCLE_END):
    return 200, {"data": {"monthlyUsageCycle": {"startAt": "2026-12-01T00:00:00.000Z", "endAt": end},
                         "limits": {"maxMonthlyUsageUsd": maximum}, "current": {"monthlyUsageUsd": used}}}


def started(status="RUNNING", run_id="RUN1"):
    return 201, {"data": {"id": run_id, "status": status, "defaultDatasetId": "DS1"}}


def finished(status="SUCCEEDED", cost=0.12):
    return 200, {"data": {"id": "RUN1", "status": status, "defaultDatasetId": "DS1", "usageTotalUsd": cost}}


def item(page, **kw):
    return dict({"url": page, "title": "Serbia election: students  protest", "description": " Students\n march. ",
                 "image": "https://dims.apnews.com/a.jpg", "text": "long text"}, **kw)


class Resp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeApi:
    """urlopen that answers by (method, path) with the next answer of a list (the last one repeats)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []

    def __call__(self, req, timeout):
        parts = urllib.parse.urlparse(req.full_url)
        path = parts.path.replace("/v2", "", 1)
        self.calls.append({"method": req.get_method(), "path": path, "query": urllib.parse.parse_qs(parts.query),
                           "body": json.loads(req.data) if req.data else None, "url": req.full_url,
                           "auth": req.get_header("Authorization")})
        answers = self.routes.get((req.get_method(), path))
        if answers is None:
            raise AssertionError("unexpected request %s %s" % (req.get_method(), path))
        status, body = answers.pop(0) if len(answers) > 1 else answers[0]
        raw = json.dumps(body).encode()
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(raw))
        return Resp(raw, status)

    def paths(self):
        return [(c["method"], c["path"]) for c in self.calls]


def routes(**kw):
    base = {("GET", "/users/me/limits"): [limits()],
            ("POST", "/actors/theo~ap-news-scraper/runs"): [started()],
            ("GET", "/actor-runs/RUN1"): [finished()],
            ("GET", "/datasets/DS1/items"): [(200, [item(AP1)])]}
    base.update({tuple(k.split("__", 1)): v for k, v in kw.items()})
    return base


def make(tmp, api, now=T0, **kw):
    return apify.ApifyArticles(TOKEN, os.path.join(tmp, "apify.json") if tmp else None, now, urlopen=api, **kw)


class ParseTest(unittest.TestCase):
    def test_preview_of_an_item(self):
        self.assertEqual(apify.parse_item(item(AP1)), {"title": "Serbia election: students protest", "description": "Students march.",
                                                       "image": "https://dims.apnews.com/a.jpg", "site": "AP News"})

    def test_other_fields_and_missing_ones(self):
        self.assertEqual(apify.parse_item({"softTitle": "T", "images": [{"url": "https://i/1.jpg"}]}),
                         {"title": "T", "image": "https://i/1.jpg", "site": "AP News"})
        self.assertEqual(apify.parse_item({"title": "T", "image": "javascript:x"}), {"title": "T", "site": "AP News"})
        self.assertIsNone(apify.parse_item({"description": "no title"}))
        self.assertIsNone(apify.parse_item({"title": "Just a moment..."}))
        self.assertIsNone(apify.parse_item("junk"))

    def test_handles_only_apnews(self):
        a = make(None, FakeApi({}))
        self.assertTrue(a.handles(AP1))
        self.assertTrue(a.handles("https://www.apnews.com/article/x"))
        self.assertFalse(a.handles("https://apnews.com.evil.example/article/x"))
        self.assertFalse(a.handles("https://reuters.com/a"))
        self.assertFalse(a.handles("not a url"))


class RunTest(unittest.TestCase):
    def test_one_run_for_the_batch_and_items_are_matched_by_url(self):
        api = FakeApi(routes(**{"GET__/datasets/DS1/items": [(200, [
            item(AP2, title="Bangkok", url=AP2 + "?utm=x/"), item("https://apnews.com/other"), item(AP1, url="https://www.apnews.com/x", loadedUrl=AP1 + "/")])]}))
        results = make(None, api).fetch_many([AP1, AP2])
        self.assertEqual(results[AP1][0]["title"], "Serbia election: students protest")
        self.assertEqual(results[AP2][0]["title"], "Bangkok")
        post = [c for c in api.calls if c["method"] == "POST"][0]
        self.assertEqual(post["body"]["articleUrls"], [{"url": AP1}, {"url": AP2}])
        self.assertEqual(post["body"]["startUrls"], [{"url": AP1}])
        self.assertEqual(post["body"]["maxArticlesPerCrawl"], 3)
        self.assertEqual(post["body"]["proxyConfiguration"], {"useApifyProxy": True, "apifyProxyGroups": ["RESIDENTIAL"]})
        self.assertEqual(post["query"]["maxTotalChargeUsd"], ["0.50"])
        self.assertNotIn("useBrowser", post["body"])
        self.assertEqual(post["query"]["timeout"], ["420"])
        self.assertEqual(sum(c["method"] == "POST" for c in api.calls), 1)

    def test_a_redirected_page_is_matched_by_its_start_url_but_a_followed_page_is_not(self):
        api = FakeApi(routes(**{"GET__/datasets/DS1/items": [(200, [
            item("https://apnews.com/article/new-slug-1", startUrl=AP1, depth=0, title="Redirected"),
            item("https://apnews.com/article/linked-page", startUrl=AP2, depth=1, title="Followed link")])]}))
        results = make(None, api).fetch_many([AP1, AP2])
        self.assertEqual(results[AP1][0]["title"], "Redirected")
        self.assertIsNone(results[AP2][0])      # its start URL gave nothing, the item is another page

    def test_the_first_attempt_uses_the_proxy_only_and_the_retries_the_browser(self):
        api = FakeApi(routes())
        results = make(None, api).fetch_many([AP1, AP2, AP3], {AP1: 0, AP2: 1, AP3: 2})
        posts = [c for c in api.calls if c["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        fresh, retry = posts
        self.assertEqual([u["url"] for u in fresh["body"]["articleUrls"]], [AP1])
        self.assertNotIn("useBrowser", fresh["body"])
        self.assertEqual(fresh["query"]["timeout"], ["420"])
        self.assertEqual([u["url"] for u in retry["body"]["articleUrls"]], [AP2, AP3])
        self.assertTrue(retry["body"]["useBrowser"])
        self.assertEqual(retry["body"]["proxyConfiguration"], {"useApifyProxy": True, "apifyProxyGroups": ["RESIDENTIAL"]})
        self.assertEqual(retry["query"]["timeout"], ["600"])
        self.assertEqual(set(results), {AP1, AP2, AP3})

    def test_a_call_only_takes_what_fits_and_leaves_the_rest_for_the_next(self):
        many = ["https://apnews.com/article/n%d" % i for i in range(25)]
        old = ["https://apnews.com/article/o%d" % i for i in range(14)]
        api = FakeApi(routes())
        results = make(None, api).fetch_many(many + old, {u: 1 for u in old})
        fresh, retry = [c["body"]["articleUrls"] for c in api.calls if c["method"] == "POST"]
        self.assertEqual((len(fresh), len(retry)), (apify.BATCH_FRESH, apify.BATCH_RETRY))
        left_out = [u for u in many + old if u not in {x["url"] for x in fresh + retry}]
        self.assertEqual(len(left_out), 5 + 4)
        self.assertTrue(all(results[u] == (None, sources.SKIPPED) for u in left_out))

    def test_a_single_batch_needs_a_single_run(self):
        api = FakeApi(routes())
        make(None, api).fetch_many([AP1, AP2])           # attempts not given: both are first attempts
        self.assertEqual(sum(c["method"] == "POST" for c in api.calls), 1)

    def test_the_token_goes_in_a_header_never_in_the_url_or_repr(self):
        api = FakeApi(routes())
        a = make(None, api)
        a.fetch_many([AP1])
        self.assertTrue(api.calls)
        for c in api.calls:
            self.assertEqual(c["auth"], "Bearer " + TOKEN)
            self.assertNotIn("SECRET", c["url"])
        self.assertNotIn("SECRET", repr(a))

    def test_the_run_cap_never_goes_over_what_is_left(self):
        api = FakeApi(routes(**{"GET__/users/me/limits": [limits(used=4.2)]}))   # 0.80 left
        make(None, api).fetch_many([AP1])
        self.assertEqual([c for c in api.calls if c["method"] == "POST"][0]["query"]["maxTotalChargeUsd"], ["0.50"])
        api = FakeApi(routes(**{"GET__/users/me/limits": [limits(used=4.4), limits(used=4.4)]}))   # 0.60 left
        make(None, api, run_budget=0.9).fetch_many([AP1])
        self.assertEqual([c for c in api.calls if c["method"] == "POST"][0]["query"]["maxTotalChargeUsd"], ["0.60"])

    def test_a_missing_item_is_a_transient_failure_and_one_without_title_is_final(self):
        api = FakeApi(routes(**{"GET__/datasets/DS1/items": [(200, [{"url": AP2, "title": ""}])]}))   # the Actor works, AP1 is missing
        results = make(None, api).fetch_many([AP1, AP2])
        self.assertIsInstance(results[AP1][1], sources.Transient)
        self.assertEqual(results[AP2], (None, "apify no title"))
        self.assertNotIsInstance(results[AP2][1], sources.Transient)

    def test_a_run_without_items_is_the_actors_failure_not_the_urls(self):
        api = FakeApi(routes(**{"GET__/actor-runs/RUN1": [finished("FAILED", 0.003)], "GET__/datasets/DS1/items": [(200, [])],
                                "GET__/actor-runs/RUN1/log": [(200, "line 1\nERROR boom\n")]}))
        a = make(None, api)
        with self.assertLogs("wikipedia_rss.apify", "WARNING") as logs:
            results = a.fetch_many([AP1, AP2])
        self.assertEqual(results, {AP1: (None, sources.SKIPPED), AP2: (None, sources.SKIPPED)})
        self.assertIn("ERROR boom", "\n".join(logs.output))
        self.assertFalse(a.available())     # no second run in this run

    def test_a_run_that_takes_too_long_is_aborted_and_its_items_used(self):
        ticks = iter(range(0, 10000, 300))
        api = FakeApi(routes(**{"GET__/actor-runs/RUN1": [(200, {"data": {"id": "RUN1", "status": "RUNNING", "defaultDatasetId": "DS1"}})],
                                "POST__/actor-runs/RUN1/abort": [(200, {})]}))
        results = make(None, api, clock=lambda: next(ticks)).fetch_many([AP1])
        self.assertIn(("POST", "/actor-runs/RUN1/abort"), api.paths())
        self.assertIsNotNone(results[AP1][0])

    def test_never_raises(self):
        def down(req, timeout):
            raise OSError("down")
        with self.assertLogs("wikipedia_rss.apify", "WARNING"):
            results = apify.ApifyArticles(TOKEN, None, T0, urlopen=down).fetch_many([AP1])
        self.assertEqual(results, {AP1: (None, sources.SKIPPED)})


class AllowanceTest(unittest.TestCase):
    def state(self, tmp):
        with open(os.path.join(tmp, "apify.json")) as f:
            return json.load(f)

    def test_an_exhausted_allowance_is_recorded_and_nothing_is_asked_until_the_cycle_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(routes(**{"GET__/users/me/limits": [limits(used=4.8)]}))   # 0.20 left
            with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                results = make(tmp, api).fetch_many([AP1])
            self.assertEqual(results, {AP1: (None, sources.SKIPPED)})
            self.assertEqual(api.paths(), [("GET", "/users/me/limits")])      # no run was started
            self.assertEqual(self.state(tmp), {"blocked_until": "2026-12-31T23:59:59Z"})
            # Next runs of the same cycle: not a single request.
            for later in (T0 + datetime.timedelta(hours=12), T0 + datetime.timedelta(days=18)):
                quiet = FakeApi({})
                a = make(tmp, quiet, now=later)
                self.assertFalse(a.available())
                self.assertEqual(a.fetch_many([AP1]), {AP1: (None, sources.SKIPPED)})
                self.assertEqual(quiet.calls, [])
            # After the cycle it is used again.
            fresh = FakeApi(routes())
            a = make(tmp, fresh, now=datetime.datetime(2027, 1, 1, 0, 5, tzinfo=UTC))
            self.assertTrue(a.available())
            self.assertIsNotNone(a.fetch_many([AP1])[AP1][0])

    def test_the_402_of_starting_a_run_blocks_the_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(routes(**{"POST__/actors/theo~ap-news-scraper/runs": [(402, {"error": {"type": "not-enough-usage-to-run-paid-actor"}})]}))
            with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                results = make(tmp, api).fetch_many([AP1])
            self.assertEqual(results[AP1], (None, sources.SKIPPED))
            self.assertEqual(self.state(tmp), {"blocked_until": "2026-12-31T23:59:59Z"})

    def test_a_402_of_memory_or_concurrent_runs_does_not_block_the_month(self):
        for kind in ("actor-memory-limit-exceeded", "too-many-concurrent-runs"):
            with tempfile.TemporaryDirectory() as tmp:
                api = FakeApi(routes(**{"POST__/actors/theo~ap-news-scraper/runs": [(402, {"error": {"type": kind}})]}))
                with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                    make(tmp, api).fetch_many([AP1])
                self.assertFalse(os.path.exists(os.path.join(tmp, "apify.json")), kind)

    def test_what_the_run_cost_can_close_the_month_after_its_results_are_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(routes(**{"GET__/users/me/limits": [limits(used=1.0), limits(used=4.7)]}))
            with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                results = make(tmp, api).fetch_many([AP1])
            self.assertIsNotNone(results[AP1][0])
            self.assertEqual(self.state(tmp), {"blocked_until": "2026-12-31T23:59:59Z"})

    def test_without_cycle_dates_the_block_lasts_until_next_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(routes(**{"GET__/users/me/limits": [(200, {"data": {}})],
                                    "POST__/actors/theo~ap-news-scraper/runs": [(402, {"error": {"type": "x"}})]}))
            with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                make(tmp, api).fetch_many([AP1])
            self.assertEqual(self.state(tmp), {"blocked_until": "2027-01-01T00:00:00Z"})

    def test_a_refused_token_disables_the_run_but_not_the_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(routes(**{"GET__/users/me/limits": [(401, {"error": {"type": "user-or-token-not-found"}})]}))
            a = make(tmp, api)
            with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                self.assertEqual(a.fetch_many([AP1]), {AP1: (None, sources.SKIPPED)})
            self.assertFalse(a.available())
            self.assertFalse(os.path.exists(os.path.join(tmp, "apify.json")))

    def test_an_unapproved_full_permission_actor_disables_the_run_but_not_the_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(routes(**{"POST__/actors/theo~ap-news-scraper/runs": [(403, {"error": {"type": "full-permission-actor-not-approved"}})]}))
            a = make(tmp, api)
            with self.assertLogs("wikipedia_rss.apify", "WARNING") as logs:
                self.assertEqual(a.fetch_many([AP1]), {AP1: (None, sources.SKIPPED)})
            self.assertIn("approved", logs.output[0])
            self.assertFalse(a.available())
            self.assertFalse(os.path.exists(os.path.join(tmp, "apify.json")))

    def test_an_unreadable_state_file_means_nothing_is_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "apify.json"), "w") as f:
                f.write("{ no json")
            api = FakeApi({})
            with self.assertLogs("wikipedia_rss.apify", "WARNING"):
                a = make(tmp, api)
            self.assertEqual(a.fetch_many([AP1]), {AP1: (None, sources.SKIPPED)})
            self.assertEqual(api.calls, [])


class SiteFallbackTest(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

    class Stub:
        name = "apify"
        max_batch = 2

        def __init__(self, ok=True, available=True):
            self.ok, self.is_available, self.asked = ok, available, []

        def available(self):
            return self.is_available

        def handles(self, url):
            return "apnews.com" in url

        def fetch_many(self, urls, attempts=None):
            self.asked.append(list(urls))
            return {u: ({"title": "AP " + u[-3:]}, "") if self.ok else (None, "apify no title") for u in urls}

    def failing(self, url):
        return None, "HTTP 403"

    def test_site_urls_go_to_the_site_fallback_in_batches_and_never_to_iframely(self):
        urls = ["https://apnews.com/article/%d" % i for i in range(3)] + ["https://other.org/1"]
        site, general = self.Stub(), []
        cache = {}
        stats = sources.update_cache(cache, urls, self.NOW, self.failing, site_fallbacks=[site],
                                     fallback=lambda u: general.append(u) or ({"title": "G"}, ""), sleep=lambda s: None)
        self.assertEqual(site.asked, [urls[:2]])                 # a batch of max_batch
        self.assertEqual(stats["site"], {"tried": 2, "found": 2})
        self.assertEqual(cache[urls[0]]["via"], "apify")
        # The third AP url waits for the next run (not sent to iframely meanwhile); the other site goes to iframely.
        self.assertEqual(general, ["https://other.org/1"])
        self.assertNotIn("preview", cache[urls[2]])

    def test_without_the_site_service_iframely_goes_on_as_before(self):
        urls = ["https://apnews.com/article/1"]
        general = []
        sources.update_cache({}, urls, self.NOW, self.failing, site_fallbacks=[self.Stub(available=False)],
                             fallback=lambda u: general.append(u) or (None, "x"), sleep=lambda s: None)
        self.assertEqual(general, urls)

    def test_failures_are_recorded_and_not_asked_again_after_the_attempts(self):
        url = "https://apnews.com/article/1"
        site, cache, day = self.Stub(ok=False), {}, self.NOW
        for _ in range(5):
            sources.update_cache(cache, [url], day, self.failing, site_fallbacks=[site], sleep=lambda s: None)
            day += datetime.timedelta(days=1, hours=1)
        self.assertEqual(len(site.asked), 1)                     # a final failure: once
        self.assertEqual((cache[url]["apify_error"], cache[url]["apify_fails"]), ("apify no title", sources.FALLBACK_MAX_ATTEMPTS))

    def test_a_service_can_set_its_own_attempts_and_delay(self):
        class Persistent(self.Stub):
            max_attempts = 3
            retry_after = datetime.timedelta(hours=11)

            def fetch_many(self, urls, attempts=None):
                self.asked.append(list(urls))
                return {u: (None, sources.Transient("apify no item")) for u in urls}
        url, site, cache, when = "https://apnews.com/article/1", Persistent(), {}, self.NOW
        for _ in range(6):          # a run every 12 hours
            sources.update_cache(cache, [url], when, self.failing, site_fallbacks=[site], sleep=lambda s: None)
            when += datetime.timedelta(hours=12)
        self.assertEqual(len(site.asked), 3)
        self.assertEqual(cache[url]["apify_fails"], 3)
        # Not again within the delay.
        site2, cache2 = Persistent(), {}
        sources.update_cache(cache2, [url], self.NOW, self.failing, site_fallbacks=[site2], sleep=lambda s: None)
        sources.update_cache(cache2, [url], self.NOW + datetime.timedelta(hours=5), self.failing, site_fallbacks=[site2], sleep=lambda s: None)
        self.assertEqual(len(site2.asked), 1)

    def test_a_skipped_batch_leaves_no_trace_and_a_broken_service_does_not_break_the_run(self):
        class Skipping(self.Stub):
            def fetch_many(self, urls, attempts=None):
                return {u: (None, sources.SKIPPED) for u in urls}

        class Broken(self.Stub):
            def fetch_many(self, urls, attempts=None):
                raise RuntimeError("boom")
        for stub in (Skipping(), Broken()):
            cache = {}
            with self.assertLogs("wikipedia_rss.sources", "WARNING") if isinstance(stub, Broken) else _nullcontext():
                stats = sources.update_cache(cache, ["https://apnews.com/article/1"], self.NOW, self.failing,
                                             site_fallbacks=[stub], sleep=lambda s: None)
            self.assertEqual(stats["site"], {"tried": 0, "found": 0})
            self.assertEqual(set(cache["https://apnews.com/article/1"]), {"fails", "checked", "error"})


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


if __name__ == "__main__":
    unittest.main()
