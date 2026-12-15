"""GCS blob upload and V4 signed read URLs (optional google-cloud-storage)."""

from __future__ import annotations

import logging
import threading
from datetime import timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from google.cloud.storage import Client  # noqa: F401

logger = logging.getLogger(__name__)

# One client and one credential per process. Building ``storage.Client()`` runs
# ``google.auth.default()`` (metadata server round trips) and a fresh credential
# must be refreshed before use, so creating them per blob made every attachment
# cost several extra HTTP calls. Both are safe to share across worker threads.
_clients_lock = threading.Lock()
_default_client: Any = None
_iam_credentials: Any = None
_iam_client: Any = None


def reset_clients() -> None:
    """Drop the cached clients (tests, or after a credentials change)."""
    global _default_client, _iam_credentials, _iam_client
    with _clients_lock:
        _default_client = None
        _iam_credentials = None
        _iam_client = None


def _get_default_client() -> Any:
    global _default_client
    from google.cloud import storage  # type: ignore[import-untyped]

    client = _default_client
    if client is not None:
        return client
    with _clients_lock:
        if _default_client is None:
            _default_client = storage.Client()
        return _default_client


def _get_iam_signer() -> tuple[Any, Any]:
    """Return ``(client, credentials)`` with a valid access token for ``signBlob``."""
    global _iam_credentials, _iam_client
    import google.auth
    from google.auth.transport import requests as google_auth_requests
    from google.cloud import storage

    with _clients_lock:
        if _iam_credentials is None:
            source, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            _iam_credentials = source
            _iam_client = storage.Client(credentials=source)
        source = _iam_credentials
        if not getattr(source, "token", None) or not getattr(source, "valid", False):
            source.refresh(google_auth_requests.Request())
        return _iam_client, source


def upload_bytes_to_blob_name(
    bucket_name: str,
    blob_name: str,
    data: bytes,
    content_type: str | None = None,
) -> str | None:
    """Return gs:// URI or None."""
    if not bucket_name.strip() or not blob_name.strip():
        return None
    try:
        from google.cloud import storage  # type: ignore[import-untyped]  # noqa: F401
    except ImportError:
        logger.warning("google-cloud-storage is not installed; skipping GCS upload")
        return None
    try:
        client = _get_default_client()
        bucket = client.bucket(bucket_name.strip())
        blob = bucket.blob(blob_name.strip())
        blob.upload_from_string(data, content_type=content_type or "application/octet-stream")
        uri = f"gs://{bucket_name.strip()}/{blob_name.strip()}"
        logger.info("GCS chat artifact uploaded %s", uri)
        return uri
    except Exception as e:
        logger.warning("GCS upload failed: %s", e)
        return None


def generate_signed_get_url(
    bucket_name: str,
    blob_name: str,
    *,
    expiration_minutes: int = 60,
) -> str | None:
    if not bucket_name.strip() or not blob_name.strip():
        return None
    try:
        from google.cloud import storage  # type: ignore[import-untyped]  # noqa: F401
    except ImportError:
        return None
    try:
        client = _get_default_client()
        bucket = client.bucket(bucket_name.strip())
        blob = bucket.blob(blob_name.strip())
        return blob.generate_signed_url(
            expiration=timedelta(minutes=expiration_minutes),
            method="GET",
            version="v4",
        )
    except Exception as e:
        logger.warning("GCS signed URL failed for %s: %s", blob_name, e)
        return None


def generate_signed_get_url_via_iam(
    bucket_name: str,
    blob_name: str,
    *,
    expiration_minutes: int = 60,
) -> str | None:
    """V4 signed GET using the runtime service account (``iam.signBlob``).

    Cloud Run has no JSON key. The ADC access token plus the SA email makes
    ``generate_signed_url`` call ``signBlob`` instead of a local signer. The
    SA must hold ``iam.serviceAccounts.signBlob`` on itself.
    """
    if not bucket_name.strip() or not blob_name.strip():
        return None
    try:
        import google.auth  # noqa: F401
        from google.cloud import storage  # noqa: F401
    except ImportError:
        logger.warning("google-cloud-storage is not installed; skipping IAM signed URL")
        return None
    try:
        client, source = _get_iam_signer()
        email = getattr(source, "service_account_email", None) or ""
        if not email or email == "default":
            logger.warning("GCS IAM signed URL skipped: runtime SA email unavailable")
            return None
        blob = client.bucket(bucket_name.strip()).blob(blob_name.strip())
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(minutes=expiration_minutes),
            method="GET",
            service_account_email=email,
            access_token=source.token,
        )
    except Exception as e:
        logger.warning("GCS IAM signed URL failed for %s: %s", blob_name, e)
        return None


def delete_blobs_with_prefix(bucket_name: str, prefix: str) -> int:
    """Delete all objects whose names start with ``prefix``. Returns count deleted."""
    bn = bucket_name.strip()
    pfx = (prefix or "").strip()
    if not bn or not pfx:
        return 0
    try:
        from google.cloud import storage  # type: ignore[import-untyped]  # noqa: F401
    except ImportError:
        return 0
    try:
        client = _get_default_client()
        bucket = client.bucket(bn)
        n = 0
        for blob in bucket.list_blobs(prefix=pfx):
            try:
                blob.delete()
                n += 1
            except Exception as e:
                logger.warning("GCS delete failed for %s: %s", blob.name, e)
        if n:
            logger.info("GCS deleted %d object(s) under prefix %s", n, pfx)
        return n
    except Exception as e:
        logger.warning("GCS list/delete prefix failed %s: %s", pfx, e)
        return 0


def copy_blob_same_bucket(
    bucket_name: str,
    source_blob_name: str,
    dest_blob_name: str,
) -> str | None:
    """Server-side copy within one bucket (no download through app memory).

    Uses the JSON ``copy``/``rewrite`` API. Prefer this for promoting ``no-thread/``
    objects to a thread prefix when the workload SA can ``objects.get`` + ``create``
    but multipart client uploads fail (size, timeout, or policy edge cases).
    """
    bn = bucket_name.strip()
    src = source_blob_name.strip()
    dst = dest_blob_name.strip()
    if not bn or not src or not dst:
        return None
    if src == dst:
        return f"gs://{bn}/{dst}"
    try:
        from google.cloud import storage  # type: ignore[import-untyped]  # noqa: F401
    except ImportError:
        return None
    try:
        client = _get_default_client()
        bucket = client.bucket(bn)
        source_blob = bucket.blob(src)
        if not source_blob.exists():
            return None
        bucket.copy_blob(source_blob, bucket, dst)
        uri = f"gs://{bn}/{dst}"
        logger.info("GCS chat artifact server-side copy %s -> %s", src, dst)
        return uri
    except Exception as e:
        logger.warning("GCS copy_blob failed %s -> %s: %s", src, dst, e)
        return None


def download_bytes(bucket_name: str, blob_name: str) -> bytes | None:
    """Read object bytes or None if missing / error."""
    if not bucket_name.strip() or not blob_name.strip():
        return None
    try:
        from google.cloud import storage  # type: ignore[import-untyped]  # noqa: F401
    except ImportError:
        return None
    try:
        client = _get_default_client()
        bucket = client.bucket(bucket_name.strip())
        blob = bucket.blob(blob_name.strip())
        if not blob.exists():
            return None
        return blob.download_as_bytes()
    except Exception as e:
        logger.debug("GCS download failed for %s: %s", blob_name, e)
        return None
