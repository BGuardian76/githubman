"""Helpers shared by every command: client, formatting, tables, dry-run/delete flow."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

import typer
from rich import box
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn
from rich.table import Table

from .api import PACKAGE_TYPES, GitHub, GitHubError

console = Console()
err = Console(stderr=True)

_client: GitHub | None = None


def gh() -> GitHub:
    global _client
    if _client is None:
        _client = GitHub()
    return _client


# --- shared options --------------------------------------------------------

RepoOpt = typer.Option(None, "--repo", "-r", help="Only this repo (name or owner/name). Default: all your repos.")
JsonOpt = typer.Option(False, "--json", help="Print raw JSON instead of a table.")
YesOpt = typer.Option(False, "--yes", "-y", help="Actually delete. Without it, only show what would go.")
OlderOpt = typer.Option(None, "--older-than", "-o", help="Age like 12h, 7d, 4w, 6m, 1y.")
TypeOpt = typer.Option(None, "--type", "-t", help=f"Package type: {', '.join(PACKAGE_TYPES)}.")


# --- formatting helpers ----------------------------------------------------

def human(n: float | None) -> str:
    if n is None:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def day(s: str | None) -> str:
    return s[:10] if s else "-"


def rel(s: str | None) -> str:
    t = ts(s)
    if not t:
        return "-"
    d = (t - datetime.now(timezone.utc)).days
    return f"in {d}d" if d >= 0 else f"{-d}d ago"


AGE_RE = re.compile(r"^(\d+)\s*([hdwmy])$")
AGE_UNITS = {"h": 1 / 24, "d": 1, "w": 7, "m": 30, "y": 365}


def cutoff(age: str | None) -> datetime | None:
    """'30d' -> the datetime 30 days ago."""
    if not age:
        return None
    m = AGE_RE.match(age.strip().lower())
    if not m:
        raise typer.BadParameter(f"{age!r}: use a number plus h, d, w, m or y (e.g. 30d)")
    return datetime.now(timezone.utc) - timedelta(days=int(m[1]) * AGE_UNITS[m[2]])


def older(s: str | None, before: datetime | None) -> bool:
    """True if there is no age filter, or the timestamp is older than it.
    Unknown dates never count as old."""
    if before is None:
        return True
    t = ts(s)
    return t is not None and t < before


def short(s: str, n: int = 60) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def repo_name(full: str) -> str:
    return full.split("/", 1)[1]


def bar(value: float, maximum: float, width: int = 12) -> str:
    filled = round(width * value / maximum) if maximum else 0
    return "█" * filled + "[dim]" + "░" * (width - filled) + "[/]"


Column = tuple[str, str, Optional[Callable[[Any], str]], str]  # key, header, fmt, justify


def show(rows: list[dict], cols: list[Column], as_json: bool, title: str | None = None, caption: str | None = None) -> None:
    if as_json:
        print(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        console.print("[dim]Nothing found.[/]")
        return
    t = Table(title=title, caption=caption, box=box.ROUNDED, header_style="bold", caption_justify="left")
    for _, header, _, justify in cols:
        t.add_column(header, justify=justify)  # type: ignore[arg-type]
    for r in rows:
        t.add_row(*[(fmt or str)(r.get(key)) if r.get(key) is not None else "-" for key, _, fmt, _ in cols])
    console.print(t)


def scan(repos: list[str], fn: Callable[[str], Iterable[dict]], what: str) -> list[dict]:
    """Run fn on each repo, tagging rows with the repo; skip repos that error."""
    rows: list[dict] = []
    with err.status(f"Scanning {what}…") as status:
        for i, repo in enumerate(repos, 1):
            status.update(f"Scanning {what}… {i}/{len(repos)} [dim]{repo}[/]")
            try:
                rows.extend({"repo": repo, **row} for row in fn(repo))
            except GitHubError as e:
                err.print(f"[yellow]! {repo}: {e}[/]")
    return rows


# --- dry run / delete ------------------------------------------------------

@dataclass
class Plan:
    """A list of things to delete, plus how to show and delete each one."""

    what: str
    items: list[dict]
    label: Callable[[dict], str]
    delete: Callable[[dict], None]
    size: Optional[Callable[[dict], Optional[int]]] = None
    notes: list[str] = field(default_factory=list)
    verb: str = "delete"

    def total(self) -> int:
        return sum((self.size(i) or 0) for i in self.items) if self.size else 0


def preview(plan: Plan) -> None:
    for n in plan.notes:
        err.print(f"[dim]{n}[/]")
    if not plan.items:
        console.print(f"[green]Nothing to {plan.verb}.[/]")
        return
    total = plan.total()
    freed = f" ({human(total)})" if total else ""
    console.print(f"[bold]Would {plan.verb} {len(plan.items)} {plan.what}{freed}:[/]")
    for i in plan.items:
        console.print(f"  [red]✗[/] {plan.label(i)}", highlight=False)


def execute(plan: Plan) -> int:
    """Run the plan; returns the number of failures. A 404 counts as done
    (something else, e.g. deleting a run, already removed it)."""
    if not plan.items:
        return 0
    failed = 0
    with Progress(TextColumn(plan.verb.capitalize()), BarColumn(), MofNCompleteColumn(), console=err) as p:
        task = p.add_task("", total=len(plan.items))
        for i in plan.items:
            try:
                plan.delete(i)
            except GitHubError as e:
                if e.status != 404:
                    failed += 1
                    err.print(f"[red]✗ {plan.label(i)}: {e}[/]", highlight=False)
            p.advance(task)
    total = plan.total()
    done = {"delete": "Deleted", "archive": "Archived", "unarchive": "Unarchived"}.get(plan.verb, "Changed")
    freed = f" ({human(total)})" if total and not failed else ""
    msg = f"[green]{done} {len(plan.items) - failed} {plan.what}{freed}.[/]"
    console.print(msg + (f" [red]{failed} failed.[/]" if failed else ""))
    return failed


def run_plan(plan: Plan, yes: bool) -> None:
    if not yes:
        preview(plan)
        if plan.items:
            console.print("\n[yellow]Dry run — nothing changed. Re-run with --yes to apply.[/]")
        return
    for n in plan.notes:
        err.print(f"[dim]{n}[/]")
    if not plan.items:
        console.print(f"[green]Nothing to {plan.verb}.[/]")
        return
    execute(plan)


def apply(
    items: list[dict],
    label: Callable[[dict], str],
    delete: Callable[[dict], None],
    yes: bool,
    what: str,
    size: Callable[[dict], int | None] | None = None,
) -> None:
    run_plan(Plan(what, items, label, delete, size), yes)
