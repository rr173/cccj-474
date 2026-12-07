"""Pigment stock, material traceability and named recalls.

Containers
  * inbound registration binds (supplier, batch_no) to exactly one material;
  * split/mix draws positive integer grams from one or more same-material
    containers of the same holder into a brand-new container; the leftovers
    keep their original provenance;
  * the warehouse issues whole bottles to crews; crews return whole bottles;
  * container numbers are never reused and balances can never go negative.

Provenance
  Every container stores one row per contributing supplier batch. Integer
  grams are allocated by largest remainder; rows with zero grams are retained
  because ANY usage of a derived container touches EVERY participating batch.
  A draw voucher snapshots that provenance; settling it against an actual
  layer report fixes the material sources of the coated wall layer.

Recalls
  A named recall targets one supplier batch. Containers still holding any
  matching material are quarantined (no split/mix/issue/draw, returns still
  allowed and stay quarantined); open vouchers hitting the recall are the
  on-site "to be stopped" list; settled vouchers whose sources hit an active
  recall put the coated layers onto the re-inspection list. Lifting one
  recall re-evaluates every object against the remaining active recalls.

All transactions run under BEGIN IMMEDIATE and append a stock_events ledger
row, so balances, vouchers, reports and quarantine outcomes share one
complete ordering that survives restarts and concurrent writers.
"""
import hashlib
import json
import math
import sqlite3

from . import core
from .core import ApiError, _now_iso

WAREHOUSE = "WAREHOUSE"


# ---------------------------------------------------------------- helpers

def _pos_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ApiError(400, "bad_amount", {"field": field, "value": value})
    return value


def _event(conn, kind, detail):
    """Append to the audit ledger inside the open transaction."""
    conn.execute(
        "INSERT INTO stock_events(kind, detail, created_at) VALUES (?,?,?)",
        (kind, json.dumps(detail, ensure_ascii=False, sort_keys=True), _now_iso()))


def _canonical_hash(body):
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def run_idempotent(conn, kind, body, fn):
    """Request-number idempotency. A repeated request_id with the identical
    body returns the original stored result; any content change conflicts.
    Only successful responses are stored, so failed requests may be retried."""
    rid = body.get("request_id")
    if not isinstance(rid, str) or not rid:
        raise ApiError(400, "request_id_required", {"kind": kind})
    digest = _canonical_hash(body)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM idempotent_requests WHERE request_id=?", (rid,)).fetchone()
        if row is not None:
            conn.rollback()  # a replay needs no write lock
            if row["body_hash"] != digest:
                raise ApiError(409, "request_id_conflict",
                               {"request_id": rid, "original_kind": row["kind"]})
            return json.loads(row["response"])
        out = fn(conn)
        conn.execute(
            "INSERT INTO idempotent_requests(request_id, kind, body_hash, response, created_at)"
            " VALUES (?,?,?,?,?)",
            (rid, kind, digest,
             json.dumps(out, ensure_ascii=False, sort_keys=True), _now_iso()))
        conn.commit()
        return out
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _largest_remainder(total, weights):
    """Split `total` integer grams proportional to `weights` into integers
    that sum back to `total`. Ties break on the lower index deterministically."""
    weight_sum = sum(weights)
    if weight_sum <= 0 or total <= 0:
        raise ApiError(400, "bad_amount", {"total": total, "weights": weights})
    raw = [total * w / weight_sum for w in weights]
    alloc = [math.floor(x) for x in raw]
    left = total - sum(alloc)
    order = sorted(range(len(weights)), key=lambda i: (-(raw[i] - alloc[i]), i))
    for k in range(left):
        alloc[order[k]] += 1
    return alloc


def _get_or_create_batch(conn, supplier, batch_no, material_id):
    row = conn.execute(
        "SELECT * FROM supplier_batches WHERE supplier=? AND batch_no=?",
        (supplier, batch_no)).fetchone()
    if row is not None:
        if row["material_id"] != material_id:
            raise ApiError(409, "batch_material_mismatch", {
                "supplier": supplier, "batch_no": batch_no,
                "existing_material_id": row["material_id"],
                "material_id": material_id})
        return row["id"]
    cur = conn.execute(
        "INSERT INTO supplier_batches(supplier, batch_no, material_id) VALUES (?,?,?)",
        (supplier, batch_no, material_id))
    return cur.lastrowid


def _container(conn, code):
    row = conn.execute("SELECT * FROM containers WHERE code=?", (code,)).fetchone()
    if row is None:
        raise ApiError(404, "no_container", {"container_code": code})
    return row


def _ensure_free_code(conn, code):
    if not isinstance(code, str) or not code:
        raise ApiError(400, "bad_container_code", {"container_code": code})
    if conn.execute("SELECT 1 FROM containers WHERE code=?", (code,)).fetchone():
        raise ApiError(409, "container_code_reused", {"container_code": code})


def _batch_active_recalls(conn, batch_id):
    return [r["name"] for r in conn.execute(
        "SELECT r.name FROM recalls r"
        " JOIN supplier_batches b ON b.supplier=r.supplier AND b.batch_no=r.batch_no"
        " WHERE b.id=? AND r.active=1 ORDER BY r.id", (batch_id,)).fetchall()]


