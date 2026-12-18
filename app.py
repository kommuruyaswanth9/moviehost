"""
Movie Magic: Flask cinema ticket booking with SQLite development and DynamoDB production storage.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
import re
import sqlite3
import secrets
import uuid
import shutil
import tempfile
import smtplib
from email.message import EmailMessage
from functools import wraps
from urllib.parse import urlparse, parse_qs

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError
import click
from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from werkzeug.utils import secure_filename

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


# When a persistent volume is configured (for example /var/data on Render),
# copy the bundled starter database there exactly once. Never overwrite live data.
_configured_db_path = os.environ.get("MOVIEMAGIC_DB_PATH", "moviemagic.db").strip()
if os.path.isabs(_configured_db_path):
    _persistent_db_path = os.path.abspath(_configured_db_path)
    _bundled_db_path = os.path.join(os.path.dirname(__file__), "moviemagic.db")
    os.makedirs(os.path.dirname(_persistent_db_path), exist_ok=True)
    if not os.path.exists(_persistent_db_path) and os.path.isfile(_bundled_db_path):
        shutil.copy2(_bundled_db_path, _persistent_db_path)


# ---------------------------------------------------------------------------
# Logging Configuration (Never log credentials, secrets, or sensitive PII)
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("moviemagic")


# ---------------------------------------------------------------------------
# Application & AWS Configuration
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
MOVIE_UPLOAD_DIR = os.path.join(app.root_path, "static", "uploads", "movies")
THEATRE_UPLOAD_DIR = os.path.join(app.root_path, "static", "uploads", "theatres")
ALLOWED_POSTER_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

def _save_image(file, folder, prefix):
    if not file or not file.filename:
        return ""
    filename = secure_filename(file.filename)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_POSTER_EXTENSIONS:
        raise ValueError("Image must be JPG, PNG, or WEBP.")
    # Verify actual image signature instead of trusting the filename/content-type.
    head = file.stream.read(16)
    file.stream.seek(0)
    valid = ((ext in {"jpg", "jpeg"} and head.startswith(b"\xff\xd8\xff")) or
             (ext == "png" and head.startswith(b"\x89PNG\r\n\x1a\n")) or
             (ext == "webp" and len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"))
    if not valid:
        raise ValueError("The uploaded file is not a valid JPG, PNG, or WEBP image.")
    os.makedirs(folder, exist_ok=True)
    stored = f"{prefix}-{uuid.uuid4().hex}.{ext}"
    file.save(os.path.join(folder, stored))
    return f"uploads/{'movies' if prefix == 'movie' else 'theatres'}/{stored}"

def save_movie_poster(file):
    return _save_image(file, MOVIE_UPLOAD_DIR, "movie")

def save_theatre_photo(file):
    return _save_image(file, THEATRE_UPLOAD_DIR, "theatre")

def _theatre_db_path():
    db_path = os.environ.get("MOVIEMAGIC_DB_PATH", "moviemagic.db").strip() or "moviemagic.db"
    return db_path if os.path.isabs(db_path) else os.path.join(app.root_path, db_path)

def _save_theatre_photo_to_catalog(theater_id, image_path):
    """Persist the photo beside the theatre record as well as in SQLite."""
    for theatre in CITY_THEATERS:
        if theatre.get("theater_id") == theater_id:
            if image_path:
                theatre["image_path"] = image_path
            else:
                theatre.pop("image_path", None)
            break
    catalog_path = os.path.join(app.root_path, "static", "theater_catalog.json")
    try:
        with open(catalog_path, encoding="utf-8") as catalog_file:
            catalog = json.load(catalog_file)
        if not isinstance(catalog, list):
            return
        changed = False
        for theatre in catalog:
            if theatre.get("theater_id") == theater_id:
                theatre["image_path"] = image_path
                changed = True
                break
        if changed:
            with open(catalog_path, "w", encoding="utf-8") as catalog_file:
                json.dump(catalog, catalog_file, ensure_ascii=False, indent=2)
    except (OSError, ValueError, TypeError):
        logger.exception("Could not persist theatre photo in the local catalogue")

def theatre_media_map():
    """Load theatre photos from SQLite and the local catalogue (SQLite takes precedence)."""
    db_path = _theatre_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS theater_media (theater_id TEXT PRIMARY KEY, image_path TEXT NOT NULL)")
        images = dict(conn.execute("SELECT theater_id, image_path FROM theater_media").fetchall())
    catalog_path = os.path.join(app.root_path, "static", "theater_catalog.json")
    try:
        with open(catalog_path, encoding="utf-8") as catalog_file:
            catalog = json.load(catalog_file)
        if isinstance(catalog, list):
            for theatre in catalog:
                path = theatre.get("image_path")
                if path and theatre.get("theater_id"):
                    images.setdefault(theatre["theater_id"], path)
    except (OSError, ValueError, TypeError):
        logger.exception("Could not read theatre photo paths from the local catalogue")
    return images

def set_theatre_photo(theater_id, image_path):
    db_path = _theatre_db_path()
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS theater_media (theater_id TEXT PRIMARY KEY, image_path TEXT NOT NULL)")
        conn.execute("INSERT INTO theater_media(theater_id,image_path) VALUES(?,?) ON CONFLICT(theater_id) DO UPDATE SET image_path=excluded.image_path", (theater_id, image_path))
    _save_theatre_photo_to_catalog(theater_id, image_path)

def remove_theatre_photo_record(theater_id):
    db_path = _theatre_db_path()
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS theater_media (theater_id TEXT PRIMARY KEY, image_path TEXT NOT NULL)")
        row = conn.execute("SELECT image_path FROM theater_media WHERE theater_id=?", (theater_id,)).fetchone()
        conn.execute("DELETE FROM theater_media WHERE theater_id=?", (theater_id,))
    _save_theatre_photo_to_catalog(theater_id, "")
    return row[0] if row else None


_configured_secret = os.environ.get("FLASK_SECRET_KEY", "").strip()
if len(_configured_secret) < 32 or _configured_secret.lower() in {"replace-this-with-a-long-random-secret", "change-me", "secret"}:
    raise RuntimeError(
        "FLASK_SECRET_KEY must be configured with a unique random value of at least 32 characters. "
        "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
    )

app.config["SECRET_KEY"] = _configured_secret
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
_debug_mode = os.environ.get("FLASK_DEBUG", "false").strip().lower() == "true"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get(
    "SESSION_COOKIE_SECURE", "false" if _debug_mode else "true"
).strip().lower() == "true"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "sqlite").strip().lower()
if STORAGE_BACKEND not in {"sqlite", "dynamodb"}:
    raise RuntimeError("STORAGE_BACKEND must be either sqlite or dynamodb")
AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1").strip() or "ap-south-1"
USERS_TABLE_NAME = "MovieMagic_Users"
MOVIES_TABLE_NAME = "MovieMagic_Movies"
SHOWS_TABLE_NAME = "MovieMagic_Shows"
BOOKINGS_TABLE_NAME = "MovieMagic_Bookings"
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "").strip()

IST_OFFSET = timezone(timedelta(hours=5, minutes=30))
EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PASSWORD_LETTER_RE = re.compile(r"[A-Za-z]")
PASSWORD_DIGIT_RE = re.compile(r"\d")


def youtube_video_id(url):
    """Return a valid YouTube video ID from a supported YouTube URL."""
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        video_id = None
        if host in {"youtu.be", "www.youtu.be"}:
            video_id = parsed.path.strip("/").split("/")[0]
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"}:
            if parsed.path == "/watch":
                video_id = parse_qs(parsed.query).get("v", [None])[0]
            elif parsed.path.startswith(("/embed/", "/shorts/", "/live/")):
                video_id = parsed.path.split("/")[2]
        if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return video_id
    except (ValueError, IndexError):
        pass
    return None


@app.template_filter("youtube_id")
def youtube_id_filter(url):
    return youtube_video_id(url) or ""


# ---------------------------------------------------------------------------
# Canonical Hyderabad Cinemas, Seat Layout, and Seed Movie Catalog
# ---------------------------------------------------------------------------
HYDERABAD_LOCALITIES = [
    "Gachibowli",
    "Khairatabad / Tank Bund",
    "Madhapur / Hitech City",
    "Banjara Hills",
    "RTC X Roads",
    "Kukatpally",
    "Attapur",
]

HYDERABAD_THEATERS = [
    {
        "theater_id": "TH-AMB-GACH",
        "theater_name": "AMB Cinemas: Gachibowli",
        "locality": "Gachibowli",
        "address": "Sharath City Capital Mall, Kondapur-Gachibowli Rd, Hyderabad",
        "amenities": ["Dolby Atmos", "4K Laser", "Recliners", "M-Ticket"],
    },
    {
        "theater_id": "TH-PRS-TANK",
        "theater_name": "Prasads Multiplex: Necklace Road",
        "locality": "Khairatabad / Tank Bund",
        "address": "NTR Marg, Hussain Sagar, Khairatabad, Hyderabad",
        "amenities": ["PCX Large Format", "Dolby Atmos", "3D", "Food Court"],
    },
    {
        "theater_id": "TH-PVR-HITC",
        "theater_name": "PVR ICON: Hitech City",
        "locality": "Madhapur / Hitech City",
        "address": "Next Galleria Mall, Hitech City, Madhapur, Hyderabad",
        "amenities": ["4DX", "Dolby Atmos", "Luxe", "M-Ticket"],
    },
    {
        "theater_id": "TH-INX-GVKO",
        "theater_name": "INOX: GVK One Mall",
        "locality": "Banjara Hills",
        "address": "Road No. 1, Banjara Hills, Hyderabad",
        "amenities": ["Insignia", "Dolby Atmos", "M-Ticket"],
    },
    {
        "theater_id": "TH-PVR-INOR",
        "theater_name": "PVR: Inorbit Mall Cyberabad",
        "locality": "Madhapur / Hitech City",
        "address": "Inorbit Mall Rd, Mindspace, Madhapur, Hyderabad",
        "amenities": ["Premiere", "3D", "Dolby 7.1", "M-Ticket"],
    },
    {
        "theater_id": "TH-SUD-RTCX",
        "theater_name": "Sudarshan 35mm: RTC X Roads",
        "locality": "RTC X Roads",
        "address": "Chikkadpally Main Rd, RTC X Roads, Hyderabad",
        "amenities": ["Dolby Atmos", "2K Laser", "Iconic Single Screen"],
    },
    {
        "theater_id": "TH-PVR-SUJN",
        "theater_name": "PVR: Nexus Hyderabad (Forum Sujana)",
        "locality": "Kukatpally",
        "address": "KPHB Phase 6, Kukatpally, Hyderabad",
        "amenities": ["Dolby Atmos", "3D", "M-Ticket"],
    },
    {
        "theater_id": "TH-CIN-ATTP",
        "theater_name": "Cinepolis: Mantra Mall",
        "locality": "Attapur",
        "address": "Upperpally Main Rd, Attapur, Hyderabad",
        "amenities": ["VIP Lounge", "3D", "Dolby 7.1", "M-Ticket"],
    },
]

# City-aware cinema catalog. Non-Hyderabad entries are editable starter/demo records.
CITY_THEATERS = [{'theater_id': 'TH-AMB-GACH', 'theater_name': 'AMB Cinemas', 'city': 'Hyderabad', 'locality': 'Gachibowli', 'address': 'Gachibowli, Hyderabad', 'amenities': ['Dolby Atmos', '4K Laser', 'Recliners']}, {'theater_id': 'TH-PRS-TANK', 'theater_name': 'Prasads Multiplex', 'city': 'Hyderabad', 'locality': 'Khairatabad / Tank Bund', 'address': 'Necklace Road, Hyderabad', 'amenities': ['PCX', 'Dolby Atmos', '3D']}, {'theater_id': 'TH-PVR-HITC', 'theater_name': 'PVR ICON', 'city': 'Hyderabad', 'locality': 'Madhapur / Hitech City', 'address': 'Hitech City, Hyderabad', 'amenities': ['4DX', 'Dolby Atmos']}, {'theater_id': 'TH-INX-GVKO', 'theater_name': 'INOX GVK One Mall', 'city': 'Hyderabad', 'locality': 'Banjara Hills', 'address': 'Banjara Hills, Hyderabad', 'amenities': ['Insignia', 'Dolby Atmos']}, {'theater_id': 'TH-PVR-INOR', 'theater_name': 'PVR Inorbit Mall', 'city': 'Hyderabad', 'locality': 'Madhapur / Hitech City', 'address': 'Mindspace, Madhapur, Hyderabad', 'amenities': ['Premiere', '3D']}, {'theater_id': 'TH-SUD-RTCX', 'theater_name': 'Sudarshan 35mm', 'city': 'Hyderabad', 'locality': 'RTC X Roads', 'address': 'RTC X Roads, Hyderabad', 'amenities': ['Dolby Atmos']}, {'theater_id': 'TH-PVR-SUJN', 'theater_name': 'PVR Nexus Hyderabad', 'city': 'Hyderabad', 'locality': 'Kukatpally', 'address': 'Kukatpally, Hyderabad', 'amenities': ['Dolby Atmos', '3D']}, {'theater_id': 'TH-CIN-ATTP', 'theater_name': 'Cinepolis Mantra Mall', 'city': 'Hyderabad', 'locality': 'Attapur', 'address': 'Attapur, Hyderabad', 'amenities': ['3D', 'Dolby 7.1']}, {'theater_id': 'TH-PY-RAJ', 'theater_name': 'PY Cinemas', 'city': 'Rajampet', 'locality': 'Old Bus Stand', 'address': 'Old Bus Stand, Rajampet', 'amenities': ['2D']}, {'theater_id': 'TH-TPT-NVR', 'theater_name': 'NVR Sandhya', 'city': 'Tirupati', 'locality': 'Tata Nagar', 'address': 'Tata Nagar, Tirupati', 'amenities': ['2D']}, {'theater_id': 'TH-TPT-CS', 'theater_name': 'CS Cinemas', 'city': 'Tirupati', 'locality': 'RS Gardens', 'address': 'RS Gardens, Tirupati', 'amenities': ['2D']}, {'theater_id': 'TH-BLR-PVRN', 'theater_name': 'PVR Nexus', 'city': 'Bengaluru', 'locality': 'Koramangala', 'address': 'Koramangala, Bengaluru', 'amenities': ['Dolby Atmos', '3D']}, {'theater_id': 'TH-MAA-SAT', 'theater_name': 'PVR Sathyam', 'city': 'Chennai', 'locality': 'Royapettah', 'address': 'Royapettah, Chennai', 'amenities': ['Dolby Atmos']}, {'theater_id': 'TH-VJA-PVP', 'theater_name': 'Cinepolis PVP Square', 'city': 'Vijayawada', 'locality': 'Labbipet', 'address': 'Labbipet, Vijayawada', 'amenities': ['3D']}]
SUPPORTED_CITIES = ["Hyderabad", "Tirupati", "Rajampet", "Bengaluru", "Chennai", "Vijayawada"]
THEATER_CATALOG_PATH = os.path.join(os.path.dirname(__file__), "static", "theater_catalog.json")
def save_theater_catalog():
    """Atomically persist theatre catalogue changes to disk."""
    directory = os.path.dirname(THEATER_CATALOG_PATH)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix="theater_catalog_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as catalog_file:
            json.dump(CITY_THEATERS, catalog_file, ensure_ascii=False, indent=2)
            catalog_file.flush()
            os.fsync(catalog_file.fileno())
        os.replace(temp_path, THEATER_CATALOG_PATH)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
def load_theater_catalog():
    global CITY_THEATERS, SUPPORTED_CITIES
    try:
        with open(THEATER_CATALOG_PATH, encoding="utf-8") as catalog_file:
            catalog = json.load(catalog_file)
        if isinstance(catalog, list):
            CITY_THEATERS = catalog
    except (OSError, ValueError):
        save_theater_catalog()
    SUPPORTED_CITIES = sorted(set(SUPPORTED_CITIES) | {t.get("city", "") for t in CITY_THEATERS if t.get("city")})
load_theater_catalog()

def theaters_for_city(city):
    return [t for t in CITY_THEATERS if t["city"] == city]

def localities_for_city(city):
    return sorted({t["locality"] for t in theaters_for_city(city)})


# 8 rows (A-H) x 10 columns (1-10) = 80 seats in 3D stadium auditorium
SEAT_ROWS = [
    {"row": "A", "tier": "recliner", "label": "Royal Recliner", "price": 450, "z_level": 7},
    {"row": "B", "tier": "recliner", "label": "Royal Recliner", "price": 450, "z_level": 6},
    {"row": "C", "tier": "executive", "label": "Executive", "price": 295, "z_level": 5},
    {"row": "D", "tier": "executive", "label": "Executive", "price": 295, "z_level": 4},
    {"row": "E", "tier": "executive", "label": "Executive", "price": 295, "z_level": 3},
    {"row": "F", "tier": "executive", "label": "Executive", "price": 295, "z_level": 2},
    {"row": "G", "tier": "classic", "label": "Classic", "price": 190, "z_level": 1},
    {"row": "H", "tier": "classic", "label": "Classic", "price": 190, "z_level": 0},
]
SEAT_COLS = list(range(1, 11))
VALID_SEAT_TIERS = {item["row"]: item for item in SEAT_ROWS}
ALL_VALID_SEATS = {
    f"{item['row']}{col}" for item in SEAT_ROWS for col in SEAT_COLS
}

DEFAULT_PRICING = {"recliner": 450, "executive": 295, "classic": 190}
MAX_SEATS_PER_BOOKING = 6
CONVENIENCE_FEE_PER_SEAT = 30
GST_RATE = 0.18

SAMPLE_MOVIES = [
    {
        "movie_id": "MOV-KALKI2898",
        "title": "Kalki 2898 AD",
        "genre": "Sci-Fi",
        "language": "Telugu",
        "duration_mins": 181,
        "certificate": "UA",
        "rating": "9.3/10",
        "formats": ["3D", "PCX", "Dolby Atmos"],
        "tagline": "When the world falls into darkness, a new force awakens in Kashi.",
        "synopsis": (
            "Set in a futuristic dystopian 2898 AD, a bounty hunter, an immortal warrior, "
            "and a rebel faction clash over the fate of the last remaining city on Earth."
        ),
        "cast": "Prabhas, Amitabh Bachchan, Deepika Padukone, Kamal Haasan",
        "poster_theme": "amber",
        "is_active": True,
    },
    {
        "movie_id": "MOV-PUSHPA2",
        "title": "Pushpa 2: The Rule",
        "genre": "Action",
        "language": "Telugu",
        "duration_mins": 195,
        "certificate": "UA",
        "rating": "9.1/10",
        "formats": ["2D", "Dolby Atmos", "4DX"],
        "tagline": "The syndicate expands beyond borders as Pushpa Raj defends his empire.",
        "synopsis": (
            "Pushpa Raj faces fierce rivalries across international syndicates while navigating "
            "a high-stakes showdown with SP Bhanwar Singh Shekhawat."
        ),
        "cast": "Allu Arjun, Rashmika Mandanna, Fahadh Faasil",
        "poster_theme": "crimson",
        "is_active": True,
    },
    {
        "movie_id": "MOV-DEVARA1",
        "title": "Devara: Part 1",
        "genre": "Thriller",
        "language": "Telugu",
        "duration_mins": 176,
        "certificate": "UA",
        "rating": "8.7/10",
        "formats": ["2D", "3D", "Dolby Atmos"],
        "tagline": "Fear guards the coastal waters long after the storm settles.",
        "synopsis": (
            "An epic coastal action thriller exploring loyalty, betrayal, and a mythical "
            "protector watching over four forgotten villages along the Red Sea coast."
        ),
        "cast": "NTR Jr., Janhvi Kapoor, Saif Ali Khan",
        "poster_theme": "ocean",
        "is_active": True,
    },
    {
        "movie_id": "MOV-RRRECORE",
        "title": "RRR: Large Format Encore",
        "genre": "Action",
        "language": "Telugu",
        "duration_mins": 182,
        "certificate": "UA",
        "rating": "9.5/10",
        "formats": ["PCX", "3D", "Dolby Atmos"],
        "tagline": "Fire and water reunite on Hyderabad's largest cinema screens.",
        "synopsis": (
            "A special big-screen celebration of two revolutionaries whose unlikely friendship "
            "ignites an unstoppable movement against colonial tyranny."
        ),
        "cast": "Ram Charan, NTR Jr., Alia Bhatt, Ajay Devgn",
        "poster_theme": "ember",
        "is_active": True,
    },
    {
        "movie_id": "MOV-HINANNA",
        "title": "Hi Nanna",
        "genre": "Romance",
        "language": "Telugu",
        "duration_mins": 155,
        "certificate": "U",
        "rating": "9.0/10",
        "formats": ["2D", "Dolby Atmos"],
        "tagline": "Every bedtime story hides a memory waiting to be forgiven.",
        "synopsis": (
            "A devoted single father and fashion photographer in Mumbai bonds with his "
            "six-year-old daughter until a chance meeting brings the past back to life."
        ),
        "cast": "Nani, Mrunal Thakur, Kiara Khanna",
        "poster_theme": "teal",
        "is_active": True,
    },
    {
        "movie_id": "MOV-STREE2",
        "title": "Stree 2: Sarkate Ka Aatank",
        "genre": "Comedy",
        "language": "Hindi",
        "duration_mins": 149,
        "certificate": "UA",
        "rating": "8.9/10",
        "formats": ["2D", "Dolby 7.1"],
        "tagline": "Chanderi faces a headless menace—and only Stree can stop him.",
        "synopsis": (
            "Vicky and his eccentric friends team up with a mysterious ally when a terrifying "
            "new legend stalks the streets of Chanderi."
        ),
        "cast": "Rajkummar Rao, Shraddha Kapoor, Pankaj Tripathi",
        "poster_theme": "violet",
        "is_active": True,
    },
    {
        "movie_id": "MOV-INTERSTELLAR",
        "title": "Interstellar: 4K Laser Re-Release",
        "genre": "Sci-Fi",
        "language": "English",
        "duration_mins": 169,
        "certificate": "UA",
        "rating": "9.6/10",
        "formats": ["PCX", "4K Laser", "Dolby Atmos"],
        "tagline": "Mankind was born on Earth. It was never meant to die here.",
        "synopsis": (
            "A team of explorers journeys through a wormhole near Saturn in search of a "
            "habitable planet to ensure humanity's survival."
        ),
        "cast": "Matthew McConaughey, Anne Hathaway, Jessica Chastain",
        "poster_theme": "indigo",
        "is_active": True,
    },
    {
        "movie_id": "MOV-DUNE2",
        "title": "Dune: Part Two",
        "genre": "Drama",
        "language": "English",
        "duration_mins": 166,
        "certificate": "UA",
        "rating": "9.2/10",
        "formats": ["3D", "4DX", "Dolby Atmos"],
        "tagline": "Long live the fighters of Arrakis.",
        "synopsis": (
            "Paul Atreides unites with Chani and the Fremen while seeking revenge against "
            "the conspirators who destroyed his family."
        ),
        "cast": "Timothee Chalamet, Zendaya, Rebecca Ferguson",
        "poster_theme": "gold",
        "is_active": True,
    },
]


# ---------------------------------------------------------------------------
# AWS SDK Helpers (Uses EC2 IAM Instance Profile / Standard Credential Chain)
# ---------------------------------------------------------------------------
_type_serializer = TypeSerializer()


def get_dynamodb_resource():
    """Return the selected persistence adapter; AWS uses the EC2 instance profile."""
    if STORAGE_BACKEND == "dynamodb":
        return boto3.resource("dynamodb", region_name=AWS_REGION)
    from localdb import LocalDB
    return LocalDB()


def get_dynamodb_client():
    """Return a low-level client for atomic DynamoDB transactions."""
    if STORAGE_BACKEND == "dynamodb":
        return boto3.client("dynamodb", region_name=AWS_REGION)
    from localdb import LocalClient
    return LocalClient()


def get_sns_client():
    return boto3.client("sns", region_name=AWS_REGION)


def to_ddb_value(value):
    """Serialize a Python value to low-level DynamoDB AttributeValue format."""
    if isinstance(value, float):
        value = Decimal(str(value))
    return _type_serializer.serialize(value)


def to_ddb_item(mapping):
    """Serialize a Python dict into a low-level DynamoDB Item dict."""
    return {k: to_ddb_value(v) for k, v in mapping.items()}


def from_ddb_decimals(obj):
    """Convert DynamoDB Decimal values recursively to int/float for JSON/templates."""
    if isinstance(obj, list):
        return [from_ddb_decimals(i) for i in obj]
    if isinstance(obj, dict):
        return {k: from_ddb_decimals(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    return obj


def scan_all_items(table, **kwargs):
    """Scan a DynamoDB table handling LastEvaluatedKey pagination completely."""
    items = []
    params = dict(kwargs)
    while True:
        response = table.scan(**params)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        params["ExclusiveStartKey"] = last_key
    return [from_ddb_decimals(item) for item in items]


def query_all_items(table, **kwargs):
    """Query a DynamoDB table or GSI handling LastEvaluatedKey pagination completely."""
    items = []
    params = dict(kwargs)
    while True:
        response = table.query(**params)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        params["ExclusiveStartKey"] = last_key
    return [from_ddb_decimals(item) for item in items]


# ---------------------------------------------------------------------------
# Security, Validation, and Time Helpers
# ---------------------------------------------------------------------------
def now_ist():
    return datetime.now(IST_OFFSET)


def now_utc_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


@app.context_processor
def inject_template_globals():
    return {
        "csrf_token": get_csrf_token,
        "current_user": {
            "email": session.get("user_email"),
            "user_id": session.get("user_id"),
            "name": session.get("user_name"),
            "role": session.get("role", "guest"),
            "preferred_locality": session.get("preferred_locality", "All Hyderabad"),
        }
        if session.get("user_email")
        else None,
        "hyderabad_localities": localities_for_city(session.get("selected_city", "Hyderabad")),
        "hyderabad_theaters": theaters_for_city(session.get("selected_city", "Hyderabad")),
        "supported_cities": SUPPORTED_CITIES,
        "selected_city": session.get("selected_city", "Hyderabad"),
        "sns_configured": bool(SNS_TOPIC_ARN),
        "aws_region": AWS_REGION,
        "supported_cities": sorted(set(SUPPORTED_CITIES) | {t.get("city", "") for t in CITY_THEATERS if t.get("city")}),
    }


_integrity_repair_done = False


def repair_existing_data():
    """One-time, non-destructive repair of orphaned and stale show data."""
    global _integrity_repair_done
    if _integrity_repair_done:
        return
    _integrity_repair_done = True
    try:
        ddb = get_dynamodb_resource()
        valid_theatre_ids = {t.get("theater_id") for t in CITY_THEATERS}
        today = now_ist().strftime("%Y-%m-%d")
        movies_table = ddb.Table(MOVIES_TABLE_NAME)
        shows_table = ddb.Table(SHOWS_TABLE_NAME)
        for movie in scan_all_items(movies_table):
            ids = movie.get("theater_ids", []) or []
            cleaned = [tid for tid in ids if tid in valid_theatre_ids]
            if cleaned != ids:
                movies_table.update_item(Key={"movie_id": movie["movie_id"]},
                    UpdateExpression="SET theater_ids = :ids", ExpressionAttributeValues={":ids": cleaned})
        shows = scan_all_items(shows_table)
        groups = {}
        for show in shows:
            key = (show.get("movie_id"), show.get("theater_id"), show.get("show_date"), show.get("show_time"))
            groups.setdefault(key, []).append(show)
        for key, group in groups.items():
            # Keep the record with the most occupied seats to preserve the best booking state.
            keeper = max(group, key=lambda x: len(x.get("booked_seats_map", {}) or {}))
            for show in group:
                should_disable = (
                    show.get("theater_id") not in valid_theatre_ids
                    or (show.get("show_date", "") and show.get("show_date", "") < today)
                    or (len(group) > 1 and show.get("show_id") != keeper.get("show_id"))
                )
                if should_disable and show.get("is_active", True):
                    shows_table.update_item(Key={"show_id": show["show_id"]},
                        UpdateExpression="SET is_active = :inactive", ExpressionAttributeValues={":inactive": False})
    except (ClientError, BotoCoreError, OSError, sqlite3.Error):
        logger.exception("Automatic data integrity repair could not complete; application will continue.")


@app.before_request
def enforce_csrf():
    repair_existing_data()
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        session_token = session.get("_csrf_token")
        submitted_token = request.form.get("csrf_token") or request.headers.get(
            "X-CSRF-Token"
        )
        if not session_token or not submitted_token or not secrets.compare_digest(
            session_token, submitted_token
        ):
            logger.warning("CSRF validation failed on path=%s", request.path)
            if request.is_json or request.path.startswith("/api/"):
                return jsonify({"error": "Invalid or expired CSRF token."}), 403
            flash("Your session form token expired. Please try submitting again.", "danger")
            return redirect(request.referrer or url_for("index"))


@app.after_request
def apply_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_email"):
            flash("Please log in to continue with your booking.", "warning")
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_email"):
            flash("Admin login is required.", "warning")
            return redirect(url_for("login", next=request.path))
        if session.get("role") != "admin":
            flash("Access denied: Administrator privileges are required.", "danger")
            return redirect(url_for("index")), 403
        return view(*args, **kwargs)

    return wrapped


def is_safe_next_url(target):
    return bool(target and target.startswith("/") and not target.startswith("//"))


def validate_password_strength(password):
    if len(password) < 8:
        return "Password must be at least 8 characters long."
    if not PASSWORD_LETTER_RE.search(password) or not PASSWORD_DIGIT_RE.search(password):
        return "Password must include at least one letter and one number."
    return None


def compute_seat_pricing(seat_codes, show_pricing=None):
    """Calculate authoritative server-side INR pricing from seat tiers."""
    pricing = show_pricing or DEFAULT_PRICING
    tier_prices = {
        "recliner": int(pricing.get("recliner", DEFAULT_PRICING["recliner"])),
        "executive": int(pricing.get("executive", DEFAULT_PRICING["executive"])),
        "classic": int(pricing.get("classic", DEFAULT_PRICING["classic"])),
    }
    subtotal = 0
    seat_details = []
    for code in seat_codes:
        row_letter = code[0]
        row_meta = VALID_SEAT_TIERS[row_letter]
        unit_price = tier_prices[row_meta["tier"]]
        subtotal += unit_price
        seat_details.append(
            {
                "seat": code,
                "tier_label": row_meta["label"],
                "price_inr": unit_price,
            }
        )
    base_fee = CONVENIENCE_FEE_PER_SEAT * len(seat_codes)
    gst_fee = round(base_fee * GST_RATE)
    convenience_fee = base_fee + gst_fee
    total = subtotal + convenience_fee
    return {
        "seat_details": seat_details,
        "subtotal_inr": subtotal,
        "convenience_fee_inr": convenience_fee,
        "total_amount_inr": total,
    }


def format_aws_error_message(exc):
    """Return a clean, beginner-friendly message without leaking credentials."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "UnknownAWSError")
        if code in ("AccessDeniedException", "UnauthorizedOperation", "AccessDenied"):
            return (
                "AWS permission denied. Verify the EC2 IAM Role policy includes DynamoDB/SNS "
                "permissions for MovieMagic tables and topic."
            )
        if code == "ResourceNotFoundException":
            return (
                "Required DynamoDB table was not found in Region "
                f"{AWS_REGION}. Run 'flask init-db' with the required setup permissions."
            )
        return f"AWS service error ({code}). Check application logs and AWS configuration."
    return "Unable to reach AWS services. Verify network connectivity, Region, and IAM role."


