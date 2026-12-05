"""`ghm releases` and `ghm tags`.

A release points at a tag, but they are deleted separately: deleting a
release leaves its tag, and deleting a tag leaves its release behind as a
draft. These commands keep the two in step.
"""

from __future__ import annotations

from typing import Optional

import typer

from .common import (
    JsonOpt, OlderOpt, Plan, RepoOpt, YesOpt, cutoff, day, err, gh, human, repo_name, run_plan, scan, short, show,
)
from .versions import check_per, select

rel_app = typer.Typer(no_args_is_help=True, help="Releases (and their assets).")
tag_app = typer.Typer(no_args_is_help=True, help="Git tags.")

KeepOpt = typer.Option(0, "--keep", "-k", min=0, help="Always keep the N newest per repo.")
PerOpt = typer.Option(None, "--keep-latest-per", "-p",
                      help="Keep the highest version of each 'minor' (1.4.x) or 'major' (1.x) line.")
MatchOpt = typer.Option(None, "--match", "-m", help="Only names matching this glob, e.g. 'v0.*' or 'nightly-*'.")
AllOpt = typer.Option(False, "--all", help="No filter: target everything not kept.")


# --- data ------------------------------------------------------------------

def _release_rows(repo: str, with_tags: bool = True) -> list[dict]:
    """Releases of one repo, with `latest`, `tag_exists` and asset totals."""
    releases = gh().releases(repo)
    if not releases:
        return []
    latest = gh().latest_release_id(repo)
    tags = {t["name"] for t in gh().tags(repo)} if with_tags else None
    for r in releases:
        r["latest"] = r["id"] == latest
        r["date"] = r.get("published_at") or r.get("created_at")
        r["asset_count"] = len(r.get("assets", []))
        r["asset_size"] = sum(a.get("size", 0) for a in r.get("assets", []))
        r["tag_exists"] = None if tags is None else r["tag_name"] in tags
    return releases


def _tag_rows(repo: str) -> list[dict]:
    """Tags of one repo, each with the release that uses it, if any."""
    tags = gh().tags(repo)
    if not tags:
        return []
    releases = {r["tag_name"]: r for r in gh().releases(repo)}
    for t in tags:
        r = releases.get(t["name"])
        t["release"] = None if r is None else {"id": r["id"], "name": r.get("name"), "draft": r["draft"]}
    return tags


def kind(r: dict) -> str:
    return "latest" if r.get("latest") else "draft" if r["draft"] else "pre" if r["prerelease"] else ""


def release_label(r: dict) -> str:
    extra = [k for k in (kind(r),) if k]
    if r["asset_count"]:
        extra.append(f"{r['asset_count']} assets {human(r['asset_size'])}")
    return f"{repo_name(r['repo'])}  {r['tag_name']}  {day(r['date'])}  {' · '.join(extra)}".rstrip()


# --- releases --------------------------------------------------------------

