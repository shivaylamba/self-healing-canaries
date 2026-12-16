"""A stand-in for AURA, for the benchmark and the tests: same HTTP API, scripted answers.

  python fake_aura.py --port 8090 --app http://127.0.0.1:8080 --grafana http://127.0.0.1:8000/mcp \
                      --github http://127.0.0.1:8001/mcp

It answers POST /v1/chat/completions with the SSE events the real one emits
(aura.tool_requested, aura.tool_complete, then the reply). It is not a model: it recognises
which stage it was asked for and returns that stage's JSON. What it does for real is call
MCP tools the way the agent would: the Grafana stand-in in the metrics and impact stages,
and the ledger's propose_fix in the diagnose stage. In the inline engine (no stage in the
prompt) it also does the GitHub writes itself, each after asking the app's /hitl/policy,
because in that engine the agent is the one that writes.

  POST /control {"delay": {"metrics": 5}, "fail": {"history": 1}}   seconds per stage; failures to inject
  GET  /stats                                                        calls per stage, tool errors
"""
import argparse
import asyncio
import json
import re

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

app = FastAPI()
CFG = {"app": "", "grafana": "", "github": ""}
DELAY: dict[str, float] = {}
FAIL: dict[str, int] = {}
STATS = {"calls": {}, "tool_errors": 0, "in_flight": []}

FIXES = {
    "staging": {"commit_subject": "fix(ai-sre): sum per-warehouse stock when 'available' is absent",
                "files": [{"path": "apps/payment/inventory.go",
                           "content": "package main\n\n// fixed: multi-warehouse SKUs sum `warehouses[].qty`\n"}]},
    "prod": {"commit_subject": "fix(ai-sre): zero-decimal currencies are not multiplied by 100",
             "files": [{"path": "apps/payment/money.go", "content": "package main\n\n// fixed: JPY has no minor unit\n"},
                       {"path": "deploy/overlays/staging/loadgen.env",
                        "content": "RPS=60\nPROFILE=us-east:USD:80,eu-west:EUR:10,ap-northeast:JPY:10\n"}]},
}
STAGE_JSON = {
    "metrics": {"summary": "The canary failed ~30% of its requests; service-wide that was 0.3%.",
                "canary_error_rate_pct": 30.1, "stable_error_rate_pct": 0.0, "service_wide_error_rate_pct": 0.3,
                "canary_requests": 412, "canary_errors": 124,
                "error_signature": "inventory: no 'available' field", "concentrated_in": "checkout_sku in sku-7,8,9",
                "evidence": ["Prometheus: 124/412 5xx on the canary hash"]},
    "history": {"summary": "The build migrates payment to inventory v2 and PSP v2.",
                "changed_files": ["apps/payment/inventory.go", "apps/payment/psp.go"],
                "changes": ["inventory.go reads the v2 response"], "suspects": ["inventory.go parseStock"],
                "evidence": ["commit abc1234"]},
    "impact": {"summary": "124 checkouts failed, all multi-warehouse SKUs; at 100% it would be ~30% of checkouts.",
               "failed_requests": 124, "share_of_traffic_pct": 0.3, "affected_segment": "multi-warehouse SKUs",
               "projected_error_rate_at_full_rollout_pct": 30.0, "passed_elsewhere": False,
               "environment_difference": None, "severity": "high", "evidence": ["ledger: no earlier verdict"]},
}


async def mcp_tool(url: str, tool: str, args: dict) -> str:
    async with streamablehttp_client(url) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(tool, args)
            text = "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")
            if res.isError:
                raise RuntimeError(text)
            return text


def sse(event: str | None, data: dict | str) -> str:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {data if isinstance(data, str) else json.dumps(data)}\n\n"


async def tool(url: str, name: str, args: dict):
    """Yield the two SSE events of one tool call; the second carries the result or the error."""
    yield sse("aura.tool_requested", {"tool_name": name, "arguments": args})
    try:
        out = await mcp_tool(url, name, args)
        yield sse("aura.tool_complete", {"tool_name": name, "success": True, "result": out[:400]})
    except Exception as e:  # noqa: BLE001
        STATS["tool_errors"] += 1
        yield sse("aura.tool_complete", {"tool_name": name, "success": False, "error": str(e)[:300]})


def reply(obj: dict) -> str:
    text = "Done.\n```json\n" + json.dumps(obj, indent=1) + "\n```"
    return sse(None, {"choices": [{"delta": {"content": text}}]}) + sse(None, "[DONE]")


