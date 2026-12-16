# The investigation as a Dapr Workflow

With `AI_SRE_ENGINE=dapr` (the default in `demo.env`), each aborted canary starts one
[Dapr Workflow](https://docs.dapr.io/developing-applications/building-blocks/workflow/) instead of
one in-process task. The workflow survives a restart of the AI SRE pod, waits out an MCP server
that is down, waits for a human where policy asks for one, writes the fix to GitHub at most once,
and leaves a record of what it saw, decided and did.

`AI_SRE_ENGINE=inline` keeps the original behaviour, and `scripts/up.sh` then installs no Dapr.

> **Status.** Everything below was run against a real Dapr 1.19.3 sidecar on one machine, with
> stand-ins for the model and for the Grafana and GitHub MCP servers. It has **not** yet been run
> in the kind clusters, with the real model, or against the real MCP servers. See
> [What is not verified yet](#what-is-not-verified-yet).

## What runs where

```
Argo Rollouts (staging, prod) ── on-rollout-aborted ──▶ ai-sre  POST /hooks/rollout
                                                           │ schedule, instance id = env + canary hash + image
                                                           ▼
┌─ canary_investigation (Dapr Workflow) ──────────────────────────────────────────────────────┐
│ 1 evidence ─┬─ metrics   seed: grafana.list_datasources        then the agent, read-only    │
│  (parallel) ├─ history   seed: github.get_commit                then the agent, read-only    │
│             └─ impact    seed: ledger.compare_environments, …   then the agent, read-only    │
│ 2 diagnose     the agent correlates the three findings and stages a fix: ledger.propose_fix  │
│ 3 plan         code picks the branch; policy check; plan hash = sha256(repo, branch, files)  │
│ 4 approval     env in AI_SRE_APPROVAL_ENVS → wait for a human (deadline); else policy        │
│ 5 remediation  github.create_branch / push_files / create_pull_request / add_issue_comment   │
│                each one checked by the github_policy hook, each one skipped if already done  │
│ 6 record       report for the stage UI + the audit chain                                     │
└──────────────────────────────────────────────────────────────────────────────────────────────┘
   seeds and GitHub calls = dapr.internal.mcp.<server>.CallTool.<tool>, run by the sidecar
   the agent = AURA, one prompt per stage (ai-sre/stages.py)
```

The pieces:

| | |
|---|---|
| [`ai-sre/workflow.py`](../ai-sre/workflow.py) | the workflow, its activities, the `github_policy` hook |
| [`ai-sre/stages.py`](../ai-sre/stages.py) | the playbook cut into four stage prompts, and what each must return |
| [`ai-sre/remediation.py`](../ai-sre/remediation.py) | the plan: where the fix goes, and how a repeat is recognised |
| [`ai-sre/policy.py`](../ai-sre/policy.py) | one set of rules for the agent's proposal, the plan, and every GitHub call |
| [`platform/dapr/`](../platform/dapr/) | the state store, the three `MCPServer` resources, the startup `Resiliency` |

## What changed for the agent

In the inline engine the agent does everything in one run, GitHub writes included. Here it gets
one stage at a time, and **it has no GitHub write at all**: AURA's policy webhook denies all five.
In the `diagnose` stage it calls a new tool on the ledger MCP server, `propose_fix(proposal_id,
files, commit_subject)`, which stores the proposed files next to the investigation and writes
nothing to GitHub. The model decides *what* changes. Code decides *where* it goes (the PR branch
for a staging canary, a new `ai-sre/fix-…` branch and pull request otherwise), whether it may,
and does the writing.

## What survives what

| Failure | What happens | Benchmark |
|---|---|---|
| The ai-sre process dies mid-investigation | Stage results already in the workflow history are kept. The stage that was in flight runs again from its start. Nothing is written twice. | S1a |
| The agent ends a stage without a usable answer | Dapr retries that stage (4 attempts, backing off from 5 s). The other stages are untouched. | S1c |
| The whole pod dies (service + sidecar) | Same. Workflow state is in Redis, outside the pod; the ledger is on a volume. | S1b |
| An MCP server is down | The seed call comes back as an error result; the workflow retries it on a durable timer (2 s, doubling, capped at 30 s, 8 attempts by default). The agent is not started against a server that is down. | S2a, S2b |
| It stays down past the budget | The investigation ends as `error`, naming the server. Nothing is written. | S2c |
| The pod restarts while a plan waits for approval | The workflow is still waiting afterwards. No stage runs again. An approval then goes through. | S3a |
| Nobody approves / someone rejects | `expired` after `AI_SRE_APPROVAL_TIMEOUT_S` / `rejected`. Nothing is written; the diagnosis is kept. | S3b, S3c |
| Rollouts sends the notification again | Same instance id, so no second workflow. | S4a |
| The investigation is re-run by hand | A new workflow, the same plan hash: it finds its commit on the branch and its PR or comment, and writes nothing. | S4b |
| Something calls the GitHub MCP server around the workflow | The hook refuses it. | S4c |

Granularity is the stage, not the model turn: a stage that dies after four minutes of tool calls
starts over. Finer steps would mean running the agent loop itself as workflow steps, which this
does not do.

## How a fix reaches GitHub

1. **Proposal.** The agent calls `propose_fix`. Protected paths (`.github/`, `deploy/overlays/prod/`,
   `demo/`, the PSP sandbox) are refused there, with the reason, so it can correct itself.
2. **Plan.** `build_plan` adds the target and computes the plan hash over the repository, the branch
   and every file's full content.
3. **Approval.** Environments in `AI_SRE_APPROVAL_ENVS` (default `prod`) wait for
   `POST /approvals/{instance}` with that hash; the stage page has Approve and Reject buttons, and
   there is `scripts/demo/approve.sh`. An approval that names a different hash is refused. Other
   environments are approved by policy, which is recorded as such.
4. **The hook.** The `github` MCPServer has a `beforeCallTool` hook: before every call the sidecar
   runs the `github_policy` workflow. It allows four reads, and four writes only when a recorded
   approval covers them: same repository, same branch, the PR the plan names, and for `push_files`
   the hash recomputed from the files actually being pushed. `merge_pull_request` and every other
   tool are refused. This holds for any caller of that MCPServer, not only the investigation.
5. **At most once.** Before each write the workflow looks for that write's own result: a commit on
   the branch whose message carries `AI-SRE-Plan: <hash>`, an open pull request for the branch, a
   comment carrying the hash. Found means skipped, and the record says so.
6. **Record.** `GET /api/audit/{instance}` returns the entries (signals, decisions, approvals,
   actions), each carrying the hash of the one before it, and two checks: the chain verifies, and
   every recorded action was for a plan that had been approved. The same response includes Dapr's
   own history of the workflow as a second record.

The existing guardrails still apply: the PAT is scoped to one repository, `main` needs a pull
request, the canary gate judges the fix, and a human merges.

## Running it

```bash
# demo.env: AI_SRE_ENGINE=dapr, DAPR_VERSION, AI_SRE_APPROVAL_ENVS=prod
scripts/up.sh                  # also installs Dapr on the staging cluster and applies platform/dapr/
scripts/demo/approve.sh        # approve the plan a workflow is waiting on   (or: approve.sh reject)
curl -s localhost:8088/api/audit/<instance> | jq '.chain, .checks'
```

The image needs rebuilding (`scripts/build-local.sh`, or the release workflow): it now includes the
Dapr SDK. In the demo, part 1 is unchanged, because staging fixes are approved by policy. In part 2
the prod investigation stops at **awaiting approval** until you approve; set
`AI_SRE_APPROVAL_ENVS=` in `demo.env` to never wait.

## Benchmark

```bash
pip install -r ai-sre/requirements.txt pytest
ai-sre/bench/get-dapr.sh                 # daprd, placement, scheduler into ~/.dapr/bin (or: dapr init --slim)
python ai-sre/bench/bench.py             # about 8 minutes; --only S1 S3 for some; --engine dapr|inline
```

Each scenario starts a fresh stack as local processes: the ai-sre service, `daprd` with placement
and scheduler, a SQLite state store, and stand-ins for AURA and for the Grafana and GitHub MCP
servers ([`ai-sre/bench/`](../ai-sre/bench/)). The stand-ins speak the real protocols, so the
service and Dapr run unmodified; the GitHub one keeps a repository and counts writes. The stand-in
agent is scripted: its stages take 2 s (metrics), 5 s (history), 8 s (impact) and 2 s (diagnose),
so there is time to break things in the middle. Processes are killed with `SIGKILL`.

Results of one full run (Dapr 1.19.3, Python SDK 1.19.1, Linux x86-64, 4 vCPU). "Checks" are the
assertions the scenario makes; a scenario passes when all of them hold.

| | Scenario | Dapr engine | What happened | Inline engine |
|---|---|---|---|---|
| S0 | Reference: nothing fails | **pass** (7/7) | staging fix in 10.5 s; prod reaches the approval gate in 10.3 s; 15 audit entries, 67 workflow history events | **pass** (2/2). Staging fix in 8.1 s. |
| S1a | Worker killed mid-investigation (service process) | **pass** (5/5) | done 10.3 s after the restart; agent stage runs: metrics 1, history 2, impact 2, diagnose 1; 1 commit, 1 comment | **fail** (0/2). Investigation left `running` for good; a repeated notification is skipped. |
| S1b | Worker killed mid-investigation (service + sidecar, as a pod restart) | **pass** (5/5) | done 10.3 s after the restart; agent stage runs: metrics 1, history 2, impact 2, diagnose 1; 1 commit, 1 comment | not applicable |
| S1c | A stage ends without a usable answer, once | **pass** (3/3) | history ran twice, the others once; done in 17.5 s | not applicable |
| S2a | Grafana MCP down for 10 s at the start | **pass** (6/6) | done in 25.5 s; 8 retry lines; each stage ran once; the agent saw no failed tool call | not applicable |
| S2b | GitHub MCP down for 8 s during remediation | **pass** (4/4) | done 15.5 s after approval; 1 branch, 1 commit, 1 PR | not applicable |
| S2c | Grafana MCP down longer than the retry budget | **pass** (3/3) | gave up after 23.3 s: "MCP server grafana unavailable after 6 attempts (metrics stage)"; nothing written | not applicable |
| S3a | Service + sidecar restarted while waiting for approval | **pass** (8/8) | still waiting after 8 s down; no stage re-run; PR opened 0.2 s after approval | not applicable |
| S3b | Approval rejected | **pass** (3/3) | ended `rejected`; nothing written; diagnosis kept | not applicable |
| S3c | Nobody answers the approval | **pass** (2/2) | ended `expired` after the 6 s deadline; nothing written | not applicable |
| S4a | The same abort notification 5 times at once | **pass** (4/4) | 1 investigation, 4 answered `skipped`; 1 commit, 1 comment | **pass** (4/4). |
| S4b | The investigation re-run by hand after it finished | **pass** (4/4) | second run wrote nothing (commits 1, comments 1) | **fail** (1/2). Second run wrote again: 2 commits, 2 comments. |
| S4c | GitHub writes attempted around the workflow | **pass** (6/6) | 5 of 5 attempts refused by the hook; nothing written | not applicable |

"Not applicable" for the inline engine: it has no approval step and no sidecar, and what it does
when an MCP server is down depends on the model, which a scripted agent cannot show. The benchmark
runs with a shorter MCP retry budget than the default (6 attempts, 1 s doubling to 8 s, about
23 s), which is what S2c runs out of.

Not in the table: in S1a and S1b the worker is killed once the metrics stage's result is recorded
and while history and impact are running. A stage whose answer arrived a few milliseconds before
the kill, and was not yet recorded, runs again; that happened once in an earlier run of S1b and
is the at-least-once behaviour to expect.

What the numbers say: the orchestration does what the table above claims, on this machine, in one
run. What they do not say: anything about a model's diagnosis quality, about latency with real
stage durations (minutes, not seconds), or about Kubernetes. The inline rows are the baseline. Its
duplicate writes in S4b come from the scripted agent repeating its writes; a real model might
notice the earlier commit, but nothing in that engine makes it.

## Configuration

| Variable | Default | |
|---|---|---|
| `AI_SRE_ENGINE` | `inline` (`dapr` in `demo.env`) | how an investigation runs |
| `AI_SRE_APPROVAL_ENVS` | `prod` | comma-separated environments whose fixes wait for a human |
| `AI_SRE_APPROVAL_TIMEOUT_S` | `1800` | how long a plan waits before the investigation ends as `expired` |
| `AI_SRE_APPROVAL_TOKEN` | empty | when set, `POST /approvals` needs it in `X-Approval-Token` |
| `AI_SRE_MCP_RETRY_ATTEMPTS` / `_FIRST_S` / `_MAX_S` | `8` / `2` / `30` | retry budget for an unavailable MCP server (about 2 minutes) |
| `AI_SRE_DRY_RUN` | `false` | diagnose only: no proposal, no plan, no write |

These are read when an investigation is scheduled and carried in the workflow input, so a restart
with different values does not change an investigation that is already running.

## What is not verified yet

- **The real path end to end.** No run in the kind clusters, with the real model, or against
  mcp-grafana and GitHub's remote MCP server. The Dapr manifests validate against the 1.19.3 CRD
  schemas, and the GitHub tool arguments and answer shapes were taken from the github-mcp-server
  source, but none of that has met the real services. `scripts/up.sh`'s Dapr steps and the new CI
  workflow have not been executed.
- **The stage prompts with a real model.** Whether the model keeps to one stage, returns the JSON,
  and calls `propose_fix` with whole files is untested. If a stage's JSON does not parse, the
  activity fails and is retried (4 attempts), then the investigation ends as `error`.
- **One window where a write can repeat.** MCP calls run in the sidecar with at-least-once
  delivery. If the sidecar dies after GitHub accepted a push and before Dapr recorded the result,
  the push is made again: a second commit with the same content. A second pull request cannot
  happen (GitHub refuses it); a second comment can. The check-before-write covers every other case.
- **Approvals are not authenticated** unless `AI_SRE_APPROVAL_TOKEN` is set, and then by a shared
  secret. The approver's name is whatever the caller sends. Real use needs identity (SSO, a signed
  Slack action) in front of that endpoint.
- **The sidecar needs its MCP servers at startup.** It discovers their tools when it starts, waits
  about a minute for them (`platform/dapr/resiliency.yaml`), then exits and is restarted. If
  GitHub's MCP server is unreachable when the pod starts, no workflow runs until it is.
- **The audit chain detects edits; it does not prevent them.** It lives in the same SQLite file as
  the ledger. Someone who can rewrite the file can rewrite the chain. Anchoring the head hash
  somewhere else (the PR body, a signed log) is the next step.
