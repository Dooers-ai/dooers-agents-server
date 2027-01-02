from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dooers.agents.server.features.settings.models import SettingsField, SettingsFieldType, SettingsSchema
from dooers.agents.server.handlers.router import Router


@pytest.mark.asyncio
async def test_instance_projection_requires_connection_and_never_mutates_shared_defaults():
    class Custom(SettingsSchema):
        def for_instance(self, values):
            self.fields[0].value = values["name"]
            return self

    schema = Custom(fields=[SettingsField(id="name", type=SettingsFieldType.TEXT, label="Name", value="default")])
    persistence = SimpleNamespace(get_settings=AsyncMock(return_value={"name": "one"}))
    router = SimpleNamespace(
        _settings_schema=schema, _agent_id=None, _send=AsyncMock(), _send_ack=AsyncMock(), _persistence=persistence
    )
    frame = SimpleNamespace(id="request")
    await Router._handle_settings_public_schema(router, None, frame)
    persistence.get_settings.assert_not_awaited()
    router._send.assert_not_awaited()
    router._agent_id = "installation"
    await Router._handle_settings_public_schema(router, None, frame)
    persistence.get_settings.assert_awaited_once_with("installation")
    router._send.assert_awaited_once()
    assert schema.fields[0].value == "default"
    router._settings_schema = SettingsSchema(fields=schema.fields)
    await Router._handle_settings_public_schema(router, None, frame)
    assert persistence.get_settings.await_count == 1
