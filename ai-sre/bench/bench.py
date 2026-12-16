#!/usr/bin/env python3
"""Benchmark: what happens to an investigation when things go wrong.

    python ai-sre/bench/bench.py                 # all scenarios, both engines where they apply
    python ai-sre/bench/bench.py --only S1 S3    # some of them
    python ai-sre/bench/bench.py --keep          # leave the work directory and logs behind

Each scenario starts a fresh, real stack on localhost: the ai-sre service, a Dapr sidecar
(daprd) with placement and scheduler, a SQLite actor state store, and stand-ins for AURA,
Grafana MCP and GitHub MCP (fake_aura.py, fake_mcp.py). Nothing is mocked inside the
service or inside Dapr; the stand-ins sit where the external systems sit. Then it breaks
something on purpose and checks what the investigation did.

  S0  nothing fails (reference)
  S1  the worker dies during an investigation
  S2  an MCP server is unavailable for a while
  S3  the worker dies while the workflow waits for a human approval
  S4  the same remediation is attempted more than once

Needs the Dapr binaries (daprd, placement, scheduler): `dapr init --slim` puts them in
~/.dapr/bin; or set DAPR_BIN_DIR. Results go to stdout and to bench/results.json.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
AI_SRE = HERE.parent
DAPR_BIN = Path(os.environ.get("DAPR_BIN_DIR", Path.home() / ".dapr" / "bin"))
PY = sys.executable

P = {"app": 18080, "aura": 18090, "grafana": 18000, "github": 18001, "dapr_http": 13500, "dapr_grpc": 15001,
     "placement": 15005, "scheduler": 15006, "etcd": 15379, "etcd_peer": 15380,
     "m_daprd": 19090, "m_place": 19091, "m_sched": 19092, "h_place": 18081, "h_sched": 18082}
REPO = "acme/checkout"
TERMINAL = ("done", "error", "rejected", "expired")

STAGING = {"event": "aborted", "cluster": "staging", "env": "staging", "namespace": "payments", "rollout": "payment",
           "image": "ghcr.io/acme/scn-payment:sha-abc1234", "canaryHash": "7d9f8c6b5", "stableHash": "5c4b3a2f1",
           "gitSha": "abc1234def5678", "sourcePR": "17", "sourceBranch": "feat/inventory-v2-psp-v2"}
PROD = {**STAGING, "cluster": "prod", "env": "prod", "canaryHash": "6b8d7e5f4"}

# Stage durations of the stand-in agent, seconds. Long enough to break things in the middle.
DELAYS = {"metrics": 2, "history": 5, "impact": 8, "diagnose": 2, "inline": 8}


def url(name: str, path: str = "") -> str:
    return f"http://127.0.0.1:{P[name]}{path}"


class Stack:
    """One fresh set of processes in one work directory."""

    def __init__(self, engine: str, env: dict | None = None):
        self.engine = engine
        self.dir = Path(tempfile.mkdtemp(prefix=f"ai-sre-bench-{engine}-"))
        (self.dir / "resources").mkdir()
        (self.dir / "logs").mkdir()
        self.procs: dict[str, subprocess.Popen] = {}
        self.http = httpx.Client(timeout=20)
        base = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        self.env = {**base, "DAPR_HOST_IP": "127.0.0.1", "PYTHONUNBUFFERED": "1", **(env or {})}
        self.app_env = {
            "AI_SRE_ENGINE": engine, "LEDGER_PATH": str(self.dir / "ledger.db"), "AURA_URL": url("aura"),
            "GITHUB_REPO": REPO, "DAPR_GRPC_PORT": str(P["dapr_grpc"]), "DAPR_HTTP_PORT": str(P["dapr_http"]),
            "AI_SRE_APPROVAL_ENVS": "prod", "AI_SRE_MCP_RETRY_ATTEMPTS": "6", "AI_SRE_MCP_RETRY_FIRST_S": "1",
            "AI_SRE_MCP_RETRY_MAX_S": "8", **(env or {}),
        }
        self._resources()

    # ── processes ───────────────────────────────────────────────────────────
    def _resources(self) -> None:
        r = self.dir / "resources"
        (r / "statestore.yaml").write_text(f"""apiVersion: dapr.io/v1alpha1