async def staged(stage: str, ev: dict, prompt: str):
    STATS["calls"][stage] = STATS["calls"].get(stage, 0) + 1
    STATS["in_flight"].append(stage)
    try:
        if stage in ("metrics", "impact"):
            async for e in tool(CFG["grafana"], "query_prometheus",
                                {"datasourceUid": f"prometheus-{ev['env']}", "expr": "sum(increase(x[15m]))"}):
                yield e
        await asyncio.sleep(DELAY.get(stage, 0.2))
        if FAIL.get(stage, 0) > 0:
            FAIL[stage] -= 1
            yield sse(None, {"choices": [{"delta": {"content": "I could not finish."}}]}) + sse(None, "[DONE]")
            return
        if stage != "diagnose":
            yield reply(STAGE_JSON[stage])
            return
        fix = FIXES["prod" if ev["env"] == "prod" else "staging"]
        action = "diagnosis_only"
        if "do not call propose_fix" not in prompt:
            pid = re.search(r'proposal_id=\\?"([^"\\]+)', prompt).group(1)
            async for e in tool(CFG["app"] + "/ledger/mcp", "propose_fix", {"proposal_id": pid, **fix}):
                yield e
            action = "proposed_fix"
        yield reply({"root_cause": "inventory v2 omits `available` for multi-warehouse SKUs; the parser treats that as zero stock.",
                     "offending_change": "apps/payment/inventory.go parseStock", "evidence": STAGE_JSON["metrics"]["evidence"],
                     "environment_difference": None, "fix_summary": fix["commit_subject"], "action": action,
                     "confidence": "high"})
    finally:
        STATS["in_flight"].remove(stage)


async def inline(ev: dict, prompt: str):
    """The inline engine: one run, and the agent itself writes to GitHub (each write through /hitl/policy)."""
    STATS["calls"]["inline"] = STATS["calls"].get("inline", 0) + 1
    STATS["in_flight"].append("inline")
    try:
        await asyncio.sleep(DELAY.get("inline", 1.0))
        repo = re.search(r"GITHUB_REPO: (\S+)", prompt).group(1)
        owner, name = repo.split("/", 1)
        fix = FIXES["prod" if ev["env"] == "prod" else "staging"]
        staging_pr = ev["env"] == "staging" and ev.get("sourcePR")
        branch = ev["sourceBranch"] if staging_pr else f"ai-sre/fix-{(ev.get('gitSha') or 'x')[:7]}-{ev['env']}"
        where = {"owner": owner, "repo": name}
        writes = [("push_files", {**where, "branch": branch, "files": fix["files"], "message": fix["commit_subject"]})]
        if staging_pr:
            writes.append(("add_issue_comment", {**where, "issue_number": int(ev["sourcePR"]), "body": "report"}))
        else:
            writes.insert(0, ("create_branch", {**where, "branch": branch, "from_branch": "main"}))
            writes.append(("create_pull_request", {**where, "title": fix["commit_subject"], "head": branch,
                                                   "base": "main", "body": "report"}))
        done = True
        async with httpx.AsyncClient() as c:
            for name_, args in writes:
                ok = (await c.post(CFG["app"] + "/hitl/policy",
                                   json={"items": [{"tool_name": name_, "arguments": args}]})).json()
                yield sse("aura.approval_completed", ok)
                if not ok.get("approved"):
                    done = False
                    break
                async for e in tool(CFG["github"], name_, args):
                    yield e
        yield reply({"root_cause": "inventory v2 omits `available` for multi-warehouse SKUs.",
                     "offending_change": "apps/payment/inventory.go", "evidence": ["Prometheus: 124/412"],
                     "environment_difference": None, "fix_summary": fix["commit_subject"],
                     "action": ("pushed_fix_to_pr" if staging_pr else "opened_pr") if done else "diagnosis_only",
                     "pr_url": f"https://github.com/{repo}/pull/{ev.get('sourcePR') or 100}", "confidence": "high"})
    finally:
        STATS["in_flight"].remove("inline")


@app.post("/v1/chat/completions")
async def chat(req: Request):
    prompt = (await req.json())["messages"][0]["content"]
    ev = json.loads(re.search(r"<rollout_notification>\n(.*?)\n</rollout_notification>", prompt, re.S).group(1))
    m = re.search(r"one stage of a durable workflow: \*\*(\w+)\*\*", prompt)
    gen = staged(m.group(1), ev, prompt) if m else inline(ev, prompt)
    return StreamingResponse(gen, media_type="text/event-stream")


@app.post("/control")
async def control(req: Request):
    body = await req.json()
    DELAY.clear(); DELAY.update(body.get("delay", {}))
    FAIL.clear(); FAIL.update(body.get("fail", {}))
    return {"delay": DELAY, "fail": FAIL}


@app.get("/stats")
def stats():
    return STATS


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    for k in CFG:
        ap.add_argument(f"--{k}", default="")
    a = ap.parse_args()
    CFG.update({k: getattr(a, k) for k in CFG})
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
