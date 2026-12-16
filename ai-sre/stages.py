"""The investigation, cut into stages the Dapr workflow can checkpoint.

The playbook (playbook.md) stays the agent's system prompt. In the workflow engine the
agent is given one stage at a time; each stage ends with a small JSON object, which the
workflow stores in its history. A restart re-runs at most the stage that was in flight.

  metrics   Prometheus + Loki: how bad, and where the errors concentrate
  history   GitHub: what changed in the failed build
  impact    ledger + Prometheus: who was hit, how hard, did this image pass elsewhere
  diagnose  correlates the three, reads the code, stages a fix with propose_fix

Before the agent runs a stage, the workflow calls the MCP servers that stage depends on
through Dapr (`seeds`). The calls give the agent a head start, and they are how the
workflow finds out an MCP server is down before a model starts reasoning without it.
"""
import json

from pydantic import BaseModel, ConfigDict, ValidationError

from agent import json_candidates

EVIDENCE_STAGES = ("metrics", "history", "impact")
SEED_MAX_CHARS = 4000


class Findings(BaseModel):
    """What every evidence stage returns. Extra keys are kept."""
    model_config = ConfigDict(extra="allow")
    summary: str
    evidence: list[str]


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="allow")
    root_cause: str
    offending_change: str
    evidence: list[str]
    environment_difference: str | None = None
    fix_summary: str
    action: str                      # proposed_fix | diagnosis_only
    confidence: str


def seeds(stage: str, ev: dict, repo: str) -> list[dict]:
    """The MCP calls the workflow makes through Dapr before the agent runs `stage`."""
    owner, name = repo.split("/", 1)
    if stage == "metrics":
        return [{"server": "grafana", "tool": "list_datasources", "args": {}}]
    if stage == "history":
        if ev.get("gitSha"):
            return [{"server": "github", "tool": "get_commit",
                     "args": {"owner": owner, "repo": name, "sha": ev["gitSha"]}}]
        return [{"server": "github", "tool": "list_commits",
                 "args": {"owner": owner, "repo": name, "sha": ev.get("sourceBranch") or "main", "perPage": 5}}]
    if stage == "impact":
        return [{"server": "ledger", "tool": "compare_environments", "args": {"image": ev["image"]}},
                {"server": "ledger", "tool": "get_release_history", "args": {"limit": 20}},
                {"server": "grafana", "tool": "list_datasources", "args": {}}]
    return []


_HEADER = (
    "STAGED MODE. You are running as one stage of a durable workflow: **{stage}**.\n"
    "Do only this stage, then stop and return its JSON. Other stages run in parallel or after you.\n"
    "GitHub writes are disabled for you in this mode: do not call push_files, create_branch,\n"
    "create_pull_request, create_or_update_file or add_issue_comment. The workflow applies the fix\n"
    "after a policy check and an approval.\n\n"
    "GITHUB_REPO: {repo}\n"
    "Prometheus datasource: Prometheus-{env}   Loki datasource: Loki-{env}\n"
    "Other environments' datasources follow the same naming (Prometheus-staging, Loki-prod, ...).\n\n"
    "<rollout_notification>\n{event}\n</rollout_notification>\n"
)

