"""The AI SRE agent: AURA (mezmo/aura) on Nebius Token Factory.

This module no longer runs an agent loop itself. AURA does, in the `aura` sidecar
(config: aura.toml): the model, the MCP servers (Grafana, GitHub, release ledger),
the tool allowlist and the HITL policy gate all live there. Here we send AURA a
prompt over its OpenAI-compatible API and stream its tool calls to the stage UI.

Two callers:
  - the inline engine sends the whole rollout notification once (`investigate`);
  - the Dapr workflow engine sends one prompt per stage (`run_aura`, see stages.py),
    and in that mode the agent has no GitHub write at all: it stages a fix with
    propose_fix, and the workflow applies it after policy and approval.

What it CAN do:   read telemetry (Grafana MCP, read-only), read code and history
                  (GitHub MCP), push a fix commit to a PR branch or open a new PR.
What it CANNOT do: merge, delete, change workflows or settings, touch the cluster.
                  Those tools are not in AURA's mcp_filter, every GitHub write is
                  checked by our /hitl/policy webhook, the token can't do them, and
                  branch protection on main requires a PR anyway.
"""
import json
import os
import re
from collections.abc import Awaitable, Callable
from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError

from ledger import Ledger

AURA_URL = os.environ.get("AURA_URL", "http://localhost:8090")
MODEL = os.environ.get("AI_SRE_MODEL", "moonshotai/Kimi-K3.1-Pro")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "shivaylamba/self-healing-canaries")
DRY_RUN = os.environ.get("AI_SRE_DRY_RUN", "false").lower() == "true"
# inline: one in-process task per investigation (the original).
# dapr:   a Dapr Workflow per investigation (workflow.py). Survives a restart.
ENGINE = os.environ.get("AI_SRE_ENGINE", "inline").lower()


class Report(BaseModel):
    root_cause: str
    offending_change: str
    evidence: list[str]
    environment_difference: str | None = None
    fix_summary: str
    action: Literal["pushed_fix_to_pr", "opened_pr", "diagnosis_only"]
    pr_url: str | None = None
    confidence: Literal["high", "medium", "low"]


REPORT_FORMAT = (
    "When you are finished, end your reply with the Report as one JSON object in a ```json block, "
    "with exactly these keys: root_cause (string), offending_change (string), evidence (list of "
    "strings), environment_difference (string or null), fix_summary (string), action "
    '("pushed_fix_to_pr" | "opened_pr" | "diagnosis_only"), pr_url (string or null), '
    'confidence ("high" | "medium" | "low").'
)


def task_prompt(ev: dict) -> str:
    mode = (
        "DRY RUN: GitHub writes will be denied by policy. Diagnose and describe the fix only; "
        "action=diagnosis_only."
        if DRY_RUN else
        "Follow the playbook through to the GitHub action that matches this environment."
    )
    return (
        "Argo Rollouts aborted a canary and rolled back. The notification it sent is below.\n"
        "Investigate, fix through GitHub, and return your Report.\n\n"
        f"GITHUB_REPO: {GITHUB_REPO}\n"
        f"Prometheus datasource: Prometheus-{ev['env']}   Loki datasource: Loki-{ev['env']}\n"
        "Other environments' datasources follow the same naming (Prometheus-staging, Loki-prod, ...).\n\n"
        "<rollout_notification>\n" + json.dumps(ev, indent=2) + "\n</rollout_notification>\n\n"
        + mode + "\n\n" + REPORT_FORMAT
    )


async def run_aura(prompt: str, on_step: Callable[[dict], Awaitable[None] | None]) -> str:
    """Send one prompt to AURA, stream its tool calls to `on_step`, return its final text."""
    body = {
        "model": "ai-sre",
        "stream": True,
        "messages": [{"role": "user", "content": prompt}],
    }
    text: list[str] = []
    timeout = httpx.Timeout(connect=10, read=300, write=30, pool=10)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", f"{AURA_URL}/v1/chat/completions", json=body) as r:
            r.raise_for_status()
            event = None
            async for line in r.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    if not line:
                        event = None
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                await _handle(event, payload, text, on_step)
    return "".join(text)


async def investigate(ev: dict, ledger: Ledger, on_step: Callable[[dict], Awaitable[None] | None]) -> Report:
    """Inline engine: run one whole investigation through AURA and return the parsed Report."""
    final = await run_aura(task_prompt(ev), on_step)
    report = parse_report(final)
    if report is None:
        raise ValueError("AURA finished without a parseable Report. Last output: " + final[-400:])
    return report


async def _handle(event: str | None, p: dict, text: list[str], on_step) -> None:
    if event == "aura.tool_requested":
        args = p.get("arguments")
        args = args if isinstance(args, str) else json.dumps(args)
        await _emit(on_step, {"kind": "tool", "name": p.get("tool_name", "tool"), "args": args[:600]})
    elif event == "aura.tool_complete":
        out = p.get("result") if p.get("success") else f"ERROR: {p.get('error')}"
        await _emit(on_step, {"kind": "result", "text": str(out)[:400]})
    elif event == "aura.approval_completed":
        await _emit(on_step, {"kind": "thought", "text": "policy: " + json.dumps(p)[:300]})
    elif event is None and "choices" in p:
        for ch in p["choices"]:
            delta = (ch.get("delta") or {}).get("content")
            if delta:
                text.append(delta)


_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def json_candidates(final: str) -> list[dict]:
    """Every JSON object in AURA's final message, in order: fenced blocks, else the outermost braces."""
    raws = _JSON_BLOCK.findall(final)
    if not raws and "{" in final and "}" in final:
        raws = [final[final.index("{"): final.rindex("}") + 1]]
    out = []
    for raw in raws:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def parse_report(final: str) -> Report | None:
    """The last JSON object in AURA's final message that validates as a Report."""
    for obj in reversed(json_candidates(final)):
        try:
            return Report.model_validate(obj)
        except ValidationError:
            continue
    return None


async def _emit(cb, step):
    r = cb(step)
    if hasattr(r, "__await__"):
        await r
