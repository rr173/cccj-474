"""SQLite persistence for the mural coating workshop.

All times are integer minutes. Rule tables (material_versions,
shift_versions) are versioned by `valid_from`: the version in force for a
job is the newest row with valid_from <= the job's actual start minute.
"""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS materials(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE);

CREATE TABLE IF NOT EXISTS material_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  material_id INTEGER NOT NULL REFERENCES materials(id),
  valid_from INTEGER NOT NULL,          -- minute from which this version applies
  min_recoat INTEGER NOT NULL,          -- single-cell: min minutes after previous actual coat
  max_recoat INTEGER NOT NULL,          -- single-cell: max minutes after previous actual coat
  band_window INTEGER NOT NULL,         -- same-colour band: max finish-time diff of neighbours
  UNIQUE(material_id, valid_from));

CREATE TABLE IF NOT EXISTS shifts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE);

CREATE TABLE IF NOT EXISTS shift_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shift_id INTEGER NOT NULL REFERENCES shifts(id),
  valid_from INTEGER NOT NULL,
  start_min INTEGER NOT NULL,
  end_min INTEGER NOT NULL,
  UNIQUE(shift_id, valid_from));

CREATE TABLE IF NOT EXISTS cells(
  x INTEGER NOT NULL, y INTEGER NOT NULL, PRIMARY KEY(x, y));

CREATE TABLE IF NOT EXISTS layers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  x INTEGER NOT NULL, y INTEGER NOT NULL,
  label TEXT NOT NULL,                  -- coating label, e.g. 'base', 'color'
  seq INTEGER NOT NULL,                 -- stacking order on the cell
  materials TEXT NOT NULL,              -- JSON list of usable material ids
  est_minutes INTEGER NOT NULL DEFAULT 30,
  status TEXT NOT NULL DEFAULT 'planned',   -- planned | claimed | done | repair
  claimed_by TEXT,
  actual_start INTEGER, actual_end INTEGER,
  material_id INTEGER, report_id INTEGER,
  UNIQUE(x, y, label));

CREATE TABLE IF NOT EXISTS bands(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  color TEXT NOT NULL,
  layer_label TEXT NOT NULL,            -- the layer this band constraint applies to
  cells TEXT NOT NULL);                 -- JSON ordered [[x,y],...]; neighbours are adjacent entries

CREATE TABLE IF NOT EXISTS band_links(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  band_a INTEGER NOT NULL, band_b INTEGER NOT NULL,
  cell_a TEXT NOT NULL, cell_b TEXT NOT NULL,   -- JSON [x,y] corner cells
  window_override INTEGER NOT NULL);    -- alternative transition window at the corner

CREATE TABLE IF NOT EXISTS segments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  zone TEXT NOT NULL,
  cells TEXT NOT NULL, labels TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',  -- open | claimed | stale | done
  claimed_by TEXT, claim_receipt INTEGER);

CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  layer_id INTEGER NOT NULL REFERENCES layers(id),
  crew TEXT NOT NULL,
  start_min INTEGER NOT NULL, end_min INTEGER NOT NULL,
  material_id INTEGER NOT NULL,
  corrected INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT 'normal',     -- normal | repair (re-coat inside a repair order)
  repair_id INTEGER,                       -- repair that stripped it / repair that created it
  on_wall INTEGER NOT NULL DEFAULT 1,      -- 1 = currently on the wall, 0 = stripped history
  created_at TEXT NOT NULL);

-- ============================================================ repair work orders
-- A repair order records one accepted stripping job over one or more cells.
-- The specified layer and every on-wall coat above it leave the wall, but the
-- original reports / receipts / consumed stock are retained as history.
CREATE TABLE IF NOT EXISTS repairs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  crew TEXT NOT NULL,                     -- crew responsible for prep and re-coats
  strip_min INTEGER NOT NULL,             -- actual stripping minute (one per order)
  status TEXT NOT NULL DEFAULT 'open',    -- open | done (auto-closed when every coat is back)
  created_at TEXT NOT NULL,
  completed_at TEXT);

CREATE TABLE IF NOT EXISTS repair_cells(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repair_id INTEGER NOT NULL REFERENCES repairs(id),
  x INTEGER NOT NULL, y INTEGER NOT NULL,
  lowest_layer_id INTEGER NOT NULL,       -- lowest planned layer stripped in this cell
  top_report_id INTEGER NOT NULL,         -- pre-strip topmost on-wall actual report
  prep_min INTEGER,                       -- substrate preparation completion minute
  status TEXT NOT NULL DEFAULT 'stripped',-- stripped | ready | redone
  UNIQUE(repair_id, x, y));

CREATE TABLE IF NOT EXISTS repair_layers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repair_id INTEGER NOT NULL REFERENCES repairs(id),
  layer_id INTEGER NOT NULL REFERENCES layers(id),
  x INTEGER NOT NULL, y INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  original_report_id INTEGER NOT NULL,    -- historical actual stripped off the wall
  new_report_id INTEGER,                  -- re-coat actual once redone
  status TEXT NOT NULL DEFAULT 'stripped',-- stripped | redone
  UNIQUE(repair_id, layer_id));

