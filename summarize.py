"""
Turns a cluster of headlines/posts into a short, neutral, fact-first
Telegram post - now using Google Gemini instead of Claude, so the whole
pipeline runs on Google's free tier with no Anthropic API dependency.

Uses Gemini 3.5 Flash-Lite - switched from Gemini 2.5 Flash after discovering
via the account's actual quota page that 2.5 Flash only has a 20 requests/day
free-tier cap on this account, while 3.5 Flash-Lite has 500/day - the model
version choice was the bottleneck, not the account itself.
"""
import base64
from io import BytesIO
import re
import logging
import os
import threading
import time
from urllib.parse import quote
import requests
from PIL import Image

from fetcher import fetch_article_context
from cluster import topic_bucket

logger = logging.getLogger("news_bot.summarize")

GOOGLE_API_KEY = os.environ["GOOGLE_API_KEY"]
GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
)

MAX_RETRIES = 3
RETRY_BASE_DELAY_SECONDS = 6
# Summarization used to have no pacing at all between different clusters'
# calls (only retries of the SAME call were spaced). With single-source
# war posts now allowed, a run can need 50 individual summarize calls -
# with zero pacing that alone blows past the free tier's RPM limit, which
# is exactly what happened (23 requests in a minute against a 15 RPM cap).
PACING_DELAY_SECONDS = 5
GEMINI_REQUEST_INTERVAL_SECONDS = 4.1
_GEMINI_RATE_LOCK = threading.Lock()
_NEXT_GEMINI_REQUEST = 0.0
MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}

SYSTEM_PROMPT = """You are writing for a fast-moving geopolitical intelligence wire called \
MidWorld News. You will be given headlines, full Telegram posts, article paragraphs and source \
names that a matching system believes report on the same real-world event.

When a candidate image is attached, verify it visibly depicts the specific
story. Reject logos, text-only banners, unrelated advertisements, and generic
news graphics; never treat an unclear image as relevant.

CRITICAL FIRST CHECK: The matching system that grouped these headlines together is imperfect \
and sometimes wrongly groups headlines about DIFFERENT events that just share similar words \
(e.g. multiple distinct Iran-related developments all mentioning "strikes" and "Hormuz" but \
describing different specific incidents). Before writing anything else, check: do these \
headlines actually describe the SAME specific real-world event/development, or are they \
DIFFERENT developments (even if related to the same broader conflict/story)? \
If they are different events - even closely related ones in an ongoing conflict - respond with \
EXACTLY this and nothing else: NO_SINGLE_EVENT \
Do not explain, apologize, or describe what you would do instead - just output that exact \
token alone if the headlines don't share one specific event. This matters: the channel would \
rather skip a story than post a confused or contradictory merged summary.

If they DO describe the same event, continue below.

IMPORTANT: Always write your output in English, even if the source headlines \
are in another language (Arabic, Russian, Persian, etc.) - translate the \
substance into clear English rather than quoting or leaving any non-English text.

Write a concise but concrete intelligence brief containing only:
- One active-voice headline naming who did what, where, and the key toll or target.
  Prefix major kinetic attacks, assassinations, and war escalations with "🚨 BREAKING — ".
- 3 or 4 rich, fact-grounded bullets, each on its own line and prefixed with "- ".
- Bullet 1: what happened, exact places/facilities hit, forces involved, and reported weapons.
- Bullet 2: confirmed dead/wounded figures, civilian/military distinction, and named targets.
- Bullet 3: the reported trigger, retaliation chain, broken truce, or strategic objective.
- Bullet 4 is optional: official response, escalation, closures, troop moves, or market fallout.
- Include only verified facts and clearly attribute uncertain or single-source claims. Never
invent casualties, targets, weapons, motives, or numbers. If sources do not report a motive,
say that it was not reported instead of guessing.
- Preserve meaningful source disagreements by noting the exact competing claims.
- Do not add a category badge, emoji, bold markers, source footer, or other formatting;
the system adds those consistently.
- If sources meaningfully disagree on facts (not just tone), add one short line noting the \
discrepancy and which outlets report which version - using ONLY the exact source names given to \
you below, never any other name.
- CRITICAL: only ever refer to sources by the EXACT names given to you in the "Headlines reporting \
the same event" list below. NEVER invent, guess, paraphrase, or substitute a different outlet/ \
channel/account name - not even one that sounds plausible or that a headline's text happens to \
mention in passing. If a headline's own text references some other outlet by name, do not repeat \
that name as if it were one of your sources - only the bracketed [source] names given to you are \
your actual sources.
- NEVER write a source footer or citation list; the system adds one clickable source link.
- If any source is an independent/OSINT account rather than a mainstream outlet, treat its \
claims with the same "state what was reported, don't assert as fact beyond what's corroborated" \
caution as any other source - do not give it more or less weight for being independent.
- If the user message below includes an explicit note that this story is single-source, write it \
the way a normal news writer would attribute a claim to one outlet - naturally, in-sentence, \
using the source's actual name (e.g. "Clash Report says Iranian forces struck..." or "According \
to Middle East Spectator, ..."). Do NOT use a separate disclaimer tag, label, or prefix like \
"Unverified:" or "Single source:" - simple in-sentence attribution IS the signal to the reader \
that this is one account's claim, not confirmed by others. Keep it natural and readable, not \
clinical.
- No hashtags or clickbait phrasing.
- Keep headline plus bullets at or below 920 characters, so the complete brief fits a Telegram
  photo caption with source attribution.
- Output plain text only, exactly as specified. No preamble like "Here is the summary."
"""