def _recompute_quarantine(conn, code):
    """Recompute the quarantine flag of one container from current active
    recalls and its provenance; emit an event on every flag transition."""
    before = conn.execute("SELECT quarantined FROM containers WHERE code=?",
                          (code,)).fetchone()["quarantined"]
    reasons = {name for src in conn.execute(
        "SELECT batch_id FROM container_sources WHERE container_code=?", (code,)).fetchall()
        for name in _batch_active_recalls(conn, src["batch_id"])}
    after = 1 if reasons else 0
    if after != before:
        conn.execute("UPDATE containers SET quarantined=? WHERE code=?", (after, code))
        _event(conn, "quarantine" if after else "unquarantine",
               {"container_code": code, "quarantined": after,
                "reasons": sorted(reasons)})
    return after


def _container_sources(conn, code):
    return [dict(r) for r in conn.execute(
        "SELECT cs.batch_id, b.supplier, b.batch_no, b.material_id, cs.grams"
        " FROM container_sources cs JOIN supplier_batches b ON b.id=cs.batch_id"
        " WHERE cs.container_code=? ORDER BY cs.batch_id", (code,)).fetchall()]


def _voucher_sources(conn, voucher_id):
    return [dict(r) for r in conn.execute(
        "SELECT vs.batch_id, b.supplier, b.batch_no, b.material_id, vs.grams"
        " FROM voucher_sources vs JOIN supplier_batches b ON b.id=vs.batch_id"
        " WHERE vs.voucher_id=? ORDER BY vs.batch_id", (voucher_id,)).fetchall()]


def _source_recall_names(conn, rows):
    names = set()
    for r in rows:
        names.update(_batch_active_recalls(conn, r["batch_id"]))
    return sorted(names)


# ---------------------------------------------------------------- inbound

def _inbound_tx(conn, b):
    supplier, batch_no = b["supplier"], b["batch_no"]
    material_id = _pos_int(b["material_id"], "material_id")
    grams = _pos_int(b["grams"], "grams")
    code = b["container_code"]
    _ensure_free_code(conn, code)
    if conn.execute("SELECT 1 FROM materials WHERE id=?", (material_id,)).fetchone() is None:
        raise ApiError(404, "no_material", {"material_id": material_id})
    batch_id = _get_or_create_batch(conn, supplier, batch_no, material_id)
    conn.execute(
        "INSERT INTO containers(code, material_id, holder, balance, created_at)"
        " VALUES (?,?,?,?,?)",
        (code, material_id, WAREHOUSE, grams, _now_iso()))
    conn.execute(
        "INSERT INTO container_sources(container_code, batch_id, grams) VALUES (?,?,?)",
        (code, batch_id, grams))
    quarantined = _recompute_quarantine(conn, code)
    _event(conn, "inbound", {
        "container_code": code, "material_id": material_id, "grams": grams,
        "supplier": supplier, "batch_no": batch_no, "batch_id": batch_id,
        "holder": WAREHOUSE, "quarantined": quarantined})
    from . import transfer
    bottle_guid = None
    if transfer.site_id_or_none(conn) is not None:
        bottle_guid = transfer.ensure_bottle_guid(conn, code)
    return {"container_code": code, "batch_id": batch_id, "balance": grams,
            "holder": WAREHOUSE, "quarantined": bool(quarantined),
            "bottle_guid": bottle_guid}


def inbound(conn, body):
    return run_idempotent(conn, "inbound", body, lambda c: _inbound_tx(c, body))


# ---------------------------------------------------------------- split / mix

def _mix_tx(conn, b):
    new_code = b["new_container_code"]
    _ensure_free_code(conn, new_code)
    inputs = b.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        raise ApiError(400, "bad_inputs", {"inputs": inputs})
    holder, material_id = None, None
    parsed, total = [], 0
    for item in inputs:
        code = item["container_code"]
        take = _pos_int(item["grams"], "grams")
        c = _container(conn, code)
        if c["quarantined"]:
            raise ApiError(409, "container_quarantined", {"container_code": code})
        if c["disposition"] != "local":
            raise ApiError(409, "container_in_transfer", {
                "container_code": code, "disposition": c["disposition"],
                "transfer_no": c["transfer_no"]})
        if holder is None:
            holder, material_id = c["holder"], c["material_id"]
        elif c["holder"] != holder or c["material_id"] != material_id:
            raise ApiError(409, "input_not_same_holder_or_material", {
                "container_code": code, "expected_holder": holder,
                "expected_material_id": material_id})
        if take > c["balance"]:
            raise ApiError(409, "insufficient_balance", {
                "container_code": code, "balance": c["balance"], "requested": take})
        parsed.append((code, take))
        total += take
    # all inputs share holder + material; draw provenance per input container
    merged = {}
    for code, take in parsed:
        srcs = conn.execute(
            "SELECT batch_id, grams FROM container_sources"
            " WHERE container_code=? ORDER BY batch_id", (code,)).fetchall()
        alloc = _largest_remainder(take, [s["grams"] for s in srcs])
        for s, g in zip(srcs, alloc):
            merged.setdefault(s["batch_id"], 0)
            merged[s["batch_id"]] += g  # zero-gram rows are still inserted below
            # leftovers keep the same sources, with grams reduced by the draw
            conn.execute(
                "UPDATE container_sources SET grams=grams-?"
                " WHERE container_code=? AND batch_id=?", (g, code, s["batch_id"]))
        conn.execute("UPDATE containers SET balance=balance-? WHERE code=?", (take, code))
    conn.execute(
        "INSERT INTO containers(code, material_id, holder, balance, created_at)"
        " VALUES (?,?,?,?,?)",
        (new_code, material_id, holder, total, _now_iso()))
    for batch_id, g in sorted(merged.items()):
        conn.execute(
            "INSERT INTO container_sources(container_code, batch_id, grams) VALUES (?,?,?)",
            (new_code, batch_id, g))
    quarantined = _recompute_quarantine(conn, new_code)
    from . import transfer
    bottle_guid = None
    if transfer.site_id_or_none(conn) is not None:
        bottle_guid = transfer.ensure_bottle_guid(conn, new_code)
    _event(conn, "mix", {
        "new_container_code": new_code, "material_id": material_id,
        "holder": holder, "grams": total,
        "inputs": [{"container_code": code, "grams": take} for code, take in parsed],
        "sources": [{"batch_id": bid, "grams": g} for bid, g in sorted(merged.items())],
        "quarantined": bool(quarantined)})
    return {"new_container_code": new_code, "balance": total, "holder": holder,
            "material_id": material_id, "quarantined": bool(quarantined),
            "bottle_guid": bottle_guid,
            "sources": _container_sources(conn, new_code)}


