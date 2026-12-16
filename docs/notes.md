# Notes



System: Working Capital Risk Scoring

## EDA
- Why do we have duplicates? 
    - Different source_system?
    - Application with new data
- Negative values
- Strange values
    - notes >> categories
        - Business team has categories for notes
        - Data entry - unverified      >> reject, problem
        - Follow up next quarter       >> postponed
        - Duplicate submission?        >> check and remove?
        - Client requested rush review >> priority queue
        - Referred by partner channel  >> loyal, 
    - NA, null, n/a
    - tax_id different notations
    - application_id: -DUP postfix
- Other notes
    - Only Spain?
    - Other regions of Spain?

## DE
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

## versioning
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


## Data modeling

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

## Tables

- companies
    - tax_id
    - name
    - incorporation_date
- company_details
    - employees
    - average_revenue
- applications
    - company_id
    - tax_id
    - employees
    - average_revenue
    - requested_amount

---

# Decisions

## Data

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
    - Referred by partner channel     
        - Can be used for business stats
    - Duplicate submission?           
        - Has FP, we'll ignore this
    - Client requested rush review 
        - If we'll fail to score, we need to send alert   
    - Follow up next quarter          
        - We need to ask business how do they work with this
    - Data entry - unverified 
        - We'll drop for reference dataset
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
    - 

### Questions:

- notes category `Follow up next quarter`: We need to ask business how do they work with this
- 12 rows have wrong annual_revenue scale
- 9 rows have negative annual_ebitda and pass with low_risk. Should we take this into account in a model or in a code?
- We have 

- scripts: ingestion
    - company
        - company_name, 
        - tax_id, 
        - incorporation_date
        - For what: Reply only for known companies
- API
    - /apply endpoint will 
        - upsert company data (employees, average_revenue)
        - append application
        - save scoring result
    - /company








