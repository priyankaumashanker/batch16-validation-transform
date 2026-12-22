# +------------------------------------------------------------------+
# | Script Name   : validate_clean_transform.py                      |
# | Objective     : Validate, cleanse and transform pharmacy order   |
# |                 CSV files and load clean rows into PostgreSQL    |
# | Created By    : Priyanka U                                       |
# | Created Date  : 22.12.2026                                       |
# | Modified By   :                                                  |
# | Modified Date :                                                  |
# +------------------------------------------------------------------+
#
# PSEUDOCODE
#  1. Read settings, create folders and start logging
#  2. Create the target table from the SQL file
#  3. Check each CSV's size and headers; move bad files to rejected
#  4. Clean text, rebate, dates and data types
#  5. Remove duplicate order_id rows (keep the last one)
#  6. Quarantine rows with invalid quantity or rebate
#  7. Filter cancelled orders and calculate gross and net amounts
#  8. Load clean rows into the database in one transaction
#  9. Archive the file and verify the row counts

# Standard library modules
import configparser
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path

# Third-party libraries for data handling and database access
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

# Repository root (one level above src/), so relative paths always work
ROOT = Path(__file__).resolve().parent.parent
TABLE = "stg_clean_pharmacy_orders"


# Reads config/settings.ini so no password or path is hard-coded
def load_config():
    config = configparser.ConfigParser(interpolation=None)
    path = ROOT / "config" / "settings.ini"
    if not config.read(path):
        raise FileNotFoundError(f"Settings file not found: {path}")
    return config


# Sends every log message to both the screen and a log file
def setup_logging(config):
    base = ROOT / config["paths"]["log_file"]
    base.parent.mkdir(parents=True, exist_ok=True)
    # Log file name: scriptname_timestamp.log
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = base.parent / f"{Path(__file__).stem}_{stamp}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(log_path, encoding="utf-8")],
    )


# Creates the database connection (PostgreSQL, or SQLite if url is set)
def get_engine(config):
    db = config["database"]
    if db.get("url"):  # SQLite fallback
        return create_engine(db["url"])
    # URL.create handles special characters in the password safely
    return create_engine(URL.create(
        "postgresql+psycopg2", username=db["user"], password=db["password"],
        host=db["host"], port=db.getint("port"), database=db["dbname"]))


# Checks the file before loading it: returns False if it must be rejected
def passes_file_gate(path, min_size, required):
    # Check 1: file size in bytes
    size = path.stat().st_size
    if size < min_size:
        logging.warning("%s rejected: size %d bytes < %d bytes minimum",
                        path.name, size, min_size)
        return False
    # Check 2: all required columns must be present
    # nrows=0 reads only the header line
    header = pd.read_csv(path, nrows=0).columns.str.strip()
    missing = [col for col in required if col not in header]
    if missing:
        logging.warning("%s rejected: missing columns %s", path.name, missing)
        return False
    return True


# Cleans the text, fills blanks, fixes dates, removes duplicates and sets types
def clean_data(path):
    logging.info("Step 4 started: Clean text, rebate, dates and data types")
    df = pd.read_csv(path, dtype=str)  # read as text, convert types later
    df.columns = df.columns.str.strip()
    # Remember the original row count for reconciliation
    source_rows = len(df)

    # Remove extra spaces and convert text to uppercase
    for col in ["order_id", "drug_code", "hcp_name", "territory", "order_status"]:
        df[col] = df[col].str.strip().str.upper()

    # A missing rebate is treated as 0
    df["rebate_pct"] = df["rebate_pct"].str.strip().replace("", None).fillna("0")

    # Two explicit formats, so day and month can never be swapped
    raw = df["order_date"].str.strip()
    iso = pd.to_datetime(raw, format="%Y-%m-%d", errors="coerce")
    dmy = pd.to_datetime(raw, format="%d/%m/%Y", errors="coerce")
    # Use the first format, and fill the gaps from the second
    dates = iso.fillna(dmy)
    if dates.isna().any():
        raise ValueError(f"Invalid order_date values: {raw[dates.isna()].tolist()}")
    df["order_date"] = dates.dt.date

    # Convert text columns to numbers
    df = df.astype({"vials_qty": "int64", "unit_price_usd": "float64",
                    "rebate_pct": "float64"})
    logging.info("Step 4 successfully completed")

    logging.info("Step 5 started: Remove duplicate order_id rows")
    # Duplicate order_id: keep the latest row and count the dropped ones
    before = len(df)
    df = df.drop_duplicates(subset="order_id", keep="last")
    duplicates = before - len(df)
    logging.info("Duplicate records dropped: %d", duplicates)
    logging.info("Step 5 successfully completed")

    return df, source_rows, duplicates


# Finds the rows that break a business rule
def find_failed_rows(df, max_rebate):
    # True/False masks that mark the rows breaking each rule
    bad_qty = df["vials_qty"] <= 0
    bad_rebate = (df["rebate_pct"] < 0) | (df["rebate_pct"] > max_rebate)

    # Build a readable rejection reason for each failed row
    reason = pd.Series("", index=df.index)
    reason[bad_qty] = "INVALID_QTY"
    reason[bad_rebate] = "REBATE_OUT_OF_RANGE"
    reason[bad_qty & bad_rebate] = "INVALID_QTY;REBATE_OUT_OF_RANGE"

    # A row fails if it breaks either rule
    failed = bad_qty | bad_rebate
    quarantined = df[failed].assign(rejection_reason=reason[failed])

    return failed, quarantined


