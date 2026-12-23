"""Agent Skills folders: zip uploads, files, versions, dedup, storage limit, trash, secret grants."""

from __future__ import annotations

import base64
import io
import json
import stat
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

from dooers.agents.server.features.memory import MemoryOwner
from dooers.agents.server.features.skills import (
    AgentSkills,
    InMemorySkillStore,
    NoSkillBlobStore,
    SkillError,
    collect_skill_garbage,
    slugify,
)
from dooers.agents.server.features.skills import api as skills_api
from dooers.agents.server.features.skills.models import SkillRecord, check_slug, parse_skill_md
from dooers.agents.server.protocol.models import User
from tests.test_skills import _frame, _router

SKILL_MD = """---
name: pdf-forms
description: Fill PDF forms. Use when the user asks to fill a PDF form.
license: Apache-2.0
metadata:
  secrets: [GITHUB_TOKEN]
---

# PDF forms

Read `reference/fields.md`, then run `python scripts/fill.py`.
"""


def _zip(files: dict[str, bytes | str], *, links: tuple[str, ...] = ()) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            info = zipfile.ZipInfo(path)
            info.compress_type = zipfile.ZIP_DEFLATED
            if path in links:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, data.encode() if isinstance(data, str) else data)
    return buffer.getvalue()


def _skill_zip(**extra: bytes | str) -> bytes:
    return _zip(
        {
            "pdf-forms/SKILL.md": SKILL_MD,
            "pdf-forms/reference/fields.md": "# Fields\nname, date",
            "pdf-forms/scripts/fill.py": "print('filled')\n",
            "pdf-forms/assets/logo.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
            "__MACOSX/pdf-forms/._SKILL.md": b"junk",
            **{f"pdf-forms/{k}": v for k, v in extra.items()},
        }
    )


def _api(store, user="u1", workspace="w1", configurator=False) -> AgentSkills:
    owner = MemoryOwner(agent_id="a1", organization_id="o1", workspace_id=workspace, user_id=user, user_name=user.title())
    return AgentSkills(store, owner, configurator=configurator)


async def test_zip_upload_keeps_folder_files_and_claude_front_matter():
    store = InMemorySkillStore()
    api = _api(store)
    skill, created = await api.import_file(_skill_zip(), filename="pdf-forms.zip")
    assert created and skill.slug == "pdf-forms" and skill.name == "pdf-forms" and skill.version == 1
    assert skill.file_count == 3 and skill.secrets == ["GITHUB_TOKEN"]
    files = await api.files(skill.id)
    assert [f.path for f in files] == ["assets/logo.png", "reference/fields.md", "scripts/fill.py"]
    assert {f.path: f.mime for f in files}["scripts/fill.py"] == "text/x-python"
    content, mime = await api.read_file(skill.id, "reference/fields.md")
    assert content.startswith(b"# Fields") and mime == "text/markdown"
    assert (await api.read_file(skill.id, "SKILL.md"))[0].decode() == SKILL_MD
    record, bundle = await api.bundle(skill.id)
    assert bundle[0] == ("SKILL.md", SKILL_MD.encode()) and len(bundle) == 4

    filename, data, mime = await api.export_file(skill.id)
    assert (filename, mime) == ("pdf-forms.zip", "application/zip")
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert "pdf-forms/SKILL.md" in names and "pdf-forms/scripts/fill.py" in names
    # Uploading the downloaded zip again changes nothing (same content → no new version).
    again, created_again = await api.import_file(data, filename=filename)
    assert not created_again and again.id == skill.id and again.version == 1


async def test_skill_md_alone_exports_as_md_and_needs_no_storage():
    store = InMemorySkillStore(blobs=NoSkillBlobStore())
    api = _api(store)
    skill, _ = await api.import_file(SKILL_MD.encode(), filename="SKILL.md")
    assert skill.file_count == 0
    assert (await api.export_file(skill.id))[0] == "pdf-forms.md"
    with pytest.raises(SkillError, match="no file storage"):
        await api.import_file(_skill_zip(), filename="x.zip")


