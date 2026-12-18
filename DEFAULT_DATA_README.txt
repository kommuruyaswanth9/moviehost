MOVIE HOST DEFAULT DATA

This project includes its default SQLite database at moviemagic.db.
localdb.py resolves this file relative to the project folder unless MOVIEMAGIC_DB_PATH is set.
The database is intentionally included in Git via the !moviemagic.db exception in .gitignore.
Theatre catalogue: static/theater_catalog.json
Theatre photo mappings: theater_media table in moviemagic.db
Uploaded images: static/uploads/movies/ and static/uploads/theatres/

IMPORTANT: Keep .env and credentials out of Git. Preserve moviemagic.db and the static/uploads folders to retain your movies, shows, theatre photos, and admin account.