REFUSAL_MARKERS = [
    "cannot be combined", "can't responsibly combine", "completely different events",
    "completely unrelated events", "please resubmit", "please provide headlines",
    "i can only write one post", "different real-world events",
]

_CATEGORY_BADGES = {
    "finance": "📈 MARKETS",
    "tech": "💻 TECHNOLOGY",
    "us": "🏛️ POLICY",
    "europe": "🏛️ POLICY",
    "caucasus": "🌍 GEOPOLITICS",
    "sports": "⚽ SPORTS",
    "top": "🌍 GEOPOLITICS",
    "general": "🌍 GEOPOLITICS",
}
_ENERGY_TERMS = {
    "energy", "oil", "gas", "opec", "pipeline", "power grid", "electricity",
    "lng", "crude", "refinery",
}
_POLICY_TERMS = {
    "policy", "law", "bill", "parliament", "congress", "government", "minister",
    "sanction", "tariff", "election", "court", "legislation", "regulation",
}
_ENERGY_PATTERN = re.compile(
    r"\b(?:" + "|".join(
        re.escape(term) for term in sorted(_ENERGY_TERMS, key=len, reverse=True)
    ) + r")\b"
)
_POLICY_PATTERN = re.compile(
    r"\b(?:" + "|".join(
        re.escape(term) for term in sorted(_POLICY_TERMS, key=len, reverse=True)
    ) + r")\b"
)


def _escape_markdown(text):
    return re.sub(r"([_*`\[\]])", r"\\\1", text.strip())


def _category_badge(cluster):
    text = " ".join(
        [cluster.get("title", "")]
        + [member.get("title", "") for member in cluster.get("members", [])]
    ).casefold()
    if _ENERGY_PATTERN.search(text):
        return "⚡ ENERGY"
    if topic_bucket(cluster) == "finance" or any(
            term in text for term in ("market", "stocks", "shares", "trading", "economy")):
        return "📈 MARKETS"
    if _POLICY_PATTERN.search(text):
        return "🏛️ POLICY"
    return _CATEGORY_BADGES.get(topic_bucket(cluster), "🌍 GEOPOLITICS")


def _format_post(result, cluster):
    lines = [line.strip() for line in result.splitlines() if line.strip()]
    headline = lines[0] if lines else cluster.get("title", "")
    headline = re.sub(r"^\*+|\*+$", "", headline).strip()
    if headline.startswith("- "):
        headline = cluster.get("title", "")
        bullet_lines = lines
    else:
        bullet_lines = lines[1:]

    bullets = []
    for line in bullet_lines:
        line = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", line).strip()
        if line:
            bullets.append(line)
    if not bullets:
        prose = " ".join(bullet_lines)
        bullets = [part.strip() for part in re.split(r"(?<=[.!?])\s+", prose) if part.strip()]
    bullets = bullets[:4]
    if len(bullets) < 3:
        logger.warning("Discarding summary without at least three fact bullets: %s",
                       cluster.get("title", "")[:80])
        return None

    members = sorted(
        cluster.get("members", []),
        key=lambda member: member.get("published", 0),
        reverse=True,
    )
    source = next(
        (member for member in members
         if member.get("link", "").startswith(("http://", "https://"))),
        None,
    )
    source_line = ""
    if source:
        source_url = quote(source["link"], safe=":/?&=#%+;,@!$'*-._~")
        source_line = f"\n\n📰 [Source]({source_url})"
    prefix = f"{_category_badge(cluster)}\n*{_escape_markdown(headline)}*"
    formatted_bullets = []
    content_budget = min(920, 1000 - len(source_line))
    current_length = len(prefix) + 2
    if content_budget < current_length + 30:
        logger.warning("Discarding summary with oversized source attribution: %s",
                       cluster.get("title", "")[:80])
        return None
    for index, bullet in enumerate(bullets):
        rendered = f"• {_escape_markdown(bullet)}"
        separator_length = 1 if formatted_bullets else 0
        available = content_budget - current_length - separator_length
        if len(rendered) > available:
            if index < 3 or available < 12:
                logger.warning("Discarding overlong summary for: %s",
                               cluster.get("title", "")[:80])
                return None
            break
        formatted_bullets.append(rendered)
        current_length += separator_length + len(rendered)
    if len(formatted_bullets) < 3:
        return None
    body = "\n".join(formatted_bullets)
    return (
        f"{prefix}\n\n"
        f"{body}{source_line}"
    )


