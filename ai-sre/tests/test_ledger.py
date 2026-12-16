import sqlite3

from ledger import Ledger

EV = {"env": "prod", "image": "img:1", "canaryHash": "abc"}


def test_audit_chain_appends_once_per_key_and_verifies(tmp_path):
    led = Ledger(str(tmp_path / "l.db"))
    assert led.audit_append("i1", "received", "signal", "argo-rollouts", "aborted", EV)
    assert led.audit_append("i1", "plan", "decision", "workflow", "plan abc", {"plan_hash": "h"})
    assert not led.audit_append("i1", "plan", "decision", "workflow", "plan abc again", {"plan_hash": "other"})
    assert led.audit_append("i2", "received", "signal", "argo-rollouts", "aborted", EV)      # its own chain
    entries = led.audit_entries("i1")
    assert [e["key"] for e in entries] == ["received", "plan"]
    assert entries[0]["prev_hash"] == "0" * 64 and entries[1]["prev_hash"] == entries[0]["hash"]
    assert led.audit_verify("i1") == {"ok": True, "entries": 2, "broken_at": None, "head": entries[1]["hash"]}
    assert led.audit_verify("i2")["ok"]


def test_audit_chain_detects_an_edit_and_a_deletion(tmp_path):
    path = str(tmp_path / "l.db")
    led = Ledger(path)
    for i, key in enumerate(("received", "plan", "approval:human", "action:commit")):
        led.audit_append("i1", key, "decision", "workflow", f"step {i}", {"n": i})
    db = sqlite3.connect(path)
    db.execute("UPDATE audit SET summary='approved by someone else' WHERE key='approval:human'")
    db.commit()
    assert led.audit_verify("i1")["ok"] is False and led.audit_verify("i1")["broken_at"] == "approval:human"
    db.execute("UPDATE audit SET summary='step 2' WHERE key='approval:human'")        # put it back
    db.commit()
    assert led.audit_verify("i1")["ok"]
    db.execute("DELETE FROM audit WHERE key='plan'")
    db.commit()
    assert led.audit_verify("i1")["broken_at"] == "approval:human"                     # its prev_hash now points at nothing


def test_approved_plan_lookup(tmp_path):
    led = Ledger(str(tmp_path / "l.db"))
    data = {"decision": "approved", "plan_hash": "h1", "repo": "acme/checkout", "branch": "feat/x"}
    led.audit_append("i1", "approval:human", "approval", "human:sam", "approved", data)
    led.audit_append("i2", "approval:human", "approval", "human:sam", "rejected", {**data, "decision": "rejected", "plan_hash": "h2"})
    assert led.approved_plan("h1")["branch"] == "feat/x"
    assert led.approved_plan("h2") is None and led.approved_plan("nope") is None
    assert led.approved_plan_for_branch("ACME/checkout", "feat/x")["plan_hash"] == "h1"
    assert led.approved_plan_for_branch("acme/checkout", "feat/y") is None


def test_investigation_fields_and_migration(tmp_path):
    path = str(tmp_path / "l.db")
    # a ledger created before the workflow engine existed
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE investigations (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, env TEXT NOT NULL,"
               " image TEXT NOT NULL, status TEXT NOT NULL, event TEXT NOT NULL, steps TEXT NOT NULL DEFAULT '[]',"
               " report TEXT, error TEXT)")
    db.execute("INSERT INTO investigations (ts, env, image, status, event) VALUES (1, 'prod', 'img:0', 'done', '{\"env\": \"prod\"}')")
    db.commit()
    db.close()
    led = Ledger(path)
    assert led.investigations()[0]["engine"] == "inline" and led.investigations()[0]["plan"] is None
    inv_id = led.start_investigation(EV, engine="dapr", instance_id="i1", dedupe_key="k")
    led.update_investigation(inv_id, status="awaiting_approval", stage="approval", plan={"plan_hash": "h"}, bogus="x")
    inv = led.investigation_by_instance("i1")
    assert (inv["status"], inv["stage"], inv["plan"]) == ("awaiting_approval", "approval", {"plan_hash": "h"})
    assert [r["id"] for r in led.investigations_for_key("k")] == [inv_id]


def test_proposals(tmp_path):
    led = Ledger(str(tmp_path / "l.db"))
    led.save_proposal("i1", [{"path": "a.go", "content": "1"}], "fix: a")
    led.save_proposal("i1", [{"path": "a.go", "content": "2"}], "fix: a again")
    assert led.proposal("i1") == {"files": [{"path": "a.go", "content": "2"}], "commit_subject": "fix: a again"}
    led.delete_proposal("i1")
    assert led.proposal("i1") is None
