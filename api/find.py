from http.server import BaseHTTPRequestHandler
import hmac
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _finder  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        pw = os.getenv("APP_PASSWORD")
        if pw and not hmac.compare_digest(self.headers.get("X-App-Password", ""), pw):
            return self._send(401, {"error": "Wrong password"})
        if not os.getenv("GOOGLE_PLACES_KEY"):
            return self._send(500, {"error": "GOOGLE_PLACES_KEY is not set in Vercel environment variables"})

        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._send(400, {"error": "Bad request"})

        brand = str(body.get("brand", "")).strip()
        address = str(body.get("address", "")).strip()
        if not brand or not address or len(brand) > 200 or len(address) > 400:
            return self._send(400, {"error": "Brand and address are required"})

        try:
            rows, warnings = _finder.run(brand, address)
        except Exception:
            return self._send(502, {"error": "Lookup failed unexpectedly. Please try again."})
        return self._send(200, {"rows": rows, "warnings": warnings})
