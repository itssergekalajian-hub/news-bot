import io
import importlib
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("GOOGLE_API_KEY", "test-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("TELEGRAM_CHANNEL_ID", "test-channel")

import feedparser
from PIL import Image
import requests

import config
import fetcher
import media_upgrade
import main
from storage import Storage
import summarize
import telegram_post
import telegram_fetcher


class FakeFeedResponse:
    def __init__(self, content, status_code=200):
        self.content = content
        self.status_code = status_code

    def raise_for_status(self):
        return None


def _http_response(status, payload):
    response = requests.Response()
    response.status_code = status
    response._content = payload
    response.headers["Content-Type"] = "application/json"
    return response


class FeedAndMediaTests(unittest.TestCase):
    def test_default_run_limit_and_spacing(self):
        variables = (
            "MAX_POSTS_PER_RUN", "MIN_SECONDS_BETWEEN_POSTS",
            "CLUSTER_WINDOW_MINUTES", "MAX_STORY_AGE_MINUTES",
        )
        previous = {key: os.environ.pop(key, None) for key in variables}
        try:
            importlib.reload(config)
            self.assertEqual(config.MAX_POSTS_PER_RUN, 8)
            self.assertEqual(config.MIN_SECONDS_BETWEEN_POSTS, 90)
            self.assertEqual(config.MAX_STORY_AGE_MINUTES, 120)
            self.assertEqual(config.CLUSTER_WINDOW_MINUTES, 240)
        finally:
            for key, value in previous.items():
                if value is not None:
                    os.environ[key] = value
            importlib.reload(config)

    def test_dynamic_gap_lookback_expands_and_caps_at_eight_hours(self):
        run_started_at = 1_800_000_000.0
        self.assertEqual(
            main._effective_max_age_minutes(run_started_at, None), 120)
        self.assertEqual(
            main._effective_max_age_minutes(
                run_started_at, run_started_at - 4 * 60 * 60),
            270,
        )
        self.assertEqual(
            main._effective_max_age_minutes(
                run_started_at, run_started_at - 10 * 60 * 60),
            480,
        )

    def test_delayed_run_uses_dynamic_lookback_window(self):
        class FakeStore:
            lookback = None

            def get_last_run_at(self):
                return time.time() - 4 * 60 * 60

            def record_run_at(self, _timestamp):
                return None

            def has_seen_entry(self, _entry_id):
                return True

            def get_recent_entries(self, window):
                self.lookback = window
                return []

            def get_recent_posted_titles(self, _limit):
                return []

        store = FakeStore()
        fixed_now = 1_800_000_000.0
        with (
            mock.patch.object(main.time, "time", return_value=fixed_now),
            mock.patch.object(main, "fetch_all_entries", return_value=[]),
            mock.patch.object(main, "cluster_entries", return_value=[]),
        ):
            main.run_once(store)
        self.assertEqual(store.lookback, 270)

    def test_word_boundaries_prevent_false_category_matches(self):
        tech_story = {
            "title": "Megaspeed unveils a new processor",
            "members": [],
            "leans": {"tech_wire"},
        }
        energy_story = {
            "title": "Oil prices rise after pipeline disruption",
            "members": [],
            "leans": {"wire"},
        }
        self.assertEqual(summarize._category_badge(tech_story), "💻 TECHNOLOGY")
        self.assertEqual(summarize._category_badge(energy_story), "⚡ ENERGY")

    def test_story_freshness_cutoff_uses_two_hour_default(self):
        now = 1_800_000_000.0
        fresh = {
            "members": [{
                "published": now - 120 * 60,
                "has_timestamp": True,
            }],
        }
        stale = {
            "members": [{
                "published": now - 121 * 60,
                "has_timestamp": True,
            }],
        }
        undated = {
            "members": [{"published": now, "has_timestamp": False}],
        }
        self.assertTrue(main._cluster_is_fresh(fresh, now, 120))
        self.assertFalse(main._cluster_is_fresh(stale, now, 120))
        self.assertFalse(main._cluster_is_fresh(undated, now, 120))

    def test_recent_post_suppresses_notification_except_for_high_impact(self):
        with tempfile.TemporaryDirectory() as workdir:
            db_path = os.path.join(workdir, "posted.db")
            store = Storage(db_path)
            store.record_telegram_post_at(time.time() - 5 * 60)
            with (
                mock.patch.object(telegram_post, "DB_PATH", db_path),
                mock.patch.object(telegram_post, "_send_message",
                                  return_value={"ok": True}) as send_message,
            ):
                telegram_post.post_to_channel("A fresh story", sources=[])
                self.assertTrue(send_message.call_args.args[1])

                telegram_post.post_to_channel(
                    "🔴 HIGH IMPACT\nA major story", sources=[])
                self.assertFalse(send_message.call_args.args[1])

                telegram_post.post_to_channel(
                    "🚨 BREAKING — A major story", sources=[])
                self.assertFalse(send_message.call_args.args[1])

    def test_undated_rss_items_have_no_fabricated_publication_time(self):
        self.assertIsNone(fetcher._parse_published(SimpleNamespace()))
        parsed_feed = SimpleNamespace(
            bozo=False,
            entries=[SimpleNamespace(
                title="Undated story", link="https://news.test/undated")],
        )
        with (
            mock.patch.object(fetcher, "SOURCES", [{
                "name": "Undated", "url": "https://feed.test/rss",
                "lean": "wire",
            }]),
            mock.patch.object(fetcher.FEED_SESSION, "get",
                              return_value=FakeFeedResponse(b"<rss/>")),
            mock.patch.object(fetcher.feedparser, "parse",
                              return_value=parsed_feed),
            mock.patch.object(fetcher, "_extract_rss_media",
                              return_value=(None, None, [])),
            mock.patch.object(fetcher, "fetch_all_telegram_entries",
                              return_value=[]),
        ):
            entries = fetcher.fetch_all_entries()
        self.assertEqual(entries[0]["published"], 0)
        self.assertFalse(entries[0]["has_timestamp"])

    def test_feed_fetch_sanitizes_ampersands_and_keeps_bozo_entries(self):
        raw = b"<rss><channel><item><title>Oil & gas</title></item></channel></rss>"
        sanitized = fetcher._sanitize_feed_xml(raw)
        actual_feed = feedparser.parse(sanitized)
        self.assertEqual(actual_feed.entries[0].title, "Oil & gas")
        parsed_feed = SimpleNamespace(
            bozo=True,
            bozo_exception=ValueError("recovered XML issue"),
            entries=[SimpleNamespace(
                title="Oil & gas", link="https://news.test/story")],
        )
        with (
            mock.patch.object(fetcher, "SOURCES", [{
                "name": "Test", "url": "https://feed.test/rss", "lean": "wire",
            }]),
            mock.patch.object(fetcher.FEED_SESSION, "get",
                              return_value=FakeFeedResponse(raw)) as get,
            mock.patch.object(fetcher.feedparser, "parse",
                              return_value=parsed_feed) as parse,
            mock.patch.object(fetcher, "_extract_rss_media",
                              return_value=(None, None, [])),
            mock.patch.object(fetcher, "fetch_all_telegram_entries",
                              return_value=[]),
        ):
            entries = fetcher.fetch_all_entries()

        get.assert_called_once_with("https://feed.test/rss", timeout=12)
        parse.assert_called_once_with(sanitized)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Oil & gas")
        self.assertIn("Chrome/124.0.0.0", fetcher.FEED_SESSION.headers["User-Agent"])
        self.assertEqual(
            fetcher.FEED_SESSION.headers["Accept"],
            "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        )
        self.assertEqual(fetcher.FEED_SESSION.headers["Accept-Language"],
                         "en-US,en;q=0.9")

    def test_html_challenge_is_logged_once_and_never_parsed(self):
        fetcher._CHALLENGED_FEEDS_LOGGED.clear()
        challenge = FakeFeedResponse(b"  <!DOCTYPE html><html>challenge</html>")
        challenge.raise_for_status = mock.Mock(
            side_effect=requests.HTTPError("403 challenge"))
        with (
            mock.patch.object(fetcher, "SOURCES", [{
                "name": "Blocked Feed", "url": "https://feed.test/rss", "lean": "wire",
            }]),
            mock.patch.object(fetcher.FEED_SESSION, "get",
                              return_value=challenge),
            mock.patch.object(fetcher.feedparser, "parse") as parse,
            mock.patch.object(fetcher, "fetch_all_telegram_entries",
                              return_value=[]),
            self.assertLogs(fetcher.logger, level="WARNING") as logs,
        ):
            fetcher.fetch_all_entries()
            fetcher.fetch_all_entries()

        parse.assert_not_called()
        challenge.raise_for_status.assert_not_called()
        self.assertEqual(len(logs.records), 1)

    def test_direct_rss_images_are_collected_before_article_scrape_fallback(self):
        entry = SimpleNamespace(
            link="https://publisher.test/story",
            media_content=[{"url": "https://cdn.test/content.jpg",
                            "type": "image/jpeg"}],
            media_thumbnail=[{"url": "https://cdn.test/thumb.jpg"}],
            enclosures=[{"href": "https://cdn.test/enclosure.webp",
                         "type": "image/webp"}],
            summary='<p><img src="/summary.jpg"></p>',
            content=[{"value": '<img src="https://cdn.test/content-body.png">'}],
        )
        with mock.patch.object(
                fetcher, "_fetch_article_details",
                return_value=(["https://cdn.test/og.jpg"], None)) as scrape:
            media_url, media_type, candidates = fetcher._extract_rss_media(entry)

        self.assertEqual(media_type, "photo")
        self.assertEqual(media_url, "https://cdn.test/content.jpg")
        self.assertEqual(
            [candidate["url"] for candidate in candidates],
            [
                "https://cdn.test/content.jpg",
                "https://cdn.test/thumb.jpg",
                "https://cdn.test/enclosure.webp",
                "https://publisher.test/summary.jpg",
                "https://cdn.test/content-body.png",
            ],
        )
        scrape.assert_not_called()

    def test_feed_retries_415_with_accept_any(self):
        parsed_feed = SimpleNamespace(
            bozo=False,
            entries=[SimpleNamespace(
                title="Armenia update", link="https://news.test/story")],
        )
        rejected = FakeFeedResponse(b"", status_code=415)
        accepted = FakeFeedResponse(b"<rss/>")
        with (
            mock.patch.object(fetcher, "SOURCES", [{
                "name": "Public Radio of Armenia",
                "url": "https://en.armradio.am/feed/",
                "lean": "am_state",
            }]),
            mock.patch.object(fetcher.FEED_SESSION, "get",
                              side_effect=[rejected, accepted]) as get,
            mock.patch.object(fetcher.feedparser, "parse",
                              return_value=parsed_feed),
            mock.patch.object(fetcher, "_extract_rss_media",
                              return_value=(None, None, [])),
            mock.patch.object(fetcher, "fetch_all_telegram_entries",
                              return_value=[]),
        ):
            entries = fetcher.fetch_all_entries()

        self.assertEqual(len(entries), 1)
        self.assertEqual(get.call_args_list[1].kwargs["headers"], {"Accept": "*/*"})

    def test_google_news_article_links_resolve_to_publisher(self):
        from urllib.parse import quote

        target = "https://publisher.test/article"
        token = __import__("base64").urlsafe_b64encode(
            target.encode()).decode().rstrip("=")
        google_link = f"https://news.google.com/rss/articles/{quote(token)}"
        fetcher._GOOGLE_ARTICLE_URL_CACHE.clear()
        self.assertEqual(
            fetcher.resolve_article_url(google_link, "https://publisher.test"),
            target,
        )

    def test_google_news_article_links_follow_publisher_redirects(self):
        response = SimpleNamespace(
            url="https://publisher.test/story/123",
            ok=True,
            text="",
        )
        google_link = "https://news.google.com/rss/articles/not-a-decodable-token"
        fetcher._GOOGLE_ARTICLE_URL_CACHE.clear()
        with mock.patch.object(fetcher.requests, "get",
                               return_value=response) as get:
            resolved = fetcher.resolve_article_url(
                google_link, "https://publisher.test")

        self.assertEqual(resolved, response.url)
        self.assertTrue(get.call_args.kwargs["allow_redirects"])

    def test_google_news_source_url_is_retained(self):
        parsed_feed = SimpleNamespace(
            bozo=False,
            entries=[SimpleNamespace(
                title="Google story",
                link="https://news.google.com/rss/articles/token",
                source={"title": "Publisher", "href": "https://publisher.test"},
            )],
        )
        with (
            mock.patch.object(fetcher, "SOURCES", [{
                "name": "Google News", "url": "https://news.google.com/rss",
                "lean": "wire",
            }]),
            mock.patch.object(fetcher.FEED_SESSION, "get",
                              return_value=FakeFeedResponse(b"<rss/>")),
            mock.patch.object(fetcher.feedparser, "parse",
                              return_value=parsed_feed),
            mock.patch.object(fetcher, "_extract_rss_media",
                              return_value=(None, None, [])),
            mock.patch.object(fetcher, "fetch_all_telegram_entries",
                              return_value=[]),
        ):
            entries = fetcher.fetch_all_entries()

        self.assertEqual(entries[0]["publisher_url"], "https://publisher.test")

    def test_config_uses_google_news_for_challenged_feeds(self):
        urls = {source["name"]: source["url"] for source in config.SOURCES}
        self.assertIn("site%3Atimesofisrael.com", urls["Times of Israel"])
        self.assertIn("site%3Atheguardian.com", urls["The Guardian World"])
        self.assertIn("site%3Akitco.com", urls["Kitco News"])
        self.assertIn(
            "site%3Acriticalthreats.org",
            urls["Critical Threats Project (AEI)"],
        )
        self.assertNotIn("Predictive History", urls)

    def test_high_resolution_rss_photo_survives_inconclusive_visual_check(self):
        cluster = {
            "title": "Story",
            "members": [],
            "photo_candidates": [{"url": "https://cdn.test/story.jpg", "kind": "rss"}],
        }
        with (
            mock.patch.object(summarize, "fetch_article_context",
                              return_value=None),
            mock.patch.object(summarize, "_download_photo",
                              return_value={"dimensions": (594, 416)}),
            mock.patch.object(summarize, "_summary_result",
                              side_effect=[None, "Story\n- Fact one\n- Fact two"]),
            mock.patch.object(summarize, "_format_post",
                              return_value="formatted post"),
            mock.patch.object(summarize.time, "sleep"),
        ):
            result = summarize.summarize_cluster(cluster)

        self.assertEqual(result, ("formatted post", "https://cdn.test/story.jpg"))

    def test_downloaded_photo_dimensions_are_measured_for_rss_fallback(self):
        image_bytes = io.BytesIO()
        Image.new("RGB", (594, 416), "blue").save(image_bytes, format="JPEG")

        class ImageResponse:
            headers = {"content-type": "image/jpeg"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def raise_for_status(self):
                return None

            def iter_content(self, size):
                yield image_bytes.getvalue()

        with mock.patch.object(summarize.requests, "get",
                               return_value=ImageResponse()):
            result = summarize._download_photo("https://cdn.test/story.jpg")

        self.assertEqual(result["dimensions"], (594, 416))
        self.assertEqual(set(result) - {"dimensions"}, {"mimeType", "data"})

    def test_explicit_visual_rejection_discards_rss_photo(self):
        cluster = {
            "title": "Story",
            "members": [],
            "photo_candidates": [{"url": "https://cdn.test/story.jpg", "kind": "rss"}],
        }
        with (
            mock.patch.object(summarize, "fetch_article_context",
                              return_value=None),
            mock.patch.object(summarize, "_download_photo",
                              return_value={"dimensions": (594, 416)}),
            mock.patch.object(summarize, "_summary_result",
                              side_effect=["IMAGE_RELEVANT: NO",
                                           "Story\n- Fact one\n- Fact two"]),
            mock.patch.object(summarize, "_format_post",
                              return_value="formatted post"),
            mock.patch.object(summarize.time, "sleep"),
        ):
            result = summarize.summarize_cluster(cluster)

        self.assertEqual(result, ("formatted post", None))

    def test_stories_are_enriched_and_posted_sequentially_with_spacing(self):
        now = time.time()
        clusters = [
            {
                "title": f"Breaking story {index}",
                "members": [{
                    "published": now - 30,
                    "has_timestamp": True,
                    "source": "Wire",
                    "link": f"https://news.test/{index}",
                }],
                "sources": {"Wire"},
                "leans": {"top_wire"},
                "cluster_key": f"cluster-{index}",
            }
            for index in (1, 2)
        ]
        events = []

        class FakeStore:
            last_posted_at = None

            def get_last_run_at(self):
                return None

            def record_run_at(self, _timestamp):
                return None

            def has_seen_entry(self, _entry_id):
                return True

            def get_recent_entries(self, _window):
                return []

            def get_recent_posted_titles(self, _limit):
                return []

            def get_last_telegram_post_at(self):
                return self.last_posted_at

            def is_posted(self, _key):
                return False

            def is_recent_headline_duplicate(self, _title, _recent):
                return False

            def is_evaluated(self, _key):
                return True

            def mark_posted(self, *_args, **_kwargs):
                return None

        def enrich(cluster):
            events.append(f"enrich-{cluster['title']}")
            return "summary", None, (None, None, None)

        def post(_text, **_kwargs):
            events.append(f"post-{_kwargs['source_links'][0][1].rsplit('/', 1)[-1]}")
            store.last_posted_at = time.time()
            return "text"

        store = FakeStore()
        sleep_durations = []
        with (
            mock.patch.object(main, "fetch_all_entries", return_value=[]),
            mock.patch.object(main, "cluster_entries", return_value=clusters),
            mock.patch.object(main, "is_confirmed", return_value=True),
            mock.patch.object(main, "topic_bucket", return_value="top"),
            mock.patch.object(main, "_enrich_cluster", side_effect=enrich),
            mock.patch.object(main, "post_to_channel", side_effect=post),
            mock.patch.object(main.time, "sleep",
                              side_effect=lambda seconds: (
                                  events.append("sleep"),
                                  sleep_durations.append(seconds))),
        ):
            main.run_once(store)

        self.assertEqual(events, [
            "enrich-Breaking story 1", "post-1",
            "enrich-Breaking story 2", "sleep", "post-2",
        ])
        self.assertEqual(len(sleep_durations), 1)
        self.assertAlmostEqual(
            sleep_durations[0], 90, delta=0.1)

    def test_post_spacing_enforces_90_seconds_across_runs(self):
        fixed_now = 1_800_000_000.0
        store = SimpleNamespace(
            get_last_telegram_post_at=lambda: fixed_now - 1)
        with mock.patch.object(main.time, "time", return_value=fixed_now), \
                mock.patch.object(main.time, "sleep") as sleep:
            main._wait_for_post_spacing(store)
        sleep.assert_called_once_with(89)

    def test_storage_migrates_and_persists_publisher_url(self):
        with tempfile.TemporaryDirectory() as workdir:
            db_path = os.path.join(workdir, "posted.db")
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("""
                    CREATE TABLE seen_entries (
                        entry_id TEXT PRIMARY KEY, title TEXT NOT NULL,
                        link TEXT NOT NULL, source TEXT NOT NULL,
                        lean TEXT NOT NULL, published REAL NOT NULL,
                        cluster_key TEXT, media_url TEXT, media_type TEXT,
                        photo_candidates TEXT NOT NULL DEFAULT '[]'
                    )
                """)
                connection.commit()
            finally:
                connection.close()

            store = Storage(db_path)
            store.add_entry(
                "id", "Headline", "https://news.google.com/story", "Google",
                "wire", time.time(), None,
                publisher_url="https://publisher.test",
            )
            row = store.get_recent_entries(100)

        self.assertEqual(row[0][10], "https://publisher.test")

    def test_storage_persists_full_telegram_post_text(self):
        with tempfile.TemporaryDirectory() as workdir:
            store = Storage(os.path.join(workdir, "posted.db"))
            body = "Confirmed details about the target and casualties. " * 12
            store.add_entry(
                "telegram-id", "First sentence.", "https://t.me/test/1",
                "Test channel", "osint_test", time.time(), None,
                full_text=body,
            )
            row = store.get_recent_entries(10)[0]
        self.assertEqual(row[12], body[:2200])

    def test_telegram_fetch_keeps_full_body_and_clean_short_title(self):
        body = (
            "An airstrike hit the military base. "
            + "Officials reported additional casualties and damage. " * 20
        )
        html = (
            '<div class="tgme_widget_message" data-post="testchannel/123">'
            '<div class="tgme_widget_message_text">' + body + "</div>"
            "</div>"
        )
        response = SimpleNamespace(text=html, raise_for_status=lambda: None)
        with mock.patch.object(telegram_fetcher.requests, "get",
                               return_value=response):
            entries = telegram_fetcher._fetch_channel(
                "Test", "testchannel", "osint_test")
        self.assertEqual(entries[0]["title"], "An airstrike hit the military base.")
        self.assertLessEqual(len(entries[0]["title"]), 180)
        self.assertGreater(len(entries[0]["full_text"]), 200)
        self.assertEqual(entries[0]["summary"], entries[0]["full_text"])

    def test_conflict_scoring_prioritizes_kinetic_story_over_finance_filler(self):
        now = time.time()
        conflict = {
            "title": "Airstrike kills officials in Beirut",
            "members": [{
                "title": "Missile strike hits a military base in Lebanon",
                "full_text": "The attack killed 12 people.",
                "published": now - 60,
                "has_timestamp": True,
            }],
            "sources": {"Wire", "Middle East Eye"},
            "leans": {"wire"},
        }
        filler = {
            "title": "Routine corporate appointment announced",
            "members": [{
                "title": "Routine corporate appointment announced",
                "published": now - 60,
                "has_timestamp": True,
            }],
            "sources": {"Finance"},
            "leans": {"finance_wire"},
        }
        self.assertGreater(main.score_cluster(conflict, now),
                           main.score_cluster(filler, now))
        ordered = main._diversify_by_topic([filler, conflict], now)
        self.assertEqual(ordered[0], conflict)

    def test_geopolitical_summary_has_three_or_four_bullets_under_caption_budget(self):
        cluster = {
            "title": "Forces strike a military site after overnight escalation",
            "members": [{
                "source": "Wire Service",
                "link": "https://news.test/story",
                "published": time.time(),
            }],
            "sources": {"Wire Service"},
            "leans": {"wire"},
        }
        details = "Verified details identify the target, reported casualties, and the stated trigger."
        result = "\n".join([
            "🚨 BREAKING — Forces strike a military site after overnight escalation",
            f"- The attack hit a named military facility after forces launched reported precision weapons. {details}",
            f"- Officials confirmed casualties among military personnel, while local responders reported damage. {details}",
            f"- The operation followed a reported cross-border attack, according to officials on both sides. {details}",
            f"- Authorities warned of further retaliation as airspace restrictions and troop movements followed. {details}",
        ])
        formatted = summarize._format_post(result, cluster)
        self.assertIsNotNone(formatted)
        self.assertLessEqual(len(formatted), 1000)
        self.assertIn("🚨 BREAKING", formatted)
        self.assertEqual(
            sum(line.startswith("• ") for line in formatted.splitlines()), 4)

    def test_photo_caption_truncation_stops_at_a_word_boundary(self):
        original = "verified-word " * 120
        caption = telegram_post._truncate_caption(original)
        self.assertLessEqual(len(caption), 1000)
        self.assertTrue(caption.endswith("…"))
        self.assertIn(caption[:-1], original)
        self.assertEqual(original[len(caption) - 1], " ")

    def test_article_context_keeps_up_to_ten_paragraphs_and_3500_chars(self):
        paragraphs = "".join(
            f"<p>Paragraph {index}: detailed reporting on targets and casualties.</p>"
            for index in range(12)
        )
        response = SimpleNamespace(
            text=f"<html><article>{paragraphs}</article></html>",
            url="https://news.test/story",
            raise_for_status=lambda: None,
        )
        fetcher._ARTICLE_DETAILS_CACHE.clear()
        with mock.patch.object(fetcher.requests, "get", return_value=response):
            context = fetcher.fetch_article_context(response.url)
        self.assertEqual(context.count("\n"), 9)
        self.assertLessEqual(len(context), 3500)

    def test_live_watch_polls_every_three_minutes_and_uses_breaking_thresholds(self):
        clock = [0.0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with (
            mock.patch.object(main, "LIVE_WATCH_MINUTES", 6),
            mock.patch.object(main, "LIVE_POLL_SECONDS", 180),
            mock.patch.object(main.time, "monotonic",
                              side_effect=lambda: clock[0]),
            mock.patch.object(main.time, "sleep", side_effect=fake_sleep),
            mock.patch.object(main, "run_once") as run_once,
        ):
            main.run_live_watch(object())
        self.assertEqual(run_once.call_count, 2)
        self.assertEqual(run_once.call_args.kwargs["max_age_override"], 25)
        self.assertEqual(run_once.call_args.kwargs["minimum_score"], 55)
        self.assertEqual(config.LIVE_POLL_SECONDS, 180)
        self.assertEqual(run_once.call_args.kwargs["telegram_sources"],
                         config.TELEGRAM_SOURCES)
        self.assertEqual(len(run_once.call_args.kwargs["rss_sources"]), 5)

    def test_og_media_skips_generic_logo_images(self):
        html = (
            '<meta property="og:image" content="https://cdn.test/logo-header.png">'
        )
        response = FakeFeedResponse(html.encode())
        response.text = html
        response.raise_for_status = lambda: None
        with mock.patch.object(requests, "get", return_value=response):
            self.assertEqual(
                media_upgrade.fetch_og_media("https://news.test/story"),
                (None, None),
            )
        self.assertFalse(media_upgrade._usable_image(
            "https://cdn.test/sprite-logo.png"))
        self.assertTrue(media_upgrade._usable_image(
            "https://cdn.test/story-photo-16x9.jpg"))

    def test_telegram_accepts_474_by_266_photo(self):
        image_bytes = io.BytesIO()
        Image.new("RGB", (474, 266), "blue").save(image_bytes, format="JPEG")
        self.assertIsNotNone(telegram_post._prepare_photo(image_bytes.getvalue()))

    def test_gemini_uses_next_model_after_404(self):
        responses = [
            _http_response(404, b'{"error":"missing model"}'),
            _http_response(
                200,
                b'{"candidates":[{"content":{"parts":[{"text":"Headline"}]}}]}',
            ),
        ]
        with (
            mock.patch.object(summarize.requests, "post",
                              side_effect=responses) as post,
            mock.patch.object(summarize.time, "sleep"),
        ):
            data = summarize._call_gemini({"contents": []})

        self.assertIn("candidates", data)
        self.assertIn("gemini-3.8-flash", post.call_args_list[0].args[0])
        self.assertIn("gemini-3.5-flash-lite", post.call_args_list[1].args[0])

    def test_gemini_ignores_thoughts_and_retries_short_bullet_output(self):
        short = {
            "candidates": [{
                "content": {"parts": [
                    {"thought": True, "text": "internal plan"},
                    {"text": "Headline\n- First verified fact"},
                ]},
            }],
        }
        complete = {
            "candidates": [{
                "content": {"parts": [
                    {"thought": True, "text": "another internal plan"},
                    {"text": "Headline\n- First verified fact\n- Second verified fact\n- Third verified fact"},
                ]},
            }],
        }
        cluster = {"title": "Headline", "members": []}
        with (
            mock.patch.object(summarize, "_call_gemini",
                              side_effect=[short, short, complete]) as call,
            mock.patch.object(summarize.time, "sleep"),
        ):
            result = summarize._summary_result(cluster, "source facts")

        self.assertEqual(call.call_count, 3)
        self.assertEqual(call.call_args_list[0].kwargs["model"],
                         summarize.GEMINI_MODELS[0])
        self.assertEqual(call.call_args_list[2].kwargs["model"],
                         summarize.GEMINI_MODELS[1])
        self.assertNotIn("internal plan", result)
        self.assertEqual(result.count("\n- "), 3)
        self.assertEqual(
            summarize._response_text({
                "candidates": [{
                    "content": {"parts": [
                        {"thought": True, "text": "never include this"},
                    ]},
                }],
            }),
            "",
        )

    def test_inactive_public_telegram_handles_are_not_configured(self):
        usernames = {source["username"] for source in config.TELEGRAM_SOURCES}
        self.assertNotIn("realDonaldTrump", usernames)
        self.assertNotIn("netanyahu", usernames)


if __name__ == "__main__":
    unittest.main()
