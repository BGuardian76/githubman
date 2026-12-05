"""Thin GitHub REST client: token discovery, pagination, error handling."""

from __future__ import annotations

import os
import subprocess
from functools import cached_property
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import httpx

API = "https://api.github.com"
TOKEN_FILE = Path.home() / ".config" / "githubman" / "token"
PACKAGE_TYPES = ("container", "npm", "maven", "nuget", "rubygems")


class GitHubError(Exception):
    def __init__(self, status: int, message: str, url: str):
        super().__init__(f"HTTP {status} on {url}: {message}")
        self.status = status


def token_source() -> str:
    """Where find_token() gets the token from, for display."""
    if os.environ.get("GHM_TOKEN"):
        return "GHM_TOKEN environment variable"
    if TOKEN_FILE.is_file():
        return str(TOKEN_FILE).replace(str(Path.home()), "~", 1)
    return "gh auth token (GitHub CLI login)"


def find_token() -> str:
    """GHM_TOKEN env > ~/.config/githubman/token > `gh auth token`."""
    if tok := os.environ.get("GHM_TOKEN"):
        return tok.strip()
    if TOKEN_FILE.is_file():
        return TOKEN_FILE.read_text().strip()
    try:
        out = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=True
        )
        return out.stdout.strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        raise SystemExit(
            "No GitHub token found. Set GHM_TOKEN, write one to "
            f"{TOKEN_FILE}, or log in with `gh auth login`."
        )


