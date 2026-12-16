"""Guardrail 2: what a GitHub write may touch.

One set of rules, used in three places:
  - AURA's HITL webhook (/hitl/policy) in the inline engine,
  - the propose_fix tool and the plan check in the workflow engine,
  - the beforeCallTool hook on the Dapr `github` MCPServer, which sees every call the
    workflow makes and is the last thing between a plan and GitHub.
"""
import hashlib
import json
import re

PROTECTED_BRANCHES = {"main", "master"}
PROTECTED_PATHS = (".github/", "deploy/overlays/prod/", "demo/", "apps/payment/pspsandbox/")

WRITE_TOOLS = ("push_files", "create_or_update_file", "create_branch", "create_pull_request", "add_issue_comment")
# What the workflow itself may call on the github MCPServer. Anything else is refused by the hook.
WORKFLOW_READ_TOOLS = ("get_commit", "list_commits", "list_pull_requests", "issue_read")
WORKFLOW_WRITE_TOOLS = ("push_files", "create_branch", "create_pull_request", "add_issue_comment")

PLAN_MARKER = re.compile(r"AI-SRE-Plan: ([0-9a-f]{64})")


def protected_path(path: str) -> bool:
    return path.lstrip("/").startswith(PROTECTED_PATHS)


def check_write(tool: str, a: dict, *, github_repo: str, dry_run: bool = False) -> str | None:
    """Return a denial reason for one GitHub write, or None to allow it."""
    if dry_run:
        return "dry-run mode: GitHub writes are disabled"
    repo = f"{a.get('owner', '')}/{a.get('repo', '')}"
    if a.get("owner") and repo.lower() != github_repo.lower():
        return f"only {github_repo} may be changed, not {repo}"
    branch = a.get("branch") if tool != "create_pull_request" else a.get("head")
    if tool in ("push_files", "create_or_update_file", "create_branch", "create_pull_request"):
        if not branch:
            return "a target branch is required"
        if branch.split(":")[-1] in PROTECTED_BRANCHES:
            return f"writes to {branch} are not allowed; push to a PR branch"
    paths = [f.get("path", "") for f in a.get("files", []) if isinstance(f, dict)]
    if a.get("path"):
        paths.append(a["path"])
    for path in paths:
        if protected_path(path):
            return f"{path} is a protected path"
    return None


def check_files(files: list[dict]) -> str | None:
    """Return a denial reason for a proposed set of files, or None."""
    if not files:
        return "no files proposed"
    seen = set()
    for f in files:
        if not isinstance(f, dict) or not f.get("path") or not isinstance(f.get("content"), str):
            return "each file needs a path and its full new content"
        path = f["path"]
        if path.startswith("/") or ".." in path.split("/"):
            return f"{path} is not a repository-relative path"
        if protected_path(path):
            return f"{path} is a protected path"
        if path in seen:
            return f"{path} is listed twice"
        seen.add(path)
    return None


def plan_hash(repo: str, branch: str, files: list[dict]) -> str:
    """Content address of a remediation: the repo, the branch, and every file's full new content.

    The human approves this hash, the commit message carries it, and the hook recomputes it
    from the arguments of the write. If one byte of one file differs, the write is refused.
    """
    body = {"repo": repo.lower(), "branch": branch,
            "files": sorted(([f["path"], f["content"]] for f in files), key=lambda x: x[0])}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def plan_hash_in(args: dict) -> str | None:
    """The plan hash a write carries in its commit message or body."""
    for field in ("message", "body"):
        m = PLAN_MARKER.search(str(args.get(field) or ""))
        if m:
            return m.group(1)
    return None


def authorize_workflow_call(tool: str, a: dict, *, github_repo: str, dry_run: bool, approved_plan) -> str | None:
    """The hook's decision for one call the workflow makes on the github MCPServer.

    `approved_plan(plan_hash=..., branch=...)` looks up a recorded approval. A write is
    allowed only if it passes check_write AND an approval of that exact plan is on record
    AND the write stays inside what that plan named (repo, branch, PR).
    """
    if tool in WORKFLOW_READ_TOOLS:
        repo = f"{a.get('owner', '')}/{a.get('repo', '')}"
        if repo.lower() != github_repo.lower():
            return f"only {github_repo} may be read, not {repo}"
        return None
    if tool not in WORKFLOW_WRITE_TOOLS:
        return f"{tool} is not a tool the workflow may call"
    if reason := check_write(tool, a, github_repo=github_repo, dry_run=dry_run):
        return reason
    if tool == "create_branch":
        plan = approved_plan(branch=a.get("branch"))
    else:
        h = plan_hash_in(a)
        plan = approved_plan(plan_hash=h) if h else None
    if not plan:
        return "no approved plan covers this write"
    if tool in ("push_files", "create_branch") and a.get("branch") != plan.get("branch"):
        return f"the approved plan targets {plan.get('branch')}, not {a.get('branch')}"
    if tool == "push_files":
        files = [f for f in a.get("files", []) if isinstance(f, dict) and "path" in f and "content" in f]
        if plan_hash(github_repo, a.get("branch", ""), files) != plan.get("plan_hash"):
            return "the files in this push are not the files that were approved"
    if tool == "create_pull_request" and (a.get("head") != plan.get("branch") or a.get("base") != plan.get("base")):
        return "the approved plan does not cover this pull request"
    if tool == "add_issue_comment" and str(a.get("issue_number")) != str(plan.get("pr_number")):
        return f"the approved plan comments on PR #{plan.get('pr_number')} only"
    return None
