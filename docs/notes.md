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
        - Drop for the dataset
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


- application_id,
- company_name,
- tax_id,
- sector,
- region,
- incorporation_date,
- annual_ebitda,
- source_system,

Model features: >> data_mart
- annual_revenue,
- employees,
- requested_amount,

Important features: >> data_mart
- notes

### Tables

- companies
    - id: bigint
    - tax_id: uniq
    - name
    - incorporation_date
    - region_id
    - sector_id
- company_details
    - id: bigint
    - timestamp
    - employees
    - average_revenue
    - average_ebitda
- regions
    - id: bigint
    - name: uniq
    - ine_community_code: char(2) uniq
- sector
    - id: bigint
    - name
    - cnae_code
- applications
    - id: bigint
    - uuid: uuidv7
    - company_id
    - timestamp
    - requested_amount
    - fast_review_required: bool
    - referred_by_partner_channel: bool
    - source_system: str
- application_details
    - id: bigint
    - uuid: uuidv7
    - application_id
    - employees
    - average_revenue
    - average_ebitda
    - company_region_id
    - source_system
- scoring_results
    - id: bigint
    - uuid: uuidv7
    - application_id
    - score
    - error
    - error_message
    - model_serving_id
- models
    - id: bigint
    - version    
    - name
- model_details
    - id: bigint
    - model_id
    - params: jsonb
- model_servings
    - id: bigint
    - model_detail_id
    - timestamp 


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
            - score
            - error
        - workflow
            - append application
            - save scoring result
    - /company
        - full workflow with companies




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