class GitHub:
    def __init__(self, token: str | None = None):
        self.token = token or find_token()
        self.http = httpx.Client(
            base_url=API,
            timeout=30,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "githubman",
            },
        )

    def _check(self, r: httpx.Response) -> httpx.Response:
        if r.is_error:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            raise GitHubError(r.status_code, msg, str(r.url))
        return r

    def get(self, path: str, **params: Any) -> Any:
        return self._check(self.http.get(path, params=params)).json()

    def delete(self, path: str) -> None:
        self._check(self.http.delete(path))

    def patch(self, path: str, body: dict) -> Any:
        return self._check(self.http.patch(path, json=body)).json()

    def graphql(self, query: str, **variables: Any) -> dict:
        r = self._check(self.http.post("/graphql", json={"query": query, "variables": variables}))
        data = r.json()
        if data.get("errors"):
            raise GitHubError(r.status_code, "; ".join(e.get("message", "?") for e in data["errors"]), "graphql")
        return data["data"]

    def graphql_nodes(self, query: str, path: tuple[str, ...], **variables: Any) -> Iterator[dict]:
        """Page through a connection. The query takes $cursor and asks for
        pageInfo{hasNextPage endCursor} and nodes at `path`."""
        cursor = None
        while True:
            conn: Any = self.graphql(query, cursor=cursor, **variables)
            for key in path:
                if conn is None:
                    return
                conn = conn[key]
            if conn is None:
                return
            yield from conn["nodes"]
            if not conn["pageInfo"]["hasNextPage"]:
                return
            cursor = conn["pageInfo"]["endCursor"]

    def paginate(self, path: str, key: str | None = None, **params: Any) -> Iterator[dict]:
        """Follow Link headers. `key` picks the list out of wrapped responses
        like {"total_count": n, "artifacts": [...]}."""
        params.setdefault("per_page", 100)
        url: str | None = path
        while url:
            r = self._check(self.http.get(url, params=params))
            data = r.json()
            yield from (data[key] if key else data)
            url = r.links.get("next", {}).get("url")
            params = {}  # the next URL already carries the query string

    # --- account -------------------------------------------------------

    @cached_property
    def _me(self) -> httpx.Response:
        return self._check(self.http.get("/user"))

    @cached_property
    def login(self) -> str:
        return self._me.json()["login"]

    @property
    def owner(self) -> str:
        """Whose repos the repo/release/tag/branch commands work on. Always
        your own account for now; the single place to change for orgs."""
        return self.login

    @cached_property
    def scopes(self) -> set[str] | None:
        """OAuth scopes of a classic/gh token; None for fine-grained tokens,
        which don't report them."""
        header = self._me.headers.get("x-oauth-scopes")
        return None if header is None else {s.strip() for s in header.split(",") if s.strip()}

    def repos(self) -> list[dict]:
        return list(self.paginate("/user/repos", affiliation="owner", sort="pushed"))

    def full(self, repo: str) -> str:
        return repo if "/" in repo else f"{self.owner}/{repo}"

    def resolve_repos(self, repo: str | None, skip_archived: bool = False) -> list[str]:
        """None -> all owned repos; "name" -> "owner/name"; "o/n" as is.
        skip_archived drops read-only repos when listing them all."""
        if repo:
            return [self.full(repo)]
        return [r["full_name"] for r in self.repos() if not (skip_archived and r.get("archived"))]

    def billing_usage(self, year: int, month: int) -> list[dict]:
        data = self.get(
            f"/users/{self.login}/settings/billing/usage", year=year, month=month
        )
        return data.get("usageItems", [])

    # --- packages ------------------------------------------------------

    def packages(self, package_type: str | None = None) -> list[dict]:
        types = [package_type] if package_type else PACKAGE_TYPES
        out: list[dict] = []
        for t in types:
            out.extend(self.paginate("/user/packages", package_type=t))
        return out

    def find_package(self, name: str, package_type: str | None) -> dict:
        matches = [p for p in self.packages(package_type) if p["name"] == name]
        if not matches:
            raise SystemExit(f"Package {name!r} not found.")
        if len(matches) > 1:
            types = ", ".join(p["package_type"] for p in matches)
            raise SystemExit(f"{name!r} exists as several types ({types}); pass --type.")
        return matches[0]

    def package_versions(self, ptype: str, name: str) -> list[dict]:
        return list(self.paginate(f"/user/packages/{ptype}/{_q(name)}/versions"))

    def delete_package_version(self, ptype: str, name: str, version_id: int) -> None:
        self.delete(f"/user/packages/{ptype}/{_q(name)}/versions/{version_id}")

    def delete_package(self, ptype: str, name: str) -> None:
        self.delete(f"/user/packages/{ptype}/{_q(name)}")

    # --- actions -------------------------------------------------------

    def artifacts(self, repo: str) -> list[dict]:
        return list(self.paginate(f"/repos/{repo}/actions/artifacts", key="artifacts"))

    def delete_artifact(self, repo: str, artifact_id: int) -> None:
        self.delete(f"/repos/{repo}/actions/artifacts/{artifact_id}")

    def caches(self, repo: str) -> list[dict]:
        return list(self.paginate(f"/repos/{repo}/actions/caches", key="actions_caches"))

    def delete_cache(self, repo: str, cache_id: int) -> None:
        self.delete(f"/repos/{repo}/actions/caches/{cache_id}")

    def runs(self, repo: str, created: str | None = None) -> Iterator[dict]:
        """Newest first. Lazy, since busy repos can have thousands of runs."""
        params = {"created": created} if created else {}
        return self.paginate(f"/repos/{repo}/actions/runs", key="workflow_runs", **params)

    def cache_usage(self, repo: str) -> int:
        return self.get(f"/repos/{repo}/actions/cache/usage").get(
            "active_caches_size_in_bytes", 0
        )

    def delete_run(self, repo: str, run_id: int) -> None:
        self.delete(f"/repos/{repo}/actions/runs/{run_id}")

    # --- repos ---------------------------------------------------------

    def repo_details(self) -> list[dict]:
        """Owned repos with the counts the repo commands need, newest push first."""
        return list(self.graphql_nodes(REPOS_QUERY, ("repositoryOwner", "repositories"), owner=self.owner))

    def fork_ahead(self, full: str, branch: str, parent: str, parent_branch: str) -> int | None:
        """Commits the fork has that its parent lacks, or None if unknown."""
        owner, name = full.split("/", 1)
        try:
            data = self.get(f"/repos/{parent}/compare/{_q(parent_branch)}...{owner}:{name}:{_q(branch)}")
        except GitHubError:
            return None
        return data.get("ahead_by")

    def set_archived(self, repo: str, archived: bool) -> None:
        self.patch(f"/repos/{repo}", {"archived": archived})

    def set_visibility(self, repo: str, visibility: str) -> None:
        self.patch(f"/repos/{repo}", {"visibility": visibility})

    def delete_repo(self, repo: str) -> None:
        self.delete(f"/repos/{repo}")

    # --- releases, tags, branches ---------------------------------------

    def releases(self, repo: str) -> list[dict]:
        return list(self.paginate(f"/repos/{repo}/releases"))

    def latest_release_id(self, repo: str) -> int | None:
        try:
            return self.get(f"/repos/{repo}/releases/latest")["id"]
        except GitHubError as e:
            if e.status == 404:
                return None
            raise

    def delete_release(self, repo: str, release_id: int) -> None:
        self.delete(f"/repos/{repo}/releases/{release_id}")

    def delete_release_asset(self, repo: str, asset_id: int) -> None:
        self.delete(f"/repos/{repo}/releases/assets/{asset_id}")

    def tags(self, repo: str) -> list[dict]:
        """Tags with a date: the tagger date of annotated tags, else the commit date."""
        owner, name = repo.split("/", 1)
        out = []
        for n in self.graphql_nodes(TAGS_QUERY, ("repository", "refs"), owner=owner, name=name):
            t = n["target"] or {}
            if t.get("__typename") == "Tag":
                date = (t.get("tagger") or {}).get("date") or (t.get("target") or {}).get("committedDate")
                sha = (t.get("target") or {}).get("oid") or t.get("oid")
            else:
                date, sha = t.get("committedDate"), t.get("oid")
            out.append({"name": n["name"], "date": date, "sha": sha})
        return out

    def delete_tag(self, repo: str, tag: str) -> None:
        self.delete(f"/repos/{repo}/git/refs/tags/{quote(tag, safe='/')}")

    def branches(self, repo: str, default: str) -> list[dict]:
        """Branches with last commit date, merge state against `default`,
        protection and open/merged PRs."""
        owner, name = repo.split("/", 1)
        out = []
        for n in self.graphql_nodes(BRANCHES_QUERY, ("repository", "refs"), owner=owner, name=name, default=default):
            t = n["target"] or {}
            prs = n["associatedPullRequests"]["nodes"]
            cmp = n.get("compare")
            out.append({
                "name": n["name"], "sha": t.get("oid"), "date": t.get("committedDate"),
                "author": (t.get("author") or {}).get("name"),
                "protected": n["branchProtectionRule"] is not None,
                # compare: base = this branch, head = default; behindBy = commits only here
                "unique_commits": cmp["behindBy"] if cmp else None,
                "open_pr": next((p["number"] for p in prs if p["state"] == "OPEN"), None),
                "merged_pr": next((p["number"] for p in prs
                                   if p["state"] == "MERGED" and p["headRefOid"] == t.get("oid")), None),
            })
        return out

    def delete_branch(self, repo: str, branch: str) -> None:
        self.delete(f"/repos/{repo}/git/refs/heads/{quote(branch, safe='/')}")


