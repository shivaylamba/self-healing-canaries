"""The investigation as a Dapr Workflow (AI_SRE_ENGINE=dapr).

    Argo Rollouts aborts a canary
      └─ canary_investigation                    one instance per (env, image, canary hash)
           ├─ evidence_stage: metrics  ┐
           ├─ evidence_stage: history  ├─ in parallel; each: MCP seeds through Dapr, then the agent
           ├─ evidence_stage: impact   ┘
           ├─ run_agent_stage: diagnose          correlates, stages a fix with propose_fix
           ├─ build_plan                         code decides where the fix goes; policy check
           ├─ approval                           auto by policy, or wait for a human (with a deadline)
           ├─ remediation                        GitHub MCP calls through Dapr, each one checked by the
           │                                     github_policy hook and skipped if already applied
           └─ record                             report + audit chain

What Dapr holds: the workflow history (every stage result, the plan, the approval, each
GitHub call) in the actor state store. A restart replays the history and continues at the
first step with no recorded result. MCP calls run inside the sidecar as Dapr's built-in
`dapr.internal.mcp.<server>.CallTool.<tool>` workflows, so they do not depend on this
process being up, and a server that is down shows as an error result that the workflow
retries on a durable timer.

The functions that take a DaprWorkflowContext are orchestrators: they are replayed, so they
read no clock, no environment and no database. Everything like that happens in activities.
"""
import asyncio
import hashlib
import logging
import os
import threading
from datetime import timedelta

from dapr.ext.workflow import (DaprWorkflowClient, DaprWorkflowContext, RetryPolicy, TaskFailedError,
                               WorkflowActivityContext, WorkflowRuntime, when_all, when_any)

from agent import DRY_RUN, GITHUB_REPO, run_aura
from ledger import get_ledger
from policy import WORKFLOW_WRITE_TOOLS, authorize_workflow_call, plan_hash_in
from remediation import (build_plan, find_commit, find_open_pr, has_comment, plan_summary, pr_url_in,
                         pushed_sha)
from stages import EVIDENCE_STAGES, parse_stage, seeds, stage_prompt

log = logging.getLogger("ai-sre.workflow")

WORKFLOW = "canary_investigation"
AGENT_STAGE_TIMEOUT_S = 600


def config() -> dict:
    """Read once, when an investigation is scheduled, and carried in the workflow input."""
    approval_envs = [e.strip() for e in os.environ.get("AI_SRE_APPROVAL_ENVS", "prod").split(",") if e.strip()]
    return {
        "repo": GITHUB_REPO,
        "dry_run": DRY_RUN,
        "approval_envs": approval_envs,
        "approval_timeout_s": int(os.environ.get("AI_SRE_APPROVAL_TIMEOUT_S", "1800")),
        "mcp_attempts": int(os.environ.get("AI_SRE_MCP_RETRY_ATTEMPTS", "8")),
        "mcp_first_s": float(os.environ.get("AI_SRE_MCP_RETRY_FIRST_S", "2")),
        "mcp_max_s": float(os.environ.get("AI_SRE_MCP_RETRY_MAX_S", "30")),
    }


def dedupe_key(ev: dict) -> str:
    return f"{ev['env']}|{ev['image']}|{ev.get('canaryHash') or ''}"


def instance_id_for(ev: dict, attempt: int = 0) -> str:
    """Deterministic: a notification Rollouts sends twice names the same workflow instance."""
    digest = hashlib.sha256(dedupe_key(ev).encode()).hexdigest()[:10]
    base = f"canary-{ev['env']}-{ev.get('canaryHash') or 'nohash'}-{digest}"
    return base if attempt == 0 else f"{base}-r{attempt}"


# ── small pure helpers the orchestrators use ────────────────────────────────────

def _audit(key: str, kind: str, actor: str, summary: str, data: dict | None = None) -> dict:
    return {"key": key, "kind": kind, "actor": actor, "summary": summary, "data": data or {}}


def _thought(text: str) -> dict:
    return {"kind": "thought", "text": text}


def _tool(name: str, args: str) -> dict:
    return {"kind": "tool", "name": name, "args": args[:600]}


