"""The orchestrators, driven without Dapr: each yield is answered by a script.

This checks the decisions the workflow makes (retry, skip, wait, stop). That Dapr really
persists and replays them is what bench/bench.py checks, against a real sidecar.
"""
import json

import pytest

import workflow as wf
from dapr.ext.workflow import TaskFailedError
from policy import plan_hash

CFG = {"repo": "acme/checkout", "dry_run": False, "approval_envs": ["prod"], "approval_timeout_s": 60,
       "mcp_attempts": 4, "mcp_first_s": 1, "mcp_max_s": 3}
BASE = {"inv_id": 1, "instance_id": "i1"}
FILES = [{"path": "apps/payment/money.go", "content": "package main\n"}]
H = plan_hash("acme/checkout", "ai-sre/fix-abc1234-prod", FILES)
PLAN = {"plan_hash": H, "instance_id": "i1", "repo": "acme/checkout", "mode": "new_pr", "branch": "ai-sre/fix-abc1234-prod",
        "base": "main", "pr_number": None, "files": FILES, "commit_message": f"fix: x\n\nAI-SRE-Plan: {H}",
        "title": "fix: x", "body": f"report\n<!-- AI-SRE-Plan: {H} -->"}
PR_PLAN = {**PLAN, "mode": "pr", "branch": "feat/x", "base": None, "pr_number": "17"}


class Event:
    def __init__(self):
        self.result = None

    def get_result(self):
        return self.result


class Ctx:
    """Records what the orchestrator asked for. Tasks are plain tuples."""
    instance_id = "i1"

    def __init__(self):
        self.status, self.calls = [], []

    def call_activity(self, name, *, input=None, retry_policy=None):
        return ("activity", name, input)

    def call_child_workflow(self, name, *, input=None, instance_id=None, retry_policy=None):
        return ("child", name, input)

    def create_timer(self, fire_at):
        return ("timer", fire_at.total_seconds())

    def wait_for_external_event(self, name):
        return Event()

    def set_custom_status(self, s):
        self.status.append(s)


@pytest.fixture(autouse=True)
def plain_combinators(monkeypatch):
    monkeypatch.setattr(wf, "when_all", lambda tasks: ("all", tasks))
    monkeypatch.setattr(wf, "when_any", lambda tasks: ("any", tasks))


def drive(gen, answer, ctx=None):
    """Run an orchestrator generator to the end. answer(task) returns the result of that yield, or raises."""
    log = []
    try:
        task = next(gen)
        while True:
            log.append(task)
            try:
                res = answer(task)
            except TaskFailedError as e:
                task = gen.throw(e)
                continue
            task = gen.send(res)
    except StopIteration as stop:
        return stop.value, log


def task_failed(message):
    """A TaskFailedError as the SDK raises it into an orchestrator (its constructor wants a protobuf)."""
    e = TaskFailedError.__new__(TaskFailedError)
    Exception.__init__(e, message)
    return e


def ok(text):
    return {"content": [{"type": "text", "text": text}]}


def err(text):
    return {"isError": True, "content": [{"type": "text", "text": text}]}


DOWN = err('call-tool: initial call failed for "grafana": connection refused (tool "list_datasources")')


def tools(log):
    return [t[1].rsplit(".", 1)[-1] for t in log if t[0] == "child"]


def test_classify():
    assert wf.classify(ok("fine")) == "ok"
    assert wf.classify(DOWN) == "unavailable"
    assert wf.classify(err("beforeCallTool: task failed with an error: writes to main are not allowed")) == "denied"
    assert wf.classify(err("failed to create branch: 422 Reference already exists")) == "tool_error"
    assert wf.classify(err('call-tool: missing required argument(s) for tool "x": owner')) == "tool_error"


def test_mcp_call_retries_on_timers_with_backoff_then_succeeds():
    answers = iter([DOWN, DOWN, DOWN, ok("[datasources]")])
    res, log = drive(wf.mcp_call(Ctx(), BASE, CFG, "grafana", "list_datasources", {}, "metrics:0"),
                     lambda t: next(answers) if t[0] == "child" else None)
    assert res == {"status": "ok", "text": "[datasources]", "attempts": 4}
    assert [t[1] for t in log if t[0] == "timer"] == [1, 2, 3]                 # 1s, 2s, capped at mcp_max_s
    audits = [t[2]["audit"]["key"] for t in log if t[0] == "activity" and t[2].get("audit")]
    assert audits == ["mcp:metrics:0:unavailable", "mcp:metrics:0:recovered"]


