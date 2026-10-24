"""ghm: manage GitHub packages, Actions artifacts, caches, runs and storage.

Run `ghm` with no command to open the interactive console UI.
Every delete command is a dry run unless you pass --yes.
"""

from __future__ import annotations

import calendar
import fnmatch
import json
import re
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any, Callable, Iterable, Iterator, Optional

import httpx
import typer
from rich import box
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn
from rich.table import Table

from .api import PACKAGE_TYPES, GitHub, GitHubError
from .ghcr import Registry

console = Console()
err = Console(stderr=True)

app = typer.Typer(help=__doc__, add_completion=True)
pkg_app = typer.Typer(no_args_is_help=True, help="GitHub Packages (ghcr, npm, maven, nuget, rubygems).")
art_app = typer.Typer(no_args_is_help=True, help="Actions artifacts.")
cache_app = typer.Typer(no_args_is_help=True, help="Actions caches.")
runs_app = typer.Typer(no_args_is_help=True, help="Actions workflow runs (and their logs).")
app.add_typer(pkg_app, name="packages")
app.add_typer(art_app, name="artifacts")
app.add_typer(cache_app, name="caches")
app.add_typer(runs_app, name="runs")

_client: GitHub | None = None


@app.callback(invoke_without_command=True)
def root(ctx: typer.Context) -> None:
    """Run without a command to open the interactive console UI."""
    if ctx.invoked_subcommand is None:
        from .tui import run

        run()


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


def apply(
    items: list[dict],
    label: Callable[[dict], str],
    delete: Callable[[dict], None],
    yes: bool,
    what: str,
    size: Callable[[dict], int | None] | None = None,
) -> None:
    if not items:
        console.print(f"[green]Nothing to delete.[/]")
        return
    total = sum((size(i) or 0) for i in items) if size else 0
    freed = f" ({human(total)})" if total else ""
    if not yes:
        console.print(f"[bold]Would delete {len(items)} {what}{freed}:[/]")
        for i in items:
            console.print(f"  [red]✗[/] {label(i)}")
        console.print("\n[yellow]Dry run — nothing deleted. Re-run with --yes to apply.[/]")
        return
    failed = 0
    with Progress(TextColumn("Deleting"), BarColumn(), MofNCompleteColumn(), console=err) as p:
        task = p.add_task("", total=len(items))
        for i in items:
            try:
                delete(i)
            except GitHubError as e:
                failed += 1
                err.print(f"[red]✗ {label(i)}: {e}[/]")
            p.advance(task)
    msg = f"[green]Deleted {len(items) - failed} {what}{freed if not failed else ''}.[/]"
    console.print(msg + (f" [red]{failed} failed.[/]" if failed else ""))


# --- usage -----------------------------------------------------------------

class UsageUnavailable(Exception):
    pass