@pytest.mark.parametrize(
    ("files", "links", "message"),
    [
        ({"SKILL.md": SKILL_MD, "../evil.py": "x"}, (), "leave the skill folder"),
        ({"SKILL.md": SKILL_MD, "/etc/passwd": "x"}, (), "relative"),
        ({"SKILL.md": SKILL_MD, "link": "/etc/passwd"}, ("link",), "links"),
        ({"README.md": "no skill here"}, (), "SKILL.md"),
        ({"a/SKILL.md": SKILL_MD, "b/x.md": "x"}, (), "SKILL.md"),
        ({"SKILL.md": SKILL_MD, "config.env": "token ghp_abcdefghijklmnopqrstuvwxyz0123456789"}, (), "secret"),
    ],
)
async def test_unsafe_or_invalid_archives_are_refused(files, links, message):
    with pytest.raises(SkillError, match=message):
        await _api(InMemorySkillStore()).import_file(_zip(files, links=links), filename="x.zip")


async def test_compression_bomb_and_size_limit(monkeypatch):
    bomb = _zip({"SKILL.md": SKILL_MD, "big.txt": b"0" * (3 * 1024 * 1024)})
    with pytest.raises(SkillError, match="compresses suspiciously"):
        await _api(InMemorySkillStore()).import_file(bomb, filename="x.zip")
    monkeypatch.setattr("dooers.agents.server.features.skills.bundle.SKILL_MAX_BUNDLE_BYTES", 1000)
    with pytest.raises(SkillError, match="larger than"):
        await _api(InMemorySkillStore()).import_file(_zip({"SKILL.md": SKILL_MD, "x.bin": b"\x01" * 2000}), filename="x.zip")


def test_claude_name_rules():
    assert slugify("Resumo de Reunião") == "resumo-de-reuniao"
    assert slugify("Claude helper") == "helper"
    with pytest.raises(SkillError):
        check_slug("Upper-Case")
    with pytest.raises(SkillError, match="reserved"):
        check_slug("my-claude-skill")
    meta = parse_skill_md("---\nname: Resumo de Reunião\ndescription: d\n---\nx")
    assert (meta.slug, meta.title) == ("resumo-de-reuniao", "Resumo de Reunião")


async def test_versions_dedup_restore_and_lazy_v1():
    store = InMemorySkillStore()
    api = _api(store)
    skill, _ = await api.import_file(_skill_zip(), filename="pdf-forms.zip")
    used_v1, limit = await api.usage()
    assert used_v1 > 0 and limit == 2 * 1024**3
    v2 = await api.update(skill.id, body="New steps.")
    assert v2.version == 2 and v2.file_count == 3
    assert await api.usage() == (used_v1, limit)  # unchanged files are stored once
    toggled = await api.update(skill.id, enabled=False)
    assert toggled.version == 2 and toggled.enabled is False
    restored = await api.restore(skill.id, 1)
    assert restored.version == 3 and "fill.py" in restored.body
    versions = await api.versions(skill.id)
    assert [(v.number, v.note) for v in versions] == [(3, "restored from v1"), (2, "edited"), (1, "uploaded")]
    assert "license: Apache-2.0" in (await api.read_file(skill.id, "SKILL.md", version=2))[0].decode()

    # A skill saved before versions existed gets its v1 when first read.
    now = datetime.now(UTC)
    old = SkillRecord(
        id="sk_old",
        agent_id="a1",
        organization_id="o1",
        workspace_id="w1",
        user_id="u1",
        name="Atas",
        description="atas",
        body="1. Liste",
        created_at=now,
        updated_at=now,
    )
    await store.create(old)
    assert [v.number for v in await api.versions("sk_old")] == [1]
    assert (await api.export("sk_old")).startswith("---\nname: atas\n")


