#!/usr/bin/env python3
"""One-time / maintenance backfill for user_activity_events."""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import user_analytics


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--company-id", type=int, default=1)
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args()
    if not os.environ.get("SUPABASE_DB_URL"):
        raise SystemExit("Set SUPABASE_DB_URL first.")
    result = user_analytics.rebuild_company_activity(args.company_id, days=args.days)
    print(result)


if __name__ == "__main__":
    main()
