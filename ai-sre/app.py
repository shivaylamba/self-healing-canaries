"""AI SRE webhook service.

  POST /hooks/rollout   Argo Rollouts notifications (both clusters) land here.
                        completed -> ledger "passed"
                        aborted   -> ledger "failed" + start an investigation
  POST /investigate     Manually (re)run an investigation for an event (fallback).
  POST /hitl/policy     AURA's HITL webhook: allow or deny each GitHub write (guardrail 2).
  /ledger/mcp           The release ledger as an MCP server, for AURA (and for Dapr).
  GET  /api/state       Ledger + investigations as JSON.
  GET  /                Live page for the stage: ledger and the agent's steps.

AI_SRE_ENGINE picks how an investigation runs:
  inline (default)      one asyncio task in this process. A restart loses it.
  dapr                  a Dapr Workflow (workflow.py). Adds:
  POST /approvals/{id}  a human approves or rejects the plan the workflow is waiting on
  GET  /api/audit/{id}  the execution record: signals, decisions, approvals, actions
  GET  /api/plan/{id}   the full remediation plan, file contents included
"""
import asyncio
import contextlib
import html
import json
import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

import policy
from agent import DRY_RUN, ENGINE, GITHUB_REPO, MODEL, investigate
from ledger import get_ledger

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("ai-sre")

ledger = get_ledger()
wf = None
if ENGINE == "dapr":
    import workflow as wf      # needs the dapr package and, at run time, a Dapr sidecar
# Optional shared secret for POST /approvals (header X-Approval-Token).
APPROVAL_TOKEN = os.environ.get("AI_SRE_APPROVAL_TOKEN", "")

