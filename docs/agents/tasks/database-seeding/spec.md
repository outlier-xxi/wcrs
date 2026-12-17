# PostgreSQL storage and initial data

[Compose](../../../../compose.yaml) starts PostgreSQL 18 and runs Alembic once
the database is healthy. See [setup and verification](../../../build.md#postgresql-18).

```mermaid
flowchart LR
    Region --> Company
    Sector --> Company
    Company --> Details[Company details]
    Details --> Application
    Application --> Result[Scoring result]
    Model --> Version[Model version]
    Version --> Deployment
    Deployment --> Result
```

## Initial state

The [generator](../../../../src/dataset/generate_seed_data.py) projects dataset
`0.0.1` into [JSONL files](../../../../migrations/seed_data/) before the image
build. The migration image includes the generated rows and requires no dataset
mount. See [regeneration](../../../build.md#regenerate-the-initial-seeds).

[Revision 0002](../../../../migrations/versions/0002_seed_reference_data.py)
loads six regions, five sectors, one heuristic, one model version and one
deployment. The version records training dataset version `0.0.1` and the
SHA-256 of compact, key-sorted JSON parameters. The thresholds are 40,000 EUR
per employee and 20% of revenue. [Deployment history](../../../adr/0001-record-model-deployments.md)
determines which version is live.

[Revision 0003](../../../../migrations/versions/0003_grant_application_privileges.py)
grants table privileges to the application role. Role creation stays in the
[database initializer](../../../../docker/roles.sql) so the migrator can connect.

[Revision 0004](../../../../migrations/versions/0004_seed_companies.py) resolves
INE and NACE codes to database IDs. The [loader](../../../../migrations/seed_data/companies.py)
inserts 139 companies by Tax ID and 139 EUR snapshots effective at
2025-12-31 00:00 UTC. Missing
incorporation dates and EBITDA stay null. The reporting time is a seed assumption.
Upgrading an existing database preserves company edits and inserts at most one
seed snapshot per company and effective time. Applications and scoring results
start empty. Downgrading through `0004` retains companies and snapshots because
they may predate the migration or have subsequent activity. Downgrading through
`0003` revokes the listed privileges.

| NACE Rev. 2.1 section | Reported activities | Companies |
| --- | --- | ---: |
| C | Food Manufacturing, Food & Beverage Manufacturing | 37 |
| F | Construction, Building & Construction | 25 |
| G | Retail, Retail Trade, Retail / Wholesale | 28 |
| K | IT Services, IT / Software, Information Technology | 25 |
| N | Consultancy, Business Consulting, Management Consultancy | 24 |

The seed assumes software means IT services and consultancy means professional
advice. The reference dataset retains the original activities. See the
[NACE classification](https://eur-lex.europa.eu/eli/reg_del/2023/137/oj/eng)
and [INE community codes](https://www.ine.es/daco/daco42/codmun/cod_ccaa.htm).

## Write rules

The application role can update companies and append snapshots, applications
and results. It can only read classifications and model history. The migrator
owns the schema objects. Foreign keys block removal of referenced seed rows
on downgrade.

An application has a client UUIDv7 retry key and an optional external ID.
Each is unique within the source system. A successful result has a risk label,
an optional score and no error. A failed result has an error code, an optional
message and no prediction. Only one live success per application is allowed.