def result_text(res: dict | None) -> str:
    return "\n".join(c.get("text", "") for c in (res or {}).get("content") or []
                     if isinstance(c, dict) and c.get("type") == "text")


def classify(res: dict | None) -> str:
    """ok | unavailable | denied | tool_error, from an MCP CallToolResult as Dapr returns it.

    Dapr's CallTool workflow completes even when the call could not be made: a transport
    failure comes back as isError with text starting "call-tool:", a refusal by a
    beforeCallTool hook as isError with text starting "beforeCallTool:". Anything else
    with isError is the MCP server's own answer.
    """
    if not (res or {}).get("isError"):
        return "ok"
    text = result_text(res)
    if text.startswith("beforeCallTool:"):
        return "denied"
    if text.startswith("call-tool:") and "missing required argument" not in text:
        return "unavailable"
    return "tool_error"


def mcp_call(ctx: DaprWorkflowContext, base: dict, cfg: dict, server: str, tool: str, args: dict, label: str):
    """Call one MCP tool through Dapr. Retries while the server is unavailable, on durable timers.

    A generator: use `res = yield from mcp_call(...)`. Returns {"status", "text", "attempts"}.
    """
    delay = cfg["mcp_first_s"]
    attempts = cfg["mcp_attempts"]
    name = f"dapr.internal.mcp.{server}.CallTool.{tool}"
    for attempt in range(1, attempts + 1):
        try:
            res = yield ctx.call_child_workflow(name, input={"arguments": args})
        except TaskFailedError as e:      # e.g. the sidecar has not registered this server's tools
            res = {"isError": True, "content": [{"type": "text", "text": f"call-tool: {e}"}]}
        status, text = classify(res), result_text(res)
        if status != "unavailable":
            if attempt > 1:
                yield ctx.call_activity("record", input={**base, "audit": _audit(
                    f"mcp:{label}:recovered", "signal", "workflow",
                    f"MCP server {server} answered {tool} on attempt {attempt}", {"attempts": attempt}),
                    "step": _thought(f"MCP server {server} is back: {tool} answered on attempt {attempt}")})
            return {"status": status, "text": text, "attempts": attempt}
        if attempt == attempts:
            break
        entry = {**base, "step": _thought(
            f"MCP server {server} unavailable ({tool}, attempt {attempt}/{attempts}); retrying in {delay:g}s")}
        if attempt == 1:
            entry["audit"] = _audit(f"mcp:{label}:unavailable", "signal", "workflow",
                                    f"MCP server {server} unavailable for {tool}", {"error": text[:300]})
        yield ctx.call_activity("record", input=entry)
        yield ctx.create_timer(timedelta(seconds=delay))
        delay = min(delay * 2, cfg["mcp_max_s"])
    return {"status": "unavailable", "text": text, "attempts": attempts}


AGENT_RETRY = RetryPolicy(first_retry_interval=timedelta(seconds=5), max_number_of_attempts=4,
                          backoff_coefficient=2, max_retry_interval=timedelta(seconds=30))


# ── orchestrators ───────────────────────────────────────────────────────────────

def evidence_stage(ctx: DaprWorkflowContext, inp: dict):
    """One evidence stage: seed MCP calls through Dapr, then the agent. Never raises."""
    stage, ev, cfg = inp["stage"], inp["event"], inp["cfg"]
    base = {"inv_id": inp["inv_id"], "instance_id": inp["instance_id"]}
    seed_results = {}
    for i, s in enumerate(seeds(stage, ev, cfg["repo"])):
        res = yield from mcp_call(ctx, base, cfg, s["server"], s["tool"], s["args"], f"{stage}:{i}")
        if res["status"] == "unavailable":
            return {"stage": stage, "ok": False,
                    "error": f"MCP server {s['server']} unavailable after {res['attempts']} attempts ({stage} stage)"}
        # denied / tool_error: the agent still gets the text; it is evidence of what did not work
        seed_results[f"{s['server']}.{s['tool']}"] = res["text"]
    try:
        out = yield ctx.call_activity("run_agent_stage", retry_policy=AGENT_RETRY, input={
            **base, "stage": stage, "event": ev, "cfg": cfg, "seeds": seed_results})
    except TaskFailedError as e:
        return {"stage": stage, "ok": False, "error": f"{stage} stage failed: {e}"}
    yield ctx.call_activity("record", input={**base, "audit": _audit(
        f"stage:{stage}", "signal", "agent", out["result"].get("summary", ""), out["result"])})
    return {"stage": stage, "ok": True, "findings": out["result"]}


