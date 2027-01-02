"""
Centrist News Bot - single run.

Each run:
  1. Fetch latest entries from all sources
  2. Store new entries, cluster recent entries into "events"
  3. For each cluster that is newly confirmed (per cluster.is_confirmed):
     a. Check topic relevance (cached so it only runs once per cluster)
     b. Check it isn't a near-duplicate of something already posted recently
     c. Summarize it - if the summarizer determines the headlines don't
        actually share one event (NO_SINGLE_EVENT), skip rather than post
        a confused/refusal-text post
     d. Post to Telegram and mark it posted

This script runs ONCE per invocation and exits. Continuous operation comes
from a GitHub Actions workflow that triggers it on a cron schedule (see
.github/workflows/news-bot.yml and README.md) - no server required.
"""
import json
import logging
import re
import sys
import time

from config import (
    DB_PATH, CLUSTER_WINDOW_MINUTES, MAX_POSTS_PER_RUN,
    MAX_STORY_AGE_MINUTES, MIN_SECONDS_BETWEEN_POSTS,
    LIVE_WATCH_MINUTES, LIVE_POLL_SECONDS, SOURCES, TELEGRAM_SOURCES,
)
from storage import Storage, normalize_headline
from fetcher import fetch_all_entries, resolve_cluster_article_links
from cluster import (
    cluster_entries, is_confirmed, is_high_impact_economic, is_near_duplicate,
    needs_unverified_label, topic_bucket,
)
from filter import classify_batch, keyword_prefilter, BATCH_SIZE
from summarize import summarize_cluster
from telegram_post import post_to_channel
from sports_scores import fetch_upcoming_fixtures, fetch_recent_results
from media_upgrade import upgrade_cluster_media

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("news_bot.main")


def _posted_headline(summary: str, fallback: str) -> str:
    for line in summary.splitlines():
        match = re.fullmatch(r"\*(.+)\*", line.strip())
        if match:
            return match.group(1).replace("\\*", "*").strip()
    return fallback


# Severity-ranked buckets. Scores sort stories within each bucket.
_BUCKET_ORDER = [
    "conflict_geopolitics", "top", "macro_energy", "world_powers", "tech",
]
_KINETIC_RE = re.compile(
    r"\b(?:airstrike|strike|bombed|bombing|shelling|missile|drone|"
    r"intercepted|killed|dead|casualties|assassinated|eliminated|raid|"
    r"invasion|offensive|troops|warship|tanker|explosion|blast|ceasefire|"
    r"retaliation|nuclear|coup|sanctions|blockade|hostage)\b",
    re.IGNORECASE,
)
_FLASHPOINT_RE = re.compile(
    r"\b(?:Lebanon|Beirut|Israel|Gaza|West Bank|Iran|Syria|Iraq|Yemen|"
    r"Houthi|Red Sea|Hormuz|Ukraine|Russia|Kyiv|Moscow|Taiwan|China|"
    r"North Korea|NATO)\b",
    re.IGNORECASE,
)
_LOW_STAKES_RE = re.compile(
    r"\b(?:minor appointment|routine appointment|resigns|resignation|"
    r"local tax bands?|filing delay|filing delays|celebrity pardon|"
    r"symbolic pardon|minor sports?)\b",
    re.IGNORECASE,
)
_ENERGY_RE = re.compile(
    r"\b(?:oil|gas|lng|opec|energy|pipeline|refinery|electricity|"
    r"power grid|crude|shipping)\b",
    re.IGNORECASE,
)
_WORLD_POWER_RE = re.compile(
    r"\b(?:united states|u\.s\.|white house|pentagon|european union|"
    r"europe|nato|china|taiwan|north korea|russia|ukraine)\b",
    re.IGNORECASE,
)
_TECH_RE = re.compile(
    r"\b(?:artificial intelligence|ai|cyberattack|cyber attack|"
    r"semiconductor|chip|technology|tech)\b",
    re.IGNORECASE,
)


