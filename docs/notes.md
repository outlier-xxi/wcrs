# Notes

System: Working Capital Risk Scoring


---

# Decisions

## Data. EDA results

- Missing values:
    - Different tags for missed values: NA, null, n/a
- Missing values critical for our model:
    - employees: 22 
        - we will drop them for reference dataset
- Duplicated values - we will drop them from reference dataset
    - 4 duplicates by application_id
    - 12 `-DUP` duplicates
    - 20 FP for "Duplicate submission?" note
        - We will ignore this note
- tax_id
    - Unnormalized values
    - It's a persistent uniq company tax registry id (NIF/CIF)
- notes
    - 5 categories, it's a workflow flags
    - Referred by partner channel  >> Can be used for business stats
    - Duplicate submission?        >> Ignore. Has FP, we'll ignore this
    - Client requested rush review >> If we'll fail to score, we need to send alert   
    - Follow up next quarter       >> We need to ask business how do they work with this
    - Data entry - unverified      >> Drop. We'll drop from dataset
- incorporation_date
    - Has different format ISO and Spanish
    - Missing values
- employees
    - Negative values
    - Zero values
    - Missing values
    - RAW-0042: very large value 50K, also ebitda < revenue, probably a bad data
        - Drop from the dataset
- annual_revenue
    - Rows with wrong scale
        - Wrong scale. Have annual_ebitda. 
            - We'll multiply by 1k
            - RAW-0043 (L3) — rev = 3,225.09, ebitda = 283,735.34 → 8.8% margin at ×1,000
            - RAW-0049 (L169) — rev = 2,222.81, ebitda = 307,666.57 → 13.8% margin at ×1,000
            - RAW-0086 (L150) — rev = 4,866.72, ebitda = 243,595.55 → 5.0% margin at ×1,000
            - RAW-0155 (L66) — rev = 1,688.95, ebitda = 97,342.88 → 5.8% margin at ×1,000
        - Missing annual_ebitda (8 rows — cannot confirm via EBITDA)
            - We'll drop these rows for the dataset
            - RAW-0009 (L145) — ebitda = n/a
            - RAW-0013 (L12) — ebitda = null
            - RAW-0075 (L55) — ebitda = n/a
            - RAW-0081 (L155) — ebitda = null
            - RAW-0084 (L103) — ebitda = NA
            - RAW-0087 (L75) — ebitda = ""
            - RAW-0127 (L136) — ebitda = n/a
            - RAW-0146 (L79) — ebitda = n/a

## Data. Modeling

### Tables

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
        - source        : seed_data, internal, application
- regions: 
    - columns
        - id                : bigint
        - name              : uniq notnull
        - ine_community_code: char(2) uniq notnull, INE community code (CODAUTO)
- sectors
    - columns
        - id       : bigint
        - name     : uniq notnull
        - cnae_code: uniq, notnull, INE CNAE code
- applications: append-only
    - columns
        - id                         : bigint
        - uuid                       : uuidv7 not null uniq, on server
        - external_application_id    : varchar, "RAW-XXXX-XXX"
        - company_details_id         : fk
        - created_at                 : timestamptz UTC TZ
        - idempotency_key            : uuidv7 notnull, on client
        - request_hash               : bytea sha-256 of request
        - requested_amount           : not null numeric(18,2) > 0 
        - currency                   : CHAR(3) ISO 4217
        - fast_review_required       : bool not null default false
        - referred_by_partner_channel: bool not null default false
        - source_system              : str, not null
    - constraints
        - uniq (source_system, external_application_id)
        - uniq (source_system, idempotency_key)
    - notes
        - We'll support applications only via API
- scoring_results: Append only
    - columns
        - id: bigint
        - uuid: uuidv7 uniq nonnull
        - created_at: timestamptz UTC TZ
        - application_id: fk not null
        - model_deployment_id: fk not null
        - execution_mode: live, shadow, replay
        - risk_score: double precision nullable
        - risk_label: varchar, nullable
        - status: not null, values: success, error
        - error_code: not null
        - error_message: nullable
        - latency_ms: integer nonnegative not null
    - constraints
        - uniq application_id where execution_mode = live and status = success
            - Single successful live scoring per application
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

## scripts 
    - seed data creation
    - dataset creation
    - ingestion
    - company
        - company_name, 
        - tax_id, 
        - incorporation_date
        - Referred by partner channel
        - For what: Reply only for known companies
## API
    - /apply endpoint will 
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
            - append application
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


---


## DE sketch
    - Required
        - Applications, the decisions/scores produced for them
    - unnormalized data
    - Bind dataset with model version, since model was trained on this dataset
    - Keep file hash some where
    - Keep raw in PG table
        - file hash
        - hash of data
        - features >> data_mart
    - Code to load data
    - Other tables
        - 

## Versioning sketch
    - Class for model with version
    - How to version data?
    - Data set from data with     


## API
    - call model with specific version

## Monitoring
    - Features drift
        - annual_revenue
        - employees
        - requested_amount
        - metrics
            - PSI >0.25 => drift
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









