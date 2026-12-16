"""Release ledger: which image passed or failed its canary, in which environment.

This is the memory the app layer doesn't carry. Telemetry stays low-cardinality
(pod-template-hash only); the ledger maps hash <-> image <-> commit <-> PR <-> verdict.
It is fed by Argo Rollouts notifications (on-rollout-completed / on-rollout-aborted).
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  env TEXT NOT NULL,
  image TEXT NOT NULL,
  git_sha TEXT,
  pod_hash TEXT,
  stable_hash TEXT,
  verdict TEXT NOT NULL,          -- passed | failed
  source_pr TEXT,
  source_branch TEXT
);
CREATE TABLE IF NOT EXISTS investigations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  env TEXT NOT NULL,
  image TEXT NOT NULL,
  status TEXT NOT NULL,           -- running | done | error | skipped
  event TEXT NOT NULL,
  steps TEXT NOT NULL DEFAULT '[]',
  report TEXT,
  error TEXT
);
-- Dapr workflow engine only ----------------------------------------------------
-- A fix the agent staged with the propose_fix tool. Nothing here has reached GitHub.
CREATE TABLE IF NOT EXISTS proposals (
  proposal_id TEXT PRIMARY KEY,   -- the workflow instance id
  ts REAL NOT NULL,
  files TEXT NOT NULL,            -- [{"path": ..., "content": ...}]
  commit_subject TEXT NOT NULL
);
-- Execution record: signals, decisions, approvals, actions. Append-only, and each
-- entry carries the hash of the one before it, so an edit or a deletion shows up.
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  instance_id TEXT NOT NULL,
  key TEXT NOT NULL,              -- idempotency key: an activity that retries appends once
  ts REAL NOT NULL,
  kind TEXT NOT NULL,             -- signal | decision | approval | action | lifecycle
  actor TEXT NOT NULL,            -- argo-rollouts | workflow | agent | policy | human:<name>
  summary TEXT NOT NULL,
  data TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL,
  UNIQUE (instance_id, key)
);
"""

# Columns added to `investigations` for the workflow engine. The table may already
# exist without them (the ledger now lives on a volume), so they are added in place.
INVESTIGATION_COLUMNS = {
    "engine": "TEXT NOT NULL DEFAULT 'inline'",
    "instance_id": "TEXT",        # Dapr workflow instance id
    "dedupe_key": "TEXT",         # env + image + canary hash
    "stage": "TEXT",              # where the workflow is now
    "plan": "TEXT",               # the remediation plan awaiting or past approval
}

GENESIS = "0" * 64


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def entry_hash(prev_hash: str, instance_id: str, key: str, ts: float, kind: str, actor: str,
               summary: str, data: str) -> str:
    body = canonical([prev_hash, instance_id, key, repr(ts), kind, actor, summary, data])
    return hashlib.sha256(body.encode()).hexdigest()