def usage_report(by: str = "sku", year: int | None = None, month: int | None = None) -> dict:
    """Billing usage grouped by sku, repo or day, plus quota lines. Shared by CLI and TUI."""
    now = datetime.now(timezone.utc)
    year, month = year or now.year, month or now.month
    try:
        items = gh().billing_usage(year, month)
    except GitHubError as e:
        if e.status in (403, 404):
            raise UsageUnavailable(
                "Billing usage is unavailable for this token. A classic/gh token needs the "
                "`user` scope; a fine-grained one needs Account → Plan: Read."
            ) from e
        raise

    if (year, month) == (now.year, now.month):
        hours = (now - now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).total_seconds() / 3600
    else:
        hours = calendar.monthrange(year, month)[1] * 24

    plan = (gh().get("/user").get("plan") or {}).get("name")
    money = lambda v: f"${v:,.2f}"
    title = f"GitHub usage · {gh().login} · {calendar.month_name[month]} {year}"
    caption = (f"Plan: {plan} · " if plan else "") + f"total net {money(sum(i.get('netAmount', 0) for i in items))}"

    if by == "sku":
        grouped: dict[tuple, dict] = {}
        for it in items:
            k = (it["product"], it["sku"], it["unitType"])
            g = grouped.setdefault(k, {"product": k[0], "sku": k[1], "unit": k[2], "quantity": 0.0, "gross": 0.0, "net": 0.0})
            g["quantity"] += it.get("quantity", 0)
            g["gross"] += it.get("grossAmount", 0)
            g["net"] += it.get("netAmount", 0)
        rows = sorted(grouped.values(), key=lambda g: (g["product"], g["sku"]))
        for g in rows:
            g["used"] = _qty(g["quantity"], g["unit"])
            if g["unit"] == "GigabyteHours":
                g["avg_gb"] = g["quantity"] / hours if hours else 0
                g["used"] = f"{g['avg_gb']:.2f} GB avg [dim]({g['quantity']:,.0f} GB-h)[/]"
        cols: list[Column] = [
            ("product", "Product", None, "left"), ("sku", "SKU", None, "left"), ("used", "Used", None, "right"),
            ("gross", "Gross", money, "right"), ("net", "You pay", money, "right"),
        ]
    else:
        key_of = (lambda it: it.get("repositoryName") or "(account)") if by == "repo" else (lambda it: it["date"][:10])
        units = {it["sku"]: it["unitType"] for it in items}
        table: dict[str, dict] = {}
        storage_by_day: dict[tuple[str, str], float] = {}  # (row key, date) -> GB-h
        for it in items:
            k = key_of(it)
            row = table.setdefault(k, {by: k, "gross": 0.0, "net": 0.0})
            row[it["sku"]] = row.get(it["sku"], 0) + it.get("quantity", 0)
            row["gross"] += it.get("grossAmount", 0)
            row["net"] += it.get("netAmount", 0)
            if _is_storage(it):
                d = (k, it["date"][:10])
                storage_by_day[d] = storage_by_day.get(d, 0) + it.get("quantity", 0)
        for k, row in table.items():
            row["held_gb"] = max((v for (kk, _), v in storage_by_day.items() if kk == k), default=0) / 24 or None
        if by == "repo":
            rows = sorted(table.values(), key=lambda r: (-r["gross"], r[by]))
        else:
            rows = sorted(table.values(), key=lambda r: r[by])
        cols = [
            (by, "Repo" if by == "repo" else "Day", None, "left"),
            *[(sku, sku, lambda q, u=units[sku]: _qty(q, u), "right") for sku in sorted(units)],
            *([("held_gb", "Peak held" if by == "repo" else "Avg held", lambda g: f"{g:.2f} GB", "right")]
              if storage_by_day else []),
            ("gross", "Gross", money, "right"), ("net", "You pay", money, "right"),
        ]
    return {"rows": rows, "cols": cols, "title": title, "caption": caption,
            "quota": quota_lines(items, plan, year, month)}


@app.command()
def usage(
    year: int = typer.Option(None, help="Default: current year."),
    month: int = typer.Option(None, min=1, max=12, help="Default: current month."),
    by: str = typer.Option("sku", "--by", "-b", help="Group by sku, repo or day."),
    as_json: bool = JsonOpt,
) -> None:
    """Billing summary: Actions minutes, storage and cost for a month."""
    if by not in ("sku", "repo", "day"):
        raise typer.BadParameter("--by must be sku, repo or day")
    try:
        rep = usage_report(by, year, month)
    except UsageUnavailable as e:
        raise SystemExit(str(e))
    show(rep["rows"], rep["cols"], as_json, title=rep["title"], caption=rep["caption"])
    if not as_json:
        console.print()
        for line in rep["quota"]:
            console.print(line)


# Included every month on personal plans: (minutes, storage GB).
PLAN_QUOTAS = {"free": (2000, 0.5), "pro": (3000, 2.0)}
# Included minutes run out faster on these runners.
MINUTE_MULTIPLIERS = {"windows": 2, "macos": 10}


def _qty(q: float, unit: str) -> str:
    if unit == "Minutes":
        return f"{q:,.0f} min"
    if unit == "GigabyteHours":
        return f"{q:,.1f} GB-h"
    return f"{q:,.2f} {unit}"


def _is_storage(it: dict) -> bool:
    # Artifacts and packages share the storage quota; caches have their own.
    sku = it["sku"].lower()
    return it["unitType"] == "GigabyteHours" and "storage" in sku and "cache" not in sku


