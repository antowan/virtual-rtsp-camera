# Contributing

Thanks for your interest in improving `virtual-rtsp-camera`.

This project is maintained in limited spare time. Contributions are welcome, but we keep scope intentionally narrow to preserve maintainability.

## Before opening a pull request

1. For non-trivial changes, open an issue first and wait for maintainer feedback.
2. Keep changes focused and small.
3. Follow existing project structure and style.

## What is likely to be accepted

- Bug fixes with clear reproduction steps.
- Documentation improvements tied to current behavior.
- Tests that improve confidence without broad refactors.
- Small, scoped enhancements aligned with the roadmap.

## What is likely to be declined

- Large feature drops without prior discussion.
- Breaking API/CLI changes without strong justification.
- Broad refactors not tied to a user-facing issue.
- Changes that significantly increase maintenance cost.

## Development

```bash
uv sync
uv run pytest
```

If your change affects behavior, update docs and tests in the same pull request.

### Check locally before you push

Run the checks CI runs, on your machine, before you push or open a pull
request:

```bash
scripts/preflight.sh            # ruff, mypy and the test suite
scripts/preflight.sh --live     # ... plus the live RTSP checks (needs ffmpeg)
scripts/preflight.sh --docker   # ... plus the Docker image and its smoke tests
```

It stops early if another engine holds port 8554 or 9997, which would make
the engine tests fail for reasons unrelated to your change; stop that engine,
or add `--in-docker` to run the test suite in the image's `test` stage, on
Linux with its own ports. It ends with a Markdown summary: paste it into the
pull request.

### What CI runs, and when

CI runs where a local check cannot stand in, and the expensive jobs run when
a release needs them:

| When | What runs |
|---|---|
| Pull request, ready for review (not a draft, not only docs) | lint, mypy, tests on Ubuntu (Python 3.11–3.15), live RTSP checks |
| Pull request that changes the image (`Dockerfile`, `docker/`, its scripts) | Docker build, smoke tests and vulnerability scan (`docker.yml`) |
| Tag `vX.Y.Z` (`release.yml`) | tests on Ubuntu and macOS, wheel, Docker smoke tests, multi-arch image push, GitHub Release |
| On demand (Actions ▸ Run workflow) | CI with "Also test on macOS"; Docker, optionally pushing `konekuto/vcam:main` |

A merge to `main` runs no CI: the pull request was checked, and the release
checks again. Run `scripts/preflight.sh --docker` or start a workflow by hand
when a change touches macOS behaviour or the image.

## Pull request checklist

- Link to the issue (or explain why none is needed).
- Paste the `scripts/preflight.sh` summary.
- Include tests for behavior changes.
- Update documentation when user-facing behavior changes.
- Keep the PR narrowly scoped.

## Review and maintenance policy

- Reviews are best-effort and may take time.
- Maintainer may close or defer items outside the roadmap.
- Inactive PRs/issues may be marked stale and eventually closed.
