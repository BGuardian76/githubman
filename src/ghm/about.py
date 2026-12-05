"""What `ghm about` and the TUI's About dialog show."""

from __future__ import annotations

import platform
from importlib.metadata import PackageNotFoundError, metadata, version

from . import __version__

LIBRARIES = (
    ("typer", "command line"),
    ("rich", "tables and colours"),
    ("textual", "full-screen UI"),
    ("httpx", "GitHub REST and GraphQL API"),
)


def _version(pkg: str) -> str:
    try:
        return version(pkg)
    except PackageNotFoundError:
        return "?"


def about_info(with_account: bool = True) -> dict:
    """Version, platform, libraries and (optionally) the GitHub account in use.
    Account lookups never raise: the dialog must open even when offline."""
    try:
        meta = metadata("githubman")
        summary = meta["Summary"]
        homepage = next((u.split(", ", 1)[1] for u in meta.get_all("Project-URL") or [] if u.startswith("Homepage")), None)
    except PackageNotFoundError:
        summary, homepage = None, None
    info: dict = {
        "name": "githubman",
        "command": "ghm",
        "version": __version__,
        "summary": summary or "Console CLI to manage what your GitHub account stores",
        "homepage": homepage,
        "python": f"{platform.python_implementation()} {platform.python_version()}",
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "libraries": [{"name": n, "version": _version(n), "role": role} for n, role in LIBRARIES],
        "account": None,
    }
    if with_account:
        from .api import token_source
        from .common import gh

        acct: dict = {"token_source": token_source()}
        try:
            acct["login"] = gh().login
            scopes = gh().scopes
            acct["scopes"] = sorted(scopes) if scopes is not None else None
        except (Exception, SystemExit) as e:  # no token (SystemExit), offline, bad token: show it
            acct["error"] = str(e)
        info["account"] = acct
    return info


def about_lines(info: dict) -> list[str]:
    """Rich-markup lines, shared by the CLI and the TUI dialog."""
    lines = [
        f"[b]{info['name']}[/] ([b]{info['command']}[/]) [b cyan]v{info['version']}[/]",
        f"[dim]{info['summary']}[/]",
        "",
    ]
    if info["homepage"]:
        lines.append(f"[b]Home[/]      [link={info['homepage']}]{info['homepage']}[/link]")
    lines += [
        f"[b]Python[/]    {info['python']}",
        f"[b]System[/]    {info['platform']}",
        "",
        "[b]Built with[/]",
        *[f"  {lib['name']:<9}{lib['version']:<9}[dim]{lib['role']}[/]" for lib in info["libraries"]],
        "  [dim]GitHub REST API (2022-11-28) and GraphQL API[/]",
    ]
    if acct := info.get("account"):
        lines += ["", "[b]GitHub account[/]"]
        if "login" in acct:
            lines.append(f"  Signed in as [b]{acct['login']}[/]")
        lines.append(f"  [dim]Token from {acct['token_source']}[/]")
        if acct.get("scopes") is not None:
            lines.append(f"  [dim]Scopes: {', '.join(acct['scopes']) or 'none'}[/]")
        elif "login" in acct:
            lines.append("  [dim]Fine-grained token (scopes not reported)[/]")
        if "error" in acct:
            lines.append(f"  [red]{acct['error']}[/]")
    return lines
