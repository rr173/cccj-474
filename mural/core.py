"""Core domain logic: versioned rules, truthful archiving of actuals,
claims, reports, corrections and receipts.

Version-selection rules (per spec):
  * material/shift rules are chosen by the job's actual start minute;
  * single-cell recoat limits use the version at the NEW layer's start;
  * same-colour band finish-diff limit uses the version at the LATER of
    the two jobs' starts (equal starts -> the version at that minute);
  * corner pairs may use a configured alternative transition window.
Done layers are never rewritten as undone: corrections update the archived
actual times and re-validate only layers not yet painted.
"""
import datetime
import hashlib
import json


class ApiError(Exception):
    def __init__(self, status, code, detail=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail or {}


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _receipt(conn, kind, ref_id, payload):
    """Persist a receipt; every claim/report/correction gets one."""
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    cur = conn.execute(
        "INSERT INTO receipts(kind, ref_id, payload, sha, created_at) VALUES (?,?,?,?,?)",
        (kind, ref_id, body, sha, _now_iso()))
    return cur.lastrowid


# ---------------------------------------------------------------- versions

def material_version(conn, material_id, minute):
    """Material rule version in force at `minute`."""
    r = conn.execute(
        "SELECT * FROM material_versions WHERE material_id=? AND valid_from<=? "
        "ORDER BY valid_from DESC LIMIT 1", (material_id, minute)).fetchone()
    if r is None:
        raise ApiError(400, "no_material_version",
                       {"material_id": material_id, "minute": minute})
    return r


def shift_version(conn, shift_id, minute):
    return conn.execute(
        "SELECT * FROM shift_versions WHERE shift_id=? AND valid_from<=? "
        "ORDER BY valid_from DESC LIMIT 1", (shift_id, minute)).fetchone()


# ---------------------------------------------------------------- setup

def add_material(conn, name):
    cur = conn.execute("INSERT INTO materials(name) VALUES (?)", (name,))
    return cur.lastrowid


def add_material_version(conn, material_id, valid_from, min_recoat, max_recoat, band_window):
    conn.execute(
        "INSERT OR REPLACE INTO material_versions"
        "(material_id, valid_from, min_recoat, max_recoat, band_window) VALUES (?,?,?,?,?)",
        (material_id, valid_from, min_recoat, max_recoat, band_window))
    return True


def add_shift(conn, name):
    cur = conn.execute("INSERT INTO shifts(name) VALUES (?)", (name,))
    return cur.lastrowid


def add_shift_version(conn, shift_id, valid_from, start_min, end_min):
    conn.execute(
        "INSERT OR REPLACE INTO shift_versions(shift_id, valid_from, start_min, end_min)"
        " VALUES (?,?,?,?)", (shift_id, valid_from, start_min, end_min))
    return True


def init_wall(conn, width, height):
    for x in range(width):
        for y in range(height):
            conn.execute("INSERT OR IGNORE INTO cells(x, y) VALUES (?,?)", (x, y))
    return True


def add_layer(conn, x, y, label, seq, materials, est_minutes=30, traceable=False):
    conn.execute("INSERT OR IGNORE INTO cells(x, y) VALUES (?,?)", (x, y))
    cur = conn.execute(
        "INSERT INTO layers(x, y, label, seq, materials, est_minutes, traceable)"
        " VALUES (?,?,?,?,?,?,?)",
        (x, y, label, seq, json.dumps(materials), est_minutes, 1 if traceable else 0))
    return cur.lastrowid


def add_band(conn, name, color, layer_label, cells):
    cur = conn.execute(
        "INSERT INTO bands(name, color, layer_label, cells) VALUES (?,?,?,?)",
        (name, color, layer_label, json.dumps(cells)))
    return cur.lastrowid


def add_band_link(conn, band_a, band_b, cell_a, cell_b, window_override):
    cur = conn.execute(
        "INSERT INTO band_links(band_a, band_b, cell_a, cell_b, window_override)"
        " VALUES (?,?,?,?,?)",
        (band_a, band_b, json.dumps(cell_a), json.dumps(cell_b), window_override))
    return cur.lastrowid


# ---------------------------------------------------------------- bands

def band_neighbors(conn, x, y, label):
    """Neighbour cells of (x,y) for `label`: adjacent entries inside a band,
    plus corner-linked cells (alternative transition bands)."""
    out = []
    for b in conn.execute("SELECT * FROM bands WHERE layer_label=?", (label,)).fetchall():
        cells = [tuple(c) for c in json.loads(b["cells"])]
        for i, c in enumerate(cells):
            if c == (x, y):
                for j in (i - 1, i + 1):
                    if 0 <= j < len(cells):
                        out.append({"kind": "band", "band_id": b["id"], "cell": cells[j]})
    for lnk in conn.execute("SELECT * FROM band_links").fetchall():
        a = tuple(json.loads(lnk["cell_a"]))
        b2 = tuple(json.loads(lnk["cell_b"]))
        if a == (x, y):
            out.append({"kind": "link", "window_override": lnk["window_override"], "cell": b2})
        elif b2 == (x, y):
            out.append({"kind": "link", "window_override": lnk["window_override"], "cell": a})
    return out


def pair_window(conn, nb, self_material, self_start, other_material, other_start):
    """Finish-diff window for a neighbour pair. Corner links use their
    configured override; otherwise the material version at the LATER start
    (equal starts -> version at that minute)."""
    if nb["kind"] == "link":
        return nb["window_override"]
    if self_start >= other_start:
        return material_version(conn, self_material, self_start)["band_window"]
    return material_version(conn, other_material, other_start)["band_window"]


# ---------------------------------------------------------------- segments

def create_segment(conn, zone, cells, labels):
    cur = conn.execute(
        "INSERT INTO segments(zone, cells, labels) VALUES (?,?,?)",
        (zone, json.dumps(cells), json.dumps(labels)))
    rid = _receipt(conn, "segment", cur.lastrowid,
                   {"zone": zone, "cells": cells, "labels": labels})
    return {"segment_id": cur.lastrowid, "receipt_id": rid}


def _segment_stale_layer(conn, cells, labels, now):
    """A continuation is expired if some undone layer's recoat window has
    already passed relative to the previous actual coat on its cell."""
    for (x, y) in cells:
        for lab in labels:
            l = conn.execute(
                "SELECT * FROM layers WHERE x=? AND y=? AND label=?", (x, y, lab)).fetchone()
            if l is None or l["status"] == "done":
                continue
            prev = conn.execute(
                "SELECT * FROM layers WHERE x=? AND y=? AND seq<? AND status='done'"
                " ORDER BY seq DESC LIMIT 1", (x, y, l["seq"])).fetchone()
            if prev is None:
                continue
            mat = json.loads(l["materials"])[0]
            mv = material_version(conn, mat, now)
            if now > prev["actual_end"] + mv["max_recoat"]:
                return l
    return None


def claim_segment(conn, segment_id, crew, now):
    """Exactly one claim wins; concurrent/late claims get a conflict or a
    'stale' (pending-disposition) result, persisted with a receipt."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        seg = conn.execute("SELECT * FROM segments WHERE id=?", (segment_id,)).fetchone()
        if seg is None:
            raise ApiError(404, "no_segment", {"segment_id": segment_id})
        if seg["status"] != "open":
            raise ApiError(409, "segment_not_open",
                           {"status": seg["status"], "claimed_by": seg["claimed_by"]})
        cells = json.loads(seg["cells"])
        labels = json.loads(seg["labels"])
        from . import repairs
        blocked = []
        for (cx, cy) in cells:
            blk = repairs._open_repair_for_cell(conn, cx, cy)
            if blk is not None:
                blocked.append({"x": cx, "y": cy, "repair_id": blk["id"]})
        if blocked:
            raise ApiError(409, "cell_under_repair", {"cells": blocked})
        stale_layer = _segment_stale_layer(conn, cells, labels, now)
        if stale_layer is not None:
            conn.execute("UPDATE segments SET status='stale' WHERE id=?", (segment_id,))
            rid = _receipt(conn, "stale", segment_id,
                           {"segment_id": segment_id, "layer_id": stale_layer["id"],
                            "disposition": "pending"})
            conn.commit()
            raise ApiError(409, "segment_stale",
                           {"disposition": "pending", "receipt_id": rid,
                            "layer_id": stale_layer["id"]})
        cur = conn.execute(
            "UPDATE segments SET status='claimed', claimed_by=? WHERE id=? AND status='open'",
            (crew, segment_id))
        if cur.rowcount == 0:
            raise ApiError(409, "segment_not_open", {"status": "claimed"})
        for (x, y) in cells:
            for lab in labels:
                conn.execute(
                    "UPDATE layers SET status='claimed', claimed_by=?"
                    " WHERE x=? AND y=? AND label=? AND status='planned'",
                    (crew, x, y, lab))
        rid = _receipt(conn, "claim", segment_id,
                       {"segment_id": segment_id, "crew": crew, "now": now})
        conn.execute("UPDATE segments SET claim_receipt=? WHERE id=?", (rid, segment_id))
        conn.commit()
        return {"segment_id": segment_id, "status": "claimed", "receipt_id": rid}
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


# ---------------------------------------------------------------- reports

def report_layer(conn, layer_id, crew, start, end, material_id):
    """Archive an actual coating. Validates recoat gap (version at this
    layer's start) and same-colour band finish-diff (version at the later
    start). Only one actual claim per layer can succeed."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        out = _report_layer_tx(conn, layer_id, crew, start, end, material_id, None)
        conn.commit()
        return out
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _report_layer_tx(conn, layer_id, crew, start, end, material_id, voucher_id):
    """Transactional body. With `voucher_id` the traceable layer report must
    settle that open, matching, same-crew voucher; a failed validation leaves
    the voucher open so the crew can keep working it."""
    from . import stock  # lazy import: stock imports core
    if end <= start:
        raise ApiError(400, "bad_interval", {"start": start, "end": end})
    layer = conn.execute("SELECT * FROM layers WHERE id=?", (layer_id,)).fetchone()
    if layer is None:
        raise ApiError(404, "no_layer", {"layer_id": layer_id})
    if layer["status"] == "repair":
        return _report_repair_tx(conn, layer, crew, start, end, material_id, voucher_id)
    if layer["status"] == "done":
        raise ApiError(409, "already_done", {"layer_id": layer_id})
    if layer["status"] == "claimed" and layer["claimed_by"] != crew:
        raise ApiError(409, "claimed_by_other", {"claimed_by": layer["claimed_by"]})
    if layer["status"] == "planned":
        # ordinary work cannot overtake an unfinished repair on this cell
        from . import repairs
        blk = repairs._open_repair_for_cell(conn, layer["x"], layer["y"])
        if blk is not None:
            raise ApiError(409, "cell_under_repair",
                           {"layer_id": layer_id, "repair_id": blk["id"]})
    if material_id not in json.loads(layer["materials"]):
        raise ApiError(400, "material_not_allowed", {"material_id": material_id})
    voucher = None
    if layer["traceable"]:
        if voucher_id is None:
            raise ApiError(409, "voucher_required", {"layer_id": layer_id})
        voucher = stock.check_voucher_tx(conn, voucher_id, crew, layer_id, material_id)
    elif voucher_id is not None:
        raise ApiError(409, "layer_not_traceable", {"layer_id": layer_id})
    prev = conn.execute(
        "SELECT * FROM layers WHERE x=? AND y=? AND seq<? ORDER BY seq DESC LIMIT 1",
        (layer["x"], layer["y"], layer["seq"])).fetchone()
    if prev is not None and prev["status"] != "done":
        raise ApiError(409, "missing_prev", {"prev_layer_id": prev["id"]})
    if prev is not None:
        mv = material_version(conn, material_id, start)  # version at NEW layer's start
        gap = start - prev["actual_end"]
        if gap < mv["min_recoat"] or gap > mv["max_recoat"]:
            raise ApiError(409, "recoat_window", {
                "gap": gap, "min_recoat": mv["min_recoat"],
                "max_recoat": mv["max_recoat"], "prev_layer_id": prev["id"],
                "version_valid_from": mv["valid_from"]})
    for nb in band_neighbors(conn, layer["x"], layer["y"], layer["label"]):
        nx, ny = nb["cell"]
        other = conn.execute(
            "SELECT * FROM layers WHERE x=? AND y=? AND label=? AND status='done'",
            (nx, ny, layer["label"])).fetchone()
        if other is None:
            continue
        window = pair_window(conn, nb, material_id, start,
                             other["material_id"], other["actual_start"])
        diff = abs(end - other["actual_end"])
        if diff > window:
            raise ApiError(409, "band_window", {
                "diff": diff, "window": window, "other_layer_id": other["id"],
                "other_end": other["actual_end"]})
    cur = conn.execute(
        "UPDATE layers SET status='done', actual_start=?, actual_end=?, material_id=?,"
        " claimed_by=COALESCE(claimed_by, ?) WHERE id=? AND status!='done'",
        (start, end, material_id, crew, layer_id))
    if cur.rowcount == 0:
        raise ApiError(409, "lost_race", {"layer_id": layer_id})
    rid = conn.execute(
        "INSERT INTO reports(layer_id, crew, start_min, end_min, material_id,"
        " voucher_id, kind, repair_id, on_wall, created_at)"
        " VALUES (?,?,?,?,?,?,'normal',NULL,1,?)",
        (layer_id, crew, start, end, material_id,
         voucher["id"] if voucher else None, _now_iso())).lastrowid
    conn.execute("UPDATE layers SET report_id=? WHERE id=?", (rid, layer_id))
    reinspect = False
    if voucher is not None:
        reinspect = stock.settle_voucher_tx(conn, voucher, rid)
    receipt_id = _receipt(conn, "report", rid, {
        "layer_id": layer_id, "crew": crew, "start": start, "end": end,
        "material_id": material_id,
        "voucher_id": voucher["id"] if voucher else None,
        "sources": stock._voucher_sources(conn, voucher["id"]) if voucher else [],
        "traceable": bool(voucher)})
    return {"report_id": rid, "receipt_id": receipt_id, "layer_id": layer_id,
            "voucher_id": voucher["id"] if voucher else None,
            "reinspect": reinspect,
            "sources": stock._voucher_sources(conn, voucher["id"]) if voucher else [],
            "source_status": "traced" if voucher else "untraced"}


# ---------------------------------------------------------------- repair re-coats

def _report_repair_tx(conn, layer, crew, start, end, material_id, voucher_id):
    """Re-coat a layer stripped by an open repair order.

    Re-coats go bottom-up; the first re-coat of a cell uses its confirmed
    substrate-preparation minute as the recoat time base, later coats use the
    just-redone coat below. Band / corner finish-diff checks only compare
    actuals redone inside the SAME repair order — the seam against the
    untouched old wall is handled separately and never compared.
    """
    from . import repairs, stock
    rl = conn.execute(
        "SELECT * FROM repair_layers WHERE layer_id=? AND status='stripped'"
        " ORDER BY repair_id LIMIT 1", (layer["id"],)).fetchone()
    if rl is None:
        raise ApiError(409, "layer_not_in_open_repair", {"layer_id": layer["id"]})
    repair = conn.execute(
        "SELECT * FROM repairs WHERE id=?", (rl["repair_id"],)).fetchone()
    if repair["status"] != "open":
        raise ApiError(409, "repair_not_open",
                       {"repair_id": repair["id"], "status": repair["status"]})
    if crew != repair["crew"]:
        raise ApiError(403, "not_repair_crew",
                       {"repair_id": repair["id"], "repair_crew": repair["crew"]})
    if material_id not in json.loads(layer["materials"]):
        raise ApiError(400, "material_not_allowed", {"material_id": material_id})
    rc = repairs._repair_cell_row(conn, repair["id"], layer["x"], layer["y"])
    if rc["prep_min"] is None:
        raise ApiError(409, "substrate_not_ready",
                       {"repair_id": repair["id"], "x": layer["x"], "y": layer["y"]})
    voucher = None
    if layer["traceable"]:
        if voucher_id is None:
            raise ApiError(409, "voucher_required", {"layer_id": layer["id"]})
        voucher = stock.check_voucher_tx(conn, voucher_id, crew, layer["id"], material_id)
    elif voucher_id is not None:
        raise ApiError(409, "layer_not_traceable", {"layer_id": layer["id"]})

    base_min = None  # recoat time base for this re-coat
    lower_redone = conn.execute(
        "SELECT rl2.*, l2.actual_end FROM repair_layers rl2"
        " JOIN layers l2 ON l2.id=rl2.layer_id"
        " WHERE rl2.repair_id=? AND rl2.x=? AND rl2.y=? AND rl2.seq<?",
        (repair["id"], layer["x"], layer["y"], rl["seq"])).fetchall()
    for low in lower_redone:
        if low["status"] != "redone":
            raise ApiError(409, "repair_order_broken",
                           {"layer_id": layer["id"], "missing_layer_id": low["layer_id"]})
        base_min = low["actual_end"]
    if base_min is None:
        # first re-coat on the exposed substrate of this cell
        base_min = rc["prep_min"]
    mv = material_version(conn, material_id, start)
    gap = start - base_min
    if gap < mv["min_recoat"] or gap > mv["max_recoat"]:
        raise ApiError(409, "recoat_window", {
            "gap": gap, "min_recoat": mv["min_recoat"],
            "max_recoat": mv["max_recoat"], "recoat_base_min": base_min,
            "version_valid_from": mv["valid_from"]})

    # band / corner checks against re-coats of the SAME repair order only
    repair_cells = {(c["x"], c["y"]) for c in conn.execute(
        "SELECT x, y FROM repair_cells WHERE repair_id=?", (repair["id"],)).fetchall()}
    for nb in band_neighbors(conn, layer["x"], layer["y"], layer["label"]):
        if tuple(nb["cell"]) not in repair_cells:
            continue  # seam with the old wall is handled separately
        nx, ny = nb["cell"]
        other = conn.execute(
            "SELECT l.* FROM layers l JOIN repair_layers rl2 ON rl2.layer_id=l.id"
            " WHERE rl2.repair_id=? AND l.x=? AND l.y=? AND l.label=?"
            " AND rl2.status='redone' ORDER BY l.id LIMIT 1",
            (repair["id"], nx, ny, layer["label"])).fetchone()
        if other is None:
            continue
        window = pair_window(conn, nb, material_id, start,
                             other["material_id"], other["actual_start"])
        diff = abs(end - other["actual_end"])
        if diff > window:
            raise ApiError(409, "band_window", {
                "diff": diff, "window": window, "other_layer_id": other["id"],
                "other_end": other["actual_end"]})

    cur = conn.execute(
        "UPDATE layers SET status='done', actual_start=?, actual_end=?,"
        " material_id=?, claimed_by=? WHERE id=? AND status='repair'",
        (start, end, material_id, crew, layer["id"]))
    if cur.rowcount == 0:
        raise ApiError(409, "lost_race", {"layer_id": layer["id"]})
    rid = conn.execute(
        "INSERT INTO reports(layer_id, crew, start_min, end_min, material_id,"
        " voucher_id, kind, repair_id, on_wall, created_at)"
        " VALUES (?,?,?,?,?,?, 'repair', ?, 1, ?)",
        (layer["id"], crew, start, end, material_id,
         voucher["id"] if voucher else None, repair["id"], _now_iso())).lastrowid
    conn.execute("UPDATE layers SET report_id=? WHERE id=?", (rid, layer["id"]))
    conn.execute(
        "UPDATE repair_layers SET status='redone', new_report_id=? WHERE id=?",
        (rid, rl["id"]))
    reinspect = False
    if voucher is not None:
        reinspect = stock.settle_voucher_tx(conn, voucher, rid)
    completed = repairs.maybe_complete_repair_tx(conn, repair["id"])
    receipt_id = _receipt(conn, "report", rid, {
        "layer_id": layer["id"], "crew": crew, "start": start, "end": end,
        "material_id": material_id, "repair_id": repair["id"],
        "voucher_id": voucher["id"] if voucher else None,
        "sources": stock._voucher_sources(conn, voucher["id"]) if voucher else [],
        "traceable": bool(voucher), "repair_completed": completed})
    return {"report_id": rid, "receipt_id": receipt_id, "layer_id": layer["id"],
            "repair_id": repair["id"],
            "voucher_id": voucher["id"] if voucher else None,
            "reinspect": reinspect,
            "sources": stock._voucher_sources(conn, voucher["id"]) if voucher else [],
            "source_status": "traced" if voucher else "untraced",
            "repair_completed": completed}


# ---------------------------------------------------------------- corrections

def revalidate_future(conn):
    """Re-check layers not yet painted against the (possibly corrected)
    actuals. Done layers are archived facts and are never reopened."""
    issues = []
    from . import repairs
    repair_cells = {(r["x"], r["y"]) for r in conn.execute(
        "SELECT rc.x, rc.y FROM repair_cells rc JOIN repairs r ON r.id=rc.repair_id"
        " WHERE r.status='open'").fetchall()}
    rows = [r for r in conn.execute(
        "SELECT * FROM layers WHERE status!='done' ORDER BY id").fetchall()
        if (r["x"], r["y"]) not in repair_cells]
    for l in rows:
        prev = conn.execute(
            "SELECT * FROM layers WHERE x=? AND y=? AND seq<? ORDER BY seq DESC LIMIT 1",
            (l["x"], l["y"], l["seq"])).fetchone()
        earliest = latest = None
        if prev is not None:
            if prev["status"] != "done":
                issues.append({"layer_id": l["id"], "code": "missing_prev",
                               "prev_layer_id": prev["id"]})
                continue
            mat = json.loads(l["materials"])[0]
            mv = material_version(conn, mat, prev["actual_end"])
            earliest = prev["actual_end"] + mv["min_recoat"]
            latest = prev["actual_end"] + material_version(conn, mat, earliest)["max_recoat"]
        for nb in band_neighbors(conn, l["x"], l["y"], l["label"]):
            nx, ny = nb["cell"]
            other = conn.execute(
                "SELECT * FROM layers WHERE x=? AND y=? AND label=? AND status='done'",
                (nx, ny, l["label"])).fetchone()
            if other is None:
                continue
            mat = json.loads(l["materials"])[0]
            guess = earliest if earliest is not None else other["actual_start"]
            window = pair_window(conn, nb, mat, guess,
                                 other["material_id"], other["actual_start"])
            lo, hi = other["actual_end"] - window, other["actual_end"] + window
            if earliest is not None and (latest < lo or earliest > hi):
                issues.append({"layer_id": l["id"], "code": "band_window_unreachable",
                               "other_layer_id": other["id"],
                               "need_end_between": [lo, hi],
                               "can_start_between": [earliest, latest]})
    return issues


def correct_report(conn, report_id, crew, start, end):
    """Only the original reporter may correct. The archived actual times are
    amended and all not-yet-painted layers are re-validated."""
    if end <= start:
        raise ApiError(400, "bad_interval", {"start": start, "end": end})
    conn.execute("BEGIN IMMEDIATE")
    try:
        rep = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        if rep is None:
            raise ApiError(404, "no_report", {"report_id": report_id})
        if rep["crew"] != crew:
            raise ApiError(403, "only_original_reporter", {"report_crew": rep["crew"]})
        # the historical report times are always amended
        conn.execute("UPDATE reports SET start_min=?, end_min=?, corrected=1 WHERE id=?",
                     (start, end, report_id))
        layer = conn.execute("SELECT * FROM layers WHERE id=?",
                             (rep["layer_id"],)).fetchone()
        if not rep["on_wall"] or layer["report_id"] != report_id:
            # a stripped historical actual: only its archived effective times
            # change; the cell's current actuals and the repair progress stay
            # exactly as they are
            cid = conn.execute(
                "INSERT INTO corrections(report_id, crew, start_min, end_min, created_at)"
                " VALUES (?,?,?,?,?)",
                (report_id, crew, start, end, _now_iso())).lastrowid
            receipt_id = _receipt(conn, "correction", cid, {
                "report_id": report_id, "crew": crew, "start": start, "end": end,
                "on_wall": False, "future_issues": []})
            conn.commit()
            return {"correction_id": cid, "receipt_id": receipt_id,
                    "on_wall": False, "future_issues": []}
        conn.execute("UPDATE layers SET actual_start=?, actual_end=? WHERE id=?",
                     (start, end, layer["id"]))
        cid = conn.execute(
            "INSERT INTO corrections(report_id, crew, start_min, end_min, created_at)"
            " VALUES (?,?,?,?,?)", (report_id, crew, start, end, _now_iso())).lastrowid
        issues = revalidate_future(conn)
        receipt_id = _receipt(conn, "correction", cid, {
            "report_id": report_id, "crew": crew, "start": start, "end": end,
            "on_wall": True, "future_issues": issues})
        conn.commit()
        return {"correction_id": cid, "receipt_id": receipt_id,
                "on_wall": True, "future_issues": issues}
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


# ---------------------------------------------------------------- queries

def wall_state(conn):
    layers = [dict(r) for r in conn.execute(
        "SELECT * FROM layers ORDER BY y, x, seq").fetchall()]
    segments = [dict(r) for r in conn.execute("SELECT * FROM segments ORDER BY id").fetchall()]
    repairs = [dict(r) for r in conn.execute(
        "SELECT * FROM repairs ORDER BY id").fetchall()]
    # historical actuals that have been stripped off the wall remain queryable
    stripped_reports = [dict(r) for r in conn.execute(
        "SELECT id, layer_id, crew, start_min, end_min, material_id, kind,"
        " repair_id, corrected FROM reports WHERE on_wall=0 ORDER BY id").fetchall()]
    return {"layers": layers, "segments": segments, "repairs": repairs,
            "stripped_reports": stripped_reports}


def get_receipt(conn, receipt_id):
    r = conn.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
    if r is None:
        raise ApiError(404, "no_receipt", {"receipt_id": receipt_id})
    out = dict(r)
    out["payload"] = json.loads(out["payload"])
    return out
