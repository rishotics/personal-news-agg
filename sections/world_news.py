import html
import json
import logging
import re
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import feedparser
import requests

from config import NEWS_BUCKETS, NEWS_API_KEY, MAX_ARTICLES_BEFORE_DEDUP, EDITION_TZ
from services.llm_client import summarize
from services import mongo_store

logger = logging.getLogger(__name__)


@dataclass
class Article:
    title: str
    url: str
    source: str
    summary: str
    published: str | None = None
    image_url: str | None = None


def _fetch_rss(feed_urls: list[str]) -> list[Article]:
    """Fetch articles from the given RSS feeds.

    A feed that returns zero entries is logged loudly: feedparser reports a
    dead feed as an empty list rather than raising, which is how a broken
    source can sit in the config for years contributing nothing.
    """
    articles = []
    for feed_url in feed_urls:
        try:
            # feedparser has no timeout of its own; one hung server would
            # otherwise stall the whole run until the job is killed.
            resp = requests.get(feed_url, timeout=20, headers={"User-Agent": feedparser.USER_AGENT})
            feed = feedparser.parse(resp.content)
            if not feed.entries:
                logger.warning("DEAD FEED (0 entries): %s", feed_url)
                continue
            source = feed.feed.get("title", feed_url)
            for entry in feed.entries[:10]:
                pub = entry.get("published", "")
                # Extract image from media_thumbnail or media_content
                image_url = None
                if entry.get("media_thumbnail"):
                    image_url = entry["media_thumbnail"][0].get("url")
                elif entry.get("media_content"):
                    for mc in entry["media_content"]:
                        if mc.get("medium") == "image" or mc.get("url", "").split("?")[0].split(".")[-1] in ("jpg", "jpeg", "png", "webp"):
                            image_url = mc.get("url")
                            break
                articles.append(Article(
                    title=entry.get("title", ""),
                    url=entry.get("link", ""),
                    source=source,
                    summary=entry.get("summary", "")[:300],
                    published=pub,
                    image_url=image_url,
                ))
        except Exception as e:
            logger.warning("Failed to fetch RSS %s: %s", feed_url, e)
    return articles


def _fetch_newsapi() -> list[Article]:
    """Fetch from NewsAPI if key is available."""
    if not NEWS_API_KEY:
        return []
    articles = []
    for category in ["business", "technology", "science"]:
        try:
            resp = requests.get(
                "https://newsapi.org/v2/top-headlines",
                params={"category": category, "language": "en", "pageSize": 10, "apiKey": NEWS_API_KEY},
                timeout=15,
            )
            if resp.ok:
                for item in resp.json().get("articles", []):
                    articles.append(Article(
                        title=item.get("title", ""),
                        url=item.get("url", ""),
                        source=item.get("source", {}).get("name", "NewsAPI"),
                        summary=item.get("description", "")[:300],
                        published=item.get("publishedAt", ""),
                    ))
        except Exception as e:
            logger.warning("NewsAPI fetch failed for %s: %s", category, e)
    return articles


def _deduplicate(articles: list[Article]) -> list[Article]:
    """Remove near-duplicate articles by title similarity."""
    seen = []
    unique = []
    for article in articles:
        title_lower = article.title.lower().strip()
        is_dup = False
        for seen_title in seen:
            if SequenceMatcher(None, title_lower, seen_title).ratio() > 0.7:
                is_dup = True
                break
        if not is_dup:
            seen.append(title_lower)
            unique.append(article)
    return unique[:MAX_ARTICLES_BEFORE_DEDUP]


def _recent_stories(today: str) -> list[dict]:
    """World-news items from the last few editions, newest first.

    Each carries the edition date and any thread it was already part of, so a
    new item that follows one of them can continue the same thread.
    """
    stories = []
    try:
        for ed in mongo_store.recent_editions_before(today, limit=3):
            for a in ed.get("sections", {}).get("world_news", {}).get("articles", []):
                if a.get("headline"):
                    stories.append({
                        "headline": a["headline"],
                        "date": ed.get("date"),
                        "thread": a.get("thread"),
                    })
    except Exception as e:
        logger.warning("Could not load recent editions for threading: %s", e)
    return stories