async def test_agent_saves_text_files_and_removes_them():
    api = _api(InMemorySkillStore())
    skill, _ = await api.save("Relatório", "relatório semanal", "Rode scripts/r.py", files={"scripts/r.py": "print(1)"})
    assert skill.file_count == 1
    skill, _ = await api.save("Relatório", "relatório semanal", "Rode scripts/r.py", files={"scripts/r.py": None, "a.md": "x"})
    assert [f.path for f in await api.files(skill.id)] == ["a.md"] and skill.version == 2
    with pytest.raises(SkillError):
        await api.save("Relatório", "relatório semanal", "x", files={"../x": "y"})


async def test_storage_limit(monkeypatch):
    monkeypatch.setattr(skills_api, "SKILL_MAX_AGENT_BYTES", 50)
    with pytest.raises(SkillError, match="GB"):
        await _api(InMemorySkillStore()).import_file(_skill_zip(), filename="x.zip")


async def test_trash_untrash_purge_and_garbage_collection():
    store = InMemorySkillStore()
    api = _api(store)
    skill, _ = await api.import_file(_skill_zip(), filename="pdf-forms.zip")
    assert await api.delete(skill.id)
    assert await api.list() == [] and await api.catalog() == [] and await api.load(skill.id) is None
    assert [s.id for s in await api.trash()] == [skill.id]
    assert (await api.untrash(skill.id)).deleted_at is None
    await api.delete(skill.id)
    # Recent files are kept; an expired trash purges the skill, then its unused files go.
    assert await collect_skill_garbage(store) == (0, 0)
    later = datetime.now(UTC) + timedelta(days=31)
    purged, deleted = await collect_skill_garbage(store, now=later)
    assert purged == 1 and deleted == 3 and await store.get(skill.id) is None

    other, _ = await api.import_file(_skill_zip(), filename="pdf-forms.zip")
    await api.delete(other.id)
    assert await api.purge(other.id) and await api.trash() == []


async def test_secret_grants_are_per_person_and_declared_only():
    store = InMemorySkillStore()
    creator = _api(store, user="cris", configurator=True)
    skill, _ = await creator.import_file(_skill_zip(), filename="pdf-forms.zip", scope="agent")
    ana, bia = _api(store, user="ana"), _api(store, user="bia")
    assert await ana.granted_secrets(skill.id) == []
    assert await ana.grant_secret(skill.id, "AWS_KEY") is False
    assert await ana.grant_secret(skill.id, "GITHUB_TOKEN") is True
    assert await ana.granted_secrets(skill.id) == ["GITHUB_TOKEN"] and await bia.granted_secrets(skill.id) == []
    guest = _api(store, user="guest:x", workspace="")
    assert await guest.grant_secret(skill.id, "GITHUB_TOKEN") is False
    await ana.revoke_secret(skill.id, "GITHUB_TOKEN")
    assert await ana.granted_secrets(skill.id) == []


