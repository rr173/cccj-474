"""Greedy scheduler.

Input: current minute, appointment deadline, available shifts, per-pass
range (max cells per segment) and optional work-duration override.
Output: an ordered list of work segments that can execute in full, plus —
when full scheduling is impossible — the conflicting spot and the missing
layers. Done layers are fixed facts; scheduling only continues from them
(feasible continuation after actual delays).
"""
import json

from .core import material_version, band_neighbors, pair_window

_INF = 10 ** 9


def _shift_windows(conn, shift_ids, minute):
    """Shift windows in force at `minute` (version selected by minute)."""
    if not shift_ids:
        return [(None, -_INF, _INF)]
    out = []
    for sid in shift_ids:
        r = conn.execute(
            "SELECT * FROM shift_versions WHERE shift_id=? AND valid_from<=?"
            " ORDER BY valid_from DESC LIMIT 1", (sid, minute)).fetchone()
        if r is not None:
            out.append((sid, r["start_min"], r["end_min"]))
    return sorted(out, key=lambda w: w[1])


def _order_by_bands(conn, label, layers):
    """Order cells of one label following band order, leftovers by position."""
    by_cell = {(l["x"], l["y"]): l for l in layers}
    ordered, used = [], set()
    for b in conn.execute(
            "SELECT * FROM bands WHERE layer_label=? ORDER BY id", (label,)).fetchall():
        for c in json.loads(b["cells"]):
            t = tuple(c)
            if t in by_cell and t not in used:
                used.add(t)
                ordered.append(by_cell[t])
    rest = sorted((l for l in layers if (l["x"], l["y"]) not in used),
                  key=lambda l: (l["y"], l["x"]))
    return ordered + rest


def _place_group(conn, chunk, now, deadline, shift_ids, plan, done_index, layer_minutes):
    """Find one feasible pass (single start minute) for a chunk of cells."""
    ids = [l["id"] for l in chunk]
    label = chunk[0]["label"]
    dur = layer_minutes or max(l["est_minutes"] for l in chunk) or 30

    # previous coat on each cell: actual (done) or already-planned
    prevs = {}
    for l in chunk:
        prev = conn.execute(
            "SELECT * FROM layers WHERE x=? AND y=? AND seq<? ORDER BY seq DESC LIMIT 1",
            (l["x"], l["y"], l["seq"])).fetchone()
        if prev is None:
            prevs[l["id"]] = None
        elif prev["status"] == "done":
            prevs[l["id"]] = prev["actual_end"]
        elif prev["id"] in plan:
            prevs[l["id"]] = plan[prev["id"]][1]
        else:
            return {"ok": False, "conflict": {
                "code": "missing_prev", "layer_ids": ids, "prev_layer_id": prev["id"],
                "label": label}}

    def recoat_bounds(t):
        lo, hi = now, None
        for l in chunk:
            pend = prevs[l["id"]]
            if pend is None:
                continue
            mat = json.loads(l["materials"])[0]
            mv = material_version(conn, mat, max(t, pend))  # version at new layer's start
            lo = max(lo, pend + mv["min_recoat"])
            h = pend + mv["max_recoat"]
            hi = h if hi is None else min(hi, h)
        return lo, hi

    t = now
    for _ in range(4):  # version depends on start minute; iterate to a fixed point
        lo, _ = recoat_bounds(t)
        if lo <= t:
            break
        t = lo
    lo, hi = recoat_bounds(t)
    if hi is not None and hi < lo:
        return {"ok": False, "conflict": {
            "code": "recoat_window", "layer_ids": ids, "label": label,
            "earliest_start": lo, "latest_start": hi}}

    # same-colour band finish-diff bounds from done / already-planned neighbours
    chunk_cells = {(l["x"], l["y"]) for l in chunk}
    end_bounds = []
    for l in chunk:
        mat = json.loads(l["materials"])[0]
        for nb in band_neighbors(conn, l["x"], l["y"], label):
            if tuple(nb["cell"]) in chunk_cells:
                continue  # same pass -> same finish minute
            nx, ny = nb["cell"]
            other = done_index.get((nx, ny, label))
            if other is not None:
                ostart, oend, omat = other["actual_start"], other["actual_end"], other["material_id"]
            else:
                ol = conn.execute(
                    "SELECT * FROM layers WHERE x=? AND y=? AND label=?",
                    (nx, ny, label)).fetchone()
                if ol is None or ol["id"] not in plan:
                    continue
                ostart, oend = plan[ol["id"]]
                omat = json.loads(ol["materials"])[0]
            w = pair_window(conn, nb, mat, t, omat, ostart)  # version at the later start
            end_bounds.append((oend - w, oend + w))

    slo = t
    shi = hi if hi is not None else deadline - dur
    for lo_e, hi_e in end_bounds:
        slo = max(slo, lo_e - dur)
        shi = min(shi, hi_e - dur)
    if shi < slo:
        code = "band_window" if end_bounds else "deadline_exceeded"
        return {"ok": False, "conflict": {
            "code": code, "layer_ids": ids, "label": label,
            "start_earliest": slo, "start_latest": shi}}
    for sid, ws, we in _shift_windows(conn, shift_ids, slo):
        s = max(slo, ws)
        if s <= shi and s + dur <= we and s + dur <= deadline:
            return {"ok": True, "start": s, "end": s + dur, "shift_id": sid}
    return {"ok": False, "conflict": {
        "code": "no_shift_capacity", "layer_ids": ids, "label": label,
        "start_window": [slo, shi], "duration": dur, "deadline": deadline}}


