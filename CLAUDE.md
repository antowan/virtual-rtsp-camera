# vcam

RTSP camera simulator: loops video files and relays live sources as virtual RTSP cameras, with a control API (v1 and
v2, `docs/control-api.md`, `docs/camera-model.md`). Python, managed with `uv`; MediaMTX and ffmpeg at run time.

This repository is public. Nothing in it (code, docs, commits, issues, PRs) names or describes any private client
application built on the control API. Describe behaviour in terms of the API and the CLI.

## Commands

- `uv sync --extra control --extra prototype`
- `uv run --extra control --extra prototype pytest -q` · `uv run ruff check .` · `uv run mypy`
- `scripts/preflight.sh` (lint, types, tests) is the gate before a PR leaves draft. Add `--live` when streaming
  changes (needs ffmpeg), `--docker` when the image or its entrypoint changes, `--all` for both. `--in-docker` runs
  the tests in the image when another engine already holds port 8554. Its Markdown summary goes in the PR.
- `uv run --extra control vcam run -c cameras.yaml --control` starts an engine with the control API
  (`http://127.0.0.1:8765` by default, token in `~/Library/Application Support/vcam/control/`).
- GitHub goes through the `gh` keychain login. If `gh` or `git push` gets a 403, a stale `GITHUB_TOKEN` is in the
  environment: prefix the command with `env -u GITHUB_TOKEN`.

## Delivering a change

Branch from `origin/main`, not the local `main`: the local copy is often behind. Use the `vcam-deliver` skill. A
change is done when:

1. `scripts/preflight.sh` passes, with `--live` and `--docker` when the change touches streaming or the image.
2. New behaviour has tests; user-facing behaviour is documented in `docs/` and the README where it is introduced.
   A change that alters the structure or makes a decision comes with a paired PR in the docs repository (below).
3. The self-review found nothing left to fix, or each remaining finding is explained in the PR.
4. A deployment test ran: an engine started from the branch, the scenario of the change driven through the CLI or
   the control API, and its output checked (`ffprobe` of the stream, a frame grabbed with ffmpeg when the picture
   matters, the API's answers).
5. The PR description follows `.github/pull_request_template.md`, and its "Linked issue" names the issue it
   delivers (`Closes #N`, or `Refs #N` for part of it), so the issue closes on merge. Only then mark it ready.

CI is free here (public runners) and runs in full on every PR, macOS included. A macOS job that failed with no
runner or no steps is a runner shortage: re-run it, do not change code for it.

## Architecture and decisions

- The maintainers keep the architecture diagrams and the decision records in a private repository; the `vcam-deliver`
  skill knows where. Read the part you touch before changing it. Nothing from it is copied here.
- An accepted decision record prevails over generic advice from a review, a skill or a common practice: cite it
  instead of "fixing" it. A change that alters the structure, departs from common practice on purpose or sets a new
  rule comes with a docs change there, on a branch of the same name. Nothing here links to it.
- Design for a solid, plain foundation: small cohesive modules with one reason to change, composition over
  inheritance, `Protocol`s at the seams that really vary (sources, encoders, transports), dependencies passed in rather
  than reached for, domain logic kept apart from the CLI, HTTP, filesystem and subprocesses, data as typed models,
  errors as exceptions with a clear type. And no more than that: no abstraction with a single implementation and no
  prospect of a second, no pattern for its own sake, no layer that only forwards calls. Several modules are over 2000
  lines (`control.py`, `cli.py`, `supervisor.py`, `control_cli.py`): do not grow them; split along the lines the
  architecture docs draw when a change touches them.

## This repository is public

Nothing private goes into a commit, a commit message, a PR, an issue, a comment or a release note here: no local
paths (a home folder or a user name in a path), no names of or links to private repositories, issues or documents,
no private hosts or personal e-mail addresses, no mention of private client applications.

- `scripts/check-public.py` finds them. It reads extra private terms from `~/.config/vcam/private-terms` (never
  committed). A line that must stay can carry the marker `public-ok`.
- Git hooks run it on every commit, commit message and push: run `git config core.hooksPath .githooks` once per
  clone. `scripts/preflight.sh` runs it as its `public` step. CI runs it on every PR, drafts included
  (`public-check.yml`: built-in checks only, plus the PR title and description).
- Claude Code runs it before any `gh` command that publishes text here (`.claude/settings.json` hook). Write PR and
  issue text to a file and pass it with `--body-file`, so the check sees it.
- A leak already pushed is reported to the maintainer, not fixed by rewriting history.

## Docs

`docs/` describes what has shipped, for users of the engine. Designs not built yet go in `docs/proposals/`; decisions
and architecture go in the docs repository above. Backlog, plans and task lists live only in GitHub issues (one milestone per release), never in files.

A change that adds a stream setting fills in its row of the "Media paths" table in `docs/camera-model.md` for every
path, and a path that cannot do it refuses the setting with a message that names it.

## Ask before

Merging, tagging or publishing a release, pushing images to Docker Hub, closing an issue by hand, changing CI or
secrets.
