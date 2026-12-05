"""Full-screen console UI, opened by running `ghm` with no command.

Tabs: Usage, Packages, Artifacts, Caches, Runs, Repos, Releases, Tags,
Branches. Lists load in background threads (the last four the first time
you open them); deleting always goes through a confirmation dialog.
Enter on a repo opens RepoScreen: the per-repo tabs limited to that repo.
"""

from __future__ import annotations

import calendar
from itertools import islice
from datetime import datetime, timezone
from typing import Callable, Iterable

import httpx
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static, TabbedContent, TabPane

from . import branches as br
from . import releases as rl
from . import repos as rp
from .api import GitHubError
from .cli import UsageUnavailable, _tags, usage_report
from .common import day, gh, human, rel, repo_name, short
from .ghcr import Registry

MARK = "●"


class Confirm(ModalScreen[bool]):
    """Yes/no dialog listing what is about to be deleted."""

    BINDINGS = [Binding("y", "answer(True)", "Delete"), Binding("n,escape", "answer(False)", "Cancel")]
    DEFAULT_CSS = """
    Confirm { align: center middle; }
    #dialog { width: 90; max-width: 95%; height: auto; max-height: 85%; padding: 1 2;
              border: thick $error; background: $surface; }
    #dialog Label { width: 100%; margin-bottom: 1; }
    #buttons { height: auto; align-horizontal: right; }
    #buttons Button { margin-left: 2; }
    """

    def __init__(self, title: str, lines: list[str], action: str = "Delete"):
        super().__init__()
        self.heading = title
        self.lines = lines
        self.action = action

    def compose(self) -> ComposeResult:
        preview = self.lines[:12] + ([f"… and {len(self.lines) - 12} more"] if len(self.lines) > 12 else [])
        with Vertical(id="dialog"):
            yield Label(Text(self.heading, style="bold"))
            yield Label(Text("\n".join(preview)))  # plain Text: names may contain [brackets]
            with Horizontal(id="buttons"):
                yield Button(f"{self.action} (y)", variant="error", id="yes")
                yield Button("Cancel (n)", id="no")

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


