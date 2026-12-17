# Reference dataset 0.0.1

Run `uv run python src/dataset/generate.py` from the repository root with
`data/raw_applications.csv` in place. The command replaces two local files in
`data/dataset/0.0.1/`.

- `dataset.jsonl` contains one application per line, sorted by application ID.
- `stats.json` records `version`, `row_count` and `sha256` of the exact JSONL bytes,
  including the final newline.

Override any default with `--version`, `--data-dir` or `--csv-filename`.
The following command reads `exports/applications.csv` and writes both files
under `exports/dataset/0.0.2/`.

```bash
uv run python src/dataset/generate.py --version 0.0.2 --data-dir exports --csv-filename applications.csv
```

Apply the [EDA decisions](../../../notes.md#data-eda-results) and retain all source columns.
Keep original applications, remove repeated IDs and `-DUP` copies, and preserve
the `Duplicate submission?` note. Normalize tax IDs to uppercase ASCII letters
and digits. Use ISO dates, JSON numbers and JSON null for missing fields.

Use the six region names from the [EDA notebook](../../../../notebooks/eda.ipynb),
including `Catalunya` for `Cataluna`. Normalize sector casing and whitespace,
preserve `IT` and expand `manuf.` and `mfg` to `Manufacturing`. Keep distinct
activities such as `Retail`, `Retail Trade` and `Retail / Wholesale` separate.

Exclude missing or nonpositive employee counts, RAW-0042, the eight applications
with uncertain revenue units and all unverified entries. Correct the four listed
revenues before filtering. RAW-0049 is unverified, so three corrections remain
among the 139 eligible applications in the current export.
