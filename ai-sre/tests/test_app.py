"""The HTTP surface of the workflow engine: dedupe, propose_fix, approvals, the execution record."""
import pytest
from fastapi.testclient import TestClient

import app as service
from policy import plan_hash

EV = {"event": "aborted", "env": "prod", "image": "img:app", "canaryHash": "c0ffee", "gitSha": "abc1234"}
FILES = [{"path": "apps/payment/money.go", "content": "package main\n"}]


@pytest.fixture
def api(monkeypatch):
    sent = {"scheduled": [], "events": []}
    monkeypatch.setattr(service.wf, "state", lambda iid: None)
    monkeypatch.setattr(service.wf, "schedule", lambda iid, inv_id, ev: sent["scheduled"].append(iid) or iid)
    monkeypatch.setattr(service.wf, "raise_approval", lambda iid, data: sent["events"].append((iid, data)))
    monkeypatch.setattr(service.wf, "history", lambda iid: [{"type": "EXECUTION_STARTED"}])
    client = TestClient(service.app)
    client.sent = sent
    return client


def awaiting(api, ev):
    """Start an investigation and put it where the workflow would: plan recorded, waiting for approval."""
    r = api.post("/hooks/rollout", json=ev).json()
    iid = r["instance"]
    h = plan_hash("acme/checkout", "ai-sre/fix", FILES)
    plan = {"plan_hash": h, "repo": "acme/checkout", "mode": "new_pr", "branch": "ai-sre/fix", "base": "main",
            "pr_number": None, "title": "fix: x", "files": FILES}
    service.ledger.update_investigation(r["investigation"], status="awaiting_approval", plan=plan, stage="approval")
    service.ledger.audit_append(iid, "received", "signal", "argo-rollouts", "aborted", ev)
    return iid, h


def test_one_workflow_per_canary_and_a_new_instance_when_forced(api):
    ev = {**EV, "canaryHash": "dedupe"}
    first = api.post("/hooks/rollout", json=ev).json()
    again = api.post("/hooks/rollout", json=ev).json()
    assert first["instance"].startswith("canary-prod-dedupe-") and again == {"skipped": first["investigation"], "instance": first["instance"]}
    forced = api.post("/investigate", json=ev).json()
    assert forced["instance"] == first["instance"] + "-r1"
    assert api.sent["scheduled"] == [first["instance"], forced["instance"]]
    other = api.post("/hooks/rollout", json={**ev, "canaryHash": "another"}).json()
    assert other["instance"] != first["instance"]


def test_an_instance_dapr_already_runs_is_not_scheduled_again(api, monkeypatch):
    monkeypatch.setattr(service.wf, "state", lambda iid: {"runtime_status": "RUNNING"})
    r = api.post("/hooks/rollout", json={**EV, "canaryHash": "ledgerlost"}).json()
    assert "skipped" in r and api.sent["scheduled"] == []


def test_sidecar_down_is_a_503_not_a_silent_loss(api, monkeypatch):
    def down(*a):
        raise ConnectionError("sidecar unreachable")
    monkeypatch.setattr(service.wf, "schedule", down)
    r = api.post("/hooks/rollout", json={**EV, "canaryHash": "nosidecar"})
    assert r.status_code == 503
    assert service.ledger.investigations(1)[0]["status"] == "error"


def test_propose_fix_stages_only_for_a_running_investigation_and_applies_policy(api):
    iid = api.post("/hooks/rollout", json={**EV, "canaryHash": "propose"}).json()["instance"]
    assert service.propose_fix("someone-else", FILES, "fix").startswith("REJECTED: unknown proposal_id")
    assert "protected path" in service.propose_fix(iid, [{"path": ".github/workflows/ci.yml", "content": "x"}], "fix")
    assert service.ledger.proposal(iid) is None
    assert service.propose_fix(iid, FILES, "fix: money").startswith("STAGED: 1 file(s)")
    assert service.ledger.proposal(iid) == {"files": FILES, "commit_subject": "fix: money"}