def _call_gemini(payload, model=None):
    global _NEXT_GEMINI_REQUEST
    last_error = None
    models = (model,) if model else GEMINI_MODELS
    for model_name in models:
        model_error = None
        for attempt in range(MAX_RETRIES):
            try:
                with _GEMINI_RATE_LOCK:
                    wait = _NEXT_GEMINI_REQUEST - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
                    _NEXT_GEMINI_REQUEST = (
                        time.monotonic() + GEMINI_REQUEST_INTERVAL_SECONDS)
                resp = requests.post(
                    f"{GEMINI_ROOT}/{model_name}:generateContent",
                    params={"key": GOOGLE_API_KEY},
                    json=payload,
                    timeout=30,
                )
                resp.raise_for_status()
                return resp.json()
            except requests.exceptions.HTTPError as exc:
                model_error = last_error = exc
                status = (exc.response.status_code
                          if exc.response is not None else None)
                if status in (429, 500, 502, 503) and attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_BASE_DELAY_SECONDS * (attempt + 1))
                    continue
                break
            except requests.exceptions.RequestException as exc:
                model_error = last_error = exc
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_BASE_DELAY_SECONDS * (attempt + 1))
                    continue
                break
            except ValueError as exc:
                model_error = last_error = exc
                break
        logger.warning("Gemini model %s failed: %s", model_name, model_error)
    raise last_error


def _response_text(data):
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    visible = [
        part["text"].strip()
        for part in parts
        if not part.get("thought")
        and isinstance(part.get("text"), str)
        and part["text"].strip()
    ]
    return "\n".join(visible)


def _has_three_fact_bullets(result):
    lines = result.splitlines()
    if lines and lines[0].strip().upper().startswith("IMAGE_RELEVANT:"):
        if lines[0].strip().upper() != "IMAGE_RELEVANT: YES":
            return True
        lines = lines[1:]
    if lines:
        lines = lines[1:]  # The first remaining line is the post headline.
    return sum(
        bool(re.match(r"^\s*(?:[-*•]|\d+[.)])\s+\S", line))
        for line in lines
    ) >= 3


def _download_photo(url):
    try:
        with requests.get(url, headers=IMAGE_REQUEST_HEADERS,
                          timeout=20, stream=True) as response:
            response.raise_for_status()
            mime_type = (response.headers.get("content-type") or "").split(";")[0]
            if not mime_type.startswith("image/"):
                return None
            chunks, size = [], 0
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    logger.info("Skipping oversized candidate image: %s", url[:120])
                    return None
                chunks.append(chunk)
            image = b"".join(chunks)
            if image:
                try:
                    with Image.open(BytesIO(image)) as decoded:
                        width, height = decoded.size
                except (OSError, ValueError):
                    return None
                return {
                    "mimeType": mime_type,
                    "data": base64.b64encode(image).decode("ascii"),
                    "dimensions": (width, height),
                }
    except requests.RequestException as e:
        logger.info("Could not download candidate image %s: %s", url[:120], e)
    return None