kind: Component
metadata: {{name: ai-sre-workflow-state}}
spec:
  type: state.sqlite
  version: v1
  metadata:
  - {{name: connectionString, value: "{self.dir / 'state.db'}"}}
  - {{name: actorStateStore, value: "true"}}
""")
        for name, target, hook in (("grafana", url("grafana", "/mcp"), False),
                                   ("ledger", url("app", "/ledger/mcp"), False),
                                   ("github", url("github", "/mcp"), True)):
            mw = ("  middleware:\n    beforeCallTool:\n    - workflow: {workflowName: github_policy}\n" if hook else "")
            (r / f"mcp-{name}.yaml").write_text(f"""apiVersion: dapr.io/v1alpha1
kind: MCPServer
metadata: {{name: {name}}}
spec:
  endpoint:
    streamableHTTP: {{url: "{target}", timeout: 5s}}
{mw}""")

    def cmd(self, name: str) -> list[str]:
        d, b = self.dir, DAPR_BIN
        return {
            "placement": [b / "placement", "--port", P["placement"], "--healthz-port", P["h_place"],
                          "--metrics-port", P["m_place"]],
            "scheduler": [b / "scheduler", "--port", P["scheduler"], "--healthz-port", P["h_sched"],
                          "--metrics-port", P["m_sched"], "--etcd-data-dir", d / "scheduler",
                          "--etcd-client-port", P["etcd"], "--id", "dapr-scheduler-server-0",
                          "--etcd-initial-cluster", f"dapr-scheduler-server-0=http://localhost:{P['etcd_peer']}",
                          "--override-broadcast-host-port", f"127.0.0.1:{P['scheduler']}"],
            "daprd": [b / "daprd", "--app-id", "ai-sre", "--resources-path", d / "resources",
                      "--dapr-http-port", P["dapr_http"], "--dapr-grpc-port", P["dapr_grpc"],
                      "--placement-host-address", f"127.0.0.1:{P['placement']}",
                      "--scheduler-host-address", f"127.0.0.1:{P['scheduler']}",
                      "--metrics-port", P["m_daprd"], "--log-level", "info"],
            "grafana": [PY, HERE / "fake_mcp.py", "grafana", "--port", P["grafana"]],
            "github": [PY, HERE / "fake_mcp.py", "github", "--port", P["github"], "--state", d / "github.json"],
            "aura": [PY, HERE / "fake_aura.py", "--port", P["aura"], "--app", url("app"),
                     "--grafana", url("grafana", "/mcp"), "--github", url("github", "/mcp")],
            "app": [PY, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", P["app"], "--log-level", "warning"],
        }[name]

    def start(self, name: str) -> None:
        log = open(self.dir / "logs" / f"{name}.log", "a")
        env = {**self.env, **(self.app_env if name == "app" else {})}
        self.procs[name] = subprocess.Popen([str(c) for c in self.cmd(name)], cwd=AI_SRE, env=env,
                                            stdout=log, stderr=subprocess.STDOUT)

    def kill(self, *names: str) -> None:
        """SIGKILL: no shutdown hooks, no flush. What a crashed pod looks like."""
        for n in names:
            p = self.procs.pop(n, None)
            if p:
                p.send_signal(signal.SIGKILL)
                p.wait()

    def wait(self, what: str, fn, timeout: float = 60, every: float = 0.1):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            try:
                last = fn()
                if last:
                    return last
            except Exception as e:  # noqa: BLE001 - not up yet
                last = e
            time.sleep(every)
        raise TimeoutError(f"timed out waiting for {what} (last: {last!r})")

    def up(self, name: str) -> None:
        """Start one process and wait until it serves."""
        self.start(name)
        probe = {
            "app": lambda: self.http.get(url("app", "/healthz")).status_code == 200,
            "aura": lambda: self.http.get(url("aura", "/stats")).status_code == 200,
            "grafana": lambda: self.http.get(url("grafana", "/stats")).status_code == 200,
            "github": lambda: self.http.get(url("github", "/stats")).status_code == 200,
            "daprd": lambda: self.http.get(url("dapr_http", "/v1.0/healthz/outbound")).status_code == 204,
            "placement": lambda: self.http.get(url("h_place", "/healthz")).status_code == 200,
            "scheduler": lambda: self.http.get(url("h_sched", "/healthz")).status_code == 200,
        }[name]
        self.wait(f"{name} to start", probe, 60)

    def boot(self) -> "Stack":
        for n in ("grafana", "github", "aura", "app"):
            self.up(n)
        if self.engine == "dapr":
            for n in ("placement", "scheduler", "daprd"):
                self.up(n)
            self.wait_worker()
        self.http.post(url("aura", "/control"), json={"delay": DELAYS})
        return self

    def wait_worker(self) -> None:
        self.wait("the workflow worker to connect",
                  lambda: self.http.get(url("app", "/healthz")).json().get("workflow_worker"), 60)

    def restart_pod(self, down_for: float = 5) -> float:
        """Kill the service and its sidecar together, wait, bring both back. Returns when it was back."""
        self.kill("app", "daprd")
        time.sleep(down_for)
        self.up("app")
        self.up("daprd")
        self.wait_worker()
        return time.monotonic()

    def close(self, keep: bool) -> None:
        for p in self.procs.values():
            p.send_signal(signal.SIGKILL)
        for p in self.procs.values():
            p.wait()
        self.http.close()
        if keep:
            print(f"    kept: {self.dir}")
        else:
            shutil.rmtree(self.dir, ignore_errors=True)

    # ── the service ─────────────────────────────────────────────────────────
    def notify(self, ev: dict, force: bool = False) -> dict:
        r = self.http.post(url("app", "/investigate" if force else "/hooks/rollout"), json=ev)
        return {"http": r.status_code, **r.json()}

    def inv(self, inv_id: int | None = None) -> dict | None:
        invs = self.http.get(url("app", "/api/state")).json()["investigations"]
        if inv_id is None:
            return invs[0] if invs else None
        return next((i for i in invs if i["id"] == inv_id), None)

    def finished(self, inv_id: int, timeout: float = 90) -> dict:
        return self.wait(f"investigation #{inv_id} to end",
                         lambda: (i := self.inv(inv_id)) and i["status"] in TERMINAL and i, timeout)

    def status(self, inv_id: int, status: str, timeout: float = 60) -> dict:
        return self.wait(f"investigation #{inv_id} to be {status}",
                         lambda: (i := self.inv(inv_id)) and i["status"] == status and i, timeout)

    def approve(self, inv: dict, decision: str = "approve", plan_hash: str | None = None) -> httpx.Response:
        return self.http.post(url("app", f"/approvals/{inv['instance_id']}"), json={
            "decision": decision, "approver": "bench", "plan_hash": plan_hash or inv["plan"]["plan_hash"]})

    def writes(self) -> dict:
        return self.http.get(url("github", "/stats")).json()["writes"]

    def agent(self) -> dict:
        return self.http.get(url("aura", "/stats")).json()

    def audit(self, inv: dict) -> dict:
        return self.http.get(url("app", f"/api/audit/{inv['instance_id']}")).json()

    def steps(self, inv_id: int) -> list[str]:
        return [s.get("text") or s.get("name", "") for s in self.inv(inv_id)["steps"]]


# ── scenarios ───────────────────────────────────────────────────────────────────
# Each returns {"checks": {name: bool}, "metrics": {...}, "note": str}.

def s0_reference(st: Stack) -> dict:
    t0 = time.monotonic()
    a = st.notify(STAGING)
    one = st.finished(a["investigation"])
    t_staging = time.monotonic() - t0
    checks = {"staging: fix pushed to the PR branch": (one["report"] or {}).get("action") == "pushed_fix_to_pr",
              "staging: 1 commit, 1 comment": st.writes() == {"commits": 1, "branches": 0, "prs": 0, "comments": 1}}
    metrics = {"staging_seconds": round(t_staging, 1)}
    if st.engine == "dapr":
        t1 = time.monotonic()
        b = st.notify(PROD)
        waiting = st.status(b["investigation"], "awaiting_approval")
        t_wait = time.monotonic() - t1
        before = st.writes()
        st.approve(waiting)
        two = st.finished(b["investigation"])
        au = st.audit(two)
        checks |= {
            "prod: nothing written before approval": before == {"commits": 1, "branches": 0, "prs": 0, "comments": 1},
            "prod: PR opened after approval": (two["report"] or {}).get("action") == "opened_pr",
            "prod: 1 branch, 1 commit, 1 PR": st.writes() == {"commits": 2, "branches": 1, "prs": 1, "comments": 1},
            "audit chain verifies": au["chain"]["ok"],
            "applied plan == approved plan": au["checks"]["applied_matches_approved"]
                                             and au["checks"]["applied_plan_hash"] == au["checks"]["approved_plan_hash"],
        }
        metrics |= {"prod_seconds_to_approval_gate": round(t_wait, 1), "audit_entries": au["chain"]["entries"],
                    "workflow_history_events": len(au["workflow"]["history"])}
    return {"checks": checks, "metrics": metrics, "note": ""}


def s1_worker_failure(st: Stack, pod: bool) -> dict:
    """Kill the worker once metrics is done and history + impact are in flight."""
    t0 = time.monotonic()
    a = st.notify(STAGING)
    if st.engine == "dapr":
        # "Done" means recorded: the stage's audit entry is written by a step that only runs after
        # Dapr has the stage result in the workflow history. An answer the agent gave a few
        # milliseconds before the kill, not yet recorded, is rightly produced again.
        record = url("app", f"/api/audit/{a['instance']}")
        st.wait("metrics recorded, history and impact running", lambda: (
            any(e["key"] == "stage:metrics" for e in st.http.get(record).json().get("entries", []))
            and {"history", "impact"} <= set(st.agent()["in_flight"])), 30, every=0.05)
    else:
        st.wait("the agent to be at work", lambda: "inline" in st.agent()["in_flight"], 30, every=0.05)
        time.sleep(3)
    t_kill = time.monotonic()
    if pod and st.engine == "dapr":
        t_back = st.restart_pod(down_for=5)
    else:
        st.kill("app")
        time.sleep(5)
        st.up("app")
        if st.engine == "dapr":
            st.wait_worker()
        t_back = time.monotonic()
    try:
        inv = st.finished(a["investigation"], timeout=60 if st.engine == "dapr" else 25)
    except TimeoutError:
        inv = st.inv(a["investigation"])
    t_end = time.monotonic()
    calls = st.agent()["calls"]
    completed = inv["status"] == "done"
    checks = {"investigation completes after the restart": completed}
    metrics = {"status_after_restart": inv["status"], "agent_calls": calls, "writes": st.writes()}
    if st.engine == "dapr":
        checks |= {
            "recorded stage (metrics) is not re-run": calls.get("metrics") == 1,
            "in-flight stages run again, once": calls.get("history") == 2 and calls.get("impact") == 2,
            "exactly 1 commit, 1 comment": st.writes() == {"commits": 1, "branches": 0, "prs": 0, "comments": 1},
            "audit chain verifies": completed and st.audit(inv)["chain"]["ok"],
        }
        metrics |= {"seconds_killed_to_done": round(t_end - t_kill, 1),
                    "seconds_restart_to_done": round(t_end - t_back, 1),
                    "seconds_total": round(t_end - t0, 1)}
    else:
        again = st.notify(STAGING)          # Rollouts sends the notification again
        checks |= {"a repeated notification restarts it": "investigation" in again}
        metrics |= {"repeated_notification": again}
    return {"checks": checks, "metrics": metrics, "note": ""}


def s1_bad_answer(st: Stack) -> dict:
    """The agent ends one stage without that stage's JSON. Dapr retries the activity."""
    st.http.post(url("aura", "/control"), json={"delay": DELAYS, "fail": {"history": 1}})
    t0 = time.monotonic()
    inv = st.finished(st.notify(STAGING)["investigation"])
    calls = st.agent()["calls"]
    return {"checks": {
        "investigation completes": inv["status"] == "done",
        "only the failed stage ran again": calls == {"metrics": 1, "history": 2, "impact": 1, "diagnose": 1},
        "exactly 1 commit, 1 comment": st.writes() == {"commits": 1, "branches": 0, "prs": 0, "comments": 1},
    }, "metrics": {"agent_calls": calls, "seconds_total": round(time.monotonic() - t0, 1)}, "note": ""}


