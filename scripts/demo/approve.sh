#!/usr/bin/env bash
# Approve (or reject) the plan an AI SRE workflow is waiting on.
# Usage: approve.sh [approve|reject]      (AI_SRE_ENGINE=dapr only)
# The same thing as the Approve / Reject buttons on http://localhost:8088.
source "$(dirname "$0")/../lib.sh"
DECISION=${1:-approve}
[[ "$DECISION" == approve || "$DECISION" == reject ]] || die "usage: approve.sh [approve|reject]"
export DECISION APPROVER="${APPROVER:-${USER:-presenter}}" AI_SRE_APPROVAL_TOKEN="${AI_SRE_APPROVAL_TOKEN:-}"
python3 - <<'PY'
import json, os, sys, urllib.error, urllib.request
base = os.environ.get("AI_SRE_URL", "http://localhost:8088")
state = json.load(urllib.request.urlopen(base + "/api/state", timeout=10))
inv = next((i for i in state["investigations"] if i["status"] == "awaiting_approval"), None)
if not inv:
    sys.exit(" ✘ no investigation is waiting for approval")
plan = inv["plan"]
print(f"  {inv['event']['env']} canary {inv['event'].get('canaryHash')}: {plan['title']}")
print(f"  branch {plan['branch']}" + (f" -> pull request into {plan['base']}" if plan["mode"] == "new_pr" else f" (PR #{plan['pr_number']})"))
for f in plan["files"]:
    print(f"    {f['path']}")
print(f"  plan {plan['plan_hash'][:16]}")
body = json.dumps({"decision": os.environ["DECISION"], "approver": os.environ["APPROVER"], "plan_hash": plan["plan_hash"]})
req = urllib.request.Request(f"{base}/approvals/{inv['instance_id']}", data=body.encode(), method="POST",
                             headers={"Content-Type": "application/json", "X-Approval-Token": os.environ["AI_SRE_APPROVAL_TOKEN"]})
try:
    print(" ✔", json.load(urllib.request.urlopen(req, timeout=20)))
except urllib.error.HTTPError as e:
    sys.exit(f" ✘ {e.code}: {e.read().decode()}")
PY
