"""ghm: manage GitHub repos, releases, tags, branches, packages, Actions storage and usage.

Run `ghm` with no command to open the interactive console UI.
Every delete command is a dry run unless you pass --yes.
"""

from __future__ import annotations

import calendar
import fnmatch
import json
import sys
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Callable, Iterator, Optional

import httpx
import typer

from .api import GitHubError
from .branches import br_app, plan_branches
from .common import (  # noqa: F401  (tui imports some of these from here)
    Column, JsonOpt, OlderOpt, Plan, RepoOpt, TypeOpt, YesOpt, apply, bar, console, cutoff, day, err, execute,
    gh, human, preview, rel, repo_name, run_plan, scan, short, show, ts,
)
from .ghcr import Registry
from .releases import plan_releases, plan_tags, rel_app, tag_app
from .repos import repos_app

app = typer.Typer(help=__doc__, add_completion=True)
pkg_app = typer.Typer(no_args_is_help=True, help="GitHub Packages (ghcr, npm, maven, nuget, rubygems).")
art_app = typer.Typer(no_args_is_help=True, help="Actions artifacts.")
cache_app = typer.Typer(no_args_is_help=True, help="Actions caches.")
runs_app = typer.Typer(no_args_is_help=True, help="Actions workflow runs (and their logs).")
app.add_typer(pkg_app, name="packages")
app.add_typer(art_app, name="artifacts")
app.add_typer(cache_app, name="caches")
app.add_typer(runs_app, name="runs")
app.add_typer(repos_app, name="repos")
app.add_typer(rel_app, name="releases")
app.add_typer(tag_app, name="tags")
app.add_typer(br_app, name="branches")


def _print_version(value: bool) -> None:
    if value:
        from . import __version__

        print(f"ghm {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", "-V", callback=_print_version, is_eager=True,
                                 help="Show the version and exit."),
) -> None:
    """Run without a command to open the interactive console UI."""
    if ctx.invoked_subcommand is None:
        from .tui import run

        run()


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


def plan_package_versions(
    pkg: dict, keep: int = 0, untagged: bool = False, older_than: str | None = None, quiet: bool = False,
) -> Plan:
    """Old versions of one package. Platform manifests of tagged multi-arch
    images are protected, and the last version is never included."""
    if not (keep or untagged or older_than):
        raise typer.BadParameter("give at least one of --keep, --untagged, --older-than")
    before = cutoff(older_than)
    name, ptype = pkg["name"], pkg["package_type"]
    notes: list[str] = []
    with err.status(f"Inspecting versions of {name}…"):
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
                notes.append(f"{name}: protecting {len(doomed) - len(still)} platform manifest(s) of kept images.")
                doomed = still
        if doomed and len(doomed) == len(versions):
            notes.append(f"{name}: keeping the newest version: GitHub can't delete a package's last "
                         "version. Use `ghm packages delete` to remove the whole package.")
            doomed = doomed[1:]
        for v in doomed:
            v["_size"] = _safe_size(reg, v["name"])

    def label(v: dict) -> str:
        tags = ", ".join(_tags(v)) or ("untagged" if ptype == "container" else "")
        ver = v["name"][:19] + "…" if ptype == "container" else v["name"]
        prefix = f"{name}  " if quiet else ""
        return f"{prefix}{ver}  {tags}  {day(v['created_at'])}  {human(v['_size']) if v['_size'] else ''}".rstrip()

    if not quiet:
        kept = len(versions) - len(doomed)
        console.print(f"[bold]{name}[/]: {len(versions)} version{'s' if len(versions) != 1 else ''}, keeping {kept}.")
    return Plan("versions", doomed, label, lambda v: gh().delete_package_version(ptype, name, v["id"]),
                size=lambda v: v["_size"], notes=notes)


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
    run_plan(plan_package_versions(gh().find_package(name, package_type), keep, untagged, older_than), yes)


def plan_packages(
    match: str | None = None, package_type: str | None = None,
    keep: int = 0, untagged: bool = False, older_than: str | None = None,
) -> Plan:
    """Old versions across every package (optionally matching a glob), for `ghm clean`."""
    with err.status("Listing packages…"):
        pkgs = [p for p in gh().packages(package_type) if not match or fnmatch.fnmatch(p["name"], match)]
    plans = [plan_package_versions(p, keep, untagged, older_than, quiet=True) for p in pkgs]
    by_id = {id(v): pl for pl in plans for v in pl.items}
    return Plan(
        "package versions", [v for pl in plans for v in pl.items],
        lambda v: by_id[id(v)].label(v), lambda v: by_id[id(v)].delete(v),
        size=lambda v: v["_size"], notes=[n for pl in plans for n in pl.notes],
    )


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


