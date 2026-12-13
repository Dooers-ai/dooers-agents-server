"""S3-compatible object storage for Dooers-managed chat artifacts (e.g. Magalu Object Storage).

Selected by ``CHAT_STORAGE_SERVICE=dooers`` plus ``DOOERS_STORAGE_BACKEND=s3``. Mirrors the
GCS helpers in :mod:`dooers.agents.server.storage.gcs`: every function takes an
:class:`S3Target` and returns ``None`` / ``False`` / ``0`` on error instead of raising.
Addressing is path-style and signatures are SigV4 (what Magalu requires).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_DELETE_MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class S3Target:
    endpoint: str
    bucket: str
    region: str
    access_key_id: str
    secret_access_key: str

    @property
    def complete(self) -> bool:
        return bool(self.endpoint and self.bucket and self.access_key_id and self.secret_access_key)


def _client(t: S3Target) -> Any | None:
    if not t.complete:
        logger.warning("S3 chat storage is not fully configured (endpoint/bucket/credentials)")
        return None
    try:
        import boto3  # type: ignore[import-untyped]
        from botocore.config import Config  # type: ignore[import-untyped]
    except ImportError:
        logger.warning("boto3 is not installed; skipping S3 chat storage")
        return None
    return boto3.client(
        "s3",
        endpoint_url=t.endpoint,
        region_name=t.region or None,
        aws_access_key_id=t.access_key_id,
        aws_secret_access_key=t.secret_access_key,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def _is_missing(err: Exception) -> bool:
    resp = getattr(err, "response", None) or {}
    code = str((resp.get("Error") or {}).get("Code", ""))
    return code in {"404", "NoSuchKey", "NotFound"}


def upload_bytes(t: S3Target, key: str, data: bytes, content_type: str | None = None) -> str | None:
    """Return ``s3://bucket/key`` or None."""
    if not key.strip():
        return None
    c = _client(t)
    if c is None:
        return None
    try:
        c.put_object(Bucket=t.bucket, Key=key.strip(), Body=data, ContentType=content_type or "application/octet-stream")
        uri = f"s3://{t.bucket}/{key.strip()}"
        logger.info("S3 chat artifact uploaded %s", uri)
        return uri
    except Exception as e:
        logger.warning("S3 upload failed: %s", e)
        return None


def download_bytes(t: S3Target, key: str) -> bytes | None:
    if not key.strip():
        return None
    c = _client(t)
    if c is None:
        return None
    try:
        return c.get_object(Bucket=t.bucket, Key=key.strip())["Body"].read()
    except Exception as e:
        logger.debug("S3 download failed for %s: %s", key, e)
        return None


def object_exists(t: S3Target, key: str) -> bool:
    if not key.strip():
        return False
    c = _client(t)
    if c is None:
        return False
    try:
        c.head_object(Bucket=t.bucket, Key=key.strip())
        return True
    except Exception as e:
        if not _is_missing(e):
            logger.debug("S3 exists check failed for %s: %s", key, e)
        return False


def delete_with_retries(t: S3Target, key: str) -> bool:
    """Delete one object; a missing object counts as deleted."""
    if not key.strip():
        return True
    c = _client(t)
    if c is None:
        return False
    for attempt in range(_DELETE_MAX_ATTEMPTS):
        try:
            c.delete_object(Bucket=t.bucket, Key=key.strip())
            return True
        except Exception as e:
            if _is_missing(e):
                return True
            logger.warning("S3 delete attempt %s/%s failed for %s: %s", attempt + 1, _DELETE_MAX_ATTEMPTS, key, e)
            if attempt + 1 >= _DELETE_MAX_ATTEMPTS:
                logger.error("S3 delete exhausted retries for %s", key)
                return False
            time.sleep(0.05 * (2**attempt))
    return False


def delete_with_prefix(t: S3Target, prefix: str) -> int:
    pfx = (prefix or "").strip()
    if not pfx:
        return 0
    c = _client(t)
    if c is None:
        return 0
    n = 0
    try:
        for page in c.get_paginator("list_objects_v2").paginate(Bucket=t.bucket, Prefix=pfx):
            for obj in page.get("Contents", []) or []:
                try:
                    c.delete_object(Bucket=t.bucket, Key=obj["Key"])
                    n += 1
                except Exception as e:
                    logger.warning("S3 delete failed for %s: %s", obj.get("Key"), e)
        if n:
            logger.info("S3 deleted %d object(s) under prefix %s", n, pfx)
        return n
    except Exception as e:
        logger.warning("S3 list/delete prefix failed %s: %s", pfx, e)
        return n


def copy_same_bucket(t: S3Target, source_key: str, dest_key: str) -> str | None:
    src, dst = source_key.strip(), dest_key.strip()
    if not src or not dst:
        return None
    if src == dst:
        return f"s3://{t.bucket}/{dst}"
    c = _client(t)
    if c is None:
        return None
    try:
        c.copy_object(Bucket=t.bucket, Key=dst, CopySource={"Bucket": t.bucket, "Key": src})
        logger.info("S3 chat artifact server-side copy %s -> %s", src, dst)
        return f"s3://{t.bucket}/{dst}"
    except Exception as e:
        logger.warning("S3 copy failed %s -> %s: %s", src, dst, e)
        return None


def generate_presigned_get_url(t: S3Target, key: str, *, expiration_minutes: int = 60) -> str | None:
    if not key.strip():
        return None
    c = _client(t)
    if c is None:
        return None
    try:
        return c.generate_presigned_url(
            "get_object",
            Params={"Bucket": t.bucket, "Key": key.strip()},
            ExpiresIn=max(60, int(expiration_minutes) * 60),
        )
    except Exception as e:
        logger.warning("S3 presigned URL failed for %s: %s", key, e)
        return None