def quota_lines(items: list[dict], plan: str | None, year: int, month: int) -> list[str]:
    """Rich-markup lines comparing usage with the plan's included minutes and storage."""
    quota = PLAN_QUOTAS.get((plan or "").lower())
    if not quota:
        return [f"[dim]No known included quota for plan {plan!r}.[/]"]
    included_min, included_gb = quota
    minutes = sum(
        it.get("quantity", 0) * next((m for os_, m in MINUTE_MULTIPLIERS.items() if os_ in it["sku"].lower()), 1)
        for it in items if it["unitType"] == "Minutes"
    )
    gbh = sum(it.get("quantity", 0) for it in items if _is_storage(it))
    month_gbh = included_gb * calendar.monthrange(year, month)[1] * 24

    def line(label: str, used: str, frac: float, note: str) -> str:
        color = "red" if frac >= 1 else "yellow" if frac >= 0.8 else "green"
        return f"  {label:<8} {used:>26}  [{color}]{frac:>4.0%}[/] {bar(min(frac, 1), 1, 10)}  [dim]{note}[/]"

    reset = datetime(year + month // 12, month % 12 + 1, 1)
    return [
        f"[bold]Included in {plan} plan[/] [dim](resets {reset.day} {reset:%b %Y})[/]",
        line("Minutes", f"{minutes:,.0f} / {included_min:,} min", minutes / included_min, "Windows ×2, macOS ×10"),
        line("Storage", f"{gbh:,.1f} / {month_gbh:,.1f} GB-h", gbh / month_gbh,
             f"= {included_gb:g} GB held all month · artifacts + packages"),
    ]


# --- packages --------------------------------------------------------------

def _tags(v: dict) -> list[str]:
    return v.get("metadata", {}).get("container", {}).get("tags", [])


def _registry(pkg: dict) -> Registry | None:
    if pkg["package_type"] != "container":
        return None
    try:
        return Registry(gh().login, gh().token, pkg["name"])
    except httpx.HTTPError as e:
        err.print(f"[yellow]! registry unavailable for {pkg['name']}, no sizes: {e}[/]")
        return None


def _safe_size(reg: Registry | None, digest: str) -> int | None:
    if not reg:
        return None
    try:
        return reg.size(digest)
    except httpx.HTTPError:
        return None


@pkg_app.command("list")
def packages_list(
    package_type: Optional[str] = TypeOpt,
    sizes: bool = typer.Option(True, "--size/--no-size", help="Ask ghcr.io for container image sizes."),
    as_json: bool = JsonOpt,
) -> None:
    """List your packages."""
    with err.status("Listing packages…"):
        pkgs = gh().packages(package_type)
        rows = []
        for p in pkgs:
            row = {
                "name": p["name"], "type": p["package_type"], "visibility": p["visibility"],
                "versions": p.get("version_count"), "repo": (p.get("repository") or {}).get("name"),
                "updated": p.get("updated_at"), "size": None,
            }
            versions = gh().package_versions(p["package_type"], p["name"])
            row["versions"] = len(versions)
            if sizes and (reg := _registry(p)):
                blobs: dict[str, int] = {}
                for v in versions:
                    try:
                        blobs.update(reg.blobs(v["name"]))
                    except httpx.HTTPError:
                        pass
                row["size"] = sum(blobs.values())  # shared layers counted once
            rows.append(row)
    show(
        rows,
        [("name", "Package", None, "left"), ("type", "Type", None, "left"), ("visibility", "Visibility", None, "left"),
         ("versions", "Versions", None, "right"), ("size", "Size", human, "right"),
         ("repo", "Repo", None, "left"), ("updated", "Updated", day, "left")],
        as_json,
    )


@pkg_app.command("versions")
def packages_versions(
    name: str,
    package_type: Optional[str] = TypeOpt,
    sizes: bool = typer.Option(True, "--size/--no-size", help="Ask ghcr.io for container image sizes."),
    as_json: bool = JsonOpt,
) -> None:
    """List versions of a package, newest first."""
    pkg = gh().find_package(name, package_type)
    with err.status("Listing versions…"):
        versions = gh().package_versions(pkg["package_type"], name)
        reg = _registry(pkg) if sizes else None
        parent: dict[str, str] = {}
        if reg:
            for v in versions:
                try:
                    for kid in reg.children(v["name"]):
                        parent[kid] = ", ".join(_tags(v)) or v["name"][:19]
                except httpx.HTTPError:
                    pass
        rows = []
        for v in versions:
            tags = _tags(v)
            note = f"[dim]↳ part of {parent[v['name']]}[/]" if v["name"] in parent else ""
            rows.append({
                "id": v["id"], "version": v["name"], "tags": ", ".join(tags) if tags else None,
                "size": _safe_size(reg, v["name"]), "created": v["created_at"], "note": note or None,
            })
    is_container = pkg["package_type"] == "container"
    has_notes = any(r["note"] for r in rows)
    show(
        rows,
        [("id", "ID", None, "right"),
         ("version", "Digest" if is_container else "Version", (lambda s: s[:19] + "…") if is_container else None, "left"),
         *([("tags", "Tags", None, "left")] if is_container else []),
         ("size", "Size", human, "right"), ("created", "Created", day, "left"),
         *([("note", "", None, "left")] if has_notes else [])],
        as_json,
        title=f"{name} ({pkg['package_type']}, {pkg['visibility']})",
    )


@pkg_app.command("prune")
def packages_prune(
    name: str,
    package_type: Optional[str] = TypeOpt,
    keep: int = typer.Option(0, "--keep", "-k", min=0, help="Always keep the N newest versions."),
    untagged: bool = typer.Option(False, "--untagged", "-u", help="Only delete untagged container versions."),
    older_than: Optional[str] = OlderOpt,
    yes: bool = YesOpt,
) -> None:
    """Delete old package versions.

    Platform manifests of tagged multi-arch images are protected, and the
    last version is never deleted (use `packages delete` for that).
    """
    if not (keep or untagged or older_than):
        raise typer.BadParameter("give at least one of --keep, --untagged, --older-than")
    before = cutoff(older_than)
    pkg = gh().find_package(name, package_type)
    ptype = pkg["package_type"]
    with err.status("Inspecting versions…"):
        versions = sorted(gh().package_versions(ptype, name), key=lambda v: v["created_at"], reverse=True)
        reg = _registry(pkg)
        doomed = [
            v for v in versions[keep:]
            if (not untagged or not _tags(v)) and (not before or ts(v["created_at"]) < before)
        ]
        # Never orphan a kept multi-arch image: keep every child of a surviving index.
        if reg:
            while True:
                gone = {v["name"] for v in doomed}
                needed = set()
                for v in versions:
                    if v["name"] not in gone:
                        try:
                            needed.update(reg.children(v["name"]))
                        except httpx.HTTPError:
                            pass
                still = [v for v in doomed if v["name"] not in needed]
                if len(still) == len(doomed):
                    break
                err.print(f"[dim]Protecting {len(doomed) - len(still)} platform manifest(s) of kept images.[/]")
                doomed = still
        if doomed and len(doomed) == len(versions):
            err.print("[yellow]! Keeping the newest version: GitHub can't delete a package's last "
                      "version. Use `ghm packages delete` to remove the whole package.[/]")
            doomed = doomed[1:]
        for v in doomed:
            v["_size"] = _safe_size(reg, v["name"])

    def label(v: dict) -> str:
        tags = ", ".join(_tags(v)) or ("untagged" if ptype == "container" else "")
        ver = v["name"][:19] + "…" if ptype == "container" else v["name"]
        return f"{ver}  {tags}  {day(v['created_at'])}  {human(v['_size']) if v['_size'] else ''}".rstrip()

    kept = len(versions) - len(doomed)
    console.print(f"[bold]{name}[/]: {len(versions)} version{'s' if len(versions) != 1 else ''}, keeping {kept}.")
    apply(doomed, label, lambda v: gh().delete_package_version(ptype, name, v["id"]), yes,
          "versions", size=lambda v: v["_size"])


@pkg_app.command("delete")
def packages_delete(name: str, package_type: Optional[str] = TypeOpt, yes: bool = YesOpt) -> None:
    """Delete a whole package with all its versions."""
    pkg = gh().find_package(name, package_type)
    count = len(gh().package_versions(pkg["package_type"], name))
    label = lambda p: f"{p['name']} ({p['package_type']}, {p['visibility']}, {count} version{'s' if count != 1 else ''})"
    apply([pkg], label, lambda p: gh().delete_package(p["package_type"], p["name"]), yes, "package")


# --- artifacts -------------------------------------------------------------

ARTIFACT_COLS: list[Column] = [
    ("repo", "Repo", repo_name, "left"), ("name", "Artifact", None, "left"),
    ("size_in_bytes", "Size", human, "right"), ("created_at", "Created", day, "left"),
    ("expires_at", "Expires", rel, "right"),
]


def _artifacts(repo: str | None) -> list[dict]:
    return scan(gh().resolve_repos(repo), gh().artifacts, "artifacts")


@art_app.command("list")
def artifacts_list(
    repo: Optional[str] = RepoOpt,
    sort: str = typer.Option("size", "--sort", "-s", help="size, date or name."),
    as_json: bool = JsonOpt,
) -> None:
    """List Actions artifacts across your repos."""
    rows = [a for a in _artifacts(repo) if not a.get("expired")]
    key = {"size": lambda a: -a["size_in_bytes"], "date": lambda a: a["created_at"], "name": lambda a: a["name"]}
    rows.sort(key=key.get(sort, key["size"]))
    total = sum(a["size_in_bytes"] for a in rows)
    show(rows, ARTIFACT_COLS, as_json,
         caption=f"Total: {len(rows)} artifacts · {human(total)} across {len({a['repo'] for a in rows})} repos")


@art_app.command("prune")
def artifacts_prune(
    repo: Optional[str] = RepoOpt,
    older_than: Optional[str] = OlderOpt,
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Only artifacts matching this glob, e.g. 'build-*'."),
    keep: int = typer.Option(0, "--keep", "-k", min=0, help="Keep the N newest artifacts of each name per repo."),
    everything: bool = typer.Option(False, "--all", help="No filter: target every artifact."),
    yes: bool = YesOpt,
) -> None:
    """Delete Actions artifacts."""
    if not (older_than or name or keep or everything):
        raise typer.BadParameter("give a filter (--older-than, --name, --keep) or --all")
    before = cutoff(older_than)
    arts = sorted(_artifacts(repo), key=lambda a: a["created_at"], reverse=True)
    seen: dict[tuple, int] = {}
    doomed = []
    for a in arts:
        if name and not fnmatch.fnmatch(a["name"], name):
            continue
        k = (a["repo"], a["name"])
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= keep:
            continue
        if before and ts(a["created_at"]) >= before:
            continue
        doomed.append(a)
    apply(doomed, lambda a: f"{repo_name(a['repo'])}  {short(a['name'])}  {human(a['size_in_bytes'])}  {day(a['created_at'])}",
          lambda a: gh().delete_artifact(a["repo"], a["id"]), yes, "artifacts", size=lambda a: a["size_in_bytes"])


# --- caches ----------------------------------------------------------------

def _caches(repo: str | None) -> list[dict]:
    return scan(gh().resolve_repos(repo), gh().caches, "caches")


@cache_app.command("list")
def caches_list(repo: Optional[str] = RepoOpt, as_json: bool = JsonOpt) -> None:
    """List Actions caches across your repos, biggest first."""
    rows = sorted(_caches(repo), key=lambda c: -c["size_in_bytes"])
    show(
        rows,
        [("repo", "Repo", repo_name, "left"), ("key", "Key", None, "left"),
         ("ref", "Ref", None, "left"), ("size_in_bytes", "Size", human, "right"),
         ("last_accessed_at", "Last used", rel, "right")],
        as_json,
        caption=f"Total: {len(rows)} caches · {human(sum(c['size_in_bytes'] for c in rows))}",
    )


@cache_app.command("prune")
def caches_prune(
    repo: Optional[str] = RepoOpt,
    older_than: Optional[str] = typer.Option(None, "--older-than", "-o", help="Not used for this long, e.g. 7d."),
    key: Optional[str] = typer.Option(None, "--key", help="Only caches whose key matches this glob."),
    everything: bool = typer.Option(False, "--all", help="No filter: target every cache."),
    yes: bool = YesOpt,
) -> None:
    """Delete Actions caches."""
    if not (older_than or key or everything):
        raise typer.BadParameter("give a filter (--older-than, --key) or --all")
    before = cutoff(older_than)
    doomed = [
        c for c in _caches(repo)
        if (not key or fnmatch.fnmatch(c["key"], key)) and (not before or ts(c["last_accessed_at"]) < before)
    ]
    apply(doomed, lambda c: f"{repo_name(c['repo'])}  {short(c['key'])}  {human(c['size_in_bytes'])}  last used {rel(c['last_accessed_at'])}",
          lambda c: gh().delete_cache(c["repo"], c["id"]), yes, "caches", size=lambda c: c["size_in_bytes"])


# --- runs ------------------------------------------------------------------

RUN_COLS: list[Column] = [
    ("repo", "Repo", repo_name, "left"), ("name", "Workflow", None, "left"),
    ("run_number", "#", None, "right"), ("head_branch", "Branch", None, "left"),
    ("conclusion", "Result", None, "left"), ("created_at", "Created", day, "left"),
]


def _runs(repo: str | None, older_than: str | None, limit: int | None) -> list[dict]:
    before = cutoff(older_than)
    created = f"<{before:%Y-%m-%dT%H:%M:%SZ}" if before else None
    fn: Callable[[str], Iterator[dict]] = lambda r: islice(gh().runs(r, created), limit)
    return scan(gh().resolve_repos(repo), fn, "workflow runs")


@runs_app.command("list")
def runs_list(
    repo: Optional[str] = RepoOpt,
    older_than: Optional[str] = OlderOpt,
    limit: int = typer.Option(20, "--limit", "-l", help="Max runs per repo."),
    as_json: bool = JsonOpt,
) -> None:
    """List workflow runs, newest first."""
    rows = sorted(_runs(repo, older_than, limit), key=lambda r: r["created_at"], reverse=True)
    show(rows, RUN_COLS, as_json, caption=f"{len(rows)} runs (max {limit} per repo)")


@runs_app.command("prune")
def runs_prune(
    repo: Optional[str] = RepoOpt,
    older_than: str = typer.Option(..., "--older-than", "-o", help="Age like 30d, 6m."),
    conclusion: Optional[str] = typer.Option(None, "--conclusion", "-c", help="Only runs with this result: failure, cancelled, success, skipped…"),
    yes: bool = YesOpt,
) -> None:
    """Delete old workflow runs together with their logs and artifacts."""
    doomed = [
        r for r in _runs(repo, older_than, None)
        if r.get("status") == "completed" and (not conclusion or r.get("conclusion") == conclusion)
    ]
    apply(doomed, lambda r: f"{repo_name(r['repo'])}  {r['name']} #{r['run_number']}  {r.get('conclusion')}  {day(r['created_at'])}",
          lambda r: gh().delete_run(r["repo"], r["id"]), yes, "runs")


# --- top -------------------------------------------------------------------

@app.command()
def top(as_json: bool = JsonOpt) -> None:
    """Biggest storage users: artifacts and caches per repo, plus container images."""
    rows: dict[str, dict] = {}

    def per_repo(repo: str) -> list[dict]:
        arts = sum(a["size_in_bytes"] for a in gh().artifacts(repo) if not a.get("expired"))
        caches = gh().cache_usage(repo)
        return [{"artifacts": arts, "caches": caches}] if arts or caches else []

    for r in scan(gh().resolve_repos(None), per_repo, "storage"):
        rows[r["repo"]] = {"name": r["repo"].split("/", 1)[1], "kind": "repo", **r}

    with err.status("Sizing container images…"):
        for p in gh().packages("container"):
            if not (reg := _registry(p)):
                continue
            blobs: dict[str, int] = {}
            for v in gh().package_versions("container", p["name"]):
                try:
                    blobs.update(reg.blobs(v["name"]))
                except httpx.HTTPError:
                    pass
            rows[f"pkg:{p['name']}"] = {"name": p["name"], "kind": "package", "package": sum(blobs.values())}

    items = sorted(rows.values(), key=lambda r: -(r.get("artifacts", 0) + r.get("caches", 0) + r.get("package", 0)))
    for r in items:
        r["total"] = r.get("artifacts", 0) + r.get("caches", 0) + r.get("package", 0)
    if as_json:
        print(json.dumps(items, indent=2))
        return
    if not items:
        console.print("[dim]No stored artifacts, caches or images.[/]")
        return
    biggest = items[0]["total"]
    for i, r in enumerate(items, 1):
        parts = [f"{k} {human(r[k])}" for k in ("artifacts", "caches", "package") if r.get(k)]
        console.print(f"{i:>2}. {r['name']:<28} {human(r['total']):>9}  {bar(r['total'], biggest)}  [dim]{' · '.join(parts)}[/]")
    console.print(f"\n[bold]Total:[/] {human(sum(r['total'] for r in items))}")


def main() -> None:
    try:
        app()
    except GitHubError as e:
        err.print(f"[red]GitHub API error:[/] {e}")
        raise SystemExit(1)
