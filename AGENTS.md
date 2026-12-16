# AGENTS.md — AI Agent Guidelines & Repository Conventions

It's an MLOps project for Working Capital Risk Scoring


## 1. Workflow & Branching Strategy

- **Branch Naming:**
  - Bug fixes: `agent/fix-<issue_id>-<short-description>`
  - Features: `agent/feat-<issue_id>-<short-description>`
  - General tasks: `agent/issue-<issue_id>-<short-description>`
- **Pull Requests:**
  - Always link the originating issue in the description using GitHub keywords (e.g., `Closes #123` or `Fixes #123`).
  - Include a summary of changes, rationale, and a test plan detailing how the changes were verified.

---

## 2. Commit Conventions

Follow the [Conventional Commits](https://www.conventionalcommits.org/) specification:
- `feat(...)`: A new feature
- `fix(...)`: A bug fix
- `docs(...)`: Documentation only changes
- `test(...)`: Adding missing tests or correcting existing tests
- `refactor(...)`: Code change that neither fixes a bug nor adds a feature
- `chore(...)`: Changes to build process, tooling, or auxiliary files

---

## 3. Project Documentation & Standards

Always read and follow the project documentation in [`docs/`](./docs/) before implementing or reviewing changes:
- **Build & Package Management:** [docs/build.md](./docs/build.md) (`uv` workflow, running scripts and tests inside `.venv`)
- **Code Conventions & Database Workflow:** [docs/code-conventions.md](./docs/code-conventions.md) (Pydantic settings, `structlog`, typing, Google-style docstrings, `ruff`, SQLAlchemy Core & Alembic rules)
- **Documentation Rules:** [docs/documentation-rules.md](./docs/documentation-rules.md) (conciseness, Mermaid diagrams, relative file links)

---

## 4. Environment & Execution

- Always use Python from the `uv` `.venv` (`uv run ...`). Do not use system Python (see [docs/build.md](./docs/build.md)).
- Do not run untrusted binaries or modify root system configurations.
- Store sensitive configuration in environment variables (`.env` files must stay ignored by git).

---

## 5. Quality Gates & Verification

- **Tests First:** Always run existing tests to establish a baseline before making modifications.
- **Verification:** Before concluding your work or creating a PR, run the linter (`uv run ruff check`) and the full test suite (`uv run python -m pytest`, etc.).

## Agent skills

### Issue tracker

Track specs and issues in local Markdown under `docs/agents/tasks/<feature>/`.
Use this path in place of `.scratch/<feature>/` in skill instructions.
See [Issue tracker](docs/agents/issue-tracker.md).

### Triage labels

Use the five default [triage labels](docs/agents/triage-labels.md) in each issue’s `Status:` line.

### Domain docs

Working Capital Risk Scoring uses a single glossary and one set of architecture
decision records. See [Domain docs](docs/agents/domain.md).