def score_cluster(cluster: dict, now: float) -> int:
    """Score conflict urgency, flashpoint relevance, corroboration and age."""
    text = " ".join(
        [cluster.get("title", "")]
        + [str(member.get("title", "")) + " " + str(member.get("full_text", ""))
           for member in cluster.get("members", [])]
    )
    score = 60 if _KINETIC_RE.search(text) else 0
    score += 30 if _FLASHPOINT_RE.search(text) else 0
    score += 10 * len(cluster.get("sources", set()))
    age = _cluster_age_minutes(cluster, now)
    if age is not None and 0 <= age < 60:
        score += round(25 * (60 - age) / 60)
    if _LOW_STAKES_RE.search(text):
        score -= 35
    return score


def _priority_bucket(cluster: dict, now: float) -> str:
    score = score_cluster(cluster, now)
    text = " ".join(
        [cluster.get("title", "")]
        + [str(member.get("title", "")) + " " + str(member.get("full_text", ""))
           for member in cluster.get("members", [])]
    )
    if score >= 60 and (_KINETIC_RE.search(text) or _FLASHPOINT_RE.search(text)):
        return "conflict_geopolitics"
    if _ENERGY_RE.search(text) or topic_bucket(cluster) == "finance":
        return "macro_energy"
    if _WORLD_POWER_RE.search(text):
        return "world_powers"
    if _TECH_RE.search(text) or topic_bucket(cluster) == "tech":
        return "tech"
    if topic_bucket(cluster) == "top":
        return "top"
    return "world_powers"


def _diversify_by_topic(clusters: list, now: float | None = None) -> list:
    """Order by severity while reserving up to 75% of slots for conflict."""
    now = time.time() if now is None else now
    buckets = {}
    for c in clusters:
        bucket = _priority_bucket(c, now)
        buckets.setdefault(bucket, []).append(c)
    for bucket in buckets.values():
        bucket.sort(key=lambda cluster: score_cluster(cluster, now), reverse=True)

    conflict_limit = int(MAX_POSTS_PER_RUN * 0.75)
    conflict = buckets.get("conflict_geopolitics", [])
    ordered = conflict[:conflict_limit]
    for bucket_name in _BUCKET_ORDER[1:]:
        ordered.extend(buckets.get(bucket_name, []))
    return ordered


def _enrich_cluster(cluster: dict):
    resolve_cluster_article_links(cluster)
    summary, verified_photo = summarize_cluster(
        cluster, unverified=needs_unverified_label(cluster))
    media = (upgrade_cluster_media(cluster)
             if summary and not verified_photo else None)
    return summary, verified_photo, media


def _cluster_age_minutes(cluster: dict, now: float) -> float | None:
    timestamps = [
        float(member["published"])
        for member in cluster.get("members", [])
        if member.get("has_timestamp")
        and isinstance(member.get("published"), (int, float))
        and member["published"] > 0
    ]
    if not timestamps:
        return None
    return (now - max(timestamps)) / 60


def _cluster_is_fresh(cluster: dict, now: float,
                      max_age_minutes: int = MAX_STORY_AGE_MINUTES) -> bool:
    age = _cluster_age_minutes(cluster, now)
    return age is not None and 0 <= age <= max_age_minutes


def _effective_max_age_minutes(run_started_at: float,
                               previous_run_at: float | None) -> int:
    if previous_run_at is None:
        return MAX_STORY_AGE_MINUTES
    gap_minutes = int((run_started_at - previous_run_at) / 60)
    return min(480, max(MAX_STORY_AGE_MINUTES, gap_minutes + 30))


def _wait_for_post_spacing(store: Storage) -> None:
    last_posted_at = store.get_last_telegram_post_at()
    if last_posted_at is None:
        return
    remaining = MIN_SECONDS_BETWEEN_POSTS - (time.time() - last_posted_at)
    if remaining > 0:
        time.sleep(remaining)


