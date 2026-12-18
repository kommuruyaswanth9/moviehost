#!/usr/bin/env python3
"""Offline integrity checks for the packaged Movie Magic release."""
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "moviemagic.db")
REQUIRED = ["app.py", "localdb.py", "requirements.txt", ".env.example", "moviemagic.service", "nginx-moviemagic.conf"]
errors = []
for name in REQUIRED:
    if not os.path.isfile(os.path.join(ROOT, name)):
        errors.append(f"Missing required file: {name}")
if os.path.exists(os.path.join(ROOT, ".env")):
    errors.append("A real .env file must not be included in a release archive")
if os.path.isdir(os.path.join(ROOT, ".venv")) or os.path.isdir(os.path.join(ROOT, "venv")):
    errors.append("A virtual environment must not be included in a release archive")
if not os.path.isfile(DB):
    errors.append("moviemagic.db is missing")
else:
    with sqlite3.connect(DB) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            errors.append(f"SQLite integrity check failed: {integrity}")
        for table in ("MovieMagic_Users", "MovieMagic_Movies", "MovieMagic_Shows", "MovieMagic_Bookings"):
            try:
                count = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                print(f"{table}: {count}")
            except sqlite3.Error as exc:
                errors.append(f"Missing/invalid table {table}: {exc}")
        try:
            media = conn.execute("SELECT image_path FROM theater_media").fetchall()
            for (path,) in media:
                if not os.path.isfile(os.path.join(ROOT, "static", path)):
                    errors.append(f"Missing referenced theatre image: static/{path}")
            print(f"theater_media records: {len(media)}")
        except sqlite3.Error:
            pass
if errors:
    print("RELEASE CHECK FAILED:")
    for error in errors:
        print(" -", error)
    sys.exit(1)
print("Offline release checks passed.")
