import json

import remediation as r
import stages
from policy import PLAN_MARKER, plan_hash

REPO = "acme/checkout"
STAGING = {"env": "staging", "image": "img:1", "canaryHash": "7d9f", "gitSha": "abc1234def", "sourcePR": "17",
           "sourceBranch": "feat/inventory-v2"}
PROD = {**STAGING, "env": "prod"}
DIAG = {"root_cause": "rc", "offending_change": "oc", "evidence": ["e1"], "environment_difference": None,
        "fix_summary": "fs", "action": "proposed_fix", "confidence": "high"}
PROPOSAL = {"files": [{"path": "apps/payment/inventory.go", "content": "package main\n"}],
            "commit_subject": "fix(ai-sre): sum per-warehouse stock"}


def build(ev, diag=DIAG, proposal=PROPOSAL, dry_run=False):
    return r.build_plan(ev, diag, proposal, repo=REPO, dry_run=dry_run, instance_id="i1",
                        evidence={"metrics": {"canary_error_rate_pct": 30.1, "service_wide_error_rate_pct": 0.3}})


def test_staging_pr_plan_targets_the_pr_branch():
    plan = build(STAGING)["plan"]
    assert (plan["mode"], plan["branch"], plan["base"], plan["pr_number"]) == ("pr", "feat/inventory-v2", None, "17")
    assert plan["plan_hash"] == plan_hash(REPO, "feat/inventory-v2", PROPOSAL["files"])
    # the hash travels in the commit message and in the comment body
    assert PLAN_MARKER.search(plan["commit_message"]).group(1) == plan["plan_hash"]
    assert PLAN_MARKER.search(plan["body"]).group(1) == plan["plan_hash"]
    assert "30.1%" in plan["body"] and "0.3%" in plan["body"]
    assert plan["title"].endswith("(canary 7d9f aborted in staging)")


def test_prod_plan_is_a_new_branch_and_pr():
    plan = build(PROD)["plan"]
    assert (plan["mode"], plan["branch"], plan["base"], plan["pr_number"]) == ("new_pr", "ai-sre/fix-abc1234-prod", "main", None)
    # same event and same files give the same plan: that is what makes a re-run a no-op
    assert build(PROD)["plan"]["plan_hash"] == plan["plan_hash"]


def test_no_plan_cases():
    assert build(STAGING, dry_run=True)["plan"] is None
    assert build(STAGING, diag={**DIAG, "action": "diagnosis_only"})["plan"] is None
    assert build(STAGING, proposal=None)["plan"] is None
    denied = build(STAGING, proposal={**PROPOSAL, "files": [{"path": "deploy/overlays/prod/x.yaml", "content": ""}]})
    assert denied["plan"] is None and denied["denied"] and "protected path" in denied["reason"]
    # a PR whose branch is main can never be pushed to
    denied = build({**STAGING, "sourceBranch": "main"})
    assert denied["plan"] is None and denied["denied"]


def test_plan_summary_has_no_file_contents():
    s = r.plan_summary(build(PROD)["plan"])
    assert s["files"] == [{"path": "apps/payment/inventory.go", "bytes": 13}]
    assert "package main" not in json.dumps(s)


def test_readers_of_github_mcp_answers():
    h = "a" * 64
    commits = json.dumps([{"sha": "111", "commit": {"message": "feat: x"}},
                          {"sha": "222", "commit": {"message": f"fix: y\n\nAI-SRE-Plan: {h}"}}])
    assert r.find_commit(commits, h) == "222"
    assert r.find_commit(commits, "b" * 64) is None
    assert r.find_commit(f"not json but mentions AI-SRE-Plan: {h}", h) == "unknown"
    assert r.find_commit("", h) is None

    prs = json.dumps([{"number": 5, "html_url": "https://github.com/acme/checkout/pull/5", "head": {"ref": "ai-sre/fix"}}])
    assert r.find_open_pr(prs, "ai-sre/fix") == "https://github.com/acme/checkout/pull/5"
    assert r.find_open_pr(prs, "other") is None and r.find_open_pr("[]", "x") is None and r.find_open_pr("oops", "x") is None

    assert r.has_comment(json.dumps([{"body": f"report <!-- AI-SRE-Plan: {h} -->"}]), h)
    assert not r.has_comment("[]", h)
    assert r.pushed_sha('{"ref": "refs/heads/x", "object": {"sha": "abc123def", "type": "commit"}}') == "abc123def"
    assert r.pushed_sha("no json") is None
    assert r.pr_url_in('{"id": "1", "url": "https://github.com/acme/checkout/pull/101"}') == "https://github.com/acme/checkout/pull/101"


def test_stage_prompts_and_parsing():
    p = stages.stage_prompt("metrics", STAGING, REPO, seed_results={"grafana.list_datasources": "[...]"})
    assert "one stage of a durable workflow: **metrics**" in p and "Prometheus-staging" in p and "grafana.list_datasources" in p
    d = stages.stage_prompt("diagnose", STAGING, REPO, findings={"metrics": {"summary": "s"}}, proposal_id="i1")
    assert 'proposal_id="i1"' in d and "PR branch `feat/inventory-v2`" in d and "at ref `feat/inventory-v2`" in d
    d = stages.stage_prompt("diagnose", PROD, REPO, findings={}, proposal_id="i1")
    assert "new branch off main" in d and "at ref `main`" in d
    assert "do not call propose_fix" in stages.stage_prompt("diagnose", PROD, REPO, proposal_id="i1", dry_run=True)

    good = 'thinking...\n```json\n{"summary": "s", "evidence": ["e"], "canary_error_rate_pct": 30.1}\n```'
    assert stages.parse_stage("metrics", good)["canary_error_rate_pct"] == 30.1
    assert stages.parse_stage("metrics", "no json here") is None
    assert stages.parse_stage("metrics", '```json\n{"summary": "s"}\n```') is None          # evidence is required
    assert stages.parse_stage("diagnose", good) is None                                      # wrong shape for the stage
    assert stages.parse_stage("diagnose", "```json\n" + json.dumps(DIAG) + "\n```")["action"] == "proposed_fix"

    assert [s["server"] for s in stages.seeds("impact", STAGING, REPO)] == ["ledger", "ledger", "grafana"]
    assert stages.seeds("history", STAGING, REPO)[0]["args"] == {"owner": "acme", "repo": "checkout", "sha": "abc1234def"}
    assert stages.seeds("history", {**STAGING, "gitSha": ""}, REPO)[0]["tool"] == "list_commits"
