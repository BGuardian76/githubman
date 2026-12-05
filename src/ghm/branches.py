"""`ghm branches`: find and delete merged or inactive branches."""

from __future__ import annotations

import fnmatch
from typing import Optional

import typer

from .common import JsonOpt, OlderOpt, Plan, RepoOpt, YesOpt, cutoff, day, gh, older, repo_name, run_plan, scan, show

br_app = typer.Typer(no_args_is_help=True, help="Branches: merged or inactive ones.")

# Kept by `prune` even when merged, unless --match names them explicitly.
LONG_LIVED = ("main", "master", "develop", "development", "dev", "staging", "production", "prod", "gh-pages")


def _branch_rows(repo: str) -> list[dict]:
    """Branches of one repo with `default`, `merged` and `keep_reason`."""
    info = gh().get(f"/repos/{repo}")
    default = info.get("default_branch")
    if not default:
        return []
    rows = gh().branches(repo, default)
    for b in rows:
        b["default"] = b["name"] == default
        # merged: every commit is in the default branch, or its PR was merged at this exact commit
        b["merged"] = not b["default"] and (b["unique_commits"] == 0 or b["merged_pr"] is not None)
        b["keep_reason"] = ("default branch" if b["default"] else "protected" if b["protected"]
                            else f"open PR #{b['open_pr']}" if b["open_pr"] else None)
        b["archived"] = info.get("archived", False)
    return rows


def branch_label(b: dict) -> str:
    why = "merged" + (f" (PR #{b['merged_pr']})" if b["merged_pr"] else "") if b["merged"] else "not merged"
    return f"{repo_name(b['repo'])}  {b['name']}  last commit {day(b['date'])}  {why}"


def plan_branches(
    repo: str | None = None, merged: bool = False, inactive: str | None = None, match: str | None = None,
) -> Plan:
    if not (merged or inactive):
        raise typer.BadParameter("give --merged and/or --inactive")
    before = cutoff(inactive)
    rows = scan(gh().resolve_repos(repo, skip_archived=True), _branch_rows, "branches")
    doomed = [
        b for b in rows
        if not b["keep_reason"]
        and (not merged or b["merged"])
        and older(b["date"], before)
        and (fnmatch.fnmatch(b["name"], match) if match else b["name"] not in LONG_LIVED)
    ]
    notes = ["Never touched: default branches, protected branches, branches with an open PR. "
             f"Kept unless --match names them: {', '.join(LONG_LIVED)}."] if rows else []
    return Plan("branches", doomed, branch_label, lambda b: gh().delete_branch(b["repo"], b["name"]), notes=notes)


@br_app.command("list")
def branches_list(
    repo: Optional[str] = RepoOpt,
    merged: bool = typer.Option(False, "--merged", help="Only merged branches."),
    inactive: Optional[str] = typer.Option(None, "--inactive", "-i", help="Only branches with no commit for this long, e.g. 90d."),
    show_default: bool = typer.Option(False, "--default", help="Also show default branches."),
    as_json: bool = JsonOpt,
) -> None:
    """List branches across your repos."""
    before = cutoff(inactive)
    rows = [
        b for b in scan(gh().resolve_repos(repo), _branch_rows, "branches")
        if (show_default or not b["default"]) and (not merged or b["merged"]) and older(b["date"], before)
    ]
    rows.sort(key=lambda b: (b["repo"], b["date"] or ""))
    for b in rows:
        b["state"] = ("[green]merged[/]" if b["merged"] else
                      f"{b['unique_commits']} unique commit{'s' if b['unique_commits'] != 1 else ''}" if b["unique_commits"] is not None else "?")
        b["pr"] = f"#{b['open_pr']} open" if b["open_pr"] else f"#{b['merged_pr']} merged" if b["merged_pr"] else None
        b["note"] = b["keep_reason"] if b["keep_reason"] and not b["open_pr"] else None
    n_merged = sum(1 for b in rows if b["merged"] and not b["keep_reason"])
    show(
        rows,
        [("repo", "Repo", repo_name, "left"), ("name", "Branch", None, "left"), ("date", "Last commit", day, "left"),
         ("author", "Author", None, "left"), ("state", "State", None, "left"), ("pr", "PR", None, "left"),
         ("note", "Kept", None, "left")],
        as_json,
        caption=f"{len(rows)} branches · {n_merged} merged and deletable",
    )


@br_app.command("prune")
def branches_prune(
    repo: Optional[str] = RepoOpt,
    merged: bool = typer.Option(False, "--merged", help="Branches whose commits are all in the default branch."),
    inactive: Optional[str] = typer.Option(None, "--inactive", "-i", help="Branches with no commit for this long, e.g. 90d."),
    match: Optional[str] = typer.Option(None, "--match", "-m", help="Only branches matching this glob, e.g. 'feature/*'."),
    yes: bool = YesOpt,
) -> None:
    """Delete merged and/or inactive branches.

    Long-lived names (develop, staging, gh-pages, …) are kept unless --match
    names them. With both --merged and --inactive, a branch must be both. A branch just
    created from the default branch, with no commits yet, counts as merged:
    add --inactive 7d to leave those alone.
    """
    run_plan(plan_branches(repo, merged, inactive, match), yes)