def plan_releases(
    repo: str | None = None, keep: int = 0, keep_latest_per: str | None = None, match: str | None = None,
    older_than: str | None = None, drafts: bool = False, prereleases: bool = False,
    with_tags: bool = False, assets_only: bool = False, everything: bool = False,
) -> Plan:
    if not (keep or keep_latest_per or match or older_than or drafts or prereleases or everything):
        raise typer.BadParameter("give a filter (--keep, --keep-latest-per, --match, --older-than, "
                                 "--drafts, --prereleases) or --all")
    check_per(keep_latest_per)
    before = cutoff(older_than)
    rows = scan(gh().resolve_repos(repo, skip_archived=True), lambda r: _release_rows(r, with_tags), "releases")

    def wanted(r: dict) -> bool:
        if not (drafts or prereleases):
            return True
        return (drafts and r["draft"]) or (prereleases and r["prerelease"])

    doomed: list[dict] = []
    for name in sorted({r["repo"] for r in rows}):
        mine = [r for r in rows if r["repo"] == name]
        gone = select(mine, lambda r: r["tag_name"], lambda r: r["date"], keep=keep, per=keep_latest_per,
                      match=match, before=before, extra=wanted, protect=lambda r: r["latest"])
        kept_tags = {r["tag_name"] for r in mine if r not in gone}
        for r in gone:
            # only drop the tag if it exists and no kept release still uses it
            r["drop_tag"] = with_tags and bool(r["tag_exists"]) and r["tag_name"] not in kept_tags
        doomed.extend(gone)
    notes = ["The release marked Latest is always kept."] if rows else []

    if assets_only:
        assets = [{"repo": r["repo"], "tag": r["tag_name"], **a} for r in doomed for a in r.get("assets", [])]
        return Plan(
            "release assets", assets,
            lambda a: f"{repo_name(a['repo'])}  {a['tag']}  {short(a['name'], 50)}  {human(a['size'])}",
            lambda a: gh().delete_release_asset(a["repo"], a["id"]),
            size=lambda a: a["size"], notes=notes,
        )

    def delete(r: dict) -> None:
        gh().delete_release(r["repo"], r["id"])
        if r["drop_tag"]:
            gh().delete_tag(r["repo"], r["tag_name"])

    label = lambda r: release_label(r) + ("  [dim]+ tag[/]" if r["drop_tag"] else "")
    return Plan("releases" + (" (and their tags)" if with_tags else ""), doomed, label, delete,
                size=lambda r: r["asset_size"], notes=notes)


@rel_app.command("list")
def releases_list(repo: Optional[str] = RepoOpt, as_json: bool = JsonOpt) -> None:
    """List releases across your repos, newest first."""
    rows = scan(gh().resolve_repos(repo), _release_rows, "releases")
    rows.sort(key=lambda r: (r["repo"], r["date"] or ""), reverse=True)
    for r in rows:
        r["kind"] = kind(r)
        r["assets"] = f"{r['asset_count']} · {human(r['asset_size'])}" if r["asset_count"] else None
        r["tag"] = r["tag_name"] if r["tag_exists"] or r["draft"] else f"{r['tag_name']} [red](tag missing)[/]"
    missing = sum(1 for r in rows if not r["tag_exists"] and not r["draft"])
    show(
        rows,
        [("repo", "Repo", repo_name, "left"), ("tag", "Tag", None, "left"), ("name", "Name", lambda s: short(s, 40), "left"),
         ("kind", "Kind", None, "left"), ("assets", "Assets", None, "right"), ("date", "Published", day, "left")],
        as_json,
        caption=f"{len(rows)} releases in {len({r['repo'] for r in rows})} repos"
                + (f" · {missing} point at a deleted tag" if missing else "")
                + " · release assets don't count against your storage quota",
    )


@rel_app.command("prune")
def releases_prune(
    repo: Optional[str] = RepoOpt,
    keep: int = KeepOpt,
    keep_latest_per: Optional[str] = PerOpt,
    match: Optional[str] = MatchOpt,
    older_than: Optional[str] = OlderOpt,
    drafts: bool = typer.Option(False, "--drafts", help="Only draft releases."),
    prereleases: bool = typer.Option(False, "--prereleases", help="Only prereleases."),
    with_tags: bool = typer.Option(False, "--with-tags", help="Also delete each release's git tag."),
    assets_only: bool = typer.Option(False, "--assets-only", help="Keep the releases, delete their uploaded files."),
    everything: bool = AllOpt,
    yes: bool = YesOpt,
) -> None:
    """Delete old releases. The release marked Latest is always kept.

    Without --with-tags the git tags stay, so `ghm tags prune` can still see them.
    """
    if with_tags and assets_only:
        raise typer.BadParameter("--with-tags and --assets-only don't go together")
    run_plan(plan_releases(repo, keep, keep_latest_per, match, older_than, drafts, prereleases,
                           with_tags, assets_only, everything), yes)


# --- tags ------------------------------------------------------------------

