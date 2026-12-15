"""Remove duplicate license plates from a target list CSV, keeping only one row per plate.

Run with explicit paths:
    python dedupe_target_list.py <input.csv> <output.csv>

Or edit INPUT_PATH / OUTPUT_PATH below and run with no arguments:
    python dedupe_target_list.py

When duplicates exist for the same Final_License_Plate_Number, the row with the
highest `count` value is kept.
"""
import csv
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

INPUT_PATH = PROJECT_ROOT / "input/tutu/C_20260801_tutu.csv"
OUTPUT_PATH = PROJECT_ROOT / "output/tutu/C_20260801_tutu_result.csv"


def _read_rows(input_path: Path):
    for encoding in ("utf-8-sig", "big5", "cp950"):
        try:
            with input_path.open("r", encoding=encoding, newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = reader.fieldnames
                rows = list(reader)
            return fieldnames, rows
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("utf-8-sig/big5/cp950", b"", 0, 1, f"Could not decode {input_path}")


def dedupe(input_path: Path, output_path: Path) -> None:
    fieldnames, rows = _read_rows(input_path)

    best_by_plate = {}
    order = []
    for row in rows:
        plate = row["Final_License_Plate_Number"]
        if plate not in best_by_plate:
            order.append(plate)
            best_by_plate[plate] = row
        else:
            try:
                new_count = int(row["count"])
                old_count = int(best_by_plate[plate]["count"])
            except (KeyError, ValueError):
                new_count = old_count = 0
            if new_count > old_count:
                best_by_plate[plate] = row

    dup_count = len(rows) - len(order)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for plate in order:
            writer.writerow(best_by_plate[plate])

    print(f"Read {len(rows)} rows, found {dup_count} duplicate plate(s).")
    print(f"Wrote {len(order)} unique rows to {output_path}")


if __name__ == "__main__":
    if len(sys.argv) == 3:
        dedupe(Path(sys.argv[1]), Path(sys.argv[2]))
    else:
        dedupe(INPUT_PATH, OUTPUT_PATH)