def _recent_stories_prompt(stories: list[dict]) -> str:
    if not stories:
        return ""
    listing = "\n".join(f"P{i + 1} ({s['date']}): {s['headline']}" for i, s in enumerate(stories))
    return f"""

STORIES FROM RECENT EDITIONS:
{listing}

Do not pick a story that merely repeats one of these. But if there is a genuine
NEW development in one of them (a decision, a reversal, new numbers, a deal
closing), it is worth picking: set "follows" to that story's id (e.g. "P3") and
"thread" to a 2-5 word label for the ongoing story (e.g. "OpenAI-Microsoft talks").
The summary must say what is new today. Otherwise set both to null."""


def _feedback_prompt(feedback: list[dict]) -> str:
    liked = [f for f in feedback if f.get("vote") == 1][:15]
    disliked = [f for f in feedback if f.get("vote") == -1][:15]
    opened = [f for f in feedback if f.get("opened") and f.get("headline")][:20]
    if not liked and not disliked and not opened:
        return ""
    parts = ["\n\nREADER FEEDBACK from recent editions (learn their taste; do not re-pick these exact stories):"]
    if liked:
        parts.append("They found these valuable:\n" + "\n".join(f"+ [{f.get('theme', '')}] {f['headline']}" for f in liked))
    if disliked:
        parts.append("They did NOT want these:\n" + "\n".join(f"- [{f.get('theme', '')}] {f['headline']}" for f in disliked))
    if opened:
        parts.append("They clicked through to read these (a real interest signal, weaker than a like):\n" + "\n".join(f"* [{f.get('theme', '')}] {f['headline']}" for f in opened))
    parts.append("Prefer the kinds of stories, angles and depth they liked; avoid the kinds they disliked.")
    return "\n".join(parts)


def _attach_thread(item: dict, stories: list[dict], today: str) -> None:
    """Turn the model's "follows" pointer into a thread badge with a day count."""
    ref = str(item.pop("follows", "") or "").strip().upper().lstrip("P")
    label = item.pop("thread", None)
    if not ref.isdigit() or not (1 <= int(ref) <= len(stories)):
        return
    prev = stories[int(ref) - 1]
    prev_thread = prev.get("thread") or {}
    since = prev_thread.get("since") or prev.get("date")
    name = prev_thread.get("name") or label or prev["headline"][:60]
    try:
        day = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(since, "%Y-%m-%d")).days + 1
    except (TypeError, ValueError):
        return
    item["thread"] = {"name": name, "since": since, "day": day}


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(text or ""))).strip()


def _raw_bucket(topic: str, quota: int, articles: list[Article]) -> list[dict]:
    """Uncurated fallback: the freshest headline from each source in turn.

    Used when the LLM is down, so the paper still publishes real news instead
    of going stale (the Nov 2026 credit outage left the site frozen for weeks).
    """
    by_source: dict[str, list[Article]] = {}
    for a in articles:
        by_source.setdefault(a.source, []).append(a)
    picked: list[Article] = []
    queues = list(by_source.values())
    while len(picked) < quota and any(queues):
        for q in queues:
            if q and len(picked) < quota:
                picked.append(q.pop(0))
    return [
        {
            "headline": a.title,
            "summary": _strip_html(a.summary)[:240],
            "source": a.source,
            "url": a.url,
            "theme": topic,
            "raw": True,
        }
        for a in picked
    ]