def mix(conn, body):
    return run_idempotent(conn, "mix", body, lambda c: _mix_tx(c, body))


# ---------------------------------------------------------------- issue / return

def _issue_tx(conn, b):
    code, crew = b["container_code"], b["crew"]
    c = _container(conn, code)
    if c["quarantined"]:
        raise ApiError(409, "container_quarantined", {"container_code": code})
    if c["disposition"] != "local":
        raise ApiError(409, "container_in_transfer", {
            "container_code": code, "disposition": c["disposition"],
            "transfer_no": c["transfer_no"]})
    if c["holder"] != WAREHOUSE:
        raise ApiError(409, "not_in_warehouse",
                       {"container_code": code, "holder": c["holder"]})
    if c["balance"] <= 0:
        raise ApiError(409, "empty_container", {"container_code": code})
    conn.execute("UPDATE containers SET holder=? WHERE code=?", (crew, code))
    _event(conn, "issue", {"container_code": code, "crew": crew,
                           "balance": c["balance"]})
    return {"container_code": code, "holder": crew, "balance": c["balance"]}


def issue(conn, body):
    return run_idempotent(conn, "issue", body, lambda c: _issue_tx(c, body))


def _return_container_tx(conn, b):
    code, crew = b["container_code"], b["crew"]
    c = _container(conn, code)
    if c["holder"] == WAREHOUSE:
        raise ApiError(409, "already_in_warehouse", {"container_code": code})
    if c["holder"] != crew:
        raise ApiError(403, "not_container_holder",
                       {"container_code": code, "holder": c["holder"], "crew": crew})
    # returns stay allowed (and stay quarantined) under an active recall
    conn.execute("UPDATE containers SET holder=? WHERE code=?", (WAREHOUSE, code))
    quarantined = _recompute_quarantine(conn, code)
    _event(conn, "return", {"container_code": code, "crew": crew,
                            "balance": c["balance"], "quarantined": bool(quarantined)})
    return {"container_code": code, "holder": WAREHOUSE,
            "balance": c["balance"], "quarantined": bool(quarantined)}


def return_container(conn, body):
    return run_idempotent(conn, "return", body,
                          lambda c: _return_container_tx(c, body))


# ---------------------------------------------------------------- vouchers

