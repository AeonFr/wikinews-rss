import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.error

from wikipedia_rss import feed, iframely, sources
from wikipedia_rss.config import WIKI

from test_feed import NOW, en_client

OK = {"meta": {"title": "Canada takes a stake in Cohere", "description": " The  state\n takes part. ", "site": "Financial Times"},
      "links": {"thumbnail": [{"href": "https://i.example/small.jpg", "media": {"width": 300}},
                              {"href": "https://i.example/big.jpg", "media": {"width": 1200}},
                              {"href": "javascript:alert(1)", "media": {"width": 5000}}],
                "icon": [{"href": "https://i.example/icon.png"}]}}


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def reply(data):
    return Resp(json.dumps(data).encode())


class FakeApi:
    """urlopen that answers each call with the next item: a dict (JSON body), or an exception to raise."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, req, timeout):
        self.requests.append(req.full_url)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return reply(a)


def make(tmp, *answers, **kw):
    api = FakeApi(*answers)
    return iframely.Iframely("SECRET", os.path.join(tmp, "iframely.json"), NOW, urlopen=api, **kw), api


class ParseTest(unittest.TestCase):
    def test_meta_and_the_widest_thumbnail(self):
        preview, error = iframely.parse_response(OK)
        self.assertIsNone(error)
        self.assertEqual(preview, {"title": "Canada takes a stake in Cohere", "description": "The state takes part.",
                                   "image": "https://i.example/big.jpg", "site": "Financial Times"})

    def test_a_single_thumbnail_comes_without_the_list_and_image_is_the_fallback(self):
        self.assertEqual(iframely.parse_response({"meta": {"title": "T"}, "links": {"thumbnail": {"href": "https://i/a.jpg"}}})[0]["image"],
                         "https://i/a.jpg")
        self.assertEqual(iframely.parse_response({"meta": {"title": "T"}, "links": {"image": [{"href": "https://i/b.jpg"}]}})[0]["image"],
                         "https://i/b.jpg")
        self.assertEqual(iframely.parse_response({"meta": {"title": "T"}}), ({"title": "T"}, None))

    def test_errors_come_at_the_top_level_or_wrapped(self):
        self.assertEqual(iframely.parse_response({"code": "origin.http.403", "status": 403, "title": "x"}),
                         (None, {"code": "origin.http.403", "retryable": False}))
        self.assertEqual(iframely.parse_response({"error": {"code": "origin.net.timeout", "retryable": True}}),
                         (None, {"code": "origin.net.timeout", "retryable": True}))
        # The deprecated top-level "error" is a string, not a wrapper.
        self.assertEqual(iframely.parse_response({"code": "x.y", "error": "text"})[1]["code"], "x.y")

    def test_no_title_or_a_block_page_has_no_preview(self):
        self.assertEqual(iframely.parse_response({"meta": {"description": "d"}})[1]["code"], "no title")
        self.assertEqual(iframely.parse_response({"meta": {"title": "Just a moment..."}})[1]["code"], "no title")
        self.assertEqual(iframely.parse_response([])[1]["code"], "bad response")


class BudgetTest(unittest.TestCase):
    def test_a_request_is_counted_before_it_is_made_and_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, api = make(tmp, OK)
            preview, reason = f("https://ft.com/a")
            self.assertEqual((preview["site"], reason), ("Financial Times", ""))
            with open(f.state_path) as fh:
                self.assertEqual(json.load(fh), {"month": NOW.strftime("%Y-%m"), "used": 1})
            self.assertIn("api_key=SECRET", api.requests[0])
            self.assertIn("iframe=0", api.requests[0])
            self.assertNotIn("SECRET", repr(f))

    def test_usage_carries_over_within_the_month_and_starts_again_in_the_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "iframely.json")
            with open(path, "w") as fh:
                json.dump({"month": NOW.strftime("%Y-%m"), "used": 41}, fh)
            self.assertEqual(iframely.Iframely("k", path, NOW).used, 41)
            december = NOW + datetime.timedelta(days=30)
            self.assertEqual(iframely.Iframely("k", path, december).used, 0)

    def test_stops_at_the_monthly_limit_without_asking(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, api = make(tmp, OK, monthly_limit=2)
            self.assertIsNotNone(f("https://a.org/1")[0])
            self.assertIsNotNone(f("https://a.org/2")[0])
            with self.assertLogs("wikipedia_rss.iframely", "WARNING"):
                self.assertEqual(f("https://a.org/3"), (None, sources.SKIPPED))
            self.assertEqual(len(api.requests), 2)
            self.assertEqual(f("https://a.org/4"), (None, sources.SKIPPED))
            self.assertEqual(f.used, 2)

    def test_stops_at_the_run_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, api = make(tmp, OK, run_limit=1)
            f("https://a.org/1")
            with self.assertLogs("wikipedia_rss.iframely", "WARNING"):
                self.assertEqual(f("https://a.org/2"), (None, sources.SKIPPED))
            self.assertEqual(len(api.requests), 1)

    def test_an_unreadable_budget_file_means_nothing_is_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "iframely.json")
            with open(path, "w") as fh:
                fh.write("{ not json")
            api = FakeApi(OK)
            with self.assertLogs("wikipedia_rss.iframely", "WARNING"):
                f = iframely.Iframely("k", path, NOW, urlopen=api)
            self.assertEqual(f("https://a.org/1"), (None, sources.SKIPPED))
            self.assertEqual(api.requests, [])

    def test_the_plans_limit_closes_the_month_for_good(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, api = make(tmp, {"code": "account.plan.expired", "status": 403, "title": "x"})
            with self.assertLogs("wikipedia_rss.iframely", "WARNING"):
                preview, reason = f("https://a.org/1")
            self.assertIsNone(preview)
            self.assertNotIsInstance(reason, sources.Transient)
            self.assertEqual(f("https://a.org/2"), (None, sources.SKIPPED))
            with open(f.state_path) as fh:
                self.assertEqual(json.load(fh)["used"], f.monthly_limit)
            # A new run of the same month doesn't ask either.
            g = iframely.Iframely("k", f.state_path, NOW, urlopen=api)
            self.assertEqual(g("https://a.org/3"), (None, sources.SKIPPED))
            self.assertEqual(len(api.requests), 1)

    def test_a_refused_key_disables_it_for_the_run_but_not_the_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, api = make(tmp, {"code": "api.key.required", "status": 403, "title": "x"})
            with self.assertLogs("wikipedia_rss.iframely", "WARNING"):
                f("https://a.org/1")
            self.assertEqual(f("https://a.org/2"), (None, sources.SKIPPED))
            self.assertEqual(len(api.requests), 1)
            self.assertEqual(f.used, 1)


class FailuresTest(unittest.TestCase):
    def test_page_errors_are_final_unless_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, _ = make(tmp, {"code": "origin.http.403", "status": 403}, {"code": "origin.net.timeout", "status": 418, "retryable": True})
            p, r = f("https://a.org/1")
            self.assertEqual((p, r), (None, "iframely origin.http.403"))
            self.assertNotIsInstance(r, sources.Transient)
            p, r = f("https://a.org/2")
            self.assertIsInstance(r, sources.Transient)

    def test_never_raises_and_gives_up_after_a_streak_of_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            f, api = make(tmp, OSError("down"))
            with self.assertLogs("wikipedia_rss.iframely", "WARNING"):
                reasons = [f("https://a.org/%d" % i)[1] for i in range(5)]
            self.assertEqual(reasons[:3], [sources.Transient("iframely OSError")] * 3)
            self.assertEqual(reasons[3:], [sources.SKIPPED] * 2)
            self.assertEqual(len(api.requests), 3)

    def test_http_errors_and_garbage_are_failures_not_exceptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = Resp(json.dumps({"code": "origin.http.403", "status": 403}).encode())
            f, _ = make(tmp, urllib.error.HTTPError("u", 403, "no", {}, body))
            self.assertEqual(f("https://a.org/1"), (None, "iframely origin.http.403"))
            g = iframely.Iframely("k", None, NOW, urlopen=lambda req, timeout: Resp(b"<html>"))
            self.assertIsInstance(g("https://a.org/1")[1], sources.Transient)

    def test_only_http_urls(self):
        f = iframely.Iframely("k", None, NOW, urlopen=FakeApi(OK))
        self.assertEqual(f("ftp://a.org/1"), (None, "not an http(s) url"))
        self.assertEqual(f.used, 0)


class SecondChanceTest(unittest.TestCase):
    def failing(self, url):
        return None, "HTTP 403"

    def test_a_failed_source_gets_a_preview_from_the_fallback(self):
        cache = {}
        asked = []

        def fallback(url):
            asked.append(url)
            return {"title": "Via fallback"}, ""
        stats = sources.update_cache(cache, ["https://ft.com/a"], NOW, self.failing, fallback=fallback, sleep=lambda s: None)
        self.assertEqual(cache["https://ft.com/a"], {"preview": {"title": "Via fallback"}, "checked": "2026-10-24T09:00:00Z", "via": "fallback"})
        self.assertEqual(stats["fallback"], {"tried": 1, "found": 1})
        # Done: neither the direct fetch nor the fallback is asked again.
        later = NOW + datetime.timedelta(days=3)
        sources.update_cache(cache, ["https://ft.com/a"], later, self.failing, fallback=fallback, sleep=lambda s: None)
        self.assertEqual(asked, ["https://ft.com/a"])

    def test_sources_that_failed_before_the_fallback_existed_get_their_chance(self):
        cache = {"https://ap.org/1": {"fails": 3, "checked": "2026-10-01T00:00:00Z", "error": "HTTP 403"}}
        direct = []
        stats = sources.update_cache(cache, ["https://ap.org/1"], NOW, lambda u: direct.append(u) or (None, "x"),
                                     fallback=lambda u: ({"title": "T"}, ""), sleep=lambda s: None)
        self.assertEqual(direct, [])   # no more direct attempts (3 were made already)
        self.assertEqual(stats["fallback"], {"tried": 1, "found": 1})
        self.assertEqual(cache["https://ap.org/1"]["via"], "fallback")

    def test_robots_and_missing_pages_are_not_sent_to_the_fallback(self):
        for error in sources.NO_FALLBACK:
            cache = {"https://x.org/1": {"fails": 3, "checked": "2026-10-01T00:00:00Z", "error": error}}
            stats = sources.update_cache(cache, ["https://x.org/1"], NOW, self.failing,
                                         fallback=lambda u: self.fail("asked for " + u), sleep=lambda s: None)
            self.assertEqual(stats["fallback"], {"tried": 0, "found": 0}, error)

    def test_a_final_failure_is_not_asked_again_and_a_transient_one_once_more(self):
        urls = ["https://a.org/final", "https://b.org/transient"]
        calls = []

        def fallback(url):
            calls.append(url)
            return None, (sources.Transient("iframely down") if "transient" in url else "iframely origin.http.403")
        cache = {}
        day = NOW
        for _ in range(4):
            sources.update_cache(cache, urls, day, self.failing, fallback=fallback, sleep=lambda s: None)
            day += datetime.timedelta(days=1, hours=1)
        self.assertEqual(calls.count("https://a.org/final"), 1)
        self.assertEqual(calls.count("https://b.org/transient"), sources.FALLBACK_MAX_ATTEMPTS)
        entry = cache["https://a.org/final"]
        self.assertEqual((entry["fallback_error"], entry["error"]), ("iframely origin.http.403", "HTTP 403"))
        self.assertNotIn("preview", entry)

    def test_it_stops_asking_when_the_fallback_says_skipped(self):
        urls = ["https://s.org/%d" % i for i in range(5)]
        calls = []

        def fallback(url):
            calls.append(url)
            return (None, sources.SKIPPED) if len(calls) > 2 else ({"title": "T"}, "")
        cache = {}
        stats = sources.update_cache(cache, urls, NOW, self.failing, fallback=fallback, sleep=lambda s: None)
        self.assertEqual(stats["fallback"], {"tried": 2, "found": 2})
        self.assertEqual(len(calls), 3)
        self.assertEqual(sum("preview" in e for e in cache.values()), 2)
        # The ones left are asked in the next run.
        sources.update_cache(cache, urls, NOW + datetime.timedelta(days=1), self.failing,
                             fallback=lambda u: ({"title": "T"}, ""), sleep=lambda s: None)
        self.assertEqual(sum("preview" in e for e in cache.values()), 5)

    def test_no_fallback_changes_nothing(self):
        stats = sources.update_cache({}, ["https://a.org/1"], NOW, self.failing, sleep=lambda s: None)
        self.assertEqual(stats, {"fetched": 1, "found": 0, "failed": 1})

    def test_the_run_goes_on_if_the_fallback_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            def boom(url):
                raise RuntimeError("boom")
            dirs = dict(state_dir=tmp + "/s", out_dir=tmp + "/f", data_dir=tmp + "/d")
            with self.assertLogs("wikipedia_rss", "WARNING"):
                res = feed.run(WIKI, en_client(), NOW, fetch_source=self.failing, fallback_source=boom, **dirs)
            self.assertEqual(res["scraped"], 11)

    def test_the_data_file_gets_the_rescued_previews(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = dict(state_dir=tmp + "/s", out_dir=tmp + "/f", data_dir=tmp + "/d")
            feed.run(WIKI, en_client(), NOW, fetch_source=self.failing,
                     fallback_source=lambda u: ({"title": "T", "image": "https://i.example/a.jpg"}, ""), **dirs)
            with open(tmp + "/d/sources.json", encoding="utf-8") as f:
                found = json.load(f)["sources"]
            self.assertTrue(found)
            self.assertTrue(all(p["image"] == "https://i.example/a.jpg" for p in found.values()))


class CliTest(unittest.TestCase):
    def run_cli(self, env, *args):
        from wikipedia_rss import cli
        from unittest import mock
        seen = {}

        def fake_run(*a, **kw):
            seen.update(kw)
            return {"scraped": 0, "new": 0, "in_feed": 0, "requests": 0, "items": []}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(cli, "run", fake_run), mock.patch.object(cli, "WikiClient"):
            os.environ.pop("IFRAMELY_API_KEY", None) if "IFRAMELY_API_KEY" not in env else None
            cli.main(["--state", tmp] + list(args), now=NOW)
        return seen

    def test_no_key_no_iframely(self):
        self.assertIsNone(self.run_cli({}).get("fallback_source"))
        self.assertIsNone(self.run_cli({"IFRAMELY_API_KEY": "  "}).get("fallback_source"))

    def test_key_turns_it_on_and_flags_turn_it_off(self):
        env = {"IFRAMELY_API_KEY": "k", "IFRAMELY_MONTHLY_LIMIT": "50"}
        fb = self.run_cli(env)["fallback_source"]
        self.assertEqual((fb.monthly_limit, fb.month), (50, NOW.strftime("%Y-%m")))
        self.assertIsNone(self.run_cli(env, "--no-iframely").get("fallback_source"))
        self.assertIsNone(self.run_cli(env, "--no-source-previews").get("fallback_source"))

    def test_a_bad_limit_falls_back_to_the_default(self):
        with self.assertLogs("wikipedia_rss", "WARNING"):
            fb = self.run_cli({"IFRAMELY_API_KEY": "k", "IFRAMELY_MONTHLY_LIMIT": "lots"})["fallback_source"]
        self.assertEqual(fb.monthly_limit, 1800)


if __name__ == "__main__":
    unittest.main()
