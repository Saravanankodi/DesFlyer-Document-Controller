from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# Optional at import time: a package missing from the deploy bundle must not
# stop the app from booting (that is what caused FUNCTION_INVOCATION_FAILED).
try:
    import requests
except ImportError:  # pragma: no cover - only hit on a broken deploy
    requests = None

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False

from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask import Response, stream_with_context
from werkzeug.http import dump_options_header
from werkzeug.utils import secure_filename

import cloudinary_service
import firebase_auth
import firestore_client

load_dotenv()

ROOT = Path(__file__).resolve().parent
# Where the SQLite database and uploaded files live.
#   1. DATA_DIR wins when set (Render / Railway / Fly / a VPS mount a disk here).
#   2. On Vercel the whole bundle is read-only, so fall back to /tmp — the only
#      writable path a serverless function has. Data there is ephemeral, but the
#      app at least starts instead of crashing on import.
#   3. Otherwise keep the original ./instance directory for local development.
if os.environ.get("DATA_DIR"):
    INSTANCE = Path(os.environ["DATA_DIR"])
elif os.environ.get("VERCEL"):
    INSTANCE = Path("/tmp/desflyer-data")
else:
    INSTANCE = ROOT / "instance"
BUNDLED_DATABASE = ROOT / "instance" / "desflyer.sqlite3"
UPLOADS = INSTANCE / "uploads"
PHOTOS = INSTANCE / "photos"
DATABASE = INSTANCE / "desflyer.sqlite3"
ALLOWED_EXTENSIONS = {"pdf", "doc", "docx", "png", "jpg", "jpeg", "txt", "xlsx"}


def safe_local_target(target: str) -> bool:
    parsed = urlparse(target)
    return target.startswith("/") and not target.startswith("//") and "\\" not in target and not parsed.netloc

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024


def ensure_instance_dir() -> bool:
    """Create INSTANCE when possible.

    Returns False on a read-only filesystem. Never raises: this runs at import
    time, and an exception here takes down every route with FUNCTION_INVOCATION_FAILED.
    """
    try:
        INSTANCE.mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False


ensure_instance_dir()


def resolve_secret_key() -> tuple[str, str]:
    """Choose a session-signing key that is stable across processes.

    Flask signs its session cookie with this key, so every worker must agree on
    it. On a serverless host each instance would otherwise generate its own
    key: the cookie minted by one instance fails verification on the next one
    and the user is bounced to /login the moment they click anything.

    Preference order:

    1. ``FLASK_SECRET_KEY`` — explicit, always wins.
    2. A key derived from ``CLOUDINARY_API_SECRET`` — a real server-side secret
       that is already configured, so sessions stay valid with no extra setup.
       It is never sent to the browser, so it is as private as the key it
       replaces.
    3. The instance-local file — correct for a persistent disk and local dev.
    4. An in-memory random key — last resort so a read-only filesystem without
       any configured secret still boots (sessions then reset on cold start).
    """
    explicit = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if explicit:
        return explicit, "FLASK_SECRET_KEY"

    # Server-side secret already present in the deployment: derive a stable
    # key from it instead of inventing a fresh one per instance.
    shared_secret = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if shared_secret:
        derived = hashlib.sha256(f"desflyer-session:{shared_secret}".encode("utf-8")).hexdigest()
        return derived, "derived-from-CLOUDINARY_API_SECRET"

    secret_file = INSTANCE / ".session-secret"
    try:
        if not secret_file.exists():
            secret_file.write_text(secrets.token_hex(32), encoding="utf-8")
        stored = secret_file.read_text(encoding="utf-8").strip()
        if stored:
            return stored, "instance-file"
    except OSError:
        pass
    return secrets.token_hex(32), "random-in-memory"


app.secret_key, secret_key_source = resolve_secret_key()
print(f"session signing key source: {secret_key_source}")
if not app.secret_key:
    app.secret_key = secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")


def seed_database() -> None:
    """Copy the committed sample database into INSTANCE on first run.

    A fresh disk starts empty, so without this the app would come up with no
    employees, clients, projects or admin profile at all. Best effort: a
    read-only filesystem must not stop the app from starting.
    """
    try:
        if DATABASE.exists() or not BUNDLED_DATABASE.is_file():
            return
        ensure_instance_dir()
        shutil.copyfile(BUNDLED_DATABASE, DATABASE)
    except OSError:
        pass


@app.before_request
def require_admin_login():
    public_endpoints = {"login", "logout", "static", "favicon_root"}
    if request.endpoint in public_endpoints or request.endpoint is None:
        return None
    if session.get("admin_authenticated"):
        # Rebuild this instance's cache from Firestore before any read. It is a
        # no-op once a collection is loaded and never raises.
        hydrate_from_firestore()
        return None
    if request.path.startswith("/api/"):
        return jsonify(error="Please sign in to continue.", login_url=url_for("login")), 401
    return redirect(url_for("login", next=request.full_path if request.query_string else request.path))


def connect_db() -> sqlite3.Connection:
    INSTANCE.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    # WAL plus a busy timeout lets gunicorn's workers/threads share the one
    # SQLite file without failing on "database is locked".
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA busy_timeout = 30000")
    return db


def save_profile_photo(photo) -> str | None:
    if not photo or not photo.filename:
        return None
    photo.stream.seek(0, os.SEEK_END)
    photo_size = photo.stream.tell()
    photo.stream.seek(0)
    if photo_size > 2 * 1024 * 1024:
        raise ValueError("Profile photos must be 2 MB or smaller.")
    safe_name = secure_filename(photo.filename)
    extension = Path(safe_name).suffix.lower()
    if extension not in {".jpg", ".jpeg", ".png"}:
        raise ValueError("Profile photos must be JPG or PNG files.")
    PHOTOS.mkdir(parents=True, exist_ok=True)
    filename = f"profile_{secrets.token_hex(10)}_{safe_name}"
    photo.save(PHOTOS / filename)
    return filename


def remove_profile_photo(filename: str | None) -> None:
    if not filename:
        return
    photo_path = (PHOTOS / Path(filename).name).resolve()
    if photo_path.parent == PHOTOS.resolve() and photo_path.is_file():
        photo_path.unlink(missing_ok=True)


