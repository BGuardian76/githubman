"""Version-aware selection of releases and tags to delete."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, TypeVar

from .common import older

T = TypeVar("T")

# "v1.2.3", "1.2", "release-2.0.0-rc.1", "app/v3.1.4+build.7"
VERSION_RE = re.compile(r"(?P<prefix>(?:.*[/_-])?)v?(?P<nums>\d+(?:\.\d+){0,3})(?P<rest>[-+].*)?", re.I)
GROUPINGS = ("major", "minor")


@dataclass(frozen=True)
class Version:
    prefix: str  # keeps "app/" and "lib/" tags of a monorepo apart
    nums: tuple[int, ...]
    rest: str

    @property
    def prerelease(self) -> bool:
        return self.rest.startswith("-")

    def group(self, per: str) -> tuple:
        n = self.nums + (0, 0)
        return (self.prefix, n[0]) if per == "major" else (self.prefix, n[0], n[1])

    def order(self) -> tuple:
        return (self.nums + (0,) * (4 - len(self.nums)), not self.prerelease, self.rest)


def parse(name: str) -> Version | None:
    m = VERSION_RE.fullmatch(name)
    if not m:
        return None
    return Version(m["prefix"].lower(), tuple(int(x) for x in m["nums"].split(".")), m["rest"] or "")


def latest_per(names: list[str], per: str) -> set[str]:
    """The highest version of each major/minor line. Stable versions win
    over prereleases; a line with only prereleases keeps its newest one."""
    best: dict[tuple, tuple[tuple, str]] = {}
    for name in names:
        v = parse(name)
        if v is None:
            continue
        k, rank = v.group(per), (not v.prerelease, v.order())
        if k not in best or rank > best[k][0]:
            best[k] = (rank, name)
    return {name for _, name in best.values()}


def check_per(per: str | None) -> None:
    if per and per not in GROUPINGS:
        import typer

        raise typer.BadParameter(f"--keep-latest-per must be one of: {', '.join(GROUPINGS)}")


def select(
    items: list[T],
    name: Callable[[T], str],
    date: Callable[[T], str | None],
    *,
    keep: int = 0,
    per: str | None = None,
    match: str | None = None,
    before: datetime | None = None,
    extra: Callable[[T], bool] = lambda _: True,
    protect: Callable[[T], bool] = lambda _: False,
) -> list[T]:
    """Pick the items of one repo to delete.

    Kept: the `keep` newest by date; with `per`, the highest version of each
    line, and every name that doesn't look like a version unless `match`
    targets it; anything `protect` says. Of the rest, those matching `match`,
    older than `before` and passing `extra` go.
    """
    by_date = sorted(items, key=lambda i: date(i) or "", reverse=True)
    kept = {name(i) for i in by_date[:keep]}
    if per:
        names = [name(i) for i in items]
        kept |= latest_per(names, per)
        if not match:
            kept |= {n for n in names if parse(n) is None}
    return [
        i for i in by_date
        if name(i) not in kept
        and not protect(i)
        and (not match or fnmatch.fnmatch(name(i), match))
        and older(date(i), before)
        and extra(i)
    ]
