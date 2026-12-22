from http.server import BaseHTTPRequestHandler
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _finder  # noqa: E402
from _common import read_json, send_json  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            body = read_json(self)
        except Exception:
            return send_json(self, 400, {"error": "Bad request"})
        cfg = _finder.make_cfg(body.get("keys"))
        rows = body.get("rows")
        if not isinstance(rows, list) or not rows:
            return send_json(self, 400, {"error": "No rows"})
        rows = [r for r in rows[:8] if isinstance(r, list)]
        result = _finder.detect_columns(rows, cfg)
        if not result:
            return send_json(self, 200, {"ok": False})
        return send_json(self, 200, {"ok": True, **result})