# ---------------------------------------------------------------------------
# Showtime Generation Helpers (Real-Time Dates Anchored to Server IST Date)
# ---------------------------------------------------------------------------
def build_sample_shows_for_dates(days=3):
    """Generate sample showtimes for every configured city and its starter theatres."""
    today = now_ist().date()
    time_slots = [("10:30 AM", "10:30", "Morning"), ("01:45 PM", "13:45", "Matinee"),
                  ("06:15 PM", "18:15", "Evening"), ("09:45 PM", "21:45", "Night")]
    shows = []
    for city in SUPPORTED_CITIES:
        city_theaters = theaters_for_city(city)
        if not city_theaters:
            continue
        for day_idx in range(days):
            show_date = (today + timedelta(days=day_idx)).strftime("%Y-%m-%d")
            for m_idx, movie in enumerate(SAMPLE_MOVIES):
                for slot_idx, (display_time, time_24, _label) in enumerate(time_slots):
                    theater = city_theaters[(m_idx + slot_idx + day_idx) % len(city_theaters)]
                    show_format = movie["formats"][slot_idx % len(movie["formats"])]
                    short_th = theater["theater_id"].replace("TH-", "")
                    short_mov = movie["movie_id"].replace("MOV-", "")
                    show_id = f"SHW-{short_mov}-{short_th}-{show_date.replace('-', '')}-{time_24.replace(':', '')}"
                    seeded_booked = {}
                    if slot_idx == 2:
                        for seat in ("D4", "D5", "D6", "E4", "E5", "E6", "B5", "B6"):
                            seeded_booked[seat] = "DEMO-SEED"
                    elif slot_idx == 3:
                        for seat in ("C3", "C4", "D5", "D6"):
                            seeded_booked[seat] = "DEMO-SEED"
                    total_seats = len(ALL_VALID_SEATS)
                    shows.append({"show_id":show_id, "movie_id":movie["movie_id"], "movie_title":movie["title"],
                        "theater_id":theater["theater_id"], "theater_name":theater["theater_name"],
                        "locality":theater["locality"], "city":city, "screen_name":f"Screen {(slot_idx % 4)+1} ({show_format})",
                        "show_format":show_format, "show_date":show_date, "show_time":display_time,
                        "show_datetime":f"{show_date}T{time_24}", "total_seats":total_seats,
                        "available_seats":total_seats-len(seeded_booked), "pricing":dict(DEFAULT_PRICING),
                        "booked_seats_map":seeded_booked, "is_active":True})
    return shows


