# 02 — Start async FastAPI with Granian

Status: ready-for-human
Blocked by: 01

Run all three API groups in a single deployable service. See the [service API specification](../spec.md#api-boundaries).

## Acceptance criteria

- [x] Use uv-managed dependencies, one Granian worker per container and separate routers and OpenAPI documentation for Business, Scoring and Operational APIs.
- [x] Manage the async PostgreSQL connection pool through application lifespan. Use the existing Pydantic settings and application role. Configure pool acquisition, statement, model and HTTP budgets from the spec.
- [x] Start the API in Compose after a successful migration. Preserve the existing migration job and nonroot image execution. Exclude credentials from output.

## Verification

Check local and container startup, clean shutdown, configuration overrides, migration failure and the three OpenAPI surfaces. Confirm that the API uses the application role.

## Comments

The FastAPI service and Granian entrypoint live in [app.py](../../../../../src/api/app.py) and [__main__.py](../../../../../src/api/__main__.py), with separate [business](../../../../../src/api/routers/business.py), [scoring](../../../../../src/api/routers/scoring.py), and [operational](../../../../../src/api/routers/operational.py) routers, [engine.py](../../../../../src/db/engine.py), [settings.py](../../../../../src/common/settings.py), [Dockerfile](../../../../../Dockerfile), and [compose.yaml](../../../../../compose.yaml). Verified by [test_api_runtime.py](../../../../../tests/test_api_runtime.py), [test_db_engine.py](../../../../../tests/test_db_engine.py), and [test_settings.py](../../../../../tests/test_settings.py).