def _draw_voucher_tx(conn, b):
    crew = b["crew"]
    layer_id = _pos_int(b["layer_id"], "layer_id")
    material_id = _pos_int(b["material_id"], "material_id")
    grams = _pos_int(b["grams"], "grams")
    layer = conn.execute("SELECT * FROM layers WHERE id=?", (layer_id,)).fetchone()
    if layer is None:
        raise ApiError(404, "no_layer", {"layer_id": layer_id})
    if not layer["traceable"]:
        raise ApiError(409, "layer_not_traceable", {"layer_id": layer_id})
    if layer["status"] == "done":
        raise ApiError(409, "already_done", {"layer_id": layer_id})
    if layer["status"] == "repair":
        # a stripped traceable layer: the responsible repair crew may draw a
        # fresh, repair-only voucher against the same planned layer
        from . import repairs
        rl = conn.execute(
            "SELECT * FROM repair_layers WHERE layer_id=? AND status='stripped'"
            " ORDER BY repair_id LIMIT 1", (layer_id,)).fetchone()
        if rl is None:
            raise ApiError(409, "layer_not_in_open_repair", {"layer_id": layer_id})
        repair = conn.execute("SELECT * FROM repairs WHERE id=?",
                              (rl["repair_id"],)).fetchone()
        if repair["crew"] != crew:
            raise ApiError(403, "not_repair_crew",
                           {"layer_id": layer_id, "repair_crew": repair["crew"]})
    elif layer["claimed_by"] != crew:
        raise ApiError(403, "layer_not_claimed_by_crew",
                       {"layer_id": layer_id, "claimed_by": layer["claimed_by"]})
    if material_id not in json.loads(layer["materials"]):
        raise ApiError(400, "material_not_allowed", {"material_id": material_id})
    open_one = conn.execute(
        "SELECT 1 FROM vouchers WHERE layer_id=? AND status='open'",
        (layer_id,)).fetchone()
    if open_one is not None:
        raise ApiError(409, "voucher_open", {"layer_id": layer_id})
    codes = b.get("container_codes")
    if not isinstance(codes, list) or not codes:
        raise ApiError(400, "bad_container_codes", {"container_codes": codes})
    containers, available = [], 0
    for code in codes:
        c = _container(conn, code)
        if c["quarantined"]:
            raise ApiError(409, "container_quarantined", {"container_code": code})
        if c["disposition"] != "local":
            raise ApiError(409, "container_in_transfer", {
                "container_code": code, "disposition": c["disposition"],
                "transfer_no": c["transfer_no"]})
        if c["holder"] != crew:
            raise ApiError(403, "not_container_holder",
                           {"container_code": code, "holder": c["holder"], "crew": crew})
        if c["material_id"] != material_id:
            raise ApiError(409, "material_mismatch",
                           {"container_code": code, "material_id": c["material_id"]})
        if c["balance"] <= 0:
            raise ApiError(409, "empty_container", {"container_code": code})
        containers.append(c)
        available += c["balance"]
    if available < grams:
        raise ApiError(409, "insufficient_balance",
                       {"available": available, "requested": grams})
    # integer split of the draw across the chosen containers (largest remainder
    # on current balances), then per-container provenance allocation
    takes = _largest_remainder(grams, [c["balance"] for c in containers])
    snapshot, deductions = {}, []
    for c, take in zip(containers, takes):
        if take == 0:
            continue
        srcs = conn.execute(
            "SELECT batch_id, grams FROM container_sources"
            " WHERE container_code=? ORDER BY batch_id", (c["code"],)).fetchall()
        alloc = _largest_remainder(take, [s["grams"] for s in srcs])
        for s, g in zip(srcs, alloc):
            snapshot.setdefault(s["batch_id"], 0)
            snapshot[s["batch_id"]] += g
            conn.execute(
                "UPDATE container_sources SET grams=grams-?"
                " WHERE container_code=? AND batch_id=?", (g, c["code"], s["batch_id"]))
        conn.execute("UPDATE containers SET balance=balance-? WHERE code=?",
                     (take, c["code"]))
        deductions.append({"container_code": c["code"], "grams": take})
    vid = conn.execute(
        "INSERT INTO vouchers(crew, layer_id, material_id, grams, status, created_at)"
        " VALUES (?,?,?,?,'open',?)",
        (crew, layer_id, material_id, grams, _now_iso())).lastrowid
    for batch_id, g in sorted(snapshot.items()):
        conn.execute(
            "INSERT INTO voucher_sources(voucher_id, batch_id, grams) VALUES (?,?,?)",
            (vid, batch_id, g))
    _event(conn, "voucher_draw", {
        "voucher_id": vid, "crew": crew, "layer_id": layer_id,
        "material_id": material_id, "grams": grams, "deductions": deductions,
        "sources": [{"batch_id": bid, "grams": g} for bid, g in sorted(snapshot.items())]})
    return {"voucher_id": vid, "status": "open", "crew": crew,
            "layer_id": layer_id, "material_id": material_id, "grams": grams,
            "deductions": deductions, "sources": _voucher_sources(conn, vid)}


def draw_voucher(conn, body):
    return run_idempotent(conn, "voucher_draw", body,
                          lambda c: _draw_voucher_tx(c, body))


def check_voucher_tx(conn, voucher_id, crew, layer_id, material_id):
    """Validate the pending voucher a traceable report claims to settle."""
    v = conn.execute("SELECT * FROM vouchers WHERE id=?", (voucher_id,)).fetchone()
    if v is None:
        raise ApiError(404, "no_voucher", {"voucher_id": voucher_id})
    if v["status"] != "open":
        raise ApiError(409, "voucher_not_open",
                       {"voucher_id": voucher_id, "status": v["status"]})
    if v["crew"] != crew:
        raise ApiError(403, "not_voucher_owner", {"voucher_id": voucher_id, "crew": crew})
    if v["layer_id"] != layer_id:
        raise ApiError(409, "voucher_layer_mismatch",
                       {"voucher_id": voucher_id, "layer_id": layer_id})
    if v["material_id"] != material_id:
        raise ApiError(409, "voucher_material_mismatch",
                       {"voucher_id": voucher_id, "material_id": material_id})
    return v


def settle_voucher_tx(conn, voucher, report_id):
    """Called inside the report transaction after the report row is inserted."""
    conn.execute("UPDATE vouchers SET status='settled', report_id=? WHERE id=?",
                 (report_id, voucher["id"]))
    sources = _voucher_sources(conn, voucher["id"])
    reinspect = bool(_source_recall_names(conn, sources))
    _event(conn, "voucher_settle", {
        "voucher_id": voucher["id"], "report_id": report_id,
        "layer_id": voucher["layer_id"], "reinspect": reinspect,
        "active_recalls": _source_recall_names(conn, sources)})
    return reinspect