_TASK = {
    "metrics": (
        "Stage task (playbook steps 2 and 3): quantify the failure and find where it concentrates.\n"
        "- Prometheus: requests and 5xx on the canary hash and on the stable hash over the canary's life;\n"
        "  the canary error rate vs the 1% gate; the service-wide error rate over the same window.\n"
        "- Loki: read real ERROR lines for the canary hash. Group by error_type, checkout_currency,\n"
        "  checkout_region, checkout_sku and name the dimension the errors concentrate in.\n"
        "Do not read code and do not look at GitHub.\n\n"
        "End with one JSON object in a ```json block with these keys:\n"
        "summary (string, two sentences), canary_error_rate_pct (number), stable_error_rate_pct (number),\n"
        "service_wide_error_rate_pct (number), canary_requests (number), canary_errors (number),\n"
        "error_signature (string: one quoted log line), concentrated_in (string: the dimension and its values),\n"
        "evidence (list of strings: each a number or a quoted line, with the query that produced it)."
    ),
    "history": (
        "Stage task (playbook step 5): find what changed in the failed build.\n"
        "- GitHub: the commit for gitSha, and the PR's commits and files if sourcePR is set.\n"
        "- List the files changed under apps/payment/ and what each change does.\n"
        "Do not query telemetry. Do not propose a fix yet.\n\n"
        "End with one JSON object in a ```json block with these keys:\n"
        "summary (string, two sentences), changed_files (list of strings), changes (list of strings: one per\n"
        "file, what it changed), suspects (list of strings: file and function that could fail at runtime, and why),\n"
        "evidence (list of strings: commit SHAs, PR numbers, quoted diff lines)."
    ),
    "impact": (
        "Stage task (playbook steps 1 and 4): who was hit, how hard, and what would have happened without the gate.\n"
        "- Ledger: did this same image already pass in another environment?\n"
        "- Prometheus: how many requests failed on the canary, and what share of all payment traffic that was.\n"
        "- Which customers: the currencies, regions or SKUs that failed (Loki), and their share of this\n"
        "  environment's traffic (deploy/overlays/<env>/loadgen.env on main gives the traffic profile).\n"
        "- If the image passed elsewhere, name the environment difference that explains it.\n"
        "- Project the error rate had the canary been promoted to 100%.\n\n"
        "End with one JSON object in a ```json block with these keys:\n"
        "summary (string, two sentences), failed_requests (number), share_of_traffic_pct (number),\n"
        "affected_segment (string), projected_error_rate_at_full_rollout_pct (number),\n"
        "passed_elsewhere (boolean), environment_difference (string or null),\n"
        "severity (\"low\" | \"medium\" | \"high\"), evidence (list of strings)."
    ),
    "diagnose": (
        "Stage task (playbook step 5, and the fix from step 6): correlate the findings below, pin the bug to a\n"
        "file and function, and stage the smallest correct fix.\n"
        "- Read the files you need with get_file_contents at ref `{ref}`.\n"
        "- If the findings disagree with each other or with the code, say so and lower your confidence.\n"
        "- {fix_rule}\n"
        "- Stage the fix by calling the ledger tool `propose_fix` exactly once, with\n"
        "  proposal_id=\"{proposal_id}\", files=[{{\"path\": ..., \"content\": <the full new file>}}, ...] and a\n"
        "  commit_subject. propose_fix does not write to GitHub. If it answers REJECTED, correct the\n"
        "  proposal and call it again. If no safe fix exists, do not call it.\n\n"
        "End with one JSON object in a ```json block with exactly these keys:\n"
        "root_cause (string, two sentences, speakable on stage), offending_change (string), evidence (list of\n"
        "strings), environment_difference (string or null), fix_summary (string),\n"
        "action (\"proposed_fix\" | \"diagnosis_only\"), confidence (\"high\" | \"medium\" | \"low\")."
    ),
}

_FIX_RULE = {
    "pr": "The fix goes to the PR branch `{branch}`: change only what fixes the bug.",
    "new_pr": ("The fix goes to a new branch off main. If the root cause is an environment difference staging "
               "could not see, also change deploy/overlays/staging/loadgen.env so staging sends that traffic "
               "(playbook step 6B.3)."),
}


def stage_prompt(stage: str, ev: dict, repo: str, seed_results: dict | None = None,
                 findings: dict | None = None, proposal_id: str = "", dry_run: bool = False) -> str:
    parts = [_HEADER.format(stage=stage, repo=repo, env=ev["env"], event=json.dumps(ev, indent=2))]
    if seed_results:
        parts.append("The workflow already made these calls for you. Do not repeat them.")
        for name, text in seed_results.items():
            parts.append(f"<tool_result tool=\"{name}\">\n{text[:SEED_MAX_CHARS]}\n</tool_result>")
    if findings:
        parts.append("Findings from the earlier stages (each was produced from tool results):")
        for name, f in findings.items():
            parts.append(f"<findings stage=\"{name}\">\n{json.dumps(f, indent=2)}\n</findings>")
    task = _TASK[stage]
    if stage == "diagnose":
        staging_pr = ev["env"] == "staging" and ev.get("sourcePR") and ev.get("sourceBranch")
        fix_rule = (_FIX_RULE["pr"].format(branch=ev.get("sourceBranch")) if staging_pr else _FIX_RULE["new_pr"])
        if dry_run:
            fix_rule = "DRY RUN: do not call propose_fix. Describe the fix only; action=diagnosis_only."
        task = task.format(ref=ev.get("sourceBranch") if staging_pr else "main", fix_rule=fix_rule,
                           proposal_id=proposal_id)
    parts.append(task)
    return "\n\n".join(parts)


def parse_stage(stage: str, final: str) -> dict | None:
    """The last JSON object in the agent's reply that has this stage's shape."""
    model = Diagnosis if stage == "diagnose" else Findings
    for obj in reversed(json_candidates(final)):
        try:
            return model.model_validate(obj).model_dump()
        except ValidationError:
            continue
    return None
