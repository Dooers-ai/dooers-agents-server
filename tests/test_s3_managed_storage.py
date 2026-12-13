"""Dooers-managed chat storage on an S3-compatible store (DOOERS_STORAGE_BACKEND=s3).

Used on Magalu Cloud: same org-prefixed keys as the GCS managed mode, written through
the org's own S3 credentials, path-style + SigV4 presigned reads, fail-closed without
a prefix. GCS managed mode is unchanged when the backend is not s3.
"""

from urllib.parse import urlparse

import pytest

from dooers.agents.server.config import AgentConfig
from dooers.agents.server.storage import s3
from dooers.agents.server.storage.chat_artifacts import (
    chat_storage_service_ready,
    delete_chat_artifacts_for_thread,
    put_chat_artifact,
    resolve_chat_artifact_backend,
    sign_chat_artifact_read_url,
    try_fetch_upload_entry_from_blob,
)

ORG_PREFIX = "agents/e7d3594c-f61f-49c7-a4a0-ca288dd0619e/"
S3_ENV = {
    "DOOERS_S3_ENDPOINT": "https://br-se1.magaluobjects.com",
    "DOOERS_S3_BUCKET": "dooers-mgc-agent-data",
    "DOOERS_S3_REGION": "br-se1",
    "DOOERS_S3_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "DOOERS_S3_SECRET_ACCESS_KEY": "secretexample",
}


def _cfg(prefix: str = ORG_PREFIX, **kw) -> AgentConfig:
    return AgentConfig(
        database_type="postgres",
        chat_storage_service="dooers",
        dooers_storage_backend="s3",
        dooers_storage_prefix=prefix,
        dooers_s3_endpoint=S3_ENV["DOOERS_S3_ENDPOINT"],
        dooers_s3_bucket=S3_ENV["DOOERS_S3_BUCKET"],
        dooers_s3_region=S3_ENV["DOOERS_S3_REGION"],
        dooers_s3_access_key_id=S3_ENV["DOOERS_S3_ACCESS_KEY_ID"],
        dooers_s3_secret_access_key=S3_ENV["DOOERS_S3_SECRET_ACCESS_KEY"],
        **kw,
    )


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def put_object(self, Bucket, Key, Body, ContentType):  # noqa: N803
        self.calls.append(("put", Key))
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):  # noqa: N803
        self.calls.append(("get", Key))
        if Key not in self.objects:
            raise _missing()
        data = self.objects[Key]

        class B:
            def read(self):
                return data

        return {"Body": B()}

    def head_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise _missing()

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.calls.append(("delete", Key))
        self.objects.pop(Key, None)

    def get_paginator(self, _name):
        objs = self.objects

        class P:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                yield {"Contents": [{"Key": k} for k in list(objs) if k.startswith(Prefix)]}

        return P()


def _missing() -> Exception:
    e = Exception("not found")
    e.response = {"Error": {"Code": "404"}}  # type: ignore[attr-defined]
    return e


@pytest.fixture
def fake(monkeypatch) -> FakeS3:
    f = FakeS3()
    monkeypatch.setattr(s3, "_client", lambda _t: f)
    return f


def test_env_selects_s3_backend(monkeypatch):
    monkeypatch.setenv("CHAT_STORAGE_SERVICE", "dooers")
    monkeypatch.setenv("DOOERS_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOOERS_STORAGE_PREFIX", ORG_PREFIX)
    for k, v in S3_ENV.items():
        monkeypatch.setenv(k, v)
    cfg = AgentConfig(database_type="postgres")
    assert cfg.dooers_s3_bucket == "dooers-mgc-agent-data"
    assert cfg.dooers_s3_endpoint == "https://br-se1.magaluobjects.com"
    assert resolve_chat_artifact_backend(cfg) == "s3"
    assert "secretexample" not in repr(cfg)


def test_default_backend_stays_gcs(monkeypatch):
    monkeypatch.delenv("DOOERS_STORAGE_BACKEND", raising=False)
    cfg = AgentConfig(database_type="postgres", chat_storage_service="dooers", dooers_storage_prefix=ORG_PREFIX)
    assert cfg.dooers_storage_backend == "gcs"
    assert resolve_chat_artifact_backend(cfg) == "gcp"


def test_s3_fails_closed_without_prefix(fake):
    cfg = _cfg(prefix="")
    assert resolve_chat_artifact_backend(cfg) == "none"
    assert not chat_storage_service_ready(cfg)
    uri, _key = put_chat_artifact(cfg, data=b"x", content_type="text/plain", agent_id="a1", thread_id="t1", ref_id="r1", filename="f.txt")
    assert uri is None
    assert fake.calls == []
    assert sign_chat_artifact_read_url(cfg, "chat-artifacts/v1/a1/t1/r1/f.txt") is None


def test_put_fetch_delete_use_org_prefix(fake):
    cfg = _cfg()
    uri, key = put_chat_artifact(
        cfg, data=b"hello", content_type="text/plain", agent_id="a1", thread_id="t1", ref_id="r1", filename="f.txt"
    )
    assert key == f"{ORG_PREFIX}chat-artifacts/v1/a1/t1/r1/f.txt"
    assert uri == f"s3://dooers-mgc-agent-data/{key}"
    entry = try_fetch_upload_entry_from_blob(cfg, agent_id="a1", thread_id="t1", ref_id="r1", filename="f.txt")
    assert entry is not None and entry.data == b"hello"
    assert delete_chat_artifacts_for_thread(cfg, agent_id="a1", thread_id="t1") == 1
    assert fake.objects == {}
    assert all(k.startswith(ORG_PREFIX) for _op, k in fake.calls)


def test_sign_refuses_keys_outside_prefix(fake):
    cfg = _cfg()
    assert sign_chat_artifact_read_url(cfg, "agents/other-org/chat-artifacts/v1/a1/t1/r1/f.txt") is None


def test_presigned_url_is_path_style_sigv4():
    pytest.importorskip("boto3")
    cfg = _cfg()
    key = f"{ORG_PREFIX}chat-artifacts/v1/a1/t1/r1/f.txt"
    url = sign_chat_artifact_read_url(cfg, key)
    assert url is not None
    u = urlparse(url)
    assert u.netloc == "br-se1.magaluobjects.com"
    assert u.path == f"/dooers-mgc-agent-data/{key}"
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in u.query
    assert "X-Amz-Expires=3600" in u.query


def test_incomplete_target_does_not_call_out():
    t = s3.S3Target(endpoint="", bucket="b", region="", access_key_id="k", secret_access_key="s")
    assert s3.upload_bytes(t, "agents/x/k", b"x") is None
    assert s3.generate_presigned_get_url(t, "agents/x/k") is None