def _return_voucher_tx(conn, voucher_id, b):
    crew = b["crew"]
    new_code = b["new_container_code"]
    v = conn.execute("SELECT * FROM vouchers WHERE id=?", (voucher_id,)).fetchone()
    if v is None:
        raise ApiError(404, "no_voucher", {"voucher_id": voucher_id})
    if v["status"] != "open":
        raise ApiError(409, "voucher_not_open",
                       {"voucher_id": voucher_id, "status": v["status"]})
    if v["crew"] != crew:
        raise ApiError(403, "not_voucher_owner",
                       {"voucher_id": voucher_id, "crew": crew})
    _ensure_free_code(conn, new_code)
    sources = _voucher_sources(conn, voucher_id)
    conn.execute(
        "INSERT INTO containers(code, material_id, holder, balance, created_at)"
        " VALUES (?,?,?,?,?)",
        (new_code, v["material_id"], WAREHOUSE, v["grams"], _now_iso()))
    for s in sources:  # keep original provenance, including zero-gram rows
        conn.execute(
            "INSERT INTO container_sources(container_code, batch_id, grams) VALUES (?,?,?)",
            (new_code, s["batch_id"], s["grams"]))
    quarantined = _recompute_quarantine(conn, new_code)
    conn.execute("UPDATE vouchers SET status='returned', container_code=? WHERE id=?",
                 (new_code, voucher_id))
    from . import transfer
    bottle_guid = None
    if transfer.site_id_or_none(conn) is not None:
        bottle_guid = transfer.ensure_bottle_guid(conn, new_code)
    _event(conn, "voucher_return", {
        "voucher_id": voucher_id, "new_container_code": new_code,
        "grams": v["grams"], "quarantined": bool(quarantined),
        "sources": [{"batch_id": s["batch_id"], "grams": s["grams"]} for s in sources]})
    return {"voucher_id": voucher_id, "status": "returned",
            "new_container_code": new_code, "holder": WAREHOUSE,
            "balance": v["grams"], "quarantined": bool(quarantined),
            "bottle_guid": bottle_guid,
            "sources": sources}


def return_voucher(conn, voucher_id, body):
    return run_idempotent(
        conn, "voucher_return", body,
        lambda c: _return_voucher_tx(c, voucher_id, body))


# ---------------------------------------------------------------- report entry

def report_dispatch(conn, body, layer_id):
    """Traceable reports (and any report carrying a voucher) go through the
    request-number idempotent path and settle the voucher atomically; plain
    layers keep using the legacy entry and stay untraced."""
    layer = conn.execute("SELECT * FROM layers WHERE id=?", (layer_id,)).fetchone()
    if layer is None:
        raise ApiError(404, "no_layer", {"layer_id": layer_id})
    traced = bool(layer["traceable"]) or body.get("voucher_id") is not None
    repair_layer = layer["status"] == "repair"
    if not traced and not repair_layer:
        return core.report_layer(
            conn, layer_id, body["crew"], body["start"], body["end"],
            body["material_id"])
    # traceable reports, voucher-bearing reports and repair re-coats all use
    # the request-number idempotent path and settle atomically
    return run_idempotent(conn, "trace_report", body, lambda c: core._report_layer_tx(
        c, layer_id, body["crew"], body["start"], body["end"],
        body["material_id"], body.get("voucher_id")))


# ---------------------------------------------------------------- recalls

def _start_recall_tx(conn, b):
    name, inspector = b["name"], b["inspector"]
    supplier, batch_no = b["supplier"], b["batch_no"]
    batch = conn.execute(
        "SELECT * FROM supplier_batches WHERE supplier=? AND batch_no=?",
        (supplier, batch_no)).fetchone()
    if batch is None:
        raise ApiError(404, "no_batch", {"supplier": supplier, "batch_no": batch_no})
    try:
        rid = conn.execute(
            "INSERT INTO recalls(name, supplier, batch_no, inspector, active, created_at)"
            " VALUES (?,?,?,? ,1,?)",
            (name, supplier, batch_no, inspector, _now_iso())).lastrowid
    except sqlite3.IntegrityError:
        raise ApiError(409, "recall_name_exists", {"name": name})
    codes = [r["container_code"] for r in conn.execute(
        "SELECT DISTINCT container_code FROM container_sources WHERE batch_id=?",
        (batch["id"],)).fetchall()]
    for code in codes:
        _recompute_quarantine(conn, code)
    _event(conn, "recall_start", {"recall_id": rid, "name": name,
                                  "supplier": supplier, "batch_no": batch_no,
                                  "inspector": inspector})
    return {"recall_id": rid, "name": name, "active": True,
            "supplier": supplier, "batch_no": batch_no,
            "quarantined_containers": codes}


def start_recall(conn, body):
    return run_idempotent(conn, "recall_start", body,
                          lambda c: _start_recall_tx(c, body))


