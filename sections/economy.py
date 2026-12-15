"""Economy: what the Fed did, where yields and the curve sit, and the macro news.

The numbers come straight from FRED (keyless CSV endpoint), not from the LLM,
so "did the Fed move?" and "is the curve inverted?" are computed, never
guessed. The LLM only writes the plain-English read and picks the stories.
If the LLM is down the data panel still publishes.
"""
import csv
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests

from config import ECONOMY_FEEDS, ECONOMY_STORY_COUNT, EDITION_TZ
from sections.world_news import _deduplicate, _fetch_rss, _raw_bucket
from services.llm_client import summarize

logger = logging.getLogger(__name__)

FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}&cosd={}"


_ALL_SERIES = ["DFEDTARU", "DFEDTARL", "DGS3MO", "DGS2", "DGS10", "T10Y2Y", "CPIAUCSL", "PCEPILFE", "UNRATE", "PAYEMS"]
_cache: dict[str, list[tuple[date, float]] | Exception] = {}


def _prefetch() -> None:
    """FRED takes ~8s per request, so pull every series at once."""
    def get(sid):
        try:
            return sid, _download(sid)
        except Exception as e:
            return sid, e
    with ThreadPoolExecutor(max_workers=len(_ALL_SERIES)) as pool:
        _cache.update(dict(pool.map(get, _ALL_SERIES)))


def _series(series_id: str, years: int = 3) -> list[tuple[date, float]]:
    """Cached rows for a series (always 4 years; callers only look at the tail)."""
    hit = _cache.get(series_id)
    if hit is None:
        hit = _cache[series_id] = _download(series_id)
    if isinstance(hit, Exception):
        raise hit
    return hit


def _download(series_id: str) -> list[tuple[date, float]]:
    start = (date.today() - timedelta(days=365 * 4)).isoformat()
    resp = requests.get(FRED_CSV.format(series_id, start), timeout=45)
    resp.raise_for_status()
    rows = []
    for row in csv.reader(io.StringIO(resp.text)):
        if len(row) != 2 or row[0] == "observation_date" or row[1] in ("", "."):
            continue
        rows.append((date.fromisoformat(row[0]), float(row[1])))
    if not rows:
        raise ValueError(f"FRED returned no data for {series_id}")
    return rows


def _value_on_or_before(rows: list[tuple[date, float]], when: date) -> float | None:
    prior = [v for d, v in rows if d <= when]
    return prior[-1] if prior else None


def _bp(new: float | None, old: float | None) -> int | None:
    return None if new is None or old is None else round((new - old) * 100)


def _fed() -> dict:
    upper = _series("DFEDTARU", years=4)
    lower = _series("DFEDTARL", years=4)
    cur_u, cur_l = upper[-1][1], lower[-1][1]
    # Walk back to the last date the upper bound changed.
    last_change, change_bp = None, 0
    for (d, v), (_, prev) in zip(reversed(upper), reversed(upper[:-1])):
        if v != prev:
            last_change, change_bp = d, round((v - prev) * 100)
            break
    today = datetime.now(EDITION_TZ).date()
    days_since = (today - last_change).days if last_change else None
    # A daily paper should still lead with a move for the week after it.
    recent = days_since is not None and days_since <= 7
    if last_change is None:
        status = "unchanged"
    elif recent:
        status = "cut" if change_bp < 0 else "hiked"
    else:
        status = "held"
    return {
        "range": f"{cur_l:.2f}–{cur_u:.2f}%",
        "status": status,  # cut / hiked = moved in the last 7 days
        "last_move": (
            f"{'Cut' if change_bp < 0 else 'Raised'} by {abs(change_bp)}bp on "
            f"{last_change:%b %-d, %Y} ({days_since} days ago); unchanged since"
        ) if last_change else "No change in 4 years",
        "last_change": last_change.isoformat() if last_change else None,
        "last_change_label": last_change.strftime("%b %-d, %Y") if last_change else None,
        "last_change_bp": change_bp,
    }


def _rates() -> list[dict]:
    out = []
    for sid, name in [("DGS3MO", "3M T-bill"), ("DGS2", "2Y Treasury"), ("DGS10", "10Y Treasury")]:
        rows = _series(sid, years=1)
        last_d, last_v = rows[-1]
        out.append({
            "name": name,
            "value": last_v,
            "as_of": last_d.isoformat(),
            "chg_1w_bp": _bp(last_v, _value_on_or_before(rows, last_d - timedelta(days=7))),
            "chg_1m_bp": _bp(last_v, _value_on_or_before(rows, last_d - timedelta(days=30))),
        })
    return out


