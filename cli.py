"""CLI entry point.

Examples:
    # Explicit pairs (repeat --pair, first one is the bucket key)
    python cli.py --bank bank.xlsx --oem oem.xlsb --output combined.xlsx \
        --pair "Asset Make=make" --pair "Asset Model=model" --pair "Asset Variant=variant"

    # Auto-detect make/model/variant
    python cli.py --bank bank.xlsx --oem oem.xlsb --output combined.xlsx
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Tuple

from core import (
    STATUS_CONFIDENT,
    STATUS_EXACT,
    STATUS_NO_MATCH,
    STATUS_PROBABLE,
    STATUS_REVIEW,
    add_status_column,
    load_file,
    map_masters,
    save_file,
    summarize_statuses,
    suggest_oem_column,
    write_status_excel,
)
from normalize import find_column


def _parse_pair(s: str) -> Tuple[str, str]:
    if "=" not in s:
        raise argparse.ArgumentTypeError(
            f"--pair must be in the form 'BankCol=OemCol' (got {s!r})"
        )
    bank, oem = s.split("=", 1)
    bank, oem = bank.strip(), oem.strip()
    if not bank or not oem:
        raise argparse.ArgumentTypeError(f"--pair has empty side: {s!r}")
    return (bank, oem)


def _auto_pairs(bank_columns, oem_columns) -> List[Tuple[str, str]]:
    """Auto-detect make/model/variant on both sides."""
    pairs: List[Tuple[str, str]] = []
    for keywords in (["make"], ["model"], ["variant"]):
        bc = find_column(bank_columns, keywords)
        if not bc:
            continue
        oc = find_column(oem_columns, keywords) or suggest_oem_column(bc, oem_columns)
        if oc:
            pairs.append((bc, oc))
    return pairs


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Map a bank master to an OEM/marketplace master on arbitrary column pairs."
    )
    parser.add_argument("--bank", required=True, help="Bank master file (CSV/XLSX/XLS/XLSB/XLSM)")
    parser.add_argument("--oem", required=True, help="OEM/marketplace master file (CSV/XLSX/XLS/XLSB/XLSM)")
    parser.add_argument("--output", required=True, help="Output combined file path (CSV or Excel)")
    parser.add_argument(
        "--pair", action="append", type=_parse_pair, default=[],
        help='Column pair as "BankCol=OemCol". Repeatable. First pair = bucket key. '
             'If omitted, auto-detects make/model/variant.',
    )
    parser.add_argument("--threshold", type=int, default=70,
                        help="Accept threshold (0-100). Below this, match_type='none' (default: 70)")
    parser.add_argument("--bucket-threshold", type=int, default=70,
                        help="Min fuzzy score for the bucket column when no exact bucket exists (default: 70)")
    parser.add_argument("--oem-prefix", default="oem_",
                        help="Prefix for OEM columns in the output (default: 'oem_')")
    parser.add_argument("--confident", type=int, default=95,
                        help="Score cutoff for the 'Confident' band (default: 95)")
    parser.add_argument("--probable", type=int, default=85,
                        help="Score cutoff for the 'Probable' band (default: 85)")
    parser.add_argument("--review", type=int, default=70,
                        help="Score cutoff for the 'Needs Review' band (default: 70)")

    args = parser.parse_args(argv)
    if not (args.review <= args.probable <= args.confident):
        print("ERROR: band cutoffs must satisfy --review <= --probable <= --confident",
              file=sys.stderr)
        return 2

    bank_df = load_file(args.bank)
    oem_df = load_file(args.oem)

    pairs: List[Tuple[str, str]] = list(args.pair)
    if not pairs:
        pairs = _auto_pairs(bank_df.columns, oem_df.columns)
        if not pairs:
            print(
                "ERROR: could not auto-detect any matching columns. Use --pair 'BankCol=OemCol' "
                "(repeatable) to specify them explicitly.",
                file=sys.stderr,
            )
            return 2
        print("Auto-detected column pairs (first is bucket):")
    else:
        print("Column pairs (first is bucket):")
    for bc, oc in pairs:
        print(f"  bank[{bc!r}] <-> oem[{oc!r}]")

    missing = [(bc, oc) for bc, oc in pairs
               if bc not in bank_df.columns or oc not in oem_df.columns]
    if missing:
        print(f"ERROR: missing columns: {missing}", file=sys.stderr)
        return 2

    print(f"Threshold: {args.threshold} (bucket: {args.bucket_threshold})")
    print(f"Mapping {len(bank_df)} bank rows against {len(oem_df)} OEM rows...")

    result = map_masters(
        bank_df, oem_df,
        column_pairs=pairs,
        threshold=args.threshold,
        bucket_threshold=args.bucket_threshold,
        oem_prefix=args.oem_prefix,
    )

    out_lower = args.output.lower()
    if out_lower.endswith((".xlsx", ".xlsm")):
        write_status_excel(result, args.output,
                           confident=args.confident, probable=args.probable, review=args.review)
    else:
        statused = add_status_column(result, confident=args.confident,
                                     probable=args.probable, review=args.review)
        save_file(statused, args.output)

    stats = summarize_statuses(result, confident=args.confident,
                               probable=args.probable, review=args.review)
    print(f"Total bank rows:    {stats['total']}")
    print(f"  {STATUS_EXACT}:        {stats[STATUS_EXACT]}")
    print(f"  {STATUS_CONFIDENT}:  {stats[STATUS_CONFIDENT]}")
    print(f"  {STATUS_PROBABLE}:   {stats[STATUS_PROBABLE]}")
    print(f"  {STATUS_REVIEW}:       {stats[STATUS_REVIEW]}")
    print(f"  {STATUS_NO_MATCH}:           {stats[STATUS_NO_MATCH]}")
    print(f"Output written:     {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