def canary_investigation(ctx: DaprWorkflowContext, inp: dict):
    ev, cfg = inp["event"], inp["cfg"]
    iid = ctx.instance_id
    base = {"inv_id": inp["inv_id"], "instance_id": iid}

    yield ctx.call_activity("record", input={
        **base, "update": {"stage": "evidence"},
        "audit": _audit("received", "signal", "argo-rollouts",
                        f"{ev['env']} canary {ev.get('canaryHash')} aborted ({ev['image']})", ev),
        "step": _thought("durable workflow started: metrics, git history and business impact in parallel")})

    # 1. evidence, in parallel ----------------------------------------------------
    ctx.set_custom_status("evidence")
    try:
        results = yield when_all([
            ctx.call_child_workflow("evidence_stage", instance_id=f"{iid}:{stage}",
                                    input={**base, "stage": stage, "event": ev, "cfg": cfg})
            for stage in EVIDENCE_STAGES])
    except TaskFailedError as e:
        return (yield from _end(ctx, base, "error", error=f"evidence stage failed: {e}"))
    failed = [r for r in results if not r.get("ok")]
    if failed:
        return (yield from _end(ctx, base, "error", error=failed[0]["error"]))
    findings = {r["stage"]: r["findings"] for r in results}

    # 2. correlate and diagnose ---------------------------------------------------
    ctx.set_custom_status("diagnose")
    yield ctx.call_activity("record", input={
        **base, "update": {"stage": "diagnose"},
        "step": _thought("evidence complete: correlating the three findings and diagnosing")})
    try:
        out = yield ctx.call_activity("run_agent_stage", retry_policy=AGENT_RETRY, input={
            **base, "stage": "diagnose", "event": ev, "cfg": cfg, "findings": findings})
    except TaskFailedError as e:
        return (yield from _end(ctx, base, "error", error=f"diagnose stage failed: {e}"))
    diagnosis, proposal = out["result"], out.get("proposal")
    yield ctx.call_activity("record", input={**base, "audit": _audit(
        "diagnosis", "decision", "agent", diagnosis["root_cause"], diagnosis)})

    # 3. plan + policy ------------------------------------------------------------
    built = yield ctx.call_activity("build_plan", input={
        **base, "event": ev, "cfg": cfg, "diagnosis": diagnosis, "proposal": proposal, "findings": findings})
    plan = built.get("plan")
    if not plan:
        yield ctx.call_activity("record", input={**base, "audit": _audit(
            "plan", "decision", "policy" if built.get("denied") else "workflow",
            f"no remediation: {built['reason']}"), "step": _thought(f"no remediation: {built['reason']}")})
        return (yield from _end(ctx, base, "done", diagnosis=diagnosis, findings=findings,
                                outcome="policy_denied" if built.get("denied") else "diagnosis_only"))
    summary = plan_summary(plan)
    target = {"instance_id": iid} | {k: summary[k] for k in ("plan_hash", "repo", "mode", "branch", "base", "pr_number")}
    what = f"plan {plan['plan_hash'][:12]}: {len(plan['files'])} file(s) to {plan['branch']}"
    yield ctx.call_activity("record", input={
        **base, "update": {"plan": plan, "stage": "approval"},
        "audit": _audit("plan", "decision", "workflow", what, summary), "step": _thought(what)})

    # 4. approval -----------------------------------------------------------------
    if ev["env"] in cfg["approval_envs"]:
        ctx.set_custom_status("awaiting approval")
        yield ctx.call_activity("record", input={
            **base, "update": {"status": "awaiting_approval"},
            "step": _thought(f"waiting for a human to approve plan {plan['plan_hash'][:12]} "
                             f"(policy: {ev['env']} needs approval)")})
        deadline = ctx.create_timer(timedelta(seconds=cfg["approval_timeout_s"]))
        while True:
            answer = ctx.wait_for_external_event("approval")
            first = yield when_any([answer, deadline])
            if first == deadline:
                yield ctx.call_activity("record", input={**base, "audit": _audit(
                    "approval:expired", "approval", "workflow",
                    f"no decision within {cfg['approval_timeout_s']}s; nothing was written", target)})
                return (yield from _end(ctx, base, "expired", diagnosis=diagnosis, findings=findings,
                                        outcome="approval_expired"))
            decision = answer.get_result() or {}
            if decision.get("plan_hash") == plan["plan_hash"]:
                break       # an answer about some other plan is ignored; keep waiting for this one
        approver = decision.get("approver") or "unknown"
        if decision.get("decision") != "approved":
            yield ctx.call_activity("record", input={
                **base, "audit": _audit("approval:accepted", "decision", "workflow",
                                        f"rejected by {approver}; nothing was written", target),
                "step": _thought(f"plan rejected by {approver}: {decision.get('reason') or 'no reason given'}")})
            return (yield from _end(ctx, base, "rejected", diagnosis=diagnosis, findings=findings,
                                    outcome="rejected"))
        yield ctx.call_activity("record", input={
            **base, "update": {"status": "running", "stage": "remediation"},
            "audit": _audit("approval:accepted", "decision", "workflow",
                            f"approved by {approver}; applying plan {plan['plan_hash'][:12]}", target),
            "step": _thought(f"plan approved by {approver}")})
    else:
        why = f"{ev['env']} is not in AI_SRE_APPROVAL_ENVS ({', '.join(cfg['approval_envs']) or 'none'})"
        yield ctx.call_activity("record", input={
            **base, "update": {"stage": "remediation"},
            "audit": _audit("approval:auto", "approval", "policy", f"approved by policy: {why}",
                            {**target, "decision": "approved", "approver": "policy:auto", "reason": why}),
            "step": _thought(f"approved by policy: {why}")})

    # 5. remediation --------------------------------------------------------------
    ctx.set_custom_status("remediation")
    done = yield from remediate(ctx, base, cfg, plan)
    if not done["ok"]:
        return (yield from _end(ctx, base, "error", diagnosis=diagnosis, findings=findings,
                                error=f"remediation stopped: {done['error']}. The plan is approved and the "
                                      f"steps are idempotent, so re-running the investigation is safe."))
    return (yield from _end(ctx, base, "done", diagnosis=diagnosis, findings=findings, outcome="remediated",
                            plan=plan, applied=done))


