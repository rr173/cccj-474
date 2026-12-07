"""HTTP backend (stdlib only). All mutating endpoints return persisted
receipts; conflicts return 409 with a machine-readable detail object."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from . import core, repairs, scheduler, stock, transfer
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
              b.get("est_minutes", 30), b.get("traceable", False))})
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
          lambda c, b, lid: stock.report_dispatch(c, b, int(lid)))
    route("POST", r"/reports/(?P<rid>\d+)/correction",
          lambda c, b, rid: core.correct_report(
              c, int(rid), b["crew"], b["start"], b["end"]))
    # ------------------------------------------------ repair work orders
    route("POST", r"/repairs", lambda c, b: repairs.create_repair(c, b))
    route("POST", r"/repairs/(?P<oid>\d+)/prep",
          lambda c, b, oid: repairs.confirm_prep(c, int(oid), b))
    route("GET", r"/repairs",
          lambda c, b: repairs.list_repairs(c, b.get("status")))
    route("GET", r"/repairs/(?P<oid>\d+)",
          lambda c, b, oid: repairs.repair_detail(c, int(oid)))
    # ------------------------------------------------ pigment stock / traceability
    route("POST", r"/stock/inbound", lambda c, b: stock.inbound(c, b))
    route("POST", r"/stock/mix", lambda c, b: stock.mix(c, b))
    route("POST", r"/stock/issue", lambda c, b: stock.issue(c, b))
    route("POST", r"/stock/return", lambda c, b: stock.return_container(c, b))
    route("POST", r"/trace/vouchers", lambda c, b: stock.draw_voucher(c, b))
    route("POST", r"/trace/vouchers/(?P<vid>\d+)/return",
          lambda c, b, vid: stock.return_voucher(c, int(vid), b))
    route("POST", r"/recalls", lambda c, b: stock.start_recall(c, b))
    route("POST", r"/recalls/(?P<rid>\d+)/lift",
          lambda c, b, rid: stock.lift_recall(c, int(rid), b))
    route("GET", r"/stock/containers",
          lambda c, b: stock.list_containers(
              c, b.get("holder"),
              None if b.get("quarantined") is None else b["quarantined"] in (1, "1", True),
              b.get("disposition")))
    route("GET", r"/stock/containers/(?P<code>[^/]+)",
          lambda c, b, code: stock.get_container(c, code))
    route("GET", r"/trace/vouchers",
          lambda c, b: stock.list_vouchers(c, b.get("status"), b.get("crew")))
    route("GET", r"/recalls",
          lambda c, b: stock.list_recalls(
              c, None if b.get("active") is None else b["active"] in (1, "1", True)))
    route("GET", r"/recalls/(?P<rid>\d+)",
          lambda c, b, rid: stock.recall_detail(c, int(rid)))
    route("GET", r"/reinspection", lambda c, b: stock.reinspection_list(c))
    route("GET", r"/stock/ledger", lambda c, b: stock.ledger(c))
    route("GET", r"/stock/reconcile", lambda c, b: stock.reconcile(c))
    # ------------------------------------------------ cross-site transfer
    route("POST", r"/site/config", lambda c, b: transfer.configure_site(c, b))
    route("GET", r"/site", lambda c, b: transfer.get_site(c))
    # sender side
    route("POST", r"/transfers", lambda c, b: transfer.create_transfer(c, b))
    route("GET", r"/transfers",
          lambda c, b: transfer.list_transfers(c, b.get("status")))
    route("GET", r"/transfers/(?P<no>[^/]+)/manifest",
          lambda c, b, no: transfer.export_manifest(c, no))
    route("POST", r"/transfers/import-result",
          lambda c, b: transfer.import_result(c, b))
    route("POST", r"/transfers/returns",
          lambda c, b: transfer.register_return(c, b))
    route("GET", r"/transfers/(?P<no>[^/]+)",
          lambda c, b, no: transfer._sender_detail(c, no))
    # receiver side
    route("POST", r"/transfers/intake",
          lambda c, b: transfer.intake_manifest(c, b))
    route("GET", r"/transfer-inbox",
          lambda c, b: transfer.list_inbox(c, b.get("status")))
    route("GET", r"/transfer-inbox/(?P<no>[^/]+)",
          lambda c, b, no: transfer._receipt_detail(c, no))
    route("GET", r"/transfer-inbox/(?P<no>[^/]+)/result",
          lambda c, b, no: transfer.export_result(c, no))
    # identity / audit
    route("GET", r"/bottles/(?P<guid>[^/]+)",
          lambda c, b, guid: transfer.bottle_lookup(c, guid))
    route("GET", r"/transfer-files",
          lambda c, b: transfer.list_files(c, b.get("transfer_no")))
    route("GET", r"/transfer-files/(?P<fid>\d+)",
          lambda c, b, fid: transfer.get_file(c, int(fid)))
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
            path, _, query = self.path.partition("?")
            params = {k: v[-1] for k, v in parse_qs(query).items()}
            for m, rx, fn in ROUTES:
                if m != method:
                    continue
                match = rx.fullmatch(path)
                if not match:
                    continue
                try:
                    body = self._body() if method == "POST" else params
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