def seed_movies_and_shows_to_ddb():
    """Idempotently seed movies and upcoming shows for all supported cities."""
    ddb = get_dynamodb_resource()
    movies_table = ddb.Table(MOVIES_TABLE_NAME)
    shows_table = ddb.Table(SHOWS_TABLE_NAME)

    movies_created = 0
    for movie in SAMPLE_MOVIES:
        item = dict(movie)
        item["created_at"] = now_utc_iso()
        try:
            movies_table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(movie_id)",
            )
            movies_created += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    shows_created = 0
    for show in build_sample_shows_for_dates(days=3):
        try:
            shows_table.put_item(
                Item=show,
                ConditionExpression="attribute_not_exists(show_id)",
            )
            shows_created += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    return movies_created, shows_created


# ---------------------------------------------------------------------------
# Amazon SNS Helpers
# ---------------------------------------------------------------------------
def publish_booking_sns_notification(booking, user_id):
    """
    Publish a non-PII booking confirmation message to Amazon SNS.
    Returns (sns_status, sns_message_id, user_notice).
    Note: SNS publish success means AWS accepted the message for fan-out,
    not guaranteed inbox delivery (email recipients must confirm their SNS subscription).
    """
    if not SNS_TOPIC_ARN:
        return (
            "SKIPPED_NOT_CONFIGURED",
            "",
            f"SNS_TOPIC_ARN is not configured. Booking saved in {STORAGE_BACKEND.upper()} without email alert.",
        )

    subject = f"MovieMagic Booking Confirmed: {booking['booking_id']}"
    # Privacy safeguard: Do not include customer email, phone, or sensitive PII in SNS payloads
    message = (
        f"MovieMagic Ticket Booking Confirmation\n"
        f"------------------------------------\n"
        f"Booking Reference : {booking['booking_id']}\n"
        f"Movie             : {booking['movie_title']} ({booking['show_format']})\n"
        f"Cinema (Hyderabad): {booking['theater_name']} - {booking['locality']}\n"
        f"Screen            : {booking['screen_name']}\n"
        f"Showtime          : {booking['show_date']} at {booking['show_time']}\n"
        f"Seats             : {', '.join(booking['seats'])}\n"
        f"Total Paid (INR)  : Rs. {booking['total_amount_inr']}\n"
        f"Status            : CONFIRMED\n\n"
        f"Please sign in to your MovieMagic My Bookings dashboard for full ticket details."
    )

    try:
        sns = get_sns_client()
        resp = sns.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=subject[:100],
            Message=message,
            MessageAttributes={
                "user_id": {"DataType": "String", "StringValue": str(user_id)},
                "event_type": {"DataType": "String", "StringValue": "BOOKING_CONFIRMED"},
            },
        )
        msg_id = resp.get("MessageId", "")
        logger.info(
            "SNS publish accepted for booking_id=%s message_id=%s",
            booking["booking_id"],
            msg_id,
        )
        return (
            "ACCEPTED_BY_SNS",
            msg_id,
            "Notification accepted by Amazon SNS. Confirmed subscribers receive the email.",
        )
    except (ClientError, BotoCoreError) as exc:
        logger.error(
            "SNS publish failed for booking_id=%s error=%s",
            booking["booking_id"],
            str(exc),
        )
        return (
            "FAILED",
            "",
            f"Booking saved in {STORAGE_BACKEND.upper()}, but Amazon SNS publish failed. Check IAM/SNS config.",
        )


