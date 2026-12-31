"""Skill bundles: the folder of a skill (``SKILL.md`` + other files), from a ``.zip`` or loose files.

Uploads are untrusted: paths are normalized (no ``..``, no absolute paths, no links), sizes and
file counts are capped (:data:`SKILL_MAX_BUNDLE_BYTES`, :data:`SKILL_MAX_FILES`) and archives
whose sizes do not add up or compress suspiciously well are refused before anything is extracted.
"""

from __future__ import annotations

import hashlib
import io
import mimetypes
import posixpath
import stat
import zipfile
from dataclasses import dataclass

from dooers.agents.server.features.skills.models import (
    SKILL_MAX_BUNDLE_BYTES,
    SKILL_MAX_FILES,
    SKILL_MAX_PATH_CHARS,
    SKILL_MD,
    SkillError,
    SkillFile,
    looks_like_secret,
)

#: Archive members that are never part of a skill (macOS/Windows/VCS leftovers).
_JUNK_PARTS = {"__MACOSX", ".DS_Store", "Thumbs.db", ".git", ".svn", "__pycache__"}
#: An archive member expanding more than this many times its compressed size is refused.
_MAX_RATIO = 200
_TEXT_EXTENSIONS = {
    ".md",
    ".markdown",
    ".txt",
    ".html",
    ".htm",
    ".css",
    ".js",
    ".mjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".csv",
    ".tsv",
    ".xml",
    ".svg",
    ".py",
    ".sh",
    ".bash",
    ".rb",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".sql",
    ".r",
    ".tex",
    ".rst",
    ".env.example",
    ".j2",
    ".jinja",
}


@dataclass(frozen=True)
class BundleEntry:
    path: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def guess_mime(path: str) -> str:
    lower = path.lower()
    if lower.endswith((".md", ".markdown")):
        return "text/markdown"
    if lower.endswith(".py"):
        return "text/x-python"
    if lower.endswith((".sh", ".bash")):
        return "text/x-shellscript"
    if lower.endswith((".yaml", ".yml")):
        return "application/yaml"
    mime, _ = mimetypes.guess_type(lower)
    return mime or "application/octet-stream"


def is_text_path(path: str) -> bool:
    lower = path.lower()
    return any(lower.endswith(ext) for ext in _TEXT_EXTENSIONS) or guess_mime(path).startswith("text/")


def normalize_path(raw: str) -> str | None:
    """A safe relative POSIX path, ``None`` for junk entries. Raises :class:`SkillError` on unsafe paths."""
    text = str(raw or "").replace("\\", "/")
    if not text or text.endswith("/"):
        return None
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        raise SkillError(f"file path {raw!r} must be relative")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise SkillError(f"file path {raw!r} must not leave the skill folder")
    if not parts or any(p in _JUNK_PARTS or p.startswith("._") for p in parts):
        return None
    path = posixpath.join(*parts)
    if len(path) > SKILL_MAX_PATH_CHARS:
        raise SkillError(f"file path {path[:60]!r}... is longer than {SKILL_MAX_PATH_CHARS} characters")
    if any(ord(c) < 32 for c in path):
        raise SkillError(f"file path {path!r} has control characters")
    return path