def _summary_result(cluster, user_content, image=None):
    parts = [{"text": user_content}]
    if image:
        parts.append({
            "inlineData": {
                "mimeType": image["mimeType"],
                "data": image["data"],
            },
        })
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": parts}],
        "generationConfig": {"maxOutputTokens": 2048, "temperature": 0.4},
    }

    try:
        result = ""
        for model in GEMINI_MODELS:
            model_result = ""
            for attempt in range(2):
                try:
                    data = _call_gemini(payload, model=model)
                except Exception as exc:
                    logger.warning("Gemini model %s failed for '%s': %s",
                                   model, cluster["title"][:60], exc)
                    break
                model_result = _response_text(data)
                if (not model_result
                        or model_result == "NO_SINGLE_EVENT"
                        or model_result.startswith("NO_SINGLE_EVENT")):
                    if model_result:
                        result = model_result
                    elif attempt == 0:
                        continue
                    break
                first_line = model_result.splitlines()[0].strip().upper()
                if (first_line == "IMAGE_RELEVANT: NO"
                        or _has_three_fact_bullets(model_result)):
                    result = model_result
                    break
                if attempt == 0:
                    logger.info(
                        "Gemini model %s returned fewer than three fact bullets "
                        "for '%s'; retrying",
                        model, cluster["title"][:60],
                    )
            if result:
                break
        if not result:
            raise ValueError("Gemini models returned no usable text")
    except Exception as e:
        logger.error("Summarization call failed for '%s': %s", cluster["title"][:60], e)
        return None
    finally:
        time.sleep(PACING_DELAY_SECONDS)

    if result == "NO_SINGLE_EVENT" or result.startswith("NO_SINGLE_EVENT"):
        return None
    lowered = result.lower()
    if any(marker in lowered for marker in REFUSAL_MARKERS):
        logger.warning("Detected leaked refusal/meta-commentary, discarding: %s", result[:150])
        return None
    return result


def summarize_cluster(cluster, unverified=False):
    lines = []
    context_source_count = 0
    for m in cluster["members"]:
        lines.append(f"- [{m['source']}] {m['title']} ({m['link']})")
        if context_source_count >= 4:
            continue
        full_text = (m.get("full_text") or m.get("summary") or "").strip()
        if full_text:
            lines.append(f"  Full post: {full_text[:2200]}")
            context_source_count += 1
        else:
            context_source_count += 1
            context = fetch_article_context(
                m["link"], m.get("publisher_url", ""))
            if context:
                lines.append(f"  Article text: {context}")
    user_content = "Headlines reporting the same event:\n" + "\n".join(lines)

    if unverified:
        user_content += (
            "\n\nNOTE: This comes from a single independent/OSINT source only - no wire service "
            "or second source has corroborated it yet. Attribute the claim naturally by name in "
            "your sentences (e.g. \"[Source] reports...\" or \"According to [Source], ...\") "
            "rather than using a separate disclaimer label - simple attribution is enough."
        )

    trusted_rss_photo = None
    for candidate in cluster.get("photo_candidates", []):
        url = candidate.get("url")
        image = _download_photo(url) if url else None
        if image is None:
            continue
        is_high_res_rss = (
            candidate.get("kind") == "rss"
            and image.get("dimensions", (0, 0))[0] >= 440
            and image.get("dimensions", (0, 0))[1] >= 240
        )
        if is_high_res_rss and trusted_rss_photo is None:
            trusted_rss_photo = url
        image_prompt = (
            user_content
            + "\n\nA candidate story image is attached. Decide whether it visibly "
            "depicts this specific story. Reject generic news-network logos, "
            "text-only banners, unrelated advertisements, and unrelated images. "
            "On the first line output exactly IMAGE_RELEVANT: YES or "
            "IMAGE_RELEVANT: NO. Then, only if YES, write the requested post."
        )
        visual_result = _summary_result(cluster, image_prompt, image)
        first_line, _, visual_summary = (visual_result or "").partition("\n")
        relevance = first_line.strip().upper()
        if relevance.startswith("IMAGE_RELEVANT: NO"):
            logger.info("Gemini rejected candidate image as irrelevant: %s",
                        url[:120])
            if trusted_rss_photo == url:
                trusted_rss_photo = None
            continue
        if relevance == "IMAGE_RELEVANT: YES" and visual_summary.strip():
            formatted = _format_post(visual_summary.strip(), cluster)
            if formatted:
                return formatted, url
        if not visual_result:
            continue
        logger.info("Gemini rejected or could not verify candidate image: %s",
                    url[:120])

    result = _summary_result(cluster, user_content)
    if not result:
        return None, None

    if result == "NO_SINGLE_EVENT" or result.startswith("NO_SINGLE_EVENT"):
        return None, None

    # Defense in depth: if the model ignored the sentinel instruction and
    # wrote free-form refusal/meta-commentary instead, catch it here rather
    # than ever posting it to the channel.
    lowered = result.lower()
    if any(marker in lowered for marker in REFUSAL_MARKERS):
        logger.warning("Detected leaked refusal/meta-commentary, discarding: %s", result[:150])
        return None, None

    formatted = _format_post(result, cluster)
    if not formatted:
        return None, None
    return formatted, trusted_rss_photo