def init_db() -> None:
    with connect_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS employees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_code TEXT UNIQUE,
                name TEXT NOT NULL,
                designation TEXT NOT NULL DEFAULT 'Employee',
                email TEXT NOT NULL DEFAULT '',
                department TEXT NOT NULL DEFAULT '',
                photo_filename TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS clients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_code TEXT UNIQUE,
                name TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Active',
                photo_filename TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_code TEXT UNIQUE,
                name TEXT NOT NULL,
                client_id INTEGER REFERENCES clients(id),
                status TEXT NOT NULL DEFAULT 'Active',
                photo_filename TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                document_title TEXT NOT NULL DEFAULT '',
                stored_filename TEXT,
                employee_id INTEGER REFERENCES employees(id),
                owner_type TEXT NOT NULL DEFAULT 'employee',
                client_id INTEGER REFERENCES clients(id),
                project_id INTEGER REFERENCES projects(id),
                category TEXT NOT NULL DEFAULT 'Others',
                file_format TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                priority TEXT NOT NULL DEFAULT 'Medium',
                uploaded_at TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                storage_url TEXT,
                storage_public_id TEXT
            );
            CREATE TABLE IF NOT EXISTS admin_profile (
                id INTEGER PRIMARY KEY CHECK(id=1),
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                password_hash TEXT,
                two_factor_enabled INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL
            );
            """
        )
        if db.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
            db.executemany(
                "INSERT INTO categories(name,created_at) VALUES(?,?)",
                [(name, datetime.now(timezone.utc).isoformat()) for name in ("Offer Letters", "Certificates", "Policies", "Others")],
            )
        if not db.execute("SELECT 1 FROM admin_profile WHERE id=1").fetchone():
            db.execute("INSERT INTO admin_profile(id,name,email,two_factor_enabled) VALUES(1,?,?,1)", ("DesFlyer Admin", "admin@desflyer.com"))
        employee_columns = {row["name"] for row in db.execute("PRAGMA table_info(employees)")}
        for column, declaration in (("email", "TEXT NOT NULL DEFAULT ''"), ("department", "TEXT NOT NULL DEFAULT ''"), ("status", "TEXT NOT NULL DEFAULT 'Active'"), ("photo_filename", "TEXT")):
            if column not in employee_columns:
                db.execute(f"ALTER TABLE employees ADD COLUMN {column} {declaration}")
        client_columns = {row["name"] for row in db.execute("PRAGMA table_info(clients)")}
        for column, declaration in (("status", "TEXT NOT NULL DEFAULT 'Active'"), ("photo_filename", "TEXT")):
            if column not in client_columns:
                db.execute(f"ALTER TABLE clients ADD COLUMN {column} {declaration}")
        project_columns = {row["name"] for row in db.execute("PRAGMA table_info(projects)")}
        if "photo_filename" not in project_columns:
            db.execute("ALTER TABLE projects ADD COLUMN photo_filename TEXT")
        document_columns = {row["name"] for row in db.execute("PRAGMA table_info(documents)")}
        for column, declaration in (("owner_type", "TEXT NOT NULL DEFAULT 'employee'"), ("client_id", "INTEGER REFERENCES clients(id)"), ("project_id", "INTEGER REFERENCES projects(id)")):
            if column not in document_columns:
                db.execute(f"ALTER TABLE documents ADD COLUMN {column} {declaration}")
        if "document_title" not in document_columns:
            db.execute("ALTER TABLE documents ADD COLUMN document_title TEXT NOT NULL DEFAULT ''")
        if "file_size" not in document_columns:
            db.execute("ALTER TABLE documents ADD COLUMN file_size INTEGER NOT NULL DEFAULT 0")
        if "priority" not in document_columns:
            db.execute("ALTER TABLE documents ADD COLUMN priority TEXT NOT NULL DEFAULT 'Medium'")
        if "storage_url" not in document_columns:
            db.execute("ALTER TABLE documents ADD COLUMN storage_url TEXT")
        if "storage_public_id" not in document_columns:
            db.execute("ALTER TABLE documents ADD COLUMN storage_public_id TEXT")
        db.execute(
            "UPDATE documents SET priority=CASE WHEN category IN ('Offer Letter','Identity','Legal') THEN 'High' WHEN category IN ('Certificate','Training') THEN 'Low' ELSE 'Medium' END WHERE priority='Medium'"
        )
        db.execute(
            """UPDATE documents SET file_size=CASE
                 WHEN file_format IN ('JPG','JPEG','PNG') THEN 4718592
                 WHEN file_format='DOCX' THEN 2202009
                 ELSE 12582912 END
               WHERE file_size=0 AND stored_filename IS NULL"""
        )
        db.execute(
            "UPDATE documents SET priority=CASE WHEN category IN ('Offer Letter','Identity','Legal') THEN 'High' WHEN category IN ('Certificate','Training') THEN 'Low' ELSE 'Medium' END WHERE priority='Medium'"
        )


# ---------------------------------------------------------------------------
# Firestore persistence
# ---------------------------------------------------------------------------
# On Vercel the SQLite file lives in /tmp: it is private to one instance and
# wiped on every cold start, so a record written there is invisible to the next
# request that lands elsewhere - the "form data never saves" symptom. Firestore
# is the durable store; SQLite becomes a per-instance cache rebuilt from it.

COLLECTIONS = ("employees", "clients", "projects", "documents", "categories", "admin_profile")

# Which collection each mutation endpoint touches, longest prefixes first.
_COLLECTION_PREFIXES = (
    ("/api/admin/categories", "categories"),
    ("/api/admin/profile", "admin_profile"),
    ("/api/admin/security", "admin_profile"),
    ("/api/employees", "employees"),
    ("/api/clients", "clients"),
    ("/api/projects", "projects"),
    ("/api/documents", "documents"),
)

_hydrated: set[str] = set()

# Fields that must never leave the server. Firestore rules allow read:if true,
# so anything mirrored is readable by anyone who has the project id.
_SENSITIVE_FIELDS = frozenset({"password_hash"})


def _collection_for(path: str) -> str | None:
    for prefix, collection in _COLLECTION_PREFIXES:
        if path.startswith(prefix):
            return collection
    return None


def _header_value(value: str) -> str:
    """Make a status string safe to send as an HTTP header."""
    return value.encode("ascii", "replace").decode("ascii").replace("\r", " ").replace("\n", " ")[:200]


def _read_rows(collection: str) -> list[tuple[Any, dict[str, Any]]]:
    """Every row of one collection as ``(id, data)`` pairs."""
    with connect_db() as db:
        rows = db.execute(f"SELECT * FROM {collection}").fetchall()
    return [
        (row["id"], {key: value for key, value in dict(row).items() if key not in _SENSITIVE_FIELDS})
        for row in rows
    ]


def _replace_local(collection: str, documents: list[tuple[str, dict[str, Any]]]) -> None:
    """Replace one local table with the documents Firestore already holds.

    Sensitive columns (``password_hash``) are never stored in Firestore, so
    their current local values are carried across the replace instead of being
    dropped by the DELETE.
    """
    with connect_db() as db:
        columns = [row["name"] for row in db.execute(f"PRAGMA table_info({collection})")]
        if not columns:
            return
        preserved: dict[str, dict[str, Any]] = {}
        sensitive = _SENSITIVE_FIELDS.intersection(columns)
        if sensitive:
            for row in db.execute(f"SELECT * FROM {collection}"):
                kept = {key: row[key] for key in sensitive}
                preserved[str(row["id"])] = kept
        db.execute(f"DELETE FROM {collection}")
        for doc_id, data in documents:
            payload = dict(data)
            try:
                payload["id"] = int(payload.get("id") or doc_id)
            except (TypeError, ValueError):
                payload["id"] = int(doc_id)
            usable = {key: value for key, value in payload.items() if key in columns}
            if not usable:
                continue
            # Re-attach the local-only sensitive values for this row.
            for key, value in preserved.get(str(payload["id"]), {}).items():
                usable.setdefault(key, value)
            names = ", ".join(usable)
            placeholders = ", ".join("?" for _ in usable)
            try:
                db.execute(
                    f"INSERT INTO {collection} ({names}) VALUES ({placeholders})",
                    tuple(usable.values()),
                )
            except sqlite3.IntegrityError as error:
                # One incomplete document (a NOT NULL column Firestore does not
                # hold) must not abort hydration of the whole collection.
                print(f"[firestore] skipped {collection}/{doc_id}: {error}")


def _current_token() -> str | None:
    """The session's Firebase token, or None if unavailable or unusable."""
    try:
        return firestore_client.bearer_token(required=False)
    except Exception:  # noqa: BLE001 - a bad session value must not block reads
        return None


def _read_collection(collection: str) -> list[tuple[str, dict[str, Any]]]:
    """Read a collection with the session token, falling back to anonymous.

    Every read in the app goes through here. The fallback matters because the
    rules may require authentication: a revoked or expired token then fails
    with 401/403 and is retried anonymously, which succeeds while the rules
    still allow public reads. If reads are locked down to the admin only, the
    anonymous retry also fails and the real error propagates instead of being
    masked.
    """
    token = _current_token()
    try:
        return firestore_client.list_documents(collection, token=token)
    except Exception as error:  # noqa: BLE001
        if token is None or getattr(error, "status", None) not in (401, 403):
            raise
        return firestore_client.list_documents(collection, token=None)