def subscribe_user_email_to_sns(email, user_id):
    """Subscribe a user's email to SNS with a per-user FilterPolicy."""
    if not SNS_TOPIC_ARN:
        return False, "SNS_TOPIC_ARN is not configured on this server."
    try:
        sns = get_sns_client()
        filter_policy = {"user_id": [str(user_id)]}
        resp = sns.subscribe(
            TopicArn=SNS_TOPIC_ARN,
            Protocol="email",
            Endpoint=email,
            Attributes={"FilterPolicy": json.dumps(filter_policy)},
            ReturnSubscriptionArn=True,
        )
        sub_arn = resp.get("SubscriptionArn", "PendingConfirmation")
        logger.info("SNS email subscription initiated status=%s", sub_arn)
        return (
            True,
            "Subscription request sent to AWS SNS. Please check your inbox and click "
            "'Confirm subscription' before email alerts can be delivered.",
        )
    except (ClientError, BotoCoreError) as exc:
        logger.error("SNS subscribe failed: %s", str(exc))
        return False, format_aws_error_message(exc)


# ---------------------------------------------------------------------------
# Web Routes: Public Catalog & Discovery
# ---------------------------------------------------------------------------
@app.route("/health")
def health():
    return jsonify(
        {
            "status": "ok",
            "service": "MOVIE HOST",
            "region": AWS_REGION,
            "storage_backend": STORAGE_BACKEND,
            "sns_configured": bool(SNS_TOPIC_ARN),
            "timestamp_ist": now_ist().isoformat(),
        }
    )


@app.route("/")
def index():
    """Theatre-first public homepage."""
    return redirect(url_for("theatre_directory"))


@app.route("/movies/<movie_id>")
def movie_detail(movie_id):
    selected_city = session.get("selected_city", "Hyderabad")
    if selected_city not in SUPPORTED_CITIES:
        selected_city = "Hyderabad"
    selected_date = request.args.get("date", "").strip()
    selected_locality = request.args.get("locality", session.get("selected_locality", "")).strip()
    if selected_locality and selected_locality not in localities_for_city(selected_city):
        selected_locality = ""
    selected_format = request.args.get("format", "").strip()

    try:
        ddb = get_dynamodb_resource()
        movie_resp = ddb.Table(MOVIES_TABLE_NAME).get_item(Key={"movie_id": movie_id})
        movie = movie_resp.get("Item")
        if not movie:
            flash("Movie not found.", "warning")
            return redirect(url_for("index"))
        movie = from_ddb_decimals(movie)
        trailer_id = youtube_video_id(movie.get("trailer_url", ""))
        movie["trailer_embed_url"] = (
            f"https://www.youtube-nocookie.com/embed/{trailer_id}?autoplay=1&mute=1&playsinline=1&rel=0"
            if trailer_id else None
        )

        shows = query_all_items(
            ddb.Table(SHOWS_TABLE_NAME),
            IndexName="MovieShowsIndex",
            KeyConditionExpression=Key("movie_id").eq(movie_id),
        )
        shows = [s for s in shows if s.get("is_active", True) and s.get("city", "Hyderabad") == selected_city]
    except (ClientError, BotoCoreError) as exc:
        logger.error("Failed fetching movie_detail for %s: %s", movie_id, str(exc))
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("index"))

    available_dates = sorted({s.get("show_date", "") for s in shows if s.get("show_date")})
    today_str = now_ist().strftime("%Y-%m-%d")
    upcoming_dates = [d for d in available_dates if d >= today_str] or available_dates
    if not selected_date or selected_date not in available_dates:
        selected_date = upcoming_dates[0] if upcoming_dates else today_str

    theaters_map = {}
    for show in shows:
        if show.get("show_date") != selected_date:
            continue
        if selected_locality and show.get("locality") != selected_locality:
            continue
        if selected_format and show.get("show_format") != selected_format:
            continue

        tid = show.get("theater_id", show.get("theater_name"))
        group = theaters_map.setdefault(
            tid,
            {
                "theater_id": tid,
                "theater_name": show.get("theater_name", "Hyderabad Cinema"),
                "locality": show.get("locality", "Hyderabad"),
                "shows": [],
            },
        )
        avail = int(show.get("available_seats", 0))
        total = max(int(show.get("total_seats", 80)), 1)
        ratio = avail / total
        if avail <= 0:
            status_badge = "sold-out"
            status_label = "Sold Out"
        elif ratio <= 0.25:
            status_badge = "almost-full"
            status_label = f"Almost Full ({avail} left)"
        elif ratio <= 0.65:
            status_badge = "fast-filling"
            status_label = f"Fast Filling ({avail} left)"
        else:
            status_badge = "available"
            status_label = f"Available ({avail} seats)"

        show_copy = dict(show)
        show_copy["status_badge"] = status_badge
        show_copy["status_label"] = status_label
        group["shows"].append(show_copy)

    theater_groups = sorted(theaters_map.values(), key=lambda g: g["theater_name"])
    for group in theater_groups:
        group["shows"].sort(key=lambda s: s.get("show_datetime", ""))

    return render_template(
        "movie_detail.html",
        movie=movie,
        available_dates=upcoming_dates,
        selected_date=selected_date,
        selected_city=selected_city,
        selected_locality=selected_locality,
        selected_format=selected_format,
        theater_groups=theater_groups,
        today_str=today_str,
    )


