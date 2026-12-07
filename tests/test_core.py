import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mural import core, scheduler  # noqa: E402
from mural.db import connect, init  # noqa: E402
from mural.server import serve  # noqa: E402


def fresh():
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = connect(path)
    init(conn)
    return conn


def base_wall(conn, n=2, **mv):
    m = core.add_material(conn, "朱砂")
    core.add_material_version(conn, m, mv.get("v0_from", 0), mv.get("min0", 30),
                              mv.get("max0", 240), mv.get("win0", 40))
    if "v1_from" in mv:
        core.add_material_version(conn, m, mv["v1_from"], mv["min1"], mv["max1"], mv["win1"])
    core.init_wall(conn, n, 1)
    ids = {}
    for x in range(n):
        ids[("base", x)] = core.add_layer(conn, x, 0, "base", 0, [m], 20)
        ids[("color", x)] = core.add_layer(conn, x, 0, "color", 1, [m], 30)
    return m, ids


class VersionTest(unittest.TestCase):
    def test_version_selected_by_start_minute(self):
        conn = fresh()
        m = core.add_material(conn, "朱砂")
        core.add_material_version(conn, m, 0, 30, 240, 40)
        core.add_material_version(conn, m, 1000, 5, 20, 10)
        self.assertEqual(core.material_version(conn, m, 999)["band_window"], 40)
        self.assertEqual(core.material_version(conn, m, 1000)["band_window"], 10)
        self.assertEqual(core.material_version(conn, m, 1500)["min_recoat"], 5)

    def test_recoat_window_uses_new_layer_start_version(self):
        conn = fresh()
        m, ids = base_wall(conn, v1_from=1000, min1=5, max1=20, win1=10)
        core.report_layer(conn, ids[("base", 0)], "甲", 480, 990, m)
        # start 995 -> version at 995: min 30, gap 5 -> conflict
        with self.assertRaises(core.ApiError) as cm:
            core.report_layer(conn, ids[("color", 0)], "甲", 995, 1020, m)
        self.assertEqual(cm.exception.code, "recoat_window")
        # start 1010 -> version at 1010: min 5 max 20, gap 20 -> ok
        core.report_layer(conn, ids[("color", 0)], "甲", 1010, 1030, m)


class BandWindowTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh()
        self.m, self.ids = base_wall(self.conn, n=4, v1_from=1000,
                                     min1=5, max1=100000, win1=10)
        core.add_band(self.conn, "红带", "red", "color", [[0, 0], [1, 0], [2, 0], [3, 0]])
        for x in range(4):
            core.report_layer(self.conn, self.ids[("base", x)], "甲", 480, 800, self.m)

    def test_band_window_uses_later_start_version(self):
        # other starts 900; self starts 950 -> later start 950 -> v0 window 100
        core.report_layer(self.conn, self.ids[("color", 0)], "甲", 900, 950, self.m)
        core.report_layer(self.conn, self.ids[("color", 1)], "甲", 950, 990, self.m)
        # self starts 1050 -> later start 1050 -> v1 window 10, diff 140 -> conflict
        with self.assertRaises(core.ApiError) as cm:
            core.report_layer(self.conn, self.ids[("color", 2)], "甲", 1050, 1090, self.m)
        self.assertEqual(cm.exception.code, "band_window")
        self.assertEqual(cm.exception.detail["window"], 10)

    def test_corner_link_override(self):
        # separate wall: two bands joined only by a corner link (1,0)-(2,0)
        conn = fresh()
        m, ids = base_wall(conn, n=4)
        b1 = core.add_band(conn, "东带", "red", "color", [[0, 0], [1, 0]])
        b2 = core.add_band(conn, "西带", "red", "color", [[2, 0], [3, 0]])
        core.add_band_link(conn, b1, b2, [1, 0], [2, 0], 90)
        for x in range(4):
            core.report_layer(conn, ids[("base", x)], "甲", 480, 800, m)
        core.report_layer(conn, ids[("color", 1)], "甲", 900, 950, m)
        # diff 80 > material window 40 but <= corner override 90
        core.report_layer(conn, ids[("color", 2)], "甲", 1000, 1030, m)


class ReportTest(unittest.TestCase):
    def test_gap_too_early_and_double_done(self):
        conn = fresh()
        m, ids = base_wall(conn)
        core.report_layer(conn, ids[("base", 0)], "甲", 480, 500, m)
        with self.assertRaises(core.ApiError) as cm:
            core.report_layer(conn, ids[("color", 0)], "甲", 510, 540, m)  # gap 10 < 30
        self.assertEqual(cm.exception.code, "recoat_window")
        r = core.report_layer(conn, ids[("color", 0)], "甲", 530, 560, m)
        self.assertIn("receipt_id", r)
        with self.assertRaises(core.ApiError) as cm:
            core.report_layer(conn, ids[("color", 0)], "乙", 600, 630, m)
        self.assertEqual(cm.exception.code, "already_done")
        # receipt persisted
        rec = core.get_receipt(conn, r["receipt_id"])
        self.assertEqual(rec["kind"], "report")

    def test_missing_prev(self):
        conn = fresh()
        m, ids = base_wall(conn)
        with self.assertRaises(core.ApiError) as cm:
            core.report_layer(conn, ids[("color", 0)], "甲", 530, 560, m)
        self.assertEqual(cm.exception.code, "missing_prev")