def _lift_recall_tx(conn, recall_id, b):
    r = conn.execute("SELECT * FROM recalls WHERE id=?", (recall_id,)).fetchone()
    if r is None:
        raise ApiError(404, "no_recall", {"recall_id": recall_id})
    if not r["active"]:
        raise ApiError(409, "recall_not_active", {"recall_id": recall_id})
    conn.execute("UPDATE recalls SET active=0, lifted_at=? WHERE id=?",
                 (_now_iso(), recall_id))
    # objects may stay blocked if they still hit another active recall
    codes = [row["container_code"] for row in conn.execute(
        "SELECT DISTINCT container_code FROM container_sources cs"
        " JOIN supplier_batches b ON b.id=cs.batch_id"
        " WHERE b.supplier=? AND b.batch_no=?",
        (r["supplier"], r["batch_no"])).fetchall()]
    for code in codes:
        _recompute_quarantine(conn, code)
    _event(conn, "recall_lift", {"recall_id": recall_id, "name": r["name"],
                                 "inspector": b.get("inspector")})
    return {"recall_id": recall_id, "name": r["name"], "active": False}


def lift_recall(conn, recall_id, body):
    return run_idempotent(conn, "recall_lift", body,
                          lambda c: _lift_recall_tx(c, recall_id, body))


# ---------------------------------------------------------------- queries

def list_containers(conn, holder=None, quarantined=None, disposition=None):
    sql = "SELECT * FROM containers WHERE 1=1"
    args = []
    if holder is not None:
        sql += " AND holder=?"
        args.append(holder)
    if quarantined is not None:
        sql += " AND quarantined=?"
        args.append(1 if quarantined else 0)
    if disposition is not None:
        sql += " AND disposition=?"
        args.append(disposition)
    out = []
    for r in conn.execute(sql + " ORDER BY code", args).fetchall():
        item = dict(r)
        item["quarantined"] = bool(item["quarantined"])
        srcs = _container_sources(conn, r["code"])
        item["sources"] = srcs
        item["active_recalls"] = _source_recall_names(conn, srcs)
        out.append(item)
    return {"containers": out}


def get_container(conn, code):
    c = _container(conn, code)
    item = dict(c)
    item["quarantined"] = bool(item["quarantined"])
    item["sources"] = _container_sources(conn, code)
    item["active_recalls"] = _source_recall_names(conn, item["sources"])
    return item


def list_vouchers(conn, status=None, crew=None):
    sql = "SELECT * FROM vouchers WHERE 1=1"
    args = []
    if status is not None:
        sql += " AND status=?"
        args.append(status)
    if crew is not None:
        sql += " AND crew=?"
        args.append(crew)
    out = []
    for r in conn.execute(sql + " ORDER BY id", args).fetchall():
        item = dict(r)
        srcs = _voucher_sources(conn, r["id"])
        item["sources"] = srcs
        item["active_recalls"] = _source_recall_names(conn, srcs)
        if r["status"] == "open" and item["active_recalls"]:
            item["on_site_blocked"] = True  # 现场待停用
        out.append(item)
    return {"vouchers": out}


def list_recalls(conn, active=None):
    sql = "SELECT * FROM recalls WHERE 1=1"
    args = []
    if active is not None:
        sql += " AND active=?"
        args.append(1 if active else 0)
    return {"recalls": [dict(r) for r in
                        conn.execute(sql + " ORDER BY id", args).fetchall()]}


def recall_detail(conn, recall_id):
    r = conn.execute("SELECT * FROM recalls WHERE id=?", (recall_id,)).fetchone()
    if r is None:
        raise ApiError(404, "no_recall", {"recall_id": recall_id})
    batch = conn.execute(
        "SELECT * FROM supplier_batches WHERE supplier=? AND batch_no=?",
        (r["supplier"], r["batch_no"])).fetchone()
    batch_id = batch["id"] if batch else None

    containers = []
    if batch_id is not None:
        for c in conn.execute(
                "SELECT c.* FROM containers c JOIN container_sources cs"
                " ON cs.container_code=c.code WHERE cs.batch_id=?"
                " GROUP BY c.code ORDER BY c.code", (batch_id,)).fetchall():
            item = dict(c)
            item["quarantined"] = bool(item["quarantined"])
            item["sources"] = _container_sources(conn, c["code"])
            containers.append(item)

    open_vouchers = []
    if batch_id is not None:
        for v in conn.execute(
                "SELECT v.* FROM vouchers v JOIN voucher_sources vs"
                " ON vs.voucher_id=v.id WHERE vs.batch_id=? AND v.status='open'"
                " GROUP BY v.id ORDER BY v.id", (batch_id,)).fetchall():
            item = dict(v)
            item["sources"] = _voucher_sources(conn, v["id"])
            open_vouchers.append(item)

    coated = []
    if batch_id is not None:
        for v in conn.execute(
                "SELECT v.* FROM vouchers v JOIN voucher_sources vs"
                " ON vs.voucher_id=v.id WHERE vs.batch_id=?"
                " AND v.status='settled' GROUP BY v.id ORDER BY v.id",
                (batch_id,)).fetchall():
            layer = conn.execute("SELECT * FROM layers WHERE id=?",
                                 (v["layer_id"],)).fetchone()
            rep = conn.execute("SELECT * FROM reports WHERE id=?",
                               (v["report_id"],)).fetchone()
            coated.append({
                "voucher_id": v["id"], "layer_id": v["layer_id"],
                "x": layer["x"], "y": layer["y"], "label": layer["label"],
                "report_id": v["report_id"],
                "on_wall": bool(rep["on_wall"]),
                "stripped_by_repair_id":
                    rep["repair_id"] if not rep["on_wall"] else None,
                "report": None if rep is None else {
                    "crew": rep["crew"], "start_min": rep["start_min"],
                    "end_min": rep["end_min"], "material_id": rep["material_id"],
                    "corrected": bool(rep["corrected"]),
                    "kind": rep["kind"]},
                "reinspect": bool(rep["on_wall"]),
                "sources": _voucher_sources(conn, v["id"])})
    return {"recall": dict(r), "batch_id": batch_id,
            "containers": containers,
            "open_vouchers": open_vouchers,        # 现场待停用
            "coated_layers": coated}               # 已实涂墙层和原报告


