# Local Markdown issue tracker

Use one directory per feature under `docs/agents/tasks/<feature>/`.
Choose a short, hyphenated feature name.

- Publish the spec as `spec.md` and each ticket as `issues/NN-<slug>.md`.
- Number tickets from `01` in dependency order. List blockers near the top
  using `Blocked by: 01, 02` when applicable.
- Record `Status:` near the top using the [triage labels](triage-labels.md).
- Append discussion under `## Comments`.
- Fetch a ticket by path or by feature and number.

## Wayfinder

Keep notes, decisions, and open questions in `map.md` in the feature directory.
For each question, create a numbered ticket in `issues/` with a `Type:` of
`research`, `prototype`, `grilling`, or `task`.

For Wayfinder tickets, use `Status: open`, `Status: claimed`, or `Status: resolved`.
Claim the lowest-numbered open ticket whose blockers are all resolved before
starting work. Append the answer under `## Answer`, mark the ticket resolved,
and add a summary and link under `## Decisions so far` in `map.md`.