# ---------------------------------------------------------------------------
# Web Routes: Authentication
# ---------------------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        preferred_locality = request.form.get("preferred_locality", "Gachibowli").strip()
        subscribe_sns = request.form.get("subscribe_sns") == "on"

        if not full_name or len(full_name) < 2:
            flash("Please enter your full name (at least 2 characters).", "danger")
            return render_template("register.html"), 400
        if not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return render_template("register.html"), 400
        pw_error = validate_password_strength(password)
        if pw_error:
            flash(pw_error, "danger")
            return render_template("register.html"), 400
        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return render_template("register.html"), 400
        if preferred_locality not in HYDERABAD_LOCALITIES:
            preferred_locality = "Gachibowli"

        user_id = f"USR-{uuid.uuid4().hex[:10].upper()}"
        user_item = {
            "email": email,
            "user_id": user_id,
            "full_name": full_name,
            "password_hash": generate_password_hash(password, method="pbkdf2:sha256"),
            "role": "user",
            "preferred_locality": preferred_locality,
            "sns_subscription_status": "NOT_SUBSCRIBED",
            "created_at": now_utc_iso(),
        }

        try:
            ddb = get_dynamodb_resource()
            users_table = ddb.Table(USERS_TABLE_NAME)
            users_table.put_item(
                Item=user_item,
                ConditionExpression="attribute_not_exists(email)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                flash("An account with this email already exists. Please log in.", "warning")
                return redirect(url_for("login"))
            logger.error("Registration DynamoDB error: %s", str(exc))
            flash(format_aws_error_message(exc), "danger")
            return render_template("register.html"), 500
        except BotoCoreError as exc:
            logger.error("Registration BotoCore error: %s", str(exc))
            flash(format_aws_error_message(exc), "danger")
            return render_template("register.html"), 500

        if subscribe_sns and SNS_TOPIC_ARN:
            ok, msg = subscribe_user_email_to_sns(email, user_id)
            if ok:
                try:
                    ddb.Table(USERS_TABLE_NAME).update_item(
                        Key={"email": email},
                        UpdateExpression="SET sns_subscription_status = :s",
                        ExpressionAttributeValues={":s": "PENDING_CONFIRMATION"},
                    )
                except (ClientError, BotoCoreError):
                    pass
                flash(msg, "info")
            else:
                flash(f"Account created, but SNS subscription could not be started: {msg}", "warning")

        session.clear()
        session.permanent = True
        session["user_email"] = email
        session["user_id"] = user_id
        session["user_name"] = full_name
        session["role"] = "user"
        session["preferred_locality"] = preferred_locality
        flash("Welcome to MovieMagic Hyderabad! Your account is ready.", "success")
        return redirect(url_for("index"))

    return render_template("register.html")


def _login_rate_limit_db():
    db_path = os.environ.get("MOVIEMAGIC_DB_PATH", "moviemagic.db")
    if not os.path.isabs(db_path):
        db_path = os.path.join(app.root_path, db_path)
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    return db_path


def login_is_rate_limited(ip_address):
    now = datetime.now(timezone.utc).timestamp()
    with sqlite3.connect(_login_rate_limit_db(), timeout=20) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS login_rate_limits (ip_address TEXT PRIMARY KEY, window_started REAL NOT NULL, failed_count INTEGER NOT NULL, locked_until REAL NOT NULL DEFAULT 0)")
        row = conn.execute("SELECT window_started, failed_count, locked_until FROM login_rate_limits WHERE ip_address=?", (ip_address,)).fetchone()
        if not row:
            return False
        window_started, failed_count, locked_until = row
        if locked_until > now:
            return True
        if now - window_started >= 900:
            conn.execute("DELETE FROM login_rate_limits WHERE ip_address=?", (ip_address,))
            return False
        return failed_count >= 8


def record_failed_login(ip_address):
    now = datetime.now(timezone.utc).timestamp()
    with sqlite3.connect(_login_rate_limit_db(), timeout=20) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS login_rate_limits (ip_address TEXT PRIMARY KEY, window_started REAL NOT NULL, failed_count INTEGER NOT NULL, locked_until REAL NOT NULL DEFAULT 0)")
        row = conn.execute("SELECT window_started, failed_count FROM login_rate_limits WHERE ip_address=?", (ip_address,)).fetchone()
        if not row or now - row[0] >= 900:
            conn.execute("INSERT INTO login_rate_limits(ip_address,window_started,failed_count,locked_until) VALUES(?,?,1,0) ON CONFLICT(ip_address) DO UPDATE SET window_started=excluded.window_started, failed_count=1, locked_until=0", (ip_address, now))
        else:
            count = row[1] + 1
            locked_until = now + 900 if count >= 8 else 0
            conn.execute("UPDATE login_rate_limits SET failed_count=?, locked_until=? WHERE ip_address=?", (count, locked_until, ip_address))


def clear_failed_logins(ip_address):
    with sqlite3.connect(_login_rate_limit_db(), timeout=20) as conn:
        conn.execute("DELETE FROM login_rate_limits WHERE ip_address=?", (ip_address,))


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.args.get("next", "") or request.form.get("next", "")
    if request.method == "POST":
        client_ip = request.remote_addr or "unknown"
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        rate_key = f"{client_ip}|{email[:254]}"
        if login_is_rate_limited(rate_key):
            flash("Too many unsuccessful sign-in attempts. Please try again in 15 minutes.", "danger")
            return render_template("login.html", next_url=next_url), 429

        if not EMAIL_REGEX.match(email) or not password:
            flash("Please enter a valid email and password.", "danger")
            return render_template("login.html", next_url=next_url), 400

        try:
            ddb = get_dynamodb_resource()
            resp = ddb.Table(USERS_TABLE_NAME).get_item(Key={"email": email})
            user = resp.get("Item")
        except (ClientError, BotoCoreError) as exc:
            logger.error("Login DynamoDB error: %s", str(exc))
            flash(format_aws_error_message(exc), "danger")
            return render_template("login.html", next_url=next_url), 500

        if not user or not check_password_hash(user.get("password_hash", ""), password):
            record_failed_login(rate_key)
            flash("Invalid email or password.", "danger")
            return render_template("login.html", next_url=next_url), 401

        clear_failed_logins(rate_key)
        session.clear()
        session.permanent = True
        session["user_email"] = user["email"]
        session["user_id"] = user.get("user_id", "")
        session["user_name"] = user.get("full_name", "MovieMagic User")
        session["role"] = user.get("role", "user")
        session["preferred_locality"] = user.get("preferred_locality", "Gachibowli")

        flash(f"Welcome back, {session['user_name']}!", "success")
        if is_safe_next_url(next_url):
            return redirect(next_url)
        if session["role"] == "admin":
            return redirect(url_for("admin_dashboard"))
        return redirect(url_for("index"))

    return render_template("login.html", next_url=next_url)


def _send_password_reset_email(recipient, reset_url):
    host = os.environ.get("SMTP_HOST", "").strip()
    username = os.environ.get("SMTP_USERNAME", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM_EMAIL", username).strip()
    if not all([host, username, password, sender]):
        logger.warning("Password reset requested but SMTP is not configured.")
        return False
    message = EmailMessage()
    message["Subject"] = "MOVIE HOST password reset"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        "A password reset was requested for your MOVIE HOST account.\n\n"
        f"Use this one-time link within 30 minutes: {reset_url}\n\n"
        "If you did not request this, ignore this email."
    )
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=15) as smtp:
        smtp.ehlo()
        if os.environ.get("SMTP_USE_TLS", "true").lower() == "true":
            smtp.starttls()
            smtp.ehlo()
        smtp.login(username, password)
        smtp.send_message(message)
    return True


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if EMAIL_REGEX.match(email):
            try:
                user = get_dynamodb_resource().Table(USERS_TABLE_NAME).get_item(Key={"email": email}).get("Item")
                if user:
                    serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="movie-host-password-reset")
                    token = serializer.dumps(email)
                    reset_url = url_for("reset_password", token=token, _external=True)
                    try:
                        if not _send_password_reset_email(email, reset_url):
                            logger.warning("Password reset email not sent because SMTP configuration is missing.")
                    except (OSError, smtplib.SMTPException) as exc:
                        logger.error("Password reset email delivery failed: %s", exc.__class__.__name__)
            except (ClientError, BotoCoreError):
                logger.exception("Password reset lookup failed")
        flash("If an account exists for that email and email delivery is configured, a password reset link will be sent.", "info")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="movie-host-password-reset")
    try:
        email = serializer.loads(token, max_age=1800)
    except SignatureExpired:
        flash("This password reset link has expired. Request a new one.", "warning")
        return redirect(url_for("forgot_password"))
    except BadSignature:
        abort(400)
    if request.method == "POST":
        password = request.form.get("password", "")
        error = validate_password_strength(password)
        if error:
            flash(error, "danger")
            return render_template("reset_password.html")
        try:
            get_dynamodb_resource().Table(USERS_TABLE_NAME).update_item(
                Key={"email": email}, UpdateExpression="SET password_hash = :hash",
                ExpressionAttributeValues={":hash": generate_password_hash(password, method="pbkdf2:sha256")},
            )
            flash("Your password has been updated. Please sign in.", "success")
            return redirect(url_for("login"))
        except (ClientError, BotoCoreError) as exc:
            flash(format_aws_error_message(exc), "danger")
    return render_template("reset_password.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been logged out securely.", "info")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Web Routes: 3D Seat Selection, Real-Time Seat API, & Atomic Booking
# ---------------------------------------------------------------------------
@app.route("/shows/<show_id>/seats")
def seat_selection(show_id):
    try:
        ddb = get_dynamodb_resource()
        show_resp = ddb.Table(SHOWS_TABLE_NAME).get_item(Key={"show_id": show_id})
        show = show_resp.get("Item")
        if not show:
            flash("Showtime not found.", "warning")
            return redirect(url_for("index"))
        show = from_ddb_decimals(show)

        movie_resp = ddb.Table(MOVIES_TABLE_NAME).get_item(
            Key={"movie_id": show["movie_id"]}
        )
        movie = from_ddb_decimals(movie_resp.get("Item") or {})
    except (ClientError, BotoCoreError) as exc:
        logger.error("Failed loading seat map for show_id=%s: %s", show_id, str(exc))
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("index"))

    booked_seats = sorted(show.get("booked_seats_map", {}).keys())
    pricing = show.get("pricing") or DEFAULT_PRICING

    return render_template(
        "seat_selection.html",
        show=show,
        movie=movie,
        seat_rows=SEAT_ROWS,
        seat_cols=SEAT_COLS,
        booked_seats=booked_seats,
        pricing=pricing,
        max_seats=MAX_SEATS_PER_BOOKING,
        convenience_fee_per_seat=CONVENIENCE_FEE_PER_SEAT,
        gst_rate=GST_RATE,
    )


@app.route("/api/shows/<show_id>/seats")
def api_show_seats(show_id):
    """Real-time polling endpoint returning current booked seats from DynamoDB."""
    try:
        ddb = get_dynamodb_resource()
        resp = ddb.Table(SHOWS_TABLE_NAME).get_item(
            Key={"show_id": show_id},
            ConsistentRead=True,
        )
        show = resp.get("Item")
        if not show:
            return jsonify({"error": "Show not found"}), 404
        show = from_ddb_decimals(show)
        booked = sorted(show.get("booked_seats_map", {}).keys())
        return jsonify(
            {
                "show_id": show_id,
                "booked_seats": booked,
                "available_seats": int(show.get("available_seats", 0)),
                "total_seats": int(show.get("total_seats", len(ALL_VALID_SEATS))),
                "server_time_ist": now_ist().strftime("%H:%M:%S IST"),
            }
        )
    except (ClientError, BotoCoreError) as exc:
        logger.error("Real-time seat API failed for show_id=%s: %s", show_id, str(exc))
        return jsonify({"error": format_aws_error_message(exc)}), 500