def s2_mcp_outage(st: Stack, which: str) -> dict:
    if which == "grafana":
        # Down before the investigation starts; back after 10 s.
        st.kill("grafana")
        t0 = time.monotonic()
        a = st.notify(STAGING)
        time.sleep(10)
        during = st.agent()
        st.up("grafana")
        inv = st.finished(a["investigation"])
        steps = st.steps(inv["id"])
        after = st.agent()
        return {"checks": {
            "investigation completes once the server is back": inv["status"] == "done",
            "no agent stage that needs Grafana started while it was down":
                not during["calls"].get("metrics") and not during["calls"].get("impact"),
            "the stage that does not need Grafana ran meanwhile": during["calls"].get("history") == 1,
            "the agent never saw a failed tool call": after["tool_errors"] == 0,
            "each stage ran exactly once": all(after["calls"].get(s) == 1 for s in ("metrics", "history", "impact", "diagnose")),
            "exactly 1 commit, 1 comment": st.writes() == {"commits": 1, "branches": 0, "prs": 0, "comments": 1},
        }, "metrics": {"outage_seconds": 10, "seconds_total": round(time.monotonic() - t0, 1),
                       "retry_lines": sum("unavailable" in s for s in steps)}, "note": ""}
    if which == "github":
        # Down while the plan waits for approval; approved during the outage; back 8 s later.
        a = st.notify(PROD)
        waiting = st.status(a["investigation"], "awaiting_approval")
        st.kill("github")
        st.approve(waiting)
        t0 = time.monotonic()
        time.sleep(8)
        mid = st.inv(a["investigation"])
        st.up("github")
        inv = st.finished(a["investigation"])
        au = st.audit(inv)
        return {"checks": {
            "workflow keeps waiting during the outage": mid["status"] == "running",
            "remediation completes once GitHub MCP is back": (inv["report"] or {}).get("action") == "opened_pr",
            "exactly 1 branch, 1 commit, 1 PR": st.writes() == {"commits": 1, "branches": 1, "prs": 1, "comments": 0},
            "audit chain verifies": au["chain"]["ok"],
        }, "metrics": {"outage_seconds": 8, "seconds_approval_to_done": round(time.monotonic() - t0, 1)}, "note": ""}
    # longer than the retry budget (6 attempts: 1+2+4+8+8 = 23 s)
    st.kill("grafana")
    t0 = time.monotonic()
    a = st.notify(STAGING)
    inv = st.finished(a["investigation"], timeout=90)
    return {"checks": {
        "ends as an error that names the server": inv["status"] == "error" and "grafana unavailable" in (inv["error"] or ""),
        "nothing was written": st.writes() == {"commits": 0, "branches": 0, "prs": 0, "comments": 0},
        "no agent stage ran against the missing server": not st.agent()["calls"].get("metrics"),
    }, "metrics": {"seconds_to_give_up": round(time.monotonic() - t0, 1), "error": inv["error"]}, "note": ""}


