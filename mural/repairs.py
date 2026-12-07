"""Repair work orders for localised peeling.

A foreman registers one repair order with the actual stripping minute, the
responsible crew and, per target cell, the lowest planned layer to strip and
the report number of the topmost coat still on the wall before stripping.

Acceptance is all-or-nothing: if any cell fails a precondition the whole
order is rejected with every conflicting cell and its reason. On acceptance
the specified layer and every on-wall coat above it leave the wall (their
layers return to a paintable ``repair`` state), while lower intact coats stay
on the wall, never-coated planned layers stay planned, and the original
reports / receipts / consumed stock remain queryable as stripped history.

The responsible crew confirms substrate preparation per cell, then re-coats
bottom-up through the existing ``/layers/{id}/report`` endpoint. The first
re-coat of a cell uses its substrate-preparation minute as the recoat time
base; later re-coats follow the normal rule from the just-redone coat below.
Same-colour / corner finish-diff checks only compare actuals redone inside
the same repair order; the seam with the untouched old wall is handled
separately and is never compared.
"""
import json

from . import core, stock
from .core import ApiError, _now_iso, _receipt


# ---------------------------------------------------------------- helpers

def _cell_key(item):
    return item["x"], item["y"]


def _open_repair_for_cell(conn, x, y):
    return conn.execute(
        "SELECT r.* FROM repairs r JOIN repair_cells rc ON rc.repair_id=r.id"
        " WHERE rc.x=? AND rc.y=? AND r.status='open' LIMIT 1",
        (x, y)).fetchone()


def _cell_on_wall_top(conn, x, y):
    """Topmost done layer currently on the wall for a cell."""
    return conn.execute(
        "SELECT * FROM layers WHERE x=? AND y=? AND status='done'"
        " ORDER BY seq DESC LIMIT 1", (x, y)).fetchone()


def _cell_report_row(conn, report_id):
    return conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()


def _repair_cell_row(conn, repair_id, x, y):
    return conn.execute(
        "SELECT * FROM repair_cells WHERE repair_id=? AND x=? AND y=?",
        (repair_id, x, y)).fetchone()


def _repair_layer_rows(conn, repair_id):
    return conn.execute(
        "SELECT * FROM repair_layers WHERE repair_id=? ORDER BY id",
        (repair_id,)).fetchall()


# ---------------------------------------------------------------- acceptance

def _validate_target(conn, target, strip_min):
    """Return (cell, lowest_layer, top_report, stripped_layers) or raise with
    a machine-readable conflict reason for this cell."""
    x, y = target["x"], target["y"]
    cell = conn.execute("SELECT 1 FROM cells WHERE x=? AND y=?", (x, y)).fetchone()
    if cell is None:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "no_cell"})
    # another unfinished repair order on this cell
    other = _open_repair_for_cell(conn, x, y)
    if other is not None:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "open_repair_order",
                        "repair_id": other["id"]})
    # unfinished ordinary claims on this cell
    claimed = conn.execute(
        "SELECT id FROM layers WHERE x=? AND y=? AND status='claimed' LIMIT 1",
        (x, y)).fetchone()
    if claimed is not None:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "unfinished_claim",
                        "layer_id": claimed["id"]})
    # unsettled material vouchers on this cell
    voucher = conn.execute(
        "SELECT v.id FROM vouchers v JOIN layers l ON l.id=v.layer_id"
        " WHERE l.x=? AND l.y=? AND v.status='open' LIMIT 1", (x, y)).fetchone()
    if voucher is not None:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "open_voucher",
                        "voucher_id": voucher["id"]})

    low_id = target.get("lowest_layer_id")
    low_label = target.get("lowest_layer_label")
    if low_id is not None:
        lowest = conn.execute("SELECT * FROM layers WHERE id=?", (low_id,)).fetchone()
        if lowest is None or lowest["x"] != x or lowest["y"] != y:
            raise ApiError(409, "repair_conflict",
                           {"x": x, "y": y, "reason": "lowest_layer_not_in_cell",
                            "lowest_layer_id": low_id})
    elif low_label is not None:
        lowest = conn.execute(
            "SELECT * FROM layers WHERE x=? AND y=? AND label=?",
            (x, y, low_label)).fetchone()
        if lowest is None:
            raise ApiError(409, "repair_conflict",
                           {"x": x, "y": y, "reason": "no_lowest_layer",
                            "lowest_layer_label": low_label})
    else:
        raise ApiError(400, "bad_request",
                       {"detail": "lowest_layer_id or lowest_layer_label required"})

    if lowest["status"] != "done":
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "lowest_layer_not_on_wall",
                        "layer_id": lowest["id"], "status": lowest["status"]})

    top_report_id = target["top_report_id"]
    top_report = _cell_report_row(conn, top_report_id)
    if top_report is None:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "no_top_report",
                        "top_report_id": top_report_id})
    if not top_report["on_wall"]:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "top_report_already_stripped",
                        "top_report_id": top_report_id})
    top_layer = conn.execute(
        "SELECT * FROM layers WHERE id=?", (top_report["layer_id"],)).fetchone()
    if top_layer is None or top_layer["x"] != x or top_layer["y"] != y:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "top_report_not_in_cell",
                        "top_report_id": top_report_id})
    on_wall_top = _cell_on_wall_top(conn, x, y)
    if on_wall_top is None or on_wall_top["id"] != top_layer["id"] \
            or top_layer["report_id"] != top_report_id:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "top_report_not_current_surface",
                        "top_report_id": top_report_id,
                        "current_top_report_id":
                            None if on_wall_top is None else on_wall_top["report_id"]})
    if lowest["seq"] > top_layer["seq"]:
        raise ApiError(409, "repair_conflict",
                       {"x": x, "y": y, "reason": "lowest_above_top",
                        "lowest_layer_id": lowest["id"],
                        "top_layer_id": top_layer["id"]})

    # every layer from the lowest up to the current surface must be an on-wall
    # actual whose report still belongs to this cell's wall
    stripped = conn.execute(
        "SELECT * FROM layers WHERE x=? AND y=? AND seq>=? AND seq<=?"
        " ORDER BY seq", (x, y, lowest["seq"], top_layer["seq"])).fetchall()
    for l in stripped:
        if l["status"] != "done" or l["report_id"] is None:
            raise ApiError(409, "repair_conflict",
                           {"x": x, "y": y, "reason": "gap_in_on_wall_coats",
                            "layer_id": l["id"], "status": l["status"]})
        rep = _cell_report_row(conn, l["report_id"])
        if rep is None or not rep["on_wall"] or rep["layer_id"] != l["id"]:
            raise ApiError(409, "repair_conflict",
                           {"x": x, "y": y, "reason": "report_not_on_wall",
                            "layer_id": l["id"], "report_id": l["report_id"]})
        if strip_min < rep["end_min"]:
            raise ApiError(409, "repair_conflict",
                           {"x": x, "y": y, "reason": "strip_before_coat_finish",
                            "layer_id": l["id"], "report_id": rep["id"],
                            "coat_end_min": rep["end_min"],
                            "strip_min": strip_min})
    return lowest, top_report, stripped