def test_hitl_webhook_denies_every_agent_write_in_this_engine(api):
    r = api.post("/hitl/policy", json={"items": [{"tool_name": "push_files", "arguments": {"branch": "feat/x"}}]}).json()
    assert r["approved"] is False and "propose_fix" in r["reason"]


def test_approval_validation_and_delivery(api):
    iid, h = awaiting(api, {**EV, "canaryHash": "approve"})
    post = lambda body: api.post(f"/approvals/{iid}", json=body)      # noqa: E731
    assert post({"decision": "approve", "plan_hash": h}).status_code == 400                       # who?
    assert post({"decision": "maybe", "approver": "sam", "plan_hash": h}).status_code == 400
    assert post({"decision": "approve", "approver": "sam", "plan_hash": "0" * 64}).status_code == 409
    assert api.post("/approvals/nope", json={"decision": "approve", "approver": "sam", "plan_hash": h}).status_code == 404
    assert api.sent["events"] == []

    ok = post({"decision": "approve", "approver": "sam", "plan_hash": h})
    assert ok.status_code == 200 and ok.json()["recorded"] == "approved"
    (to, data), = api.sent["events"]
    assert to == iid and data["decision"] == "approved" and data["approver"] == "sam" and data["branch"] == "ai-sre/fix"
    # recorded before the workflow sees it, so the github hook can find it
    assert service.ledger.approved_plan(h)["approver"] == "sam"
    # the same decision again is delivered again (it may have been lost); the opposite one is refused
    assert post({"decision": "approve", "approver": "pat", "plan_hash": h}).status_code == 200
    assert api.sent["events"][-1][1]["approver"] == "sam"
    assert post({"decision": "reject", "approver": "pat", "plan_hash": h}).status_code == 409


def test_approval_token(api, monkeypatch):
    monkeypatch.setattr(service, "APPROVAL_TOKEN", "s3cret")
    iid, h = awaiting(api, {**EV, "canaryHash": "token"})
    body = {"decision": "approve", "approver": "sam", "plan_hash": h}
    assert api.post(f"/approvals/{iid}", json=body).status_code == 403
    assert api.post(f"/approvals/{iid}", json=body, headers={"X-Approval-Token": "s3cret"}).status_code == 200


def test_not_waiting_means_no_approval(api):
    iid = api.post("/hooks/rollout", json={**EV, "canaryHash": "early"}).json()["instance"]
    r = api.post(f"/approvals/{iid}", json={"decision": "approve", "approver": "sam", "plan_hash": "x"})
    assert r.status_code == 409 and "not awaiting approval" in r.json()["error"]


def test_execution_record_and_pages(api):
    iid, h = awaiting(api, {**EV, "canaryHash": "record"})
    api.post(f"/approvals/{iid}", json={"decision": "approve", "approver": "sam", "plan_hash": h})
    service.ledger.audit_append(iid, "action:commit", "action", "workflow", "pushed", {"plan_hash": h, "commit": "abc"})
    rec = api.get(f"/api/audit/{iid}").json()
    assert rec["chain"]["ok"] and rec["chain"]["entries"] == 3
    assert rec["checks"] == {"approved_plan_hash": h, "applied_plan_hash": h, "applied_matches_approved": True}
    assert [e["kind"] for e in rec["entries"]] == ["signal", "approval", "action"]
    assert rec["workflow"]["history"] == [{"type": "EXECUTION_STARTED"}]
    assert api.get("/api/audit/unknown").status_code == 404
    # a write recorded for a plan nobody approved fails the check
    service.ledger.audit_append(iid, "action:pr", "action", "workflow", "opened", {"plan_hash": "f" * 64})
    assert api.get(f"/api/audit/{iid}").json()["checks"]["applied_matches_approved"] is False

    assert api.get(f"/api/plan/{iid}").json()["plan"]["files"] == FILES
    page = api.get("/").text
    assert "Waiting for approval" in page and h[:16] in page and "decide('" in page and "durable: Dapr Workflow" in page
    assert api.get("/api/state").json()["engine"] == "dapr"