def _curate_bucket(topic: str, quota: int, articles: list[Article], context_prompt: str) -> list[dict]:
    """Run one LLM call for a single topic bucket."""
    articles_text = "\n\n".join(
        f"Title: {a.title}\nSource: {a.source}\nURL: {a.url}\nSummary: {a.summary}"
        for a in articles
    )

    system_prompt = f"""You are a newspaper editor curating the "{topic}" column of a daily briefing.
From the articles below, select exactly {quota} items that best belong under "{topic}". Prefer consequential, specific stories over routine coverage.

For each item provide:
- headline (concise, newspaper-style)
- summary (2 sentences max; the second sentence should say why it matters)
- source (original publication name)
- url (original article link)
- follows (id of a recent story this develops, or null)
- thread (short label for that ongoing story, or null)
{context_prompt}

Return ONLY a valid JSON array of objects with keys: headline, summary, source, url, follows, thread."""

    response = summarize(system_prompt, articles_text)

    text = response.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        text = text[start:end + 1]

    items = json.loads(text)
    for item in items:
        item["theme"] = topic
    return items[:quota]


def fetch() -> dict:
    """Fetch and curate world news, with guaranteed slots per topic bucket."""
    today = datetime.now(EDITION_TZ).strftime("%Y-%m-%d")
    stories = _recent_stories(today)
    try:
        feedback = mongo_store.get_recent_feedback()
    except Exception as e:
        logger.warning("Could not load reader feedback: %s", e)
        feedback = []
    context_prompt = _recent_stories_prompt(stories) + _feedback_prompt(feedback)
    newsapi_articles = _fetch_newsapi()
    llm_error: str | None = None
    api_down: str | None = None

    curated: list[dict] = []
    image_map: dict[str, str] = {}
    failed_buckets: list[str] = []

    for i, (topic, cfg) in enumerate(NEWS_BUCKETS.items()):
        try:
            articles = _fetch_rss(cfg["feeds"])
            if i == 0:
                articles += newsapi_articles  # NewsAPI is general-interest
            deduped = _deduplicate(articles)
            logger.info("%s: %d articles after dedup", topic, len(deduped))
            if not deduped:
                logger.warning("%s: no articles available, skipping bucket", topic)
                failed_buckets.append(topic)
                continue

            image_map.update({a.url: a.image_url for a in deduped if a.image_url})
            try:
                if api_down:
                    raise RuntimeError(api_down)  # don't hammer a dead API per bucket
                picked = _curate_bucket(topic, cfg["quota"], deduped, context_prompt)
                for item in picked:
                    _attach_thread(item, stories, today)
            except Exception as e:
                # LLM down or returned junk: publish raw headlines rather than
                # nothing, and flag the edition so the reader knows why.
                logger.error("Curation failed for %s, using raw headlines: %s", topic, e)
                llm_error = llm_error or str(e)
                if getattr(e, "status_code", None) is not None:
                    api_down = str(e)  # billing/auth/etc: every later call fails too
                picked = _raw_bucket(topic, cfg["quota"], deduped)
            curated.extend(picked)
        except Exception as e:
            # One bad bucket shouldn't cost the whole section.
            logger.error("Bucket %s failed: %s", topic, e)
            failed_buckets.append(topic)

    if not curated:
        raise RuntimeError(f"All news buckets failed: {', '.join(failed_buckets)}")

    # Drop cross-bucket repeats (a story can surface in both Top Stories and
    # Geopolitics); first bucket to claim it wins.
    seen: list[str] = []
    unique = []
    for item in curated:
        h = item.get("headline", "").lower().strip()
        if any(SequenceMatcher(None, h, s).ratio() > 0.7 for s in seen):
            continue
        seen.append(h)
        item["image_url"] = image_map.get(item.get("url", ""))
        unique.append(item)

    logger.info(
        "Curated %d items across %d/%d buckets",
        len(unique), len(NEWS_BUCKETS) - len(failed_buckets), len(NEWS_BUCKETS),
    )
    return {
        "article_count": len(unique),
        "articles": unique,
        "failed_buckets": failed_buckets,
        "fallback": bool(llm_error),
        "llm_error": llm_error,
    }