# ── The release ledger as an MCP server (AURA connects to localhost:8080/ledger/mcp) ──
ledger_mcp = FastMCP(
    "release-ledger", stateless_http=True, json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@ledger_mcp.tool()
def get_release_history(limit: int = 20) -> str:
    """Most recent canary verdicts across ALL environments, newest first.
    Each row: env, image, git_sha, pod_hash, verdict (passed|failed), source_pr, source_branch."""
    return json.dumps(ledger.releases(limit), default=str)


@ledger_mcp.tool()
def compare_environments(image: str) -> str:
    """Every verdict recorded for one image, oldest first. Use it to answer:
    'did this exact image pass in another environment before failing here?'"""
    rows = ledger.image_history(image)
    summary: dict[str, list[str]] = {}
    for r in rows:
        summary.setdefault(r["env"], []).append(r["verdict"])
    return json.dumps({"image": image, "verdicts_by_env": summary, "rows": rows}, default=str)


@ledger_mcp.tool()
def propose_fix(proposal_id: str, files: list[dict[str, str]], commit_subject: str) -> str:
    """Stage a code fix for review. This does NOT write to GitHub: the workflow applies the
    staged files after a policy check and an approval.
    proposal_id: the id given in your task. files: a list of {"path": repository-relative path,
    "content": the FULL new content of that file}. commit_subject: one line.
    Answers STAGED, or REJECTED with the reason; if rejected, correct the proposal and call again."""
    inv = ledger.investigation_by_instance(proposal_id)
    if not inv or inv["status"] != "running":
        return "REJECTED: unknown proposal_id. Use the proposal_id from your task exactly."
    if reason := policy.check_files(files):
        ledger.add_step(inv["id"], {"kind": "thought", "text": f"policy: propose_fix → DENY {reason}"})
        return f"REJECTED: {reason}"
    clean = [{"path": f["path"], "content": f["content"]} for f in files]
    ledger.save_proposal(proposal_id, clean, commit_subject)
    return f"STAGED: {len(clean)} file(s). Nothing was written to GitHub. Now return your stage JSON."


_ledger_app = ledger_mcp.streamable_http_app()


@contextlib.asynccontextmanager
async def lifespan(_app):
    if wf:
        wf.start_runtime()
    async with ledger_mcp.session_manager.run():
        yield
    if wf:
        wf.stop_runtime()


app = FastAPI(title="AI SRE", lifespan=lifespan)
app.mount("/ledger", _ledger_app)
_tasks: set[asyncio.Task] = set()
_active: set[int] = set()   # investigations in flight, so policy decisions show up on stage

REQUIRED = ("event", "env", "image")


@app.post("/hooks/rollout")
async def rollout_hook(req: Request):
    ev = await req.json()
    if not all(ev.get(k) for k in REQUIRED):
        return JSONResponse({"error": f"missing one of {REQUIRED}"}, status_code=400)
    log.info("◀ %s env=%s image=%s canary=%s stable=%s pr=%s",
             ev["event"], ev["env"], ev["image"], ev.get("canaryHash"), ev.get("stableHash"), ev.get("sourcePR"))

    if ev["event"] == "completed":
        ledger.record(ev, "passed")
        return {"recorded": "passed"}

    if ev["event"] == "aborted":
        ledger.record(ev, "failed")
        return await start(ev)

    return {"ignored": ev["event"]}


# ── Guardrail 2: AURA's HITL webhook. Every GitHub write is parked until this answers. ──
def _policy(tool: str, a: dict) -> str | None:
    """Return a denial reason, or None to allow."""
    if wf:
        return "workflow engine: stage the fix with propose_fix; the workflow writes after approval"
    return policy.check_write(tool, a, github_repo=GITHUB_REPO, dry_run=DRY_RUN)


@app.post("/hitl/policy")
async def hitl_policy(req: Request):
    body = await req.json()
    reasons = []
    for item in body.get("items", []):
        tool = item.get("tool_name", "")
        args = item.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        reason = _policy(tool, args)
        verdict = "DENY " + reason if reason else "ALLOW"
        log.info("  🛡  policy %s → %s", tool, verdict)
        for inv_id in _active:
            ledger.add_step(inv_id, {"kind": "thought", "text": f"policy: {tool} → {verdict}"})
        if reason:
            reasons.append(f"{tool}: {reason}")
    if reasons:
        return {"approved": False, "reason": "; ".join(reasons)}
    return {"approved": True}


@app.post("/investigate")
async def manual(req: Request):
    ev = await req.json()
    ev.setdefault("event", "aborted")
    return await start(ev, force=True)


async def start(ev: dict, force: bool = False):
    if wf:
        return await start_workflow(ev, force)
    # Idempotency: Rollouts can re-send; one investigation per (env, image) per 30 min.
    if not force and (prior := ledger.recent_investigation(ev["env"], ev["image"])):
        log.info("  skip: investigation #%s already covers %s/%s", prior["id"], ev["env"], ev["image"])
        return {"skipped": prior["id"]}
    inv_id = ledger.start_investigation(ev)
    t = asyncio.create_task(run(inv_id, ev))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return {"investigation": inv_id}


async def start_workflow(ev: dict, force: bool):
    """Dapr engine: one workflow instance per (env, image, canary hash).

    The ledger answers "is this canary already covered" and the deterministic instance id
    is the backstop: Dapr itself will not run a second instance under a live id.
    """
    key = wf.dedupe_key(ev)
    prior = ledger.investigations_for_key(key)
    live = [p for p in prior if p["status"] in ("running", "awaiting_approval", "done")]
    if live and not force:
        log.info("  skip: workflow %s already covers %s", live[-1]["instance_id"], key)
        return {"skipped": live[-1]["id"], "instance": live[-1]["instance_id"]}
    instance_id = wf.instance_id_for(ev, attempt=len(prior))
    # No await between the check above and this insert: two notifications cannot both pass.
    inv_id = ledger.start_investigation(ev, engine="dapr", instance_id=instance_id, dedupe_key=key)
    try:
        existing = await asyncio.wait_for(asyncio.to_thread(wf.state, instance_id), timeout=15)
        if existing and existing["runtime_status"] in ("RUNNING", "PENDING", "SUSPENDED", "COMPLETED"):
            ledger.update_investigation(inv_id, status="skipped",
                                        error=f"workflow {instance_id} already exists in Dapr ({existing['runtime_status']})")
            return {"skipped": inv_id, "instance": instance_id}
        await asyncio.wait_for(asyncio.to_thread(wf.schedule, instance_id, inv_id, ev), timeout=15)
    except Exception as e:  # noqa: BLE001 - the sidecar is not reachable; say so
        log.exception("✘ could not schedule workflow %s", instance_id)
        ledger.update_investigation(inv_id, status="error", error=f"could not schedule the workflow: {type(e).__name__}: {e}")
        return JSONResponse({"error": "workflow engine unavailable", "investigation": inv_id}, status_code=503)
    log.info("▶ investigation #%d: workflow %s", inv_id, instance_id)
    return {"investigation": inv_id, "instance": instance_id}


# ── Dapr engine: human approval, plan, execution record ─────────────────────────
_DECISIONS = {"approve": "approved", "approved": "approved", "reject": "rejected", "rejected": "rejected"}


@app.post("/approvals/{instance_id}")
async def approve(instance_id: str, req: Request):
    """Approve or reject the plan a workflow is waiting on.
    Body: {"decision": "approve" | "reject", "approver": name, "plan_hash": the hash shown, "reason"?}"""
    if not wf:
        return JSONResponse({"error": "approvals need AI_SRE_ENGINE=dapr"}, status_code=404)
    if APPROVAL_TOKEN and req.headers.get("x-approval-token") != APPROVAL_TOKEN:
        return JSONResponse({"error": "missing or wrong X-Approval-Token"}, status_code=403)
    body = await req.json()
    decision = _DECISIONS.get(str(body.get("decision", "")).lower())
    approver = str(body.get("approver") or "").strip()
    if not decision or not approver:
        return JSONResponse({"error": "decision (approve|reject) and approver are required"}, status_code=400)
    inv = ledger.investigation_by_instance(instance_id)
    if not inv:
        return JSONResponse({"error": "no such investigation"}, status_code=404)
    plan = inv["plan"]
    if inv["status"] != "awaiting_approval" or not plan:
        return JSONResponse({"error": f"investigation is {inv['status']}, not awaiting approval"}, status_code=409)
    if body.get("plan_hash") != plan["plan_hash"]:
        return JSONResponse({"error": "plan_hash does not match the plan awaiting approval",
                             "awaiting": plan["plan_hash"]}, status_code=409)
    data = {"decision": decision, "approver": approver, "reason": body.get("reason"), "instance_id": instance_id,
            **{k: plan[k] for k in ("plan_hash", "repo", "mode", "branch", "base", "pr_number")}}
    fresh = ledger.audit_append(instance_id, "approval:human", "approval", f"human:{approver}",
                                f"{decision} by {approver}", data)
    if not fresh:   # already decided: the first decision stands, and is delivered again if it got lost
        recorded = next(e["data"] for e in ledger.audit_entries(instance_id) if e["key"] == "approval:human")
        if recorded["decision"] != decision:
            return JSONResponse({"error": f"already {recorded['decision']} by {recorded['approver']}"}, status_code=409)
        data = recorded
    try:
        await asyncio.wait_for(asyncio.to_thread(wf.raise_approval, instance_id, data), timeout=15)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"recorded, but not delivered to the workflow yet ({type(e).__name__}); "
                                      "send it again"}, status_code=503)
    log.info("  ✍ %s by %s for %s (plan %s)", decision, approver, instance_id, plan["plan_hash"][:12])
    return {"recorded": decision, "instance": instance_id, "plan_hash": plan["plan_hash"]}


