# Decision records

Each file records one decision that shapes how this project is built: what was decided, why, and what it costs. They
are the project's source of truth. When a review, a linter or a general guideline (a skill, a style guide, a common
practice) recommends something a record here rules out, the record wins: cite it and move on. To change a decision,
write a new record that supersedes the old one; never edit an accepted record's decision.

Write a record when a change:

- chooses one structure, pattern, library or protocol over a reasonable alternative;
- deliberately departs from a common practice or from a review's recommendation;
- sets a rule later changes must follow (a boundary between modules, an error policy, a naming scheme).

Visual and wording rules go in `DESIGN.md` / `PRODUCT.md` where they exist; a record is still needed when the reason
is not obvious from the rule.

Name files `NNNN-short-title.md`, numbered in order, with this template:

```markdown
# NNNN. Title in the imperative

- Status: proposed | accepted | superseded by NNNN
- Date: YYYY-MM-DD
- Pull request: #N

## Context

What forces the decision: the problem, constraints, and what a reviewer or a common practice would suggest.

## Decision

What we do, stated so a reviewer can check a change against it.

## Consequences

What gets easier, what gets harder, and what would make us revisit it.
```

| Record                                                                                       | Status   |
| -------------------------------------------------------------------------------------------- | -------- |
| [0001. Record decisions, and let them prevail over generic advice](0001-record-decisions.md) | accepted |