def remediate(ctx: DaprWorkflowContext, base: dict, cfg: dict, plan: dict):
    """Apply the plan through the github MCPServer. Each write is preceded by a look for its own result."""
    owner, repo = plan["repo"].split("/", 1)
    h, branch = plan["plan_hash"], plan["branch"]
    where = {"owner": owner, "repo": repo}

    def gh(tool, args, label):
        return mcp_call(ctx, base, cfg, "github", tool, {**where, **args}, f"remediation:{label}")

    def stop(res, tool):
        what = "GitHub MCP unavailable" if res["status"] == "unavailable" else res["text"][:300]
        return {"ok": False, "error": f"{tool}: {what}"}

    def did(tool, args, summary, data, key):
        return ctx.call_activity("record", input={**base, "step": _tool(tool, args), "audit": _audit(
            f"action:{key}", "action", "workflow", summary, {"plan_hash": h, **data})})

    def skipped(key, text):
        return ctx.call_activity("record", input={**base, "step": _thought(text), "audit": _audit(
            f"action:{key}", "action", "workflow", text, {"plan_hash": h, "skipped": True})})

    # branch (new_pr only)
    if plan["mode"] == "new_pr":
        res = yield from gh("create_branch", {"branch": branch, "from_branch": plan["base"]}, "create_branch")
        if res["status"] == "ok":
            yield did("create_branch", f"{branch} from {plan['base']}", f"created branch {branch}", {}, "branch")
        elif res["status"] == "tool_error" and "already exists" in res["text"].lower():
            yield skipped("branch", f"branch {branch} already exists: not created again")
        else:
            return stop(res, "create_branch")

    # commit: is this plan already on the branch?
    res = yield from gh("list_commits", {"sha": branch, "perPage": 30}, "list_commits")
    if res["status"] in ("unavailable", "denied"):
        return stop(res, "list_commits")
    sha = find_commit(res["text"], h) if res["status"] == "ok" else None
    if sha:
        yield skipped("commit", f"plan {h[:12]} is already on {branch} (commit {sha[:7]}): not pushed again")
    else:
        res = yield from gh("push_files", {"branch": branch, "files": plan["files"],
                                           "message": plan["commit_message"]}, "push_files")
        if res["status"] != "ok":
            return stop(res, "push_files")
        sha = pushed_sha(res["text"]) or "unknown"
        paths = ", ".join(f["path"] for f in plan["files"])
        yield did("push_files", f"{branch}: {paths}", f"pushed {len(plan['files'])} file(s) to {branch} as {sha[:7]}",
                  {"commit": sha, "branch": branch}, "commit")

    # pull request (new_pr) or comment on the PR under test (pr)
    if plan["mode"] == "new_pr":
        res = yield from gh("list_pull_requests", {"head": f"{owner}:{branch}", "state": "open"}, "list_prs")
        if res["status"] in ("unavailable", "denied"):
            return stop(res, "list_pull_requests")
        url = find_open_pr(res["text"], branch) if res["status"] == "ok" else None
        if url:
            yield skipped("pr", f"a pull request for {branch} is already open ({url}): not opened again")
        else:
            res = yield from gh("create_pull_request", {"title": plan["title"], "body": plan["body"],
                                                        "head": branch, "base": plan["base"]}, "create_pr")
            if res["status"] != "ok":
                return stop(res, "create_pull_request")
            url = pr_url_in(res["text"])
            yield did("create_pull_request", f"{branch} → {plan['base']}: {plan['title']}",
                      f"opened pull request {url}", {"pr_url": url}, "pr")
        action = "opened_pr"
    else:
        number = int(plan["pr_number"])
        url = f"https://github.com/{plan['repo']}/pull/{number}"
        res = yield from gh("issue_read", {"method": "get_comments", "issue_number": number}, "get_comments")
        if res["status"] in ("unavailable", "denied"):
            return stop(res, "issue_read")
        if res["status"] == "ok" and has_comment(res["text"], h):
            yield skipped("comment", f"PR #{number} already has the report for plan {h[:12]}: not posted again")
        else:
            res = yield from gh("add_issue_comment", {"issue_number": number, "body": plan["body"]}, "comment")
            if res["status"] != "ok":
                return stop(res, "add_issue_comment")
            yield did("add_issue_comment", f"PR #{number}", f"commented on PR #{number}", {"pr_url": url}, "comment")
        action = "pushed_fix_to_pr"
    return {"ok": True, "action": action, "pr_url": url, "commit": sha}


