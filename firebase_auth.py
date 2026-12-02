"""Firebase Authentication for the dashboard's single admin account.

Sign-in uses the Identity Toolkit REST API with the Web API key from ``.env``,
so no service-account JSON is needed: the key is the same one Firebase shows
in the web app config.

Only one address is allowed to reach the dashboard. There is deliberately no
sign-up path anywhere in this project.
"""

from __future__ import annotations

import os
from typing import Any

# Optional at import time: a missing SDK must not stop the app from booting.
try:
    import requests
except ImportError:  # pragma: no cover - only hit on a broken deploy
    requests = None

SIGN_IN_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"

# The only account permitted to sign in to this dashboard.
ADMIN_EMAIL = "saravanankodi5@gmail.com"

_TIMEOUT_SECONDS = 15

# Firebase error codes that all mean "wrong email or password". Collapsing
# them into one message stops the login form from revealing which addresses
# exist in the project.
_CREDENTIAL_ERRORS = {
    "EMAIL_NOT_FOUND",
    "INVALID_PASSWORD",
    "INVALID_LOGIN_CREDENTIALS",
    "INVALID_EMAIL",
}


class AuthError(Exception):
    """Raised with a message that is safe to display on the login form."""


def api_key() -> str:
    return os.environ.get("FIREBASE_API_KEY", "").strip()


def configured() -> bool:
    """True when Firebase has enough configuration to attempt a sign-in."""
    return bool(api_key())


def sign_in(email: str, password: str) -> dict[str, Any]:
    """Verify an email/password pair against Firebase.

    Returns the Firebase response payload on success. Raises :class:`AuthError`
    with a user-facing message for every failure, including a missing
    configuration.
    """
    if requests is None:
        raise AuthError(
            "The requests library is missing from this deployment. "
            "Check that requirements.txt was installed."
        )
    if not configured():
        raise AuthError(
            "Firebase Authentication is not configured. "
            "Add FIREBASE_API_KEY to your .env file and restart the server."
        )

    email = (email or "").strip()
    password = password or ""
    if not email or not password:
        raise AuthError("Enter your email address and password.")

    try:
        response = requests.post(
            SIGN_IN_URL,
            params={"key": api_key()},
            json={"email": email, "password": password, "returnSecureToken": True},
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as error:
        raise AuthError(
            "Could not reach Firebase Authentication. Check your connection and try again."
        ) from error

    try:
        payload = response.json() if response.content else {}
    except ValueError:
        payload = {}

    if not response.ok:
        raise AuthError(_message_for(response.status_code, payload))

    signed_in_email = str(payload.get("email", "")).strip().casefold()
    if signed_in_email != ADMIN_EMAIL.casefold():
        raise AuthError("This account is not authorised to use this dashboard.")

    return payload


def _message_for(status_code: int, payload: dict[str, Any]) -> str:
    """Turn a Firebase error response into a message safe to render."""
    code = ""
    error = payload.get("error")
    if isinstance(error, dict):
        code = str(error.get("message", "")).upper()
    elif isinstance(error, str):
        code = error.upper()

    if code in _CREDENTIAL_ERRORS:
        return "The email address or password is incorrect."
    if code == "TOO_MANY_ATTEMPTS_TRY_LATER":
        return "Too many attempts. Wait a moment and try again."
    if code == "OPERATION_NOT_ALLOWED":
        return "Email/Password sign-in is disabled for this Firebase project."
    if code == "INVALID_API_KEY":
        return "FIREBASE_API_KEY is not valid. Check your .env file."
    if code == "ADMIN_ONLY_OPERATION":
        return "This account is not authorised to use this dashboard."
    if status_code == 429:
        return "Too many attempts. Wait a moment and try again."
    if status_code >= 500:
        return "Firebase Authentication is unavailable right now. Try again shortly."
    return "The email address or password is incorrect."
