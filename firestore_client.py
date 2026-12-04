"""Cloud Firestore access over its REST API.

Why REST instead of ``google-cloud-firestore``: the project has no service
account and this agent has no Firebase console access, so there is no credential
to sign a service-account request with. The REST API accepts a **Firebase ID
token** instead, and the app already obtains one on every sign-in
(:func:`firebase_auth.sign_in`). Using that token is also what makes the
project's security rules work as written: rules gate writes on
``request.auth.token.email == "saravanankodi5@gmail.com"``, which is only
satisfied when a real admin ID token is presented.

Reads deliberately do not require a token - the deployed rules allow
``read: if true`` - so hydration works even before anyone signs in.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    from flask import session
except ImportError:  # pragma: no cover - Flask is always present at runtime
    session = None

_TIMEOUT = 20
_ID_TOKEN_KEY = "fs_id_token"
_REFRESH_TOKEN_KEY = "fs_refresh_token"
_EXPIRES_KEY = "fs_token_expires"

# Firestore rejects document ids outside this set; integers (our primary keys)
# are always safe.
_DOC_ID_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


class FirestoreError(RuntimeError):
    """Raised when Firestore refuses or fails a call."""


def configured() -> bool:
    """True when the project has enough config to talk to Firestore."""
    return bool(project_id())


def project_id() -> str:
    return os.environ.get("FIREBASE_PROJECT_ID", "").strip()


def _api_key() -> str:
    return os.environ.get("FIREBASE_API_KEY", "").strip()


def _base_url() -> str:
    return f"https://firestore.googleapis.com/v1/projects/{project_id()}/databases/(default)/documents"


def store_tokens(id_token: str, refresh_token: str, expires_in: int) -> None:
    """Keep the sign-in tokens in the Flask session so they survive requests."""
    _sess_set(_ID_TOKEN_KEY, id_token)
    _sess_set(_REFRESH_TOKEN_KEY, refresh_token)
    _sess_set(_EXPIRES_KEY, int(time.time()) + max(60, int(expires_in) - 60))


def clear_tokens() -> None:
    for key in (_ID_TOKEN_KEY, _REFRESH_TOKEN_KEY, _EXPIRES_KEY):
        _sess_pop(key)


def _sess_get(key: str, default: Any = None) -> Any:
    """Read from the Flask session, or ``default`` outside a request context.

    Flask's session proxy raises ``RuntimeError`` when no request is active
    (background jobs, CLI, tests). Treating that as "no token" keeps those
    callers working instead of crashing.
    """
    if session is None:
        return default
    try:
        return session.get(key, default)
    except RuntimeError:
        return default


def _sess_set(key: str, value: Any) -> None:
    if session is None:
        return
    try:
        session[key] = value
    except RuntimeError:
        pass


def _sess_pop(key: str) -> None:
    if session is None:
        return
    try:
        session.pop(key, None)
    except RuntimeError:
        pass


def _refresh(refresh_token: str) -> dict[str, Any]:
    """Exchange a refresh token for a fresh ID token."""
    key = _api_key()
    if not key:
        raise FirestoreError("FIREBASE_API_KEY is not set; cannot refresh the Firestore token.")
    body = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh_token}
    ).encode()
    request = urllib.request.Request(
        f"https://securetoken.googleapis.com/v1/token?key={key}",
        data=body,
        method="POST",
    )
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            payload = json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:  # noqa: BLE001 - surfaced to the caller
        raise FirestoreError(f"Could not refresh the Firebase token ({exc.code}).") from exc
    except urllib.error.URLError as exc:  # noqa: BLE001
        raise FirestoreError("Could not reach Firebase to refresh the session token.") from exc

    id_token = payload.get("id_token", "")
    if not id_token:
        raise FirestoreError("Firebase returned no id_token while refreshing.")
    _sess_set(_ID_TOKEN_KEY, id_token)
    # Firebase rotates the refresh token on every exchange.
    _sess_set(_REFRESH_TOKEN_KEY, payload.get("refresh_token", refresh_token))
    _sess_set(_EXPIRES_KEY, int(time.time()) + int(payload.get("expires_in", 3600)) - 60)
    return payload


def bearer_token(required: bool = True) -> str | None:
    """Return a usable admin ID token, refreshing it when it has expired."""
    id_token = _sess_get(_ID_TOKEN_KEY, "")
    if not id_token:
        if required:
            raise FirestoreError("Not signed in to Firebase yet - sign out and sign in again.")
        return None

    expires_at = int(_sess_get(_EXPIRES_KEY, 0) or 0)
    if expires_at and time.time() < expires_at:
        return id_token

    refresh_token = _sess_get(_REFRESH_TOKEN_KEY, "")
    if not refresh_token:
        if required:
            raise FirestoreError("The Firebase session expired - sign out and sign in again.")
        return None
    try:
        _refresh(refresh_token)
    except FirestoreError:
        if required:
            raise
        return None
    return _sess_get(_ID_TOKEN_KEY, "")


# --------------------------------------------------------------------------
# Value encoding: Firestore REST speaks a tagged union, not plain JSON.
# --------------------------------------------------------------------------


def encode_value(value: Any) -> dict[str, Any]:
    if value is None:
        return {"nullValue": None}
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [encode_value(item) for item in value]}}
    if isinstance(value, dict):
        return {"mapValue": {"fields": encode_fields(value)}}
    # Dates and anything exotic fall back to their string form so a row is
    # never silently dropped.
    return {"stringValue": str(value)}


def encode_fields(data: dict[str, Any]) -> dict[str, Any]:
    return {str(key): encode_value(value) for key, value in data.items()}


def decode_value(typed: Any) -> Any:
    if not isinstance(typed, dict):
        return None
    if "nullValue" in typed:
        return None
    if "stringValue" in typed:
        return typed["stringValue"]
    if "integerValue" in typed:
        try:
            return int(typed["integerValue"])
        except (TypeError, ValueError):
            return typed["integerValue"]
    if "doubleValue" in typed:
        try:
            return float(typed["doubleValue"])
        except (TypeError, ValueError):
            return typed["doubleValue"]
    if "booleanValue" in typed:
        return bool(typed["booleanValue"])
    if "arrayValue" in typed:
        return [decode_value(item) for item in (typed["arrayValue"].get("values") or [])]
    if "mapValue" in typed:
        return decode_fields(typed["mapValue"].get("fields") or {})
    if "timestampValue" in typed:
        return typed["timestampValue"]
    if "referenceValue" in typed:
        return typed["referenceValue"]
    return None


def decode_fields(fields: dict[str, Any]) -> dict[str, Any]:
    return {key: decode_value(value) for key, value in (fields or {}).items()}


def decode_document(document: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return ``(document_id, data)`` for a Firestore document resource."""
    name = document.get("name", "")
    doc_id = name.rsplit("/", 1)[-1] if name else ""
    return doc_id, decode_fields(document.get("fields") or {})


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------