def s3_approval(st: Stack, variant: str) -> dict:
    a = st.notify(PROD)
    waiting = st.status(a["investigation"], "awaiting_approval")
    calls_before = dict(st.agent()["calls"])
    if variant == "restart":
        st.restart_pod(down_for=8)
        still = st.inv(a["investigation"])
        wrong = st.approve(still, plan_hash="0" * 64)
        t0 = time.monotonic()
        ok = st.approve(still)
        inv = st.finished(a["investigation"])
        au = st.audit(inv)
        human = [e for e in au["entries"] if e["key"] == "approval:human"]
        return {"checks": {
            "still waiting after the restart": still["status"] == "awaiting_approval",
            "no stage re-run by the restart": st.agent()["calls"] == calls_before,
            "approval of a different plan hash is refused": wrong.status_code == 409,
            "approval accepted": ok.status_code == 200,
            "PR opened": (inv["report"] or {}).get("action") == "opened_pr",
            "exactly 1 branch, 1 commit, 1 PR": st.writes() == {"commits": 1, "branches": 1, "prs": 1, "comments": 0},
            "the approver is on record": bool(human) and human[0]["actor"] == "human:bench",
            "audit chain verifies": au["chain"]["ok"],
        }, "metrics": {"downtime_seconds": 8, "seconds_approval_to_done": round(time.monotonic() - t0, 1)}, "note": ""}
    if variant == "reject":
        st.approve(waiting, "reject")
        inv = st.finished(a["investigation"])
        return {"checks": {"ends as rejected": inv["status"] == "rejected",
                           "nothing was written": st.writes() == {"commits": 0, "branches": 0, "prs": 0, "comments": 0},
                           "the diagnosis is kept": bool((inv["report"] or {}).get("root_cause"))},
                "metrics": {}, "note": ""}
    inv = st.finished(a["investigation"], timeout=60)         # nobody answers
    return {"checks": {"ends as expired": inv["status"] == "expired",
                       "nothing was written": st.writes() == {"commits": 0, "branches": 0, "prs": 0, "comments": 0}},
            "metrics": {"approval_timeout_seconds": 6}, "note": ""}