def _create_repair_tx(conn, b):
    crew = b["crew"]
    strip_min = b["strip_min"]
    if not isinstance(crew, str) or not crew:
        raise ApiError(400, "bad_request", {"detail": "crew required"})
    if isinstance(strip_min, bool) or not isinstance(strip_min, int):
        raise ApiError(400, "bad_request", {"detail": "strip_min must be an integer minute"})
    targets = b.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ApiError(400, "bad_request", {"detail": "non-empty targets required"})
    seen = set()
    for t in targets:
        key = (t["x"], t["y"])
        if key in seen:
            raise ApiError(400, "bad_request",
                           {"detail": "duplicate target cell", "cell": [t["x"], t["y"]]})
        seen.add(key)

    # all-or-nothing validation: collect every conflict before changing state
    conflicts, accepted = [], []
    for t in targets:
        try:
            lowest, top_report, stripped = _validate_target(conn, t, strip_min)
            accepted.append((t, lowest, top_report, stripped))
        except ApiError as e:
            if e.code == "repair_conflict":
                conflicts.append(e.detail)
            else:
                raise
    if conflicts:
        raise ApiError(409, "repair_rejected", {"conflicts": conflicts})

    rid = conn.execute(
        "INSERT INTO repairs(crew, strip_min, status, created_at)"
        " VALUES (?,?, 'open', ?)", (crew, strip_min, _now_iso())).lastrowid
    order_cells = []
    for t, lowest, top_report, stripped in accepted:
        x, y = t["x"], t["y"]
        conn.execute(
            "INSERT INTO repair_cells(repair_id, x, y, lowest_layer_id,"
            " top_report_id, status) VALUES (?,?,?,?,?, 'stripped')",
            (rid, x, y, lowest["id"], top_report["id"]))
        coats = []
        for l in stripped:
            rep = _cell_report_row(conn, l["report_id"])
            conn.execute(
                "INSERT INTO repair_layers(repair_id, layer_id, x, y, seq,"
                " original_report_id, status) VALUES (?,?,?,?,?,?, 'stripped')",
                (rid, l["id"], x, y, l["seq"], rep["id"]))
            # the coat leaves the wall: history stays queryable, the planned
            # layer becomes paintable again as part of this repair
            conn.execute(
                "UPDATE layers SET status='repair', claimed_by=NULL,"
                " actual_start=NULL, actual_end=NULL, material_id=NULL,"
                " report_id=NULL WHERE id=?", (l["id"],))
            conn.execute(
                "UPDATE reports SET on_wall=0, repair_id=? WHERE id=?",
                (rid, rep["id"]))
            coats.append({"layer_id": l["id"], "label": l["label"],
                          "original_report_id": rep["id"], "status": "stripped"})
        order_cells.append({
            "x": x, "y": y, "lowest_layer_id": lowest["id"],
            "top_report_id": top_report["id"],
            "stripped_layer_ids": [l["id"] for l in stripped],
            "coats": coats})
    stock._event(conn, "repair_create", {
        "repair_id": rid, "crew": crew, "strip_min": strip_min,
        "cells": [[t["x"], t["y"]] for t, _, _, _ in accepted]})
    receipt_id = _receipt(conn, "repair", rid, {
        "repair_id": rid, "crew": crew, "strip_min": strip_min,
        "cells": order_cells})
    return {"repair_id": rid, "receipt_id": receipt_id, "status": "open",
            "crew": crew, "strip_min": strip_min, "cells": order_cells}


