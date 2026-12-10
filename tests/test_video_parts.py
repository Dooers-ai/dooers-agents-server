"""Video attachments are opt-in: only agents whose allowlist names ``video`` receive them."""

from __future__ import annotations

import pytest

from dooers.agents.server.exceptions import UnsupportedContentTypeError
from dooers.agents.server.handlers.content_policy import (
    accepts_video,
    format_allowed_content_policy_denial,
    normalize_allowed_content_types,
)
from dooers.agents.server.handlers.pipeline import HandlerPipeline
from dooers.agents.server.llm.user_input import _video_to_input_text
from dooers.agents.server.protocol.models import (
    DocumentPart,
    VideoPart,
    WireS2C_DocumentPart,
    WireS2C_VideoPart,
    deserialize_s2c_part,
)
from dooers.agents.server.storage.chat_upload_file_policy import (
    enforce_allowed_chat_file_kind,
    infer_chat_upload_kind,
)
from dooers.agents.server.upload_store import UploadStore

from .conftest import MemoryPersistence

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32


def _pipeline(allowed: str | None) -> tuple[HandlerPipeline, UploadStore]:
    store = UploadStore()
    pipeline = HandlerPipeline(
        persistence=MemoryPersistence(),  # type: ignore[arg-type]
        upload_store=store,
        allowed_content_types=normalize_allowed_content_types(allowed),
    )
    return pipeline, store


async def _resolve(pipeline: HandlerPipeline, parts: list[dict]):
    return await pipeline._resolve_content_parts_async(parts, agent_id="a1", thread_id=None)


def test_upload_kind_and_allowlist() -> None:
    assert infer_chat_upload_kind("video/mp4", "clip.mp4") == "video"
    assert infer_chat_upload_kind("application/octet-stream", "clip.mp4") == "video"
    enforce_allowed_chat_file_kind(filename="clip.mp4", mime_type="video/mp4", allowed_raw="text,image,video")
    with pytest.raises(ValueError, match="video"):
        enforce_allowed_chat_file_kind(filename="clip.mp4", mime_type="video/mp4", allowed_raw="text,image,document")


def test_opt_in_only_when_listed() -> None:
    assert accepts_video(normalize_allowed_content_types("text,video")) is True
    assert accepts_video(normalize_allowed_content_types("text,image,document")) is False
    assert accepts_video(None) is False


def test_denial_names_video_when_not_allowed() -> None:
    part = VideoPart(data=MP4, mime_type="video/mp4", filename="clip.mp4")
    assert format_allowed_content_policy_denial(parts=[part], allowed=frozenset({"video", "text"})) is None
    msg = format_allowed_content_policy_denial(parts=[part], allowed=frozenset({"text"}))
    assert msg is not None and "video" in msg


@pytest.mark.asyncio
async def test_video_part_rejected_without_opt_in() -> None:
    for allowed in (None, "text,audio,image,document"):
        pipeline, store = _pipeline(allowed)
        ref = store.store(MP4, "clip.mp4", "video/mp4")
        with pytest.raises(UnsupportedContentTypeError):
            await _resolve(pipeline, [{"type": "video", "ref_id": ref, "filename": "clip.mp4"}])


@pytest.mark.asyncio
async def test_video_part_with_opt_in() -> None:
    pipeline, store = _pipeline("text,image,video")
    ref = store.store(MP4, "clip.mp4", "video/mp4")
    handler, storage = await _resolve(pipeline, [{"type": "video", "ref_id": ref, "filename": "clip.mp4"}])
    assert isinstance(handler[0], VideoPart)
    assert handler[0].data == MP4 and handler[0].mime_type == "video/mp4" and handler[0].size_bytes == len(MP4)
    assert isinstance(storage[0], WireS2C_VideoPart) and storage[0].ref_id == ref


@pytest.mark.asyncio
async def test_video_sent_as_document_becomes_video_for_opted_in_agents_only() -> None:
    # Chat clients that predate the video part send a video as a document.
    pipeline, store = _pipeline("text,image,document,video")
    ref = store.store(MP4, "clip.mp4", "video/mp4")
    handler, storage = await _resolve(pipeline, [{"type": "document", "ref_id": ref, "filename": "clip.mp4"}])
    assert isinstance(handler[0], VideoPart)
    # History keeps the type the client sent, so that client still shows it.
    assert isinstance(storage[0], WireS2C_DocumentPart)

    pipeline, store = _pipeline("text,image,document")
    ref = store.store(MP4, "clip.mp4", "video/mp4")
    handler, storage = await _resolve(pipeline, [{"type": "document", "ref_id": ref, "filename": "clip.mp4"}])
    assert isinstance(handler[0], DocumentPart)

    pipeline, store = _pipeline(None)
    ref = store.store(MP4, "clip.mp4", "video/mp4")
    handler, _ = await _resolve(pipeline, [{"type": "document", "ref_id": ref, "filename": "clip.mp4"}])
    assert isinstance(handler[0], DocumentPart)


@pytest.mark.asyncio
async def test_url_only_video() -> None:
    pipeline, _ = _pipeline("text,video")
    handler, storage = await _resolve(
        pipeline, [{"type": "video", "url": "https://x.test/clip.mp4", "mime_type": "video/mp4", "filename": "clip.mp4"}]
    )
    assert isinstance(handler[0], VideoPart) and handler[0].url == "https://x.test/clip.mp4"
    assert isinstance(storage[0], WireS2C_VideoPart)


def test_history_and_llm_text() -> None:
    assert isinstance(deserialize_s2c_part({"type": "video", "filename": "clip.mp4"}), WireS2C_VideoPart)
    line = _video_to_input_text(VideoPart(mime_type="video/mp4", filename="clip.mp4", url="https://x.test/c.mp4"))
    assert line["text"].startswith("[video: clip.mp4]")
