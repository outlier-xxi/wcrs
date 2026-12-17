# Define scoring model contracts

Status: ready-for-human

Implement the [model contracts](../spec.md) in `src/scoring/contracts.py`.
Test validation and compatibility with the prototype. Keep the tests independent
of local data files.

## Comments

Implemented the [contracts](../../../../../src/scoring/contracts.py) with
[tests](../../../../../tests/test_model_contracts.py) for validation and both
prototype thresholds. A separate local check preserved the prototype's labels
on all 139 Applications in reference dataset 0.0.1.
