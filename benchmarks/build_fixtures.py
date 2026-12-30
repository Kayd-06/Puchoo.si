"""Build the synthetic shop and school SQLite databases for the accuracy benchmark.

Every name, amount and date here is invented. The data is written as CSV files
under ``benchmarks/datasets/<dataset>/`` and loaded into SQLite with the same
table names, so the benchmark never depends on real or Tally data.

Run ``python -m benchmarks.build_fixtures --write-csv`` to regenerate the CSV
files, or add ``--out /tmp/bench`` to also write the SQLite databases.
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
from pathlib import Path

BENCHMARK_DIR = Path(__file__).resolve().parent
DATASET_DIR = BENCHMARK_DIR / "datasets"

# Column types are declared so SQLite keeps ids and amounts as integers.
SHOP: dict[str, tuple[list[tuple[str, str]], list[tuple]]] = {
    "customers": (
        [("customer_id", "INTEGER"), ("customer_name", "TEXT"), ("city", "TEXT"), ("customer_type", "TEXT")],
        [
            (1, "Asha Traders", "Bengaluru", "retail"),
            (2, "Bharat Stores", "Mysuru", "wholesale"),
            (3, "Chitra Mart", "Erode", "retail"),
            (4, "Deepak Agencies", "Chennai", "wholesale"),
            (5, "Esha Supplies", "Kochi", "retail"),
            (6, "Farhan Mart", "Bengaluru", "retail"),
        ],
    ),
    "products": (
        [("product_id", "INTEGER"), ("product_name", "TEXT"), ("category", "TEXT"), ("unit_price", "INTEGER")],
        [
            (1, "Notebook", "stationery", 40),
            (2, "Pen", "stationery", 10),
            (3, "Rice Bag", "grocery", 320),
            (4, "Soap", "grocery", 45),
            (5, "LED Bulb", "electronics", 150),
            (6, "Marker", "stationery", 25),
        ],
    ),
    "sales_invoices": (
        [
            ("invoice_id", "INTEGER"), ("customer_id", "INTEGER"), ("invoice_date", "TEXT"),
            ("total_amount", "INTEGER"), ("payment_status", "TEXT"),
        ],
        [
            (101, 1, "2026-10-05", 800, "paid"),
            (102, 2, "2026-10-18", 1600, "unpaid"),
            (103, 3, "2026-11-02", 450, "partial"),
            (104, 1, "2026-11-12", 300, "paid"),
            (105, 4, "2026-11-20", 1500, "unpaid"),
            (106, 5, "2026-12-03", 640, "paid"),
            (107, 6, "2026-12-08", 225, "unpaid"),
            (108, 2, "2026-12-15", 900, "partial"),
            (109, 3, "2026-12-18", 150, "paid"),
            (110, 4, "2026-09-22", 750, "paid"),
        ],
    ),
    "invoice_items": (
        [
            ("invoice_item_id", "INTEGER"), ("invoice_id", "INTEGER"), ("product_id", "INTEGER"),
            ("quantity", "INTEGER"), ("line_total", "INTEGER"),
        ],
        [
            (1, 101, 1, 10, 400),
            (2, 101, 2, 40, 400),
            (3, 102, 3, 5, 1600),
            (4, 103, 4, 10, 450),
            (5, 104, 5, 2, 300),
            (6, 105, 3, 3, 960),
            (7, 105, 4, 12, 540),
            (8, 106, 5, 4, 600),
            (9, 106, 2, 4, 40),
            (10, 107, 6, 9, 225),
            (11, 108, 5, 6, 900),
            (12, 109, 5, 1, 150),
            (13, 110, 4, 10, 450),
            (14, 110, 1, 7, 280),
            (15, 110, 2, 2, 20),
        ],
    ),
    "payments": (
        [
            ("payment_id", "INTEGER"), ("invoice_id", "INTEGER"), ("payment_date", "TEXT"),
            ("amount_paid", "INTEGER"), ("payment_method", "TEXT"),
        ],
        [
            (1, 101, "2026-10-06", 800, "upi"),
            (2, 103, "2026-11-05", 200, "cash"),
            (3, 104, "2026-11-12", 300, "upi"),
            (4, 106, "2026-12-04", 640, "card"),
            (5, 108, "2026-12-16", 400, "upi"),
            (6, 109, "2026-12-18", 150, "cash"),
            (7, 110, "2026-09-25", 750, "bank_transfer"),
        ],
    ),
    "expenses": (
        [
            ("expense_id", "INTEGER"), ("expense_date", "TEXT"), ("category", "TEXT"),
            ("amount", "INTEGER"), ("payment_status", "TEXT"),
        ],
        [
            (1, "2026-09-10", "rent", 20000, "paid"),
            (2, "2026-10-10", "rent", 20000, "paid"),
            (3, "2026-10-15", "electricity", 3500, "paid"),
            (4, "2026-11-10", "rent", 20000, "paid"),
            (5, "2026-11-18", "supplies", 1200, "unpaid"),
            (6, "2026-12-10", "rent", 20000, "paid"),
            (7, "2026-12-12", "electricity", 4100, "paid"),
            (8, "2026-12-20", "transport", 1800, "paid"),
        ],
    ),
}

SCHOOL: dict[str, tuple[list[tuple[str, str]], list[tuple]]] = {
    "students": (
        [("student_id", "INTEGER"), ("student_name", "TEXT"), ("grade", "TEXT"), ("section", "TEXT")],
        [
            (1, "Anika Rao", "Grade 8", "A"),
            (2, "Bhavin Shah", "Grade 8", "B"),
            (3, "Charu Iyer", "Grade 9", "A"),
            (4, "Dev Patel", "Grade 9", "A"),
            (5, "Esha Nair", "Grade 10", "A"),
            (6, "Farah Khan", "Grade 10", "B"),
            (7, "Gopal Menon", "Grade 10", "A"),
            (8, "Hema Das", "Grade 9", "B"),
            (9, "Ira Bose", "Grade 8", "A"),
            (10, "Jai Verma", "Grade 10", "B"),
        ],
    ),
    "marks": (
        [
            ("mark_id", "INTEGER"), ("student_id", "INTEGER"), ("subject", "TEXT"), ("exam", "TEXT"),
            ("marks_obtained", "INTEGER"), ("max_marks", "INTEGER"),
        ],
        [
            (1, 1, "Mathematics", "midterm", 72, 100),
            (2, 1, "Science", "midterm", 68, 100),
            (3, 2, "Mathematics", "midterm", 55, 100),
            (4, 2, "Science", "midterm", 61, 100),
            (5, 3, "Mathematics", "midterm", 81, 100),
            (6, 3, "Science", "midterm", 77, 100),
            (7, 4, "Mathematics", "midterm", 64, 100),
            (8, 4, "Science", "midterm", 59, 100),
            (9, 5, "Mathematics", "midterm", 90, 100),
            (10, 5, "Science", "midterm", 85, 100),
            (11, 6, "Mathematics", "midterm", 47, 100),
            (12, 6, "Science", "midterm", 52, 100),
            (13, 7, "Mathematics", "midterm", 76, 100),
            (14, 7, "Science", "midterm", 70, 100),
            (15, 8, "Mathematics", "midterm", 69, 100),
            (16, 8, "Science", "midterm", 73, 100),
            (17, 9, "Mathematics", "midterm", 58, 100),
            (18, 9, "Science", "midterm", 63, 100),
            (19, 10, "Mathematics", "midterm", 88, 100),
            (20, 10, "Science", "midterm", 80, 100),
            (21, 5, "Mathematics", "final", 92, 100),
            (22, 6, "Mathematics", "final", 50, 100),
            (23, 7, "Mathematics", "final", 79, 100),
            (24, 10, "Mathematics", "final", 85, 100),
        ],
    ),
    "attendance": (
        [("attendance_id", "INTEGER"), ("student_id", "INTEGER"), ("attendance_date", "TEXT"), ("status", "TEXT")],
        [
            (1, 1, "2026-11-02", "present"),
            (2, 2, "2026-11-02", "absent"),
            (3, 3, "2026-11-02", "present"),
            (4, 4, "2026-11-02", "present"),
            (5, 5, "2026-11-02", "present"),
            (6, 6, "2026-11-02", "absent"),
            (7, 7, "2026-11-02", "present"),
            (8, 8, "2026-11-02", "present"),
            (9, 9, "2026-11-02", "absent"),
            (10, 10, "2026-11-02", "present"),
            (11, 1, "2026-11-03", "present"),
            (12, 2, "2026-11-03", "present"),
            (13, 5, "2026-11-03", "absent"),
            (14, 6, "2026-11-03", "absent"),
            (15, 7, "2026-11-03", "present"),
            (16, 10, "2026-11-03", "present"),
            (17, 3, "2026-12-01", "present"),
            (18, 4, "2026-12-01", "absent"),
            (19, 5, "2026-12-01", "present"),
            (20, 8, "2026-12-01", "present"),
        ],
    ),
    "fees": (
        [
            ("fee_id", "INTEGER"), ("student_id", "INTEGER"), ("fee_type", "TEXT"), ("amount_due", "INTEGER"),
            ("amount_paid", "INTEGER"), ("due_date", "TEXT"), ("payment_status", "TEXT"),
        ],
        [
            (1, 1, "tuition", 12000, 12000, "2026-10-10", "paid"),
            (2, 2, "tuition", 12000, 6000, "2026-10-10", "partial"),
            (3, 3, "tuition", 13000, 13000, "2026-10-10", "paid"),
            (4, 4, "tuition", 13000, 0, "2026-10-10", "unpaid"),
            (5, 5, "tuition", 14000, 14000, "2026-11-10", "paid"),
            (6, 6, "tuition", 14000, 0, "2026-11-10", "unpaid"),
            (7, 7, "tuition", 14000, 7000, "2026-11-10", "partial"),
            (8, 8, "tuition", 13000, 13000, "2026-11-10", "paid"),
            (9, 9, "tuition", 12000, 0, "2026-12-10", "unpaid"),
            (10, 10, "tuition", 14000, 14000, "2026-12-10", "paid"),
            (11, 2, "transport", 3000, 0, "2026-11-15", "unpaid"),
            (12, 6, "transport", 3000, 3000, "2026-11-15", "paid"),
        ],
    ),
}

DATASETS = {"shop": SHOP, "school": SCHOOL}


def write_csv_files(dataset_dir: Path = DATASET_DIR) -> list[Path]:
    """Write every table as a CSV file and return the paths written."""

    written: list[Path] = []
    for dataset, tables in DATASETS.items():
        folder = dataset_dir / dataset
        folder.mkdir(parents=True, exist_ok=True)
        for table, (columns, rows) in tables.items():
            path = folder / f"{table}.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle, lineterminator="\n")
                writer.writerow([name for name, _ in columns])
                writer.writerows(rows)
            written.append(path)
    return written


def build_database(dataset: str, target: Path, dataset_dir: Path = DATASET_DIR) -> Path:
    """Create a SQLite database for ``dataset`` from its CSV files."""

    if dataset not in DATASETS:
        raise ValueError(f"Unknown benchmark dataset: {dataset}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    connection = sqlite3.connect(target)
    try:
        for table, (columns, _) in DATASETS[dataset].items():
            definition = ", ".join(f'"{name}" {kind}' for name, kind in columns)
            connection.execute(f'CREATE TABLE "{table}" ({definition})')
            with (dataset_dir / dataset / f"{table}.csv").open(newline="", encoding="utf-8") as handle:
                reader = csv.reader(handle)
                header = next(reader)
                if header != [name for name, _ in columns]:
                    raise ValueError(f"Unexpected columns in {dataset}/{table}.csv")
                placeholders = ", ".join("?" for _ in columns)
                connection.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', list(reader))
        connection.commit()
    finally:
        connection.close()
    return target


def build_all(out_dir: Path, dataset_dir: Path = DATASET_DIR) -> dict[str, Path]:
    """Build every benchmark database inside ``out_dir``."""

    return {name: build_database(name, out_dir / f"{name}.db", dataset_dir) for name in DATASETS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write-csv", action="store_true", help="regenerate the CSV files from the data in this module")
    parser.add_argument("--out", type=Path, help="directory to write the SQLite databases into")
    args = parser.parse_args()
    if args.write_csv:
        for path in write_csv_files():
            print(path)
    if args.out:
        for name, path in build_all(args.out).items():
            print(f"{name}: {path}")


if __name__ == "__main__":
    main()