def schedule(conn, now, deadline, shift_ids, max_cells, layer_minutes=None):
    deadline = deadline if deadline is not None else _INF
    # cells with an unfinished repair order are off-limits to ordinary
    # scheduling until the order is completed
    repair_cells = {(r["x"], r["y"]) for r in conn.execute(
        "SELECT rc.x, rc.y FROM repair_cells rc JOIN repairs r ON r.id=rc.repair_id"
        " WHERE r.status='open'").fetchall()}
    blocked_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM layers WHERE status!='done' ORDER BY seq, id").fetchall()
        if (r["x"], r["y"]) in repair_cells]
    blocked_by_repair = [{
        "layer_id": l["id"], "x": l["x"], "y": l["y"], "label": l["label"],
        "repair_id": conn.execute(
            "SELECT r.id FROM repairs r JOIN repair_cells rc ON rc.repair_id=r.id"
            " WHERE rc.x=? AND rc.y=? AND r.status='open' LIMIT 1",
            (l["x"], l["y"])).fetchone()["id"]} for l in blocked_rows]
    planned = [dict(r) for r in conn.execute(
        "SELECT * FROM layers WHERE status!='done' ORDER BY seq, id").fetchall()
        if (r["x"], r["y"]) not in repair_cells]
    done_index = {}
    for r in conn.execute("SELECT * FROM layers WHERE status='done'").fetchall():
        done_index[(r["x"], r["y"], r["label"])] = dict(r)

    by_label = {}
    for l in planned:
        by_label.setdefault(l["label"], []).append(l)
    groups = []
    for label, ls in by_label.items():
        ordered = _order_by_bands(conn, label, ls)
        for i in range(0, len(ordered), max_cells):
            chunk = ordered[i:i + max_cells]
            groups.append((min(l["seq"] for l in chunk), label, chunk))
    groups.sort(key=lambda g: (g[0], g[1]))

    plan, segments, conflicts, missing = {}, [], [], []
    for _, label, chunk in groups:
        res = _place_group(conn, chunk, now, deadline, shift_ids,
                           plan, done_index, layer_minutes)
        if res["ok"]:
            for l in chunk:
                plan[l["id"]] = (res["start"], res["end"])
            segments.append({
                "label": label,
                "cells": [[l["x"], l["y"]] for l in chunk],
                "layer_ids": [l["id"] for l in chunk],
                "start": res["start"], "end": res["end"], "shift_id": res["shift_id"]})
        else:
            conflicts.append(res["conflict"])
            missing.extend(l["id"] for l in chunk)
    return {"ok": not conflicts, "segments": segments,
            "conflicts": conflicts, "missing_layer_ids": missing,
            "blocked_by_repair": blocked_by_repair}
