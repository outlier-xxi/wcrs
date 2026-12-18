# Contracts

Overview of where data, model, and API contracts are defined in this repository.

```mermaid
flowchart LR
    CSV["Raw CSV"] --> DS["Dataset & seed pipeline"]
    DS -->|"Data contracts"| PG[("PostgreSQL")]
    DS -->|"Data contracts"| ART["Reference profiles & baselines"]
    ART --> MON["Drift monitor"]
    MON -->|"Read-only queries"| PG
    C["Client"] -->|"API contracts"| API["FastAPI"]
    API <--> PG
    API -->|"Model contracts"| RM["RiskModel"]
    RM --> API
    MON --> OPS["Monitor /health/* & /metrics"]
```

## Data Contracts

- **Database schema & invariants:** [src/db/models.py](../src/db/models.py) defines SQLAlchemy Core PostgreSQL tables (`regions`, `sectors`, `companies`, `company_details`, `scoring_submissions`, `models`, `model_versions`, `model_deployments`, `scoring_results`) and check/unique constraints (UUIDv7 checks, `positive_employees`, `positive_request`, `snapshot_currency`, `application_currency`, `request_sha256`, `artifact_sha256`, `scoring_outcome`, `uq_live_success`, `uq_seed_snapshot`). Applied via Alembic migrations in [migrations/versions/](../migrations/versions/).
- **Reference dataset & seed data:** [src/dataset/generate.py](../src/dataset/generate.py) cleans and normalizes raw CSV rows into versioned `data/dataset/<version>/dataset.jsonl` and `stats.json`; [src/dataset/generate_seed_data.py](../src/dataset/generate_seed_data.py) validates rows via `SeedRow` and writes seed JSONL files under [migrations/seed_data/](../migrations/seed_data/); [src/monitoring/manifest.py](../src/monitoring/manifest.py) verifies dataset manifest checksums (`ValidatedDatasetManifest`, `read_validated_dataset_manifest`).
- **Monitoring artifacts & features:** [src/monitoring/features.py](../src/monitoring/features.py) defines shared `FeatureObservation` and `FEATURE_DEFINITIONS`; [src/monitoring/profiles.py](../src/monitoring/profiles.py) defines `ReferenceProfile` and `FeatureProfile` (`profiles/<version>/profile.json`); [src/monitoring/baselines.py](../src/monitoring/baselines.py) defines `ModelBaseline` (`profiles/baselines/<dataset>/<model_version>.json`).

## Model Contracts

- **Scoring I/O & interface:** [src/scoring/contracts.py](../src/scoring/contracts.py) defines strict frozen Pydantic schemas (`ModelInput`, `ModelOutput`, `HeuristicParams`) and the `RiskModel` protocol (`predict(features: ModelInput) -> ModelOutput`).
- **Implementation, integrity & loading:** [src/scoring/heuristic.py](../src/scoring/heuristic.py) implements `HeuristicRiskModel`; [src/scoring/registry.py](../src/scoring/registry.py) defines `ModelImplementationSpec`, allowed implementations (`IMPLEMENTATIONS_BY_KEY`, `IMPLEMENTATIONS_BY_QUALIFIED_NAME`), canonical parameter hashing (`compute_params_digest`), integrity/compatibility loading (`verify_and_load_model_version`), and `smoke_test_model`.
- **Model cache:** [src/scoring/cache.py](../src/scoring/cache.py) provides `ModelVersionCache`.

## API Contracts

- **OpenAPI surfaces & routers:** [src/api/app.py](../src/api/app.py) serves isolated OpenAPI JSON and Swagger UI docs for Business (`/api/v1/business`), Scoring (`/api/v1/scoring`), Operational (`/health/live`, `/health/ready`, `/metrics`), and combined (`/all`, `/docs`), routed via [src/api/routers/business.py](../src/api/routers/business.py), [src/api/routers/scoring.py](../src/api/routers/scoring.py), and [src/api/routers/operational.py](../src/api/routers/operational.py).
- **Shared wire types:** [src/api/schemas.py](../src/api/schemas.py) (`StrictRequestModel`, `SourceSystem`, `UtcDatetime`, `UtcAwareDatetime`, `ErrorResponse`, `ErrorDetail`), [src/api/money.py](../src/api/money.py) (`EurAmount`, `PositiveEurAmount`, `EurOutputAmount`, `CurrencyCode`, EUR-only `require_eur`), and [src/api/pagination.py](../src/api/pagination.py) (`PaginationParams`, `Page[ItemT]`, opaque cursor tokens).
- **Error contract & tracing:** [src/api/errors.py](../src/api/errors.py) (`ErrorCode`, `ERROR_CATALOGUE`, `ApiError`, `X-Request-ID` via `RequestIDMiddleware`, and sanitized validation error translation).
- **Endpoint request/response schemas:**
  - Companies & lookups: [src/api/companies.py](../src/api/companies.py)
  - Company financial snapshots: [src/api/company_details.py](../src/api/company_details.py)
  - Scoring submissions & idempotency: [src/api/scoring_submissions.py](../src/api/scoring_submissions.py)
  - Scoring results: [src/api/scoring_results.py](../src/api/scoring_results.py)
  - Raw predictions: [src/api/predictions.py](../src/api/predictions.py)
  - Model & version registry: [src/api/registry.py](../src/api/registry.py)
  - Model deployments: [src/api/deployments.py](../src/api/deployments.py)
- **Drift monitor HTTP surface:** [src/monitoring/app.py](../src/monitoring/app.py) exposes `/health/live`, `/health/ready`, and `/metrics`.