def test_mcp_call_gives_up_after_the_budget_and_does_not_retry_real_errors():
    res, log = drive(wf.mcp_call(Ctx(), BASE, CFG, "grafana", "list_datasources", {}, "x"),
                     lambda t: DOWN if t[0] == "child" else None)
    assert res["status"] == "unavailable" and res["attempts"] == 4 and tools(log) == ["list_datasources"] * 4

    res, log = drive(wf.mcp_call(Ctx(), BASE, CFG, "github", "create_branch", {}, "x"),
                     lambda t: err("422 Reference already exists") if t[0] == "child" else None)
    assert res["status"] == "tool_error" and len(tools(log)) == 1

    def not_registered(t):
        if t[0] == "child":
            raise task_failed("workflow named 'dapr.internal.mcp.grafana.CallTool.x' is not registered")
    res, _ = drive(wf.mcp_call(Ctx(), BASE, CFG, "grafana", "x", {}, "x"), not_registered)
    assert res["status"] == "unavailable"


def github(state):
    """A scripted GitHub: `state` says what is already there."""
    def answer(t):
        if t[0] != "child":
            return None
        tool, args = t[1].rsplit(".", 1)[-1], t[2]["arguments"]
        if tool == "create_branch":
            return err("422 Reference already exists") if state.get("branch") else ok('{"ref": "refs/heads/b"}')
        if tool == "list_commits":
            msgs = ["feat: x"] + ([f"fix\n\nAI-SRE-Plan: {H}"] if state.get("commit") else [])
            return ok(json.dumps([{"sha": f"sha{i}", "commit": {"message": m}} for i, m in enumerate(msgs)]))
        if tool == "push_files":
            return ok('{"object": {"sha": "newsha1234"}}')
        if tool == "list_pull_requests":
            prs = [{"number": 9, "html_url": "https://github.com/acme/checkout/pull/9", "head": {"ref": args["head"].split(":")[1]}}]
            return ok(json.dumps(prs if state.get("pr") else []))
        if tool == "create_pull_request":
            return ok('{"id": "1", "url": "https://github.com/acme/checkout/pull/101"}')
        if tool == "issue_read":
            return ok(json.dumps([{"body": f"<!-- AI-SRE-Plan: {H} -->"}] if state.get("comment") else []))
        if tool == "add_issue_comment":
            return ok('{"id": "1"}')
        raise AssertionError(tool)
    return answer


def test_remediate_new_pr_from_scratch():
    res, log = drive(wf.remediate(Ctx(), BASE, CFG, PLAN), github({}))
    assert tools(log) == ["create_branch", "list_commits", "push_files", "list_pull_requests", "create_pull_request"]
    assert res == {"ok": True, "action": "opened_pr", "pr_url": "https://github.com/acme/checkout/pull/101", "commit": "newsha1234"}
    push = next(t for t in log if t[0] == "child" and t[1].endswith("push_files"))[2]["arguments"]
    assert push["message"] == PLAN["commit_message"] and push["files"] == FILES and push["branch"] == PLAN["branch"]


def test_remediate_second_attempt_writes_nothing():
    res, log = drive(wf.remediate(Ctx(), BASE, CFG, PLAN), github({"branch": 1, "commit": 1, "pr": 1}))
    assert tools(log) == ["create_branch", "list_commits", "list_pull_requests"]       # create_branch is refused by GitHub
    assert res["ok"] and res["pr_url"].endswith("/pull/9") and res["commit"] == "sha1"
    skipped = [t[2]["audit"]["key"] for t in log if t[0] == "activity" and t[2]["audit"]["data"].get("skipped")]
    assert skipped == ["action:branch", "action:commit", "action:pr"]


def test_remediate_resumes_after_a_partial_attempt():
    # the commit landed, then the worker died before the pull request was opened
    res, log = drive(wf.remediate(Ctx(), BASE, CFG, PLAN), github({"branch": 1, "commit": 1}))
    assert tools(log) == ["create_branch", "list_commits", "list_pull_requests", "create_pull_request"]
    assert res["action"] == "opened_pr"


def test_remediate_pr_mode_and_idempotent_comment():
    res, log = drive(wf.remediate(Ctx(), BASE, CFG, PR_PLAN), github({}))
    assert tools(log) == ["list_commits", "push_files", "issue_read", "add_issue_comment"]
    assert res["action"] == "pushed_fix_to_pr" and res["pr_url"].endswith("/pull/17")
    res, log = drive(wf.remediate(Ctx(), BASE, CFG, PR_PLAN), github({"commit": 1, "comment": 1}))
    assert tools(log) == ["list_commits", "issue_read"]


