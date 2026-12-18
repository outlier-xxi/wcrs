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

Data issues:
- [CRITICAL] After cleaning we don't have data that prototype scores as high_risk, only low_risk. Before cleaning we had data with high_risk scores. We need to notify about this immediately.
- [WARNING] 12 annual_ebitda has anomaly values. Further data investigation needed.
- 9 rows have negative annual_ebitda and pass with low_risk. Should we take this into account in a model or in a code?
- region: We need to standardize region to one of postal code, INE (CODAUTO), ISO 3166-2:ES. And keep in mind that we can go world wide.

Business workflow:
- Notes category `Follow up next quarter`: We need to ask business how do they work with this