REPOS_QUERY = """
query($owner: String!, $cursor: String) {
  repositoryOwner(login: $owner) {
    repositories(first: 50, after: $cursor, ownerAffiliations: OWNER,
                 orderBy: {field: PUSHED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        nameWithOwner name visibility isFork isArchived isEmpty isTemplate
        diskUsage pushedAt createdAt stargazerCount description
        parent { nameWithOwner defaultBranchRef { name } }
        defaultBranchRef { name }
        issues(states: OPEN) { totalCount }
        pullRequests(states: OPEN) { totalCount }
        releases { totalCount }
        tags: refs(refPrefix: "refs/tags/") { totalCount }
        branches: refs(refPrefix: "refs/heads/") { totalCount }
      }
    }
  }
}"""

TAGS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/tags/", first: 100, after: $cursor,
         orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        target {
          __typename oid
          ... on Commit { committedDate }
          ... on Tag { tagger { date } target { oid ... on Commit { committedDate } } }
        }
      }
    }
  }
}"""

BRANCHES_QUERY = """
query($owner: String!, $name: String!, $default: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/heads/", first: 50, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        target { ... on Commit { oid committedDate author { name } } }
        branchProtectionRule { pattern }
        compare(headRef: $default) { behindBy }
        associatedPullRequests(first: 5, states: [OPEN, MERGED],
                               orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes { number state headRefOid }
        }
      }
    }
  }
}"""


def _q(name: str) -> str:
    # package names may contain "/" (e.g. container "org/image")
    return quote(name, safe="")
