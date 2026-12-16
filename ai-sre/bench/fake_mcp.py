"""Stand-ins for the two external MCP servers, for the benchmark and the tests.

  python fake_mcp.py grafana --port 8000
  python fake_mcp.py github  --port 8001 --state /tmp/github.json

They speak real MCP over streamable HTTP, so Dapr's MCPServer resources connect to them
exactly as they connect to mcp-grafana and to GitHub's remote server. The github one keeps
a small in-memory repository (branches, commits, pull requests, comments) and counts every
write, which is what the benchmark asserts on. Tool names, arguments and answer shapes
follow github-mcp-server (pkg/github/minimal_types.go). GET /stats returns the counters.
"""
import argparse
import hashlib
import json
import os
import time

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

CALLS: dict[str, int] = {}


def count(tool: str) -> None:
    CALLS[tool] = CALLS.get(tool, 0) + 1


def server(name: str, port: int) -> FastMCP:
    return FastMCP(name, stateless_http=True, json_response=True, host="127.0.0.1", port=port,
                   transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


# ── grafana ─────────────────────────────────────────────────────────────────────
def grafana(port: int) -> FastMCP:
    m = server("fake-grafana", port)

    @m.tool()
    def list_datasources() -> str:
        """List datasources."""
        count("list_datasources")
        return json.dumps([{"uid": f"{kind.lower()}-{env}", "name": f"{kind}-{env}", "type": kind.lower()}
                           for env in ("staging", "prod") for kind in ("Prometheus", "Loki")])

    @m.tool()
    def query_prometheus(datasourceUid: str, expr: str, queryType: str = "instant") -> str:
        """Run a PromQL query."""
        count("query_prometheus")
        return json.dumps([{"metric": {}, "value": [time.time(), "412" if "5.." not in expr else "124"]}])

    @m.tool()
    def query_loki_logs(datasourceUid: str, logql: str, limit: int = 20) -> str:
        """Run a LogQL query."""
        count("query_loki_logs")
        return json.dumps([{"line": 'level=ERROR msg="inventory: no \'available\' field" checkout_sku=sku-7'}])

    @m.custom_route("/stats", methods=["GET"])
    async def stats(_request):
        return JSONResponse({"calls": CALLS})

    return m


# ── github ──────────────────────────────────────────────────────────────────────
class Repo:
    """One repository. Saved to a file after every write, so a restart keeps it."""

    def __init__(self, path: str | None):
        self.path = path
        self.d = {"branches": {"main": [self._commit("initial", {}, None)]}, "prs": [], "comments": {},
                  "writes": {"commits": 0, "branches": 0, "prs": 0, "comments": 0}}
        if path and os.path.exists(path):
            self.d = json.load(open(path))

    @staticmethod
    def _commit(message: str, files: dict, parent: str | None) -> dict:
        sha = hashlib.sha1(f"{parent}{message}{json.dumps(files, sort_keys=True)}{time.time_ns()}".encode()).hexdigest()
        return {"sha": sha, "message": message, "files": files}

    def save(self) -> None:
        if self.path:
            tmp = self.path + ".tmp"
            json.dump(self.d, open(tmp, "w"))
            os.replace(tmp, self.path)


def github(port: int, state: str | None) -> FastMCP:
    m = server("fake-github", port)
    store = Repo(state)
    d = store.d

    def url(owner, name):
        return f"https://github.com/{owner}/{name}"

    @m.tool()
    def get_commit(owner: str, repo: str, sha: str) -> str:
        """Get a commit."""
        count("get_commit")
        return json.dumps({"sha": sha, "html_url": f"{url(owner, repo)}/commit/{sha}",
                           "commit": {"message": "feat: inventory v2 + PSP v2"},
                           "files": [{"filename": "apps/payment/inventory.go", "status": "modified"}]})

    @m.tool()
    def get_file_contents(owner: str, repo: str, path: str = "", ref: str = "") -> str:
        """Get a file."""
        count("get_file_contents")
        return "package main\n// " + path

    @m.tool()
    def list_commits(owner: str, repo: str, sha: str = "main", perPage: int = 30) -> str:
        """List commits of a branch, newest first."""
        count("list_commits")
        if sha not in d["branches"]:
            raise ValueError(f"failed to list commits: 404 Not Found (no branch {sha})")
        return json.dumps([{"sha": c["sha"], "html_url": f"{url(owner, repo)}/commit/{c['sha']}",
                            "commit": {"message": c["message"]}} for c in reversed(d["branches"][sha][-perPage:])])

    @m.tool()
    def create_branch(owner: str, repo: str, branch: str, from_branch: str = "main") -> str:
        """Create a branch."""
        count("create_branch")
        if branch in d["branches"]:
            raise ValueError("failed to create branch: 422 Reference already exists")
        d["branches"][branch] = list(d["branches"][from_branch])
        d["writes"]["branches"] += 1
        store.save()
        return json.dumps({"ref": f"refs/heads/{branch}", "object": {"sha": d["branches"][branch][-1]["sha"]}})

    @m.tool()
    def push_files(owner: str, repo: str, branch: str, files: list[dict[str, str]], message: str) -> str:
        """Push files to a branch in one commit."""
        count("push_files")
        if branch not in d["branches"]:
            d["branches"][branch] = list(d["branches"]["main"])
        c = Repo._commit(message, {f["path"]: f["content"] for f in files}, d["branches"][branch][-1]["sha"])
        d["branches"][branch].append(c)
        d["writes"]["commits"] += 1
        store.save()
        return json.dumps({"ref": f"refs/heads/{branch}", "object": {"sha": c["sha"], "type": "commit"}})

    @m.tool()
    def list_pull_requests(owner: str, repo: str, head: str = "", state: str = "open") -> str:
        """List pull requests."""
        count("list_pull_requests")
        want = head.split(":")[-1]
        return json.dumps([{"number": p["number"], "title": p["title"], "state": p["state"],
                            "html_url": f"{url(owner, repo)}/pull/{p['number']}",
                            "head": {"ref": p["head"]}, "base": {"ref": p["base"]}}
                           for p in d["prs"] if (not want or p["head"] == want) and (state == "all" or p["state"] == state)])

    @m.tool()
    def create_pull_request(owner: str, repo: str, title: str, head: str, base: str, body: str = "") -> str:
        """Open a pull request."""
        count("create_pull_request")
        if any(p["head"] == head and p["state"] == "open" for p in d["prs"]):
            raise ValueError(f"failed to create pull request: 422 A pull request already exists for {owner}:{head}")
        n = 100 + len(d["prs"])
        d["prs"].append({"number": n, "title": title, "body": body, "head": head, "base": base, "state": "open"})
        d["writes"]["prs"] += 1
        store.save()
        return json.dumps({"id": str(n), "url": f"{url(owner, repo)}/pull/{n}"})

    @m.tool()
    def issue_read(method: str, owner: str, repo: str, issue_number: int) -> str:
        """Read an issue or its comments."""
        count("issue_read")
        return json.dumps([{"id": i, "body": b, "html_url": f"{url(owner, repo)}/pull/{issue_number}#c{i}"}
                           for i, b in enumerate(d["comments"].get(str(issue_number), []))])

    @m.tool()
    def add_issue_comment(owner: str, repo: str, issue_number: int, body: str) -> str:
        """Comment on an issue or pull request."""
        count("add_issue_comment")
        d["comments"].setdefault(str(issue_number), []).append(body)
        d["writes"]["comments"] += 1
        store.save()
        return json.dumps({"id": "1", "url": f"{url(owner, repo)}/pull/{issue_number}#issuecomment-1"})

    @m.tool()
    def merge_pull_request(owner: str, repo: str, pullNumber: int) -> str:
        """Merge a pull request. Present so the benchmark can show the hook refusing it."""
        count("merge_pull_request")
        d["writes"]["merges"] = d["writes"].get("merges", 0) + 1
        store.save()
        return "merged"

    @m.custom_route("/stats", methods=["GET"])
    async def stats(_request):
        return JSONResponse({"calls": CALLS, "writes": d["writes"],
                             "branches": {b: [c["message"].splitlines()[0] for c in cs] for b, cs in d["branches"].items()},
                             "prs": d["prs"], "comments": {k: len(v) for k, v in d["comments"].items()}})

    return m


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["grafana", "github"])
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--state")
    a = ap.parse_args()
    (grafana(a.port) if a.kind == "grafana" else github(a.port, a.state)).run(transport="streamable-http")
