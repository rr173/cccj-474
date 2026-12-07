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
  status TEXT NOT NULL DEFAULT 'planned',   -- planned | claimed | done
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
  created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS corrections(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  report_id INTEGER NOT NULL REFERENCES reports(id),
  crew TEXT NOT NULL,
  start_min INTEGER NOT NULL, end_min INTEGER NOT NULL,
  created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS receipts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,                   -- segment | claim | report | correction | stale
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
"""


def migrate(conn):
    """Upgrade older databases with columns added for traceability."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(layers)")}
    if "traceable" not in cols:
        conn.execute("ALTER TABLE layers ADD COLUMN traceable INTEGER NOT NULL DEFAULT 0")
    rcols = {r["name"] for r in conn.execute("PRAGMA table_info(reports)")}
    if "voucher_id" not in rcols:
        conn.execute("ALTER TABLE reports ADD COLUMN voucher_id INTEGER")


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