def create_repair(conn, body):
    return stock.run_idempotent(conn, "repair_create", body,
                                lambda c: _create_repair_tx(c, body))


# ---------------------------------------------------------------- substrate prep

def _prep_tx(conn, repair_id, b):
    repair = conn.execute("SELECT * FROM repairs WHERE id=?", (repair_id,)).fetchone()
    if repair is None:
        raise ApiError(404, "no_repair", {"repair_id": repair_id})
    if repair["status"] != "open":
        raise ApiError(409, "repair_not_open",
                       {"repair_id": repair_id, "status": repair["status"]})
    crew = b["crew"]
    if crew != repair["crew"]:
        raise ApiError(403, "not_repair_crew",
                       {"repair_id": repair_id, "repair_crew": repair["crew"], "crew": crew})
    x, y = b["x"], b["y"]
    prep_min = b["prep_min"]
    if isinstance(prep_min, bool) or not isinstance(prep_min, int):
        raise ApiError(400, "bad_request", {"detail": "prep_min must be an integer minute"})
    rc = _repair_cell_row(conn, repair_id, x, y)
    if rc is None:
        raise ApiError(404, "no_repair_cell", {"repair_id": repair_id, "x": x, "y": y})
    if prep_min < repair["strip_min"]:
        raise ApiError(409, "prep_before_strip",
                       {"repair_id": repair_id, "x": x, "y": y,
                        "strip_min": repair["strip_min"], "prep_min": prep_min})
    if rc["prep_min"] is not None:
        raise ApiError(409, "prep_already_confirmed",
                       {"repair_id": repair_id, "x": x, "y": y,
                        "prep_min": rc["prep_min"]})
    conn.execute(
        "UPDATE repair_cells SET prep_min=?, status='ready' WHERE id=?",
        (prep_min, rc["id"]))
    stock._event(conn, "repair_prep",
                 {"repair_id": repair_id, "x": x, "y": y, "prep_min": prep_min})
    receipt_id = _receipt(conn, "repair_prep", rc["id"], {
        "repair_id": repair_id, "x": x, "y": y, "crew": crew, "prep_min": prep_min})
    return {"repair_id": repair_id, "receipt_id": receipt_id,
            "x": x, "y": y, "prep_min": prep_min, "status": "ready"}


def confirm_prep(conn, repair_id, body):
    return stock.run_idempotent(conn, "repair_prep", body,
                                lambda c: _prep_tx(c, repair_id, body))


# ---------------------------------------------------------------- completion

def maybe_complete_repair_tx(conn, repair_id):
    """Close the order once every stripped coat of every cell is redone.
    Called inside the report transaction after a successful re-coat."""
    repair = conn.execute("SELECT * FROM repairs WHERE id=?", (repair_id,)).fetchone()
    if repair is None or repair["status"] != "open":
        return False
    left = conn.execute(
        "SELECT 1 FROM repair_layers WHERE repair_id=? AND status!='redone' LIMIT 1",
        (repair_id,)).fetchone()
    if left is not None:
        return False
    conn.execute(
        "UPDATE repairs SET status='done', completed_at=? WHERE id=?",
        (_now_iso(), repair_id))
    conn.execute(
        "UPDATE repair_cells SET status='redone' WHERE repair_id=? AND status!='redone'",
        (repair_id,))
    stock._event(conn, "repair_complete", {"repair_id": repair_id})
    return True


# ---------------------------------------------------------------- queries

def list_repairs(conn, status=None):
    sql = "SELECT * FROM repairs WHERE 1=1"
    args = []
    if status is not None:
        sql += " AND status=?"
        args.append(status)
    return {"repairs": [dict(r) for r in
                        conn.execute(sql + " ORDER BY id", args).fetchall()]}


def repair_detail(conn, repair_id):
    repair = conn.execute("SELECT * FROM repairs WHERE id=?", (repair_id,)).fetchone()
    if repair is None:
        raise ApiError(404, "no_repair", {"repair_id": repair_id})
    cells = []
    for rc in conn.execute(
            "SELECT * FROM repair_cells WHERE repair_id=? ORDER BY id",
            (repair_id,)).fetchall():
        item = dict(rc)
        item["coats"] = [dict(r) for r in conn.execute(
            "SELECT rl.*, l.label FROM repair_layers rl"
            " JOIN layers l ON l.id=rl.layer_id"
            " WHERE rl.repair_id=? AND rl.x=? AND rl.y=? ORDER BY rl.seq",
            (repair_id, rc["x"], rc["y"])).fetchall()]
        cells.append(item)
    out = dict(repair)
    out["cells"] = cells
    return out
