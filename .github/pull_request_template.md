## Summary

Describe what this PR changes and why, for a reader who has not seen the issue.

## Linked issue

Closes #<issue-number>

<!-- Required. "Closes #N" for the issue this PR finishes, "Refs #N" when it delivers only part of it (then say
     what is left). One line per issue. Only a change with no issue at all (repository setup, a dependency bump)
     writes "None:" and the reason. -->


## How to try it

<!-- The commands that show the change: a config, `vcam run …`, a client command or an API call. -->

## Test report

| Kind           | What ran                                               | Result |
| -------------- | ------------------------------------------------------ | ------ |
| Non-regression | `scripts/preflight.sh` (lint, types, full test suite)  |        |
| New behaviour  | New or changed tests, by name                          |        |
| Live           | `--live` (RTSP with ffmpeg), when streaming changes    |        |
| Image          | `--docker` (build and smoke), when the image changes   |        |
| Deployment     | The scenario on a running engine, and what was checked |        |
| Recovery       | Source lost, restart, bad input (when relevant)        |        |
| Performance    | Numbers: CPU, memory, latency, streams (when relevant) |        |

<details><summary>Preflight summary</summary>

<!-- Paste the Markdown summary scripts/preflight.sh prints. -->

</details>

## Checklist

- [ ] Scope is focused and aligned with project direction.
- [ ] Tests added/updated for behavior changes.
- [ ] Documentation updated for user-facing changes.
- [ ] No unrelated refactors included.
- [ ] Backward compatibility impact is explained (if any).

## Not tested

<!-- What no run above covers. -->