def s4_duplicates(st: Stack, variant: str) -> dict:
    if variant == "notifications":
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(5) as ex:
            answers = list(ex.map(lambda _: httpx.post(url("app", "/hooks/rollout"), json=STAGING, timeout=20).json(),
                                  range(5)))
        started = [x for x in answers if "investigation" in x]
        inv = st.finished(started[0]["investigation"])
        later = st.notify(STAGING)                                # and once more after it finished
        return {"checks": {
            "5 identical notifications start 1 investigation": len(started) == 1,
            "the other 4 are answered as skipped": sum("skipped" in x for x in answers) == 4,
            "a late repeat is skipped too": "skipped" in later,
            "exactly 1 commit, 1 comment": st.writes() == {"commits": 1, "branches": 0, "prs": 0, "comments": 1},
        }, "metrics": {"status": inv["status"], "agent_calls": st.agent()["calls"]}, "note": ""}
    if variant == "rerun":
        first = st.finished(st.notify(STAGING)["investigation"])
        w1 = st.writes()
        second = st.finished(st.notify(STAGING, force=True)["investigation"])   # the manual fallback button
        w2 = st.writes()
        checks = {"the second run completes": second["status"] == "done",
                  "no second commit, no second comment": w2 == w1 == {"commits": 1, "branches": 0, "prs": 0, "comments": 1}}
        if st.engine == "dapr":
            checks |= {"it is a new workflow instance": second["instance_id"] != first["instance_id"],
                       "the record says why it wrote nothing": any("not pushed again" in s for s in st.steps(second["id"]))}
        return {"checks": checks, "metrics": {"writes_after_first": w1, "writes_after_second": w2}, "note": ""}
    # variant == "bypass": call the github MCPServer directly, around the investigation workflow
    from dapr.ext.workflow import DaprWorkflowClient
    inv = st.finished(st.notify(STAGING)["investigation"])
    plan = st.http.get(url("app", f"/api/plan/{inv['instance_id']}")).json()["plan"]
    base = st.writes()
    client = DaprWorkflowClient(host="127.0.0.1", port=str(P["dapr_grpc"]))

    def call(tool: str, args: dict) -> dict:
        iid = client.schedule_new_workflow(workflow=f"dapr.internal.mcp.github.CallTool.{tool}",
                                           input={"arguments": {"owner": "acme", "repo": "checkout", **args}})
        out = client.wait_for_workflow_completion(iid, timeout_in_seconds=30, fetch_payloads=True)
        return json.loads(out.serialized_output)

    def refused(res: dict) -> bool:
        return bool(res.get("isError")) and res["content"][0]["text"].startswith("beforeCallTool:")

    files = plan["files"]
    tampered = [{**files[0], "content": files[0]["content"] + "\n// one more line\n"}]
    attempts = {
        "a push with no approved plan": call("push_files", {"branch": "feat/x", "files": files, "message": "fix"}),
        "the approved plan's hash on different file contents": call(
            "push_files", {"branch": plan["branch"], "files": tampered, "message": plan["commit_message"]}),
        "the approved plan on another branch": call(
            "push_files", {"branch": "feat/other", "files": files, "message": plan["commit_message"]}),
        "a push to main": call("push_files", {"branch": "main", "files": files, "message": plan["commit_message"]}),
        "a merge": call("merge_pull_request", {"pullNumber": 17}),
    }
    client.close()
    checks = {f"refused: {k}": refused(v) for k, v in attempts.items()}
    checks["nothing extra was written"] = st.writes() == base
    return {"checks": checks, "metrics": {"reasons": {k: v["content"][0]["text"].split("error: ")[-1][:90]
                                                      for k, v in attempts.items()}}, "note": ""}