@app.get("/api/plan/{instance_id}")
def plan(instance_id: str):
    inv = ledger.investigation_by_instance(instance_id)
    if not inv or not inv["plan"]:
        return JSONResponse({"error": "no plan for this investigation"}, status_code=404)
    return {"status": inv["status"], "plan": inv["plan"]}


@app.get("/api/audit/{instance_id}")
async def audit(instance_id: str):
    """The execution record of one investigation, with its integrity checks."""
    entries = ledger.audit_entries(instance_id)
    if not entries:
        return JSONResponse({"error": "no record for this instance"}, status_code=404)
    approved = [e["data"]["plan_hash"] for e in entries
                if e["kind"] == "approval" and e["data"].get("decision") == "approved"]
    applied = [e["data"].get("plan_hash") for e in entries
               if e["kind"] == "action" and not e["data"].get("skipped")]
    out = {
        "instance_id": instance_id,
        "chain": ledger.audit_verify(instance_id),
        "checks": {
            "approved_plan_hash": approved[-1] if approved else None,
            "applied_plan_hash": applied[-1] if applied else None,
            # every write that happened was for a plan that had been approved
            "applied_matches_approved": all(h in approved for h in applied),
        },
        "entries": entries,
    }
    if wf:
        try:
            out["workflow"] = {
                "state": await asyncio.wait_for(asyncio.to_thread(wf.state, instance_id), timeout=10),
                "history": await asyncio.wait_for(asyncio.to_thread(wf.history, instance_id), timeout=10),
            }
        except Exception as e:  # noqa: BLE001
            out["workflow"] = {"error": f"{type(e).__name__}: {e}"}
    return out


