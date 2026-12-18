# 02 — Start async FastAPI with Granian

Status: ready-for-agent
Blocked by: 01

Run all three API groups in a single deployable service. See the [service API specification](../spec.md#api-boundaries).

## Acceptance criteria

- [ ] Use uv-managed dependencies, one Granian worker per container and separate routers and OpenAPI documentation for Business, Scoring and Operational APIs.
- [ ] Manage the async PostgreSQL connection pool through application lifespan. Use the existing Pydantic settings and application role. Configure pool acquisition, statement, model and HTTP budgets from the spec.
- [ ] Start the API in Compose after a successful migration. Preserve the existing migration job and nonroot image execution. Exclude credentials from output.

## Verification

Check local and container startup, clean shutdown, configuration overrides, migration failure and the three OpenAPI surfaces. Confirm that the API uses the application role.

## Comments
