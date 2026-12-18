#!/usr/bin/env python3
"""One-time, non-destructive migration of Movie Magic SQLite records to DynamoDB.

Run after creating the four DynamoDB tables and before switching production traffic.
Existing DynamoDB records are never overwritten; rerunning safely skips them.
"""
import argparse
import json
import os
import sqlite3
import sys

import boto3
from botocore.exceptions import ClientError

TABLES = {
    "MovieMagic_Users": "email",
    "MovieMagic_Movies": "movie_id",
    "MovieMagic_Shows": "show_id",
    "MovieMagic_Bookings": "booking_id",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", default=os.environ.get("MOVIEMAGIC_DB_PATH", "moviemagic.db"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "ap-south-1"))
    args = parser.parse_args()
    if not os.path.isfile(args.sqlite):
        parser.error(f"SQLite database not found: {args.sqlite}")

    dynamodb = boto3.resource("dynamodb", region_name=args.region)
    client = boto3.client("dynamodb", region_name=args.region)
    existing = set(client.list_tables().get("TableNames", []))
    missing = set(TABLES) - existing
    if missing:
        parser.error("Create these DynamoDB tables first: " + ", ".join(sorted(missing)) + "; run flask init-db")

    totals = {"copied": 0, "skipped": 0}
    with sqlite3.connect(args.sqlite) as conn:
        for table_name, key_name in TABLES.items():
            rows = conn.execute(f'SELECT data FROM "{table_name}"').fetchall()
            table = dynamodb.Table(table_name)
            copied = skipped = 0
            for (raw,) in rows:
                item = json.loads(raw)
                try:
                    table.put_item(Item=item, ConditionExpression=f"attribute_not_exists({key_name})")
                    copied += 1
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                        skipped += 1
                    else:
                        raise
            totals["copied"] += copied
            totals["skipped"] += skipped
            print(f"{table_name}: copied={copied}, already_present={skipped}")
    print(f"Migration finished. Total copied={totals['copied']}, skipped={totals['skipped']}.")


if __name__ == "__main__":
    try:
        main()
    except (ClientError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        sys.exit(1)