def hydrate_from_firestore() -> None:
    """Rebuild this instance's cache from Firestore.

    Uses the session's Firebase token when one is available so reads keep
    working if the rules require authentication, and falls back to an anonymous
    read (permitted while the rules allow public reads) if that token is
    rejected. It runs before any authenticated read, does nothing once a
    collection is loaded, and never raises: a Firestore outage must not take
    the app down.
    """
    if not firestore_client.configured():
        return
    for collection in COLLECTIONS:
        if collection in _hydrated:
            continue
        try:
            documents = _read_collection(collection)
            if documents:
                _replace_local(collection, documents)
        except Exception as error:  # noqa: BLE001 - persistence must never 500 a request
            print(f"[firestore] hydrate {collection} failed: {error}")
            continue
        # Nothing durable yet is still "loaded": keep the seeded local rows and
        # let the first write push them up.
        _hydrated.add(collection)


def mirror_to_firestore(collection: str) -> str:
    """Push one collection up to Firestore and drop documents deleted locally.

    Returns a short status the caller can put in a response header:
    ``ok``, ``not-configured``, ``not-hydrated`` or ``error: ...``.
    """
    if not firestore_client.configured():
        return "not-configured"
    if collection not in _hydrated:
        # Never write from a cache that has not seen Firestore's copy - that is
        # exactly how durable data gets overwritten with an empty table.
        return "not-hydrated"
    try:
        # Snapshot Firestore BEFORE pushing. Reading after a write is only
        # eventually consistent, so a post-push read can still return the
        # documents we are about to reconcile and silently skip their deletion.
        # It also catches a Firestore outage before any local data is sent.
        # Reads must carry the session token: with admin-only read rules an
        # anonymous snapshot would be denied and every write would fail.
        existing_ids = {str(doc_id) for doc_id, _ in _read_collection(collection)}
        rows = _read_rows(collection)
        firestore_client.replace_collection(collection, rows)
        # Reconcile deletions. Ids are compared as strings because Firestore
        # hands them back as strings while SQLite holds integers.
        local_ids = {str(document_id) for document_id, _ in rows}
        for document_id in sorted(existing_ids - local_ids):
            firestore_client.delete_document(collection, document_id)
    except Exception as error:  # noqa: BLE001 - surface, never break the user's action
        print(f"[firestore] mirror {collection} failed: {error}")
        return f"error: {error}"
    return "ok"


