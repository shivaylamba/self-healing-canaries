import policy

REPO = "acme/checkout"
FILES = [{"path": "apps/payment/inventory.go", "content": "package main\n"}]


def w(tool, **a):
    return policy.check_write(tool, {"owner": "acme", "repo": "checkout", **a}, github_repo=REPO)


def test_check_write_allows_a_push_to_a_pr_branch():
    assert w("push_files", branch="feat/x", files=FILES) is None


def test_check_write_denials():
    assert "not allowed" in w("push_files", branch="main", files=FILES)
    assert "protected path" in w("push_files", branch="feat/x", files=[{"path": ".github/workflows/ci.yml", "content": ""}])
    assert "protected path" in w("create_or_update_file", branch="feat/x", path="deploy/overlays/prod/release.yaml")
    assert "target branch" in w("create_branch")
    assert "not allowed" in w("create_pull_request", head="acme:main", base="main")
    assert "only acme/checkout" in policy.check_write(
        "push_files", {"owner": "evil", "repo": "x", "branch": "feat/x"}, github_repo=REPO)
    assert "dry-run" in policy.check_write("push_files", {"branch": "feat/x"}, github_repo=REPO, dry_run=True)


def test_check_files():
    assert policy.check_files(FILES) is None
    assert policy.check_files([]) == "no files proposed"
    assert "protected" in policy.check_files([{"path": "demo/fixes/x.go", "content": ""}])
    assert "repository-relative" in policy.check_files([{"path": "../etc/passwd", "content": ""}])
    assert "repository-relative" in policy.check_files([{"path": "/etc/passwd", "content": ""}])
    assert "twice" in policy.check_files(FILES + FILES)
    assert "full new content" in policy.check_files([{"path": "a.go"}])


def test_plan_hash_is_content_addressed():
    h = policy.plan_hash(REPO, "feat/x", FILES)
    assert h == policy.plan_hash("ACME/Checkout", "feat/x", list(FILES))          # repo case does not matter
    assert h != policy.plan_hash(REPO, "feat/y", FILES)
    assert h != policy.plan_hash(REPO, "feat/x", [{**FILES[0], "content": "package main\n\n"}])
    two = FILES + [{"path": "b.go", "content": "x"}]
    assert policy.plan_hash(REPO, "feat/x", two) == policy.plan_hash(REPO, "feat/x", two[::-1])   # order does not


class Approvals:
    """Stands in for the ledger's approval lookups."""

    def __init__(self, *plans):
        self.plans = plans

    def __call__(self, plan_hash=None, branch=None):
        for p in self.plans:
            if (plan_hash and p["plan_hash"] == plan_hash) or (branch and not plan_hash and p["branch"] == branch):
                return p
        return None


def auth(tool, approvals, **a):
    return policy.authorize_workflow_call(tool, {"owner": "acme", "repo": "checkout", **a}, github_repo=REPO,
                                          dry_run=False, approved_plan=approvals)


def test_hook_allows_only_what_an_approved_plan_names():
    h = policy.plan_hash(REPO, "ai-sre/fix-abc-prod", FILES)
    plan = {"plan_hash": h, "branch": "ai-sre/fix-abc-prod", "base": "main", "pr_number": None}
    ok = Approvals(plan)
    msg = f"fix: x\n\nAI-SRE-Plan: {h}"
    assert auth("create_branch", ok, branch="ai-sre/fix-abc-prod", from_branch="main") is None
    assert auth("push_files", ok, branch="ai-sre/fix-abc-prod", files=FILES, message=msg) is None
    assert auth("create_pull_request", ok, head="ai-sre/fix-abc-prod", base="main", title="t",
                body=f"report\n<!-- AI-SRE-Plan: {h} -->") is None

    none = Approvals()
    assert "no approved plan" in auth("push_files", none, branch="ai-sre/fix-abc-prod", files=FILES, message=msg)
    assert "no approved plan" in auth("create_branch", none, branch="ai-sre/fix-abc-prod")
    assert "no approved plan" in auth("push_files", ok, branch="ai-sre/fix-abc-prod", files=FILES, message="fix: x")
    # the approved hash on other contents, another branch, another base
    tampered = [{**FILES[0], "content": "package main\n// extra\n"}]
    assert "not the files that were approved" in auth("push_files", ok, branch="ai-sre/fix-abc-prod", files=tampered, message=msg)
    assert "targets ai-sre/fix-abc-prod" in auth("push_files", ok, branch="feat/other", files=FILES, message=msg)
    assert "does not cover" in auth("create_pull_request", ok, head="ai-sre/fix-abc-prod", base="release",
                                    body=f"<!-- AI-SRE-Plan: {h} -->")
    # the ordinary rules still apply first
    assert "not allowed" in auth("push_files", ok, branch="main", files=FILES, message=msg)


def test_hook_comment_only_on_the_plans_pr():
    h = policy.plan_hash(REPO, "feat/x", FILES)
    ok = Approvals({"plan_hash": h, "branch": "feat/x", "base": None, "pr_number": "17"})
    body = f"report\n<!-- AI-SRE-Plan: {h} -->"
    assert auth("add_issue_comment", ok, issue_number=17, body=body) is None
    assert "PR #17 only" in auth("add_issue_comment", ok, issue_number=18, body=body)


def test_hook_reads_and_unknown_tools():
    none = Approvals()
    assert auth("list_commits", none, sha="feat/x") is None
    assert "only acme/checkout" in policy.authorize_workflow_call(
        "get_commit", {"owner": "other", "repo": "repo", "sha": "abc"}, github_repo=REPO, dry_run=False, approved_plan=none)
    for tool in ("merge_pull_request", "delete_file", "create_or_update_file", "update_pull_request_branch"):
        assert "not a tool the workflow may call" in auth(tool, none)