# Removes cancelled orders and calculates the amounts for the clean rows
def prepare_clean_rows(df, failed):
    # A cancelled row that also breaks a rule is counted only as quarantined
    is_cancelled = df["order_status"] == "CANCELLED"
    cancelled = int((is_cancelled & ~failed).sum())
    logging.info("Cancelled orders filtered: %d", cancelled)

    # Clean rows are neither failed nor cancelled (~ means NOT)
    clean = df[~failed & ~is_cancelled].copy()
    # Gross = quantity x price; net = gross minus the rebate
    clean["gross_amount_usd"] = (clean["vials_qty"] * clean["unit_price_usd"]).round(2)
    clean["net_amount_usd"] = (
        clean["gross_amount_usd"] * (1 - clean["rebate_pct"] / 100)).round(2)
    return clean, cancelled


# Empties the table and inserts the clean rows
def load_to_db(engine, clean, truncate):
    # engine.begin() commits on success and rolls back on any error
    with engine.begin() as conn:
        if truncate:
            command = "DELETE FROM" if engine.dialect.name == "sqlite" else "TRUNCATE TABLE"
            conn.execute(text(f"{command} {TABLE}"))
        clean.to_sql(name=TABLE, con=conn, if_exists="append", index=False)


# Moves a file to the archive or rejected folder
def move_file(path, folder):
    shutil.move(str(path), str(folder / path.name))
    logging.info("%s moved to %s", path.name, folder.relative_to(ROOT).as_posix())


# Runs all the steps in order
def main():
    config = load_config()
    setup_logging(config)
    logging.info("Step 1 started: Read settings, create folders and start logging")

    # Build full folder paths and create any missing folders
    paths = config["paths"]
    incoming = ROOT / paths["incoming_dir"]
    archive = ROOT / paths["archive_dir"]
    rejected = ROOT / paths["rejected_dir"]
    quarantine_csv = ROOT / paths["quarantine_csv"]
    for folder in (archive, rejected, quarantine_csv.parent):
        folder.mkdir(parents=True, exist_ok=True)

    # Read the validation limits from the settings file
    rules = config["validation"]
    min_size = rules.getint("min_file_size_bytes")
    max_rebate = rules.getfloat("max_rebate_pct")
    required = [c.strip() for c in rules["required_columns"].split(",")]

    logging.info("Step 1 successfully completed")

    logging.info("Step 2 started: Create the target table")
    # Connect to the database and create the table if it does not exist
    engine = get_engine(config)
    with engine.begin() as conn:
        conn.execute(text((ROOT / paths["sql_init_file"]).read_text(encoding="utf-8")))
    logging.info("Step 2 successfully completed")

    first_load = True  # truncate and overwrite only once per run
    failures = 0
    valid_files = []

    # Check all files first, so this step is logged only once
    logging.info("Step 3 started: Check file size and headers")
    for path in sorted(incoming.glob("*.csv")):
        try:
            if passes_file_gate(path, min_size, required):
                valid_files.append(path)
            else:
                move_file(path, rejected)
        except Exception:
            failures += 1
            logging.exception("Validation failed for %s", path.name)
    logging.info("Step 3 successfully completed")

    # Process each valid file one by one
    for path in valid_files:
        try:
            df, source_rows, duplicates = clean_data(path)

            logging.info("Step 6 started: Quarantine invalid rows")
            failed, quarantined = find_failed_rows(df, max_rebate)
            quarantined.to_csv(quarantine_csv, index=False, float_format="%.2f",
                               mode="w" if first_load else "a", header=first_load)
            logging.info("Step 6 successfully completed")

            logging.info("Step 7 started: Filter cancelled orders and calculate amounts")
            clean, cancelled = prepare_clean_rows(df, failed)
            logging.info("Step 7 successfully completed")

            logging.info("Step 8 started: Load clean rows into the database")
            load_to_db(engine, clean, truncate=first_load)
            first_load = False
            logging.info("Step 8 successfully completed")

            logging.info("Step 9 started: Archive the file and verify row counts")
            # Archive only after a successful load, then verify the counts
            move_file(path, archive)
            total = len(clean) + len(quarantined) + duplicates + cancelled
            status = "Balanced" if source_rows == total else "NOT BALANCED"
            logging.info("Reconciliation: source %d = loaded %d + quarantined %d "
                         "+ duplicate %d + cancelled %d (%s)",
                         source_rows, len(clean), len(quarantined),
                         duplicates, cancelled, status)
            logging.info("Step 9 successfully completed")
        except Exception:
            # The failed file stays in incoming/ so it can be fixed and rerun
            failures += 1
            logging.exception("Processing failed for %s", path.name)

    # Exit code 1 tells the caller that something failed
    if failures:
        sys.exit(1)


# Run main() only when this file is executed directly
if __name__ == "__main__":
    main()