def _end(ctx: DaprWorkflowContext, base: dict, status: str, *, diagnosis: dict | None = None,
         findings: dict | None = None, outcome: str | None = None, error: str | None = None,
         plan: dict | None = None, applied: dict | None = None):
    """Write the report and close the audit record. The workflow's output is the same summary."""
    outcome = outcome or status
    report = None
    if diagnosis:
        report = {
            "root_cause": diagnosis.get("root_cause", ""),
            "offending_change": diagnosis.get("offending_change", ""),
            "evidence": diagnosis.get("evidence", []),
            "environment_difference": diagnosis.get("environment_difference"),
            "fix_summary": diagnosis.get("fix_summary", ""),
            "action": (applied or {}).get("action", "diagnosis_only"),
            "pr_url": (applied or {}).get("pr_url"),
            "confidence": diagnosis.get("confidence", "low"),
            "outcome": outcome,
            "impact": (findings or {}).get("impact", {}).get("summary"),
            "plan_hash": (plan or {}).get("plan_hash"),
            "commit": (applied or {}).get("commit"),
        }
    summary = {"outcome": outcome, "status": status, "error": error,
               "action": (report or {}).get("action"), "pr_url": (report or {}).get("pr_url"),
               "plan_hash": (plan or {}).get("plan_hash"), "commit": (applied or {}).get("commit")}
    ctx.set_custom_status(outcome)
    yield ctx.call_activity("record", input={
        **base, "update": {"status": status, "stage": outcome, "report": report, "error": error},
        "audit": _audit("completed", "lifecycle", "workflow", f"investigation ended: {outcome}", summary)})
    return summary