def _request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    url = f"{_base_url()}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            raw = response.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:  # noqa: BLE001
        raw = exc.read().decode()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw[:400]}
        message = ((payload.get("error") or {}).get("message")) or raw[:200]
        error = FirestoreError(f"Firestore {method} {path} failed ({exc.code}): {message}")
        error.status = exc.code  # type: ignore[attr-defined]
        raise error from exc
    except urllib.error.URLError as exc:  # noqa: BLE001
        raise FirestoreError(f"Could not reach Firestore: {exc.reason}") from exc


def _authed(method: str, path: str, body: dict[str, Any] | None = None, params: dict[str, str] | None = None) -> dict[str, Any]:
    token = bearer_token(required=True)
    return _request(method, path, body, token=token, params=params)


# --------------------------------------------------------------------------
# Collection operations
# --------------------------------------------------------------------------


def list_documents(
    collection: str, token: str | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """Return every document in ``collection`` as ``(id, data)`` pairs.

    ``token`` is optional: the deployed rules allow ``read: if true``, so a
    cold instance can rebuild its cache before anyone signs in. Passing a token
    when one is available costs nothing and keeps reads working if the rules
    are later tightened to require authentication.
    """
    results: list[tuple[str, dict[str, Any]]] = []
    page_token: str | None = None
    while True:
        params = {"pageSize": "300"} if not page_token else {"pageSize": "300", "pageToken": page_token}
        payload = _request("GET", f"/{collection}", token=token, params=params)
        for document in payload.get("documents") or []:
            results.append(decode_document(document))
        page_token = payload.get("nextPageToken")
        if not page_token:
            return results


def get_document(collection: str, document_id: str) -> dict[str, Any] | None:
    try:
        payload = _request("GET", f"/{collection}/{document_id}", token=None)
    except FirestoreError as exc:
        if getattr(exc, "status", None) == 404:
            return None
        raise
    return decode_fields(payload.get("fields") or {})


def upsert(collection: str, document_id: str | int, data: dict[str, Any]) -> None:
    """Create or fully replace one document (a PATCH without a precondition)."""
    doc_id = str(document_id)
    if not doc_id or not set(doc_id) <= _DOC_ID_SAFE:
        raise FirestoreError(f"Unsafe Firestore document id: {doc_id!r}")
    _authed("PATCH", f"/{collection}/{doc_id}", {"fields": encode_fields(data)})


def delete_document(collection: str, document_id: str | int) -> None:
    """Delete one document, tolerating an already-missing document.

    A 403 is deliberately *not* swallowed: the caller reports it in the
    ``X-Firestore-Sync`` header, so a rules denial is visible instead of being
    reported as a successful sync.
    """
    try:
        _authed("DELETE", f"/{collection}/{document_id}")
    except FirestoreError as exc:
        if getattr(exc, "status", None) == 404:
            return  # Already gone; deletion is idempotent.
        raise


def replace_collection(collection: str, rows: list[tuple[str | int, dict[str, Any]]]) -> None:
    """Upsert a whole set of rows. Idempotent, so re-running it is safe.

    Uses BatchWrite (500 documents per request) so a large ``documents`` table
    does not turn into hundreds of serial round trips inside ``after_request``.
    If batching is refused for any reason it falls back to one PATCH per row,
    which is slower but has exactly the same semantics.
    """
    if not rows:
        return
    try:
        batch_write(collection, rows)
    except FirestoreError as error:
        print(f"[firestore] batch write for {collection} failed, falling back: {error}")
        for document_id, data in rows:
            upsert(collection, document_id, data)


# Firestore allows at most 500 writes in a single BatchWrite call.
_BATCH_LIMIT = 500


def batch_write(collection: str, rows: list[tuple[str | int, dict[str, Any]]]) -> None:
    """Upsert many documents in one request per 500, raising on any failure.

    Each response carries a per-write result, so a partial failure is reported
    instead of being mistaken for a complete sync.
    """
    writes = []
    for document_id, data in rows:
        doc_id = str(document_id)
        if not doc_id or not set(doc_id) <= _DOC_ID_SAFE:
            raise FirestoreError(f"Unsafe Firestore document id: {doc_id!r}")
        writes.append(
            {
                "update": {
                    "name": f"{_base_url()}/{collection}/{doc_id}",
                    "fields": encode_fields(data),
                }
            }
        )

    for start in range(0, len(writes), _BATCH_LIMIT):
        chunk = writes[start : start + _BATCH_LIMIT]
        payload = _authed("POST", ":batchWrite", {"writes": chunk})
        results = payload.get("writeResults")
        if not isinstance(results, list) or len(results) != len(chunk):
            raise FirestoreError(
                f"BatchWrite for {collection} returned {len(results) if isinstance(results, list) else 0} "
                f"results for {len(chunk)} writes."
            )
        for index, result in enumerate(results):
            status = (result or {}).get("error")
            if status:
                raise FirestoreError(
                    f"BatchWrite for {collection} write #{index} failed "
                    f"({status.get('code')}): {status.get('message', 'unknown error')}"
                )
