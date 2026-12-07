"""Cross-site whole-bottle transfer between independently run warehouses.

The sites never share storage or an online coordinator: the whole protocol is
carried by JSON handover files copied with the physical goods. Two file types
exist, both self-describing by business identity (material *name*, supplier and
batch number -- never local autoincrement ids) and protected by a content hash:

  * manifest ("mural.transfer.manifest"): sender -> receiver, one dispatch with
    each bottle's physical identity, actual grams, material and every source
    supplier batch with its grams;
  * result   ("mural.transfer.result"):   receiver -> sender, per-bottle
    accepted/rejected decisions across as many rounds as needed.

Physical identity
  Every bottle gets a globally recognizable ``bottle_guid`` at its first
  registration (``"<origin-site>:<local-container-code>"``). Local container
  codes may collide between sites; ``bottle_aliases`` keeps the local query path
  plus the cross-site correspondence, and the guid follows the bottle through
  re-coding, third-site hops, rejection and return.

Safety properties
  * a shipped bottle is locked at the sender: no split, issue, voucher draw or
    second dispatch until it is accepted away or physically returned;
  * the sender can never unilaterally cancel a shipment; rejected bottles come
    back only after the receiver's persisted rejection (proof it never entered
    usable stock there) and a truthful return registration;
  * repeated / out-of-order files and restarts collapse onto the recorded state
    (idempotent), content or destination conflicts are rejected outright, and an
    old file can never resurrect stock that was consumed or moved on.
"""
import json

from . import stock
from .core import ApiError, _now_iso

MANIFEST_TYPE = "mural.transfer.manifest"
RESULT_TYPE = "mural.transfer.result"
FILE_VERSION = 1

# sender-side per-bottle states
ST_IN_TRANSIT = "in_transit"
ST_ACCEPTED = "accepted"
ST_REJECTED = "rejected"
ST_RETURNED = "returned"
# receiver-side per-bottle states
ST_PENDING = "pending"

# container.disposition values
DISP_LOCAL = "local"             # usable at this site
DISP_OUT = "transfer_out"        # shipped, decision pending or rejected awaiting return
DISP_TRANSFERRED = "transferred" # accepted by another site; history row only


# ---------------------------------------------------------------- helpers

def _file_hash(obj):
    """Content hash of a handover file, excluding the embedded hash itself."""
    stripped = {k: v for k, v in obj.items() if k != "content_hash"}
    return stock._canonical_hash(stripped)


def _with_hash(obj):
    out = dict(obj)
    out["content_hash"] = _file_hash(obj)
    return out


def _verify_hash(file_obj):
    h = file_obj.get("content_hash")
    if not isinstance(h, str) or not h or _file_hash(file_obj) != h:
        raise ApiError(409, "transfer_file_hash_mismatch",
                       {"transfer_no": file_obj.get("transfer_no")})
    return h


def _site_id(conn):
    row = conn.execute("SELECT site_id FROM site_config WHERE id=1").fetchone()
    if row is None:
        raise ApiError(409, "site_not_configured", {})
    return row["site_id"]


def site_id_or_none(conn):
    row = conn.execute("SELECT site_id FROM site_config WHERE id=1").fetchone()
    return row["site_id"] if row is not None else None


def _nonempty_str(value, field):
    if not isinstance(value, str) or not value:
        raise ApiError(400, "bad_transfer_field", {"field": field, "value": value})
    return value


def _grams(value, field, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 \
            or (value == 0 and not allow_zero):
        raise ApiError(400, "bad_amount", {"field": field, "value": value})
    return value


def _store_file(conn, direction, file_type, transfer_no, payload, h):
    """Persist a handover file; identical copies collapse on the hash."""
    conn.execute(
        "INSERT OR IGNORE INTO transfer_files"
        "(file_hash, direction, file_type, transfer_no, payload, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (h, direction, file_type, transfer_no,
         json.dumps(payload, ensure_ascii=False, sort_keys=True), _now_iso()))


def _stored_manifest(conn, transfer_no):
    """The exact manifest bytes exported for a dispatch (hash-stable forever)."""
    row = conn.execute(
        "SELECT payload FROM transfer_files WHERE transfer_no=? AND file_type=?"
        " AND direction='export' ORDER BY id LIMIT 1",
        (transfer_no, MANIFEST_TYPE)).fetchone()
    if row is None:
        raise ApiError(404, "no_transfer_file", {"transfer_no": transfer_no})
    return json.loads(row["payload"])


def _material_name(conn, material_id):
    row = conn.execute("SELECT name FROM materials WHERE id=?",
                       (material_id,)).fetchone()
    if row is None:
        raise ApiError(404, "no_material", {"material_id": material_id})
    return row["name"]


def _get_or_create_material_by_name(conn, name):
    row = conn.execute("SELECT id FROM materials WHERE name=?", (name,)).fetchone()
    if row is not None:
        return row["id"], False
    cur = conn.execute("INSERT INTO materials(name) VALUES (?)", (name,))
    return cur.lastrowid, True


def ensure_bottle_guid(conn, code):
    """Assign the cross-site physical identity to a locally created container.

    Called when a brand-new container enters a configured site (inbound, mix,
    voucher return). Pre-feature databases get their identities backfilled when
    the site is configured. The local container row is also registered as the
    site-local alias for the physical bottle."""
    c = conn.execute("SELECT bottle_guid FROM containers WHERE code=?",
                     (code,)).fetchone()
    if c is None:
        raise ApiError(404, "no_container", {"container_code": code})
    if c["bottle_guid"]:
        return c["bottle_guid"]
    site = _site_id(conn)
    guid = f"{site}:{code}"
    conn.execute("UPDATE containers SET bottle_guid=? WHERE code=?", (guid, code))
    _register_bottle(conn, guid, site, None, code)
    return guid