def github_policy(ctx: DaprWorkflowContext, inp: dict):
    """beforeCallTool hook on the `github` MCPServer. Raising makes Dapr answer the caller with isError."""
    verdict = yield ctx.call_activity("authorize_github_call", input=inp)
    if not verdict["allow"]:
        raise RuntimeError(verdict["reason"])
    return inp


# ── activities ──────────────────────────────────────────────────────────────────

def record(ctx: WorkflowActivityContext, inp: dict) -> bool:
    """All bookkeeping for the stage UI and the audit record. Safe to run twice:
    the audit entry is keyed, the update is a plain overwrite, and the UI line is
    written only by the run that wrote the audit entry."""
    ledger = get_ledger()
    fresh = True
    if inp.get("audit"):
        a = inp["audit"]
        fresh = ledger.audit_append(inp["instance_id"], a["key"], a["kind"], a["actor"], a["summary"], a.get("data"))
    if inp.get("update"):
        ledger.update_investigation(inp["inv_id"], **inp["update"])
    if inp.get("step") and fresh:
        ledger.add_step(inp["inv_id"], inp["step"])
    return fresh


async def run_agent_stage(ctx: WorkflowActivityContext, inp: dict) -> dict:
    """Give the agent one stage. Returns {"result": the stage's JSON, "proposal": staged fix or None}."""
    ledger = get_ledger()
    stage, ev, cfg, inv_id, iid = inp["stage"], inp["event"], inp["cfg"], inp["inv_id"], inp["instance_id"]
    if stage == "diagnose":
        ledger.delete_proposal(iid)         # a retry starts from a clean slate
    prompt = stage_prompt(stage, ev, cfg["repo"], seed_results=inp.get("seeds"), findings=inp.get("findings"),
                          proposal_id=iid, dry_run=cfg["dry_run"])

    def on_step(step: dict):
        if step["kind"] == "tool":
            log.info("  🔧 [%s] %s %s", stage, step["name"], step["args"][:160])
        ledger.add_step(inv_id, step)

    ledger.add_step(inv_id, _thought(f"stage {stage}: agent started"))
    final = await asyncio.wait_for(run_aura(prompt, on_step), timeout=AGENT_STAGE_TIMEOUT_S)
    result = parse_stage(stage, final)
    if result is None:
        raise ValueError(f"{stage}: the agent finished without the stage's JSON. Last output: {final[-300:]}")
    proposal = None
    if stage == "diagnose":
        proposal = ledger.proposal(iid)
        if result.get("action") == "proposed_fix" and not proposal:
            raise ValueError("diagnose: the agent reported proposed_fix but never called propose_fix")
        if result.get("action") != "proposed_fix":
            proposal = None
    ledger.add_step(inv_id, _thought(f"stage {stage}: {result.get('summary') or result.get('root_cause', 'done')}"))
    return {"result": result, "proposal": proposal}


def build_plan_activity(ctx: WorkflowActivityContext, inp: dict) -> dict:
    return build_plan(inp["event"], inp["diagnosis"], inp.get("proposal"), repo=inp["cfg"]["repo"],
                      dry_run=inp["cfg"]["dry_run"], instance_id=inp["instance_id"], evidence=inp.get("findings"))


