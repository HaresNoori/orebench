# Results tools

Three small scripts for the files in `results_v0.1/`. Python 3.10 or newer, no extra packages, no network.

## Results table
One row per model and judge, with item counts in every cell. Overall, by category and by difficulty. Formats: `md`, `csv`, `json`.

sh:

    python3 scripts/results_table.py results_v0.1/scores*.csv

PowerShell 5.1:

    python scripts\results_table.py results_v0.1\scores*.csv

## Run check
Confirms a finished run is complete and consistent with the items. Exit code 0 is clean. Add `--category FIN` for a run limited to one category.

sh:

    python3 scripts/check_run.py results_v0.1

PowerShell 5.1:

    python scripts\check_run.py results_v0.1

## Reproducibility manifest
Records SHA-256 hashes of the items and result files, item counts per category and the versions in use. Line endings are normalised first, so Linux and Windows give the same manifest. `--verify` lists every file that has changed.

sh:

    python3 scripts/repro_manifest.py results_v0.1 --write
    python3 scripts/repro_manifest.py results_v0.1 --verify

PowerShell 5.1:

    python scripts\repro_manifest.py results_v0.1 --write
    python scripts\repro_manifest.py results_v0.1 --verify