@app.route("/shows/<show_id>/book", methods=["POST"])
@login_required
def book_tickets(show_id):
    raw_seats = request.form.get("selected_seats", "").strip()
    requested_seats = sorted(
        {s.strip().upper() for s in raw_seats.split(",") if s.strip()}
    )

    if not requested_seats:
        flash("Please select at least 1 seat before confirming.", "warning")
        return redirect(url_for("seat_selection", show_id=show_id))

    if len(requested_seats) > MAX_SEATS_PER_BOOKING:
        flash(
            f"You can book at most {MAX_SEATS_PER_BOOKING} seats in a single transaction.",
            "danger",
        )
        return redirect(url_for("seat_selection", show_id=show_id))

    invalid_seats = [s for s in requested_seats if s not in ALL_VALID_SEATS]
    if invalid_seats:
        flash(f"Invalid seat selection detected: {', '.join(invalid_seats)}.", "danger")
        return redirect(url_for("seat_selection", show_id=show_id))

    ddb_resource = get_dynamodb_resource()
    ddb_client = get_dynamodb_client()

    try:
        show_resp = ddb_resource.Table(SHOWS_TABLE_NAME).get_item(
            Key={"show_id": show_id},
            ConsistentRead=True,
        )
        show = show_resp.get("Item")
        if not show:
            flash("Showtime no longer exists.", "warning")
            return redirect(url_for("index"))
        show = from_ddb_decimals(show)
    except (ClientError, BotoCoreError) as exc:
        logger.error("Failed reading show before booking show_id=%s: %s", show_id, str(exc))
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("seat_selection", show_id=show_id))

    if int(show.get("available_seats", 0)) < len(requested_seats):
        flash("Not enough seats remain for this showtime.", "danger")
        return redirect(url_for("seat_selection", show_id=show_id))

    pricing_summary = compute_seat_pricing(requested_seats, show.get("pricing"))
    booking_id = f"BKG-{uuid.uuid4().hex[:8].upper()}"
    created_at = now_utc_iso()

    booking_item = {
        "booking_id": booking_id,
        "user_email": session["user_email"],
        "user_id": session.get("user_id", ""),
        "user_name": session.get("user_name", "MovieMagic User"),
        "show_id": show_id,
        "movie_id": show["movie_id"],
        "movie_title": show["movie_title"],
        "theater_name": show["theater_name"],
        "locality": show["locality"],
        "screen_name": show["screen_name"],
        "show_format": show["show_format"],
        "show_date": show["show_date"],
        "show_time": show["show_time"],
        "seats": requested_seats,
        "seat_count": len(requested_seats),
        "subtotal_inr": pricing_summary["subtotal_inr"],
        "convenience_fee_inr": pricing_summary["convenience_fee_inr"],
        "total_amount_inr": pricing_summary["total_amount_inr"],
        "status": "CONFIRMED",
        "sns_status": "PENDING_PUBLISH",
        "sns_message_id": "",
        "created_at": created_at,
    }

    # Build atomic DynamoDB TransactWriteItems to prevent double-booking races
    expr_names = {}
    set_clauses = []
    cond_clauses = ["available_seats >= :cnt"]

    for idx, seat_code in enumerate(requested_seats):
        alias = f"#s{idx}"
        expr_names[alias] = seat_code
        set_clauses.append(f"booked_seats_map.{alias} = :bid")
        cond_clauses.append(f"attribute_not_exists(booked_seats_map.{alias})")

    set_clauses.append("available_seats = available_seats - :cnt")
    update_expression = "SET " + ", ".join(set_clauses)
    condition_expression = " AND ".join(cond_clauses)

    try:
        ddb_client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": SHOWS_TABLE_NAME,
                        "Key": {"show_id": {"S": show_id}},
                        "UpdateExpression": update_expression,
                        "ConditionExpression": condition_expression,
                        "ExpressionAttributeNames": expr_names,
                        "ExpressionAttributeValues": {
                            ":bid": {"S": booking_id},
                            ":cnt": {"N": str(len(requested_seats))},
                        },
                    }
                },
                {
                    "Put": {
                        "TableName": BOOKINGS_TABLE_NAME,
                        "Item": to_ddb_item(booking_item),
                        "ConditionExpression": "attribute_not_exists(booking_id)",
                    }
                },
            ]
        )
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code == "TransactionCanceledException":
            logger.info("Seat conflict during concurrent booking show_id=%s", show_id)
            flash(
                "One or more of your selected seats were just booked by another user. "
                "Please select from the updated green seats.",
                "danger",
            )
            return redirect(url_for("seat_selection", show_id=show_id))
        logger.error("Booking transaction failed: %s", str(exc))
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("seat_selection", show_id=show_id))
    except BotoCoreError as exc:
        logger.error("Booking BotoCore error: %s", str(exc))
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("seat_selection", show_id=show_id))

    # Publish non-PII confirmation via Amazon SNS
    sns_status, sns_msg_id, sns_notice = publish_booking_sns_notification(
        booking_item, session.get("user_id", "")
    )
    try:
        ddb_resource.Table(BOOKINGS_TABLE_NAME).update_item(
            Key={"booking_id": booking_id},
            UpdateExpression="SET sns_status = :st, sns_message_id = :mid",
            ExpressionAttributeValues={":st": sns_status, ":mid": sns_msg_id},
        )
    except (ClientError, BotoCoreError) as exc:
        logger.warning("Failed updating sns_status for %s: %s", booking_id, str(exc))

    flash(f"Tickets confirmed! {sns_notice}", "success")
    return redirect(url_for("booking_confirmation", booking_id=booking_id))


@app.route("/bookings/<booking_id>")
@login_required
def booking_confirmation(booking_id):
    try:
        ddb = get_dynamodb_resource()
        resp = ddb.Table(BOOKINGS_TABLE_NAME).get_item(Key={"booking_id": booking_id})
        booking = resp.get("Item")
        if not booking:
            flash("Booking record not found.", "warning")
            return redirect(url_for("my_bookings"))
        booking = from_ddb_decimals(booking)

        if (
            booking.get("user_email") != session.get("user_email")
            and session.get("role") != "admin"
        ):
            abort(403)

        user_resp = ddb.Table(USERS_TABLE_NAME).get_item(
            Key={"email": session["user_email"]}
        )
        user_record = from_ddb_decimals(user_resp.get("Item") or {})
    except (ClientError, BotoCoreError) as exc:
        logger.error("Error loading booking %s: %s", booking_id, str(exc))
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("my_bookings"))

    return render_template(
        "booking_confirmation.html",
        booking=booking,
        sns_subscription_status=user_record.get(
            "sns_subscription_status", "NOT_SUBSCRIBED"
        ),
    )


@app.route("/sns/subscribe", methods=["POST"])
@login_required
def sns_subscribe():
    email = session["user_email"]
    user_id = session.get("user_id", "")
    ok, message = subscribe_user_email_to_sns(email, user_id)

    if ok:
        try:
            ddb = get_dynamodb_resource()
            ddb.Table(USERS_TABLE_NAME).update_item(
                Key={"email": email},
                UpdateExpression="SET sns_subscription_status = :s",
                ExpressionAttributeValues={":s": "PENDING_CONFIRMATION"},
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("Failed saving SNS status on user record: %s", str(exc))
        flash(message, "info")
    else:
        flash(message, "danger")

    return redirect(request.referrer or url_for("my_bookings"))


@app.route("/my-bookings")
@login_required
def my_bookings():
    bookings = []
    sns_subscription_status = "NOT_SUBSCRIBED"
    aws_error = None

    try:
        ddb = get_dynamodb_resource()
        bookings = query_all_items(
            ddb.Table(BOOKINGS_TABLE_NAME),
            IndexName="UserBookingsIndex",
            KeyConditionExpression=Key("user_email").eq(session["user_email"]),
            ScanIndexForward=False,
        )
        user_resp = ddb.Table(USERS_TABLE_NAME).get_item(
            Key={"email": session["user_email"]}
        )
        user_rec = user_resp.get("Item") or {}
        sns_subscription_status = user_rec.get(
            "sns_subscription_status", "NOT_SUBSCRIBED"
        )
    except (ClientError, BotoCoreError) as exc:
        logger.error("Failed loading my_bookings: %s", str(exc))
        aws_error = format_aws_error_message(exc)

    return render_template(
        "my_bookings.html",
        bookings=bookings,
        sns_subscription_status=sns_subscription_status,
        aws_error=aws_error,
    )


@app.route("/bookings/<booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id):
    ddb_resource = get_dynamodb_resource()
    ddb_client = get_dynamodb_client()

    try:
        resp = ddb_resource.Table(BOOKINGS_TABLE_NAME).get_item(
            Key={"booking_id": booking_id}
        )
        booking = resp.get("Item")
        if not booking:
            flash("Booking not found.", "warning")
            return redirect(url_for("my_bookings"))
        booking = from_ddb_decimals(booking)
    except (ClientError, BotoCoreError) as exc:
        flash(format_aws_error_message(exc), "danger")
        return redirect(url_for("my_bookings"))

    if (
        booking.get("user_email") != session.get("user_email")
        and session.get("role") != "admin"
    ):
        abort(403)

    if booking.get("status") != "CONFIRMED":
        flash("Only confirmed bookings can be cancelled.", "warning")
        return redirect(url_for("my_bookings"))

    seats = booking.get("seats", [])
    expr_names = {}
    remove_clauses = []
    cond_clauses = []

    for idx, seat_code in enumerate(seats):
        alias = f"#s{idx}"
        expr_names[alias] = seat_code
        remove_clauses.append(f"booked_seats_map.{alias}")
        cond_clauses.append(f"booked_seats_map.{alias} = :bid")

    show_update_expr = (
        f"SET available_seats = available_seats + :cnt REMOVE {', '.join(remove_clauses)}"
    )

    try:
        ddb_client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": BOOKINGS_TABLE_NAME,
                        "Key": {"booking_id": {"S": booking_id}},
                        "UpdateExpression": "SET #st = :cancelled, cancelled_at = :ts",
                        "ConditionExpression": "#st = :confirmed AND user_email = :uemail",
                        "ExpressionAttributeNames": {"#st": "status"},
                        "ExpressionAttributeValues": {
                            ":cancelled": {"S": "CANCELLED"},
                            ":confirmed": {"S": "CONFIRMED"},
                            ":uemail": {"S": booking["user_email"]},
                            ":ts": {"S": now_utc_iso()},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": SHOWS_TABLE_NAME,
                        "Key": {"show_id": {"S": booking["show_id"]}},
                        "UpdateExpression": show_update_expr,
                        "ConditionExpression": " AND ".join(cond_clauses),
                        "ExpressionAttributeNames": expr_names,
                        "ExpressionAttributeValues": {
                            ":bid": {"S": booking_id},
                            ":cnt": {"N": str(len(seats))},
                        },
                    }
                },
            ]
        )
        flash(
            f"Booking {booking_id} cancelled and seats ({', '.join(seats)}) released.",
            "info",
        )
    except ClientError as exc:
        logger.error("Cancel booking transaction failed: %s", str(exc))
        flash(format_aws_error_message(exc), "danger")
    except BotoCoreError as exc:
        flash(format_aws_error_message(exc), "danger")

    return redirect(url_for("my_bookings"))


# ---------------------------------------------------------------------------
# Web Routes: Admin Dashboard (Hyderabad Catalog & Showtime Management)
# ---------------------------------------------------------------------------
@app.route("/admin")
@admin_required
def admin_dashboard():
    movies = []
    shows = []
    bookings = []
    selected_city = session.get("selected_city", "Hyderabad")
    if selected_city not in SUPPORTED_CITIES:
        selected_city = "Hyderabad"
    aws_error = None

    try:
        ddb = get_dynamodb_resource()
        movies = [m for m in scan_all_items(ddb.Table(MOVIES_TABLE_NAME)) if m.get("is_active", True)]
        shows = scan_all_items(ddb.Table(SHOWS_TABLE_NAME))
        shows = [show for show in shows if show.get("city", "Hyderabad") == selected_city]
        bookings = scan_all_items(ddb.Table(BOOKINGS_TABLE_NAME))
    except (ClientError, BotoCoreError) as exc:
        logger.error("Admin dashboard scan failed: %s", str(exc))
        aws_error = format_aws_error_message(exc)

    movies.sort(key=lambda m: m.get("title", ""))
    shows.sort(key=lambda s: s.get("show_datetime", ""), reverse=True)
    bookings.sort(key=lambda b: b.get("created_at", ""), reverse=True)

    confirmed_bookings = [b for b in bookings if b.get("status") == "CONFIRMED"]
    total_revenue = sum(int(b.get("total_amount_inr", 0)) for b in confirmed_bookings)

    return render_template(
        "admin_dashboard.html",
        movies=movies,
        shows=shows[:40],
        total_shows_count=len(shows),
        bookings=bookings[:25],
        confirmed_count=len(confirmed_bookings),
        total_revenue=total_revenue,
        today_str=now_ist().strftime("%Y-%m-%d"),
        selected_city=selected_city,
        theatres=theaters_for_city(selected_city),
        all_theatres=CITY_THEATERS,
        theatre_images=theatre_media_map(),
        supported_cities=SUPPORTED_CITIES,
        aws_error=aws_error,
    )


@app.route("/admin/movies/<movie_id>/trailer", methods=["POST"])
@admin_required
def admin_update_movie_trailer(movie_id):
    trailer_url = request.form.get("trailer_url", "").strip()
    if trailer_url and not youtube_video_id(trailer_url):
        flash("Please enter a valid YouTube trailer URL (youtube.com/watch?v=... or youtu.be/...).", "danger")
        return redirect(url_for("admin_dashboard"))
    try:
        ddb = get_dynamodb_resource()
        ddb.Table(MOVIES_TABLE_NAME).update_item(
            Key={"movie_id": movie_id},
            UpdateExpression="SET trailer_url = :url",
            ExpressionAttributeValues={":url": trailer_url},
        )
        flash("Movie trailer link updated.", "success")
    except (ClientError, BotoCoreError) as exc:
        flash(format_aws_error_message(exc), "danger")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/movies/<movie_id>/cinema-trailer", methods=["POST"])