def _register_bottle(conn, guid, first_origin_site, material_name, local_code):
    """Mirror a physical bottle into the local registry, optionally with the
    local container code this site calls it."""
    row = conn.execute("SELECT 1 FROM bottles WHERE bottle_guid=?",
                       (guid,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO bottles(bottle_guid, first_origin_site, material_name, first_seen_at)"
            " VALUES (?,?,?,?)",
            (guid, first_origin_site, material_name or "", _now_iso()))
    site = _site_id(conn)
    if local_code is not None:
        conn.execute(
            "INSERT OR IGNORE INTO bottle_aliases"
            "(bottle_guid, site_id, local_container_code, created_at)"
            " VALUES (?,?,?,?)",
            (guid, site, local_code, _now_iso()))


def _bottle_snapshot(conn, code):
    """Serialise one warehouse bottle for a manifest, using business ids."""
    c = stock._container(conn, code)
    name = _material_name(conn, c["material_id"])
    srcs = stock._container_sources(conn, code)
    sources = []
    for s in srcs:
        if s["material_id"] != c["material_id"]:
            raise ApiError(409, "batch_material_conflict", {
                "container_code": code, "batch_no": s["batch_no"]})
        sources.append({"supplier": s["supplier"], "batch_no": s["batch_no"],
                        "material_name": name, "grams": s["grams"]})
    return {
        "bottle_guid": c["bottle_guid"],
        "material_name": name,
        "grams": c["balance"],
        "sources": sources,
    }


# ---------------------------------------------------------------- site config

def configure_site(conn, body):
    site_id = _nonempty_str(body.get("site_id"), "site_id")
    site_name = body.get("site_name")
    if site_name is not None and not isinstance(site_name, str):
        raise ApiError(400, "bad_transfer_field",
                       {"field": "site_name", "value": site_name})

    def _tx(conn):
        row = conn.execute("SELECT * FROM site_config WHERE id=1").fetchone()
        if row is not None:
            if row["site_id"] != site_id:
                raise ApiError(409, "site_id_conflict",
                               {"configured": row["site_id"], "requested": site_id})
            return {"site_id": site_id, "site_name": row["site_name"],
                    "replayed": True}
        conn.execute(
            "INSERT INTO site_config(id, site_id, site_name, configured_at)"
            " VALUES (1, ?, ?, ?)", (site_id, site_name, _now_iso()))
        # existing databases and containers keep working: backfill identities
        backfilled = []
        for c in conn.execute(
                "SELECT * FROM containers"
                " WHERE bottle_guid IS NULL ORDER BY code").fetchall():
            guid = f"{site_id}:{c['code']}"
            name = _material_name(conn, c["material_id"])
            conn.execute("UPDATE containers SET bottle_guid=? WHERE code=?",
                         (guid, c["code"]))
            _register_bottle(conn, guid, site_id, name, c["code"])
            # pre-feature containers predate the ledger: seed a replay baseline
            # so reconcile can still reconstruct their balance and holder
            seeded = False
            for ev in conn.execute(
                    "SELECT detail FROM stock_events WHERE kind='migration_seed'"):
                if json.loads(ev["detail"]).get("container_code") == c["code"]:
                    seeded = True
                    break
            if not seeded:
                stock._event(conn, "migration_seed", {
                    "container_code": c["code"], "bottle_guid": guid,
                    "balance": c["balance"], "holder": c["holder"],
                    "disposition": DISP_LOCAL})
            backfilled.append({"container_code": c["code"], "bottle_guid": guid})
        stock._event(conn, "site_configured",
                     {"site_id": site_id, "backfilled_bottles": backfilled})
        return {"site_id": site_id, "site_name": site_name,
                "backfilled_bottles": backfilled, "replayed": False}

    return stock.run_idempotent(conn, "site_config", body, _tx)


def get_site(conn):
    row = conn.execute("SELECT * FROM site_config WHERE id=1").fetchone()
    if row is None:
        return {"configured": False}
    return {"configured": True, "site_id": row["site_id"],
            "site_name": row["site_name"],
            "configured_at": row["configured_at"]}


# ---------------------------------------------------------------- file validation

def _validate_manifest(file_obj):
    if not isinstance(file_obj, dict) or file_obj.get("file_type") != MANIFEST_TYPE:
        raise ApiError(400, "bad_transfer_file", {"expected": MANIFEST_TYPE})
    if file_obj.get("file_version") != FILE_VERSION:
        raise ApiError(400, "unsupported_transfer_file_version",
                       {"file_version": file_obj.get("file_version")})
    no = _nonempty_str(file_obj.get("transfer_no"), "transfer_no")
    origin = _nonempty_str(file_obj.get("origin_site"), "origin_site")
    dest = _nonempty_str(file_obj.get("dest_site"), "dest_site")
    bottles = file_obj.get("bottles")
    if not isinstance(bottles, list) or not bottles:
        raise ApiError(400, "bad_transfer_file", {"field": "bottles"})
    seen = set()
    for b in bottles:
        guid = _nonempty_str(b.get("bottle_guid"), "bottle_guid")
        if guid in seen:
            raise ApiError(409, "duplicate_bottle_in_file", {"bottle_guid": guid})
        seen.add(guid)
        name = _nonempty_str(b.get("material_name"), "material_name")
        grams = _grams(b.get("grams"), "grams")
        srcs = b.get("sources")
        if not isinstance(srcs, list) or not srcs:
            raise ApiError(400, "bad_transfer_file",
                           {"bottle_guid": guid, "field": "sources"})
        total = 0
        for s in srcs:
            _nonempty_str(s.get("supplier"), "supplier")
            _nonempty_str(s.get("batch_no"), "batch_no")
            sname = _nonempty_str(s.get("material_name"), "material_name")
            g = _grams(s.get("grams"), "grams", allow_zero=True)
            # a container holds one material: a batch naming another material is
            # an explicit batch/material conflict and the whole file is refused
            if sname != name:
                raise ApiError(409, "batch_material_conflict", {
                    "bottle_guid": guid, "material_name": name,
                    "batch_no": s["batch_no"], "batch_material_name": sname})
            total += g
        if total != grams:
            raise ApiError(409, "transfer_source_grams_mismatch", {
                "bottle_guid": guid, "bottle_grams": grams, "source_grams": total})
    return no, origin, dest, bottles


def _validate_result(file_obj):
    if not isinstance(file_obj, dict) or file_obj.get("file_type") != RESULT_TYPE:
        raise ApiError(400, "bad_transfer_file", {"expected": RESULT_TYPE})
    if file_obj.get("file_version") != FILE_VERSION:
        raise ApiError(400, "unsupported_transfer_file_version",
                       {"file_version": file_obj.get("file_version")})
    no = _nonempty_str(file_obj.get("transfer_no"), "transfer_no")
    origin = _nonempty_str(file_obj.get("origin_site"), "origin_site")
    dest = _nonempty_str(file_obj.get("dest_site"), "dest_site")
    decisions = file_obj.get("bottles")
    if not isinstance(decisions, list) or not decisions:
        raise ApiError(400, "bad_transfer_file", {"field": "bottles"})
    seen = set()
    for d in decisions:
        guid = _nonempty_str(d.get("bottle_guid"), "bottle_guid")
        if guid in seen:
            raise ApiError(409, "duplicate_bottle_in_file", {"bottle_guid": guid})
        seen.add(guid)
        if d.get("action") not in ("accepted", "rejected"):
            raise ApiError(400, "bad_transfer_field",
                           {"bottle_guid": guid, "field": "action"})
        _grams(d.get("grams"), "grams")
        if d["action"] == "rejected":
            _nonempty_str(d.get("reason"), "reason")
    return no, origin, dest, decisions


# ---------------------------------------------------------------- sender: create

def create_transfer(conn, body):
    def _tx(conn):
        site = _site_id(conn)
        no = _nonempty_str(body.get("transfer_no"), "transfer_no")
        dest = _nonempty_str(body.get("dest_site"), "dest_site")
        if dest == site:
            raise ApiError(409, "transfer_same_site", {"site_id": site})
        codes = body.get("container_codes")
        if not isinstance(codes, list) or not codes:
            raise ApiError(400, "bad_transfer_field",
                           {"field": "container_codes", "value": codes})
        if len(set(codes)) != len(codes):
            raise ApiError(409, "duplicate_bottle_in_request", {"container_codes": codes})

        existing = conn.execute("SELECT * FROM transfers WHERE transfer_no=?",
                                (no,)).fetchone()
        if existing is not None:
            # same dispatch number re-submitted before any bottle is touched:
            # only an identical destination is accepted as a replay; the full
            # content is compared against the persisted manifest below
            if existing["dest_site"] != dest:
                raise ApiError(409, "transfer_content_conflict",
                               {"transfer_no": no})
            stored = _stored_manifest(conn, no)
            requested_codes = set(codes)
            stored_codes = {b["container_code"] for b in
                            conn.execute("SELECT container_code FROM transfer_bottles"
                                         " WHERE transfer_no=?", (no,)).fetchall()}
            if requested_codes != stored_codes:
                raise ApiError(409, "transfer_content_conflict",
                               {"transfer_no": no})
            return _sender_detail(conn, no, replay=True)

        chosen = []
        for code in codes:
            c = stock._container(conn, code)
            # only un-quarantined warehouse bottles with remaining stock and no
            # active dispatch are selectable
            if c["holder"] != stock.WAREHOUSE:
                raise ApiError(409, "not_in_warehouse",
                               {"container_code": code, "holder": c["holder"]})
            if c["quarantined"]:
                raise ApiError(409, "container_quarantined",
                               {"container_code": code})
            if c["balance"] <= 0:
                raise ApiError(409, "empty_container", {"container_code": code})
            if c["disposition"] != DISP_LOCAL:
                raise ApiError(409, "container_in_transfer", {
                    "container_code": code, "disposition": c["disposition"],
                    "transfer_no": c["transfer_no"]})
            guid = ensure_bottle_guid(conn, code)
            busy = conn.execute(
                "SELECT 1 FROM transfer_bottles WHERE bottle_guid=?"
                " AND status IN (?, ?)",
                (guid, ST_IN_TRANSIT, ST_REJECTED)).fetchone()
            if busy is not None:
                raise ApiError(409, "container_in_transfer",
                               {"container_code": code, "bottle_guid": guid})
            chosen.append((code, guid))

        manifest_bottles = [_bottle_snapshot(conn, code) for code, _ in chosen]
        manifest = _with_hash({
            "file_type": MANIFEST_TYPE, "file_version": FILE_VERSION,
            "transfer_no": no, "origin_site": site, "dest_site": dest,
            "created_at": _now_iso(), "bottles": manifest_bottles,
        })
        h = manifest["content_hash"]

        conn.execute(
            "INSERT INTO transfers(transfer_no, origin_site, dest_site, status,"
            " manifest_hash, created_at) VALUES (?,?,?, 'open', ?,?)",
            (no, site, dest, h, _now_iso()))
        for (code, guid), snap in zip(chosen, manifest_bottles):
            conn.execute(
                "INSERT INTO transfer_bottles"
                "(transfer_no, bottle_guid, container_code, material_name, grams,"
                " sources_json, status, created_at) VALUES (?,?,?,?,?,? ,?,?)",
                (no, guid, code, snap["material_name"], snap["grams"],
                 json.dumps(snap["sources"], ensure_ascii=False, sort_keys=True),
                 ST_IN_TRANSIT, _now_iso()))
            # the physical bottle leaves but its row/history stay, locked
            conn.execute(
                "UPDATE containers SET disposition=?, transfer_no=? WHERE code=?",
                (DISP_OUT, no, code))
            stock._event(conn, "transfer_ship", {
                "transfer_no": no, "bottle_guid": guid,
                "container_code": code, "dest_site": dest,
                "grams": snap["grams"]})
        _store_file(conn, "export", MANIFEST_TYPE, no, manifest, h)
        return _sender_detail(conn, no, replay=False)

    return stock.run_idempotent(conn, "transfer_create", body, _tx)


def export_manifest(conn, transfer_no):
    """Return the persisted handover manifest for an existing dispatch.

    Re-copying is safe: the file content and hash are fixed at creation and
    stored, so every copy is byte-for-byte identical and still verifies."""
    tr = conn.execute("SELECT * FROM transfers WHERE transfer_no=?",
                      (transfer_no,)).fetchone()
    if tr is None:
        raise ApiError(404, "no_transfer", {"transfer_no": transfer_no})
    manifest = _stored_manifest(conn, transfer_no)
    if manifest["content_hash"] != tr["manifest_hash"]:
        raise ApiError(409, "transfer_content_conflict",
                       {"transfer_no": transfer_no})
    conn.execute("BEGIN IMMEDIATE")
    try:
        _store_file(conn, "export", MANIFEST_TYPE, transfer_no,
                    manifest, manifest["content_hash"])
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return manifest


# ---------------------------------------------------------------- sender: results / returns

def import_result(conn, body):
    """Sender absorbs a receiver result file (possibly one of several rounds)."""
    def _tx(conn):
        site = _site_id(conn)
        file_obj = body.get("file")
        if not isinstance(file_obj, dict):
            raise ApiError(400, "bad_transfer_file", {"field": "file"})
        h = _verify_hash(file_obj)
        no, origin, dest, decisions = _validate_result(file_obj)
        if origin != site:
            raise ApiError(409, "wrong_origin_site",
                           {"file_origin": origin, "site_id": site})
        tr = conn.execute("SELECT * FROM transfers WHERE transfer_no=?",
                          (no,)).fetchone()
        if tr is None:
            raise ApiError(404, "no_transfer", {"transfer_no": no})
        if tr["dest_site"] != dest or tr["origin_site"] != origin:
            raise ApiError(409, "transfer_content_conflict", {"transfer_no": no})

        seen_file = conn.execute(
            "SELECT 1 FROM transfer_files WHERE file_hash=? AND direction='import'",
            (h,)).fetchone()
        applied = []
        for d in decisions:
            guid = d["bottle_guid"]
            tb = conn.execute(
                "SELECT * FROM transfer_bottles WHERE transfer_no=? AND bottle_guid=?",
                (no, guid)).fetchone()
            if tb is None:
                raise ApiError(409, "unknown_bottle_in_file",
                               {"transfer_no": no, "bottle_guid": guid})
            if tb["status"] in (ST_ACCEPTED, ST_REJECTED, ST_RETURNED):
                # a returned bottle was previously rejected; the file decision
                # that drove it stays 'rejected', so match on that
                prior = "accepted" if tb["status"] == ST_ACCEPTED else "rejected"
                if prior != d["action"]:
                    raise ApiError(409, "transfer_decision_conflict", {
                        "transfer_no": no, "bottle_guid": guid,
                        "recorded": tb["status"], "file_action": d["action"]})
                applied.append({"bottle_guid": guid, "action": prior,
                                "replayed": True})
                continue
            # tb is in_transit: the receiver decision becomes truth
            if d["action"] == "accepted":
                conn.execute(
                    "UPDATE transfer_bottles SET status=?, result_file_hash=?,"
                    " decided_at=? WHERE transfer_no=? AND bottle_guid=?",
                    (ST_ACCEPTED, h, _now_iso(), no, guid))
                conn.execute(
                    "UPDATE containers SET disposition=? WHERE code=?",
                    (DISP_TRANSFERRED, tb["container_code"]))
                stock._event(conn, "transfer_accept", {
                    "transfer_no": no, "bottle_guid": guid,
                    "container_code": tb["container_code"],
                    "actual_grams": d["grams"], "result_file_hash": h})
            else:
                conn.execute(
                    "UPDATE transfer_bottles SET status=?, result_file_hash=?,"
                    " decided_at=? WHERE transfer_no=? AND bottle_guid=?",
                    (ST_REJECTED, h, _now_iso(), no, guid))
                # bottle stays locked (disposition transfer_out) until returned
                stock._event(conn, "transfer_reject", {
                    "transfer_no": no, "bottle_guid": guid,
                    "container_code": tb["container_code"],
                    "reason": d["reason"], "result_file_hash": h})
            applied.append({"bottle_guid": guid, "action": d["action"],
                            "replayed": False})

        _store_file(conn, "import", RESULT_TYPE, no, file_obj, h)
        _maybe_close_transfer(conn, no)
        out = _sender_detail(conn, no, replay=bool(seen_file))
        out["applied"] = applied
        out["file_hash"] = h
        return out

    return stock.run_idempotent(conn, "transfer_result_import", body, _tx)


def _maybe_close_transfer(conn, no):
    pending = conn.execute(
        "SELECT COUNT(*) n FROM transfer_bottles WHERE transfer_no=? AND status=?",
        (no, ST_IN_TRANSIT)).fetchone()["n"]
    if pending == 0:
        conn.execute(
            "UPDATE transfers SET status='closed', closed_at=? WHERE transfer_no=?"
            " AND status='open'", (_now_iso(), no))


def register_return(conn, body):
    """Truthfully register physical return of rejected bottles.

    Allowed only for bottles the receiver formally rejected (the persisted,
    hash-verified result file is the proof they never entered usable stock
    there). Returning them makes them usable at the origin warehouse again."""
    def _tx(conn):
        site = _site_id(conn)
        no = _nonempty_str(body.get("transfer_no"), "transfer_no")
        guids = body.get("bottle_guids")
        if not isinstance(guids, list) or not guids:
            raise ApiError(400, "bad_transfer_field",
                           {"field": "bottle_guids", "value": guids})
        tr = conn.execute("SELECT * FROM transfers WHERE transfer_no=?",
                          (no,)).fetchone()
        if tr is None:
            raise ApiError(404, "no_transfer", {"transfer_no": no})
        if tr["origin_site"] != site:
            raise ApiError(409, "wrong_origin_site", {"site_id": site})
        returned = []
        for guid in guids:
            _nonempty_str(guid, "bottle_guid")
            tb = conn.execute(
                "SELECT * FROM transfer_bottles WHERE transfer_no=? AND bottle_guid=?",
                (no, guid)).fetchone()
            if tb is None:
                raise ApiError(404, "no_transfer_bottle",
                               {"transfer_no": no, "bottle_guid": guid})
            if tb["status"] == ST_RETURNED:
                returned.append({"bottle_guid": guid, "replayed": True})
                continue
            if tb["status"] != ST_REJECTED:
                raise ApiError(409, "return_without_rejection", {
                    "transfer_no": no, "bottle_guid": guid, "status": tb["status"]})
            # proof requirement: a hash-verified receiver rejection is on record
            if not tb["result_file_hash"]:
                raise ApiError(409, "return_without_proof",
                               {"transfer_no": no, "bottle_guid": guid})
            conn.execute(
                "UPDATE transfer_bottles SET status=?, returned_at=?"
                " WHERE transfer_no=? AND bottle_guid=?",
                (ST_RETURNED, _now_iso(), no, guid))
            conn.execute(
                "UPDATE containers SET disposition=?, transfer_no=NULL"
                " WHERE code=?", (DISP_LOCAL, tb["container_code"]))
            stock._recompute_quarantine(conn, tb["container_code"])
            stock._event(conn, "transfer_return", {
                "transfer_no": no, "bottle_guid": guid,
                "container_code": tb["container_code"]})
            returned.append({"bottle_guid": guid, "replayed": False})
        return {"transfer_no": no, "returned": returned,
                "transfer": _sender_detail(conn, no)}

    return stock.run_idempotent(conn, "transfer_return", body, _tx)


# ---------------------------------------------------------------- receiver: intake

def intake_manifest(conn, body):
    """Receiver accepts a manifest file and, in the same or later rounds,
    registers physical arrivals and whole-bottle accept/reject decisions."""
    def _tx(conn):
        site = _site_id(conn)
        file_obj = body.get("file")
        if not isinstance(file_obj, dict):
            raise ApiError(400, "bad_transfer_file", {"field": "file"})
        # integrity first: a tampered file is refused before any content is read
        h = _verify_hash(file_obj)
        no, origin, dest, bottles = _validate_manifest(file_obj)
        if dest != site:
            raise ApiError(409, "wrong_destination",
                           {"file_dest": dest, "site_id": site})
        if origin == site:
            raise ApiError(409, "transfer_same_site", {"site_id": site})

        receipt = conn.execute(
            "SELECT * FROM transfer_receipts WHERE transfer_no=?", (no,)).fetchone()
        if receipt is not None:
            if receipt["manifest_hash"] != h or receipt["origin_site"] != origin:
                raise ApiError(409, "transfer_content_conflict",
                               {"transfer_no": no})
            replay_file = True
        else:
            replay_file = False
            # business identity conflict: (supplier, batch) already names another
            # material at this site -> the whole dispatch is refused
            for b in bottles:
                for s in b["sources"]:
                    row = conn.execute(
                        "SELECT m.name FROM supplier_batches sb"
                        " JOIN materials m ON m.id=sb.material_id"
                        " WHERE sb.supplier=? AND sb.batch_no=?",
                        (s["supplier"], s["batch_no"])).fetchone()
                    if row is not None and row["name"] != s["material_name"]:
                        raise ApiError(409, "batch_material_conflict", {
                            "transfer_no": no, "supplier": s["supplier"],
                            "batch_no": s["batch_no"],
                            "local_material_name": row["name"],
                            "file_material_name": s["material_name"]})
            # a bottle already registered at this site can never be accepted
            # twice; an old manifest cannot make transferred-away stock reappear.
            # The check is on the identity registry itself, so it also catches
            # bottles whose local container is now 'transferred' or gone.
            for b in bottles:
                alias = conn.execute(
                    "SELECT a.local_container_code FROM bottle_aliases a"
                    " WHERE a.bottle_guid=? AND a.site_id=?",
                    (b["bottle_guid"], site)).fetchone()
                if alias is not None:
                    c = conn.execute(
                        "SELECT disposition FROM containers WHERE code=?",
                        (alias["local_container_code"],)).fetchone()
                    raise ApiError(409, "bottle_already_known", {
                        "transfer_no": no, "bottle_guid": b["bottle_guid"],
                        "local_container_code": alias["local_container_code"],
                        "disposition": None if c is None else c["disposition"]})
            conn.execute(
                "INSERT INTO transfer_receipts"
                "(transfer_no, origin_site, dest_site, manifest_hash, status, created_at)"
                " VALUES (?,?,?,?,'open',?)",
                (no, origin, dest, h, _now_iso()))
            for b in bottles:
                conn.execute(
                    "INSERT INTO transfer_receipt_bottles"
                    "(transfer_no, bottle_guid, material_name, grams, sources_json,"
                    " arrived, status, created_at) VALUES (?,?,?,?,? ,0, ?,?)",
                    (no, b["bottle_guid"], b["material_name"], b["grams"],
                     json.dumps(b["sources"], ensure_ascii=False, sort_keys=True),
                     ST_PENDING, _now_iso()))
            _store_file(conn, "import", MANIFEST_TYPE, no, file_obj, h)

        arrivals = body.get("arrivals") or []
        decisions = body.get("decisions") or []
        if not isinstance(arrivals, list) or not isinstance(decisions, list):
            raise ApiError(400, "bad_transfer_field", {"field": "arrivals/decisions"})
        arrival_notes = _register_arrivals(conn, no, arrivals)
        decision_notes = _register_decisions(conn, no, origin, decisions)
        _maybe_close_receipt(conn, no)
        out = _receipt_detail(conn, no)
        out["file_replayed"] = replay_file
        out["arrivals"] = arrival_notes
        out["decisions"] = decision_notes
        out["file_hash"] = h
        return out

    return stock.run_idempotent(conn, "transfer_intake", body, _tx)


def _receipt_bottle_row(conn, no, guid):
    row = conn.execute(
        "SELECT * FROM transfer_receipt_bottles WHERE transfer_no=? AND bottle_guid=?",
        (no, guid)).fetchone()
    if row is None:
        raise ApiError(404, "no_transfer_bottle",
                       {"transfer_no": no, "bottle_guid": guid})
    return row


def _register_arrivals(conn, no, arrivals):
    notes = []
    for a in arrivals:
        guid = _nonempty_str(a.get("bottle_guid"), "bottle_guid")
        grams = _grams(a.get("grams"), "grams")
        row = _receipt_bottle_row(conn, no, guid)
        if row["arrived"]:
            if row["grams"] != grams:
                raise ApiError(409, "arrival_grams_conflict", {
                    "transfer_no": no, "bottle_guid": guid,
                    "recorded_grams": row["grams"], "grams": grams})
            notes.append({"bottle_guid": guid, "replayed": True})
            continue
        # record the actual arrived weight truthfully (whole bottle)
        conn.execute(
            "UPDATE transfer_receipt_bottles SET arrived=1, grams=?, arrived_at=?"
            " WHERE transfer_no=? AND bottle_guid=?",
            (grams, _now_iso(), no, guid))
        notes.append({"bottle_guid": guid, "replayed": False, "grams": grams})
    return notes


def _register_decisions(conn, no, origin, decisions):
    site = _site_id(conn)
    notes = []
    for d in decisions:
        guid = _nonempty_str(d.get("bottle_guid"), "bottle_guid")
        action = d.get("action")
        if action not in ("accepted", "rejected"):
            raise ApiError(400, "bad_transfer_field",
                           {"bottle_guid": guid, "field": "action"})
        row = _receipt_bottle_row(conn, no, guid)
        if row["status"] != ST_PENDING:
            prior = row["status"]
            if prior != action:
                raise ApiError(409, "transfer_decision_conflict", {
                    "transfer_no": no, "bottle_guid": guid,
                    "recorded": prior, "action": action})
            notes.append({"bottle_guid": guid, "action": action, "replayed": True})
            continue
        if not row["arrived"]:
            # a bottle that never arrived cannot be signed for
            raise ApiError(409, "bottle_not_arrived",
                           {"transfer_no": no, "bottle_guid": guid})
        if action == "rejected":
            reason = _nonempty_str(d.get("reason"), "reason")
            conn.execute(
                "UPDATE transfer_receipt_bottles SET status='rejected', reason=?,"
                " decided_at=? WHERE transfer_no=? AND bottle_guid=?",
                (reason, _now_iso(), no, guid))
            # registry row records the physical bottle even though no usable
            # stock is created; first origin is encoded in the guid
            _register_bottle(conn, guid, guid.split(":", 1)[0],
                             row["material_name"], None)
            stock._event(conn, "transfer_receive_reject", {
                "transfer_no": no, "bottle_guid": guid, "reason": reason})
            notes.append({"bottle_guid": guid, "action": "rejected",
                          "replayed": False})
            continue
        code = _nonempty_str(d.get("local_container_code"), "local_container_code")
        if conn.execute("SELECT 1 FROM containers WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "container_code_reused", {"container_code": code})
        if conn.execute(
                "SELECT 1 FROM bottle_aliases WHERE site_id=? AND local_container_code=?",
                (site, code)).fetchone():
            raise ApiError(409, "container_code_reused", {"container_code": code})
        material_id, created_mat = _get_or_create_material_by_name(
            conn, row["material_name"])
        sources = json.loads(row["sources_json"])
        batch_ids = []
        for s in sources:
            sb = conn.execute(
                "SELECT * FROM supplier_batches WHERE supplier=? AND batch_no=?",
                (s["supplier"], s["batch_no"])).fetchone()
            if sb is not None:
                if sb["material_id"] != material_id:
                    raise ApiError(409, "batch_material_conflict", {
                        "supplier": s["supplier"], "batch_no": s["batch_no"]})
            else:
                cur = conn.execute(
                    "INSERT INTO supplier_batches(supplier, batch_no, material_id)"
                    " VALUES (?,?,?)", (s["supplier"], s["batch_no"], material_id))
                sb = {"id": cur.lastrowid}
            batch_ids.append((sb["id"], s["grams"]))
        # the bottle enters this warehouse under its local code; quarantine is
        # evaluated by THIS site's recall rules (it may arrive already isolated)
        conn.execute(
            "INSERT INTO containers(code, material_id, holder, balance,"
            " quarantined, created_at, bottle_guid, disposition, transfer_no)"
            " VALUES (?,?,?,?, 0, ?, ?, ?, NULL)",
            (code, material_id, stock.WAREHOUSE, row["grams"], _now_iso(),
             guid, DISP_LOCAL))
        for batch_id, g in batch_ids:
            conn.execute(
                "INSERT INTO container_sources(container_code, batch_id, grams)"
                " VALUES (?,?,?)", (code, batch_id, g))
        quarantined = stock._recompute_quarantine(conn, code)
        _register_bottle(conn, guid, guid.split(":", 1)[0],
                         row["material_name"], code)
        conn.execute(
            "UPDATE transfer_receipt_bottles SET status='accepted',"
            " local_container_code=?, decided_at=? WHERE transfer_no=? AND bottle_guid=?",
            (code, _now_iso(), no, guid))
        stock._event(conn, "transfer_receive", {
            "transfer_no": no, "bottle_guid": guid, "container_code": code,
            "origin_site": origin, "grams": row["grams"],
            "material_name": row["material_name"],
            "sources": sources, "quarantined": bool(quarantined),
            "material_created": created_mat})
        notes.append({"bottle_guid": guid, "action": "accepted",
                      "local_container_code": code,
                      "quarantined": bool(quarantined), "replayed": False})
    return notes


def _maybe_close_receipt(conn, no):
    pending = conn.execute(
        "SELECT COUNT(*) n FROM transfer_receipt_bottles"
        " WHERE transfer_no=? AND status='pending'", (no,)).fetchone()["n"]
    if pending == 0:
        conn.execute(
            "UPDATE transfer_receipts SET status='closed', closed_at=?"
            " WHERE transfer_no=? AND status='open'", (_now_iso(), no))


def export_result(conn, transfer_no):
    """Receiver exports the handover result.

    Decisions are grouped into stable, append-only rounds. Re-exporting the
    current round returns the byte-identical file (safe to copy repeatedly);
    a new round file is produced only when further bottles have been decided
    since the previous export, so multi-round and out-of-order delivery both
    converge on the same recorded state."""
    receipt = conn.execute(
        "SELECT * FROM transfer_receipts WHERE transfer_no=?",
        (transfer_no,)).fetchone()
    if receipt is None:
        raise ApiError(404, "no_transfer_receipt", {"transfer_no": transfer_no})
    rows = conn.execute(
        "SELECT * FROM transfer_receipt_bottles WHERE transfer_no=?"
        " AND status IN ('accepted','rejected') ORDER BY decided_at, rowid",
        (transfer_no,)).fetchall()
    if not rows:
        raise ApiError(409, "no_decisions_yet", {"transfer_no": transfer_no})
    decided_guids = [r["bottle_guid"] for r in rows]
    prior_files = conn.execute(
        "SELECT payload FROM transfer_files WHERE transfer_no=?"
        " AND file_type=? AND direction='export' ORDER BY id",
        (transfer_no, RESULT_TYPE)).fetchall()
    # if every decision was already covered by an exported round, return the
    # latest covering file unchanged (stable content hash for re-copying)
    for pf in reversed(prior_files):
        stored = json.loads(pf["payload"])
        if [b["bottle_guid"] for b in stored["bottles"]] == decided_guids:
            return stored
    result = _with_hash({
        "file_type": RESULT_TYPE, "file_version": FILE_VERSION,
        "transfer_no": receipt["transfer_no"],
        "origin_site": receipt["origin_site"], "dest_site": receipt["dest_site"],
        "result_seq": len(prior_files) + 1, "created_at": _now_iso(),
        "bottles": [{
            "bottle_guid": r["bottle_guid"], "action": r["status"],
            "grams": r["grams"],
            **({"reason": r["reason"]} if r["status"] == "rejected" else {}),
        } for r in rows],
    })
    conn.execute("BEGIN IMMEDIATE")
    try:
        _store_file(conn, "export", RESULT_TYPE, transfer_no,
                    result, result["content_hash"])
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return result


# ---------------------------------------------------------------- queries

def _sender_bottles(conn, no):
    out = []
    for tb in conn.execute(
            "SELECT * FROM transfer_bottles WHERE transfer_no=? ORDER BY rowid",
            (no,)).fetchall():
        item = dict(tb)
        item["sources"] = json.loads(item.pop("sources_json"))
        out.append(item)
    return out


def _sender_detail(conn, no, replay=False):
    tr = conn.execute("SELECT * FROM transfers WHERE transfer_no=?",
                      (no,)).fetchone()
    if tr is None:
        raise ApiError(404, "no_transfer", {"transfer_no": no})
    bottles = _sender_bottles(conn, no)
    counts = {"in_transit": 0, "accepted": 0, "rejected": 0, "returned": 0}
    for b in bottles:
        counts[b["status"]] += 1
    return {"transfer_no": tr["transfer_no"], "origin_site": tr["origin_site"],
            "dest_site": tr["dest_site"], "status": tr["status"],
            "manifest_hash": tr["manifest_hash"],
            "created_at": tr["created_at"], "closed_at": tr["closed_at"],
            "bottles": bottles, "counts": counts, "replayed": replay}


def list_transfers(conn, status=None):
    sql = "SELECT transfer_no FROM transfers WHERE 1=1"
    args = []
    if status is not None:
        sql += " AND status=?"
        args.append(status)
    return {"transfers": [_sender_detail(conn, r["transfer_no"])
                          for r in conn.execute(sql + " ORDER BY created_at",
                                                args).fetchall()]}


def _receipt_detail(conn, no):
    r = conn.execute("SELECT * FROM transfer_receipts WHERE transfer_no=?",
                     (no,)).fetchone()
    if r is None:
        raise ApiError(404, "no_transfer_receipt", {"transfer_no": no})
    bottles = []
    for rb in conn.execute(
            "SELECT * FROM transfer_receipt_bottles WHERE transfer_no=?"
            " ORDER BY rowid", (no,)).fetchall():
        item = dict(rb)
        item["arrived"] = bool(item["arrived"])
        item["sources"] = json.loads(item.pop("sources_json"))
        bottles.append(item)
    counts = {"pending": 0, "accepted": 0, "rejected": 0}
    awaiting_arrival, awaiting_decision = [], []
    for b in bottles:
        counts[b["status"]] += 1
        if b["status"] == "pending":
            if b["arrived"]:
                awaiting_decision.append(b["bottle_guid"])
            else:
                awaiting_arrival.append(b["bottle_guid"])
    return {"transfer_no": r["transfer_no"], "origin_site": r["origin_site"],
            "dest_site": r["dest_site"], "status": r["status"],
            "manifest_hash": r["manifest_hash"],
            "created_at": r["created_at"], "closed_at": r["closed_at"],
            "bottles": bottles, "counts": counts,
            # what is still missing to finish the handover
            "pending_bottle_guids": awaiting_arrival,
            "awaiting_arrival_guids": awaiting_arrival,
            "awaiting_decision_guids": awaiting_decision}


def list_inbox(conn, status=None):
    sql = "SELECT transfer_no FROM transfer_receipts WHERE 1=1"
    args = []
    if status is not None:
        sql += " AND status=?"
        args.append(status)
    return {"receipts": [_receipt_detail(conn, r["transfer_no"])
                         for r in conn.execute(sql + " ORDER BY created_at",
                                               args).fetchall()]}


def bottle_lookup(conn, guid):
    """Cross-site identity, every known local alias and full transfer history."""
    b = conn.execute("SELECT * FROM bottles WHERE bottle_guid=?",
                     (guid,)).fetchone()
    if b is None:
        raise ApiError(404, "no_bottle", {"bottle_guid": guid})
    aliases = [dict(r) for r in conn.execute(
        "SELECT site_id, local_container_code, created_at FROM bottle_aliases"
        " WHERE bottle_guid=? ORDER BY id", (guid,)).fetchall()]
    history = []
    for tb in conn.execute(
            "SELECT transfer_no, container_code, status, grams, created_at,"
            " decided_at, returned_at FROM transfer_bottles WHERE bottle_guid=?"
            " ORDER BY rowid", (guid,)).fetchall():
        history.append({"side": "sender", **dict(tb)})
    for rb in conn.execute(
            "SELECT transfer_no, status, arrived, local_container_code, grams,"
            " reason, arrived_at, decided_at FROM transfer_receipt_bottles"
            " WHERE bottle_guid=? ORDER BY rowid", (guid,)).fetchall():
        item = dict(rb)
        item["arrived"] = bool(item["arrived"])
        history.append({"side": "receiver", **item})
    local = conn.execute(
        "SELECT code, holder, balance, quarantined, disposition, transfer_no"
        " FROM containers WHERE bottle_guid=?", (guid,)).fetchall()
    return {"bottle_guid": guid, "first_origin_site": b["first_origin_site"],
            "material_name": b["material_name"],
            "aliases": aliases,
            "local_containers": [dict(r) for r in local],
            "history": history}


def list_files(conn, transfer_no=None):
    sql = "SELECT id, file_hash, direction, file_type, transfer_no, created_at" \
          " FROM transfer_files WHERE 1=1"
    args = []
    if transfer_no is not None:
        sql += " AND transfer_no=?"
        args.append(transfer_no)
    return {"files": [dict(r) for r in
                      conn.execute(sql + " ORDER BY id", args).fetchall()]}


def get_file(conn, file_id):
    r = conn.execute("SELECT * FROM transfer_files WHERE id=?",
                     (file_id,)).fetchone()
    if r is None:
        raise ApiError(404, "no_transfer_file", {"file_id": file_id})
    out = dict(r)
    out["payload"] = json.loads(out["payload"])
    return out