class AboutDialog(ModalScreen[None]):
    """Version, libraries and account. Any of esc, enter, q, ? closes it."""

    BINDINGS = [Binding("escape,enter,q,question_mark,i", "close", "Close")]
    DEFAULT_CSS = """
    AboutDialog { align: center middle; }
    #about { width: 72; max-width: 95%; height: auto; max-height: 90%; padding: 1 3;
             border: thick $accent; background: $surface; }
    #about-body { width: 100%; }
    #about-buttons { height: auto; align-horizontal: right; margin-top: 1; }
    """

    def compose(self) -> ComposeResult:
        from .about import about_info, about_lines

        info = about_info(with_account=False)  # account details fill in from a thread
        with Vertical(id="about"):
            yield Static(Text.from_markup("\n".join(about_lines(info))), id="about-body")  # Rich markup
            with Horizontal(id="about-buttons"):
                yield Button("Close", id="close", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#close", Button).focus()
        self.run_worker(self._load_account, thread=True)

    def _load_account(self) -> None:
        from .about import about_info, about_lines

        lines = about_lines(about_info(with_account=True))
        self.app.call_from_thread(self.query_one("#about-body", Static).update, Text.from_markup("\n".join(lines)))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class TypedConfirm(ModalScreen[bool]):
    """Confirmation that needs a phrase typed in, for things that can't be undone."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = Confirm.DEFAULT_CSS.replace("Confirm {", "TypedConfirm {")

    def __init__(self, title: str, lines: list[str], phrase: str):
        super().__init__()
        self.heading, self.lines, self.phrase = title, lines, phrase

    def compose(self) -> ComposeResult:
        preview = self.lines[:12] + ([f"… and {len(self.lines) - 12} more"] if len(self.lines) > 12 else [])
        with Vertical(id="dialog"):
            yield Label(Text(self.heading, style="bold"))
            yield Label(Text("\n".join(preview)))
            yield Label(Text.assemble("This can't be undone. Type ", (self.phrase, "bold"), " to confirm:"))
            yield Input(placeholder=self.phrase)
            with Horizontal(id="buttons"):
                yield Button("Delete", variant="error", id="yes", disabled=True)
                yield Button("Cancel (esc)", id="no")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.query_one("#yes", Button).disabled = event.value.strip() != self.phrase

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.value.strip() == self.phrase:
            self.dismiss(True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_cancel(self) -> None:
        self.dismiss(False)


class ResourcePane(Vertical):
    """A table of deletable things: mark rows with space, delete with d."""

    COLUMNS: list[tuple[str, str]] = []  # (key, header)
    what = "items"
    loading_text = "Loading…"
    lazy = False  # load on first activation instead of at startup
    hint = "space mark · a mark all · d delete · r refresh"

    BINDINGS = [
        Binding("space", "mark", "Mark"),
        Binding("a", "mark_all", "Mark all"),
        Binding("d", "delete", "Delete"),
        Binding("r", "reload", "Refresh"),
    ]

    def __init__(self, repo: str | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.repo = repo  # "owner/name": show only this repo
        self.items: dict[str, dict] = {}
        self.marked: set[str] = set()
        self.started = False

    # --- what subclasses provide --------------------------------------

    def fetch(self, progress: Callable[[str], None]) -> list[dict]:
        raise NotImplementedError

    def key(self, item: dict) -> str:
        return str(item["id"])

    def cells(self, item: dict) -> list:
        raise NotImplementedError

    def label(self, item: dict) -> str:
        raise NotImplementedError

    def delete_item(self, item: dict) -> None:
        raise NotImplementedError

    def item_size(self, item: dict) -> int | None:
        return None

    def check_delete(self, items: list[dict]) -> str | None:
        """Return a reason to refuse deleting these items, or None."""
        return None

    # --- plumbing -------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(self.loading_text, classes="summary")
        yield DataTable(cursor_type="row", zebra_stripes=True)

    def on_mount(self) -> None:
        t = self.query_one(DataTable)
        t.add_column(" ", key="_mark", width=1)
        # a pane scoped to one repo doesn't need a Repo column
        self._hidden = [i for i, (key, _) in enumerate(self.COLUMNS) if self.repo and key == "repo"]
        for i, (key, header) in enumerate(self.COLUMNS):
            if i not in self._hidden:
                t.add_column(header, key=key)
        if self.lazy:
            self._set_summary("[dim]Opens when you switch to this tab.[/]")
        else:
            self.action_reload()

    def ensure_loaded(self) -> None:
        if not self.started:
            self.action_reload()

    def action_reload(self) -> None:
        self.started = True
        self.run_worker(self._load, thread=True, exclusive=True, group=f"load-{id(self)}")

    def _load(self) -> None:
        say = lambda msg: self.app.call_from_thread(self._set_summary, msg)
        say(self.loading_text)
        try:
            items = self.fetch(say)
        except (GitHubError, httpx.HTTPError, UsageUnavailable) as e:
            say(f"[red]{e}[/]")
            return
        self.app.call_from_thread(self._fill, items)

    def _fill(self, items: list[dict]) -> None:
        t = self.query_one(DataTable)
        t.clear()
        self.items = {self.key(i): i for i in items}
        self.marked &= set(self.items)
        for k, item in self.items.items():
            cells = [c if isinstance(c, Text) else Text("-" if c is None else str(c))
                     for i, c in enumerate(self.cells(item)) if i not in self._hidden]
            t.add_row(MARK if k in self.marked else "", *cells, key=k)
        self._update_summary()

    def _set_summary(self, markup: str) -> None:
        self.query_one(".summary", Static).update(markup)

    def _update_summary(self) -> None:
        items = list(self.items.values())
        total = sum(self.item_size(i) or 0 for i in items)
        text = f"[b]{len(items)}[/] {self.what}" + (f" · {human(total)}" if total else "")
        if self.marked:
            marked = [self.items[k] for k in self.marked]
            msize = sum(self.item_size(i) or 0 for i in marked)
            text += f"   [yellow]{len(marked)} marked" + (f" ({human(msize)})" if msize else "") + "[/]"
        self._set_summary(f"{text}   [dim]{self.hint}[/]")

    def _cursor_key(self) -> str | None:
        t = self.query_one(DataTable)
        if not t.row_count:
            return None
        return t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value

    def _set_mark(self, k: str, on: bool) -> None:
        (self.marked.add if on else self.marked.discard)(k)
        self.query_one(DataTable).update_cell(k, "_mark", MARK if on else "")

    def action_mark(self) -> None:
        if (k := self._cursor_key()) is None:
            return
        self._set_mark(k, k not in self.marked)
        t = self.query_one(DataTable)
        t.move_cursor(row=t.cursor_row + 1)
        self._update_summary()

    def action_mark_all(self) -> None:
        on = len(self.marked) < len(self.items)
        for k in self.items:
            self._set_mark(k, on)
        self._update_summary()

    def selected(self) -> list[dict]:
        """Marked rows, or the row under the cursor."""
        keys = list(self.marked) or ([k] if (k := self._cursor_key()) else [])
        return [self.items[k] for k in keys if k in self.items]

    def action_delete(self) -> None:
        items = self.selected()
        if not items:
            return
        if reason := self.check_delete(items):
            self.notify(reason, severity="error", timeout=8)
            return
        total = sum(self.item_size(i) or 0 for i in items)
        title = f"Delete {len(items)} {self.what}" + (f", {human(total)}" if total else "") + "?"

        def done(ok: bool | None) -> None:
            if ok:
                self.run_worker(lambda: self._delete(items), thread=True, group="delete")

        self.app.push_screen(Confirm(title, [self.label(i) for i in items]), done)

    def _delete(self, items: list[dict], fn: Callable[[dict], None] | None = None) -> None:
        ok, errors = 0, []
        for item in items:
            try:
                (fn or self.delete_item)(item)
                ok += 1
                self.app.call_from_thread(self._drop, self.key(item))
            except (GitHubError, httpx.HTTPError) as e:
                errors.append(f"{self.label(item)}: {e}")
        msg = f"Deleted {ok} {self.what}."
        if errors:
            msg += f" {len(errors)} failed: {errors[0]}"
        self.app.call_from_thread(self.notify, msg, severity="error" if errors else "information", timeout=8)
        self.app.call_from_thread(self.after_delete)

    def _drop(self, k: str) -> None:
        self.query_one(DataTable).remove_row(k)
        self.items.pop(k, None)
        self.marked.discard(k)
        self._update_summary()

    def after_delete(self) -> None:
        pass


def each_repo(progress: Callable[[str], None], fn: Callable[[str], Iterable[dict]], what: str,
              repo: str | None = None) -> list[dict]:
    repos = [repo] if repo else gh().resolve_repos(None)
    rows: list[dict] = []
    for i, repo in enumerate(repos, 1):
        progress(f"Loading {what}… {i}/{len(repos)} [dim]{repo_name(repo)}[/]")
        try:
            rows.extend({"repo": repo, **r} for r in fn(repo))
        except GitHubError:
            pass  # e.g. Actions disabled on that repo
    return rows


# --- tabs --------------------------------------------------------------------

class ArtifactsPane(ResourcePane):
    COLUMNS = [("repo", "Repo"), ("name", "Artifact"), ("size", "Size"), ("created", "Created"), ("expires", "Expires")]
    what = "artifacts"

    def fetch(self, progress):
        rows = [a for a in each_repo(progress, gh().artifacts, "artifacts", self.repo) if not a.get("expired")]
        return sorted(rows, key=lambda a: -a["size_in_bytes"])

    def key(self, a):
        return f"{a['repo']}:{a['id']}"

    def cells(self, a):
        return [repo_name(a["repo"]), a["name"], Text(human(a["size_in_bytes"]), justify="right"),
                day(a["created_at"]), rel(a["expires_at"])]

    def label(self, a):
        return f"{repo_name(a['repo'])}  {short(a['name'])}  {human(a['size_in_bytes'])}"

    def item_size(self, a):
        return a["size_in_bytes"]

    def delete_item(self, a):
        gh().delete_artifact(a["repo"], a["id"])


class CachesPane(ResourcePane):
    COLUMNS = [("repo", "Repo"), ("key", "Key"), ("ref", "Ref"), ("size", "Size"), ("used", "Last used")]
    what = "caches"

    def fetch(self, progress):
        return sorted(each_repo(progress, gh().caches, "caches", self.repo), key=lambda c: -c["size_in_bytes"])

    def key(self, c):
        return f"{c['repo']}:{c['id']}"

    def cells(self, c):
        return [repo_name(c["repo"]), short(c["key"], 56), c["ref"],
                Text(human(c["size_in_bytes"]), justify="right"), rel(c["last_accessed_at"])]

    def label(self, c):
        return f"{repo_name(c['repo'])}  {short(c['key'])}  {human(c['size_in_bytes'])}"

    def item_size(self, c):
        return c["size_in_bytes"]

    def delete_item(self, c):
        gh().delete_cache(c["repo"], c["id"])


class RunsPane(ResourcePane):
    COLUMNS = [("repo", "Repo"), ("workflow", "Workflow"), ("num", "#"), ("branch", "Branch"),
               ("result", "Result"), ("created", "Created")]
    what = "runs"
    PER_REPO = 30
    loading_text = f"Loading the newest {PER_REPO} runs per repo…"

    def fetch(self, progress):
        rows = each_repo(progress, lambda r: islice(gh().runs(r), self.PER_REPO), "runs", self.repo)
        return sorted(rows, key=lambda r: r["created_at"], reverse=True)

    def key(self, r):
        return f"{r['repo']}:{r['id']}"

    def cells(self, r):
        result = r.get("conclusion") or r.get("status")
        style = {"success": "green", "failure": "red", "cancelled": "yellow"}.get(result or "", "")
        return [repo_name(r["repo"]), r["name"], r["run_number"], r.get("head_branch"),
                Text(str(result), style=style), day(r["created_at"])]

    def label(self, r):
        return f"{repo_name(r['repo'])}  {r['name']} #{r['run_number']}  {r.get('conclusion')}  {day(r['created_at'])}"

    def check_delete(self, items):
        if any(r.get("status") != "completed" for r in items):
            return "Only completed runs can be deleted."
        return None

    def delete_item(self, r):
        gh().delete_run(r["repo"], r["id"])


def registry_for(name: str) -> Registry | None:
    try:
        return Registry(gh().login, gh().token, name)
    except httpx.HTTPError:
        return None


class PackagesPane(ResourcePane):
    COLUMNS = [("name", "Package"), ("type", "Type"), ("visibility", "Visibility"), ("versions", "Versions"),
               ("size", "Size"), ("repo", "Repo"), ("updated", "Updated")]
    what = "packages"
    hint = "enter versions · " + ResourcePane.hint

    def fetch(self, progress):
        rows = []
        for p in gh().packages():
            if self.repo and (p.get("repository") or {}).get("full_name") != self.repo:
                continue
            progress(f"Loading packages… [dim]{p['name']}[/]")
            versions = gh().package_versions(p["package_type"], p["name"])
            p = {**p, "_versions": len(versions), "_size": None}
            if p["package_type"] == "container" and (reg := registry_for(p["name"])):
                blobs: dict[str, int] = {}
                for v in versions:
                    try:
                        blobs.update(reg.blobs(v["name"]))
                    except httpx.HTTPError:
                        pass
                p["_size"] = sum(blobs.values())
            rows.append(p)
        return rows

    def key(self, p):
        return f"{p['package_type']}:{p['name']}"

    def cells(self, p):
        return [p["name"], p["package_type"], p["visibility"], Text(str(p["_versions"]), justify="right"),
                Text(human(p["_size"]), justify="right"), (p.get("repository") or {}).get("name"), day(p["updated_at"])]

    def label(self, p):
        return f"{p['name']}  ({p['package_type']}, {p['_versions']} versions, ALL of them)"

    def item_size(self, p):
        return p["_size"]

    def delete_item(self, p):
        gh().delete_package(p["package_type"], p["name"])

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_open()

    def action_open(self) -> None:
        if (k := self._cursor_key()) and k in self.items:
            self.app.push_screen(VersionsScreen(self.items[k]), lambda _: self.action_reload())


class VersionsPane(ResourcePane):
    what = "versions"

    def __init__(self, pkg: dict, **kwargs) -> None:
        self.pkg = pkg
        self.is_image = pkg["package_type"] == "container"
        self.COLUMNS = [("id", "ID"), ("version", "Digest" if self.is_image else "Version"),
                        *([("tags", "Tags")] if self.is_image else []),
                        ("size", "Size"), ("created", "Created"), ("note", "")]
        self.reg: Registry | None = None
        self.parent_of: dict[str, str] = {}  # child digest -> tag of the index using it
        super().__init__(**kwargs)

    def fetch(self, progress):
        versions = gh().package_versions(self.pkg["package_type"], self.pkg["name"])
        self.reg = registry_for(self.pkg["name"]) if self.is_image else None
        self.parent_of = {}
        for v in versions:
            v["_size"] = None
            if self.reg:
                try:
                    for kid in self.reg.children(v["name"]):
                        self.parent_of[kid] = ", ".join(_tags(v)) or v["name"][:19]
                    v["_size"] = self.reg.size(v["name"])
                except httpx.HTTPError:
                    pass
        return sorted(versions, key=lambda v: v["created_at"], reverse=True)

    def cells(self, v):
        tags = ", ".join(_tags(v))
        note = Text(f"↳ part of {self.parent_of[v['name']]}", style="dim") if v["name"] in self.parent_of else ""
        version = v["name"][:19] + "…" if self.is_image else v["name"]
        return [v["id"], version, *([tags or Text("untagged", style="dim")] if self.is_image else []),
                Text(human(v["_size"]), justify="right"), day(v["created_at"]), note]

    def label(self, v):
        tags = ", ".join(_tags(v)) or ("untagged" if self.is_image else "")
        version = v["name"][:19] + "…" if self.is_image else v["name"]
        return f"{version}  {tags}  {day(v['created_at'])}  {human(v['_size']) if v['_size'] else ''}"

    def item_size(self, v):
        return v["_size"]

    def check_delete(self, items):
        doomed = {v["name"] for v in items}
        if len(doomed) >= len(self.items):
            return "GitHub can't delete a package's last version. Delete the whole package from the Packages tab."
        if self.reg:
            kept = [v for v in self.items.values() if v["name"] not in doomed]
            for v in kept:
                try:
                    if needed := doomed & set(self.reg.children(v["name"])):
                        tag = ", ".join(_tags(v)) or v["name"][:19]
                        return f"{len(needed)} marked version(s) are platform images of {tag}, which is kept."
                except httpx.HTTPError:
                    pass
        return None

    def delete_item(self, v):
        gh().delete_package_version(self.pkg["package_type"], self.pkg["name"], v["id"])


class VersionsScreen(Screen):
    BINDINGS = [Binding("escape,backspace", "back", "Back")]

    def __init__(self, pkg: dict) -> None:
        super().__init__()
        self.pkg = pkg

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f" [b]{self.pkg['name']}[/] · {self.pkg['package_type']} · {self.pkg['visibility']}"
                     "   [dim]esc back[/]", classes="crumb")
        yield VersionsPane(self.pkg)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).focus()

    def action_back(self) -> None:
        self.dismiss(None)


# --- repos, releases, tags, branches -----------------------------------------

class ReposPane(ResourcePane):
    COLUMNS = [("name", "Repo"), ("visibility", "Visibility"), ("flags", ""), ("size", "Size"), ("pushed", "Pushed"),
               ("stars", "★"), ("issues", "Issues"), ("prs", "PRs"), ("releases", "Releases"), ("tags", "Tags"),
               ("branches", "Branches")]
    what = "repos"
    lazy = True
    loading_text = "Loading repos…"
    hint = "enter open · x archive/unarchive · v private/public · d delete · space mark · r refresh"
    BINDINGS = [Binding("x", "archive", "Archive"), Binding("v", "visibility", "Visibility")]

    def fetch(self, progress):
        return rp.repo_rows()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        if (k := self._cursor_key()) and k in self.items:
            # counts may change inside, so refresh on the way back
            self.app.push_screen(RepoScreen(self.items[k]), lambda _: self.action_reload())

    def key(self, r):
        return r["full"]

    def cells(self, r):
        vis = Text(r["visibility"], style="yellow" if r["visibility"] == "public" else "")
        num = lambda n: Text(str(n or ""), justify="right")
        return [r["name"], vis, Text(rp.flags(r), style="dim"), Text(human(r["size"]), justify="right"),
                day(r["pushed"]), num(r["stars"]), num(r["issues"]), num(r["prs"]), num(r["releases"]),
                num(r["tags"]), num(r["branches"])]

    def label(self, r):
        return rp.repo_label(r)

    def item_size(self, r):
        return r["size"]

    def delete_item(self, r):
        gh().delete_repo(r["full"])

    def check_delete(self, items):
        if gh().scopes is not None and "delete_repo" not in gh().scopes:
            return f"Your token lacks the delete_repo scope. {rp.DELETE_SCOPE_HINT}"
        return None

    def action_delete(self) -> None:
        items = self.selected()
        if not items:
            return
        if reason := self.check_delete(items):
            self.notify(reason, severity="error", timeout=10)
            return
        phrase = items[0]["name"] if len(items) == 1 else f"delete {len(items)} repos"

        def done(ok: bool | None) -> None:
            if ok:
                self.run_worker(lambda: self._delete(items), thread=True, group="delete")

        self.app.push_screen(TypedConfirm(f"Delete {len(items)} repo(s) for good?", [self.label(i) for i in items],
                                          phrase), done)

    def _change(self, items: list[dict], title: str, action: str, fn: Callable[[dict], None]) -> None:
        def done(ok: bool | None) -> None:
            if ok:
                self.run_worker(lambda: self._apply_change(items, fn), thread=True, group="delete")

        self.app.push_screen(Confirm(title, [self.label(i) for i in items], action=action), done)

    def _apply_change(self, items: list[dict], fn: Callable[[dict], None]) -> None:
        errors = []
        for item in items:
            try:
                fn(item)
            except (GitHubError, httpx.HTTPError) as e:
                errors.append(f"{item['name']}: {e}")
        msg = f"Updated {len(items) - len(errors)} repos." + (f" {len(errors)} failed: {errors[0]}" if errors else "")
        self.app.call_from_thread(self.notify, msg, severity="error" if errors else "information", timeout=8)
        self.app.call_from_thread(self.action_reload)

    def action_archive(self) -> None:
        items = self.selected()
        if not items:
            return
        states = {r["archived"] for r in items}
        if len(states) > 1:
            self.notify("Mark only archived or only active repos.", severity="error")
            return
        archive = not states.pop()
        verb = "Archive" if archive else "Unarchive"
        self._change(items, f"{verb} {len(items)} repo(s)?" + (" They become read-only." if archive else ""),
                     verb, lambda r: gh().set_archived(r["full"], archive))

    def action_visibility(self) -> None:
        items = self.selected()
        if not items:
            return
        states = {r["visibility"] for r in items}
        if len(states) > 1:
            self.notify("Mark only private or only public repos.", severity="error")
            return
        target = "public" if states.pop() == "private" else "private"
        warn = " Everyone will see all their code and history." if target == "public" else ""
        self._change(items, f"Make {len(items)} repo(s) {target}?{warn}", f"Make {target}",
                     lambda r: gh().set_visibility(r["full"], target))


class ReleasesPane(ResourcePane):
    COLUMNS = [("repo", "Repo"), ("tag", "Tag"), ("name", "Name"), ("kind", "Kind"), ("assets", "Assets"),
               ("size", "Size"), ("published", "Published")]
    what = "releases"
    lazy = True
    loading_text = "Loading releases…"
    hint = "d delete · D delete with tag · space mark · r refresh"
    BINDINGS = [Binding("D", "delete_with_tag", "Delete + tag")]

    def fetch(self, progress):
        rows = each_repo(progress, rl._release_rows, "releases", self.repo)
        return sorted(rows, key=lambda r: (r["repo"], r["date"] or ""), reverse=True)

    def key(self, r):
        return f"{r['repo']}:{r['id']}"

    def cells(self, r):
        k = rl.kind(r)
        tag = Text(r["tag_name"]) if r["tag_exists"] or r["draft"] else Text.assemble(r["tag_name"], (" tag missing", "red"))
        return [repo_name(r["repo"]), tag, short(r.get("name") or "", 40),
                Text(k, style={"latest": "green", "draft": "yellow", "pre": "cyan"}.get(k, "")),
                Text(str(r["asset_count"] or ""), justify="right"),
                Text(human(r["asset_size"]) if r["asset_count"] else "", justify="right"), day(r["date"])]

    def label(self, r):
        return f"{repo_name(r['repo'])}  {r['tag_name']}  {day(r['date'])}  {rl.kind(r)}".rstrip()

    def item_size(self, r):
        return r["asset_size"]

    def delete_item(self, r):
        gh().delete_release(r["repo"], r["id"])

    def action_delete_with_tag(self) -> None:
        items = self.selected()
        if not items:
            return

        def delete_both(r: dict) -> None:
            gh().delete_release(r["repo"], r["id"])
            if r["tag_exists"]:
                gh().delete_tag(r["repo"], r["tag_name"])

        def done(ok: bool | None) -> None:
            if ok:
                self.run_worker(lambda: self._delete(items, delete_both), thread=True, group="delete")
                for tags in self.screen.query(TagsPane):
                    tags.started = False  # its rows are stale now

        self.app.push_screen(Confirm(f"Delete {len(items)} release(s) and their git tags?",
                                     [self.label(i) + "  + tag" for i in items]), done)


class TagsPane(ResourcePane):
    COLUMNS = [("repo", "Repo"), ("name", "Tag"), ("date", "Date"), ("commit", "Commit"), ("release", "Release")]
    what = "tags"
    lazy = True
    loading_text = "Loading tags…"

    def fetch(self, progress):
        rows = each_repo(progress, rl._tag_rows, "tags", self.repo)
        return sorted(rows, key=lambda t: (t["repo"], t["date"] or ""), reverse=True)

    def key(self, t):
        return f"{t['repo']}:{t['name']}"

    def cells(self, t):
        r = t["release"]
        release = "" if r is None else Text((r["name"] or "(unnamed)") + (" (draft)" if r["draft"] else ""), style="green")
        return [repo_name(t["repo"]), t["name"], day(t["date"]), (t["sha"] or "")[:7], release]

    def label(self, t):
        return f"{repo_name(t['repo'])}  {t['name']}  {day(t['date'])}"

    def check_delete(self, items):
        if n := sum(1 for t in items if t["release"]):
            return f"{n} marked tag(s) have a release. Delete those from the Releases tab with D (release + tag)."
        return None

    def delete_item(self, t):
        gh().delete_tag(t["repo"], t["name"])


class BranchesPane(ResourcePane):
    COLUMNS = [("repo", "Repo"), ("name", "Branch"), ("date", "Last commit"), ("author", "Author"),
               ("state", "State"), ("pr", "PR"), ("kept", "Kept")]
    what = "branches"
    lazy = True
    loading_text = "Loading branches…"

    def fetch(self, progress):
        rows = [b for b in each_repo(progress, br._branch_rows, "branches", self.repo) if not b["archived"]]
        return sorted(rows, key=lambda b: (b["repo"], not b["default"], b["date"] or ""))

    def key(self, b):
        return f"{b['repo']}:{b['name']}"

    def cells(self, b):
        if b["default"]:
            state = Text("default", style="dim")
        elif b["merged"]:
            state = Text("merged", style="green")
        else:
            n = b["unique_commits"]
            state = Text("?" if n is None else f"{n} unique commit{'s' if n != 1 else ''}")
        pr = f"#{b['open_pr']} open" if b["open_pr"] else f"#{b['merged_pr']} merged" if b["merged_pr"] else ""
        kept = b["keep_reason"] if b["keep_reason"] and not b["open_pr"] and not b["default"] else ""
        return [repo_name(b["repo"]), b["name"], day(b["date"]), b["author"], state, pr, Text(kept, style="dim")]

    def label(self, b):
        return br.branch_label(b)

    def check_delete(self, items):
        if blocked := [b for b in items if b["keep_reason"]]:
            b = blocked[0]
            return f"Can't delete {b['name']} in {repo_name(b['repo'])}: {b['keep_reason']}."
        return None

    def delete_item(self, b):
        gh().delete_branch(b["repo"], b["name"])


class RepoScreen(Screen):
    """One repo: its releases, tags, branches, Actions storage and packages."""

    TABS = [("releases", "Releases", ReleasesPane), ("tags", "Tags", TagsPane), ("branches", "Branches", BranchesPane),
            ("artifacts", "Artifacts", ArtifactsPane), ("caches", "Caches", CachesPane), ("runs", "Runs", RunsPane),
            ("packages", "Packages", PackagesPane)]
    BINDINGS = [Binding("escape,backspace", "back", "Back")] + [
        # 1-9 here switch the tabs of this screen, not the main ones
        Binding(str(i), f"tab({i})", show=False) for i in range(1, 10)
    ]

    def __init__(self, repo: dict) -> None:
        super().__init__()
        self.repo = repo

    def compose(self) -> ComposeResult:
        r = self.repo
        bits = [r["visibility"], human(r["size"]), f"default {r['default'] or '-'}", f"pushed {day(r['pushed'])}"]
        if f := rp.flags(r):
            bits.append(f)
        warn = "   [yellow]archived: read-only, deleting will fail[/]" if r["archived"] else ""
        yield Header()
        yield Static(f" [b]{r['name']}[/] · " + " · ".join(bits) + warn + "   [dim]esc back · 1-7 tabs[/]",
                     classes="crumb")
        with TabbedContent(initial="r-releases"):
            for i, (tab_id, title, cls) in enumerate(self.TABS, 1):
                with TabPane(f"{i} {title}", id=f"r-{tab_id}"):
                    pane = cls(repo=r["full"])
                    pane.lazy = True  # load each tab only when opened
                    yield pane
        yield Footer()

    def on_mount(self) -> None:
        self._activate("r-releases")

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        event.stop()  # keep the main screen's handler out of it
        self._activate(event.pane.id)

    def _activate(self, tab_id: str | None) -> None:
        if not tab_id:
            return
        pane = self.query_one(f"#{tab_id}", TabPane)
        pane.query_one(DataTable).focus()
        for rp_ in pane.query(ResourcePane):
            rp_.ensure_loaded()

    def action_tab(self, n: int) -> None:
        if 1 <= n <= len(self.TABS):
            tab_id = f"r-{self.TABS[n - 1][0]}"
            self.query_one(TabbedContent).active = tab_id
            self._activate(tab_id)

    def action_back(self) -> None:
        self.dismiss(None)


class UsagePane(Vertical):
    BINDINGS = [
        Binding("b", "cycle_by", "Group by"),
        Binding("left_square_bracket", "month(-1)", "Prev month"),
        Binding("right_square_bracket", "month(1)", "Next month"),
        Binding("r", "reload", "Refresh"),
    ]
    MODES = ("repo", "day", "sku")

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        now = datetime.now(timezone.utc)
        self.by, self.year, self.month = "repo", now.year, now.month

    def compose(self) -> ComposeResult:
        yield Static("Loading usage…", classes="summary", id="usage-title")
        yield DataTable(cursor_type="row", zebra_stripes=True)
        yield Static("", id="quota")

    def on_mount(self) -> None:
        self.action_reload()

    def action_cycle_by(self) -> None:
        self.by = self.MODES[(self.MODES.index(self.by) + 1) % len(self.MODES)]
        self.action_reload()

    def action_month(self, step: int) -> None:
        m = self.year * 12 + self.month - 1 + step
        now = datetime.now(timezone.utc)
        if m > now.year * 12 + now.month - 1:
            return
        self.year, self.month = divmod(m, 12)
        self.month += 1
        self.action_reload()

    def action_reload(self) -> None:
        self.query_one("#usage-title", Static).update(
            f"Loading usage for {calendar.month_name[self.month]} {self.year}…")
        self.run_worker(self._load, thread=True, exclusive=True, group="usage")

    def _load(self) -> None:
        try:
            rep = usage_report(self.by, self.year, self.month)
        except (UsageUnavailable, GitHubError, httpx.HTTPError) as e:
            self.app.call_from_thread(self.query_one("#usage-title", Static).update, f"[red]{e}[/]")
            return
        self.app.call_from_thread(self._fill, rep)

    def _fill(self, rep: dict) -> None:
        self.query_one("#usage-title", Static).update(
            f"[b]{rep['title']}[/]   {rep['caption']}   "
            f"[dim]grouped by {self.by} · b group by · [ ] month · r refresh[/]")
        t = self.query_one(DataTable)
        t.clear(columns=True)
        for key, header, _, _ in rep["cols"]:
            t.add_column(header, key=key)
        for row in rep["rows"]:
            cells = []
            for key, _, fmt, justify in rep["cols"]:
                v = row.get(key)
                s = "-" if v is None else (fmt or str)(v)
                cells.append(Text.from_markup(s, justify=justify))  # usage cells use our own markup
            t.add_row(*cells)
        self.query_one("#quota", Static).update("\n".join(rep["quota"]))


class GhmApp(App):
    TITLE = "githubman"
    CSS = """
    .summary { height: auto; padding: 0 1; }
    .crumb { height: 1; background: $boost; }
    DataTable { height: 1fr; }
    #quota { height: auto; padding: 1 1 0 1; }
    TabPane { padding: 0; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("question_mark,i", "about", "About"),
        Binding("1", "tab('usage')", "Usage", show=False),
        Binding("2", "tab('packages')", "Packages", show=False),
        Binding("3", "tab('artifacts')", "Artifacts", show=False),
        Binding("4", "tab('caches')", "Caches", show=False),
        Binding("5", "tab('runs')", "Runs", show=False),
        Binding("6", "tab('repos')", "Repos", show=False),
        Binding("7", "tab('releases')", "Releases", show=False),
        Binding("8", "tab('tags')", "Tags", show=False),
        Binding("9", "tab('branches')", "Branches", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="usage"):
            with TabPane("1 Usage", id="usage"):
                yield UsagePane()
            with TabPane("2 Packages", id="packages"):
                yield PackagesPane()
            with TabPane("3 Artifacts", id="artifacts"):
                yield ArtifactsPane()
            with TabPane("4 Caches", id="caches"):
                yield CachesPane()
            with TabPane("5 Runs", id="runs"):
                yield RunsPane()
            with TabPane("6 Repos", id="repos"):
                yield ReposPane()
            with TabPane("7 Releases", id="releases"):
                yield ReleasesPane()
            with TabPane("8 Tags", id="tags"):
                yield TagsPane()
            with TabPane("9 Branches", id="branches"):
                yield BranchesPane()
        yield Footer()

    def on_mount(self) -> None:
        self.run_worker(self._who, thread=True)
        self._focus_table("usage")

    def _who(self) -> None:
        login = gh().login
        self.call_from_thread(setattr, self, "sub_title", login)

    def action_about(self) -> None:
        if not isinstance(self.screen, AboutDialog):
            self.push_screen(AboutDialog())

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab
        self._focus_table(tab)

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        self._focus_table(event.pane.id)

    def _focus_table(self, tab: str | None) -> None:
        if tab:
            pane = self.query_one(f"#{tab}", TabPane)
            pane.query_one(DataTable).focus()
            for rp_ in pane.query(ResourcePane):
                rp_.ensure_loaded()


def run() -> None:
    GhmApp().run()