def test_remediate_stops_on_a_policy_denial():
    def answer(t):
        if t[0] == "child" and t[1].endswith("push_files"):
            return err("beforeCallTool: task failed with an error: no approved plan covers this write")
        return github({})(t)
    res, log = drive(wf.remediate(Ctx(), BASE, CFG, PR_PLAN), answer)
    assert res["ok"] is False and "no approved plan" in res["error"]
    assert tools(log) == ["list_commits", "push_files"]                         # nothing after the refusal


# ── the whole investigation ─────────────────────────────────────────────────────
DIAG = {"root_cause": "rc", "offending_change": "oc", "evidence": [], "fix_summary": "fs", "action": "proposed_fix",
        "confidence": "high"}
FIND = [{"stage": s, "ok": True, "findings": {"summary": s, "evidence": []}} for s in ("metrics", "history", "impact")]


def investigation(ev, *, decisions=(), built=None, stages_result=FIND):
    """Drive canary_investigation. `decisions` answers the approval waits in order; None means the timer wins."""
    decisions = iter(decisions)
    ctx = Ctx()

    def answer(t):
        if t[0] == "all":
            return stages_result
        if t[0] == "any":
            event, timer = t[1]
            d = next(decisions)
            if d is None:
                return timer
            event.result = d
            return event
        if t[0] == "activity" and t[1] == "run_agent_stage":
            return {"result": DIAG, "proposal": {"files": FILES, "commit_subject": "fix: x"}}
        if t[0] == "activity" and t[1] == "build_plan":
            return built or {"plan": PLAN if ev["env"] == "prod" else PR_PLAN}
        return github({})(t)

    out, log = drive(wf.canary_investigation(ctx, {"inv_id": 1, "event": ev, "cfg": CFG}), answer)
    audit = [t[2]["audit"]["key"] for t in log if t[0] == "activity" and t[1] == "record" and t[2].get("audit")]
    return out, log, audit, ctx


EV = {"env": "prod", "image": "img:1", "canaryHash": "c1", "gitSha": "abc1234"}


def test_staging_is_approved_by_policy_and_remediated():
    out, log, audit, ctx = investigation({**EV, "env": "staging", "sourcePR": "17", "sourceBranch": "feat/x"})
    assert out["outcome"] == "remediated" and out["action"] == "pushed_fix_to_pr"
    assert "approval:auto" in audit and audit[-1] == "completed"
    assert ctx.status == ["evidence", "diagnose", "remediation", "remediated"]


def test_prod_waits_and_ignores_an_approval_for_another_plan():
    wrong = {"decision": "approved", "approver": "sam", "plan_hash": "f" * 64}
    right = {"decision": "approved", "approver": "sam", "plan_hash": H}
    out, log, audit, ctx = investigation(EV, decisions=[wrong, right])
    assert out["outcome"] == "remediated" and out["action"] == "opened_pr" and out["plan_hash"] == H
    assert sum(t[0] == "any" for t in log) == 2                                  # it went back to waiting once
    assert "awaiting approval" in ctx.status
    first_write = next(i for i, t in enumerate(log) if t[0] == "child" and "github" in t[1])
    accepted = next(i for i, t in enumerate(log) if t[0] == "activity" and (t[2].get("audit") or {}).get("key") == "approval:accepted")
    assert accepted < first_write                                                # nothing touches GitHub before the decision


def test_prod_rejected_or_expired_writes_nothing():
    for decisions, outcome in (([{"decision": "rejected", "approver": "sam", "plan_hash": H}], "rejected"),
                               ([None], "approval_expired")):
        out, log, audit, _ = investigation(EV, decisions=decisions)
        assert out["outcome"] == outcome and not tools(log)
        assert audit[-1] == "completed"


def test_no_plan_and_failed_stage_end_without_writes():
    out, log, _, _ = investigation(EV, built={"plan": None, "reason": "policy: x is a protected path", "denied": True})
    assert out["outcome"] == "policy_denied" and out["status"] == "done" and not tools(log)
    failed = [FIND[0], {"stage": "history", "ok": False, "error": "MCP server github unavailable after 4 attempts (history stage)"}, FIND[2]]
    out, log, _, _ = investigation(EV, stages_result=failed)
    assert out["status"] == "error" and "github unavailable" in out["error"] and not tools(log)
    assert not any(t[0] == "activity" and t[1] == "run_agent_stage" for t in log)   # no diagnosis on partial evidence


def test_instance_ids_are_deterministic():
    a = wf.instance_id_for(EV)
    assert a == wf.instance_id_for(dict(EV)) and a.startswith("canary-prod-c1-")
    assert wf.instance_id_for({**EV, "canaryHash": "c2"}) != a
    assert wf.instance_id_for(EV, attempt=2) == a + "-r2"