async def run(inv_id: int, ev: dict):
    log.info("▶ investigation #%d: %s canary %s (%s)", inv_id, ev["env"], ev.get("canaryHash"), ev["image"])

    def on_step(step: dict):
        ledger.add_step(inv_id, step)
        if step["kind"] == "tool":
            log.info("  🔧 %s %s", step["name"], step["args"][:160])
        elif step["kind"] == "thought":
            log.info("  💭 %s", step["text"][:200].replace("\n", " "))

    _active.add(inv_id)
    try:
        report = await asyncio.wait_for(investigate(ev, ledger, on_step), timeout=900)
        ledger.finish_investigation(inv_id, "done", report=report.model_dump())
        log.info("✔ #%d %s → %s", inv_id, report.action, report.pr_url)
        log.info("  ROOT CAUSE: %s", report.root_cause)
    except Exception as e:  # noqa: BLE001 — surface everything on stage
        log.exception("✘ #%d failed", inv_id)
        ledger.finish_investigation(inv_id, "error", error=f"{type(e).__name__}: {e}")
    finally:
        _active.discard(inv_id)


@app.get("/api/state")
def state():
    return {"engine": ENGINE, "releases": ledger.releases(), "investigations": ledger.investigations()}


@app.get("/healthz")
def healthz():
    # Deliberately not tied to the sidecar: the sidecar waits for this process's ledger MCP endpoint.
    return {"ok": True, "engine": ENGINE, "workflow_worker": wf.runtime_ready() if wf else None}


# ── Stage UI ────────────────────────────────────────────────────────────────

def _t(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""))