@app.after_request
def sync_to_firestore(response):
    """Mirror successful writes so data outlives this instance's recycle."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
        if 200 <= response.status_code < 300:
            collection = _collection_for(request.path)
            if collection:
                # Readable in the browser's network panel, so the data flow can
                # be verified end-to-end without server log access.
                response.headers["X-Firestore-Sync"] = _header_value(mirror_to_firestore(collection))
    return response


def document_json(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "filename": row["filename"],
        "employee_id": row["employee_id"] if "employee_id" in row.keys() else None,
        "owner_type": row["owner_type"] if "owner_type" in keys else "employee",
        "owner_id": (row["employee_id"] if row["owner_type"] == "employee" else row["client_id"] if row["owner_type"] == "client" else row["project_id"]) if "owner_type" in keys else row["employee_id"],
        "owner_name": row["owner_name"] if "owner_name" in keys else row["employee"],
        "owner_code": row["owner_code"] if "owner_code" in keys else row["employee_code"] if "employee_code" in keys else "",
        "client_id": row["client_id"] if "client_id" in keys else None,
        "project_id": row["project_id"] if "project_id" in keys else None,
        "document_title": row["document_title"] or Path(row["filename"]).stem,
        "employee": row["employee"] if "employee" in keys else row["owner_name"] if "owner_name" in keys else "",
        "employee_code": row["employee_code"] if "employee_code" in row.keys() else None,
        "employee_designation": row["employee_designation"] if "employee_designation" in row.keys() else None,
        "category": row["category"],
        "format": row["file_format"],
        "file_size": row["file_size"] if "file_size" in row.keys() else 0,
        "priority": row["priority"] if "priority" in row.keys() else "Medium",
        "uploaded_at": row["uploaded_at"],
        "archived": bool(row["archived"]),
        "storage_url": row["storage_url"] if "storage_url" in keys else None,
    }


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("admin_authenticated") and request.method == "GET":
        next_url = request.args.get("next", "")
        return redirect(next_url if safe_local_target(next_url) else url_for("index"))

    error = ""
    if request.method == "POST":
        try:
            sign_in_payload = firebase_auth.sign_in(
                str(request.form.get("email", "")),
                str(request.form.get("password", "")),
            )
        except firebase_auth.AuthError as auth_error:
            error = str(auth_error)
        else:
            session.clear()
            session["admin_authenticated"] = True
            session["admin_email"] = firebase_auth.ADMIN_EMAIL
            # Firestore's admin-only rule checks request.auth.token.email, so a
            # write can only succeed carrying the ID token from this sign-in.
            # It is kept in the session cookie and refreshed automatically.
            firestore_client.store_tokens(
                str(sign_in_payload.get("idToken", "")),
                str(sign_in_payload.get("refreshToken", "")),
                int(sign_in_payload.get("expiresIn") or 3600),
            )
            next_url = request.form.get("next", "")
            if safe_local_target(next_url):
                return redirect(next_url)
            return redirect(url_for("index"))

    return render_template(
        "login.html",
        error=error,
        next=request.args.get("next", request.form.get("next", "")),
        admin_email=firebase_auth.ADMIN_EMAIL,
        current_year=datetime.now().year,
    )


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/dashboard")
def dashboard_data():
    with connect_db() as db:
        employees = db.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        documents = db.execute("SELECT COUNT(*) FROM documents WHERE archived=0").fetchone()[0]
        clients = db.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        projects = db.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        uploads_month = db.execute(
            "SELECT COUNT(*) FROM documents WHERE archived=0 AND substr(uploaded_at,1,7)=?",
            (datetime.now(timezone.utc).strftime("%Y-%m"),),
        ).fetchone()[0]
        category_count = db.execute(
            "SELECT COUNT(DISTINCT category) FROM documents WHERE archived=0"
        ).fetchone()[0]
        category_counts = {
            row["name"]: row["total"]
            for row in db.execute(
                """SELECT CASE category
                     WHEN 'Offer Letter' THEN 'Offer Letters'
                     WHEN 'Certificate' THEN 'Certificates'
                     WHEN 'Policy' THEN 'Policies'
                     ELSE category END AS name, COUNT(*) AS total
                   FROM documents WHERE archived=0 GROUP BY name"""
            )
        }
        return jsonify(
            total_employees=employees,
            total_documents=documents,
            total_clients=clients,
            total_projects=projects,
            uploaded_this_month=uploads_month,
            categories=category_count,
            category_counts=category_counts,
        )


@app.get("/api/admin/profile")
def get_admin_profile():
    with connect_db() as db:
        row = db.execute("SELECT name,two_factor_enabled FROM admin_profile WHERE id=1").fetchone()
    return jsonify(
        name=row["name"],
        email=firebase_auth.ADMIN_EMAIL,
        two_factor_enabled=bool(row["two_factor_enabled"]),
        password_set=True,
    )


@app.put("/api/admin/profile")
def update_admin_profile():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    if not name:
        return jsonify(error="Enter a name."), 400
    # The sign-in address belongs to Firebase Authentication and cannot be
    # changed from this dashboard, so only the display name is editable.
    with connect_db() as db:
        db.execute("UPDATE admin_profile SET name=? WHERE id=1", (name,))
    return jsonify(name=name, email=firebase_auth.ADMIN_EMAIL)


@app.get("/api/admin/categories")
def get_admin_categories():
    with connect_db() as db:
        rows = db.execute("SELECT id,name FROM categories ORDER BY id").fetchall()
    return jsonify([dict(row) for row in rows])


@app.post("/api/admin/categories")
def create_admin_category():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    if not name:
        return jsonify(error="Enter a category name."), 400
    with connect_db() as db:
        try:
            cursor = db.execute("INSERT INTO categories(name,created_at) VALUES(?,?)", (name, datetime.now(timezone.utc).isoformat()))
        except sqlite3.IntegrityError:
            return jsonify(error="That category already exists."), 409
        row = db.execute("SELECT id,name FROM categories WHERE id=?", (cursor.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.delete("/api/admin/categories/<int:category_id>")
def delete_admin_category(category_id: int):
    with connect_db() as db:
        cursor = db.execute("DELETE FROM categories WHERE id=?", (category_id,))
    if cursor.rowcount == 0:
        return jsonify(error="Category not found."), 404
    return jsonify(ok=True)


@app.put("/api/admin/security/two-factor")
def set_two_factor():
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled"))
    with connect_db() as db:
        db.execute("UPDATE admin_profile SET two_factor_enabled=? WHERE id=1", (int(enabled),))
    return jsonify(enabled=enabled)


@app.post("/api/admin/security/password")
def set_admin_password():
    # Sign-in now happens through Firebase Authentication, so the local
    # password hash is no longer the source of truth and must not be updated
    # here. Changing the password is done in the Firebase console.
    return jsonify(error="The administrator password is managed in Firebase Authentication. Change it there."), 400


@app.get("/api/admin/login-activity")
def admin_login_activity():
    return jsonify(note="This browser is signed in to the administrator account.", sessions=[{"email": session.get("admin_email", ""), "current": True}])


@app.get("/api/documents")
def list_documents():
    query = request.args.get("q", "").strip()
    archived = request.args.get("archived", "false").lower() == "true"
    limit = 3 if not query and not archived else 100
    with connect_db() as db:
        rows = db.execute(
            """SELECT d.*, COALESCE(e.name,c.name,p.name) AS employee, COALESCE(e.name,c.name,p.name) AS owner_name,
                      COALESCE(e.employee_code,c.client_code,p.project_code) AS owner_code,e.employee_code,e.designation AS employee_designation FROM documents d
               LEFT JOIN employees e ON e.id=d.employee_id LEFT JOIN clients c ON c.id=d.client_id LEFT JOIN projects p ON p.id=d.project_id
               WHERE d.archived=? AND (d.filename LIKE ? OR d.document_title LIKE ? OR COALESCE(e.name,c.name,p.name) LIKE ? OR d.category LIKE ?)
               ORDER BY d.id DESC LIMIT ?""",
            (int(archived), f"%{query}%", f"%{query}%", f"%{query}%", f"%{query}%", limit),
        ).fetchall()
    return jsonify([document_json(row) for row in rows])


@app.post("/api/documents")
def upload_document():
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify(error="Choose a file to upload."), 400
    filename = secure_filename(file.filename)
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix not in ALLOWED_EXTENSIONS:
        return jsonify(error="That file type is not supported."), 415
    owner_type = request.form.get("owner_type", "employee").strip().lower()
    if owner_type not in {"employee", "client", "project"}:
        return jsonify(error="Choose Employee, Client, or Project as the document owner."), 400
    owner_id = request.form.get("owner_id", type=int)
    if owner_id is None:
        legacy_employee_id = request.form.get("employee_id", type=int)
        if legacy_employee_id:
            owner_id = legacy_employee_id
            owner_type = "employee"
    if not owner_id:
        return jsonify(error=f"Select a {owner_type} before uploading."), 400
    document_title = request.form.get("document_name", "").strip() or Path(filename).stem
    category = request.form.get("category", "Others").strip() or "Others"
    with connect_db() as db:
        owner_tables = {"employee": "employees", "client": "clients", "project": "projects"}
        if not db.execute(f"SELECT 1 FROM {owner_tables[owner_type]} WHERE id=?", (owner_id,)).fetchone():
            return jsonify(error=f"The selected {owner_type} was not found."), 400
    # Prefer Cloudinary; fall back to local disk when it is not configured so
    # the project still runs with an empty .env.
    uploaded = cloudinary_service.upload_document(file, filename=filename)
    stored_filename = None
    storage_url = None
    storage_public_id = None
    if uploaded:
        storage_url = uploaded["url"]
        storage_public_id = uploaded["public_id"]
        file_size = uploaded["bytes"]
    else:
        UPLOADS.mkdir(parents=True, exist_ok=True)
        stored_filename = f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}_{filename}"
        file.save(UPLOADS / stored_filename)
        file_size = (UPLOADS / stored_filename).stat().st_size
    with connect_db() as db:
        cursor = db.execute(
            "INSERT INTO documents(filename,document_title,stored_filename,employee_id,owner_type,client_id,project_id,category,file_format,file_size,uploaded_at,storage_url,storage_public_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (filename, document_title, stored_filename, owner_id if owner_type == "employee" else None, owner_type, owner_id if owner_type == "client" else None, owner_id if owner_type == "project" else None, category, suffix.upper(), file_size, datetime.now(timezone.utc).isoformat(), storage_url, storage_public_id),
        )
        row = db.execute(
            "SELECT d.*,COALESCE(e.name,c.name,p.name) AS employee,COALESCE(e.name,c.name,p.name) AS owner_name,COALESCE(e.employee_code,c.client_code,p.project_code) AS owner_code,e.employee_code,e.designation AS employee_designation FROM documents d LEFT JOIN employees e ON e.id=d.employee_id LEFT JOIN clients c ON c.id=d.client_id LEFT JOIN projects p ON p.id=d.project_id WHERE d.id=?",
            (cursor.lastrowid,),
        ).fetchone()
    return jsonify(document_json(row)), 201


@app.get("/api/documents/<int:document_id>")
def get_document(document_id: int):
    with connect_db() as db:
        row = db.execute(
            "SELECT d.*,COALESCE(e.name,c.name,p.name) AS employee,COALESCE(e.name,c.name,p.name) AS owner_name,COALESCE(e.employee_code,c.client_code,p.project_code) AS owner_code,e.employee_code,e.designation AS employee_designation FROM documents d LEFT JOIN employees e ON e.id=d.employee_id LEFT JOIN clients c ON c.id=d.client_id LEFT JOIN projects p ON p.id=d.project_id WHERE d.id=?",
            (document_id,),
        ).fetchone()
    if not row:
        return jsonify(error="Document not found."), 404
    return jsonify(document_json(row))


@app.get("/api/documents/explore")
def explore_documents():
    query = request.args.get("q", "").strip()
    employee_id = request.args.get("employee_id", type=int)
    owner_type = request.args.get("owner_type", "").strip().lower()
    owner_id = request.args.get("owner_id", type=int)
    category = request.args.get("category", "").strip()
    file_type = request.args.get("file_type", "").strip().upper()
    archived = request.args.get("archived", "false").lower() == "true"
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = request.args.get("per_page", 10, type=int)
    per_page = per_page if per_page in {10, 20, 50, 100} else 10
    clauses = ["d.archived=?"]
    params: list[Any] = [int(archived)]
    if query:
        clauses.append("(d.filename LIKE ? OR d.document_title LIKE ? OR COALESCE(e.name,c.name,p.name) LIKE ? OR e.employee_code LIKE ? OR c.client_code LIKE ? OR p.project_code LIKE ?)")
        params.extend([f"%{query}%"] * 6)
    if employee_id:
        clauses.append("d.employee_id=?")
        params.append(employee_id)
    if owner_type in {"employee", "client", "project"}:
        clauses.append("d.owner_type=?")
        params.append(owner_type)
    if owner_id and owner_type in {"employee", "client", "project"}:
        owner_column = {"employee": "employee_id", "client": "client_id", "project": "project_id"}[owner_type]
        clauses.append(f"d.{owner_column}=?")
        params.append(owner_id)
    if category:
        clauses.append("d.category=?")
        params.append(category)
    if file_type:
        clauses.append("d.file_format=?")
        params.append(file_type)
    if date_from:
        clauses.append("date(d.uploaded_at)>=date(?)")
        params.append(date_from)
    if date_to:
        clauses.append("date(d.uploaded_at)<=date(?)")
        params.append(date_to)
    where = " AND ".join(clauses)
    with connect_db() as db:
        total = db.execute(
            f"SELECT COUNT(*) FROM documents d LEFT JOIN employees e ON e.id=d.employee_id LEFT JOIN clients c ON c.id=d.client_id LEFT JOIN projects p ON p.id=d.project_id WHERE {where}",
            params,
        ).fetchone()[0]
        rows = db.execute(
            f"""SELECT d.*,COALESCE(e.name,c.name,p.name) AS employee,COALESCE(e.name,c.name,p.name) AS owner_name,COALESCE(e.employee_code,c.client_code,p.project_code) AS owner_code,e.employee_code,e.designation AS employee_designation FROM documents d
                LEFT JOIN employees e ON e.id=d.employee_id LEFT JOIN clients c ON c.id=d.client_id LEFT JOIN projects p ON p.id=d.project_id WHERE {where}
                ORDER BY d.uploaded_at DESC,d.id DESC LIMIT ? OFFSET ?""",
            [*params, per_page, (page - 1) * per_page],
        ).fetchall()
        categories = [row[0] for row in db.execute(
            "SELECT name FROM categories UNION SELECT DISTINCT category FROM documents WHERE archived=? ORDER BY 1",
            (int(archived),),
        )]
    return jsonify(items=[document_json(row) for row in rows], total=total, page=page, per_page=per_page, categories=categories)


@app.get("/api/documents/<int:document_id>/preview")
def preview_document(document_id: int):
    with connect_db() as db:
        row = db.execute("SELECT stored_filename,storage_url FROM documents WHERE id=?", (document_id,)).fetchone()
    if not row:
        return jsonify(error="Document not found."), 404
    if row["storage_url"]:
        return redirect(row["storage_url"])
    if not row["stored_filename"] or not (UPLOADS / row["stored_filename"]).is_file():
        return jsonify(error="This sample document has no preview file."), 404
    return send_from_directory(UPLOADS, row["stored_filename"], as_attachment=False)


@app.get("/api/documents/<int:document_id>/download")
def download_document(document_id: int):
    with connect_db() as db:
        row = db.execute("SELECT filename,stored_filename,storage_url FROM documents WHERE id=?", (document_id,)).fetchone()
    if not row:
        return jsonify(error="Document not found."), 404
    if row["storage_url"]:
        return _stream_remote(row["storage_url"], row["filename"])
    if not row["stored_filename"] or not (UPLOADS / row["stored_filename"]).is_file():
        return jsonify(error="This sample document has no attached file."), 404
    return send_from_directory(UPLOADS, row["stored_filename"], as_attachment=True, download_name=row["filename"])


def _stream_remote(url: str, download_name: str) -> Response:
    """Send a Cloudinary object back to the browser as a file download.

    Redirecting would drop the original filename, so the object is proxied
    through this process instead.
    """
    if requests is None:
        return jsonify(error="The file could not be downloaded right now."), 502
    try:
        upstream = requests.get(url, stream=True, timeout=30)
    except requests.RequestException:
        return jsonify(error="The file could not be downloaded right now."), 502
    if upstream.status_code != 200:
        upstream.close()
        return jsonify(error="The file could not be downloaded right now."), 502

    def body():
        try:
            yield from upstream.iter_content(chunk_size=64 * 1024)
        finally:
            upstream.close()

    headers = {"Content-Disposition": dump_options_header("attachment", {"filename": download_name})}
    return Response(
        stream_with_context(body()),
        content_type=upstream.headers.get("Content-Type", "application/octet-stream"),
        headers=headers,
    )


@app.post("/api/documents/bulk-archive")
def bulk_archive_documents():
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids", [])
    if not isinstance(ids, list) or not ids or not all(type(item) is int and item > 0 for item in ids):
        return jsonify(error="Choose one or more documents to archive."), 400
    ids = list(dict.fromkeys(ids))
    placeholders = ",".join("?" for _ in ids)
    with connect_db() as db:
        cursor = db.execute(
            f"UPDATE documents SET archived=1 WHERE archived=0 AND id IN ({placeholders})",
            ids,
        )
        updated = cursor.rowcount
    return jsonify(ok=True, updated=updated)


@app.post("/api/documents/bulk-delete")
def bulk_delete_documents():
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids", [])
    if not isinstance(ids, list) or not ids or not all(type(item) is int and item > 0 for item in ids):
        return jsonify(error="Choose one or more documents to delete."), 400
    ids = list(dict.fromkeys(ids))
    placeholders = ",".join("?" for _ in ids)
    with connect_db() as db:
        rows = db.execute(
            f"SELECT id,stored_filename,storage_public_id FROM documents WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        if not rows:
            return jsonify(error="No selected documents were found to delete."), 404
        db.execute(f"DELETE FROM documents WHERE id IN ({placeholders})", ids)
        unused_files = [
            row["stored_filename"]
            for row in rows
            if row["stored_filename"]
            and not db.execute(
                "SELECT 1 FROM documents WHERE stored_filename=? LIMIT 1",
                (row["stored_filename"],),
            ).fetchone()
        ]

    for stored_filename in set(unused_files):
        stored_path = (UPLOADS / Path(stored_filename).name).resolve()
        if stored_path.parent == UPLOADS.resolve() and stored_path.is_file():
            try:
                stored_path.unlink()
            except OSError:
                pass
    for public_id in {row["storage_public_id"] for row in rows if row["storage_public_id"]}:
        cloudinary_service.delete_media(public_id)
    return jsonify(ok=True, deleted=len(rows))


@app.post("/api/documents/<int:document_id>/archive")
def archive_document(document_id: int):
    with connect_db() as db:
        cursor = db.execute("UPDATE documents SET archived=1 WHERE id=?", (document_id,))
    if cursor.rowcount == 0:
        return jsonify(error="Document not found."), 404
    return jsonify(ok=True)


@app.get("/api/employees")
def list_employees():
    with connect_db() as db:
        rows = db.execute(
            """SELECT e.id,e.employee_code,e.name,e.designation,e.email,e.department,e.status,e.photo_filename,e.created_at,
                      COUNT(CASE WHEN d.archived=0 THEN 1 END) AS document_count,
                      MAX(CASE WHEN d.archived=0 THEN d.uploaded_at END) AS last_updated
               FROM employees e LEFT JOIN documents d ON d.employee_id=e.id
               GROUP BY e.id ORDER BY e.id"""
        ).fetchall()
    return jsonify([dict(row) for row in rows])


@app.get("/api/clients")
def list_clients():
    with connect_db() as db:
        rows = db.execute("SELECT c.*,COUNT(d.id) AS document_count FROM clients c LEFT JOIN documents d ON d.client_id=c.id AND d.archived=0 GROUP BY c.id ORDER BY c.name").fetchall()
    return jsonify([dict(row) for row in rows])


@app.post("/api/clients")
def create_client():
    payload = request.get_json(silent=True) or request.form
    name = str(payload.get("name", "")).strip()
    status = str(payload.get("status", "Active")).strip() or "Active"
    if not name:
        return jsonify(error="Client name is required."), 400
    if status not in {"Active", "Inactive"}:
        return jsonify(error="Choose a valid client status."), 400
    try:
        photo_filename = save_profile_photo(request.files.get("photo"))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    now = datetime.now(timezone.utc).isoformat()
    with connect_db() as db:
        if db.execute("SELECT 1 FROM clients WHERE name=? COLLATE NOCASE", (name,)).fetchone():
            remove_profile_photo(photo_filename)
            return jsonify(error="A client with that name already exists."), 409
        existing_codes = [row[0] for row in db.execute("SELECT client_code FROM clients WHERE client_code IS NOT NULL")]
        next_number = max((int(code.rsplit("-", 1)[-1]) for code in existing_codes if code.rsplit("-", 1)[-1].isdigit()), default=0) + 1
        code = str(payload.get("client_code", "")).strip() or f"DFC-{next_number:04d}"
        cursor = db.execute("INSERT INTO clients(client_code,name,company,email,status,photo_filename,created_at) VALUES(?,?,?,?,?,?,?)", (code, name, str(payload.get("company", "")).strip(), str(payload.get("email", "")).strip(), status, photo_filename, now))
        row = db.execute("SELECT * FROM clients WHERE id=?", (cursor.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.put("/api/clients/<int:client_id>")
def update_client(client_id: int):
    payload = request.get_json(silent=True) or request.form
    name = str(payload.get("name", "")).strip()
    status = str(payload.get("status", "Active")).strip() or "Active"
    if not name:
        return jsonify(error="Client name is required."), 400
    if status not in {"Active", "Inactive"}:
        return jsonify(error="Choose a valid client status."), 400
    with connect_db() as db:
        client = db.execute("SELECT photo_filename FROM clients WHERE id=?", (client_id,)).fetchone()
        if not client:
            return jsonify(error="Client not found."), 404
        if db.execute("SELECT 1 FROM clients WHERE name=? COLLATE NOCASE AND id<>?", (name, client_id)).fetchone():
            return jsonify(error="A client with that name already exists."), 409
        try:
            new_photo_filename = save_profile_photo(request.files.get("photo"))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        old_photo_filename = client["photo_filename"]
        photo_filename = new_photo_filename or (None if payload.get("remove_photo") == "1" else old_photo_filename)
        db.execute("UPDATE clients SET name=?,company=?,email=?,status=?,photo_filename=? WHERE id=?", (name, str(payload.get("company", "")).strip(), str(payload.get("email", "")).strip(), status, photo_filename, client_id))
        row = db.execute("SELECT * FROM clients WHERE id=?", (client_id,)).fetchone()
    if photo_filename != old_photo_filename:
        remove_profile_photo(old_photo_filename)
    return jsonify(dict(row))


@app.delete("/api/clients/<int:client_id>")
def delete_client(client_id: int):
    with connect_db() as db:
        client = db.execute("SELECT photo_filename FROM clients WHERE id=?", (client_id,)).fetchone()
        if not client:
            return jsonify(error="Client not found."), 404
        if db.execute("SELECT 1 FROM documents WHERE client_id=? LIMIT 1", (client_id,)).fetchone():
            return jsonify(error="This client has documents. Remove or reassign them before deleting the client."), 409
        if db.execute("SELECT 1 FROM projects WHERE client_id=? LIMIT 1", (client_id,)).fetchone():
            return jsonify(error="This client is linked to projects. Reassign those projects before deleting the client."), 409
        db.execute("DELETE FROM clients WHERE id=?", (client_id,))
    remove_profile_photo(client["photo_filename"])
    return jsonify(deleted=True)


@app.get("/api/clients/next-id")
def next_client_code():
    with connect_db() as db:
        codes = [row[0] for row in db.execute("SELECT client_code FROM clients WHERE client_code IS NOT NULL")]
    number = max((int(code.rsplit("-", 1)[-1]) for code in codes if code.rsplit("-", 1)[-1].isdigit()), default=0) + 1
    return jsonify(client_code=f"DFC-{number:04d}")


@app.get("/api/projects/next-id")
def next_project_code():
    with connect_db() as db:
        codes = [row[0] for row in db.execute("SELECT project_code FROM projects WHERE project_code IS NOT NULL")]
    number = max((int(code.rsplit("-", 1)[-1]) for code in codes if code.rsplit("-", 1)[-1].isdigit()), default=0) + 1
    return jsonify(project_code=f"DFP-{number:04d}")


@app.get("/api/projects")
def list_projects():
    with connect_db() as db:
        rows = db.execute("SELECT p.*,c.name AS client_name,COUNT(d.id) AS document_count FROM projects p LEFT JOIN clients c ON c.id=p.client_id LEFT JOIN documents d ON d.project_id=p.id AND d.archived=0 GROUP BY p.id ORDER BY p.name").fetchall()
    return jsonify([dict(row) for row in rows])


@app.post("/api/projects")
def create_project():
    payload = request.get_json(silent=True) or request.form
    name = str(payload.get("name", "")).strip()
    if not name:
        return jsonify(error="Project name is required."), 400
    client_id = payload.get("client_id") or None
    status = str(payload.get("status", "Active")).strip() or "Active"
    if status not in {"Active", "On Hold", "Completed"}:
        return jsonify(error="Choose a valid project status."), 400
    try:
        client_id = int(client_id) if client_id else None
    except (TypeError, ValueError):
        return jsonify(error="Choose a valid client."), 400
    try:
        photo_filename = save_profile_photo(request.files.get("photo"))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    now = datetime.now(timezone.utc).isoformat()
    with connect_db() as db:
        if client_id and not db.execute("SELECT 1 FROM clients WHERE id=?", (client_id,)).fetchone():
            remove_profile_photo(photo_filename)
            return jsonify(error="The selected client was not found."), 400
        if db.execute("SELECT 1 FROM projects WHERE name=? COLLATE NOCASE", (name,)).fetchone():
            remove_profile_photo(photo_filename)
            return jsonify(error="A project with that name already exists."), 409
        existing_codes = [row[0] for row in db.execute("SELECT project_code FROM projects WHERE project_code IS NOT NULL")]
        next_number = max((int(code.rsplit("-", 1)[-1]) for code in existing_codes if code.rsplit("-", 1)[-1].isdigit()), default=0) + 1
        code = str(payload.get("project_code", "")).strip() or f"DFP-{next_number:04d}"
        cursor = db.execute("INSERT INTO projects(project_code,name,client_id,status,photo_filename,created_at) VALUES(?,?,?,?,?,?)", (code, name, client_id, status, photo_filename, now))
        row = db.execute("SELECT p.*,c.name AS client_name FROM projects p LEFT JOIN clients c ON c.id=p.client_id WHERE p.id=?", (cursor.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.put("/api/projects/<int:project_id>")
def update_project(project_id: int):
    payload = request.get_json(silent=True) or request.form
    name = str(payload.get("name", "")).strip()
    if not name:
        return jsonify(error="Project name is required."), 400
    client_id = payload.get("client_id") or None
    status = str(payload.get("status", "Active")).strip() or "Active"
    if status not in {"Active", "On Hold", "Completed"}:
        return jsonify(error="Choose a valid project status."), 400
    try:
        client_id = int(client_id) if client_id else None
    except (TypeError, ValueError):
        return jsonify(error="Choose a valid client."), 400
    with connect_db() as db:
        project = db.execute("SELECT photo_filename FROM projects WHERE id=?", (project_id,)).fetchone()
        if not project:
            return jsonify(error="Project not found."), 404
        if client_id and not db.execute("SELECT 1 FROM clients WHERE id=?", (client_id,)).fetchone():
            return jsonify(error="The selected client was not found."), 400
        if db.execute("SELECT 1 FROM projects WHERE name=? COLLATE NOCASE AND id<>?", (name, project_id)).fetchone():
            return jsonify(error="A project with that name already exists."), 409
        try:
            new_photo_filename = save_profile_photo(request.files.get("photo"))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        old_photo_filename = project["photo_filename"]
        photo_filename = new_photo_filename or (None if payload.get("remove_photo") == "1" else old_photo_filename)
        db.execute("UPDATE projects SET name=?,client_id=?,status=?,photo_filename=? WHERE id=?", (name, client_id, status, photo_filename, project_id))
        row = db.execute("SELECT p.*,c.name AS client_name FROM projects p LEFT JOIN clients c ON c.id=p.client_id WHERE p.id=?", (project_id,)).fetchone()
    if photo_filename != old_photo_filename:
        remove_profile_photo(old_photo_filename)
    return jsonify(dict(row))


@app.delete("/api/projects/<int:project_id>")
def delete_project(project_id: int):
    with connect_db() as db:
        project = db.execute("SELECT photo_filename FROM projects WHERE id=?", (project_id,)).fetchone()
        if not project:
            return jsonify(error="Project not found."), 404
        if db.execute("SELECT 1 FROM documents WHERE project_id=? LIMIT 1", (project_id,)).fetchone():
            return jsonify(error="This project has documents. Remove or reassign them before deleting the project."), 409
        db.execute("DELETE FROM projects WHERE id=?", (project_id,))
    remove_profile_photo(project["photo_filename"])
    return jsonify(deleted=True)


@app.get("/api/owners/<owner_type>/<int:owner_id>/documents")
def owner_documents(owner_type: str, owner_id: int):
    tables = {"employee": ("employees", "employee_id"), "client": ("clients", "client_id"), "project": ("projects", "project_id")}
    if owner_type not in tables:
        return jsonify(error="Unknown document owner type."), 404
    table, foreign_key = tables[owner_type]
    with connect_db() as db:
        owner = db.execute(f"SELECT * FROM {table} WHERE id=?", (owner_id,)).fetchone()
        if not owner:
            return jsonify(error="Record not found."), 404
        owner_data = dict(owner)
        if owner_type == "project" and owner_data.get("client_id"):
            client = db.execute("SELECT name FROM clients WHERE id=?", (owner_data["client_id"],)).fetchone()
            owner_data["client_name"] = client["name"] if client else ""
        rows = db.execute(f"SELECT d.*,COALESCE(e.name,c.name,p.name) AS employee,COALESCE(e.name,c.name,p.name) AS owner_name,COALESCE(e.employee_code,c.client_code,p.project_code) AS owner_code,e.employee_code,e.designation AS employee_designation FROM documents d LEFT JOIN employees e ON e.id=d.employee_id LEFT JOIN clients c ON c.id=d.client_id LEFT JOIN projects p ON p.id=d.project_id WHERE d.{foreign_key}=? AND d.archived=0 ORDER BY d.uploaded_at DESC,d.id DESC", (owner_id,)).fetchall()
    return jsonify(owner=owner_data, documents=[document_json(row) for row in rows])


@app.get("/api/employees/<int:employee_id>/documents")
def employee_documents(employee_id: int):
    query = request.args.get("q", "").strip()
    file_type = request.args.get("file_type", "").strip().upper()
    sort = request.args.get("sort", "newest").lower()
    order = "ASC" if sort == "oldest" else "DESC"
    clauses = ["d.employee_id=?", "d.archived=0"]
    params: list[Any] = [employee_id]
    if query:
        clauses.append("(d.filename LIKE ? OR d.document_title LIKE ? OR d.category LIKE ?)")
        params.extend([f"%{query}%"] * 3)
    if file_type:
        clauses.append("d.file_format=?")
        params.append(file_type)
    where = " AND ".join(clauses)
    with connect_db() as db:
        employee = db.execute("SELECT id,employee_code,name,designation,department,status,photo_filename FROM employees WHERE id=?", (employee_id,)).fetchone()
        if not employee:
            return jsonify(error="Employee not found."), 404
        total_all = db.execute("SELECT COUNT(*) FROM documents WHERE employee_id=? AND archived=0", (employee_id,)).fetchone()[0]
        documents = db.execute(
            f"""SELECT d.*,e.name AS employee,e.employee_code,e.designation AS employee_designation
                FROM documents d JOIN employees e ON e.id=d.employee_id WHERE {where}
                ORDER BY d.uploaded_at {order},d.id {order}""",
            params,
        ).fetchall()
    profile = dict(employee)
    if not profile["department"]:
        title = profile["designation"].lower()
        profile["department"] = "Design" if "design" in title else "Engineering" if "engineer" in title else "Human Resources" if "hr" in title else "Analytics" if "analyst" in title else "Operations"
    return jsonify(employee=profile, total=total_all, filtered_total=len(documents), documents=[document_json(row) for row in documents])


@app.get("/api/employees/next-id")
def next_employee_code():
    with connect_db() as db:
        codes = [row[0] for row in db.execute("SELECT employee_code FROM employees WHERE employee_code IS NOT NULL")]
    number = max((int(code.rsplit("-", 1)[-1]) for code in codes if code.rsplit("-", 1)[-1].isdigit()), default=0) + 1
    return jsonify(employee_code=f"DFE-{number:04d}")


@app.post("/api/employees")
def create_employee():
    payload = request.get_json(silent=True) or {}
    values = request.form if request.form else payload
    name = str(values.get("name", "")).strip()
    designation = str(values.get("designation", "Employee")).strip() or "Employee"
    email = str(values.get("email", "")).strip()
    department = str(values.get("department", "")).strip()
    status = str(values.get("status", "Active")).strip() or "Active"
    if not name:
        return jsonify(error="Employee name is required."), 400
    if not email or "@" not in email:
        return jsonify(error="Enter a valid email address."), 400
    if status not in {"Active", "Inactive"}:
        return jsonify(error="Choose a valid employee status."), 400
    photo = request.files.get("photo")
    photo_filename = None
    if photo and photo.filename:
        photo.stream.seek(0, os.SEEK_END)
        photo_size = photo.stream.tell()
        photo.stream.seek(0)
        if photo_size > 2 * 1024 * 1024:
            return jsonify(error="Employee photos must be 2 MB or smaller."), 413
        safe_name = secure_filename(photo.filename)
        extension = Path(safe_name).suffix.lower()
        if extension not in {".jpg", ".jpeg", ".png"}:
            return jsonify(error="Employee photos must be JPG or PNG files."), 415
        PHOTOS.mkdir(parents=True, exist_ok=True)
        photo_filename = f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}_{safe_name}"
        photo.save(PHOTOS / photo_filename)
    with connect_db() as db:
        codes = [row[0] for row in db.execute("SELECT employee_code FROM employees WHERE employee_code IS NOT NULL")]
        highest = max((int(code.rsplit("-", 1)[-1]) for code in codes if code.rsplit("-", 1)[-1].isdigit()), default=0)
        code = str(values.get("employee_code", "")).strip() or f"DFE-{highest + 1:04d}"
        try:
            cursor = db.execute(
                "INSERT INTO employees(employee_code,name,designation,email,department,status,photo_filename,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (code, name, designation, email, department, status, photo_filename, datetime.now(timezone.utc).isoformat()),
            )
        except sqlite3.IntegrityError:
            return jsonify(error="An employee with that ID already exists."), 409
        result = db.execute("SELECT id,employee_code,name,designation,email,department,status,photo_filename FROM employees WHERE id=?", (cursor.lastrowid,)).fetchone()
    return jsonify(dict(result)), 201


@app.put("/api/employees/<int:employee_id>")
def update_employee(employee_id: int):
    values = request.form
    name = values.get("name", "").strip()
    designation = values.get("designation", "Employee").strip() or "Employee"
    email = values.get("email", "").strip()
    department = values.get("department", "").strip()
    status = values.get("status", "Active").strip() or "Active"
    if not name:
        return jsonify(error="Employee name is required."), 400
    if not email or "@" not in email:
        return jsonify(error="Enter a valid email address."), 400
    if status not in {"Active", "Inactive"}:
        return jsonify(error="Choose a valid employee status."), 400

    photo = request.files.get("photo")
    new_photo_filename = None
    if photo and photo.filename:
        photo.stream.seek(0, os.SEEK_END)
        photo_size = photo.stream.tell()
        photo.stream.seek(0)
        if photo_size > 2 * 1024 * 1024:
            return jsonify(error="Employee photos must be 2 MB or smaller."), 413
        safe_name = secure_filename(photo.filename)
        extension = Path(safe_name).suffix.lower()
        if extension not in {".jpg", ".jpeg", ".png"}:
            return jsonify(error="Employee photos must be JPG or PNG files."), 415
        PHOTOS.mkdir(parents=True, exist_ok=True)
        new_photo_filename = f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}_{safe_name}"
        photo.save(PHOTOS / new_photo_filename)

    with connect_db() as db:
        employee = db.execute("SELECT photo_filename FROM employees WHERE id=?", (employee_id,)).fetchone()
        if not employee:
            if new_photo_filename:
                (PHOTOS / new_photo_filename).unlink(missing_ok=True)
            return jsonify(error="Employee not found."), 404
        old_photo_filename = employee["photo_filename"]
        photo_filename = new_photo_filename or (None if values.get("remove_photo") == "1" else old_photo_filename)
        db.execute(
            "UPDATE employees SET name=?,designation=?,email=?,department=?,status=?,photo_filename=? WHERE id=?",
            (name, designation, email, department, status, photo_filename, employee_id),
        )
        result = db.execute(
            "SELECT id,employee_code,name,designation,email,department,status,photo_filename FROM employees WHERE id=?",
            (employee_id,),
        ).fetchone()
    if old_photo_filename and photo_filename != old_photo_filename:
        old_photo_path = (PHOTOS / Path(old_photo_filename).name).resolve()
        if old_photo_path.parent == PHOTOS.resolve() and old_photo_path.is_file():
            old_photo_path.unlink(missing_ok=True)
    return jsonify(dict(result))


@app.delete("/api/employees/<int:employee_id>")
def delete_employee(employee_id: int):
    with connect_db() as db:
        employee = db.execute("SELECT photo_filename FROM employees WHERE id=?", (employee_id,)).fetchone()
        if not employee:
            return jsonify(error="Employee not found."), 404
        documents = db.execute(
            "SELECT stored_filename FROM documents WHERE employee_id=?",
            (employee_id,),
        ).fetchall()
        db.execute("DELETE FROM documents WHERE employee_id=?", (employee_id,))
        db.execute("DELETE FROM employees WHERE id=?", (employee_id,))
        unused_files = [
            row["stored_filename"]
            for row in documents
            if row["stored_filename"]
            and not db.execute(
                "SELECT 1 FROM documents WHERE stored_filename=? LIMIT 1",
                (row["stored_filename"],),
            ).fetchone()
        ]

    for stored_filename in set(unused_files):
        stored_path = (UPLOADS / Path(stored_filename).name).resolve()
        if stored_path.parent == UPLOADS.resolve() and stored_path.is_file():
            stored_path.unlink(missing_ok=True)
    photo_filename = employee["photo_filename"]
    if photo_filename:
        photo_path = (PHOTOS / Path(photo_filename).name).resolve()
        if photo_path.parent == PHOTOS.resolve() and photo_path.is_file():
            photo_path.unlink(missing_ok=True)
    return jsonify(ok=True, deleted_documents=len(documents))


@app.get("/employee-photos/<path:filename>")
def employee_photo(filename: str):
    return send_from_directory(PHOTOS, filename)


@app.get("/profile-photos/<path:filename>")
def profile_photo(filename: str):
    return send_from_directory(PHOTOS, filename)


@app.get("/employees/new")
def add_employee_page():
    return render_template("add_employee.html", edit_employee_id=None)


@app.get("/employees/<int:employee_id>/edit")
def edit_employee_page(employee_id: int):
    with connect_db() as db:
        exists = db.execute("SELECT 1 FROM employees WHERE id=?", (employee_id,)).fetchone()
    if not exists:
        return "Employee not found.", 404
    return render_template("add_employee.html", edit_employee_id=employee_id)


@app.get("/employees/<int:employee_id>/documents")
def employee_documents_page(employee_id: int):
    return render_template("employee_documents.html")


@app.get("/clients")
def clients_page():
    return render_template("entity_directory.html", entity_type="client", title="Clients")


@app.get("/clients/new")
def add_client_page():
    return render_template("add_client.html", edit_client_id=None)


@app.get("/clients/<int:client_id>/edit")
def edit_client_page(client_id: int):
    with connect_db() as db:
        exists = db.execute("SELECT 1 FROM clients WHERE id=?", (client_id,)).fetchone()
    if not exists:
        return "Client not found.", 404
    return render_template("add_client.html", edit_client_id=client_id)


@app.get("/projects")
def projects_page():
    return render_template("entity_directory.html", entity_type="project", title="Projects")


@app.get("/projects/new")
def add_project_page():
    return render_template("add_project.html", edit_project_id=None)


@app.get("/projects/<int:project_id>/edit")
def edit_project_page(project_id: int):
    with connect_db() as db:
        exists = db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone()
    if not exists:
        return "Project not found.", 404
    return render_template("add_project.html", edit_project_id=project_id)


@app.get("/clients/<int:client_id>/documents")
def client_documents_page(client_id: int):
    return render_template("entity_documents.html", owner_type="client", owner_id=client_id)


@app.get("/projects/<int:project_id>/documents")
def project_documents_page(project_id: int):
    return render_template("entity_documents.html", owner_type="project", owner_id=project_id)


@app.get("/employees")
def employees_page():
    return render_template("employees.html")


@app.get("/documents/upload")
def upload_document_page():
    return render_template("upload_document.html")


@app.get("/documents")
def explore_documents_page():
    return render_template("explore_documents.html")


@app.get("/profile")
def admin_profile_page():
    return render_template("admin_profile.html")


@app.get("/documents/<int:document_id>/view")
def document_viewer_page(document_id: int):
    return render_template("document_viewer.html")


@app.get("/favicon.ico")
def favicon_root():
    # Browsers request /favicon.ico directly; without this route it 404s.
    return send_from_directory(app.static_folder, "favicon.ico")


@app.errorhandler(413)
def file_too_large(_error):
    return jsonify(error="Files must be 20 MB or smaller."), 413


try:
    seed_database()
    init_db()
except Exception as error:  # noqa: BLE001 - import must never take the app down
    # A read-only filesystem (Vercel) makes the schema setup fail. Log it and
    # keep serving: routes will report a clear error instead of every request
    # dying with FUNCTION_INVOCATION_FAILED.
    import sys

    print(f"[app] database initialisation skipped: {error!r}", file=sys.stderr)

if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"}
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=debug)
