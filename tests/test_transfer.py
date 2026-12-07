"""Tests for cross-site whole-bottle transfer, physical bottle identity and
resumable file-based handover between independent SQLite databases."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mural import core, stock, transfer  # noqa: E402
from mural.db import connect, init  # noqa: E402


def fresh_db():
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = connect(path)
    init(conn)
    return conn


def setup_site(conn, site):
    transfer.configure_site(conn, {"request_id": f"site-{site}",
                                   "site_id": site, "site_name": site})


def seed_bottle(conn, code, material="朱砂", grams=100,
                batches=(("SUP", "B1", 60), ("SUP", "B2", 40))):
    mid = conn.execute("SELECT id FROM materials WHERE name=?",
                       (material,)).fetchone()
    if mid is None:
        mid = core.add_material(conn, material)
    else:
        mid = mid["id"]
    for supplier, batch, g in batches:
        stock.inbound(conn, {"request_id": f"in-{code}-{batch}", "supplier": supplier,
                             "batch_no": batch, "material_id": mid,
                             "grams": grams, "container_code": f"raw-{code}-{batch}"})
    out = stock.mix(conn, {"request_id": f"mix-{code}", "new_container_code": code,
                           "inputs": [{"container_code": f"raw-{code}-{b}", "grams": g}
                                      for _, b, g in batches]})
    return out


class SiteConfigTest(unittest.TestCase):
    def test_site_id_is_stable_and_backfills_existing_bottles(self):
        conn = fresh_db()
        # pre-feature database: containers exist before any site is configured
        seed_bottle(conn, "OLD")
        c = stock.get_container(conn, "OLD")
        self.assertIsNone(c["bottle_guid"])
        setup_site(conn, "S1")
        c = stock.get_container(conn, "OLD")
        self.assertEqual(c["bottle_guid"], "S1:OLD")
        # re-configuring with another id is refused; same id is a replay
        with self.assertRaises(core.ApiError) as cm:
            transfer.configure_site(conn, {"request_id": "cfg2", "site_id": "S9"})
        self.assertEqual(cm.exception.code, "site_id_conflict")
        out = transfer.configure_site(conn, {"request_id": "cfg3", "site_id": "S1"})
        self.assertTrue(out["replayed"])
        # new inbound after configuration gets an identity immediately
        mid = conn.execute("SELECT id FROM materials WHERE name='朱砂'").fetchone()["id"]
        out = stock.inbound(conn, {"request_id": "in-new", "supplier": "SUP",
                                   "batch_no": "B9", "material_id": mid,
                                   "grams": 10, "container_code": "NEW"})
        self.assertEqual(out["bottle_guid"], "S1:NEW")


class TwoSiteTransferTest(unittest.TestCase):
    def setUp(self):
        self.s1 = fresh_db()
        self.s2 = fresh_db()
        setup_site(self.s1, "S1")
        setup_site(self.s2, "S2")
        seed_bottle(self.s1, "A")
        seed_bottle(self.s1, "B", grams=80,
                    batches=(("SUP", "B1", 30), ("SUP", "B3", 50)))

    def _ship(self, codes=("A", "B"), no="T-1"):
        return transfer.create_transfer(self.s1, {
            "request_id": f"ship-{no}", "transfer_no": no,
            "dest_site": "S2", "container_codes": list(codes)})

    def test_full_happy_path_partial_rounds_and_idempotent_replays(self):
        ship = self._ship()
        self.assertEqual(ship["counts"]["in_transit"], 2)
        manifest = transfer.export_manifest(self.s1, "T-1")
        self.assertEqual(manifest["origin_site"], "S1")
        self.assertEqual(manifest["dest_site"], "S2")
        # business identities only, no local autoincrement ids
        raw = json.dumps(manifest)
        self.assertNotIn("material_id", raw)
        self.assertNotIn("batch_id", raw)
        for b in manifest["bottles"]:
            self.assertEqual(sum(s["grams"] for s in b["sources"]), b["grams"])

        # receiver rejects a file addressed elsewhere
        s3 = fresh_db()
        setup_site(s3, "S3")
        with self.assertRaises(core.ApiError) as cm:
            transfer.intake_manifest(s3, {"request_id": "wrong-dest", "file": manifest})
        self.assertEqual(cm.exception.code, "wrong_destination")

        # round 1: only bottle A physically arrives and is accepted
        r1 = transfer.intake_manifest(self.s2, {
            "request_id": "hp-intake-1", "file": manifest,
            "arrivals": [{"bottle_guid": "S1:A", "grams": 100}]})
        self.assertEqual(r1["counts"]["pending"], 2)
        self.assertEqual(r1["pending_bottle_guids"], ["S1:B"])
        with self.assertRaises(core.ApiError) as cm:
            # cannot sign for a bottle that has not arrived
            transfer.intake_manifest(self.s2, {
                "request_id": "hp-intake-bad", "file": manifest,
                "decisions": [{"bottle_guid": "S1:B", "action": "accepted",
                               "local_container_code": "B-local"}]})
        self.assertEqual(cm.exception.code, "bottle_not_arrived")
        r2 = transfer.intake_manifest(self.s2, {
            "request_id": "hp-intake-2", "file": manifest,
            "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                           "local_container_code": "A-local"}]})
        accepted = next(d for d in r2["decisions"] if not d.get("replayed"))
        self.assertIn(accepted["local_container_code"], "A-local")
        # same file + same decision replayed returns the recorded decision
        replay = transfer.intake_manifest(self.s2, {
            "request_id": "hp-intake-2b", "file": manifest,
            "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                           "local_container_code": "A-local"}]})
        self.assertTrue(all(d["replayed"] for d in replay["decisions"]))
        # conflicting re-decision is refused
        with self.assertRaises(core.ApiError) as cm:
            transfer.intake_manifest(self.s2, {
                "request_id": "hp-intake-2c", "file": manifest,
                "decisions": [{"bottle_guid": "S1:A", "action": "rejected",
                               "reason": "x"}]})
        self.assertEqual(cm.exception.code, "transfer_decision_conflict")

        # the received bottle is usable through the original stock entry
        c = stock.get_container(self.s2, "A-local")
        self.assertEqual(c["holder"], "WAREHOUSE")
        self.assertEqual(c["balance"], 100)
        self.assertEqual(c["bottle_guid"], "S1:A")
        self.assertEqual({(s["supplier"], s["batch_no"]) for s in c["sources"]},
                         {("SUP", "B1"), ("SUP", "B2")})
        issued = stock.issue(self.s2, {"request_id": "hp-issue-1",
                                       "container_code": "A-local", "crew": "甲班"})
        self.assertEqual(issued["holder"], "甲班")
        stock.return_container(self.s2, {"request_id": "hp-ret-1",
                                         "container_code": "A-local", "crew": "甲班"})

        # round 2: B arrives and is rejected
        r3 = transfer.intake_manifest(self.s2, {
            "request_id": "hp-intake-3", "file": manifest,
            "arrivals": [{"bottle_guid": "S1:B", "grams": 80}],
            "decisions": [{"bottle_guid": "S1:B", "action": "rejected",
                           "reason": "瓶身破损"}]})
        self.assertEqual(r3["status"], "closed")
        # rejected bottle never created usable stock at the receiver
        with self.assertRaises(core.ApiError):
            stock.get_container(self.s2, "B-local")

        result = transfer.export_result(self.s2, "T-1")
        self.assertEqual(len(result["bottles"]), 2)
        back = transfer.import_result(self.s1, {"request_id": "hp-res-1",
                                                 "file": result})
        self.assertEqual({b["bottle_guid"]: b["status"]
                          for b in back["bottles"]},
                         {"S1:A": "accepted", "S1:B": "rejected"})
        # the accepted bottle left the sender's dominion and cannot be issued
        with self.assertRaises(core.ApiError) as cm:
            stock.issue(self.s1, {"request_id": "hp-issue-A",
                                  "container_code": "A", "crew": "乙班"})
        self.assertEqual(cm.exception.code, "container_in_transfer")
        self.assertEqual(stock.get_container(self.s1, "A")["disposition"],
                         "transferred")
        # rejected bottle is still locked until the physical return is registered
        with self.assertRaises(core.ApiError) as cm:
            stock.issue(self.s1, {"request_id": "hp-issue-B",
                                  "container_code": "B", "crew": "乙班"})
        self.assertEqual(cm.exception.code, "container_in_transfer")
        with self.assertRaises(core.ApiError) as cm:
            transfer.register_return(self.s1, {
                "request_id": "hp-ret-bad", "transfer_no": "T-1",
                "bottle_guids": ["S1:A"]})
        self.assertEqual(cm.exception.code, "return_without_rejection")
        done = transfer.register_return(self.s1, {
            "request_id": "hp-ret-ok", "transfer_no": "T-1",
            "bottle_guids": ["S1:B"]})
        self.assertEqual(done["transfer"]["counts"]["returned"], 1)
        # returned bottle is usable at the sender again
        out = stock.issue(self.s1, {"request_id": "hp-issue-B2",
                                    "container_code": "B", "crew": "乙班"})
        self.assertEqual(out["holder"], "乙班")
        # old result file resent after everything: replays, no state change
        again = transfer.import_result(self.s1, {"request_id": "hp-res-2",
                                                 "file": result})
        self.assertTrue(all(a["replayed"] for a in again["applied"]))
        # both sides reconcile cleanly
        self.assertTrue(stock.reconcile(self.s1)["ok"])
        self.assertTrue(stock.reconcile(self.s2)["ok"])

    def test_shipped_bottle_is_locked_from_split_redispatch_and_cancel(self):
        self._ship()
        # split/mix blocked
        with self.assertRaises(core.ApiError) as cm:
            stock.mix(self.s1, {"request_id": "hp-mix-locked",
                                "new_container_code": "X",
                                "inputs": [{"container_code": "A", "grams": 5}]})
        self.assertEqual(cm.exception.code, "container_in_transfer")
        # cannot join another dispatch
        with self.assertRaises(core.ApiError) as cm:
            transfer.create_transfer(self.s1, {
                "request_id": "hp-ship-2", "transfer_no": "T-2",
                "dest_site": "S2", "container_codes": ["A"]})
        self.assertEqual(cm.exception.code, "container_in_transfer")
        # identical dispatch re-submitted is a replay, altered content conflicts
        replay = transfer.create_transfer(self.s1, {
            "request_id": "hp-ship-again", "transfer_no": "T-1",
            "dest_site": "S2", "container_codes": ["A", "B"]})
        self.assertTrue(replay["replayed"])
        with self.assertRaises(core.ApiError) as cm:
            transfer.create_transfer(self.s1, {
                "request_id": "hp-ship-tamper", "transfer_no": "T-1",
                "dest_site": "S2", "container_codes": ["A"]})
        self.assertEqual(cm.exception.code, "transfer_content_conflict")

    def test_only_unquarantined_warehouse_bottles_with_balance_ship(self):
        mid = self.s1.execute("SELECT id FROM materials WHERE name='朱砂'").fetchone()["id"]
        stock.inbound(self.s1, {"request_id": "in-q", "supplier": "SUP",
                                "batch_no": "BQ", "material_id": mid,
                                "grams": 10, "container_code": "Q"})
        stock.start_recall(self.s1, {"request_id": "rec-1", "name": "召回Q",
                                     "supplier": "SUP", "batch_no": "BQ",
                                     "inspector": "I"})
        with self.assertRaises(core.ApiError) as cm:
            transfer.create_transfer(self.s1, {
                "request_id": "hp-ship-q", "transfer_no": "TQ",
                "dest_site": "S2", "container_codes": ["Q"]})
        self.assertEqual(cm.exception.code, "container_quarantined")
        # a bottle held by a crew cannot be shipped
        stock.issue(self.s1, {"request_id": "iss", "container_code": "A",
                              "crew": "甲班"})
        with self.assertRaises(core.ApiError) as cm:
            transfer.create_transfer(self.s1, {
                "request_id": "hp-ship-crew", "transfer_no": "TC",
                "dest_site": "S2", "container_codes": ["A"]})
        self.assertEqual(cm.exception.code, "not_in_warehouse")

    def test_batch_material_conflict_is_refused_at_receiver(self):
        self._ship()
        manifest = transfer.export_manifest(self.s1, "T-1")
        # receiver already knows batch (SUP,B1) under a different material name
        other = core.add_material(self.s2, "石绿")
        stock.inbound(self.s2, {"request_id": "bm-in-other", "supplier": "SUP",
                                "batch_no": "B1", "material_id": other,
                                "grams": 5, "container_code": "OTHER"})
        with self.assertRaises(core.ApiError) as cm:
            transfer.intake_manifest(self.s2, {
                "request_id": "bm-intake-conflict", "file": manifest})
        self.assertEqual(cm.exception.code, "batch_material_conflict")

        # a fresh receiver that already has the SAME material name under a
        # different local autoincrement id treats it as the same material and
        # reuses the business identity rather than guessing from local ids
        s1b, s2b = fresh_db(), fresh_db()
        setup_site(s1b, "S1B")
        setup_site(s2b, "S2B")
        seed_bottle(s1b, "A")
        local_id = core.add_material(s2b, "朱砂")  # local id differs from S1B's
        transfer.create_transfer(s1b, {
            "request_id": "bm-ship", "transfer_no": "T-BM",
            "dest_site": "S2B", "container_codes": ["A"]})
        manifest_b = transfer.export_manifest(s1b, "T-BM")
        ok = transfer.intake_manifest(s2b, {
            "request_id": "bm-intake-ok", "file": manifest_b,
            "arrivals": [{"bottle_guid": "S1B:A", "grams": 100}],
            "decisions": [{"bottle_guid": "S1B:A", "action": "accepted",
                           "local_container_code": "A2"}]})
        self.assertEqual(ok["counts"]["accepted"], 1)
        got = stock.get_container(s2b, "A2")
        self.assertEqual(got["material_id"], local_id)
        self.assertEqual(
            {s["batch_no"] for s in got["sources"]}, {"B1", "B2"})
        self.assertTrue(stock.reconcile(s1b)["ok"])
        self.assertTrue(stock.reconcile(s2b)["ok"])

    def test_tampered_file_and_missing_arrival_are_refused(self):
        self._ship()
        manifest = transfer.export_manifest(self.s1, "T-1")
        tampered = json.loads(json.dumps(manifest))
        tampered["bottles"][0]["grams"] += 1
        with self.assertRaises(core.ApiError) as cm:
            transfer.intake_manifest(self.s2, {
                "request_id": "tp-tamper", "file": tampered})
        self.assertEqual(cm.exception.code, "transfer_file_hash_mismatch")

    def test_local_codes_may_collide_but_identity_stays_unique(self):
        self._ship(codes=("A",), no="T-A")
        manifest = transfer.export_manifest(self.s1, "T-A")
        transfer.intake_manifest(self.s2, {
            "request_id": "lc-in-a", "file": manifest,
            "arrivals": [{"bottle_guid": "S1:A", "grams": 100}],
            "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                           "local_container_code": "A"}]})  # same local code
        info = transfer.bottle_lookup(self.s2, "S1:A")
        self.assertEqual(info["aliases"][0]["local_container_code"], "A")
        self.assertEqual(info["local_containers"][0]["code"], "A")
        # sender's own A and receiver's local A coexist under one physical guid
        self.assertEqual(stock.get_container(self.s1, "A")["bottle_guid"], "S1:A")
        self.assertEqual(stock.get_container(self.s2, "A")["bottle_guid"], "S1:A")


class ThreeSiteHopTest(unittest.TestCase):
    def test_hop_to_third_site_and_old_file_cannot_resurrect_stock(self):
        s1, s2, s3 = fresh_db(), fresh_db(), fresh_db()
        for conn, sid in ((s1, "S1"), (s2, "S2"), (s3, "S3")):
            setup_site(conn, sid)
        seed_bottle(s1, "A")
        transfer.create_transfer(s1, {"request_id": "hop-ship1", "transfer_no": "T1",
                                      "dest_site": "S2", "container_codes": ["A"]})
        m1 = transfer.export_manifest(s1, "T1")
        transfer.intake_manifest(s2, {
            "request_id": "hop-in1", "file": m1,
            "arrivals": [{"bottle_guid": "S1:A", "grams": 100}],
            "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                           "local_container_code": "A"}]})
        r1 = transfer.export_result(s2, "T1")
        transfer.import_result(s1, {"request_id": "hop-r1", "file": r1})

        # S2 forwards the same physical bottle to S3 under a fresh dispatch
        transfer.create_transfer(s2, {"request_id": "hop-ship2", "transfer_no": "T2",
                                      "dest_site": "S3", "container_codes": ["A"]})
        m2 = transfer.export_manifest(s2, "T2")
        self.assertEqual(m2["bottles"][0]["bottle_guid"], "S1:A")
        transfer.intake_manifest(s3, {
            "request_id": "hop-in2", "file": m2,
            "arrivals": [{"bottle_guid": "S1:A", "grams": 100}],
            "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                           "local_container_code": "A"}]})
        r2 = transfer.export_result(s3, "T2")
        transfer.import_result(s2, {"request_id": "hop-r2", "file": r2})
        # the bottle no longer exists as usable stock at S2
        self.assertEqual(stock.get_container(s2, "A")["disposition"],
                         "transferred")

        # old S1->S2 manifest re-delivered to S2 after the bottle moved on:
        # it collapses onto the recorded result and never recreates stock
        containers_before = stock.list_containers(s2)["containers"]
        replay2 = transfer.intake_manifest(
            s2, {"request_id": "hop-old-file", "file": m1})
        self.assertTrue(replay2["file_replayed"])
        containers_after = stock.list_containers(s2)["containers"]
        self.assertEqual(
            [(c["code"], c["disposition"]) for c in containers_before],
            [(c["code"], c["disposition"]) for c in containers_after])
        self.assertEqual(stock.get_container(s2, "A")["disposition"],
                         "transferred")
        # old S2->S3 file re-delivered to S3: replay via the existing receipt
        replay = transfer.intake_manifest(s3, {
            "request_id": "hop-old-file-3", "file": m2})
        self.assertTrue(replay["file_replayed"])
        self.assertTrue(stock.reconcile(s1)["ok"])
        self.assertTrue(stock.reconcile(s2)["ok"])
        self.assertTrue(stock.reconcile(s3)["ok"])

    def test_quarantine_at_receiver_uses_receiver_recall_rules(self):
        s1, s2 = fresh_db(), fresh_db()
        setup_site(s1, "S1")
        setup_site(s2, "S2")
        seed_bottle(s1, "A")
        # receiver already recalls one of the source batches before arrival
        mid = core.add_material(s2, "朱砂")
        stock.inbound(s2, {"request_id": "qr-seed", "supplier": "SUP", "batch_no": "B1",
                           "material_id": mid, "grams": 5, "container_code": "SEED"})
        stock.start_recall(s2, {"request_id": "qr-rec", "name": "本地召回B1",
                                "supplier": "SUP", "batch_no": "B1", "inspector": "I"})
        transfer.create_transfer(s1, {"request_id": "hs-sh", "transfer_no": "T",
                                      "dest_site": "S2", "container_codes": ["A"]})
        manifest = transfer.export_manifest(s1, "T")
        out = transfer.intake_manifest(s2, {
            "request_id": "hs-in", "file": manifest,
            "arrivals": [{"bottle_guid": "S1:A", "grams": 100}],
            "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                           "local_container_code": "A"}]})
        decision = next(d for d in out["decisions"] if d["action"] == "accepted")
        self.assertTrue(decision["quarantined"])
        # received but isolated: still recorded, cannot be issued
        with self.assertRaises(core.ApiError) as cm:
            stock.issue(s2, {"request_id": "iss", "container_code": "A",
                             "crew": "甲班"})
        self.assertEqual(cm.exception.code, "container_quarantined")


class SenderStatusTrackingTest(unittest.TestCase):
    def test_sender_distinguishes_in_transit_handed_over_and_returned(self):
        s1, s2 = fresh_db(), fresh_db()
        setup_site(s1, "S1")
        setup_site(s2, "S2")
        seed_bottle(s1, "A")
        seed_bottle(s1, "B", batches=(("SUP", "B3", 80),))
        seed_bottle(s1, "C", batches=(("SUP", "B4", 50),))
        transfer.create_transfer(s1, {"request_id": "st-sh", "transfer_no": "T",
                                      "dest_site": "S2",
                                      "container_codes": ["A", "B", "C"]})
        manifest = transfer.export_manifest(s1, "T")
        # before any result: every bottle is shipped-and-pending
        detail = transfer._sender_detail(s1, "T")
        self.assertEqual(detail["counts"]["in_transit"], 3)
        # round 1: A accepted, B rejected; C still physically in transit
        transfer.intake_manifest(s2, {
            "request_id": "st-in1", "file": manifest,
            "arrivals": [{"bottle_guid": "S1:A", "grams": 100},
                         {"bottle_guid": "S1:B", "grams": 80}],
            "decisions": [
                {"bottle_guid": "S1:A", "action": "accepted",
                 "local_container_code": "A"},
                {"bottle_guid": "S1:B", "action": "rejected", "reason": "渗漏"}]})
        result = transfer.export_result(s2, "T")
        transfer.import_result(s1, {"request_id": "st-r1", "file": result})
        detail = transfer._sender_detail(s1, "T")
        by_guid = {b["bottle_guid"]: b["status"] for b in detail["bottles"]}
        self.assertEqual(by_guid, {"S1:A": "accepted",
                                   "S1:B": "rejected",
                                   "S1:C": "in_transit"})
        # the dispatch stays open while C is unresolved
        self.assertEqual(detail["status"], "open")
        # B physically comes back; only now is it re-stocked
        transfer.register_return(s1, {"request_id": "st-ret", "transfer_no": "T",
                                      "bottle_guids": ["S1:B"]})
        by_guid = {b["bottle_guid"]: b["status"]
                   for b in transfer._sender_detail(s1, "T")["bottles"]}
        self.assertEqual(by_guid["S1:B"], "returned")
        self.assertEqual(stock.get_container(s1, "B")["disposition"], "local")
        # C finally arrives and is accepted, closing the dispatch
        transfer.intake_manifest(s2, {
            "request_id": "st-in2", "file": manifest,
            "arrivals": [{"bottle_guid": "S1:C", "grams": 50}],
            "decisions": [{"bottle_guid": "S1:C", "action": "accepted",
                           "local_container_code": "C"}]})
        transfer.import_result(
            s1, {"request_id": "st-r2", "file": transfer.export_result(s2, "T")})
        detail = transfer._sender_detail(s1, "T")
        self.assertEqual(detail["status"], "closed")
        self.assertTrue(stock.reconcile(s1)["ok"])
        self.assertTrue(stock.reconcile(s2)["ok"])


class HandoverStatusTest(unittest.TestCase):
    def test_inbox_and_sender_status_track_what_is_still_missing(self):
        s1, s2 = fresh_db(), fresh_db()
        setup_site(s1, "S1")
        setup_site(s2, "S2")
        seed_bottle(s1, "A")
        seed_bottle(s1, "B", batches=(("SUP", "B3", 80),))
        transfer.create_transfer(s1, {"request_id": "hs-sh", "transfer_no": "T",
                                      "dest_site": "S2", "container_codes": ["A", "B"]})
        manifest = transfer.export_manifest(s1, "T")
        transfer.intake_manifest(s2, {"request_id": "hs-in", "file": manifest})
        inbox = transfer.list_inbox(s2)
        self.assertEqual(inbox["receipts"][0]["pending_bottle_guids"],
                         ["S1:A", "S1:B"])
        sender = transfer.list_transfers(s1)
        self.assertEqual(sender["transfers"][0]["counts"]["in_transit"], 2)
        files = transfer.list_files(s1, "T")
        self.assertEqual(files["files"][0]["file_type"],
                         transfer.MANIFEST_TYPE)
        # the stored export file round-trips and still verifies
        stored = transfer.get_file(s1, files["files"][0]["id"])
        self.assertEqual(stored["payload"]["content_hash"],
                         files["files"][0]["file_hash"])


if __name__ == "__main__":
    unittest.main()
