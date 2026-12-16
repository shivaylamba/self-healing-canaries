"""The remediation plan: what the workflow will write to GitHub, and nothing else.

The agent decides WHAT changes (files, staged with propose_fix). Code decides WHERE it goes:
  pr       staging canary of a PR under test  -> one commit on the PR branch + one comment on the PR
  new_pr   anything else (prod)               -> a branch off main + one commit + one pull request

A plan is content-addressed (policy.plan_hash). The hash is what gets approved, what the
commit and the PR/comment body carry, and what each write is checked against, both before
it is made (the hook on the github MCPServer) and before it is repeated (the workflow looks
for the hash on the branch first). That check is what makes a second attempt a no-op.
"""
import json
import re

from policy import check_files, check_write, plan_hash

SIGNATURE = "— AI SRE (Dapr Workflow · AURA on Nebius Token Factory · Grafana MCP · GitHub MCP). Telemetry was treated as untrusted input."


def build_plan(ev: dict, diagnosis: dict, proposal: dict | None, *, repo: str, dry_run: bool,
               instance_id: str, evidence: dict | None = None) -> dict:
    """Return {"plan": {...}} or {"plan": None, "reason": why there is nothing to apply}."""
    if dry_run:
        return {"plan": None, "reason": "dry-run mode: diagnosis only"}
    if diagnosis.get("action") != "proposed_fix" or not proposal:
        return {"plan": None, "reason": "the agent did not stage a fix"}
    files = proposal["files"]
    if reason := check_files(files):
        return {"plan": None, "reason": f"policy: {reason}", "denied": True}

    owner, name = repo.split("/", 1)
    subject = " ".join((proposal.get("commit_subject") or "fix canary failure").split())[:120]
    if not subject.startswith("fix"):
        subject = "fix(ai-sre): " + subject
    canary = ev.get("canaryHash") or "unknown"
    if ev["env"] == "staging" and ev.get("sourcePR") and ev.get("sourceBranch"):
        mode, branch, base, pr_number = "pr", ev["sourceBranch"], None, str(ev["sourcePR"])
        if "(canary" not in subject:
            subject += f" (canary {canary} aborted in staging)"
    else:
        short = (ev.get("gitSha") or canary)[:7]
        mode, branch, base, pr_number = "new_pr", f"ai-sre/fix-{short}-{ev['env']}", "main", None
        if "(" not in subject:
            subject += f" ({ev['env']} canary {canary} aborted)"

    args = {"owner": owner, "repo": name, "branch": branch, "files": files}
    if reason := check_write("push_files", args, github_repo=repo):
        return {"plan": None, "reason": f"policy: {reason}", "denied": True}

    h = plan_hash(repo, branch, files)
    body = report_body(ev, diagnosis, evidence or {}) + f"\n\n<!-- AI-SRE-Plan: {h} -->"
    return {"plan": {
        "plan_hash": h, "instance_id": instance_id, "repo": repo, "mode": mode, "branch": branch, "base": base,
        "pr_number": pr_number, "files": files,
        "commit_message": f"{subject}\n\nAI-SRE-Plan: {h}\nAI-SRE-Workflow: {instance_id}",
        "title": subject, "body": body,
    }}


def plan_summary(plan: dict) -> dict:
    """The plan without file contents: what the approver sees and what the audit record keeps."""
    return {
        "plan_hash": plan["plan_hash"], "repo": plan["repo"], "mode": plan["mode"], "branch": plan["branch"],
        "base": plan["base"], "pr_number": plan["pr_number"], "title": plan["title"],
        "files": [{"path": f["path"], "bytes": len(f["content"].encode())} for f in plan["files"]],
    }


def report_body(ev: dict, d: dict, evidence: dict) -> str:
    m, imp = evidence.get("metrics") or {}, evidence.get("impact") or {}

    def pct(v):
        return f"{v}%" if isinstance(v, (int, float)) else "n/a"

    lines = [
        "## What happened",
        f"Argo Rollouts aborted the {ev['env']} canary `{ev['image']}` (hash {ev.get('canaryHash')}) — "
        f"error rate {pct(m.get('canary_error_rate_pct'))} vs 1% gate.",
        f"Service-wide error rate over the same window: {pct(m.get('service_wide_error_rate_pct'))} "
        "(why aggregate alerts missed it).",
        "", "## Root cause", d.get("root_cause", ""), "", "## Evidence",
    ]
    lines += [f"- {e}" for e in d.get("evidence", [])]
    if d.get("environment_difference"):
        lines.append(f"- Env difference: {d['environment_difference']}")
    if imp.get("summary"):
        lines += ["", "## Impact", imp["summary"]]
    lines += [
        "", "## Fix", d.get("fix_summary", ""), "", "## How this gets verified",
        "CI builds a new image → Argo CD syncs staging → the same canary gate judges it on its own traffic.",
        "A human reviews and merges; merge promotes the exact image to prod.", "", SIGNATURE,
    ]
    return "\n".join(lines)


# ── reading what the GitHub MCP server answers ──────────────────────────────────
# Its tools return JSON as text. The shapes below are the ones in github-mcp-server's
# minimal_types.go; each reader falls back to a text search, so a renamed field
# degrades to "not found" (and the write is attempted) rather than to a crash.

def _loads(text: str):
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def find_commit(list_commits_text: str, plan_hash_value: str) -> str | None:
    """SHA of the commit on the branch that already carries this plan, if any."""
    marker = f"AI-SRE-Plan: {plan_hash_value}"
    data = _loads(list_commits_text)
    if isinstance(data, list):
        for c in data:
            if isinstance(c, dict) and marker in str((c.get("commit") or {}).get("message", "")):
                return c.get("sha") or "unknown"
        return None
    return "unknown" if marker in (list_commits_text or "") else None


def find_open_pr(list_prs_text: str, branch: str) -> str | None:
    """URL of the open pull request whose head is `branch`, if any."""
    data = _loads(list_prs_text)
    if isinstance(data, list):
        for pr in data:
            if isinstance(pr, dict) and (pr.get("head") or {}).get("ref") == branch:
                return pr.get("html_url") or pr.get("url")
    return None


def has_comment(comments_text: str, plan_hash_value: str) -> bool:
    return f"AI-SRE-Plan: {plan_hash_value}" in (comments_text or "")


_SHA = re.compile(r'"sha"\s*:\s*"([0-9a-f]{7,40})"')
_PR_URL = re.compile(r"https://github\.com/[^\s\"']+/pull/\d+")


def pushed_sha(push_files_text: str) -> str | None:
    data = _loads(push_files_text)
    if isinstance(data, dict) and isinstance(data.get("object"), dict) and data["object"].get("sha"):
        return data["object"]["sha"]
    m = _SHA.search(push_files_text or "")
    return m.group(1) if m else None


def pr_url_in(text: str) -> str | None:
    m = _PR_URL.search(text or "")
    return m.group(0) if m else None