@app.get("/", response_class=HTMLResponse)
def index():
    rel_rows = "".join(
        f"<tr><td>{_t(r['ts'])}</td><td><span class='env {r['env']}'>{_e(r['env'])}</span></td>"
        f"<td><code>{_e(r['image'].split('/')[-1])}</code></td><td><code>{_e(r['pod_hash'])}</code></td>"
        f"<td>{_e('#' + r['source_pr'] if r['source_pr'] else '')}</td>"
        f"<td><span class='v {r['verdict']}'>{_e(r['verdict'])}</span></td></tr>"
        for r in ledger.releases(25)
    ) or "<tr><td colspan=6 class=muted>No rollouts recorded yet.</td></tr>"

    invs = []
    for inv in ledger.investigations(5):
        steps = "".join(
            f"<li class='{s['kind']}'><span class=ts>{_t(s['t'])}</span> "
            + (f"<b>{_e(s['name'])}</b> <code>{_e(s['args'][:220])}</code>" if s["kind"] == "tool"
               else _e(s.get("text", ""))[:300])
            + "</li>"
            for s in inv["steps"] if s["kind"] != "result"
        )
        rep = inv["report"]
        rep_html = ""
        if rep:
            ev_items = "".join(f"<li>{_e(x)}</li>" for x in rep["evidence"])
            pr = f"<a href='{_e(rep['pr_url'])}' target=_blank>{_e(rep['pr_url'])}</a>" if rep.get("pr_url") else "—"
            rep_html = (
                f"<div class=report><h4>Root cause</h4><p>{_e(rep['root_cause'])}</p>"
                f"<h4>Offending change</h4><p>{_e(rep['offending_change'])}</p>"
                + (f"<h4>Environment difference</h4><p>{_e(rep['environment_difference'])}</p>" if rep.get("environment_difference") else "")
                + f"<h4>Evidence</h4><ul>{ev_items}</ul><h4>Fix</h4><p>{_e(rep['fix_summary'])}</p>"
                f"<p><b>{_e(rep['action'])}</b> · {pr} · confidence {_e(rep['confidence'])}</p></div>"
            )
        if inv["error"]:
            rep_html += f"<div class='report err'>{_e(inv['error'])}</div>"
        ev = inv["event"]
        iid, wf_html = inv.get("instance_id"), ""
        if iid:
            wf_html = (f"<div class=wf>Dapr workflow <code>{_e(iid)}</code> · stage <b>{_e(inv.get('stage') or 'starting')}</b>"
                       f" · <a href='/api/audit/{_e(iid)}' target=_blank>execution record</a></div>")
        plan = inv.get("plan")
        if plan and inv["status"] == "awaiting_approval":
            files = "".join(f"<li><code>{_e(f['path'])}</code> ({len(f['content'])} chars)</li>" for f in plan["files"])
            target = (f"PR #{_e(plan['pr_number'])} branch <code>{_e(plan['branch'])}</code>" if plan["mode"] == "pr"
                      else f"new branch <code>{_e(plan['branch'])}</code> → pull request into <code>{_e(plan['base'])}</code>")
            wf_html += (
                f"<div class=approval><h4>Waiting for approval</h4><p>{_e(plan['title'])}</p><p>{target}</p><ul>{files}</ul>"
                f"<p class=muted>plan <code>{_e(plan['plan_hash'][:16])}</code> · "
                f"<a href='/api/plan/{_e(iid)}' target=_blank>full plan</a></p>"
                f"<button class=ok onclick=\"decide('{_e(iid)}','{_e(plan['plan_hash'])}','approve')\">Approve</button> "
                f"<button class=bad onclick=\"decide('{_e(iid)}','{_e(plan['plan_hash'])}','reject')\">Reject</button></div>"
            )
        invs.append(
            f"<section class=inv><header><span class='status {inv['status']}'>{_e(inv['status'].replace('_', ' '))}</span> "
            f"#{inv['id']} · <span class='env {ev['env']}'>{_e(ev['env'])}</span> canary "
            f"<code>{_e(ev.get('canaryHash'))}</code> · <code>{_e(ev['image'].split('/')[-1])}</code> · {_t(inv['ts'])}</header>"
            f"{wf_html}<ol class=steps>{steps}</ol>{rep_html}</section>"
        )

    mode = "DRY RUN (diagnose only)" if DRY_RUN else "live (opens PRs; humans merge)"
    engine = "durable: Dapr Workflow" if wf else "engine: inline"
    return f"""<!doctype html><html><head><meta charset=utf-8><meta http-equiv=refresh content=3>
<title>AI SRE</title><style>
:root{{--bg:#0d1117;--fg:#e6edf3;--mut:#8b949e;--card:#161b22;--bd:#30363d;--ok:#3fb950;--bad:#f85149;--acc:#58a6ff;--warn:#d29922}}
body{{background:var(--bg);color:var(--fg);font:15px/1.45 ui-sans-serif,system-ui,sans-serif;margin:0;padding:24px}}
h1{{margin:0 0 4px;font-size:22px}} .muted{{color:var(--mut)}} code{{font:13px ui-monospace,monospace;color:#d2a8ff}}
.grid{{display:grid;grid-template-columns:minmax(380px,1fr) 2fr;gap:20px;margin-top:16px}}
.card{{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:16px;overflow:auto}}
table{{width:100%;border-collapse:collapse}} td,th{{padding:6px 8px;border-bottom:1px solid var(--bd);text-align:left;font-size:14px}}
.env{{padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600}} .env.staging{{background:#1f6feb33;color:var(--acc)}} .env.prod{{background:#d2992233;color:var(--warn)}}
.v.passed,.status.done{{color:var(--ok);font-weight:700}} .v.failed,.status.error,.status.rejected,.status.expired{{color:var(--bad);font-weight:700}} .status.running,.status.awaiting_approval{{color:var(--warn);font-weight:700}} .status.skipped{{color:var(--mut)}}
.wf{{font-size:12px;color:var(--mut);margin-bottom:8px}} .approval{{border:1px solid var(--warn);border-radius:8px;padding:10px 12px;margin:8px 0}} .approval h4{{margin:0 0 4px;color:var(--warn)}} .approval p,.approval ul{{margin:4px 0}}
button{{font:600 13px ui-sans-serif,system-ui;padding:6px 14px;border-radius:6px;border:1px solid var(--bd);background:var(--card);color:var(--fg);cursor:pointer}} button.ok{{border-color:var(--ok);color:var(--ok)}} button.bad{{border-color:var(--bad);color:var(--bad)}}
.inv{{border:1px solid var(--bd);border-radius:8px;padding:12px;margin-bottom:14px}} .inv header{{font-weight:600;margin-bottom:8px}}
.steps{{margin:0;padding-left:20px;font-size:13px}} .steps li{{margin:3px 0}} .steps li.thought{{color:var(--mut)}} .ts{{color:var(--mut);font-size:11px}}
.report{{margin-top:10px;border-top:1px dashed var(--bd);padding-top:8px}} .report h4{{margin:8px 0 2px;color:var(--acc);font-size:13px;text-transform:uppercase}}
.report p{{margin:2px 0}} .err{{color:var(--bad)}} a{{color:var(--acc)}}
@media(max-width:900px){{.grid{{grid-template-columns:1fr}}}}
</style><script>
async function decide(instance, planHash, decision) {{
  let who = localStorage.getItem("approver") || prompt("Approving as (your name):");
  if (!who) return;
  localStorage.setItem("approver", who);
  const headers = {{"Content-Type": "application/json"}};
  if ({json.dumps(bool(APPROVAL_TOKEN))}) {{
    const t = sessionStorage.getItem("approvalToken") || prompt("Approval token:");
    if (!t) return;
    sessionStorage.setItem("approvalToken", t); headers["X-Approval-Token"] = t;
  }}
  const r = await fetch("/approvals/" + instance, {{method: "POST", headers,
    body: JSON.stringify({{decision, approver: who, plan_hash: planHash}})}});
  if (!r.ok) {{ sessionStorage.removeItem("approvalToken"); alert((await r.json()).error || r.status); }}
  location.reload();
}}
</script></head><body>
<h1>AI SRE</h1><div class=muted>Triggered by Argo Rollouts notifications · AURA on Nebius Token Factory · {_e(MODEL)} · {mode} · {engine}</div>
<div class=grid>
<div class=card><h3>Release ledger</h3><table><tr><th>time</th><th>env</th><th>image</th><th>hash</th><th>PR</th><th>verdict</th></tr>{rel_rows}</table></div>
<div class=card><h3>Investigations</h3>{''.join(invs) or "<p class=muted>Waiting for an aborted rollout…</p>"}</div>
</div></body></html>"""