async def test_frames_upload_files_export_versions_trash_and_secrets():
    store = InMemorySkillStore()
    ana = User(user_id="ana", user_name="Ana", workspace_role="member")
    router, ws = await _router(store, ana)
    data = _skill_zip()
    pieces = [data[i : i + 700] for i in range(0, len(data), 700)]
    for index, piece in enumerate(pieces):
        payload = {"upload_id": "up1", "index": index, "data": base64.b64encode(piece).decode()}
        await router.route(ws, _frame({"id": f"p{index}", "type": "skill.upload.chunk", "payload": payload}))
    await router.route(ws, _frame({"id": "i1", "type": "skill.import", "payload": {"upload_id": "up1", "filename": "pdf.zip"}}))
    acks = {f["payload"]["ack_id"]: f["payload"] for f in ws.frames("ack")}
    assert all(acks[f"p{i}"]["ok"] for i in range(len(pieces))) and acks["i1"]["ok"], acks.get("i1")
    results = {f["payload"]["ack_id"]: f["payload"]["data"] for f in ws.frames("skill.result")}
    skill_id = results["i1"]["skill"]["id"]

    await router.route(ws, _frame({"id": "l1", "type": "skill.list", "payload": {}}))
    listing = ws.frames("skill.list.result")[-1]["payload"]
    assert listing["files_enabled"] and listing["storage_used_bytes"] > 0 and listing["storage_limit_bytes"] == 2 * 1024**3

    await router.route(ws, _frame({"id": "f1", "type": "skill.files", "payload": {"skill_id": skill_id}}))
    await router.route(ws, _frame({"id": "f2", "type": "skill.file", "payload": {"skill_id": skill_id, "path": "scripts/fill.py"}}))
    await router.route(ws, _frame({"id": "e1", "type": "skill.export", "payload": {"skill_id": skill_id}}))
    await router.route(ws, _frame({"id": "u1", "type": "skill.update", "payload": {"skill_id": skill_id, "body": "v2"}}))
    await router.route(ws, _frame({"id": "r1", "type": "skill.restore", "payload": {"skill_id": skill_id, "number": 1}}))
    await router.route(ws, _frame({"id": "v1", "type": "skill.versions", "payload": {"skill_id": skill_id}}))
    await router.route(ws, _frame({"id": "g1", "type": "skill.secret.grant", "payload": {"skill_id": skill_id, "secret": "GITHUB_TOKEN"}}))
    await router.route(ws, _frame({"id": "d1", "type": "skill.delete", "payload": {"skill_id": skill_id}}))
    await router.route(ws, _frame({"id": "t1", "type": "skill.trash", "payload": {}}))
    await router.route(ws, _frame({"id": "t2", "type": "skill.untrash", "payload": {"skill_id": skill_id}}))

    acks = {f["payload"]["ack_id"]: f["payload"] for f in ws.frames("ack")}
    assert all(acks[k]["ok"] for k in ("f1", "f2", "e1", "u1", "r1", "v1", "g1", "d1", "t1", "t2")), acks
    results: dict[str, list[dict]] = {}
    for f in ws.frames("skill.result"):
        results.setdefault(f["payload"]["ack_id"], []).append(f["payload"]["data"])
    assert [f["path"] for f in results["f1"][0]["files"]] == ["assets/logo.png", "reference/fields.md", "scripts/fill.py"]
    assert base64.b64decode(results["f2"][0]["data"]) == b"print('filled')\n"
    exported = b"".join(base64.b64decode(p["data"]) for p in sorted(results["e1"], key=lambda p: p["index"]))
    assert results["e1"][0]["filename"] == "pdf-forms.zip" and zipfile.ZipFile(io.BytesIO(exported)).testzip() is None
    assert [v["number"] for v in results["v1"][0]["versions"]] == [3, 2, 1] and results["v1"][0]["active"] == 3
    assert results["g1"][0]["granted"] == ["GITHUB_TOKEN"]
    assert [s["id"] for s in results["t1"][0]["skills"]] == [skill_id]
    assert json.dumps(results)  # all JSON-serializable


async def test_upload_chunk_rejects_unknown_upload_and_bad_base64():
    router, ws = await _router(InMemorySkillStore(), User(user_id="ana"))
    await router.route(ws, _frame({"id": "p1", "type": "skill.upload.chunk", "payload": {"upload_id": "x", "index": 1, "data": "AA=="}}))
    await router.route(ws, _frame({"id": "p2", "type": "skill.upload.chunk", "payload": {"upload_id": "x", "index": 0, "data": "@@"}}))
    await router.route(ws, _frame({"id": "i1", "type": "skill.import", "payload": {"upload_id": "nope"}}))
    acks = {f["payload"]["ack_id"]: f["payload"] for f in ws.frames("ack")}
    assert acks["p1"]["error"]["code"] == "NOT_FOUND" and acks["p2"]["error"]["code"] == "INVALID_PAYLOAD"
    assert acks["i1"]["error"]["code"] == "NOT_FOUND"
