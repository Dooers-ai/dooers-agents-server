"""Where the files of skill versions live: one object per distinct file (named by its SHA-256),
under ``<storage prefix>skills/<agent_id>/blobs/<sha256>``. A file shared by many versions (or
skills) of the same agent is stored once; ``SKILL.md`` itself is kept in the database instead.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Protocol

logger = logging.getLogger(__name__)


class SkillBlobError(RuntimeError):
    """The file storage is missing or failed."""


class SkillBlobStore(Protocol):
    #: False when the agent has no bucket: only skills made of ``SKILL.md`` alone can be saved.
    available: bool

    async def put(self, agent_id: str, sha256: str, data: bytes, mime: str) -> None: ...
    async def get(self, agent_id: str, sha256: str) -> bytes | None: ...
    async def delete(self, agent_id: str, sha256: str) -> None: ...
    async def list(self, agent_id: str) -> list[tuple[str, datetime]]: ...


class NoSkillBlobStore:
    available = False

    async def put(self, agent_id: str, sha256: str, data: bytes, mime: str) -> None:
        raise SkillBlobError("this agent has no file storage: skills can only hold SKILL.md")

    async def get(self, agent_id: str, sha256: str) -> bytes | None:
        return None

    async def delete(self, agent_id: str, sha256: str) -> None:
        return None

    async def list(self, agent_id: str) -> list[tuple[str, datetime]]:
        return []


class InMemorySkillBlobStore:
    """Process-local files (tests / offline development)."""

    available = True

    def __init__(self) -> None:
        self._blobs: dict[tuple[str, str], tuple[bytes, datetime]] = {}

    async def put(self, agent_id: str, sha256: str, data: bytes, mime: str) -> None:
        self._blobs.setdefault((agent_id, sha256), (data, datetime.now(UTC)))

    async def get(self, agent_id: str, sha256: str) -> bytes | None:
        row = self._blobs.get((agent_id, sha256))
        return row[0] if row else None

    async def delete(self, agent_id: str, sha256: str) -> None:
        self._blobs.pop((agent_id, sha256), None)

    async def list(self, agent_id: str) -> list[tuple[str, datetime]]:
        return [(sha, at) for (agent, sha), (_, at) in self._blobs.items() if agent == agent_id]


class GcsSkillBlobStore:
    """Files in the agent's GCS bucket (the same bucket and org prefix as chat files)."""

    available = True

    def __init__(self, bucket: str, prefix: str = "") -> None:
        self._bucket = bucket.strip()
        clean = (prefix or "").strip().strip("/")
        self._prefix = f"{clean}/" if clean else ""

    def _key(self, agent_id: str, sha256: str = "") -> str:
        return f"{self._prefix}skills/{agent_id}/blobs/{sha256}"

    def _bucket_ref(self):
        from dooers.agents.server.storage.gcs import _get_default_client

        return _get_default_client().bucket(self._bucket)

    async def put(self, agent_id: str, sha256: str, data: bytes, mime: str) -> None:
        def _run() -> None:
            blob = self._bucket_ref().blob(self._key(agent_id, sha256))
            if blob.exists():
                return
            blob.upload_from_string(data, content_type=mime or "application/octet-stream")

        try:
            await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001
            logger.exception("skill file upload failed")
            raise SkillBlobError("could not store the skill files; try again") from exc

    async def get(self, agent_id: str, sha256: str) -> bytes | None:
        def _run() -> bytes | None:
            blob = self._bucket_ref().blob(self._key(agent_id, sha256))
            try:
                return blob.download_as_bytes()
            except Exception as exc:  # noqa: BLE001 — NotFound and transport errors alike
                if type(exc).__name__ == "NotFound":
                    return None
                raise

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001
            logger.exception("skill file download failed")
            raise SkillBlobError("could not read the skill files; try again") from exc

    async def delete(self, agent_id: str, sha256: str) -> None:
        def _run() -> None:
            try:
                self._bucket_ref().blob(self._key(agent_id, sha256)).delete()
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ != "NotFound":
                    raise

        await asyncio.to_thread(_run)

    async def list(self, agent_id: str) -> list[tuple[str, datetime]]:
        prefix = self._key(agent_id)

        def _run() -> list[tuple[str, datetime]]:
            rows = []
            for blob in self._bucket_ref().list_blobs(prefix=prefix):
                rows.append((blob.name[len(prefix) :], blob.updated or datetime.now(UTC)))
            return rows

        return await asyncio.to_thread(_run)


def skill_blob_store_from_config(cfg: object) -> SkillBlobStore:
    """The agent's chat-file bucket when it is GCS (managed ``dooers`` storage or plain ``gcp``)."""
    service = (getattr(cfg, "chat_storage_service", "") or "").strip().lower()
    bucket = (getattr(cfg, "gcp_storage_bucket", "") or "").strip()
    if service not in ("dooers", "gcp") or not bucket:
        return NoSkillBlobStore()
    try:
        import google.cloud.storage  # type: ignore[import-untyped]  # noqa: F401
    except ImportError:
        logger.warning("google-cloud-storage is not installed; skill files are disabled")
        return NoSkillBlobStore()
    prefix = (getattr(cfg, "dooers_storage_prefix", "") or "") if service == "dooers" else ""
    return GcsSkillBlobStore(bucket, prefix)