@admin_required
def admin_update_cinema_trailer(movie_id):
    """Save the separate trailer that is shown on the cinema screen during seat selection."""
    trailer_url = request.form.get("cinema_trailer_url", "").strip()
    if trailer_url and not youtube_video_id(trailer_url):
        flash("Please enter a valid YouTube URL for the cinema-screen trailer.", "danger")
        return redirect(url_for("admin_dashboard"))
    try:
        ddb = get_dynamodb_resource()
        ddb.Table(MOVIES_TABLE_NAME).update_item(
            Key={"movie_id": movie_id},
            UpdateExpression="SET cinema_trailer_url = :url",
            ExpressionAttributeValues={":url": trailer_url},
        )
        flash("Cinema-screen trailer link updated.", "success")
    except (ClientError, BotoCoreError) as exc:
        flash(format_aws_error_message(exc), "danger")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/movies/<movie_id>/poster", methods=["POST"])
@admin_required
def admin_update_movie_poster(movie_id):
    poster_file = request.files.get("poster_image")
    if not poster_file or not poster_file.filename:
        flash("Choose a poster image first.", "danger")
        return redirect(url_for("admin_dashboard"))
    try:
        poster_path = save_movie_poster(poster_file)
        get_dynamodb_resource().Table(MOVIES_TABLE_NAME).update_item(
            Key={"movie_id": movie_id}, UpdateExpression="SET poster_image = :poster",
            ExpressionAttributeValues={":poster": poster_path})
        flash("Movie poster updated.", "success")
    except (ValueError, ClientError, BotoCoreError) as exc:
        flash(str(exc) if isinstance(exc, ValueError) else format_aws_error_message(exc), "danger")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/movies", methods=["POST"])
@admin_required
def admin_add_movie():
    title = request.form.get("title", "").strip()
    genre = request.form.get("genre", "Action").strip()
    language = request.form.get("language", "Telugu").strip()
    certificate = request.form.get("certificate", "UA").strip()
    rating = request.form.get("rating", "8.8/10").strip()
    tagline = request.form.get("tagline", "").strip()
    synopsis = request.form.get("synopsis", "").strip()
    cast = request.form.get("cast", "").strip()
    poster_theme = request.form.get("poster_theme", "crimson").strip()
    poster_file = request.files.get("poster_image")
    trailer_url = request.form.get("trailer_url", "").strip()
    cinema_trailer_url = request.form.get("cinema_trailer_url", "").strip()
    assigned_theater_ids = [tid for tid in request.form.getlist("theater_ids") if any(t.get("theater_id") == tid for t in CITY_THEATERS)]
    formats_raw = request.form.get("formats", "2D, Dolby Atmos")
    if trailer_url and not youtube_video_id(trailer_url):
        flash("Please enter a valid YouTube trailer URL (youtube.com/watch?v=... or youtu.be/...).", "danger")
        return redirect(url_for("admin_dashboard"))
    if cinema_trailer_url and not youtube_video_id(cinema_trailer_url):
        flash("Please enter a valid YouTube URL for the cinema-screen trailer.", "danger")
        return redirect(url_for("admin_dashboard"))

    try:
        duration_mins = int(request.form.get("duration_mins", 150))
        if duration_mins < 40 or duration_mins > 300:
            raise ValueError()
    except ValueError:
        flash("Duration must be between 40 and 300 minutes.", "danger")
        return redirect(url_for("admin_dashboard"))

    if not title or not synopsis:
        flash("Movie title and synopsis are required.", "danger")
        return redirect(url_for("admin_dashboard"))

    formats = [f.strip() for f in formats_raw.split(",") if f.strip()] or ["2D"]
    slug = re.sub(r"[^A-Z0-9]", "", title.upper())[:8] or "MOVIE"
    movie_id = f"MOV-{slug}-{uuid.uuid4().hex[:4].upper()}"

    movie_item = {
        "movie_id": movie_id,
        "title": title,
        "genre": genre,
        "language": language,
        "duration_mins": duration_mins,
        "certificate": certificate,
        "rating": rating,
        "formats": formats,
        "tagline": tagline or f"Now showing in Hyderabad theaters ({language}).",
        "synopsis": synopsis,
        "cast": cast or "Featured Ensemble Cast",
        "poster_theme": poster_theme,
        "poster_image": "",
        "trailer_url": trailer_url,
        "cinema_trailer_url": cinema_trailer_url,
        "theater_ids": assigned_theater_ids,
        "is_active": True,
        "created_at": now_utc_iso(),
    }

    try:
        if poster_file and poster_file.filename:
            movie_item["poster_image"] = save_movie_poster(poster_file)
        ddb = get_dynamodb_resource()
        ddb.Table(MOVIES_TABLE_NAME).put_item(
            Item=movie_item,
            ConditionExpression="attribute_not_exists(movie_id)",
        )
        flash(f"Added movie '{title}' ({movie_id}) to the local database.", "success")
    except (ValueError, ClientError, BotoCoreError) as exc:
        flash(str(exc) if isinstance(exc, ValueError) else format_aws_error_message(exc), "danger")

    return redirect(url_for("admin_dashboard"))


@app.route("/admin/shows", methods=["POST"])
@admin_required
def admin_add_show():
    movie_id = request.form.get("movie_id", "").strip()
    theater_id = request.form.get("theater_id", "").strip()
    show_date = request.form.get("show_date", "").strip()
    show_time_24 = request.form.get("show_time_24", "18:30").strip()
    show_format = request.form.get("show_format", "2D").strip()
    screen_name = request.form.get("screen_name", "Screen 1 - Dolby Atmos").strip()

    theater = next((t for t in CITY_THEATERS if t["theater_id"] == theater_id), None)
    if not movie_id or not theater or not show_date:
        flash("Please select a valid movie, cinema in the selected city, and date.", "danger")
        return redirect(url_for("admin_dashboard"))

    try:
        parsed_time = datetime.strptime(show_time_24, "%H:%M")
        display_time = parsed_time.strftime("%I:%M %p")
        datetime.strptime(show_date, "%Y-%m-%d")
        if show_date < now_ist().strftime("%Y-%m-%d"):
            flash("Showtimes must be scheduled for today or a future date.", "danger")
            return redirect(url_for("admin_dashboard"))
    except ValueError:
        flash("Invalid date or time format.", "danger")
        return redirect(url_for("admin_dashboard"))

    try:
        ddb = get_dynamodb_resource()
        movie_resp = ddb.Table(MOVIES_TABLE_NAME).get_item(Key={"movie_id": movie_id})
        movie = movie_resp.get("Item")
        if not movie:
            flash("Selected movie was not found.", "danger")
            return redirect(url_for("admin_dashboard"))
        # Prevent duplicate active showtimes for the same movie, theatre, date and time.
        existing_shows = scan_all_items(ddb.Table(SHOWS_TABLE_NAME))
        duplicate = next((show for show in existing_shows
                          if show.get("is_active", True)
                          and show.get("movie_id") == movie_id
                          and show.get("theater_id") == theater_id
                          and show.get("show_date") == show_date
                          and show.get("show_time") == display_time), None)
        if duplicate:
            flash("An active showtime for this movie, theatre, date and time already exists.", "warning")
            return redirect(url_for("admin_dashboard"))

        assigned_ids = list(movie.get("theater_ids", []))
        if theater_id not in assigned_ids:
            assigned_ids.append(theater_id)
            ddb.Table(MOVIES_TABLE_NAME).update_item(
                Key={"movie_id": movie_id},
                UpdateExpression="SET theater_ids = :ids",
                ExpressionAttributeValues={":ids": assigned_ids},
            )

        show_id = f"SHW-{uuid.uuid4().hex[:10].upper()}"
        show_item = {
            "show_id": show_id,
            "movie_id": movie_id,
            "movie_title": movie["title"],
            "theater_id": theater["theater_id"],
            "theater_name": theater["theater_name"],
            "locality": theater["locality"],
            "city": theater.get("city", "Hyderabad"),
            "screen_name": screen_name or f"Screen 1 ({show_format})",
            "show_format": show_format,
            "show_date": show_date,
            "show_time": display_time,
            "show_datetime": f"{show_date}T{show_time_24}",
            "total_seats": len(ALL_VALID_SEATS),
            "available_seats": len(ALL_VALID_SEATS),
            "pricing": dict(DEFAULT_PRICING),
            "booked_seats_map": {},
            "is_active": True,
        }
        ddb.Table(SHOWS_TABLE_NAME).put_item(
            Item=show_item,
            ConditionExpression="attribute_not_exists(show_id)",
        )
        flash(
            f"Created showtime for '{movie['title']}' at {theater['theater_name']} ({display_time}).",
            "success",
        )
    except (ClientError, BotoCoreError) as exc:
        flash(format_aws_error_message(exc), "danger")

    return redirect(url_for("admin_dashboard"))


# ---------------------------------------------------------------------------
# Error Handlers
# ---------------------------------------------------------------------------
@app.errorhandler(403)
def forbidden(_err):
    flash("You do not have permission to view that resource.", "danger")
    return redirect(url_for("index")), 403


@app.errorhandler(404)
def not_found(_err):
    flash("The requested page was not found.", "warning")
    return redirect(url_for("index")), 404


# ---------------------------------------------------------------------------
# Flask CLI Commands (Database Initialization, Seeding, Secure Admin Setup)
# ---------------------------------------------------------------------------
@app.route("/theatres")
def theatre_directory():
    """Show theatres for the selected city; location selection lives inside Theatre Mode."""
    requested_city = request.args.get("city", "").strip()
    if requested_city:
        # Only accept a city represented in the configured city list.
        selected_city = next((city for city in SUPPORTED_CITIES if city.casefold() == requested_city.casefold()), None)
        if selected_city is None:
            flash("Please choose a valid city.", "warning")
            selected_city = session.get("selected_city", "Hyderabad")
    else:
        selected_city = session.get("selected_city", "Hyderabad")
    if selected_city not in SUPPORTED_CITIES:
        selected_city = SUPPORTED_CITIES[0] if SUPPORTED_CITIES else "Hyderabad"
    session["selected_city"] = selected_city
    selected_genre = request.args.get("genre", "All Genres").strip() or "All Genres"
    try:
        ddb = get_dynamodb_resource()
        shows = scan_all_items(ddb.Table(SHOWS_TABLE_NAME))
        movies = {m.get("movie_id"): m for m in scan_all_items(ddb.Table(MOVIES_TABLE_NAME))}
    except (ClientError, BotoCoreError) as exc:
        logger.exception("Theatre directory could not load data")
        flash(format_aws_error_message(exc), "danger")
        shows, movies = [], {}
    today = now_ist().strftime("%Y-%m-%d")
    active_shows = [x for x in shows if x.get("is_active", True) and x.get("show_date", "") >= today]
    theatre_map = {}
    for th in CITY_THEATERS:
        theatre_map[th["theater_id"]] = {**th, "movies": {}}
    # Show assigned movies even before showtimes are entered; booking buttons appear
    # only after a valid active showtime exists.
    available_genres = sorted({str(m.get("genre", "")).strip() for m in movies.values() if m.get("genre")})
    if selected_genre != "All Genres" and selected_genre not in available_genres:
        selected_genre = "All Genres"
    for movie in movies.values():
        if not movie.get("is_active", True):
            continue
        if selected_genre != "All Genres" and movie.get("genre") != selected_genre:
            continue
        for tid in movie.get("theater_ids", []):
            if tid in theatre_map:
                theatre_map[tid]["movies"].setdefault(movie.get("movie_id"), {**movie, "shows": []})
    for show in active_shows:
        tid = show.get("theater_id")
        if tid not in theatre_map: continue
        movie = movies.get(show.get("movie_id"), {})
        if selected_genre != "All Genres" and movie.get("genre") != selected_genre:
            continue
        entry = theatre_map[tid]["movies"].setdefault(show.get("movie_id"), {**movie, "shows": []})
        entry["shows"].append(show)
    images = theatre_media_map()
    for theatre in theatre_map.values():
        theatre["image_path"] = images.get(theatre["theater_id"], "images/theatre-placeholder.svg")
        theatre["movies"] = sorted(theatre["movies"].values(), key=lambda x: x.get("title", ""))
        for movie in theatre["movies"]:
            movie["shows"].sort(key=lambda x: x.get("show_datetime", ""))
            poster = movie.get("poster_image", "")
            movie["poster_exists"] = bool(poster and os.path.isfile(os.path.join(app.static_folder, poster)))
    city_theatres = [t for t in theatre_map.values() if t.get("city", "").casefold() == selected_city.casefold()]
    return render_template(
        "theatres.html",
        theatres=sorted(city_theatres, key=lambda x: x.get("theater_name", "")),
        selected_city=selected_city,
        supported_cities=sorted(SUPPORTED_CITIES),
        all_genres=available_genres,
        selected_genre=selected_genre,
    )

