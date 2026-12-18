# Database

## Overview

```mermaid
erDiagram
    regions ||..o{ companies : ""
    sectors ||..o{ companies : ""
    companies ||..o{ company_details : ""
    company_details ||..o{ scoring_submissions : ""
    scoring_submissions ||..o{ scoring_results : ""
    models ||..o{ model_versions : ""
    model_versions ||..o{ model_deployments : ""
    model_deployments ||..o{ scoring_results : ""
```

These diagrams follow the [PostgreSQL table definitions](../src/db/models.py).
PK marks a primary key, FK a foreign key and UK a single-column unique key.
All monetary amounts use `numeric(18, 2)`.

## Scoring tables

Each submission uses one financial snapshot from the [business tables](#business-tables).
Each result records one attempt and the model deployment used for that attempt.
A submission can have at most one successful live result.

```mermaid
erDiagram
    models ||..o{ model_versions : has
    model_versions ||..o{ model_deployments : "is deployed through"
    model_deployments ||..o{ scoring_results : produces
    company_details ||..o{ scoring_submissions : "supplies figures for"
    scoring_submissions ||..o{ scoring_results : "has attempts"

    models {
        bigint id PK
        uuid uuid UK
        timestamptz created_at
        text name UK
        text family
    }

    model_versions {
        bigint id PK
        bigint model_id FK
        uuid version UK
        text implementation
        text code_version
        jsonb params
        text artifact_uri "nullable"
        bytea artifact_hash
        text artifact_format
        text training_dataset_version
        timestamptz created_at
    }

    model_deployments {
        bigint id PK
        uuid uuid UK
        bigint model_version_id FK
        timestamptz deployed_at
    }

    company_details {
        bigint id PK
    }

    scoring_submissions {
        bigint id PK
        uuid uuid UK
        varchar external_application_id
        bigint company_details_id FK
        timestamptz created_at
        uuid idempotency_key
        bytea request_hash
        numeric requested_amount
        char(3) currency
        boolean fast_review_required
        boolean referred_by_partner_channel
        text source_system
    }

    scoring_results {
        bigint id PK
        uuid uuid UK
        timestamptz created_at
        bigint scoring_submission_id FK
        bigint model_deployment_id FK
        text execution_mode
        float8 risk_score "nullable"
        varchar risk_label "nullable"
        text status
        text error_code "nullable"
        text error_message "nullable"
        integer latency_ms
    }
```

The pair `(source_system, external_application_id)` identifies an application
across reassessments. Each reassessment creates a new submission.
The unique pair `(source_system, idempotency_key)` identifies a submission
across retries.

## Business tables

Each company belongs to one region and one sector. Each row in `company_details`
captures the company's financial figures and employee count as of `effective_at`.

```mermaid
erDiagram
    regions ||..o{ companies : "is home to"
    sectors ||..o{ companies : classifies
    companies ||..o{ company_details : "has snapshots"

    regions {
        bigint id PK
        text name UK
        char(2) ine_community_code UK
    }

    sectors {
        bigint id PK
        text name UK
        varchar(4) nace_code UK
    }

    companies {
        bigint id PK
        uuid uuid UK
        text tax_id UK
        timestamptz created_at
        timestamptz modified_at
        text name
        date incorporation_date "nullable"
        bigint region_id FK
        bigint sector_id FK
    }

    company_details {
        bigint id PK
        uuid uuid UK
        bigint company_id FK
        timestamptz created_at
        timestamptz effective_at
        integer employees
        numeric annual_revenue
        numeric annual_ebitda "nullable"
        char(3) currency
        text source
    }
```

For snapshots with `source = 'seed_data'`, the pair `(company_id, effective_at)`
is unique.
