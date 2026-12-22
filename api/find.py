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
        if not cfg["google"] and not cfg["anthropic"]:
            return send_json(self, 400, {"error": "Add your API keys first (the ⚙ API keys box). A Google or Anthropic key is needed."})

        brand = str(body.get("brand", "")).strip()
        address = str(body.get("address", "")).strip()
        if not brand or not address or len(brand) > 200 or len(address) > 500:
            return send_json(self, 400, {"error": "Brand and address are required"})

        try:
            rows, warnings = _finder.run(brand, address, cfg)
        except Exception:
            return send_json(self, 502, {"error": "Lookup failed unexpectedly. Please try again."})
        return send_json(self, 200, {"rows": rows, "warnings": warnings})