def plan_artifacts(
    repo: str | None = None, older_than: str | None = None, name: str | None = None,
    keep: int = 0, everything: bool = False,
) -> Plan:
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
    return Plan("artifacts", doomed,
                lambda a: f"{repo_name(a['repo'])}  {short(a['name'])}  {human(a['size_in_bytes'])}  {day(a['created_at'])}",
                lambda a: gh().delete_artifact(a["repo"], a["id"]), size=lambda a: a["size_in_bytes"])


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
    run_plan(plan_artifacts(repo, older_than, name, keep, everything), yes)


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


def plan_caches(
    repo: str | None = None, older_than: str | None = None, key: str | None = None, everything: bool = False,
) -> Plan:
    if not (older_than or key or everything):
        raise typer.BadParameter("give a filter (--older-than, --key) or --all")
    before = cutoff(older_than)
    doomed = [
        c for c in _caches(repo)
        if (not key or fnmatch.fnmatch(c["key"], key)) and (not before or ts(c["last_accessed_at"]) < before)
    ]
    return Plan("caches", doomed,
                lambda c: f"{repo_name(c['repo'])}  {short(c['key'])}  {human(c['size_in_bytes'])}  last used {rel(c['last_accessed_at'])}",
                lambda c: gh().delete_cache(c["repo"], c["id"]), size=lambda c: c["size_in_bytes"])


@cache_app.command("prune")
def caches_prune(
    repo: Optional[str] = RepoOpt,
    older_than: Optional[str] = typer.Option(None, "--older-than", "-o", help="Not used for this long, e.g. 7d."),
    key: Optional[str] = typer.Option(None, "--key", help="Only caches whose key matches this glob."),
    everything: bool = typer.Option(False, "--all", help="No filter: target every cache."),
    yes: bool = YesOpt,
) -> None:
    """Delete Actions caches."""
    run_plan(plan_caches(repo, older_than, key, everything), yes)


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
    run_plan(plan_runs(repo, older_than, conclusion), yes)


def plan_runs(repo: str | None = None, older_than: str | None = None, conclusion: str | None = None) -> Plan:
    if not older_than:
        raise typer.BadParameter("runs need older_than")
    doomed = [
        r for r in _runs(repo, older_than, None)
        if r.get("status") == "completed" and (not conclusion or r.get("conclusion") == conclusion)
    ]
    return Plan("runs", doomed,
                lambda r: f"{repo_name(r['repo'])}  {r['name']} #{r['run_number']}  {r.get('conclusion')}  {day(r['created_at'])}",
                lambda r: gh().delete_run(r["repo"], r["id"]))


# --- top -------------------------------------------------------------------

@app.command()
def about(
    offline: bool = typer.Option(False, "--offline", help="Don't contact GitHub for the account details."),
    as_json: bool = JsonOpt,
) -> None:
    """Version, platform, libraries and the GitHub account in use."""
    from .about import about_info, about_lines

    info = about_info(with_account=not offline)
    if as_json:
        print(json.dumps(info, indent=2))
        return
    for line in about_lines(info):
        console.print(line, highlight=False)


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


# --- clean -----------------------------------------------------------------

POLICY_FILE = Path.home() / ".config" / "githubman" / "policy.toml"

EXAMPLE_POLICY = """\
# ghm clean policy. Each section is optional; remove the ones you don't want.
# The keys are the options of the matching `ghm <section> prune` command.
# `ghm clean` always shows the plan first; `ghm clean --yes` runs it.

[artifacts]
older_than = "7d"

[caches]
older_than = "14d"          # not used for 14 days

[runs]
older_than = "90d"
# conclusion = "failure"

[packages]
untagged = true             # untagged container versions ...
older_than = "30d"          # ... older than 30 days
# match = "my-image*"
# keep = 5

[releases]
keep = 3                    # the 3 newest per repo ...
keep_latest_per = "minor"   # ... and the newest of each 1.4.x line
older_than = "180d"
with_tags = true            # delete the tag along with the release
# drafts = true
# assets_only = true

[tags]
keep = 3
keep_latest_per = "minor"
older_than = "180d"         # tags with a release are skipped (see [releases])

[branches]
merged = true
inactive = "30d"
# match = "feature/*"
"""