def _curve(rates: list[dict]) -> dict:
    rows = _series("T10Y2Y", years=3)
    last_d, spread = rows[-1]
    by = {r["name"]: r["value"] for r in rates}
    spread_3m = round(by["10Y Treasury"] - by["3M T-bill"], 2)
    # When did 2s10s last flip sign? That's the headline people care about.
    flipped_on = None
    for (d, v), (_, prev) in zip(reversed(rows), reversed(rows[:-1])):
        if (v < 0) != (prev < 0):
            flipped_on = d
            break
    if spread < 0:
        shape = "inverted"
    elif spread < 0.25:
        shape = "flat"
    else:
        shape = "normal (upward-sloping)"
    return {
        "spread_2s10s": spread,
        "spread_3m10y": spread_3m,
        "shape": shape,
        "chg_1m_bp": _bp(spread, _value_on_or_before(rows, last_d - timedelta(days=30))),
        "last_flip": flipped_on.strftime("%b %Y") if flipped_on else None,
        "as_of": last_d.isoformat(),
    }


def _yoy(series_id: str) -> tuple[float, str]:
    rows = _series(series_id, years=2)
    last_d, last_v = rows[-1]
    year_ago = _value_on_or_before(rows, last_d.replace(year=last_d.year - 1))
    return round((last_v / year_ago - 1) * 100, 1), last_d.strftime("%b %Y")


def _macro() -> list[dict]:
    out = []
    cpi, cpi_m = _yoy("CPIAUCSL")
    out.append({"name": "CPI inflation", "value": f"{cpi}%", "note": f"YoY, {cpi_m}"})
    pce, pce_m = _yoy("PCEPILFE")
    out.append({"name": "Core PCE", "value": f"{pce}%", "note": f"YoY, {pce_m} (Fed's target: 2%)"})
    un = _series("UNRATE", years=1)
    out.append({
        "name": "Unemployment",
        "value": f"{un[-1][1]}%",
        "note": f"{un[-1][0]:%b %Y}, {'+' if un[-1][1] >= un[-2][1] else ''}{round(un[-1][1] - un[-2][1], 1)} pt m/m",
    })
    jobs = _series("PAYEMS", years=1)
    added = round(jobs[-1][1] - jobs[-2][1])
    out.append({"name": "Payrolls", "value": f"{'+' if added >= 0 else ''}{added}k", "note": f"jobs added, {jobs[-1][0]:%b %Y}"})
    return out


def _collect_data() -> dict:
    _cache.clear()
    _prefetch()
    data: dict = {}
    for key, fn in [("fed", _fed), ("rates", _rates), ("macro", _macro)]:
        try:
            data[key] = fn()
        except Exception as e:
            logger.warning("Economy data %s failed: %s", key, e)
    if data.get("rates"):
        try:
            data["curve"] = _curve(data["rates"])
        except Exception as e:
            logger.warning("Economy data curve failed: %s", e)
    return data


def _write_up(data: dict, articles: list) -> dict:
    articles_text = "\n\n".join(
        f"Title: {a.title}\nSource: {a.source}\nURL: {a.url}\nSummary: {a.summary}" for a in articles
    )
    system_prompt = f"""You are the economics editor of a daily briefing for a tech founder based in India
who follows US and Indian markets. You get hard data (authoritative, use it as-is) and today's
economics headlines.

Write:
1. "brief": 3-4 plain-English sentences on what is happening in the economy right now. Lead with
   the Fed: did it move or hold, and what markets expect next. Then what the yield curve says
   (inverted/flat/normal, steepening or flattening), then inflation/jobs. Mention RBI/India only
   if there is real news about it. Use the numbers from the data; never invent figures.
2. "stories": exactly {ECONOMY_STORY_COUNT} of the most consequential economics stories from the headlines
   (central banks, rates, inflation, jobs, growth, trade, fiscal policy; US first, then India and
   the rest of the world). Each: headline, summary (2 sentences; second says why it matters),
   source, url.

DATA:
{json.dumps(data, indent=1, default=str)}

Return ONLY a JSON object: {{"brief": "...", "stories": [{{"headline", "summary", "source", "url"}}]}}"""
    text = summarize(system_prompt, articles_text).strip()
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def fetch() -> dict:
    data = _collect_data()
    articles = _deduplicate(_fetch_rss(ECONOMY_FEEDS))
    logger.info("Economy: %d articles after dedup, data keys: %s", len(articles), list(data))

    brief, stories, llm_error = None, [], None
    if articles or data:
        try:
            out = _write_up(data, articles)
            brief = out.get("brief")
            stories = out.get("stories", [])[:ECONOMY_STORY_COUNT]
        except Exception as e:
            logger.error("Economy write-up failed, publishing data and raw headlines: %s", e)
            llm_error = str(e)
            stories = _raw_bucket("Economy", ECONOMY_STORY_COUNT, articles)
    for s in stories:
        s["theme"] = "Economy"

    if not data and not stories:
        raise RuntimeError("No economic data or stories available")
    return {**data, "brief": brief, "stories": stories, "fallback": bool(llm_error), "llm_error": llm_error}