def plan_tags(
    repo: str | None = None, keep: int = 0, keep_latest_per: str | None = None, match: str | None = None,
    older_than: str | None = None, with_releases: bool = False, everything: bool = False,
) -> Plan:
    if not (keep or keep_latest_per or match or older_than or everything):
        raise typer.BadParameter("give a filter (--keep, --keep-latest-per, --match, --older-than) or --all")
    check_per(keep_latest_per)
    before = cutoff(older_than)
    rows = scan(gh().resolve_repos(repo, skip_archived=True), _tag_rows, "tags")
    latest: dict[str, int | None] = {}
    doomed: list[dict] = []
    skipped = 0
    for name in sorted({t["repo"] for t in rows}):
        mine = [t for t in rows if t["repo"] == name]
        if with_releases and any(t["release"] for t in mine):
            latest[name] = gh().latest_release_id(name)

        def protect(t: dict) -> bool:
            if not t["release"]:
                return False
            return not with_releases or t["release"]["id"] == latest.get(t["repo"])

        gone = select(mine, lambda t: t["name"], lambda t: t["date"], keep=keep, per=keep_latest_per,
                      match=match, before=before)
        skipped += sum(1 for t in gone if protect(t))
        doomed.extend(t for t in gone if not protect(t))
    notes = []
    if skipped:
        notes.append(f"Skipping {skipped} tag(s) used by a release" +
                     (" marked Latest." if with_releases else "; add --with-releases to delete those releases too."))

    def delete(t: dict) -> None:
        if t["release"]:
            gh().delete_release(t["repo"], t["release"]["id"])
        gh().delete_tag(t["repo"], t["name"])

    def label(t: dict) -> str:
        return f"{repo_name(t['repo'])}  {t['name']}  {day(t['date'])}" + ("  [dim]+ release[/]" if t["release"] else "")

    return Plan("tags", doomed, label, delete, notes=notes)


@tag_app.command("list")
def tags_list(
    repo: Optional[str] = RepoOpt,
    orphans: bool = typer.Option(False, "--no-release", help="Only tags without a release."),
    as_json: bool = JsonOpt,
) -> None:
    """List tags across your repos, newest first."""
    rows = scan(gh().resolve_repos(repo), _tag_rows, "tags")
    if orphans:
        rows = [t for t in rows if not t["release"]]
    rows.sort(key=lambda t: (t["repo"], t["date"] or ""), reverse=True)
    for t in rows:
        r = t["release"]
        t["release_name"] = None if r is None else (r["name"] or "(unnamed)") + (" [dim](draft)[/]" if r["draft"] else "")
        t["commit"] = (t["sha"] or "")[:7] or None
    with_rel = sum(1 for t in rows if t["release"])
    show(
        rows,
        [("repo", "Repo", repo_name, "left"), ("name", "Tag", None, "left"), ("date", "Date", day, "left"),
         ("commit", "Commit", None, "left"), ("release_name", "Release", lambda s: short(s, 40), "left")],
        as_json,
        caption=f"{len(rows)} tags · {with_rel} with a release · {len(rows) - with_rel} without",
    )


@tag_app.command("prune")
def tags_prune(
    repo: Optional[str] = RepoOpt,
    keep: int = KeepOpt,
    keep_latest_per: Optional[str] = PerOpt,
    match: Optional[str] = MatchOpt,
    older_than: Optional[str] = OlderOpt,
    with_releases: bool = typer.Option(False, "--with-releases",
                                       help="Also delete tags that have a release, together with the release."),
    everything: bool = AllOpt,
    yes: bool = YesOpt,
) -> None:
    """Delete old git tags.

    Tags used by a release are skipped unless --with-releases; the tag of the
    release marked Latest is always kept. Protected tags (rulesets) are
    reported as failures.
    """
    if not yes:
        err.print("[dim]Note: deleting a tag also breaks links and downloads that use it.[/]")
    run_plan(plan_tags(repo, keep, keep_latest_per, match, older_than, with_releases, everything), yes)
