# Batch 16 Python Task 7: Source File Validation, Cleansing & Transformation

Validates daily pharmacy order CSVs, cleanses them with pandas, quarantines rows that
break business rules and loads valid rows into `stg_clean_pharmacy_orders`.

## Setup
1. `pip install -r requirements.txt`
2. Copy `config/settings.example.ini` to `config/settings.ini` and set your database password.
3. Place CSV files in `data/incoming/`.

## Run
`python src/validate_clean_transform.py`

## Outputs
- `output/quarantined_orders.csv`: rows that failed a rule, with `rejection_reason`
- `data/archive/`: processed files
- `data/rejected/`: files that failed the size or header check
- `logs/validate_clean_transform_<timestamp>.log`

## Expected result for the sample files
7 source rows = 3 loaded + 2 quarantined + 1 duplicate + 1 cancelled
