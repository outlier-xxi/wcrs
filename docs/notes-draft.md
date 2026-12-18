# Notes

System: Working Capital Risk Scoring


# Decisions

## Data analysis

- notebooks/eda_raw.ipynb     - Raw data analysis
- notebooks/eda_dataset.ipynb - Cleaned dataset analysis

### Missing values
    - Different tags for missed values: NA, null, n/a
    - Missing values critical for our model:
        - employees: 22 
            - we will drop them for reference dataset

### Duplicated rows 
    - we will drop them from reference dataset
        - 4 duplicates by application_id
        - 12 `-DUP` duplicates
        - 20 FP for "Duplicate submission?" note
            - We will ignore this note
### Features
- tax_id
    - Unnormalized values => normalization
    - It's a persistent uniq company tax registry id (NIF/CIF)
- notes
    - 5 categories, it's a workflow flags
    - Referred by partner channel  >> Can be used for business stats
    - Duplicate submission?        >> Ignore. Has false-positives, we'll ignore this note
    - Client requested rush review >> If we'll fail to score, we need to send alert   
    - Follow up next quarter       >> We need to ask business how do they work with this
    - Data entry - unverified      >> Drop. We'll drop from dataset
- incorporation_date
    - Has different format ISO and Spanish
    - Has missing values
- employees
    - Negative values, Zero values, Missing values >> drop
    - RAW-0042: very large value 50K, also `EBITDA < revenue` >> Drop from the dataset
- annual_revenue
    - Wrong scale.  
        - We have annual_ebitda, so we suggest these are typos, we'll multiply by 1k
        - IDs
            - RAW-0043 (L3)   — rev = 3,225.09, ebitda = 283,735.34 → 8.8% margin at ×1,000
            - RAW-0049 (L169) — rev = 2,222.81, ebitda = 307,666.57 → 13.8% margin at ×1,000
            - RAW-0086 (L150) — rev = 4,866.72, ebitda = 243,595.55 → 5.0% margin at ×1,000
            - RAW-0155 (L66)  — rev = 1,688.95, ebitda = 97,342.88 → 5.8% margin at ×1,000
    - Wrong scale. Missing annual_ebitda (8 rows — cannot confirm via EBITDA)
        - We'll drop these rows for the dataset
        - IDs
            - RAW-0009 (L145) — ebitda = n/a
            - RAW-0013 (L12) — ebitda = null
            - RAW-0075 (L55) — ebitda = n/a
            - RAW-0081 (L155) — ebitda = null
            - RAW-0084 (L103) — ebitda = NA
            - RAW-0087 (L75) — ebitda = ""
            - RAW-0127 (L136) — ebitda = n/a
            - RAW-0146 (L79) — ebitda = n/a

### EDA results:

- [CRITICAL] After cleaning we don't have data that prototype scores as high_risk, only low_risk. Before cleaning we had data with high_risk scores. We need to notify about this immediately.

## Data. Modeling

### Tables

#### Business

This data is out of scope of our solution, but we need ingest the business data somehow. We use scoring_submissions instead of applications, for simplicity and lending system should own applications.
- Alembic migrations will fill with seed data these tables:
    - companies, company_details
    - regions, sectors

```text
- companies: mutable
    - columns
        - id                : bigint
        - tax_id            : uniq, notnull
        - created_at        : timestamptz UTC TZ
        - modified_at       : timestamptz UTC TZ
        - name              : notnull
        - incorporation_date: date
        - region_id         : fk
        - sector_id         : fk
- company_details: append-only
    - columns
        - id            : bigint
        - company_id    : fk
        - created_at    : timestamptz UTC TZ
        - effective_at  : timestamptz UTC TZ
        - employees     : integer not null >0
        - annual_revenue: numeric(18,2)
            - Can be negative, we will check in scoring
        - annual_ebitda : numeric(18,2)
            - Can be negative, we will check in scoring
        - currency      : CHAR(3) ISO 4217
        - source        : seed_data, internal
- regions: 
    - columns
        - id                : bigint
        - name              : uniq not null
        - ine_community_code: char(2) uniq not null, INE community code (CODAUTO)
- sectors
    - columns
        - id       : bigint
        - name     : uniq not null
        - nace_code: varchar(4) uniq, not null, NACE Rev. 2.1 / CNAE-2025 code
            - We'll merge some sectors for now and just use NACE w/o Spanish sublevels
```

#### Scoring service

```text
- scoring_submissions: append-only
    - columns
        - id                         : bigint
        - uuid                       : uuidv7 not null uniq, on server
        - external_application_id    : varchar not null, "RAW-XXXX"
        - company_details_id         : fk
        - created_at                 : timestamptz UTC TZ
        - idempotency_key            : uuidv7 not null, on client
        - request_hash               : bytea sha-256 of request
        - requested_amount           : not null numeric(18,2) > 0 
        - currency                   : CHAR(3) ISO 4217
        - fast_review_required       : bool not null default false
        - referred_by_partner_channel: bool not null default false
        - source_system              : str, not null
    - constraints
        - UNIQUE (source_system, idempotency_key)
    - notes
        - We'll support submissions only via API
- scoring_results: Append only
    - columns
        - id: bigint
        - uuid: uuidv7 uniq nonnull
        - created_at: timestamptz UTC TZ
        - scoring_submission_id: fk not null
        - model_deployment_id: fk not null
        - execution_mode: live, shadow, replay
        - risk_score: double precision nullable
        - risk_label: varchar, nullable
        - status: not null, values: success, error
        - error_code: not null
        - error_message: nullable
        - latency_ms: integer nonnegative not null
    - constraints
        - uniq scoring_submission_id where execution_mode = live and status = success
            - Single successful live scoring per submission
- models: append-only
    - id        : bigint
    - created_at: timestamptz UTC time
    - name      : text not null
    - family    : text not null
- model_versions: append-only
    - id                      : bigint
    - model_id                : fk
    - version                 : uuidv7 not null uniq
    - implementation          : text not null, python class name
    - code_version            : text not null, git commit sha
    - params                  : jsonb not null
    - artifact_uri            : text nullable, 
    - artifact_hash           : bytea sha-256 of params or external artifact 
    - artifact_format         : text
    - training_dataset_version: not null
        - For seed data we'll assign version 
    - created_at              : timestamptz UTC time
- model_deployments: append-only
    - id: bigint
    - model_version_id
    - deployed_at: timestamptz UTC time
```

## scripts 

- dataset creation
- seed data creation

## API
    - /submission
        - fields:
            - tax_id 
            - company_id
            - requested_amount
        - result:
            - risk_label: high_risk, low_risk
            - risk_score: null, float
            - error_code: 
            - error_message:
        - workflow
            - append submission
            - save scoring result
    - /company
        - full workflow with companies

## Drift monitoring

- VictoriaMetrics
- Grafana
- Features:
    - annual_revenue
    - employees
    - requested_amount
    - revenue_per_employee
    - requested_to_revenue
    - metrics
        - PSI > 0.1 med; >0.25 => high
        - KS-test (distributions equality)
        - share of drifted features
    - Business metrics
        - low risk / day
        - low risk / total 
        - ROI
        - credit amount / per user
    - FP, TP, feedback
        - credit repaid
    - Grafana dashboard
        - Infra metrics
        - Model metrics
        - Business metrics    

