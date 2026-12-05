"""`ghm repos`: list, archive, change visibility, delete."""

from __future__ import annotations

import sys
from typing import Optional

import typer

from .common import (
    JsonOpt, Plan, YesOpt, console, cutoff, day, err, execute, gh, human, older, preview, run_plan, show,
)

repos_app = typer.Typer(no_args_is_help=True, help="Your repositories: list, archive, visibility, delete.")

NamesArg = typer.Argument(None, help="Repo names. Or leave out and use the filters.")
InactiveOpt = typer.Option(None, "--inactive", "-i", help="No push for this long, e.g. 1y.")
ForksOpt = typer.Option(False, "--unchanged-forks", help="Forks with no commits of your own.")
EmptyOpt = typer.Option(False, "--empty", help="Repos with no commits at all.")

DELETE_SCOPE_HINT = "Add the scope with: gh auth refresh -h github.com -s delete_repo"


def repo_rows(check_forks: bool = False) -> list[dict]:
    """Owned repos, flattened for tables. check_forks asks GitHub, per fork,
    whether it has commits its parent lacks (one request each)."""
    rows = []
    for n in gh().repo_details():
        parent = n.get("parent") or {}
        r = {
            "full": n["nameWithOwner"], "name": n["name"], "visibility": n["visibility"].lower(),
            "fork": n["isFork"], "parent": parent.get("nameWithOwner"), "archived": n["isArchived"],
            "empty": n["isEmpty"], "template": n["isTemplate"], "size": (n["diskUsage"] or 0) * 1024,
            "pushed": n["pushedAt"], "created": n["createdAt"], "stars": n["stargazerCount"],
            "issues": n["issues"]["totalCount"], "prs": n["pullRequests"]["totalCount"],
            "releases": n["releases"]["totalCount"], "tags": n["tags"]["totalCount"],
            "branches": n["branches"]["totalCount"], "default": (n.get("defaultBranchRef") or {}).get("name"),
            "description": n.get("description"), "fork_ahead": None,
        }
        if check_forks and r["fork"] and r["parent"] and r["default"]:
            pb = (parent.get("defaultBranchRef") or {}).get("name") or r["default"]
            r["fork_ahead"] = gh().fork_ahead(r["full"], r["default"], r["parent"], pb)
        rows.append(r)
    return rows


def flags(r: dict) -> str:
    out = []
    if r["archived"]:
        out.append("archived")
    if r["fork"]:
        out.append("fork" + (" (unchanged)" if r["fork_ahead"] == 0 else ""))
    if r["empty"]:
        out.append("empty")
    if r["template"]:
        out.append("template")
    return ", ".join(out)


def repo_label(r: dict) -> str:
    bits = [r["visibility"], human(r["size"]), f"pushed {day(r['pushed'])}"]
    if f := flags(r):
        bits.append(f)
    if r["stars"]:
        bits.append(f"★{r['stars']}")
    return f"{r['name']}  " + " · ".join(bits)


def pick(names: list[str] | None, inactive: str | None, unchanged_forks: bool, empty: bool) -> list[dict]:
    """Repos named, or matching every filter given. At least one is required."""
    if not (names or inactive or unchanged_forks or empty):
        raise typer.BadParameter("name the repos, or give a filter (--inactive, --unchanged-forks, --empty)")
    before = cutoff(inactive)
    with err.status("Listing repos…"):
        rows = repo_rows(check_forks=unchanged_forks)
    if names:
        wanted = {n.split("/", 1)[-1].lower() for n in names}
        unknown = wanted - {r["name"].lower() for r in rows}
        if unknown:
            raise typer.BadParameter(f"not your repo(s): {', '.join(sorted(unknown))}")
        rows = [r for r in rows if r["name"].lower() in wanted]
    return [
        r for r in rows
        if older(r["pushed"], before)
        and (not unchanged_forks or (r["fork"] and r["fork_ahead"] == 0))
        and (not empty or r["empty"])
    ]


COLS = [
    ("name", "Repo", None, "left"), ("visibility", "Visibility", None, "left"), ("flags", "", None, "left"),
    ("size", "Size", human, "right"), ("pushed", "Pushed", day, "left"), ("stars", "★", None, "right"),
    ("issues", "Issues", None, "right"), ("prs", "PRs", None, "right"), ("releases", "Releases", None, "right"),
    ("tags", "Tags", None, "right"), ("branches", "Branches", None, "right"),
]


