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
        results = _finder.check_keys(cfg)
        if not results:
            return send_json(self, 400, {"error": "No keys entered"})
        return send_json(self, 200, {"results": results})
