"""Front-page briefing: the day's top 5 across every section, plus a quiz.

Runs after the sections, over what they produced, so it costs one LLM call
and never adds new sources. The paper has ~60 items; this is the finish line
for a busy morning, and the quiz is a small reason to actually read it.
"""

import json
import logging
import re

from services.llm_client import summarize

logger = logging.getLogger(__name__)

SECTION_LABELS = {
    "world_news": "World News",
    "economy": "Economy",
    "funding_rounds": "Funding",
    "yc_batch": "YC",
    "india_startups": "India",
    "twitter": "Timeline",
    "product_hunt": "Products",
    "ai_research": "Research",
}
_TITLE_KEYS = ("headline", "title", "name", "company")
_TEXT_KEYS = ("summary", "why_it_matters", "description", "tagline", "one_liner", "why", "details")


def _collect(node, out: list, section: str, seen: set):
    """Every linked item in a section's output, whatever its shape."""
    if isinstance(node, list):
        for x in node:
            _collect(x, out, section, seen)
    elif isinstance(node, dict):
        url = node.get("url")
        title = next((node[k] for k in _TITLE_KEYS if isinstance(node.get(k), str) and node[k].strip()), None)
        if isinstance(url, str) and url.startswith("http") and title and url not in seen:
            seen.add(url)
            text = next((node[k] for k in _TEXT_KEYS if isinstance(node.get(k), str) and node[k].strip()), "")
            out.append({"section": section, "title": title.strip(), "text": text.strip()[:300], "url": url})
        for v in node.values():
            if isinstance(v, (list, dict)):
                _collect(v, out, section, seen)


def collect_items(sections: dict) -> list[dict]:
    items, seen = [], set()
    for name in SECTION_LABELS:
        s = sections.get(name) or {}
        if s.get("status") == "success":
            _collect(s, items, name, seen)
    return items


SYSTEM_PROMPT = """You edit the front page of a one-reader morning newspaper. The reader is a tech founder who follows AI, startups, markets and the economy, and lives in India.

You get every item in today's edition, each with an id like S12. Return JSON only:
{
  "one_liner": "Today in one sentence: a sharp, slightly witty line capturing the day's main theme (max 25 words)",
  "top": [
    {"id": "S12", "why": "One line, max 20 words, on why this matters to the reader. Concrete, no hype."}
  ],
  "quiz": [
    {"id": "S3", "q": "A question answerable from that item", "options": ["A", "B", "C", "D"], "answer": 0, "explain": "One sentence with the answer's context"}
  ],
  "number": {"id": "S7", "value": "4.88%", "label": "Short caption (max 12 words) saying what the number is and why it's striking"},
  "explainer": {
    "id": "S5",
    "title": "A plain, curious headline, like a question the reader would ask",
    "paragraphs": ["3 or 4 short paragraphs, ~250 words total"],
    "takeaway": "One sentence: what to remember or watch next",
    "disagreement": "One or two sentences giving the strongest opposing or skeptical view"
  }
}

Rules:
- "top": exactly 5 items, most important first. Mix sections: at most 3 from World News; include the economy or markets if something moved.
- "quiz": exactly 3 questions, each about a different item, and at least one NOT among the top 5, so reading further pays off. Questions test a specific fact (a number, a company, a country, a decision), never opinion. 4 short options, one clearly right. Vary the position of the right answer.
- "number": the single most striking figure in today's items (money raised, a rate, a percentage, a count). It must appear in that item.
- "explainer": pick the ONE item (business, economy, markets or tech strategy preferred) most worth understanding deeply, and explain it the way Finshots does: start from the news, then the mechanism (how it works, who gains, who loses, why now), in friendly plain English with no jargon left unexplained. You may add widely known background context, but no new facts about the event itself.
- Use only facts present in the items. Never invent."""


def build(sections: dict, markets: list | None = None) -> dict:
    items = collect_items(sections)
    if len(items) < 6:
        raise ValueError(f"only {len(items)} items, too few for a briefing")

    lines = []
    for i, it in enumerate(items, 1):
        lines.append(f"S{i} [{SECTION_LABELS[it['section']]}] {it['title']}\n   {it['text']}")
    market_line = ""
    if markets:
        market_line = "Markets: " + ", ".join(
            f"{m['name']} {'+' if m['change_pct'] >= 0 else ''}{m['change_pct']}%" for m in markets
        ) + "\n\n"
    text = summarize(SYSTEM_PROMPT, market_line + "\n".join(lines), max_tokens=5000).strip()
    data = json.loads(text[text.find("{"): text.rfind("}") + 1])

    def item(ref: str):
        try:
            n = int(str(ref).lstrip("Ss"))
            return items[n - 1] if n >= 1 else None
        except (ValueError, IndexError):
            return None

    top = []
    for t in data.get("top") or []:
        it = item(t.get("id"))
        if it and all(x["url"] != it["url"] for x in top):
            top.append({**it, "label": SECTION_LABELS[it["section"]], "why": str(t.get("why", "")).strip()})
    quiz = []
    for q in data.get("quiz") or []:
        it = item(q.get("id"))
        opts = [str(o) for o in (q.get("options") or [])]
        ans = q.get("answer")
        if it and q.get("q") and len(opts) >= 2 and isinstance(ans, int) and 0 <= ans < len(opts):
            quiz.append({"q": q["q"], "options": opts, "answer": ans,
                         "explain": str(q.get("explain", "")), "url": it["url"], "title": it["title"]})

    number = None
    nd = data.get("number") or {}
    if item(nd.get("id")) and nd.get("value"):
        it = item(nd["id"])
        number = {"value": str(nd["value"])[:24], "label": str(nd.get("label", "")), "url": it["url"]}
    explainer = None
    ex = data.get("explainer") or {}
    paras = [str(p).strip() for p in (ex.get("paragraphs") or []) if str(p).strip()]
    if item(ex.get("id")) and ex.get("title") and paras:
        it = item(ex["id"])
        explainer = {"title": str(ex["title"]), "paragraphs": paras[:5], "takeaway": str(ex.get("takeaway", "")),
                     "disagreement": str(ex.get("disagreement", "")), "url": it["url"],
                     "source_title": it["title"], "label": SECTION_LABELS[it["section"]]}

    if not top:
        raise ValueError("briefing came back empty")
    logger.info("Briefing: %d top items, %d quiz questions", len(top), len(quiz))
    one_liner = re.sub(r"^\s*today(?:\s+in\s+one\s+sentence)?\s*[:\-–—]\s*", "", str(data.get("one_liner", "")), flags=re.I).strip()
    return {"one_liner": one_liner, "top": top[:5], "quiz": quiz[:3],
            "number": number, "explainer": explainer}
