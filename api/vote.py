"""POST /api/vote — store a thumbs up/down on a story (Vercel Python function).

The next morning's curation reads these (mongo_store.get_recent_feedback) and
tells the editor prompt what the reader liked and didn't.

Body: {"url", "vote": 1 | -1 | 0, "headline", "theme", "section", "date"}
vote 0 clears an earlier vote. {"url", "read": true, ...} instead records that
the reader clicked through: the quiet signal that matters most, since most
stories never get a vote.
"""
import json
import os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

from pymongo import MongoClient

_client = None
MAX_BODY = 4096


def _feedback():
    global _client
    if _client is None:
        _client = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=5000)
    return _client["news_aggregator"]["feedback"]


def _clip(value, n: int) -> str:
    return str(value or "")[:n]


class handler(BaseHTTPRequestHandler):
    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                return self._reply(413, {"error": "bad body size"})
            data = json.loads(self.rfile.read(length))
            url = _clip(data.get("url"), 1000)
            vote = data.get("vote")
            is_read = data.get("read") is True
            if not url.startswith(("http://", "https://")) or (not is_read and vote not in (1, -1, 0)):
                return self._reply(400, {"error": "need url and vote in 1, -1, 0, or read: true"})

            now = datetime.now(timezone.utc)
            meta = {
                "url": url,
                "headline": _clip(data.get("headline"), 300),
                "theme": _clip(data.get("theme"), 60),
                "section": _clip(data.get("section"), 40),
                "edition_date": _clip(data.get("date"), 10),
            }
            coll = _feedback()
            if is_read:
                coll.update_one({"url": url}, {"$set": {**meta, "opened_at": now}}, upsert=True)
            elif vote == 0:
                coll.update_one({"url": url}, {"$unset": {"vote": "", "voted_at": ""}})
            else:
                coll.update_one({"url": url}, {"$set": {**meta, "vote": vote, "voted_at": now}}, upsert=True)
            return self._reply(200, {"ok": True})
        except (ValueError, json.JSONDecodeError):
            return self._reply(400, {"error": "invalid json"})
        except Exception as e:  # never leak internals, but say something went wrong
            print("vote failed:", repr(e))
            return self._reply(500, {"error": "could not save vote"})

    def do_GET(self):
        self._reply(405, {"error": "POST only"})
