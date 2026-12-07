"""HTTP backend (stdlib only). All mutating endpoints return persisted
receipts; conflicts return 409 with a machine-readable detail object."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import core, scheduler
from .db import connect, init


class App:
    def __init__(self, db_path):
        self.conn = connect(db_path)
        init(self.conn)
        self.lock = threading.RLock()


def _routes():
    R = []

    def route(method, pattern, fn):
        R.append((method, re.compile(pattern), fn))

    route("POST", r"/materials",
          lambda c, b: {"material_id": core.add_material(c, b["name"])})
    route("POST", r"/materials/(?P<mid>\d+)/versions",
          lambda c, b, mid: {"ok": core.add_material_version(
              c, int(mid), b["valid_from"], b["min_recoat"], b["max_recoat"], b["band_window"])})
    route("POST", r"/shifts",
          lambda c, b: {"shift_id": core.add_shift(c, b["name"])})
    route("POST", r"/shifts/(?P<sid>\d+)/versions",
          lambda c, b, sid: {"ok": core.add_shift_version(
              c, int(sid), b["valid_from"], b["start_min"], b["end_min"])})
    route("POST", r"/wall/init",
          lambda c, b: {"ok": core.init_wall(c, b["width"], b["height"])})
    route("POST", r"/layers",
          lambda c, b: {"layer_id": core.add_layer(
              c, b["x"], b["y"], b["label"], b["seq"], b["materials"],
              b.get("est_minutes", 30))})
    route("POST", r"/bands",
          lambda c, b: {"band_id": core.add_band(
              c, b["name"], b["color"], b["layer_label"], b["cells"])})
    route("POST", r"/band-links",
          lambda c, b: {"link_id": core.add_band_link(
              c, b["band_a"], b["band_b"], b["cell_a"], b["cell_b"], b["window_override"])})
    route("POST", r"/segments",
          lambda c, b: core.create_segment(c, b["zone"], b["cells"], b["labels"]))
    route("POST", r"/segments/(?P<sid>\d+)/claim",
          lambda c, b, sid: core.claim_segment(c, int(sid), b["crew"], b["now"]))
    route("POST", r"/layers/(?P<lid>\d+)/report",
          lambda c, b, lid: core.report_layer(
              c, int(lid), b["crew"], b["start"], b["end"], b["material_id"]))
    route("POST", r"/reports/(?P<rid>\d+)/correction",
          lambda c, b, rid: core.correct_report(
              c, int(rid), b["crew"], b["start"], b["end"]))
    route("POST", r"/schedule",
          lambda c, b: scheduler.schedule(
              c, b["now"], b.get("deadline"), b.get("shift_ids", []),
              b["max_cells"], b.get("layer_minutes")))
    route("GET", r"/wall/state", lambda c, b: core.wall_state(c))
    route("GET", r"/receipts/(?P<rid>\d+)",
          lambda c, b, rid: core.get_receipt(c, int(rid)))
    return R


ROUTES = _routes()


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw or b"{}")

        def _send(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _dispatch(self, method):
            path = self.path.split("?")[0]
            for m, rx, fn in ROUTES:
                if m != method:
                    continue
                match = rx.fullmatch(path)
                if not match:
                    continue
                try:
                    body = self._body() if method == "POST" else {}
                    with app.lock:
                        out = fn(app.conn, body, **match.groupdict())
                    self._send(200, out)
                except core.ApiError as e:
                    self._send(e.status, {"error": e.code, "detail": e.detail})
                except (KeyError, ValueError, json.JSONDecodeError) as e:
                    self._send(400, {"error": "bad_request", "detail": str(e)})
                except Exception as e:  # pragma: no cover
                    self._send(500, {"error": "internal", "detail": str(e)})
                return
            self._send(404, {"error": "no_route"})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def serve(db_path, host="127.0.0.1", port=8080):
    app = App(db_path)
    return ThreadingHTTPServer((host, port), make_handler(app))