class Ledger:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            have = {r["name"] for r in self._db.execute("PRAGMA table_info(investigations)")}
            for col, decl in INVESTIGATION_COLUMNS.items():
                if col not in have:
                    self._db.execute(f"ALTER TABLE investigations ADD COLUMN {col} {decl}")
            self._db.commit()

    def _exec(self, sql, args=()):
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _rows(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # ── releases ────────────────────────────────────────────────────────────
    def record(self, ev: dict, verdict: str) -> None:
        last = self._rows(
            "SELECT verdict FROM releases WHERE env=? AND image=? AND pod_hash=? ORDER BY id DESC LIMIT 1",
            (ev["env"], ev["image"], ev.get("canaryHash")),
        )
        if last and last[0]["verdict"] == verdict:
            return  # duplicate notification
        self._exec(
            "INSERT INTO releases (ts, env, image, git_sha, pod_hash, stable_hash, verdict, source_pr, source_branch)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (time.time(), ev["env"], ev["image"], ev.get("gitSha"), ev.get("canaryHash"),
             ev.get("stableHash"), verdict, ev.get("sourcePR"), ev.get("sourceBranch")),
        )

    def releases(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM releases ORDER BY id DESC LIMIT ?", (limit,))

    def image_history(self, image: str) -> list[dict]:
        return self._rows("SELECT * FROM releases WHERE image=? ORDER BY id", (image,))

    # ── investigations ──────────────────────────────────────────────────────
    def recent_investigation(self, env: str, image: str, within_s: int = 1800) -> dict | None:
        rows = self._rows(
            "SELECT * FROM investigations WHERE env=? AND image=? AND status IN ('running','done') AND ts>?"
            " ORDER BY id DESC LIMIT 1",
            (env, image, time.time() - within_s),
        )
        return rows[0] if rows else None

    def start_investigation(self, ev: dict, engine: str = "inline", instance_id: str | None = None,
                            dedupe_key: str | None = None) -> int:
        cur = self._exec(
            "INSERT INTO investigations (ts, env, image, status, event, engine, instance_id, dedupe_key)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), ev["env"], ev["image"], "running", json.dumps(ev), engine, instance_id, dedupe_key),
        )
        return cur.lastrowid

    def investigations_for_key(self, dedupe_key: str) -> list[dict]:
        return self._rows("SELECT id, status, instance_id FROM investigations WHERE dedupe_key=? ORDER BY id",
                          (dedupe_key,))

    def investigation_by_instance(self, instance_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM investigations WHERE instance_id=?", (instance_id,))
        return self._decode(rows[0]) if rows else None

    def update_investigation(self, inv_id: int, **fields) -> None:
        """Set status / stage / plan / report / error. dicts are stored as JSON."""
        allowed = {"status", "stage", "plan", "report", "error"}
        cols = [k for k in fields if k in allowed]
        if not cols:
            return
        vals = [json.dumps(fields[k]) if isinstance(fields[k], (dict, list)) else fields[k] for k in cols]
        self._exec(f"UPDATE investigations SET {', '.join(c + '=?' for c in cols)} WHERE id=?", (*vals, inv_id))

    def add_step(self, inv_id: int, step: dict) -> None:
        with self._lock:
            row = self._db.execute("SELECT steps FROM investigations WHERE id=?", (inv_id,)).fetchone()
            steps = json.loads(row["steps"]) + [{"t": time.time(), **step}]
            self._db.execute("UPDATE investigations SET steps=? WHERE id=?", (json.dumps(steps), inv_id))
            self._db.commit()

    def finish_investigation(self, inv_id: int, status: str, report: dict | None = None, error: str | None = None):
        self._exec(
            "UPDATE investigations SET status=?, report=?, error=? WHERE id=?",
            (status, json.dumps(report) if report else None, error, inv_id),
        )

    @staticmethod
    def _decode(r: dict) -> dict:
        r["event"] = json.loads(r["event"])
        r["steps"] = json.loads(r["steps"])
        r["report"] = json.loads(r["report"]) if r["report"] else None
        r["plan"] = json.loads(r["plan"]) if r.get("plan") else None
        return r

    def investigations(self, limit: int = 10) -> list[dict]:
        rows = self._rows("SELECT * FROM investigations ORDER BY id DESC LIMIT ?", (limit,))
        return [self._decode(r) for r in rows]

    # ── proposals (workflow engine) ─────────────────────────────────────────
    def save_proposal(self, proposal_id: str, files: list[dict], commit_subject: str) -> None:
        self._exec(
            "INSERT INTO proposals (proposal_id, ts, files, commit_subject) VALUES (?,?,?,?)"
            " ON CONFLICT(proposal_id) DO UPDATE SET ts=excluded.ts, files=excluded.files,"
            " commit_subject=excluded.commit_subject",
            (proposal_id, time.time(), json.dumps(files), commit_subject),
        )

    def delete_proposal(self, proposal_id: str) -> None:
        self._exec("DELETE FROM proposals WHERE proposal_id=?", (proposal_id,))

    def proposal(self, proposal_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,))
        if not rows:
            return None
        return {"files": json.loads(rows[0]["files"]), "commit_subject": rows[0]["commit_subject"]}

    # ── audit (workflow engine) ─────────────────────────────────────────────
    def audit_append(self, instance_id: str, key: str, kind: str, actor: str, summary: str,
                     data: dict | None = None) -> bool:
        """Append one entry to the instance's chain. Returns False if `key` is already there."""
        payload = canonical(data or {})
        with self._lock:
            if self._db.execute("SELECT 1 FROM audit WHERE instance_id=? AND key=?", (instance_id, key)).fetchone():
                return False
            last = self._db.execute(
                "SELECT hash FROM audit WHERE instance_id=? ORDER BY id DESC LIMIT 1", (instance_id,)).fetchone()
            prev = last["hash"] if last else GENESIS
            ts = time.time()
            h = entry_hash(prev, instance_id, key, ts, kind, actor, summary, payload)
            self._db.execute(
                "INSERT INTO audit (instance_id, key, ts, kind, actor, summary, data, prev_hash, hash)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (instance_id, key, ts, kind, actor, summary, payload, prev, h),
            )
            self._db.commit()
            return True

    def audit_entries(self, instance_id: str) -> list[dict]:
        rows = self._rows("SELECT * FROM audit WHERE instance_id=? ORDER BY id", (instance_id,))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def audit_verify(self, instance_id: str) -> dict:
        """Recompute the chain. `ok` is False if any entry was changed, removed or reordered."""
        rows = self._rows("SELECT * FROM audit WHERE instance_id=? ORDER BY id", (instance_id,))
        prev = GENESIS
        for r in rows:
            want = entry_hash(prev, r["instance_id"], r["key"], r["ts"], r["kind"], r["actor"], r["summary"], r["data"])
            if r["prev_hash"] != prev or r["hash"] != want:
                return {"ok": False, "entries": len(rows), "broken_at": r["key"], "head": None}
            prev = r["hash"]
        return {"ok": True, "entries": len(rows), "broken_at": None, "head": prev if rows else None}

    def approved_plan(self, plan_hash: str) -> dict | None:
        """The approval entry for this exact plan, if one was recorded with decision=approved."""
        rows = self._rows("SELECT data FROM audit WHERE kind='approval' ORDER BY id DESC")
        for r in rows:
            d = json.loads(r["data"])
            if d.get("plan_hash") == plan_hash and d.get("decision") == "approved":
                return d
        return None

    def approved_plan_for_branch(self, repo: str, branch: str) -> dict | None:
        rows = self._rows("SELECT data FROM audit WHERE kind='approval' ORDER BY id DESC")
        for r in rows:
            d = json.loads(r["data"])
            if d.get("decision") == "approved" and d.get("branch") == branch and d.get("repo", "").lower() == repo.lower():
                return d
        return None


_ledger: Ledger | None = None


def get_ledger() -> Ledger:
    """One ledger per process: the HTTP handlers and the workflow activities share it."""
    global _ledger
    if _ledger is None:
        _ledger = Ledger(os.environ.get("LEDGER_PATH", "/data/ledger.db"))
    return _ledger