def reinspection_list(conn):
    """Coated layers whose fixed material sources hit any active recall and
    that are still on the wall (stripped historical actuals are excluded)."""
    rows = conn.execute(
        "SELECT DISTINCT v.id voucher_id, v.layer_id, v.report_id FROM vouchers v"
        " JOIN voucher_sources vs ON vs.voucher_id=v.id"
        " JOIN supplier_batches b ON b.id=vs.batch_id"
        " JOIN recalls r ON r.supplier=b.supplier AND r.batch_no=b.batch_no"
        " JOIN reports rp ON rp.id=v.report_id"
        " WHERE r.active=1 AND v.status='settled' AND rp.on_wall=1"
        " ORDER BY v.id").fetchall()
    out = []
    for row in rows:
        layer = conn.execute("SELECT * FROM layers WHERE id=?",
                             (row["layer_id"],)).fetchone()
        rep = conn.execute("SELECT * FROM reports WHERE id=?",
                           (row["report_id"],)).fetchone()
        srcs = _voucher_sources(conn, row["voucher_id"])
        out.append({
            "voucher_id": row["voucher_id"], "layer_id": row["layer_id"],
            "x": layer["x"], "y": layer["y"], "label": layer["label"],
            "report_id": row["report_id"],
            "report": None if rep is None else {
                "crew": rep["crew"], "start_min": rep["start_min"],
                "end_min": rep["end_min"], "material_id": rep["material_id"],
                "corrected": bool(rep["corrected"])},
            "active_recalls": _source_recall_names(conn, srcs),
            "sources": srcs})
    return {"layers": out}