def run_once(store: Storage, rss_sources=None, telegram_sources=None,
             max_age_override=None, minimum_score=None):
    run_started_at = time.time()
    previous_run_at = store.get_last_run_at()
    store.record_run_at(run_started_at)
    effective_max_age_minutes = _effective_max_age_minutes(
        run_started_at, previous_run_at)
    lookback_minutes = max(CLUSTER_WINDOW_MINUTES, effective_max_age_minutes)
    if (previous_run_at is not None
            and effective_max_age_minutes > MAX_STORY_AGE_MINUTES):
        logger.info(
            "Delayed scheduled run detected; expanding story lookback to "
            "%d minutes", effective_max_age_minutes)

    new_entries = fetch_all_entries(rss_sources, telegram_sources)
    logger.info("Fetched %d entries from sources", len(new_entries))

    new_count = 0
    for e in new_entries:
        if not store.has_seen_entry(e["entry_id"]):
            store.add_entry(
                e["entry_id"], e["title"], e["link"],
                e["source"], e["lean"], e["published"], None,
                media_url=e.get("media_url"), media_type=e.get("media_type"),
                photo_candidates=e.get("photo_candidates"),
                publisher_url=e.get("publisher_url", ""),
                has_timestamp=e.get("has_timestamp", False),
                full_text=e.get("full_text", e.get("summary", "")),
            )
            new_count += 1
    logger.info("%d new entries stored", new_count)

    recent_rows = store.get_recent_entries(lookback_minutes)
    recent_entries = [
        {
            "entry_id": r[0], "title": r[1], "link": r[2],
            "source": r[3], "lean": r[4], "published": r[5],
            "media_url": r[7], "media_type": r[8],
            "photo_candidates": json.loads(r[9] or "[]"),
            "publisher_url": r[10] if len(r) > 10 else "",
            "has_timestamp": bool(r[11]) if len(r) > 11 else False,
            "full_text": r[12] if len(r) > 12 else "",
        }
        for r in recent_rows
    ]

    clusters = cluster_entries(recent_entries)
    logger.info("Formed %d clusters from %d recent entries", len(clusters), len(recent_entries))
    freshness_now = time.time()
    fresh_clusters = []
    for cluster in clusters:
        age = _cluster_age_minutes(cluster, freshness_now)
        max_age = (max_age_override if max_age_override is not None
                   else effective_max_age_minutes)
        if age is None or age < 0 or age > max_age:
            # Entries were inserted into seen_entries above, so stale feed
            # items are consumed without entering the posting/classification queue.
            continue
        fresh_clusters.append(cluster)
    if len(fresh_clusters) != len(clusters):
        logger.debug(
            "Discarded %d stale or undated clusters",
            len(clusters) - len(fresh_clusters))
    clusters = fresh_clusters

    recent_posted_titles = store.get_recent_posted_titles(40)

    # --- Pass 1: figure out which clusters need a fresh classification
    # call, and which are already known to be posted, off-topic, or
    # duplicates - all without touching the API. ---
    needs_classification = []
    ready_to_post = []

    for c in clusters:
        if not is_confirmed(c):
            continue
        if store.is_posted(c["cluster_key"]):
            continue
        if store.is_recent_headline_duplicate(c["title"], recent_posted_titles):
            logger.info("Skipped (near-duplicate of recent post): %s", c["title"][:80])
            continue

        already_evaluated = store.is_evaluated(c["cluster_key"])
        if already_evaluated is False:
            continue  # previously judged off-topic, don't re-check or re-post
        if already_evaluated is True:
            ready_to_post.append(c)  # already known relevant from a prior run
        else:
            # Top-tier aggregator stories (Google News Top Stories / World)
            # skip the keyword pre-filter and always go to the classifier: a
            # top global headline must never be dropped just because its
            # wording happens to miss our keyword list. Everything else still
            # uses the cheap keyword gate to save API calls.
            if topic_bucket(c) != "top" and not keyword_prefilter(c):
                # Confidently off-topic on keywords alone - never spends an
                # API call, which matters a lot on accounts with a very low
                # daily quota. Cached the same as a real "NO" verdict.
                store.mark_evaluated(c["cluster_key"], False)
                logger.info("Skipped (off-topic, keyword pre-filter): %s", c["title"][:80])
                continue
            needs_classification.append(c)

    # --- Pass 2: batch-classify everything that needs it, a handful of
    # clusters per API call instead of one call each - this is what keeps
    # a run with 100+ candidate clusters to roughly 12-15 API calls total
    # instead of 100+, which is what actually respects the free-tier rate
    # limit regardless of how much any single call is paced. ---
    for i in range(0, len(needs_classification), BATCH_SIZE):
        batch = needs_classification[i:i + BATCH_SIZE]
        results = classify_batch(batch)
        for c in batch:
            verdict = results.get(c["cluster_key"])
            if verdict is None:
                # Batch call failed - do NOT cache anything, just retry
                # next run. Never treat "couldn't check" as "irrelevant."
                logger.info("Skipped (classifier unavailable, will retry): %s", c["title"][:80])
                continue
            store.mark_evaluated(c["cluster_key"], verdict)
            if verdict:
                ready_to_post.append(c)
            else:
                logger.info("Skipped (off-topic): %s", c["title"][:80])

    # --- Pass 3: summarize and post everything that made it through. ---
    posted_this_run = 0
    posted_with_media_count = 0

    def try_summarize_and_post(cluster, allow_split_retry=True, enriched=None):
        nonlocal posted_this_run, posted_with_media_count
        if posted_this_run >= MAX_POSTS_PER_RUN:
            return  # cap reached - remaining candidates stay cached as
                     # relevant and get picked up on the next run instead
        try:
            summary, verified_photo, upgraded_media = (
                enriched if enriched is not None else _enrich_cluster(cluster))
            if summary is None:
                if allow_split_retry and len(cluster["members"]) > 1:
                    # The summarizer determined this cluster's headlines
                    # don't actually share one event - likely a false merge
                    # from the title-similarity clustering being too loose
                    # for a busy, fast-moving story. Retry once by
                    # re-clustering just these members with a much stricter
                    # threshold, so genuinely distinct developments each get
                    # their own shot at posting instead of the whole thing
                    # being thrown away. No further recursion if a
                    # sub-cluster ALSO fails - just give up on that piece.
                    sub_clusters = cluster_entries(cluster["members"], similarity_threshold=0.75)
                    if len(sub_clusters) > 1:
                        logger.info(
                            "Retrying as %d smaller clusters (was 'not one event'): %s",
                            len(sub_clusters), cluster["title"][:80],
                        )
                        for sub in sub_clusters:
                            if not is_confirmed(sub):
                                continue
                            if store.is_posted(sub["cluster_key"]):
                                continue
                            if store.is_recent_headline_duplicate(
                                    sub["title"], recent_posted_titles):
                                continue
                            try_summarize_and_post(sub, allow_split_retry=False)
                    else:
                        logger.info("Skipped (not actually one event): %s", cluster["title"][:80])
                else:
                    logger.info("Skipped (not actually one event): %s", cluster["title"][:80])
                return

            if is_high_impact_economic(cluster):
                badge, separator, story = summary.partition("\n")
                summary = f"{badge} · 🔴 HIGH IMPACT{separator}{story}"

            source_links = []
            seen_sources = set()
            for member in sorted(
                    cluster["members"],
                    key=lambda item: item.get("published", 0),
                    reverse=True):
                source, url = member.get("source"), member.get("link")
                if (source and url and url.startswith(("http://", "https://"))
                        and source not in seen_sources):
                    source_links.append((source, url))
                    seen_sources.add(source)
                    if len(source_links) == 2:
                        break

            if verified_photo:
                media_url, media_type, fallback_image_url = (
                    verified_photo, "photo", None)
            else:
                media_url, media_type, fallback_image_url = (
                    upgraded_media or (None, None, None))
                if media_type != "video":
                    media_url, media_type = None, None
            if not media_url and not fallback_image_url:
                logger.info(
                    "No media found for: %s (member links: %s)",
                    cluster["title"][:80],
                    [m["link"] for m in cluster["members"][:3]],
                )

            _wait_for_post_spacing(store)
            sent_as = post_to_channel(
                summary,
                sources=list(cluster["sources"]),
                source_links=source_links,
                media_url=media_url,
                media_type=media_type,
                fallback_image_url=fallback_image_url,
                photo_verified=verified_photo is not None,
            )
            # Count media by how the post ACTUALLY went out, not merely by
            # whether a media URL was found - so a photo/video that fell back
            # to text is reported honestly as text-only.
            if sent_as in ("photo", "video"):
                posted_with_media_count += 1
            normalized_headline = normalize_headline(
                _posted_headline(summary, cluster["title"]))
            store.mark_posted(
                cluster["cluster_key"],
                title=cluster["title"],
                normalized_headline=normalized_headline,
            )
            recent_posted_titles.insert(0, normalized_headline)
            del recent_posted_titles[40:]
            posted_this_run += 1
            logger.info("Posted: %s", cluster["title"][:80])
        except Exception as e:
            logger.error("Failed to summarize/post cluster '%s': %s", cluster["title"][:80], e)

    # Rank urgent kinetic/geopolitical stories first, while limiting them to
    # 75% of the run's slots so major non-conflict news can still surface.
    if minimum_score is not None:
        ready_to_post = [
            cluster for cluster in ready_to_post
            if score_cluster(cluster, time.time()) >= minimum_score
        ]
    ordered_ready = _diversify_by_topic(ready_to_post, time.time())
    for cluster in ordered_ready:
        if posted_this_run >= MAX_POSTS_PER_RUN:
            logger.info(
                "Reached per-run post cap (%d) - remaining candidates will "
                "be picked up on later scheduled runs.", MAX_POSTS_PER_RUN,
            )
            break
        try:
            enrichment = _enrich_cluster(cluster)
        except Exception as exc:
            logger.error("Failed to enrich cluster '%s': %s",
                         cluster["title"][:80], exc)
            continue
        try_summarize_and_post(cluster, enriched=enrichment)

    logger.info(
        "Run complete. Posted %d new stories (%d with media, %d text-only).",
        posted_this_run, posted_with_media_count, posted_this_run - posted_with_media_count,
    )


