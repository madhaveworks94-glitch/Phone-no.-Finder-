import json


def read_json(h, limit=300_000):
    length = int(h.headers.get("Content-Length") or 0)
    if length > limit:
        raise ValueError("too large")
    return json.loads(h.rfile.read(length) or b"{}")


def send_json(h, code, obj):
    data = json.dumps(obj).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)
