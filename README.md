# githubman (`ghm`)

Console CLI to see and clean up what your GitHub account stores: packages
(ghcr.io images, npm, …), Actions artifacts, caches, workflow runs, and the
monthly billing usage.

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

| Feature                      | Classic / gh scope                 | Fine-grained permission            |
|------------------------------|------------------------------------|------------------------------------|
| packages list / versions     | `read:packages`                    | not supported                      |
| packages prune / delete      | `read:packages`, `delete:packages` | not supported                      |
| artifacts, caches, runs      | `repo` (private repos)             | Repository → Actions: Read & write |
| usage                        | `user`                             | Account → Plan: Read               |

Fine-grained tokens cannot use the Packages API, so for package commands use
the `gh` login or a classic token.

## Interactive UI

Run `ghm` with no command to open a full-screen console UI with tabs for
Usage, Packages, Artifacts, Caches and Runs.

| Key              | Action                                              |
|------------------|-----------------------------------------------------|
| `1`–`5`, mouse   | switch tab                                          |
| `↑` `↓`          | move                                                |
| `space` / `a`    | mark row / mark all                                 |
| `d`              | delete marked rows (or the current one), with confirmation |
| `r`              | refresh                                             |
| `enter`          | (Packages) open the package's versions; `esc` back  |
| `b`, `[` `]`     | (Usage) group by repo/day/sku, previous/next month  |
| `q`              | quit                                                |

The same safety rules apply as in the CLI: no deleting a package's last
version, the platform images of a kept multi-arch image, or unfinished runs.

## Commands

```sh
ghm usage                                   # minutes, storage, cost this month
ghm usage --year 2026 --month 9

ghm top                                     # biggest storage users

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

Add `--repo NAME` to limit artifacts, caches and runs to one repo, and `--json`
to any list command for scripting.

## Safety

- `packages prune` never deletes the platform manifests of a multi-arch image
  that is being kept (they appear as untagged versions), and never deletes the
  last version of a package (GitHub refuses that; use `packages delete`).
- `artifacts prune` and `caches prune` require a filter or an explicit `--all`.
- `runs prune` only touches completed runs and requires `--older-than`.