def run_live_watch(store: Storage):
    """Poll conflict and Telegram sources for fresh, high-scoring updates."""
    watch_sources = [
        source for source in SOURCES
        if source.get("lean") in {
            "defense_breaking", "defense_one", "mideast_eye", "scmp_asia",
        } or "airstrike+OR+missile+OR+killed+OR+military+strike" in source["url"]
    ]
    deadline = time.monotonic() + LIVE_WATCH_MINUTES * 60
    logger.info(
        "Starting %d-minute live conflict watch (%d-second polling)",
        LIVE_WATCH_MINUTES, LIVE_POLL_SECONDS,
    )
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(LIVE_POLL_SECONDS, remaining))
        logger.info("Live watch poll: checking conflict and Telegram sources")
        try:
            run_once(
                store,
                rss_sources=watch_sources,
                telegram_sources=TELEGRAM_SOURCES,
                max_age_override=25,
                minimum_score=55,
            )
        except Exception as exc:
            logger.error("Live watch poll failed: %s", exc, exc_info=True)
        if time.monotonic() >= deadline:
            break


def run_sports_scores(store: Storage):
    """
    Posts upcoming fixtures and newly finished results for the configured
    leagues/UFC. Separate from the news pipeline - no confirmation or topic
    classification needed, this is structured schedule/score data. Batches
    everything new into one digest message per category per run rather than
    one message per match, to avoid spamming the channel.

    Cross-checked against the SAME near-duplicate pool the news pipeline
    uses (store.get_recent_posted_titles), and adds its own posts to that
    pool too - without this, a match result reported both by TheSportsDB
    here AND by an article from BBC Football/Fabrizio Romano in the news
    pipeline would post twice as two unrelated-looking messages.
    """
    # The public TheSportsDB test key "3" is rejected (403) for these
    # endpoints, so skip cleanly instead of spamming 403 warnings every run.
    # Set a real THESPORTSDB_API_KEY (free from thesportsdb.com) as a secret
    # to enable the fixtures/results digest.
    from config import THESPORTSDB_API_KEY
    if THESPORTSDB_API_KEY in ("", "3", None):
        logger.info(
            "Sports scores skipped: no TheSportsDB API key set "
            "(set THESPORTSDB_API_KEY to enable football fixtures/results)."
        )
        return

    recent_posted_titles = store.get_recent_posted_titles()

    new_fixtures = []
    for fx in fetch_upcoming_fixtures():
        key = f"fixture:{fx['event_id']}"
        title = f"{fx['home']} vs {fx['away']}"
        if store.is_sports_posted(key):
            continue
        if is_near_duplicate(title, recent_posted_titles):
            store.mark_sports_posted(key)  # don't re-check this event every run
            continue
        new_fixtures.append(fx)
        store.mark_sports_posted(key)

    new_results = []
    for res in fetch_recent_results():
        key = f"result:{res['event_id']}"
        title = f"{res['home']} {res['home_score']}-{res['away_score']} {res['away']}"
        if store.is_sports_posted(key):
            continue
        if is_near_duplicate(title, recent_posted_titles):
            store.mark_sports_posted(key)
            continue
        new_results.append(res)
        store.mark_sports_posted(key)

    if new_results:
        lines = ["🏆 *Results*"]
        for r in sorted(new_results, key=lambda x: x["when"]):
            title = f"{r['home']} {r['home_score']}-{r['away_score']} {r['away']}"
            lines.append(f"{r['league']}: {title}")
            store.mark_posted(f"sports_result:{r['event_id']}", title=title)
        try:
            _wait_for_post_spacing(store)
            post_to_channel("\n".join(lines), sources=["TheSportsDB"])
            logger.info("Posted sports results digest (%d matches)", len(new_results))
        except Exception as e:
            logger.error("Failed to post sports results digest: %s", e)

    if new_fixtures:
        lines = ["📅 *Upcoming*"]
        for fx in sorted(new_fixtures, key=lambda x: x["when"]):
            when_str = fx["when"].strftime("%a %H:%M UTC")
            title = f"{fx['home']} vs {fx['away']}"
            lines.append(f"{fx['league']}: {title} - {when_str}")
            store.mark_posted(f"sports_fixture:{fx['event_id']}", title=title)
        try:
            _wait_for_post_spacing(store)
            post_to_channel("\n".join(lines), sources=["TheSportsDB"])
            logger.info("Posted sports fixtures digest (%d matches)", len(new_fixtures))
        except Exception as e:
            logger.error("Failed to post sports fixtures digest: %s", e)

    if not new_results and not new_fixtures:
        logger.info("Sports scores: nothing new this run")


def main():
    store = Storage(DB_PATH)
    logger.info("News bot run starting.")
    try:
        run_once(store)
    except Exception as e:
        logger.error("Unhandled error in news run: %s", e, exc_info=True)
        sys.exit(1)

    try:
        run_live_watch(store)
    except Exception as e:
        logger.error("Live watch failed: %s", e, exc_info=True)

    try:
        run_sports_scores(store)
    except Exception as e:
        logger.error("Unhandled error in sports scores run: %s", e, exc_info=True)
        # Don't exit(1) here - the news portion already succeeded, a sports
        # scores failure shouldn't mark the whole workflow run as failed.

    # Keep the committed dedup DB from growing without bound (old rows beyond
    # the clustering/dedup windows are dead weight). Never fatal.
    try:
        deleted = store.prune()
        logger.info("Pruned %d old rows from the dedup DB and vacuumed it.", deleted)
    except Exception as e:
        logger.error("DB prune failed (non-fatal): %s", e)

    logger.info("News bot run finished.")


if __name__ == "__main__":
    main()