class ClaimTest(unittest.TestCase):
    def test_single_winner_and_stale(self):
        conn = fresh()
        m, ids = base_wall(conn)
        core.report_layer(conn, ids[("base", 0)], "甲", 480, 500, m)
        seg = core.create_segment(conn, "东段", [[0, 0]], ["color"])["segment_id"]
        r = core.claim_segment(conn, seg, "甲", 530)
        self.assertEqual(r["status"], "claimed")
        with self.assertRaises(core.ApiError) as cm:
            core.claim_segment(conn, seg, "乙", 540)
        self.assertEqual(cm.exception.code, "segment_not_open")
        # stale: now past prev_end + max_recoat (500 + 240 = 740)
        seg2 = core.create_segment(conn, "西段", [[1, 0]], ["color"])["segment_id"]
        core.report_layer(conn, ids[("base", 1)], "甲", 480, 500, m)
        with self.assertRaises(core.ApiError) as cm:
            core.claim_segment(conn, seg2, "乙", 800)
        self.assertEqual(cm.exception.code, "segment_stale")
        self.assertEqual(cm.exception.detail["disposition"], "pending")


class CorrectionTest(unittest.TestCase):
    def test_only_original_reporter_and_revalidation(self):
        conn = fresh()
        m, ids = base_wall(conn)
        core.add_band(conn, "红带", "red", "color", [[0, 0], [1, 0]])
        core.report_layer(conn, ids[("base", 0)], "甲", 480, 800, m)
        core.report_layer(conn, ids[("base", 1)], "甲", 480, 800, m)
        r = core.report_layer(conn, ids[("color", 0)], "甲", 900, 950, m)
        with self.assertRaises(core.ApiError) as cm:
            core.correct_report(conn, r["report_id"], "乙", 900, 940)
        self.assertEqual(cm.exception.status, 403)
        # correct end 950 -> 500: planned colour on cell 1 (earliest 830) can no
        # longer reach the band window around 500 -> future issue reported
        out = core.correct_report(conn, r["report_id"], "甲", 460, 500)
        self.assertTrue(any(i["code"] == "band_window_unreachable"
                            and i["layer_id"] == ids[("color", 1)]
                            for i in out["future_issues"]))
        # done layer kept its (corrected) archived times, not reopened
        row = conn.execute("SELECT * FROM layers WHERE id=?",
                           (ids[("color", 0)],)).fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["actual_end"], 500)


class ScheduleTest(unittest.TestCase):
    def test_full_schedule_and_continuation(self):
        conn = fresh()
        m, ids = base_wall(conn, n=4)
        core.add_band(conn, "红带", "red", "color", [[0, 0], [1, 0], [2, 0], [3, 0]])
        sh = core.add_shift(conn, "早班")
        core.add_shift_version(conn, sh, 0, 480, 960)
        res = scheduler.schedule(conn, 480, 960, [sh], 2)
        self.assertTrue(res["ok"], res)
        self.assertEqual(sum(len(s["layer_ids"]) for s in res["segments"]), 8)
        # actual delay: base done 520-560; continuation must start colour >= 590
        for x in range(4):
            core.report_layer(conn, ids[("base", x)], "甲", 520, 560, m)
        cont = scheduler.schedule(conn, 560, 960, [sh], 2)
        self.assertTrue(cont["ok"], cont)
        self.assertTrue(all(s["start"] >= 590 for s in cont["segments"]))

    def test_infeasible_reports_missing_not_success(self):
        conn = fresh()
        m, ids = base_wall(conn, n=2)
        sh = core.add_shift(conn, "早班")
        core.add_shift_version(conn, sh, 0, 480, 960)
        res = scheduler.schedule(conn, 480, 490, [sh], 2)  # deadline too tight
        self.assertFalse(res["ok"])
        self.assertTrue(res["conflicts"])
        self.assertEqual(sorted(res["missing_layer_ids"]),
                         sorted(ids.values()))


class HttpConcurrencyTest(unittest.TestCase):
    def test_concurrent_claim_and_report_single_winner(self):
        path = os.path.join(tempfile.mkdtemp(), "c.db")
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
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        call("POST", "/materials", {"name": "朱砂"})
        call("POST", "/materials/1/versions",
             {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})
        call("POST", "/wall/init", {"width": 2, "height": 1})
        call("POST", "/layers", {"x": 0, "y": 0, "label": "base", "seq": 0,
                                 "materials": [1], "est_minutes": 20})
        call("POST", "/layers", {"x": 1, "y": 0, "label": "base", "seq": 0,
                                 "materials": [1], "est_minutes": 20})
        call("POST", "/segments", {"zone": "z", "cells": [[0, 0]], "labels": ["base"]})

        results = []
        def worker(i):
            results.append(call("POST", "/segments/1/claim",
                                {"crew": f"crew{i}", "now": 480}))
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(200), 1)
        self.assertEqual(results.count(409), 7)

        codes = []
        def reporter(i):
            # layer 2 (cell (1,0)) was never claimed -> pure report race
            codes.append(call("POST", "/layers/2/report",
                              {"crew": f"c{i}", "start": 480, "end": 500,
                               "material_id": 1}))
        threads = [threading.Thread(target=reporter, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(codes.count(200), 1)
        httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
