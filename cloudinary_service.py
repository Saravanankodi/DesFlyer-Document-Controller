"""Cloudinary uploads for the documents this dashboard stores.

The helpers degrade gracefully: when the Cloudinary variables are missing they
return ``None`` and the caller falls back to writing the file under
``instance/uploads``, so the project still runs from an empty ``.env``.
"""

from __future__ import annotations

import io
import os
from typing import Any

import cloudinary
from cloudinary import uploader

DOCUMENT_FOLDER = "desflyer/documents"

_TIMEOUT_SECONDS = 60


def _value(name: str) -> str:
    return os.environ.get(name, "").strip()


def configured() -> bool:
    """True when Cloudinary can accept an upload.

    An unsigned upload preset only needs the cloud name. Signed uploads need
    the API key pair as well.
    """
    if not _value("CLOUDINARY_CLOUD_NAME"):
        return False
    if _value("CLOUDINARY_UPLOAD_PRESET"):
        return True
    return bool(_value("CLOUDINARY_API_KEY")) and bool(_value("CLOUDINARY_API_SECRET"))


def _configure() -> None:
    cloudinary.config(
        cloud_name=_value("CLOUDINARY_CLOUD_NAME"),
        api_key=_value("CLOUDINARY_API_KEY") or None,
        api_secret=_value("CLOUDINARY_API_SECRET") or None,
        secure=True,
    )


def upload_document(file_storage: Any, *, filename: str) -> dict[str, Any] | None:
    """Upload one document and describe the stored object.

    Returns ``None`` when Cloudinary is not configured, in which case the
    caller should keep using local disk. Otherwise the mapping has ``url``,
    ``public_id``, ``bytes`` and ``format`` keys.
    """
    if not configured():
        return None

    file_storage.stream.seek(0)
    data = file_storage.stream.read()
    file_storage.stream.seek(0)
    if not data:
        return None

    _configure()
    options: dict[str, Any] = {
        "folder": DOCUMENT_FOLDER,
        "resource_type": "auto",
        "use_filename": True,
        "unique_filename": True,
        "overwrite": False,
        "timeout": _TIMEOUT_SECONDS,
    }
    preset = _value("CLOUDINARY_UPLOAD_PRESET")
    if preset:
        # An unsigned preset lets Cloudinary accept the upload without a
        # signature, which is why the preset is preferred when it is set.
        options["upload_preset"] = preset

    result = uploader.upload(io.BytesIO(data), **options)
    url = str(result.get("secure_url") or result.get("url") or "")
    if not url:
        return None

    return {
        "url": url,
        "public_id": str(result.get("public_id") or ""),
        "bytes": int(result.get("bytes") or len(data)),
        "format": str(result.get("format") or ""),
    }


def delete_media(public_id: str, *, resource_type: str = "auto") -> bool:
    """Remove an object from Cloudinary. Returns True when it is gone.

    Failing to clean up remote storage must never break a delete request, so
    every error is swallowed and reported as False.
    """
    if not configured() or not public_id:
        return False
    _configure()
    try:
        result = uploader.destroy(public_id, resource_type=resource_type, timeout=_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - cleanup is best-effort by design
        return False
    return str(result.get("result", "")).lower() == "ok"