def read_zip(data: bytes) -> list[BundleEntry]:
    """Members of an uploaded ``.zip``, checked before extraction."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError("the file is not a valid .zip archive") from exc
    with archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
        if len(infos) > SKILL_MAX_FILES * 2:
            raise SkillError(f"the archive has too many files (limit {SKILL_MAX_FILES})")
        declared = 0
        chosen: list[tuple[str, zipfile.ZipInfo]] = []
        for info in infos:
            if info.flag_bits & 0x1:
                raise SkillError("encrypted archives are not supported")
            mode = (info.external_attr >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                raise SkillError(f"links are not allowed in a skill ({info.filename})")
            path = normalize_path(info.filename)
            if path is None:
                continue
            declared += info.file_size
            if declared > SKILL_MAX_BUNDLE_BYTES:
                raise SkillError(f"the skill is larger than {SKILL_MAX_BUNDLE_BYTES // (1024 * 1024)} MB uncompressed")
            if info.file_size > 1024 * 1024 and info.compress_size and info.file_size / info.compress_size > _MAX_RATIO:
                raise SkillError(f"{path} compresses suspiciously well; refusing the archive")
            chosen.append((path, info))
        entries: list[BundleEntry] = []
        total = 0
        for path, info in chosen:
            with archive.open(info) as handle:
                blob = handle.read(info.file_size + 1)
            if len(blob) != info.file_size:
                raise SkillError(f"{path}: size in the archive does not match its content")
            total += len(blob)
            if total > SKILL_MAX_BUNDLE_BYTES:
                raise SkillError(f"the skill is larger than {SKILL_MAX_BUNDLE_BYTES // (1024 * 1024)} MB uncompressed")
            entries.append(BundleEntry(path, blob))
    return entries


def looks_like_zip(data: bytes) -> bool:
    return data[:4] in (b"PK\x03\x04", b"PK\x05\x06")


def build_bundle(entries: list[BundleEntry]) -> tuple[str, list[BundleEntry]]:
    """``(skill_md_text, other_files)`` from loose entries: finds ``SKILL.md`` at the root or inside
    one enclosing folder (that folder is dropped), checks limits, paths and secrets."""
    clean: dict[str, bytes] = {}
    for entry in entries:
        path = normalize_path(entry.path)
        if path is None:
            continue
        if path in clean:
            raise SkillError(f"{path} appears twice")
        clean[path] = entry.data
    if not clean:
        raise SkillError("the upload has no files")
    if SKILL_MD not in clean:
        tops = {p.split("/", 1)[0] for p in clean}
        if len(tops) == 1 and all("/" in p for p in clean):
            top = next(iter(tops))
            clean = {p[len(top) + 1 :]: d for p, d in clean.items()}
    if SKILL_MD not in clean:
        lowered = {p.lower(): p for p in clean}
        if "skill.md" in lowered:
            clean[SKILL_MD] = clean.pop(lowered["skill.md"])
        else:
            raise SkillError("a skill needs a SKILL.md file at the top of the folder")
    if len(clean) > SKILL_MAX_FILES:
        raise SkillError(f"a skill can have up to {SKILL_MAX_FILES} files")
    if sum(len(d) for d in clean.values()) > SKILL_MAX_BUNDLE_BYTES:
        raise SkillError(f"the skill is larger than {SKILL_MAX_BUNDLE_BYTES // (1024 * 1024)} MB")
    try:
        skill_md = clean.pop(SKILL_MD).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError("SKILL.md must be UTF-8 text") from exc
    others = [BundleEntry(p, d) for p, d in sorted(clean.items())]
    check_bundle_secrets(others)
    return skill_md, others


def check_bundle_secrets(entries: list[BundleEntry]) -> None:
    """Refuse files that look like they hold a secret: every file that reads as UTF-8 text is checked,
    whatever its extension (``.env``, ``config``, ``Makefile``...)."""
    for entry in entries:
        if len(entry.data) > 2 * 1024 * 1024:
            continue
        try:
            text = entry.data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if looks_like_secret(text):
            raise SkillError(f"{entry.path} looks like it holds a secret (API key, token, private key); remove it first")


def manifest(entries: list[BundleEntry]) -> list[SkillFile]:
    return [SkillFile(path=e.path, sha256=e.sha256, size=len(e.data), mime=guess_mime(e.path)) for e in entries]


def write_zip(slug: str, skill_md: str, files: list[tuple[str, bytes]]) -> bytes:
    """A downloadable ``<slug>.zip``: one folder named after the skill, like the Agent Skills format."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{slug}/{SKILL_MD}", skill_md)
        for path, data in files:
            archive.writestr(f"{slug}/{path}", data)
    return buffer.getvalue()
