# Generate reference dataset 0.0.1

Status: ready-for-human

Implement the [reference dataset specification](../spec.md) in
`src/dataset/generate.py`. Test the cleaning rules on synthetic applications
and verify the row count, reproducibility and SHA-256 against the local export.

## Comments

Generated 139 rows from 196 source rows. The regression tests cover duplicate
handling, cleaning, column preservation and reproducible output.