SCENARIOS = [
    # id, title, engines, function, env overrides
    ("S0", "Reference: nothing fails", ("dapr", "inline"), s0_reference, {}),
    ("S1a", "Worker killed mid-investigation (service process)", ("dapr", "inline"),
     lambda st: s1_worker_failure(st, pod=False), {}),
    ("S1b", "Worker killed mid-investigation (service + sidecar, as a pod restart)", ("dapr",),
     lambda st: s1_worker_failure(st, pod=True), {}),
    ("S1c", "A stage ends without a usable answer, once", ("dapr",), s1_bad_answer, {}),
    ("S2a", "Grafana MCP down for 10 s at the start", ("dapr",), lambda st: s2_mcp_outage(st, "grafana"), {}),
    ("S2b", "GitHub MCP down for 8 s during remediation", ("dapr",), lambda st: s2_mcp_outage(st, "github"), {}),
    ("S2c", "Grafana MCP down longer than the retry budget", ("dapr",), lambda st: s2_mcp_outage(st, "budget"), {}),
    ("S3a", "Service + sidecar restarted while waiting for approval", ("dapr",),
     lambda st: s3_approval(st, "restart"), {}),
    ("S3b", "Approval rejected", ("dapr",), lambda st: s3_approval(st, "reject"), {}),
    ("S3c", "Nobody answers the approval", ("dapr",), lambda st: s3_approval(st, "expire"),
     {"AI_SRE_APPROVAL_TIMEOUT_S": "6"}),
    ("S4a", "The same abort notification 5 times at once", ("dapr", "inline"),
     lambda st: s4_duplicates(st, "notifications"), {}),
    ("S4b", "The investigation re-run by hand after it finished", ("dapr", "inline"),
     lambda st: s4_duplicates(st, "rerun"), {}),
    ("S4c", "GitHub writes attempted around the workflow", ("dapr",), lambda st: s4_duplicates(st, "bypass"), {}),
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", help="scenario ids or prefixes, e.g. S1 S3a")
    ap.add_argument("--engine", choices=["dapr", "inline"], help="run one engine only")
    ap.add_argument("--keep", action="store_true", help="keep work directories and logs")
    ap.add_argument("--out", default=str(HERE / "results.json"))
    args = ap.parse_args()
    for b in ("daprd", "placement", "scheduler"):
        if not (DAPR_BIN / b).exists():
            print(f"missing {DAPR_BIN / b}: run `dapr init --slim` or set DAPR_BIN_DIR", file=sys.stderr)
            return 2

    results = []
    for sid, title, engines, fn, env in SCENARIOS:
        if args.only and not any(sid.startswith(o) for o in args.only):
            continue
        for engine in engines:
            if args.engine and engine != args.engine:
                continue
            print(f"\n{sid} [{engine}] {title}")
            st = Stack(engine, env)
            t0 = time.monotonic()
            try:
                out = fn(st.boot())
            except Exception as e:  # noqa: BLE001 - a scenario that cannot run is a failed scenario
                out = {"checks": {"scenario ran": False}, "metrics": {}, "note": f"{type(e).__name__}: {e}"}
                print(f"    {out['note']}")
            finally:
                st.close(args.keep or False)
            out |= {"id": sid, "title": title, "engine": engine, "seconds": round(time.monotonic() - t0, 1),
                    "passed": all(out["checks"].values())}
            for name, ok in out["checks"].items():
                print(f"    {'✔' if ok else '✘'} {name}")
            if out["metrics"]:
                print(f"    {json.dumps(out['metrics'])}")
            results.append(out)

    Path(args.out).write_text(json.dumps({"results": results}, indent=2) + "\n")
    print("\n| scenario | engine | result | checks |")
    print("|---|---|---|---|")
    for r in results:
        n = sum(r["checks"].values())
        print(f"| {r['id']} {r['title']} | {r['engine']} | {'pass' if r['passed'] else 'FAIL'} | {n}/{len(r['checks'])} |")
    # The inline engine is the baseline: it is expected to fail the failure scenarios.
    return 0 if all(r["passed"] for r in results if r["engine"] == "dapr") else 1


if __name__ == "__main__":
    sys.exit(main())