CREATE TABLE IF NOT EXISTS corrections(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  report_id INTEGER NOT NULL REFERENCES reports(id),
  crew TEXT NOT NULL,
  start_min INTEGER NOT NULL, end_min INTEGER NOT NULL,
  created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS receipts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,                   -- segment | claim | report | correction | stale | repair | repair_prep
  ref_id INTEGER NOT NULL,
  payload TEXT NOT NULL,
  sha TEXT NOT NULL,
  created_at TEXT NOT NULL);

-- ============================================================ pigment traceability
-- A supplier batch is identified by (supplier, batch_no) and always maps to
-- exactly one material; one batch may arrive in several containers.
CREATE TABLE IF NOT EXISTS supplier_batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  supplier TEXT NOT NULL,
  batch_no TEXT NOT NULL,
  material_id INTEGER NOT NULL REFERENCES materials(id),
  UNIQUE(supplier, batch_no));

CREATE TABLE IF NOT EXISTS containers(
  code TEXT PRIMARY KEY,               -- container numbers are never reused
  material_id INTEGER NOT NULL REFERENCES materials(id),
  holder TEXT NOT NULL,                -- 'WAREHOUSE' or the owning crew
  balance INTEGER NOT NULL CHECK(balance >= 0),
  quarantined INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);

-- Provenance rows of a container: each contributing supplier batch plus the
-- integer grams taken from it when the container was produced. Rows with
-- grams=0 are kept on purpose: ANY usage of the new container touches EVERY
-- batch that took part, even when the integer allocation rounds one to zero.
CREATE TABLE IF NOT EXISTS container_sources(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  container_code TEXT NOT NULL REFERENCES containers(code),
  batch_id INTEGER NOT NULL REFERENCES supplier_batches(id),
  grams INTEGER NOT NULL CHECK(grams >= 0),
  UNIQUE(container_code, batch_id));

CREATE TABLE IF NOT EXISTS vouchers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  crew TEXT NOT NULL,
  layer_id INTEGER NOT NULL REFERENCES layers(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  grams INTEGER NOT NULL CHECK(grams > 0),
  status TEXT NOT NULL DEFAULT 'open',  -- open | settled | returned
  container_code TEXT,                  -- return-produced container when status=returned
  report_id INTEGER,
  created_at TEXT NOT NULL);
-- one outstanding voucher per unpainted layer
CREATE UNIQUE INDEX IF NOT EXISTS voucher_one_open_per_layer
  ON vouchers(layer_id) WHERE status='open';

-- provenance snapshot attached to a voucher (copied at draw time) and, via
-- report_id, to the actual coating report that settles it
CREATE TABLE IF NOT EXISTS voucher_sources(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  voucher_id INTEGER NOT NULL REFERENCES vouchers(id),
  batch_id INTEGER NOT NULL REFERENCES supplier_batches(id),
  grams INTEGER NOT NULL CHECK(grams >= 0));

CREATE TABLE IF NOT EXISTS recalls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,            -- named recall
  supplier TEXT NOT NULL,
  batch_no TEXT NOT NULL,
  inspector TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  lifted_at TEXT);

-- append-only stock ledger: one row per atomic operation, giving a single
-- complete ordering for balance / voucher / quarantine outcomes that survives
-- restarts and makes concurrent writes auditable
CREATE TABLE IF NOT EXISTS stock_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  detail TEXT NOT NULL,               -- JSON
  created_at TEXT NOT NULL);

-- request-number idempotency (only successful responses are stored)
CREATE TABLE IF NOT EXISTS idempotent_requests(
  request_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  response TEXT NOT NULL,
  created_at TEXT NOT NULL);

-- ============================================================ cross-site transfer
-- Each database belongs to one stable site. The site id is configured once and
-- never changes; physical bottle identities (bottle_guid) are derived from it.
CREATE TABLE IF NOT EXISTS site_config(
  id INTEGER PRIMARY KEY CHECK(id=1),
  site_id TEXT NOT NULL UNIQUE,
  site_name TEXT,
  configured_at TEXT NOT NULL);

-- Cross-site physical identity of a bottle, mirrored independently on every
-- site that has ever handled it. The guid survives hops and local re-coding.
CREATE TABLE IF NOT EXISTS bottles(
  bottle_guid TEXT PRIMARY KEY,
  first_origin_site TEXT NOT NULL,
  material_name TEXT NOT NULL,
  first_seen_at TEXT NOT NULL);

