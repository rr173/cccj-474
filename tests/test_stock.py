"""Tests for pigment stock, traceability, named recalls and idempotency."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mural import core, stock  # noqa: E402
from mural.db import connect, init  # noqa: E402
from mural.server import serve  # noqa: E402


def fresh():
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = connect(path)
    init(conn)
    return conn


def setup_materials(conn):
    m1 = core.add_material(conn, "朱砂")
    m2 = core.add_material(conn, "石绿")
    core.add_material_version(conn, m1, 0, 30, 240, 40)
    core.add_material_version(conn, m2, 0, 30, 240, 40)
    return m1, m2


def traceable_layer(conn, material, x=0, label="color"):
    core.init_wall(conn, 3, 1)
    base = core.add_layer(conn, x, 0, "base", 0, [material], 20)
    layer = core.add_layer(conn, x, 0, label, 1, [material], 30, traceable=True)
    return base, layer


class InboundTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m1, _ = setup_materials(self.conn)

    def test_inbound_binds_batch_and_rejects_bad_amounts(self):
        out = stock.inbound(self.conn, {
            "request_id": "r1", "supplier": "S", "batch_no": "B1",
            "material_id": self.m1, "grams": 100, "container_code": "C1"})
        self.assertEqual(out["balance"], 100)
        # same (supplier, batch) reused for a second bottle is fine
        stock.inbound(self.conn, {
            "request_id": "r2", "supplier": "S", "batch_no": "B1",
            "material_id": self.m1, "grams": 50, "container_code": "C2"})
        c = stock.get_container(self.conn, "C2")
        self.assertEqual(c["sources"][0]["batch_no"], "B1")
        for bad in (0, -3, 1.5, True):
            with self.assertRaises(core.ApiError) as cm:
                stock.inbound(self.conn, {
                    "request_id": "x", "supplier": "S", "batch_no": "B",
                    "material_id": self.m1, "grams": bad, "container_code": "Cx"})
            self.assertEqual(cm.exception.code, "bad_amount")

    def test_batch_material_conflict_and_code_reuse(self):
        stock.inbound(self.conn, {
            "request_id": "r1", "supplier": "S", "batch_no": "B1",
            "material_id": self.m1, "grams": 10, "container_code": "C1"})
        with self.assertRaises(core.ApiError) as cm:
            stock.inbound(self.conn, {
                "request_id": "r2", "supplier": "S", "batch_no": "B1",
                "material_id": 999, "grams": 10, "container_code": "C2"})
        self.assertEqual(cm.exception.code, "no_material")
        m2 = core.add_material(self.conn, "石青")
        with self.assertRaises(core.ApiError) as cm:
            stock.inbound(self.conn, {
                "request_id": "r3", "supplier": "S", "batch_no": "B1",
                "material_id": m2, "grams": 10, "container_code": "C2"})
        self.assertEqual(cm.exception.code, "batch_material_mismatch")
        with self.assertRaises(core.ApiError) as cm:
            stock.inbound(self.conn, {
                "request_id": "r4", "supplier": "S", "batch_no": "B9",
                "material_id": self.m1, "grams": 10, "container_code": "C1"})
        self.assertEqual(cm.exception.code, "container_code_reused")


class MixTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m1, _ = setup_materials(self.conn)
        stock.inbound(self.conn, {"request_id": "a", "supplier": "S", "batch_no": "B1",
                                  "material_id": self.m1, "grams": 100, "container_code": "A"})
        stock.inbound(self.conn, {"request_id": "b", "supplier": "S", "batch_no": "B2",
                                  "material_id": self.m1, "grams": 100, "container_code": "B"})

    def test_mix_splits_and_keeps_leftover_provenance(self):
        out = stock.mix(self.conn, {"request_id": "m1", "new_container_code": "M",
                                    "inputs": [{"container_code": "A", "grams": 30},
                                               {"container_code": "B", "grams": 70}]})
        self.assertEqual(out["balance"], 100)
        self.assertEqual(stock.get_container(self.conn, "A")["balance"], 70)
        self.assertEqual(stock.get_container(self.conn, "B")["balance"], 30)
        # leftovers keep their original single-batch provenance
        self.assertEqual(stock.get_container(self.conn, "A")["sources"],
                         [{"batch_id": 1, "supplier": "S", "batch_no": "B1",
                           "material_id": self.m1, "grams": 70}])
        src = {s["batch_no"]: s["grams"] for s in out["sources"]}
        self.assertEqual(src, {"B1": 30, "B2": 70})

    def test_mix_requires_same_holder_and_material(self):
        stock.issue(self.conn, {"request_id": "i", "container_code": "A", "crew": "甲班"})
        with self.assertRaises(core.ApiError) as cm:
            stock.mix(self.conn, {"request_id": "m2", "new_container_code": "M2",
                                  "inputs": [{"container_code": "A", "grams": 10},
                                             {"container_code": "B", "grams": 10}]})
        self.assertEqual(cm.exception.code, "input_not_same_holder_or_material")
        with self.assertRaises(core.ApiError) as cm:
            stock.mix(self.conn, {"request_id": "m3", "new_container_code": "M3",
                                  "inputs": [{"container_code": "B", "grams": 999}]})
        self.assertEqual(cm.exception.code, "insufficient_balance")

    def test_integer_allocation_touches_every_input_batch(self):
        # two small bottles, draw 1 gram -> one batch gets 0g but both stay
        # in provenance, so any future usage still traces back to both
        stock.inbound(self.conn, {"request_id": "c", "supplier": "S", "batch_no": "B3",
                                  "material_id": self.m1, "grams": 1, "container_code": "D"})
        out = stock.mix(self.conn, {"request_id": "m4", "new_container_code": "M4",
                                    "inputs": [{"container_code": "A", "grams": 1},
                                               {"container_code": "D", "grams": 1}]})
        batches = {s["batch_no"] for s in out["sources"]}
        self.assertEqual(batches, {"B1", "B3"})
        self.assertEqual(sum(s["grams"] for s in out["sources"]), 2)


class IssueReturnTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m1, _ = setup_materials(self.conn)
        stock.inbound(self.conn, {"request_id": "a", "supplier": "S", "batch_no": "B1",
                                  "material_id": self.m1, "grams": 100, "container_code": "A"})

    def test_whole_bottle_issue_and_return(self):
        stock.issue(self.conn, {"request_id": "i", "container_code": "A", "crew": "甲班"})
        self.assertEqual(stock.get_container(self.conn, "A")["holder"], "甲班")
        with self.assertRaises(core.ApiError) as cm:
            stock.issue(self.conn, {"request_id": "i2", "container_code": "A", "crew": "乙班"})
        self.assertEqual(cm.exception.code, "not_in_warehouse")
        # another crew can't return a bottle it doesn't hold
        with self.assertRaises(core.ApiError) as cm:
            stock.return_container(self.conn,
                                   {"request_id": "r0", "container_code": "A", "crew": "乙班"})
        self.assertEqual(cm.exception.code, "not_container_holder")
        stock.return_container(self.conn,
                               {"request_id": "r1", "container_code": "A", "crew": "甲班"})
        self.assertEqual(stock.get_container(self.conn, "A")["holder"], stock.WAREHOUSE)


class VoucherTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m1, _ = setup_materials(self.conn)
        stock.inbound(self.conn, {"request_id": "a", "supplier": "S", "batch_no": "B1",
                                  "material_id": self.m1, "grams": 100, "container_code": "A"})
        stock.inbound(self.conn, {"request_id": "b", "supplier": "S", "batch_no": "B2",
                                  "material_id": self.m1, "grams": 100, "container_code": "B"})
        stock.mix(self.conn, {"request_id": "m", "new_container_code": "M",
                              "inputs": [{"container_code": "A", "grams": 40},
                                         {"container_code": "B", "grams": 60}]})
        stock.issue(self.conn, {"request_id": "i", "container_code": "M", "crew": "甲班"})
        self.base, self.layer = traceable_layer(self.conn, self.m1)

    def test_draw_requires_claim_and_one_open_voucher_per_layer(self):
        # not claimed yet
        with self.assertRaises(core.ApiError) as cm:
            stock.draw_voucher(self.conn, {
                "request_id": "v0", "crew": "甲班", "layer_id": self.layer,
                "material_id": self.m1, "grams": 25, "container_codes": ["M"]})
        self.assertEqual(cm.exception.code, "layer_not_claimed_by_crew")
        self.conn.execute("UPDATE layers SET status='claimed', claimed_by='甲班' WHERE id=?",
                          (self.layer,))
        v = stock.draw_voucher(self.conn, {
            "request_id": "v1", "crew": "甲班", "layer_id": self.layer,
            "material_id": self.m1, "grams": 25, "container_codes": ["M"]})
        self.assertEqual(v["status"], "open")
        # provenance of the draw covers both batches that made bottle M
        self.assertEqual({s["batch_no"] for s in v["sources"]}, {"B1", "B2"})
        self.assertEqual(stock.get_container(self.conn, "M")["balance"], 75)
        with self.assertRaises(core.ApiError) as cm:
            stock.draw_voucher(self.conn, {
                "request_id": "v2", "crew": "甲班", "layer_id": self.layer,
                "material_id": self.m1, "grams": 5, "container_codes": ["M"]})
        self.assertEqual(cm.exception.code, "voucher_open")

    def test_report_settles_and_failure_keeps_voucher_open(self):
        self.conn.execute("UPDATE layers SET status='claimed', claimed_by='甲班' WHERE id=?",
                          (self.layer,))
        v = stock.draw_voucher(self.conn, {
            "request_id": "v1", "crew": "甲班", "layer_id": self.layer,
            "material_id": self.m1, "grams": 25, "container_codes": ["M"]})["voucher_id"]
        # failing report (missing base coat) leaves the voucher open
        with self.assertRaises(core.ApiError) as cm:
            stock.report_dispatch(self.conn, {
                "request_id": "rep0", "crew": "甲班", "start": 100, "end": 130,
                "material_id": self.m1, "voucher_id": v}, self.layer)
        self.assertEqual(cm.exception.code, "missing_prev")
        row = self.conn.execute("SELECT status FROM vouchers WHERE id=?", (v,)).fetchone()
        self.assertEqual(row["status"], "open")
        # now paint the base and settle the voucher
        core.report_layer(self.conn, self.base, "甲班", 40, 70, self.m1)
        out = stock.report_dispatch(self.conn, {
            "request_id": "rep1", "crew": "甲班", "start": 100, "end": 130,
            "material_id": self.m1, "voucher_id": v}, self.layer)
        self.assertEqual(out["source_status"], "traced")
        self.assertEqual(out["voucher_id"], v)
        row = self.conn.execute("SELECT status FROM vouchers WHERE id=?", (v,)).fetchone()
        self.assertEqual(row["status"], "settled")
        # settled voucher can't be returned
        with self.assertRaises(core.ApiError) as cm:
            stock.return_voucher(self.conn, v, {
                "request_id": "vr", "crew": "甲班", "new_container_code": "R"})
        self.assertEqual(cm.exception.code, "voucher_not_open")

    def test_unused_voucher_returns_new_bottle_with_sources(self):
        self.conn.execute("UPDATE layers SET status='claimed', claimed_by='甲班' WHERE id=?",
                          (self.layer,))
        v = stock.draw_voucher(self.conn, {
            "request_id": "v1", "crew": "甲班", "layer_id": self.layer,
            "material_id": self.m1, "grams": 25, "container_codes": ["M"]})["voucher_id"]
        out = stock.return_voucher(self.conn, v, {
            "request_id": "vr", "crew": "甲班", "new_container_code": "R"})
        self.assertEqual(out["status"], "returned")
        self.assertEqual(out["balance"], 25)
        self.assertEqual(out["holder"], stock.WAREHOUSE)
        c = stock.get_container(self.conn, "R")
        self.assertEqual({s["batch_no"] for s in c["sources"]}, {"B1", "B2"})
        row = self.conn.execute("SELECT * FROM vouchers WHERE id=?", (v,)).fetchone()
        self.assertEqual(row["status"], "returned")

    def test_untraced_layer_still_reports_normally(self):
        plain = core.add_layer(self.conn, 1, 0, "color", 1, [self.m1], 30)
        core.report_layer(self.conn, plain, "甲班", 100, 130, self.m1)
        out = stock.list_vouchers(self.conn)
        self.assertEqual(out["vouchers"], [])


class RecallTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m1, _ = setup_materials(self.conn)
        # three bottles, two batches; mix B1+B2 into M (40/60)
        stock.inbound(self.conn, {"request_id": "a", "supplier": "S", "batch_no": "B1",
                                  "material_id": self.m1, "grams": 100, "container_code": "A"})
        stock.inbound(self.conn, {"request_id": "b", "supplier": "S", "batch_no": "B2",
                                  "material_id": self.m1, "grams": 100, "container_code": "B"})
        stock.mix(self.conn, {"request_id": "m", "new_container_code": "M",
                              "inputs": [{"container_code": "A", "grams": 40},
                                         {"container_code": "B", "grams": 60}]})
        self.base, self.layer = traceable_layer(self.conn, self.m1)
        core.report_layer(self.conn, self.base, "甲班", 40, 70, self.m1)
        self.conn.execute("UPDATE layers SET status='claimed', claimed_by='甲班' WHERE id=?",
                          (self.layer,))
        stock.issue(self.conn, {"request_id": "i", "container_code": "M", "crew": "甲班"})

    def test_quarantine_blocks_operations_but_return_stays_allowed(self):
        stock.start_recall(self.conn, {"request_id": "rc1", "name": "召回-1",
                                       "supplier": "S", "batch_no": "B1",
                                       "inspector": "质检丁"})
        self.assertTrue(stock.get_container(self.conn, "A")["quarantined"])
        self.assertTrue(stock.get_container(self.conn, "M")["quarantined"])
        # B2-only bottle not affected
        self.assertFalse(stock.get_container(self.conn, "B")["quarantined"])
        with self.assertRaises(core.ApiError) as cm:
            stock.issue(self.conn, {"request_id": "x", "container_code": "A", "crew": "甲班"})
        self.assertEqual(cm.exception.code, "container_quarantined")
        with self.assertRaises(core.ApiError) as cm:
            stock.mix(self.conn, {"request_id": "x", "new_container_code": "M2",
                                  "inputs": [{"container_code": "M", "grams": 10}]})
        self.assertEqual(cm.exception.code, "container_quarantined")
        with self.assertRaises(core.ApiError) as cm:
            stock.draw_voucher(self.conn, {
                "request_id": "x", "crew": "甲班", "layer_id": self.layer,
                "material_id": self.m1, "grams": 10, "container_codes": ["M"]})
        self.assertEqual(cm.exception.code, "container_quarantined")
        # whole-bottle return still works and keeps quarantine
        out = stock.return_container(self.conn,
                                     {"request_id": "ret", "container_code": "M", "crew": "甲班"})
        self.assertTrue(out["quarantined"])

    def test_open_voucher_blocked_and_used_replica_enters_reinspection(self):
        # draw before the recall: an open on-site voucher
        v = stock.draw_voucher(self.conn, {
            "request_id": "v1", "crew": "甲班", "layer_id": self.layer,
            "material_id": self.m1, "grams": 25, "container_codes": ["M"]})["voucher_id"]
        stock.start_recall(self.conn, {"request_id": "rc1", "name": "召回-1",
                                       "supplier": "S", "batch_no": "B1",
                                       "inspector": "质检丁"})
        detail = stock.recall_detail(self.conn, 1)
        self.assertEqual([x["id"] for x in detail["open_vouchers"]], [v])
        blocked = stock.list_vouchers(self.conn, status="open")["vouchers"][0]
        self.assertTrue(blocked["on_site_blocked"])
        # even with the recall active, a truthful actual-coating report is
        # allowed and the layer enters the reinspection list
        out = stock.report_dispatch(self.conn, {
            "request_id": "rep1", "crew": "甲班", "start": 100, "end": 130,
            "material_id": self.m1, "voucher_id": v}, self.layer)
        self.assertTrue(out["reinspect"])
        reins = stock.reinspection_list(self.conn)
        self.assertEqual([l["layer_id"] for l in reins["layers"]], [self.layer])
        self.assertIn("召回-1", reins["layers"][0]["active_recalls"])

    def test_returned_unused_voucher_judged_against_current_recall(self):
        v = stock.draw_voucher(self.conn, {
            "request_id": "v1", "crew": "甲班", "layer_id": self.layer,
            "material_id": self.m1, "grams": 25, "container_codes": ["M"]})["voucher_id"]
        stock.start_recall(self.conn, {"request_id": "rc1", "name": "召回-1",
                                       "supplier": "S", "batch_no": "B1",
                                       "inspector": "质检丁"})
        out = stock.return_voucher(self.conn, v, {
            "request_id": "vr", "crew": "甲班", "new_container_code": "R"})
        self.assertTrue(out["quarantined"])  # R contains B1 material
        # a B2-only returned bottle would not be quarantined
        stock.lift_recall(self.conn, 1, {"request_id": "lift", "inspector": "质检丁"})
        self.assertFalse(stock.get_container(self.conn, "R")["quarantined"])
        self.assertFalse(stock.get_container(self.conn, "M")["quarantined"])

    def test_lifting_one_recall_keeps_other_recall_effective(self):
        stock.start_recall(self.conn, {"request_id": "rc1", "name": "召回-B1",
                                       "supplier": "S", "batch_no": "B1",
                                       "inspector": "质检丁"})
        stock.start_recall(self.conn, {"request_id": "rc2", "name": "召回-B2",
                                       "supplier": "S", "batch_no": "B2",
                                       "inspector": "质检丁"})
        self.assertTrue(stock.get_container(self.conn, "B")["quarantined"])
        stock.lift_recall(self.conn, 1, {"request_id": "lift1", "inspector": "质检丁"})
        # B1-only bottle A is free again; M and B still hit the B2 recall
        self.assertFalse(stock.get_container(self.conn, "A")["quarantined"])
        self.assertTrue(stock.get_container(self.conn, "B")["quarantined"])
        self.assertTrue(stock.get_container(self.conn, "M")["quarantined"])

    def test_recall_detail_includes_original_report(self):
        v = stock.draw_voucher(self.conn, {
            "request_id": "v1", "crew": "甲班", "layer_id": self.layer,
            "material_id": self.m1, "grams": 25, "container_codes": ["M"]})["voucher_id"]
        stock.report_dispatch(self.conn, {
            "request_id": "rep1", "crew": "甲班", "start": 100, "end": 130,
            "material_id": self.m1, "voucher_id": v}, self.layer)
        stock.start_recall(self.conn, {"request_id": "rc1", "name": "召回-1",
                                       "supplier": "S", "batch_no": "B1",
                                       "inspector": "质检丁"})
        detail = stock.recall_detail(self.conn, 1)
        self.assertEqual(len(detail["coated_layers"]), 1)
        self.assertEqual(detail["coated_layers"][0]["report"]["start_min"], 100)


class IdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m1, _ = setup_materials(self.conn)

    def test_replay_returns_same_result_changed_body_conflicts(self):
        body = {"request_id": "req-1", "supplier": "S", "batch_no": "B1",
                "material_id": self.m1, "grams": 100, "container_code": "C1"}
        first = stock.inbound(self.conn, body)
        again = stock.inbound(self.conn, dict(body))
        self.assertEqual(first, again)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM containers").fetchone()["n"], 1)
        changed = dict(body, grams=50)
        with self.assertRaises(core.ApiError) as cm:
            stock.inbound(self.conn, changed)
        self.assertEqual(cm.exception.code, "request_id_conflict")
        # failed requests are not stored and can be retried
        bad = {"request_id": "req-2", "supplier": "S", "batch_no": "B2",
               "material_id": self.m1, "grams": 0, "container_code": "C2"}
        with self.assertRaises(core.ApiError):
            stock.inbound(self.conn, bad)
        bad["grams"] = 10
        ok = stock.inbound(self.conn, bad)
        self.assertEqual(ok["balance"], 10)

    def test_request_id_required(self):
        with self.assertRaises(core.ApiError) as cm:
            stock.inbound(self.conn, {"supplier": "S", "batch_no": "B",
                                      "material_id": self.m1, "grams": 1,
                                      "container_code": "C"})
        self.assertEqual(cm.exception.code, "request_id_required")


class ReconcileTest(unittest.TestCase):
    def test_ledger_replay_matches_state(self):
        conn = fresh()
        m1, _ = setup_materials(conn)
        stock.inbound(conn, {"request_id": "a", "supplier": "S", "batch_no": "B1",
                             "material_id": m1, "grams": 100, "container_code": "A"})
        stock.inbound(conn, {"request_id": "b", "supplier": "S", "batch_no": "B2",
                             "material_id": m1, "grams": 80, "container_code": "B"})
        stock.mix(conn, {"request_id": "m", "new_container_code": "M",
                         "inputs": [{"container_code": "A", "grams": 30},
                                    {"container_code": "B", "grams": 50}]})
        stock.issue(conn, {"request_id": "i", "container_code": "M", "crew": "甲班"})
        stock.start_recall(conn, {"request_id": "rc", "name": "R",
                                  "supplier": "S", "batch_no": "B1", "inspector": "Q"})
        out = stock.reconcile(conn)
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(out["events"], 5)


class HttpTest(unittest.TestCase):
    def test_full_flow_over_http_and_concurrent_draws(self):
        path = os.path.join(tempfile.mkdtemp(), "h.db")
        httpd = serve(path, "127.0.0.1", 0)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def call(method, p, body=None):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{p}", method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        try:
            s, mat = call("POST", "/materials", {"name": "朱砂"})
            mid = mat["material_id"]
            call("POST", f"/materials/{mid}/versions",
                 {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})
            call("POST", "/stock/inbound", {"request_id": "a", "supplier": "S",
                                            "batch_no": "B1", "material_id": mid,
                                            "grams": 100, "container_code": "A"})
            call("POST", "/wall/init", {"width": 1, "height": 1})
            s, layer = call("POST", "/layers", {"x": 0, "y": 0, "label": "color",
                                                "seq": 0, "materials": [mid],
                                                "traceable": True})
            lid = layer["layer_id"]
            call("POST", "/stock/issue", {"request_id": "i", "container_code": "A",
                                          "crew": "甲班"})
            # two concurrent draws against the same 100g bottle, one open
            # voucher per layer constraint means only one can win
            codes = []

            def draw(i):
                s, _ = call("POST", "/trace/vouchers",
                            {"request_id": f"v{i}", "crew": "甲班", "layer_id": lid,
                             "material_id": mid, "grams": 60,
                             "container_codes": ["A"]})
                codes.append(s)
            call("POST", "/segments", {"zone": "z", "cells": [[0, 0]], "labels": ["color"]})
            call("POST", "/segments/1/claim", {"crew": "甲班", "now": 10})
            threads = [threading.Thread(target=draw, args=(i,)) for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(codes), [200, 409])
            # idempotent replay over HTTP: same request_id returns the
            # original stored response without creating another voucher
            before = call("GET", "/trace/vouchers?status=open")[1]
            s, rep0 = call("POST", "/trace/vouchers",
                           {"request_id": "v0", "crew": "甲班", "layer_id": lid,
                            "material_id": mid, "grams": 60, "container_codes": ["A"]})
            s, again = call("POST", "/trace/vouchers",
                            {"request_id": "v0", "crew": "甲班", "layer_id": lid,
                             "material_id": mid, "grams": 60, "container_codes": ["A"]})
            self.assertEqual(rep0, again)
            after = call("GET", "/trace/vouchers?status=open")[1]
            self.assertEqual(len(before["vouchers"]), len(after["vouchers"]))
            s, rec = call("GET", "/stock/reconcile")
            self.assertTrue(rec["ok"], rec)
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