@repos_app.command("list")
def repos_list(
    sort: str = typer.Option("pushed", "--sort", "-s", help="pushed, size, name or stars."),
    inactive: Optional[str] = InactiveOpt,
    forks: bool = typer.Option(False, "--forks", help="Only forks, and check which have no commits of your own."),
    empty: bool = EmptyOpt,
    archived: Optional[bool] = typer.Option(None, "--archived/--no-archived", help="Only archived / only active repos."),
    as_json: bool = JsonOpt,
) -> None:
    """List your repos with size, last push and counts."""
    before = cutoff(inactive)
    with err.status("Listing repos…"):
        rows = repo_rows(check_forks=forks)
    rows = [
        r for r in rows
        if older(r["pushed"], before) and (not forks or r["fork"]) and (not empty or r["empty"])
        and (archived is None or r["archived"] == archived)
    ]
    key = {"pushed": lambda r: r["pushed"] or "", "size": lambda r: r["size"],
           "name": lambda r: r["name"].lower(), "stars": lambda r: r["stars"]}
    rows.sort(key=key.get(sort, key["pushed"]), reverse=sort != "name")
    for r in rows:
        r["flags"] = flags(r) or None
    show(rows, COLS, as_json,
         caption=f"{len(rows)} repos · {human(sum(r['size'] for r in rows))} on disk"
                 f" · {sum(1 for r in rows if r['archived'])} archived")


def _change(names, inactive, unchanged_forks, empty, archived: bool, yes: bool) -> None:
    verb = "archive" if archived else "unarchive"
    rows = [r for r in pick(names, inactive, unchanged_forks, empty) if r["archived"] != archived]
    plan = Plan("repos", rows, repo_label, lambda r: gh().set_archived(r["full"], archived), verb=verb)
    run_plan(plan, yes)


@repos_app.command("archive")
def repos_archive(
    names: Optional[list[str]] = NamesArg, inactive: Optional[str] = InactiveOpt,
    unchanged_forks: bool = ForksOpt, empty: bool = EmptyOpt, yes: bool = YesOpt,
) -> None:
    """Archive repos: read-only, hidden from your active list, nothing deleted.

    Archived repos keep their releases, tags and branches, but ghm can no
    longer prune them. Undo with `ghm repos unarchive`.
    """
    _change(names, inactive, unchanged_forks, empty, True, yes)


@repos_app.command("unarchive")
def repos_unarchive(names: list[str] = typer.Argument(..., help="Repo names."), yes: bool = YesOpt) -> None:
    """Make archived repos writable again."""
    _change(names, None, False, False, False, yes)


@repos_app.command("visibility")
def repos_visibility(
    names: list[str] = typer.Argument(..., help="Repo names."),
    private: bool = typer.Option(None, "--private/--public", help="The new visibility."),
    yes: bool = YesOpt,
) -> None:
    """Make repos private or public."""
    if private is None:
        raise typer.BadParameter("give --private or --public")
    target = "private" if private else "public"
    rows = [r for r in pick(names, None, False, False) if r["visibility"] != target]
    plan = Plan(f"repos {target}", rows, repo_label, lambda r: gh().set_visibility(r["full"], target), verb="make")
    if not private and rows:
        err.print("[yellow]! Making a repo public shows all its code and history to everyone.[/]")
    run_plan(plan, yes)


@repos_app.command("delete")
def repos_delete(
    names: Optional[list[str]] = NamesArg, inactive: Optional[str] = InactiveOpt,
    unchanged_forks: bool = ForksOpt, empty: bool = EmptyOpt,
    confirm: Optional[str] = typer.Option(None, "--confirm", help="The confirmation text, for use without a terminal."),
    yes: bool = YesOpt,
) -> None:
    """Delete repos for good, with all their issues, releases and wiki.

    Needs the delete_repo token scope. With --yes you still have to type the
    repo name (or "delete N repos" for several) to confirm.
    """
    rows = pick(names, inactive, unchanged_forks, empty)
    plan = Plan("repos", rows, repo_label, lambda r: gh().delete_repo(r["full"]))
    if not yes or not rows:
        run_plan(plan, yes)
        return
    if gh().scopes is not None and "delete_repo" not in gh().scopes:
        raise SystemExit(f"Your token lacks the delete_repo scope. {DELETE_SCOPE_HINT}")
    preview(plan)
    phrase = rows[0]["name"] if len(rows) == 1 else f"delete {len(rows)} repos"
    console.print(f"\n[bold red]This can't be undone.[/] Type [bold]{phrase}[/] to confirm.")
    if confirm is None:
        if not sys.stdin.isatty():
            raise SystemExit(f'No terminal to confirm in; pass --confirm "{phrase}".')
        confirm = typer.prompt("Confirm", default="", show_default=False)
    if confirm.strip() != phrase:
        raise SystemExit("Confirmation didn't match. Nothing deleted.")
    if execute(plan):
        err.print(f"[dim]If it says 403/404: {DELETE_SCOPE_HINT}[/]")