def ledger(conn, limit=200):
    rows = conn.execute(
        "SELECT * FROM stock_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    events = []
    for r in reversed(rows):
        item = dict(r)
        item["detail"] = json.loads(item["detail"])
        events.append(item)
    return {"events": events}


def reconcile(conn):
    """Replay the append-only ledger and verify it reproduces the current
    balances/holders, that no balance ever went negative, that quarantine
    flags match the active recalls, and that vouchers ended consistently."""
    problems = []
    state = {}
    site_row = conn.execute(
        "SELECT * FROM site_config WHERE id=1").fetchone()
    for ev in conn.execute("SELECT * FROM stock_events ORDER BY id").fetchall():
        d = json.loads(ev["detail"])
        kind = ev["kind"]
        if kind == "inbound":
            state[d["container_code"]] = {"balance": d["grams"], "holder": d["holder"]}
        elif kind == "migration_seed":
            # replay baseline for a container that predates the ledger
            state[d["container_code"]] = {
                "balance": d["balance"], "holder": d["holder"],
                "disposition": d.get("disposition", "local")}
        elif kind == "mix":
            for inp in d["inputs"]:
                st = state.get(inp["container_code"])
                if st is None:
                    problems.append({"event": ev["id"], "code": "unknown_container",
                                     "container_code": inp["container_code"]})
                    continue
                st["balance"] -= inp["grams"]
                if st["balance"] < 0:
                    problems.append({"event": ev["id"], "code": "negative_balance",
                                     "container_code": inp["container_code"]})
            state[d["new_container_code"]] = {"balance": d["grams"], "holder": d["holder"]}
        elif kind == "issue":
            state[d["container_code"]]["holder"] = d["crew"]
        elif kind == "return":
            state[d["container_code"]]["holder"] = WAREHOUSE
        elif kind == "voucher_draw":
            for dec in d["deductions"]:
                st = state.get(dec["container_code"])
                if st is None:
                    problems.append({"event": ev["id"], "code": "unknown_container",
                                     "container_code": dec["container_code"]})
                    continue
                st["balance"] -= dec["grams"]
                if st["balance"] < 0:
                    problems.append({"event": ev["id"], "code": "negative_balance",
                                     "container_code": dec["container_code"]})
        elif kind == "voucher_return":
            state[d["new_container_code"]] = {"balance": d["grams"], "holder": WAREHOUSE}
        elif kind == "transfer_ship":
            st = state.setdefault(d["container_code"],
                                  {"balance": None, "holder": WAREHOUSE})
            st["disposition"] = "transfer_out"
        elif kind == "transfer_accept":
            st = state.get(d["container_code"])
            if st is not None:
                st["disposition"] = "transferred"
        elif kind == "transfer_reject":
            st = state.get(d["container_code"])
            if st is not None:
                st["disposition"] = "transfer_out"
        elif kind == "transfer_return":
            st = state.get(d["container_code"])
            if st is not None:
                st["disposition"] = "local"
        elif kind == "transfer_receive":
            # a received bottle enters this site's warehouse under its local code
            state[d["container_code"]] = {
                "balance": d["grams"], "holder": WAREHOUSE, "disposition": "local"}

    for c in conn.execute("SELECT * FROM containers").fetchall():
        st = state.get(c["code"])
        if st is None:
            problems.append({"code": "missing_ledger_state", "container_code": c["code"]})
            continue
        if st["balance"] != c["balance"]:
            problems.append({"code": "balance_mismatch", "container_code": c["code"],
                             "ledger": st["balance"], "stored": c["balance"]})
        if st["holder"] != c["holder"]:
            problems.append({"code": "holder_mismatch", "container_code": c["code"],
                             "ledger": st["holder"], "stored": c["holder"]})
        if "disposition" in st and st["disposition"] != c["disposition"]:
            problems.append({"code": "disposition_mismatch",
                             "container_code": c["code"],
                             "ledger": st["disposition"], "stored": c["disposition"]})
        if c["disposition"] == "transfer_out" and not c["transfer_no"]:
            problems.append({"code": "shipped_without_transfer",
                             "container_code": c["code"]})
        if site_row is not None and not c["bottle_guid"]:
            problems.append({"code": "missing_bottle_identity",
                             "container_code": c["code"]})
        srcs = _container_sources(conn, c["code"])
        expected_q = 1 if _source_recall_names(conn, srcs) else 0
        if expected_q != c["quarantined"]:
            problems.append({"code": "quarantine_mismatch",
                             "container_code": c["code"], "stored": c["quarantined"],
                             "expected": expected_q})
        if not srcs:
            problems.append({"code": "no_provenance", "container_code": c["code"]})

    if site_row is not None:
        site_id = site_row["site_id"]
        # every transfer lock must agree with the container disposition
        for tb in conn.execute(
                "SELECT tb.*, c.disposition c_disp FROM transfer_bottles tb"
                " LEFT JOIN containers c ON c.code=tb.container_code").fetchall():
            if tb["status"] in ("in_transit", "rejected"):
                if tb["c_disp"] != "transfer_out":
                    problems.append({"code": "transfer_lock_mismatch",
                                     "transfer_no": tb["transfer_no"],
                                     "container_code": tb["container_code"],
                                     "stored": tb["c_disp"]})
            elif tb["status"] == "accepted":
                if tb["c_disp"] != "transferred":
                    problems.append({"code": "transfer_lock_mismatch",
                                     "transfer_no": tb["transfer_no"],
                                     "container_code": tb["container_code"],
                                     "stored": tb["c_disp"]})
            elif tb["status"] == "returned":
                if tb["c_disp"] != "local":
                    problems.append({"code": "transfer_lock_mismatch",
                                     "transfer_no": tb["transfer_no"],
                                     "container_code": tb["container_code"],
                                     "stored": tb["c_disp"]})
        # each local bottle identity has an alias row for this site
        for c in conn.execute(
                "SELECT code, bottle_guid FROM containers"
                " WHERE bottle_guid IS NOT NULL").fetchall():
            alias = conn.execute(
                "SELECT 1 FROM bottle_aliases WHERE bottle_guid=? AND site_id=?",
                (c["bottle_guid"], site_id)).fetchone()
            if alias is None:
                problems.append({"code": "missing_bottle_alias",
                                 "container_code": c["code"],
                                 "bottle_guid": c["bottle_guid"]})
        # receiver-side accepted bottles must exist locally as warehouse stock
        for rb in conn.execute(
                "SELECT * FROM transfer_receipt_bottles WHERE status='accepted'").fetchall():
            c = conn.execute(
                "SELECT * FROM containers WHERE code=?",
                (rb["local_container_code"],)).fetchone()
            if c is None or c["balance"] != rb["grams"] or c["holder"] != WAREHOUSE:
                problems.append({"code": "accepted_bottle_not_in_stock",
                                 "transfer_no": rb["transfer_no"],
                                 "bottle_guid": rb["bottle_guid"]})

    for v in conn.execute("SELECT * FROM vouchers").fetchall():
        if v["status"] == "settled":
            rep = conn.execute("SELECT 1 FROM reports WHERE id=?",
                               (v["report_id"],)).fetchone()
            if rep is None:
                problems.append({"code": "settled_without_report", "voucher_id": v["id"]})
        elif v["status"] == "returned":
            c = conn.execute("SELECT 1 FROM containers WHERE code=?",
                             (v["container_code"],)).fetchone()
            if c is None:
                problems.append({"code": "returned_without_container",
                                 "voucher_id": v["id"]})
    return {"ok": not problems, "problems": problems,
            "containers": conn.execute("SELECT COUNT(*) n FROM containers").fetchone()["n"],
            "events": conn.execute("SELECT COUNT(*) n FROM stock_events").fetchone()["n"]}
