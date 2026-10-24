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
    def login(self) -> str:
        return self.get("/user")["login"]

    def repos(self) -> list[dict]:
        return list(self.paginate("/user/repos", affiliation="owner", sort="pushed"))

    def resolve_repos(self, repo: str | None) -> list[str]:
        """None -> all owned repos; "name" -> "login/name"; "o/n" as is."""
        if repo:
            return [repo if "/" in repo else f"{self.login}/{repo}"]
        return [r["full_name"] for r in self.repos()]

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


def _q(name: str) -> str:
    # package names may contain "/" (e.g. container "org/image")
    return quote(name, safe="")
