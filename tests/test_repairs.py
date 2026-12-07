"""Tests for repair work orders: stripping, substrate prep, bottom-up
re-coating, ordinary-work blocking, historical corrections and idempotency."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mural import core, repairs, scheduler, stock  # noqa: E402
from mural.db import connect, init  # noqa: E402
from mural.server import serve  # noqa: E402


def fresh():
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = connect(path)
    init(conn)
    return conn


def build_wall(conn, width=2, height=1, trace_color=False):
    """Three planned layers per cell (base, color, glaze), all actually done."""
    m = core.add_material(conn, "朱砂")
    core.add_material_version(conn, m, 0, 30, 240, 40)
    core.init_wall(conn, width, height)
    ids = {}
    for x in range(width):
        ids[("base", x)] = core.add_layer(conn, x, 0, "base", 0, [m], 20)
        ids[("color", x)] = core.add_layer(
            conn, x, 0, "color", 1, [m], 30, traceable=trace_color)
        ids[("glaze", x)] = core.add_layer(conn, x, 0, "glaze", 2, [m], 20)
    reports = {}
    for x in range(width):
        r = core.report_layer(conn, ids[("base", x)], "甲班", 480, 500, m)
        reports[("base", x)] = r["report_id"]
        if trace_color:
            # traceable original coats need issued stock and a settled voucher
            stock.inbound(conn, {
                "request_id": f"in-{x}", "supplier": "S", "batch_no": f"B{x}",
                "material_id": m, "grams": 100, "container_code": f"A{x}"})
            stock.issue(conn, {"request_id": f"is-{x}",
                               "container_code": f"A{x}", "crew": "甲班"})
            conn.execute(
                "UPDATE layers SET status='claimed', claimed_by='甲班'"
                " WHERE id=?", (ids[("color", x)],))
            v = stock.draw_voucher(conn, {
                "request_id": f"v-{x}", "crew": "甲班",
                "layer_id": ids[("color", x)], "material_id": m,
                "grams": 10, "container_codes": [f"A{x}"]})["voucher_id"]
            r = stock.report_dispatch(conn, {
                "request_id": f"cr-{x}", "crew": "甲班", "start": 530, "end": 560,
                "material_id": m, "voucher_id": v}, ids[("color", x)])
        else:
            r = core.report_layer(conn, ids[("color", x)], "甲班", 530, 560, m)
        reports[("color", x)] = r["report_id"]
        r = core.report_layer(conn, ids[("glaze", x)], "甲班", 590, 610, m)
        reports[("glaze", x)] = r["report_id"]
    return m, ids, reports


class RepairAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m, self.ids, self.reports = build_wall(self.conn)

    def _body(self, **over):
        body = {
            "request_id": "rep-1", "crew": "乙班", "strip_min": 700,
            "targets": [{
                "x": 0, "y": 0,
                "lowest_layer_id": self.ids[("color", 0)],
                "top_report_id": self.reports[("glaze", 0)]}]}
        body.update(over)
        return body

    def test_full_acceptance_strips_keeps_lower_and_lists_todo(self):
        out = repairs.create_repair(self.conn, self._body())
        rid = out["repair_id"]
        self.assertEqual(len(out["cells"]), 1)
        cell = out["cells"][0]
        self.assertEqual(cell["stripped_layer_ids"],
                         [self.ids[("color", 0)], self.ids[("glaze", 0)]])
        # lower intact coat stays on the wall
        base = self.conn.execute(
            "SELECT * FROM layers WHERE id=?", (self.ids[("base", 0)],)).fetchone()
        self.assertEqual(base["status"], "done")
        self.assertEqual(base["actual_end"], 500)
        # stripped layers return to a paintable repair state
        for key in (("color", 0), ("glaze", 0)):
            row = self.conn.execute(
                "SELECT * FROM layers WHERE id=?", (self.ids[key],)).fetchone()
            self.assertEqual(row["status"], "repair")
            self.assertIsNone(row["actual_end"])
            self.assertIsNone(row["report_id"])
        # original reports remain queryable as stripped history
        old = self.conn.execute(
            "SELECT * FROM reports WHERE id=?",
            (self.reports[("color", 0)],)).fetchone()
        self.assertEqual(old["on_wall"], 0)
        self.assertEqual(old["end_min"], 560)
        self.assertEqual(old["repair_id"], rid)
        detail = repairs.repair_detail(self.conn, rid)
        self.assertEqual(len(detail["cells"][0]["coats"]), 2)
        state = core.wall_state(self.conn)
        self.assertEqual({r["id"] for r in state["stripped_reports"]},
                         {self.reports[("color", 0)], self.reports[("glaze", 0)]})

    def test_whole_order_rejected_and_collects_every_conflict(self):
        # cell 0: top report mismatch; cell 1: strip minute before coat finish
        body = {
            "request_id": "rep-bad", "crew": "乙班", "strip_min": 600,
            "targets": [
                {"x": 0, "y": 0,
                 "lowest_layer_id": self.ids[("color", 0)],
                 "top_report_id": self.reports[("color", 0)]},
                {"x": 1, "y": 0,
                 "lowest_layer_id": self.ids[("glaze", 1)],
                 "top_report_id": self.reports[("glaze", 1)]}]}
        try:
            repairs.create_repair(self.conn, body)
            self.fail("expected rejection")
        except core.ApiError as e:
            self.assertEqual(e.code, "repair_rejected")
            reasons = {c["x"]: c["reason"] for c in e.detail["conflicts"]}
            self.assertEqual(reasons[0], "top_report_not_current_surface")
            self.assertEqual(reasons[1], "strip_before_coat_finish")
        # nothing changed: no repair row exists
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM repairs").fetchone()["n"], 0)

    def test_lowest_not_on_wall_and_unknown_report_rejected(self):
        with self.assertRaises(core.ApiError) as cm:
            repairs.create_repair(self.conn, self._body(
                request_id="r1",
                targets=[{"x": 0, "y": 0, "lowest_layer_id": self.ids[("base", 0)],
                          "top_report_id": 99999}]))
        self.assertEqual(cm.exception.code, "repair_rejected")
        self.assertEqual(cm.exception.detail["conflicts"][0]["reason"], "no_top_report")

    def test_blocked_by_open_claim_voucher_and_other_repair(self):
        # open ordinary claim on cell 1
        core.create_segment(self.conn, "西段", [[1, 0]], ["glaze"])
        self.conn.execute(
            "UPDATE layers SET status='claimed', claimed_by='丙班'"
            " WHERE id=?", (self.ids[("glaze", 1)],))
        with self.assertRaises(core.ApiError) as cm:
            repairs.create_repair(self.conn, self._body(request_id="r1", targets=[
                {"x": 1, "y": 0, "lowest_layer_id": self.ids[("glaze", 1)],
                 "top_report_id": self.reports[("glaze", 1)]}]))
        self.assertEqual(cm.exception.detail["conflicts"][0]["reason"],
                         "unfinished_claim")
        self.conn.execute(
            "UPDATE layers SET status='planned', claimed_by=NULL"
            " WHERE id=?", (self.ids[("glaze", 1)],))
        # a second repair on the same cell conflicts while the first is open
        repairs.create_repair(self.conn, self._body())
        with self.assertRaises(core.ApiError) as cm:
            repairs.create_repair(self.conn, self._body(request_id="rep-2"))
        self.assertEqual(cm.exception.detail["conflicts"][0]["reason"],
                         "open_repair_order")


class RepairFlowTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m, self.ids, self.reports = build_wall(self.conn, width=3)
        core.add_band(self.conn, "红带", "red", "color",
                      [[0, 0], [1, 0], [2, 0]])
        # strip color+glaze on cells 0 and 1 in one order, keep base on wall
        self.rid = repairs.create_repair(self.conn, {
            "request_id": "rep-1", "crew": "乙班", "strip_min": 700,
            "targets": [
                {"x": 0, "y": 0, "lowest_layer_id": self.ids[("color", 0)],
                 "top_report_id": self.reports[("glaze", 0)]},
                {"x": 1, "y": 0, "lowest_layer_id": self.ids[("color", 1)],
                 "top_report_id": self.reports[("glaze", 1)]}]})["repair_id"]

    def test_prep_must_follow_strip_and_be_once(self):
        with self.assertRaises(core.ApiError) as cm:
            repairs.confirm_prep(self.conn, self.rid,
                                 {"request_id": "p0", "crew": "乙班",
                                  "x": 0, "y": 0, "prep_min": 699})
        self.assertEqual(cm.exception.code, "prep_before_strip")
        with self.assertRaises(core.ApiError) as cm:
            repairs.confirm_prep(self.conn, self.rid,
                                 {"request_id": "p0", "crew": "丙班",
                                  "x": 0, "y": 0, "prep_min": 720})
        self.assertEqual(cm.exception.code, "not_repair_crew")
        repairs.confirm_prep(self.conn, self.rid,
                             {"request_id": "p0", "crew": "乙班",
                              "x": 0, "y": 0, "prep_min": 720})
        with self.assertRaises(core.ApiError) as cm:
            repairs.confirm_prep(self.conn, self.rid,
                                 {"request_id": "p1", "crew": "乙班",
                                  "x": 0, "y": 0, "prep_min": 730})
        self.assertEqual(cm.exception.code, "prep_already_confirmed")

    def test_recoat_requires_prep_and_bottom_up(self):
        repairs.confirm_prep(self.conn, self.rid,
                             {"request_id": "p0", "crew": "乙班",
                              "x": 0, "y": 0, "prep_min": 720})
        # glaze before color -> ordering violation
        with self.assertRaises(core.ApiError) as cm:
            stock.report_dispatch(self.conn, {
                "request_id": "g0", "crew": "乙班", "start": 760, "end": 780,
                "material_id": self.m}, self.ids[("glaze", 0)])
        self.assertEqual(cm.exception.code, "repair_order_broken")
        # first re-coat uses prep_min 720 as the recoat base: gap 15 < 30
        with self.assertRaises(core.ApiError) as cm:
            stock.report_dispatch(self.conn, {
                "request_id": "c0", "crew": "乙班", "start": 735, "end": 765,
                "material_id": self.m}, self.ids[("color", 0)])
        self.assertEqual(cm.exception.code, "recoat_window")
        self.assertEqual(cm.exception.detail["recoat_base_min"], 720)
        # gap 40 -> ok
        stock.report_dispatch(self.conn, {
            "request_id": "c0", "crew": "乙班", "start": 760, "end": 790,
            "material_id": self.m}, self.ids[("color", 0)])
        # next coat uses the just-redone lower coat end 790 as base
        with self.assertRaises(core.ApiError) as cm:
            stock.report_dispatch(self.conn, {
                "request_id": "g0", "crew": "乙班", "start": 800, "end": 820,
                "material_id": self.m}, self.ids[("glaze", 0)])
        self.assertEqual(cm.exception.detail["recoat_base_min"], 790)
        out = stock.report_dispatch(self.conn, {
            "request_id": "g0", "crew": "乙班", "start": 820, "end": 840,
            "material_id": self.m}, self.ids[("glaze", 0)])
        self.assertEqual(out["source_status"], "untraced")
        # order stays open: cell 1 not redone yet
        self.assertEqual(repairs.repair_detail(self.conn, self.rid)["status"], "open")

    def test_band_check_only_inside_repair_and_auto_close(self):
        # cell 2 keeps its original color coat (end 560); it is outside the
        # repair order and must never be compared against the re-coats
        for x in (0, 1):
            repairs.confirm_prep(self.conn, self.rid,
                                 {"request_id": f"p{x}", "crew": "乙班",
                                  "x": x, "y": 0, "prep_min": 720})
        stock.report_dispatch(self.conn, {
            "request_id": "c0", "crew": "乙班", "start": 760, "end": 800,
            "material_id": self.m}, self.ids[("color", 0)])
        # same-order neighbour within window 40; cell-2's old 560 coat is
        # ignored even though its diff (830 - 560 = 270) dwarfs the window
        stock.report_dispatch(self.conn, {
            "request_id": "c1", "crew": "乙班", "start": 800, "end": 830,
            "material_id": self.m}, self.ids[("color", 1)])
        # finish remaining glazes bottom-up; order auto-closes at the last coat
        stock.report_dispatch(self.conn, {
            "request_id": "g0", "crew": "乙班", "start": 860, "end": 880,
            "material_id": self.m}, self.ids[("glaze", 0)])
        last = stock.report_dispatch(self.conn, {
            "request_id": "g1", "crew": "乙班", "start": 890, "end": 910,
            "material_id": self.m}, self.ids[("glaze", 1)])
        self.assertTrue(last["repair_completed"])
        detail = repairs.repair_detail(self.conn, self.rid)
        self.assertEqual(detail["status"], "done")
        self.assertTrue(all(c["status"] == "redone" for c in detail["cells"]))
        # ordinary work resumes on the restored area
        state = core.wall_state(self.conn)
        self.assertTrue(all(l["status"] in ("done", "planned")
                            for l in state["layers"]))

    def test_inside_order_band_conflict_is_rejected(self):
        for x in (0, 1):
            repairs.confirm_prep(self.conn, self.rid,
                                 {"request_id": f"p{x}", "crew": "乙班",
                                  "x": x, "y": 0, "prep_min": 720})
        stock.report_dispatch(self.conn, {
            "request_id": "c0", "crew": "乙班", "start": 760, "end": 800,
            "material_id": self.m}, self.ids[("color", 0)])
        with self.assertRaises(core.ApiError) as cm:
            stock.report_dispatch(self.conn, {
                "request_id": "c1", "crew": "乙班", "start": 900, "end": 950,
                "material_id": self.m}, self.ids[("color", 1)])
        self.assertEqual(cm.exception.code, "band_window")

    def test_ordinary_claim_report_and_schedule_are_blocked(self):
        seg = core.create_segment(self.conn, "z", [[0, 0]], ["glaze"])["segment_id"]
        with self.assertRaises(core.ApiError) as cm:
            core.claim_segment(self.conn, seg, "丙班", 710)
        self.assertEqual(cm.exception.code, "cell_under_repair")
        # a planned layer in a repair cell can only be redone by the repair
        # crew through the repair flow, never overtaken by an ordinary report
        with self.assertRaises(core.ApiError) as cm:
            core.report_layer(self.conn, self.ids[("glaze", 0)],
                              "丙班", 760, 780, self.m)
        self.assertEqual(cm.exception.code, "not_repair_crew")
        with self.assertRaises(core.ApiError) as cm:
            stock.report_dispatch(self.conn, {
                "request_id": "x", "crew": "丙班", "start": 760, "end": 780,
                "material_id": self.m}, self.ids[("glaze", 0)])
        self.assertEqual(cm.exception.code, "not_repair_crew")
        res = scheduler.schedule(self.conn, 700, 2000, [], 2)
        blocked = {(b["x"], b["label"]) for b in res["blocked_by_repair"]}
        self.assertIn((0, "color"), blocked)
        self.assertIn((0, "glaze"), blocked)
        # untouched cell 2 is still schedulable
        self.assertNotIn((2, "color"), blocked)


class RepairCorrectionTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m, self.ids, self.reports = build_wall(self.conn)
        self.rid = repairs.create_repair(self.conn, {
            "request_id": "rep-1", "crew": "乙班", "strip_min": 700,
            "targets": [{"x": 0, "y": 0,
                         "lowest_layer_id": self.ids[("color", 0)],
                         "top_report_id": self.reports[("glaze", 0)]}]})["repair_id"]
        repairs.confirm_prep(self.conn, self.rid,
                             {"request_id": "p0", "crew": "乙班",
                              "x": 0, "y": 0, "prep_min": 720})
        self.new_report = stock.report_dispatch(self.conn, {
            "request_id": "c0", "crew": "乙班", "start": 760, "end": 790,
            "material_id": self.m}, self.ids[("color", 0)])["report_id"]

    def test_stripped_report_correction_changes_history_only(self):
        old_id = self.reports[("color", 0)]
        out = core.correct_report(self.conn, old_id, "甲班", 525, 555)
        self.assertFalse(out["on_wall"])
        hist = self.conn.execute("SELECT * FROM reports WHERE id=?",
                                 (old_id,)).fetchone()
        self.assertEqual(hist["start_min"], 525)
        self.assertEqual(hist["end_min"], 555)
        self.assertEqual(hist["on_wall"], 0)
        # current actual and repair progress untouched
        cur = self.conn.execute("SELECT * FROM layers WHERE id=?",
                                (self.ids[("color", 0)],)).fetchone()
        self.assertEqual(cur["report_id"], self.new_report)
        self.assertEqual(cur["actual_end"], 790)
        rl = self.conn.execute(
            "SELECT * FROM repair_layers WHERE original_report_id=?",
            (old_id,)).fetchone()
        self.assertEqual(rl["new_report_id"], self.new_report)
        # non-reporter still forbidden
        with self.assertRaises(core.ApiError) as cm:
            core.correct_report(self.conn, old_id, "外人", 525, 556)
        self.assertEqual(cm.exception.status, 403)

    def test_on_wall_report_correction_still_revalidates(self):
        base_id = self.reports[("base", 0)]
        out = core.correct_report(self.conn, base_id, "甲班", 470, 490)
        self.assertTrue(out["on_wall"])
        row = self.conn.execute("SELECT * FROM layers WHERE id=?",
                                (self.ids[("base", 0)],)).fetchone()
        self.assertEqual(row["actual_end"], 490)


class RepairTraceTest(unittest.TestCase):
    def test_traceable_recoat_draws_fresh_voucher_and_settles(self):
        conn = fresh()
        m, ids, reports = build_wall(conn, trace_color=True)
        stock.inbound(conn, {"request_id": "in", "supplier": "S", "batch_no": "B1",
                             "material_id": m, "grams": 100, "container_code": "A"})
        stock.issue(conn, {"request_id": "is", "container_code": "A", "crew": "乙班"})
        rid = repairs.create_repair(conn, {
            "request_id": "rep-1", "crew": "乙班", "strip_min": 700,
            "targets": [{"x": 0, "y": 0,
                         "lowest_layer_id": ids[("color", 0)],
                         "top_report_id": reports[("glaze", 0)]}]})["repair_id"]
        repairs.confirm_prep(conn, rid, {"request_id": "p", "crew": "乙班",
                                         "x": 0, "y": 0, "prep_min": 720})
        # fresh repair-only voucher against the same planned layer
        v = stock.draw_voucher(conn, {
            "request_id": "v1", "crew": "乙班", "layer_id": ids[("color", 0)],
            "material_id": m, "grams": 20, "container_codes": ["A"]})
        self.assertEqual(v["status"], "open")
        out = stock.report_dispatch(conn, {
            "request_id": "c0", "crew": "乙班", "start": 760, "end": 790,
            "material_id": m, "voucher_id": v["voucher_id"]}, ids[("color", 0)])
        self.assertEqual(out["source_status"], "traced")
        self.assertEqual(conn.execute(
            "SELECT status FROM vouchers WHERE id=?", (v["voucher_id"],)
        ).fetchone()["status"], "settled")
        # original consumed stock stays consumed; reconcile still balances
        self.assertTrue(stock.reconcile(conn)["ok"])


class RepairEdgeTest(unittest.TestCase):
    def test_label_target_strip_to_base_and_recoat_from_substrate(self):
        conn = fresh()
        m, ids, reports = build_wall(conn)
        # identify the lowest layer by label instead of id; strip everything
        rid = repairs.create_repair(conn, {
            "request_id": "rep-all", "crew": "乙班", "strip_min": 700,
            "targets": [{"x": 0, "y": 0, "lowest_layer_label": "base",
                         "top_report_id": reports[("glaze", 0)]}]})["repair_id"]
        detail = repairs.repair_detail(conn, rid)
        self.assertEqual([c["label"] for c in detail["cells"][0]["coats"]],
                         ["base", "color", "glaze"])
        # no on-wall coat remains on the cell
        self.assertIsNone(repairs._cell_on_wall_top(conn, 0, 0))
        repairs.confirm_prep(conn, rid, {"request_id": "p", "crew": "乙班",
                                         "x": 0, "y": 0, "prep_min": 720})
        # first re-coat (base) uses the substrate prep minute as its base
        out = stock.report_dispatch(conn, {
            "request_id": "b", "crew": "乙班", "start": 750, "end": 770,
            "material_id": m}, ids[("base", 0)])
        self.assertEqual(out["repair_id"], rid)
        # the rest follow bottom-up from the redone base
        stock.report_dispatch(conn, {
            "request_id": "c", "crew": "乙班", "start": 800, "end": 830,
            "material_id": m}, ids[("color", 0)])
        last = stock.report_dispatch(conn, {
            "request_id": "g", "crew": "乙班", "start": 860, "end": 880,
            "material_id": m}, ids[("glaze", 0)])
        self.assertTrue(last["repair_completed"])
        self.assertEqual(repairs.repair_detail(conn, rid)["status"], "done")

    def test_never_coated_planned_layer_above_strip_stays_planned(self):
        conn = fresh()
        m = core.add_material(conn, "石青")
        core.add_material_version(conn, m, 0, 30, 240, 40)
        core.init_wall(conn, 1, 1)
        base = core.add_layer(conn, 0, 0, "base", 0, [m])
        color = core.add_layer(conn, 0, 0, "color", 1, [m])
        glaze = core.add_layer(conn, 0, 0, "glaze", 2, [m])
        r = core.report_layer(conn, base, "甲班", 480, 500, m)["report_id"]
        # only the base exists on the wall; color/glaze were never coated
        rid = repairs.create_repair(conn, {
            "request_id": "rep", "crew": "乙班", "strip_min": 600,
            "targets": [{"x": 0, "y": 0, "lowest_layer_id": base,
                         "top_report_id": r}]})["repair_id"]
        statuses = {row["id"]: row["status"] for row in conn.execute(
            "SELECT id, status FROM layers").fetchall()}
        self.assertEqual(statuses[base], "repair")
        self.assertEqual(statuses[color], "planned")
        self.assertEqual(statuses[glaze], "planned")
        # blocked list covers both the stripped coat and the untouched planned
        # layers while the repair is open
        res = scheduler.schedule(conn, 600, 2000, [], 1)
        self.assertEqual({b["layer_id"] for b in res["blocked_by_repair"]},
                         {base, color, glaze})
        repairs.confirm_prep(conn, rid, {"request_id": "p", "crew": "乙班",
                                         "x": 0, "y": 0, "prep_min": 620})
        stock.report_dispatch(conn, {
            "request_id": "b", "crew": "乙班", "start": 650, "end": 670,
            "material_id": m}, base)
        # order completes: only one coat had to come back
        self.assertEqual(repairs.repair_detail(conn, rid)["status"], "done")
        self.assertEqual(conn.execute(
            "SELECT status FROM layers WHERE id=?", (color,)).fetchone()["status"],
                         "planned")


class RepairRecallTest(unittest.TestCase):
    def test_stripped_traced_actual_leaves_reinspection_but_keeps_history(self):
        conn = fresh()
        m, ids, reports = build_wall(conn, trace_color=True)
        # recall hits the original colour coat's batch B0
        stock.start_recall(conn, {"request_id": "rc", "name": "召回-B0",
                                  "supplier": "S", "batch_no": "B0",
                                  "inspector": "质检丁"})
        reins = stock.reinspection_list(conn)
        self.assertIn(ids[("color", 0)], [l["layer_id"] for l in reins["layers"]])
        rid = repairs.create_repair(conn, {
            "request_id": "rep-1", "crew": "乙班", "strip_min": 700,
            "targets": [{"x": 0, "y": 0,
                         "lowest_layer_id": ids[("color", 0)],
                         "top_report_id": reports[("glaze", 0)]}]})["repair_id"]
        # stripped actual no longer drives re-inspection of the current wall
        reins = stock.reinspection_list(conn)
        self.assertNotIn(ids[("color", 0)],
                         [l["layer_id"] for l in reins["layers"]])
        # but the recall detail still shows it as stripped history
        detail = stock.recall_detail(conn, 1)
        hit = [c for c in detail["coated_layers"]
               if c["layer_id"] == ids[("color", 0)]][0]
        self.assertFalse(hit["on_wall"])
        self.assertEqual(hit["stripped_by_repair_id"], rid)
        # fresh re-coat stock from a clean batch is not under recall
        stock.inbound(conn, {"request_id": "in2", "supplier": "S", "batch_no": "B9",
                             "material_id": m, "grams": 60, "container_code": "N"})
        stock.issue(conn, {"request_id": "is2", "container_code": "N", "crew": "乙班"})
        repairs.confirm_prep(conn, rid, {"request_id": "p", "crew": "乙班",
                                         "x": 0, "y": 0, "prep_min": 720})
        v = stock.draw_voucher(conn, {
            "request_id": "v2", "crew": "乙班", "layer_id": ids[("color", 0)],
            "material_id": m, "grams": 10, "container_codes": ["N"]})["voucher_id"]
        out = stock.report_dispatch(conn, {
            "request_id": "c", "crew": "乙班", "start": 760, "end": 790,
            "material_id": m, "voucher_id": v}, ids[("color", 0)])
        self.assertFalse(out["reinspect"])
        self.assertTrue(stock.reconcile(conn)["ok"])


class RepairIdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m, self.ids, self.reports = build_wall(self.conn)

    def test_replay_returns_original_receipt_changed_body_conflicts(self):
        body = {"request_id": "rep-1", "crew": "乙班", "strip_min": 700,
                "targets": [{"x": 0, "y": 0,
                             "lowest_layer_id": self.ids[("color", 0)],
                             "top_report_id": self.reports[("glaze", 0)]}]}
        first = repairs.create_repair(self.conn, body)
        again = repairs.create_repair(self.conn, dict(body))
        self.assertEqual(first, again)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM repairs").fetchone()["n"], 1)
        changed = dict(body, strip_min=701)
        with self.assertRaises(core.ApiError) as cm:
            repairs.create_repair(self.conn, changed)
        self.assertEqual(cm.exception.code, "request_id_conflict")
        # failed requests are not stored and can be retried
        bad = dict(body, request_id="rep-2", strip_min=1)
        with self.assertRaises(core.ApiError):
            repairs.create_repair(self.conn, bad)
        bad["strip_min"] = 700
        bad["targets"] = [{"x": 1, "y": 0,
                           "lowest_layer_id": self.ids[("glaze", 1)],
                           "top_report_id": self.reports[("glaze", 1)]}]
        ok = repairs.create_repair(self.conn, bad)
        self.assertEqual(ok["status"], "open")

    def test_prep_replay_is_idempotent(self):
        rid = repairs.create_repair(self.conn, {
            "request_id": "rep-1", "crew": "乙班", "strip_min": 700,
            "targets": [{"x": 0, "y": 0,
                         "lowest_layer_id": self.ids[("color", 0)],
                         "top_report_id": self.reports[("glaze", 0)]}]})["repair_id"]
        body = {"request_id": "prep-1", "crew": "乙班",
                "x": 0, "y": 0, "prep_min": 720}
        first = repairs.confirm_prep(self.conn, rid, body)
        again = repairs.confirm_prep(self.conn, rid, dict(body))
        self.assertEqual(first, again)


class RepairHttpTest(unittest.TestCase):
    def test_full_flow_over_http(self):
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
            call("POST", "/materials", {"name": "朱砂"})
            call("POST", "/materials/1/versions",
                 {"valid_from": 0, "min_recoat": 30, "max_recoat": 240,
                  "band_window": 40})
            call("POST", "/wall/init", {"width": 1, "height": 1})
            lid = {}
            lid["base"] = call("POST", "/layers", {
                "x": 0, "y": 0, "label": "base", "seq": 0,
                "materials": [1]})[1]["layer_id"]
            # traceable colour coat: original crew draws stock before painting
            lid["color"] = call("POST", "/layers", {
                "x": 0, "y": 0, "label": "color", "seq": 1,
                "materials": [1], "traceable": True})[1]["layer_id"]
            call("POST", "/stock/inbound",
                 {"request_id": "in0", "supplier": "S", "batch_no": "B0",
                  "material_id": 1, "grams": 50, "container_code": "A0"})
            call("POST", "/stock/issue",
                 {"request_id": "is0", "container_code": "A0", "crew": "甲班"})
            call("POST", f"/layers/{lid['base']}/report",
                 {"crew": "甲班", "start": 480, "end": 500, "material_id": 1})
            call("POST", "/segments",
                 {"zone": "z", "cells": [[0, 0]], "labels": ["color"]})
            call("POST", "/segments/1/claim", {"crew": "甲班", "now": 520})
            v0 = call("POST", "/trace/vouchers",
                      {"request_id": "v0", "crew": "甲班",
                       "layer_id": lid["color"], "material_id": 1,
                       "grams": 10, "container_codes": ["A0"]})[1]
            top = call("POST", f"/layers/{lid['color']}/report",
                       {"request_id": "r0", "crew": "甲班", "start": 530,
                        "end": 560, "material_id": 1,
                        "voucher_id": v0["voucher_id"]})[1]
            s, rej = call("POST", "/repairs", {
                "request_id": "bad", "crew": "乙班", "strip_min": 555,
                "targets": [{"x": 0, "y": 0, "lowest_layer_id": lid["color"],
                             "top_report_id": top["report_id"]}]})
            self.assertEqual((s, rej["error"]), (409, "repair_rejected"))
            s, order = call("POST", "/repairs", {
                "request_id": "ok", "crew": "乙班", "strip_min": 700,
                "targets": [{"x": 0, "y": 0, "lowest_layer_id": lid["color"],
                             "top_report_id": top["report_id"]}]})
            self.assertEqual(s, 200)
            rid = order["repair_id"]
            s, replay = call("POST", "/repairs", {
                "request_id": "ok", "crew": "乙班", "strip_min": 700,
                "targets": [{"x": 0, "y": 0, "lowest_layer_id": lid["color"],
                             "top_report_id": top["report_id"]}]})
            self.assertEqual(replay["repair_id"], rid)
            s, _ = call("POST", f"/repairs/{rid}/prep",
                        {"request_id": "prep", "crew": "乙班",
                         "x": 0, "y": 0, "prep_min": 720})
            self.assertEqual(s, 200)
            call("POST", "/stock/inbound",
                 {"request_id": "in", "supplier": "S", "batch_no": "B1",
                  "material_id": 1, "grams": 50, "container_code": "A"})
            call("POST", "/stock/issue",
                 {"request_id": "is", "container_code": "A", "crew": "乙班"})
            s, v = call("POST", "/trace/vouchers",
                        {"request_id": "v", "crew": "乙班",
                         "layer_id": lid["color"], "material_id": 1,
                         "grams": 10, "container_codes": ["A"]})
            self.assertEqual(s, 200)
            s, rep = call("POST", f"/layers/{lid['color']}/report",
                          {"request_id": "done", "crew": "乙班",
                           "start": 760, "end": 790, "material_id": 1,
                           "voucher_id": v["voucher_id"]})
            self.assertEqual(s, 200, rep)
            self.assertTrue(rep["repair_completed"])
            s, detail = call("GET", f"/repairs/{rid}")
            self.assertEqual(detail["status"], "done")
            s, state = call("GET", "/wall/state")
            self.assertEqual(len(state["stripped_reports"]), 1)
            s, rec = call("GET", "/stock/reconcile")
            self.assertTrue(rec["ok"], rec)
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
