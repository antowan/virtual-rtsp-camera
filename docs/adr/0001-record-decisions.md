# 0001. Record decisions, and let them prevail over generic advice

- Status: accepted
- Date: 2026-12-11

## Context

Changes here are built and reviewed with the help of general-purpose review tools and guidelines. Their advice is
the average of many projects: usually right, sometimes wrong for this one. Without a written record, a choice made on
purpose is "fixed" by the next review, and the architecture drifts one reasonable-looking change at a time.

## Decision

- Decisions that shape the code, and every deliberate departure from a common practice or a review's
  recommendation, are recorded in `docs/adr/` in the pull request that makes them.
- A review finding that contradicts an accepted record is not a finding. To change the decision, a new record
  supersedes the old one, in its own pull request or in the one that needs the change.
- The architecture is described in `docs/architecture/` with diagrams (Mermaid: components, classes, sequences,
  states) kept in step with the code: a change that alters the structure updates them.

## Consequences

Reviews check a change against the records and the architecture as well as against general practice. A record costs
a few minutes per decision; the gain is that decisions are not silently undone. Records that no longer hold are
superseded, not left stale.
