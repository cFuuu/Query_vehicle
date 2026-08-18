"""Remove duplicate license plates from a target list CSV, keeping only one row per plate.

Set INPUT_PATH / OUTPUT_PATH below, then run:
    python dedupe_target_list.py

When duplicates exist for the same Final_License_Plate_Number, the row with the
highest `count` value is kept.
"""
import csv
from pathlib import Path

INPUT_PATH = Path("../input/tuktuk/G_20260801_tuktuk.csv")
OUTPUT_PATH = Path("../output/tuktuk/G_20260801_tuktuk_result.csv")


def dedupe(input_path: Path, output_path: Path) -> None:
    with input_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)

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
    dedupe(INPUT_PATH, OUTPUT_PATH)