def authorize_github_call(ctx: WorkflowActivityContext, inp: dict) -> dict:
    """The policy decision for one call on the github MCPServer, recorded when it is a write."""
    ledger = get_ledger()
    tool, args = inp.get("toolName", ""), inp.get("arguments") or {}

    def approved_plan(plan_hash: str | None = None, branch: str | None = None):
        if plan_hash:
            return ledger.approved_plan(plan_hash)
        return ledger.approved_plan_for_branch(GITHUB_REPO, branch) if branch else None

    reason = authorize_workflow_call(tool, args, github_repo=GITHUB_REPO, dry_run=DRY_RUN,
                                     approved_plan=approved_plan)
    if tool in WORKFLOW_WRITE_TOOLS or reason:
        verdict = "DENY " + reason if reason else "ALLOW"
        log.info("  🛡  policy %s → %s", tool, verdict)
        plan = approved_plan(plan_hash_in(args), args.get("branch") or args.get("head"))
        inv = ledger.investigation_by_instance(plan["instance_id"]) if plan and plan.get("instance_id") else None
        if inv:
            ledger.add_step(inv["id"], _thought(f"policy: {tool} → {verdict}"))
            ledger.audit_append(inv["instance_id"], f"policy:{tool}:{'deny' if reason else 'allow'}", "decision",
                                "policy", f"{tool} → {verdict}", {"tool": tool, "plan_hash": plan.get("plan_hash")})
    return {"allow": reason is None, "reason": reason or ""}


# ── runtime + client ────────────────────────────────────────────────────────────

_runtime: WorkflowRuntime | None = None
_client: DaprWorkflowClient | None = None


def _quiet_sdk() -> None:
    """The SDK logs every replay step at INFO, twice (its own handler and ours). Keep warnings."""
    for name in ("durabletask-worker", "durabletask-client"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.WARNING)
        lg.propagate = False


def start_runtime() -> WorkflowRuntime:
    """Register the workflows and activities and connect to the sidecar, without waiting for it.

    The sidecar may come up after this process (in the pod it waits for the ledger MCP
    endpoint that this process serves), so the connection is made on a background thread
    and the worker keeps retrying until the sidecar answers.
    """
    global _runtime
    if _runtime is None:
        rt = WorkflowRuntime(worker_ready_timeout=3600)
        rt.register_workflow(canary_investigation, name=WORKFLOW)
        rt.register_workflow(evidence_stage, name="evidence_stage")
        rt.register_workflow(github_policy, name="github_policy")
        rt.register_activity(record, name="record")
        rt.register_activity(run_agent_stage, name="run_agent_stage")
        rt.register_activity(build_plan_activity, name="build_plan")
        rt.register_activity(authorize_github_call, name="authorize_github_call")

        def connect():
            try:
                rt.start()
                log.info("workflow worker connected to the Dapr sidecar")
            except Exception:  # noqa: BLE001 - the worker thread keeps retrying on its own
                log.exception("workflow worker is not connected to the Dapr sidecar yet")

        _quiet_sdk()
        threading.Thread(target=connect, name="dapr-workflow-start", daemon=True).start()
        _runtime = rt
    return _runtime


def runtime_ready() -> bool:
    return _runtime is not None and _runtime.wait_for_worker_ready(timeout=0.2)


def stop_runtime() -> None:
    global _runtime
    if _runtime is not None:
        _runtime.shutdown()
        _runtime = None


def client() -> DaprWorkflowClient:
    global _client
    if _client is None:
        _client = DaprWorkflowClient()
        _quiet_sdk()
    return _client


def schedule(instance_id: str, inv_id: int, ev: dict) -> str:
    return client().schedule_new_workflow(
        workflow=WORKFLOW, instance_id=instance_id,
        input={"inv_id": inv_id, "event": ev, "cfg": config()})


def state(instance_id: str) -> dict | None:
    st = client().get_workflow_state(instance_id, fetch_payloads=True)
    if st is None:
        return None
    return {"instance_id": instance_id, "runtime_status": st.runtime_status.name,
            "custom_status": getattr(st, "serialized_custom_status", None),
            "created_at": str(getattr(st, "created_at", "")), "last_updated_at": str(getattr(st, "last_updated_at", "")),
            "output": st.serialized_output}


def raise_approval(instance_id: str, data: dict) -> None:
    client().raise_workflow_event(instance_id, "approval", data=data)


def history(instance_id: str) -> list[dict]:
    """The workflow's own event history from Dapr: the second, independent record of what ran."""
    return [{"event_id": e.event_id, "type": e.event_type.name, "name": e.name,
             "timestamp": e.timestamp.isoformat() + "Z",
             "error": e.failure_details.message if e.failure_details else None}
            for e in client().get_workflow_history(instance_id)]
