# githubman (`ghm`)

Console CLI to see and clean up what your GitHub account stores: repos,
releases, tags, branches, packages (ghcr.io images, npm, …), Actions
artifacts, caches, workflow runs, and the monthly billing usage.

**Every delete command is a dry run unless you pass `--yes`.**

## Install

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
ln -s "$PWD/.venv/bin/ghm" ~/.local/bin/ghm   # optional, to have it on PATH
```

## Token

`ghm` looks for a token in this order:

1. `GHM_TOKEN` environment variable
2. `~/.config/githubman/token`
3. `gh auth token` (your GitHub CLI login)

The simplest setup is the `gh` login with the extra scopes:

```sh
gh auth refresh -h github.com -s delete:packages,user
```

Add `delete_repo` to that list only if you want `ghm repos delete`.

| Feature                      | Classic / gh scope                 | Fine-grained permission            |
|------------------------------|------------------------------------|------------------------------------|
| packages list / versions     | `read:packages`                    | not supported                      |
| packages prune / delete      | `read:packages`, `delete:packages` | not supported                      |
| artifacts, caches, runs      | `repo` (private repos)             | Repository → Actions: Read & write |
| usage                        | `user`                             | Account → Plan: Read               |
| repos list / archive / visibility, releases, tags, branches | `repo` | Repository → Contents: Read & write, Administration: Read & write |
| repos delete                 | `delete_repo`                      | Repository → Administration: Read & write |

Fine-grained tokens cannot use the Packages API, so for package commands use
the `gh` login or a classic token.

## Interactive UI

Run `ghm` with no command to open a full-screen console UI with tabs for
Usage, Packages, Artifacts, Caches, Runs, Repos, Releases, Tags and Branches.
The last four load the first time you open them. On the Repos tab, `enter`
opens one repo with the same tabs limited to it, which load much faster.

| Key              | Action                                              |
|------------------|-----------------------------------------------------|
| `1`–`9`, mouse   | switch tab                                          |
| `↑` `↓`          | move                                                |
| `space` / `a`    | mark row / mark all                                 |
| `d`              | delete marked rows (or the current one), with confirmation |
| `r`              | refresh                                             |
| `enter`          | (Packages) open the package's versions; `esc` back  |
| `enter`          | (Repos) open the repo: its releases, tags, branches, artifacts, caches, runs and packages; `1`–`7` switch, `esc` back |
| `b`, `[` `]`     | (Usage) group by repo/day/sku, previous/next month  |
| `x` / `v`        | (Repos) archive/unarchive, make private/public      |
| `D`              | (Releases) delete the release and its git tag       |
| `?` / `i`        | about: version, libraries, signed-in account        |
| `q`              | quit                                                |

The same safety rules apply as in the CLI: no deleting a package's last
version, the platform images of a kept multi-arch image, unfinished runs,
tags that still have a release, or default/protected/open-PR branches.
Deleting a repo needs its name typed in.

## Commands

```sh
ghm usage                                   # minutes, storage, cost this month
ghm usage --year 2026 --month 9

ghm top                                     # biggest storage users
ghm about                                   # version, libraries, account and token scopes
ghm --version

ghm packages list                           # all packages, with ghcr.io image sizes
ghm packages versions pullemup-test
ghm packages prune pullemup-test --keep 3 --untagged
ghm packages prune pullemup-test --older-than 90d --yes
ghm packages delete pullemup-test           # the whole package

ghm artifacts list --sort size
ghm artifacts prune --older-than 7d
ghm artifacts prune --name 'build-*' --keep 1 --yes

ghm caches list
ghm caches prune --older-than 7d --yes

ghm runs list --repo ContainerHelper
ghm runs prune --older-than 90d --conclusion failure --yes
```

```sh
ghm repos list --sort size                  # size, last push, issues, releases, tags…
ghm repos list --inactive 1y                # untouched for a year
ghm repos list --forks                      # and which forks have no commits of yours
ghm repos archive --inactive 1y             # read-only, nothing deleted
ghm repos unarchive OldThing --yes
ghm repos visibility OldThing --private --yes
ghm repos delete --unchanged-forks --yes    # asks you to type "delete N repos"

ghm releases list
ghm releases prune --keep 3 --keep-latest-per minor
ghm releases prune --prereleases --older-than 30d --with-tags --yes
ghm releases prune --older-than 1y --assets-only

ghm tags list --no-release                  # tags without a release
ghm tags prune --keep-latest-per minor --repo SparkGit
ghm tags prune --match 'nightly-*' --older-than 30d --yes

ghm branches list --merged
ghm branches prune --merged --inactive 7d --yes
```

Add `--repo NAME` to limit artifacts, caches, runs, releases, tags and
branches to one repo, and `--json` to any list command for scripting.

### Version-aware keeping

`--keep-latest-per minor` keeps the highest version of each `1.4.x` line;
`major` keeps one per `1.x`. Stable versions win over prereleases, and
prefixes such as `app/v1.2.0` and `lib/v1.2.0` are separate lines. Names that
don't look like versions (`nightly`) are kept by this rule unless `--match`
targets them. Combine it with `--keep N` (the N newest by date) and
`--older-than`.

### Releases and tags

A release points at a git tag, but GitHub deletes them separately: deleting a
release leaves its tag, and deleting a tag leaves the release behind as a
draft. So `releases prune --with-tags` deletes both, and `tags prune` skips
tags that have a release unless you pass `--with-releases`. Release assets
don't count against your storage quota; `--assets-only` is for tidiness.

## Cleanup plan

`ghm clean` applies a policy file (`~/.config/githubman/policy.toml`) to
artifacts, caches, runs, packages, releases, tags and branches in one go. It
shows the whole plan first and changes nothing without `--yes`. It never
touches repos themselves.

```sh
ghm clean --init                            # write an example policy to edit
ghm clean                                   # show the plan
ghm clean --only releases --only tags       # just some sections
ghm clean --yes
```

Each section takes the options of the matching `prune` command:

```toml
[artifacts]
older_than = "7d"

[releases]
keep = 3
keep_latest_per = "minor"
older_than = "180d"
with_tags = true

[branches]
merged = true
inactive = "30d"
```

## Safety

- `packages prune` never deletes the platform manifests of a multi-arch image
  that is being kept (they appear as untagged versions), and never deletes the
  last version of a package (GitHub refuses that; use `packages delete`).
- `artifacts prune` and `caches prune` require a filter or an explicit `--all`.
- `runs prune` only touches completed runs and requires `--older-than`.
- `releases prune` always keeps the release marked Latest; `tags prune` keeps
  its tag too.
- `branches prune` never deletes the default branch, protected branches, or
  branches with an open PR, and keeps long-lived names (`develop`, `staging`,
  `gh-pages`, …) unless `--match` names them. "Merged" means every commit is
  in the default branch, or the branch's PR was merged at its current commit.
- `repos delete` needs the `delete_repo` scope and, even with `--yes`, the
  repo name (or `delete N repos`) typed in; `--confirm` passes it in scripts.
- Archived repos are read-only, so releases, tags and branches there are
  skipped by `prune`.