-- The local container code each site uses for the same physical bottle.
-- Local codes may collide across sites; the (site, local code) pair is unique
-- and every mapping keeps the local query path working.
CREATE TABLE IF NOT EXISTS bottle_aliases(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bottle_guid TEXT NOT NULL REFERENCES bottles(bottle_guid),
  site_id TEXT NOT NULL,
  local_container_code TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(bottle_guid, site_id),
  UNIQUE(site_id, local_container_code));

-- Sender side: one dispatch order. Whole bottles leave the warehouse but keep
-- their rows; disposition on containers marks them undispatchable until the
-- receiver result and, for rejects, the physical return are registered.
CREATE TABLE IF NOT EXISTS transfers(
  transfer_no TEXT PRIMARY KEY,
  origin_site TEXT NOT NULL,
  dest_site TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',      -- open | closed
  manifest_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  closed_at TEXT);

CREATE TABLE IF NOT EXISTS transfer_bottles(
  transfer_no TEXT NOT NULL REFERENCES transfers(transfer_no),
  bottle_guid TEXT NOT NULL,
  container_code TEXT NOT NULL,
  material_name TEXT NOT NULL,
  grams INTEGER NOT NULL CHECK(grams > 0),
  sources_json TEXT NOT NULL,
  -- in_transit: shipped, no receiver decision yet
  -- accepted:  handover completed at the receiver (bottle belongs there)
  -- rejected:  receiver refused; physically still outside, awaiting return
  -- returned:  physical return registered, bottle is usable at origin again
  status TEXT NOT NULL DEFAULT 'in_transit',
  result_file_hash TEXT,
  decided_at TEXT,
  returned_at TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(transfer_no, bottle_guid));

-- a physical bottle can be locked by at most one unfinished dispatch
CREATE UNIQUE INDEX IF NOT EXISTS bottle_active_transfer
  ON transfer_bottles(bottle_guid)
  WHERE status IN ('in_transit', 'rejected');

-- Receiver side: accepted transfer files and per-bottle decisions. Partial
-- arrivals are allowed: rows stay 'pending' until the bottle physically comes.
CREATE TABLE IF NOT EXISTS transfer_receipts(
  transfer_no TEXT PRIMARY KEY,
  origin_site TEXT NOT NULL,
  dest_site TEXT NOT NULL,
  manifest_hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',      -- open | closed
  created_at TEXT NOT NULL,
  closed_at TEXT);

CREATE TABLE IF NOT EXISTS transfer_receipt_bottles(
  transfer_no TEXT NOT NULL REFERENCES transfer_receipts(transfer_no),
  bottle_guid TEXT NOT NULL,
  material_name TEXT NOT NULL,
  grams INTEGER NOT NULL CHECK(grams > 0),
  sources_json TEXT NOT NULL,
  arrived INTEGER NOT NULL DEFAULT 0,
  -- pending | accepted | rejected
  status TEXT NOT NULL DEFAULT 'pending',
  local_container_code TEXT,
  reason TEXT,
  arrived_at TEXT,
  decided_at TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(transfer_no, bottle_guid));

-- Every exchanged handover file is kept; repeated copies collapse on the hash.
CREATE TABLE IF NOT EXISTS transfer_files(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  file_hash TEXT NOT NULL,
  direction TEXT NOT NULL,                 -- export | import
  file_type TEXT NOT NULL,                 -- manifest | result
  transfer_no TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(file_hash, direction));
"""


def migrate(conn):
    """Upgrade older databases with columns added for traceability and repairs."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(layers)")}
    if "traceable" not in cols:
        conn.execute("ALTER TABLE layers ADD COLUMN traceable INTEGER NOT NULL DEFAULT 0")
    rcols = {r["name"] for r in conn.execute("PRAGMA table_info(reports)")}
    if "voucher_id" not in rcols:
        conn.execute("ALTER TABLE reports ADD COLUMN voucher_id INTEGER")
    if "kind" not in rcols:
        conn.execute("ALTER TABLE reports ADD COLUMN kind TEXT NOT NULL DEFAULT 'normal'")
    if "repair_id" not in rcols:
        conn.execute("ALTER TABLE reports ADD COLUMN repair_id INTEGER")
    if "on_wall" not in rcols:
        conn.execute("ALTER TABLE reports ADD COLUMN on_wall INTEGER NOT NULL DEFAULT 1")
    ccols = {r["name"] for r in conn.execute("PRAGMA table_info(containers)")}
    if "bottle_guid" not in ccols:
        conn.execute("ALTER TABLE containers ADD COLUMN bottle_guid TEXT")
    if "disposition" not in ccols:
        # local: usable at this site; transfer_out: shipped in a dispatch
        # (in_transit / rejected); the bottle can never be issued or re-sent
        conn.execute("ALTER TABLE containers ADD COLUMN disposition"
                     " TEXT NOT NULL DEFAULT 'local'")
    if "transfer_no" not in ccols:
        conn.execute("ALTER TABLE containers ADD COLUMN transfer_no TEXT")


def connect(path):
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    return conn


def init(conn):
    conn.executescript(SCHEMA)
    migrate(conn)