# section -> (planner, {policy key: planner argument}); run in this order
SECTIONS: dict[str, tuple[Callable[..., Plan], dict[str, str]]] = {
    "artifacts": (plan_artifacts, {"older_than": "older_than", "name": "name", "keep": "keep", "all": "everything"}),
    "caches": (plan_caches, {"older_than": "older_than", "key": "key", "all": "everything"}),
    "runs": (plan_runs, {"older_than": "older_than", "conclusion": "conclusion"}),
    "packages": (plan_packages, {"match": "match", "type": "package_type", "keep": "keep",
                                 "untagged": "untagged", "older_than": "older_than"}),
    "releases": (plan_releases, {k: k for k in ("keep", "keep_latest_per", "match", "older_than", "drafts",
                                                "prereleases", "with_tags", "assets_only")} | {"all": "everything"}),
    "tags": (plan_tags, {k: k for k in ("keep", "keep_latest_per", "match", "older_than", "with_releases")}
             | {"all": "everything"}),
    "branches": (plan_branches, {"merged": "merged", "inactive": "inactive", "match": "match"}),
}


def load_policy(path: Path) -> dict[str, dict]:
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib
    try:
        policy = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"{path}: {e}")
    for section, opts in policy.items():
        if section not in SECTIONS:
            raise SystemExit(f"{path}: unknown section [{section}]. Known: {', '.join(SECTIONS)}.")
        if not isinstance(opts, dict):
            raise SystemExit(f"{path}: [{section}] must be a table.")
        if unknown := set(opts) - set(SECTIONS[section][1]):
            raise SystemExit(f"{path}: unknown key(s) in [{section}]: {', '.join(sorted(unknown))}. "
                             f"Known: {', '.join(SECTIONS[section][1])}.")
    return policy


@app.command()
def clean(
    policy_file: Path = typer.Option(POLICY_FILE, "--policy", help="Policy file to apply."),
    repo: Optional[str] = RepoOpt,
    only: Optional[list[str]] = typer.Option(None, "--only", help=f"Only these sections: {', '.join(SECTIONS)}."),
    init: bool = typer.Option(False, "--init", help="Write an example policy file and exit."),
    yes: bool = YesOpt,
) -> None:
    """Clean everything in one go, following a policy file.

    Shows the whole plan first; nothing changes without --yes. Repos are
    never archived or deleted by `clean`.
    """
    if init:
        if policy_file.exists():
            raise SystemExit(f"{policy_file} already exists; not overwriting.")
        policy_file.parent.mkdir(parents=True, exist_ok=True)
        policy_file.write_text(EXAMPLE_POLICY)
        console.print(f"Wrote an example policy to [bold]{policy_file}[/]. Edit it, then run [bold]ghm clean[/].")
        return
    if not policy_file.is_file():
        raise SystemExit(f"No policy file at {policy_file}. Create one with `ghm clean --init`.")
    policy = load_policy(policy_file)
    if only and (bad := set(only) - set(SECTIONS)):
        raise typer.BadParameter(f"unknown section(s): {', '.join(sorted(bad))}")

    plans: list[tuple[str, Plan]] = []
    for section, (planner, keys) in SECTIONS.items():
        if section not in policy or (only and section not in only):
            continue
        kwargs = {keys[k]: v for k, v in policy[section].items()}
        if section != "packages":
            kwargs["repo"] = repo
        try:
            plans.append((section, planner(**kwargs)))
        except typer.BadParameter as e:
            raise SystemExit(f"{policy_file}: [{section}]: {e}")
    if not plans:
        raise SystemExit("Nothing to do: the policy has none of the selected sections.")

    for section, plan in plans:
        console.rule(f"[bold]{section}")
        preview(plan)
    total_items = sum(len(p.items) for _, p in plans)
    total_size = sum(p.total() for _, p in plans)
    console.rule()
    summary = ", ".join(f"{len(p.items)} {s}" for s, p in plans if p.items) or "nothing"
    console.print(f"[bold]Plan:[/] {summary}" + (f" · frees about {human(total_size)}" if total_size else ""))
    if not total_items:
        return
    if not yes:
        console.print("\n[yellow]Dry run — nothing changed. Re-run with --yes to apply.[/]")
        return
    failed = 0
    for section, plan in plans:
        if plan.items:
            console.print(f"[bold]{section}[/]")
            failed += execute(plan)
    if failed:
        raise SystemExit(1)


def main() -> None:
    try:
        app()
    except GitHubError as e:
        err.print(f"[red]GitHub API error:[/] {e}")
        raise SystemExit(1)