@app.route("/admin/theatres", methods=["POST"])
@admin_required
def admin_add_theatre():
    city = request.form.get("city", "").strip()
    locality = request.form.get("locality", "").strip()
    name = request.form.get("theater_name", "").strip()
    address = request.form.get("address", "").strip()
    photo_file = request.files.get("theatre_image")
    if not all([city, locality, name, address]):
        flash("Enter the city, area, theatre name and address.", "danger")
        return redirect(url_for("admin_dashboard"))
    if any(t.get("city", "").casefold()==city.casefold() and t.get("theater_name", "").casefold()==name.casefold() for t in CITY_THEATERS):
        flash("A theatre with that name already exists in this city.", "warning")
        return redirect(url_for("admin_dashboard"))
    theater_id = "TH-" + uuid.uuid4().hex[:8].upper()
    CITY_THEATERS.append({"theater_id":theater_id,"theater_name":name,"city":city,"locality":locality,"address":address,"amenities":["2D"]})
    if city not in SUPPORTED_CITIES: SUPPORTED_CITIES.append(city)
    saved_photo_path = ""
    try:
        if photo_file and photo_file.filename:
            saved_photo_path = save_theatre_photo(photo_file)
            set_theatre_photo(theater_id, saved_photo_path)
        save_theater_catalog()
        flash(f"Added {name} in {locality}, {city}. You can now schedule movies.", "success")
    except (OSError, ValueError) as exc:
        CITY_THEATERS.pop()
        if saved_photo_path:
            try:
                os.remove(os.path.join(app.static_folder, saved_photo_path))
                remove_theatre_photo_record(theater_id)
            except OSError:
                pass
        flash(str(exc) if isinstance(exc, ValueError) else "Could not save the theatre catalog. Check project folder permissions.", "danger")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/theatres/<theater_id>/photo", methods=["POST"])
@admin_required
def admin_update_theatre_photo(theater_id):
    if not any(t.get("theater_id") == theater_id for t in CITY_THEATERS):
        abort(404)
    photo = request.files.get("theatre_image")
    if not photo or not photo.filename:
        flash("Choose a theatre photo first.", "danger")
        return redirect(url_for("admin_dashboard"))
    try:
        set_theatre_photo(theater_id, save_theatre_photo(photo))
        flash("Theatre photo saved and will appear in the public theatre directory.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/theatres/<theater_id>/delete", methods=["POST"])
@admin_required
def admin_delete_theatre(theater_id):
    global CITY_THEATERS, SUPPORTED_CITIES
    theatre = next((t for t in CITY_THEATERS if t.get("theater_id") == theater_id), None)
    if not theatre:
        abort(404)
    try:
        ddb = get_dynamodb_resource()
        # Soft-delete shows and remove assignment from movies; booking history remains intact.
        for show in scan_all_items(ddb.Table(SHOWS_TABLE_NAME)):
            if show.get("theater_id") == theater_id and show.get("is_active", True):
                ddb.Table(SHOWS_TABLE_NAME).update_item(Key={"show_id": show["show_id"]}, UpdateExpression="SET is_active = :inactive", ExpressionAttributeValues={":inactive": False})
        for movie in scan_all_items(ddb.Table(MOVIES_TABLE_NAME)):
            ids = movie.get("theater_ids", [])
            if theater_id in ids:
                ddb.Table(MOVIES_TABLE_NAME).update_item(Key={"movie_id": movie["movie_id"]}, UpdateExpression="SET theater_ids = :ids", ExpressionAttributeValues={":ids": [x for x in ids if x != theater_id]})
        old_photo = remove_theatre_photo_record(theater_id)
        CITY_THEATERS = [t for t in CITY_THEATERS if t.get("theater_id") != theater_id]
        save_theater_catalog()
        if old_photo:
            path = os.path.realpath(os.path.join(app.static_folder, old_photo))
            if path.startswith(os.path.realpath(THEATRE_UPLOAD_DIR) + os.sep) and os.path.isfile(path):
                os.remove(path)
        SUPPORTED_CITIES = sorted({t.get("city") for t in CITY_THEATERS if t.get("city")})
        flash(f"Theatre '{theatre['theater_name']}' deleted. Its active shows were disabled; booking records were preserved.", "success")
    except (ClientError, BotoCoreError, OSError) as exc:
        flash(format_aws_error_message(exc) if isinstance(exc, (ClientError, BotoCoreError)) else "Could not complete theatre deletion. Check file permissions.", "danger")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/movies/<movie_id>/delete", methods=["POST"])
@admin_required
def admin_delete_movie(movie_id):
    try:
        ddb = get_dynamodb_resource()
        resp = ddb.Table(MOVIES_TABLE_NAME).get_item(Key={"movie_id": movie_id})
        movie = resp.get("Item")
        if not movie:
            abort(404)
        # Soft-delete movie and deactivate future/active shows to preserve booking references.
        ddb.Table(MOVIES_TABLE_NAME).update_item(Key={"movie_id": movie_id}, UpdateExpression="SET is_active = :inactive", ExpressionAttributeValues={":inactive": False})
        for show in scan_all_items(ddb.Table(SHOWS_TABLE_NAME)):
            if show.get("movie_id") == movie_id and show.get("is_active", True):
                ddb.Table(SHOWS_TABLE_NAME).update_item(Key={"show_id": show["show_id"]}, UpdateExpression="SET is_active = :inactive", ExpressionAttributeValues={":inactive": False})
        flash(f"Movie '{movie.get('title', movie_id)}' removed from the public theatre listings. Booking history was preserved.", "success")
    except (ClientError, BotoCoreError) as exc:
        flash(format_aws_error_message(exc), "danger")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/theatres/<theater_id>/movies/<movie_id>/remove", methods=["POST"])
@admin_required
def admin_remove_movie_from_theatre(theater_id, movie_id):
    """Deactivate future shows only; never delete confirmed booking records."""
    theatre = next((t for t in CITY_THEATERS if t.get("theater_id")==theater_id), None)
    if not theatre:
        abort(404)
    today = now_ist().strftime("%Y-%m-%d")
    changed = 0
    try:
        ddb = get_dynamodb_resource()
        for show in scan_all_items(ddb.Table(SHOWS_TABLE_NAME)):
            if show.get("theater_id")==theater_id and show.get("movie_id")==movie_id and show.get("is_active", True) and show.get("show_date", "") >= today:
                ddb.Table(SHOWS_TABLE_NAME).update_item(Key={"show_id":show["show_id"]}, UpdateExpression="SET is_active = :inactive", ExpressionAttributeValues={":inactive":False})
                changed += 1
        movie_resp = ddb.Table(MOVIES_TABLE_NAME).get_item(Key={"movie_id": movie_id})
        movie = movie_resp.get("Item") or {}
        remaining_theatres = [tid for tid in movie.get("theater_ids", []) if tid != theater_id]
        if movie:
            ddb.Table(MOVIES_TABLE_NAME).update_item(
                Key={"movie_id": movie_id},
                UpdateExpression="SET theater_ids = :ids",
                ExpressionAttributeValues={":ids": remaining_theatres},
            )
        flash(f"Removed the movie from {theatre['theater_name']}. {changed} future show(s) hidden; booking history is preserved.", "success")
    except (ClientError, BotoCoreError) as exc:
        flash(format_aws_error_message(exc), "danger")
    return redirect(url_for("admin_dashboard"))

@app.cli.command("init-db")
def init_db_command():
    """Initialize the selected database backend."""
    if STORAGE_BACKEND == "dynamodb":
        ddb = boto3.client("dynamodb", region_name=AWS_REGION)
        definitions = {
            USERS_TABLE_NAME: "email",
            MOVIES_TABLE_NAME: "movie_id",
            SHOWS_TABLE_NAME: "show_id",
            BOOKINGS_TABLE_NAME: "booking_id",
        }
        existing = set()
        for page in ddb.get_paginator("list_tables").paginate():
            existing.update(page.get("TableNames", []))
        for table_name, key_name in definitions.items():
            if table_name not in existing:
                ddb.create_table(
                    TableName=table_name,
                    KeySchema=[{"AttributeName": key_name, "KeyType": "HASH"}],
                    AttributeDefinitions=[{"AttributeName": key_name, "AttributeType": "S"}],
                    BillingMode="PAY_PER_REQUEST",
                )
                click.echo(f"Creating {table_name}...")
        for table_name in definitions:
            ddb.get_waiter("table_exists").wait(TableName=table_name)
        click.echo(f"DynamoDB tables ready in {AWS_REGION}.")
    else:
        from localdb import LocalDB
        LocalDB().init()
        click.echo("SQLite database initialized successfully.")
    return


@app.cli.command("seed-data")
def seed_data_command():
    """Seed movies and multi-day shows for all supported cities."""
    movies_added, shows_added = seed_movies_and_shows_to_ddb()
    click.echo(
        f"Seeded {movies_added} movies and {shows_added} multi-city showtimes successfully."
    )


@app.cli.command("create-admin")
@click.option("--email", prompt=True, help="Admin email address")
@click.option("--name", prompt="Full name", help="Admin full name")
@click.option(
    "--password",
    prompt=True,
    hide_input=True,
    confirmation_prompt=True,
    help="Admin password (min 8 chars, letters + numbers)",
)
def create_admin_command(email, name, password):
    """Create an administrator account securely in the local users table."""
    email_clean = email.strip().lower()
    if not EMAIL_REGEX.match(email_clean):
        raise click.ClickException("Invalid email format.")
    pw_error = validate_password_strength(password)
    if pw_error:
        raise click.ClickException(pw_error)

    ddb = get_dynamodb_resource()
    user_item = {
        "email": email_clean,
        "user_id": f"ADM-{uuid.uuid4().hex[:8].upper()}",
        "full_name": name.strip(),
        "password_hash": generate_password_hash(password, method="pbkdf2:sha256"),
        "role": "admin",
        "preferred_locality": "Gachibowli",
        "sns_subscription_status": "NOT_SUBSCRIBED",
        "created_at": now_utc_iso(),
    }
    ddb.Table(USERS_TABLE_NAME).put_item(Item=user_item)
    click.echo(f"Admin account created/updated for {email_clean}.")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    debug_mode = os.environ.get("FLASK_DEBUG", "false").strip().lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
