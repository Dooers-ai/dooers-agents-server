from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, model_validator


class SettingsFieldType(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    SELECT = "select"
    MULTISELECT = "multiselect"
    """Several ``options``; ``value`` is a list of option values."""
    CHECKBOX = "checkbox"
    TEXTAREA = "textarea"
    PASSWORD = "password"
    EMAIL = "email"
    DATE = "date"
    IMAGE = "image"
    FILE = "file"
    FILE_MULTI = "file_multi"


class SettingsFieldVisibility(StrEnum):
    """Who may receive this field over WebSocket (internal is handler-only)."""

    INTERNAL = "internal"
    CREATOR = "creator"
    USER = "user"


class SettingsSelectOption(BaseModel):
    value: str
    label: str


class SettingsField(BaseModel):
    id: str
    type: SettingsFieldType
    label: str
    required: bool = False
    readonly: bool = False
    value: Any = None
    visibility: SettingsFieldVisibility = SettingsFieldVisibility.USER
    """If False, only creator audience may patch; user audience cannot change this field on a worker."""
    user_editable: bool = True

    placeholder: str | None = None
    hint: str | None = None
    """Help text shown next to the label (an (i) icon with the text on hover)."""
    options: list[SettingsSelectOption] | None = None
    min: int | float | None = None
    max: int | float | None = None
    rows: int | None = None
    src: str | None = None
    width: int | None = None
    height: int | None = None
    upload_url: str | None = None
    accept: str | None = None


class SettingsFieldGroup(BaseModel):
    id: str
    label: str
    fields: list[SettingsField]
    collapsible: Literal["open", "closed"] | None = None
    visibility: SettingsFieldVisibility = SettingsFieldVisibility.USER
    hint: str | None = None


USER_SCOPE_SEPARATOR = "::user::"


def user_settings_key(agent_id: str, user_id: str) -> str:
    """Storage key of one person's values for ``USER`` fields (same table as the agent's)."""
    return f"{agent_id}{USER_SCOPE_SEPARATOR}{user_id}"


def is_personal_user(user_id: str | None) -> bool:
    """People who get their own ``USER`` values: signed-in users, not guests or the agent."""
    return bool(user_id) and not str(user_id).startswith("guest:")


def user_field_ids(schema: "SettingsSchema | None") -> set[str]:
    """Ids of the fields each person sets for themselves (``USER`` visibility)."""
    if schema is None:
        return set()
    return {f.id for f in _collect_all_fields(schema.fields) if f.visibility == SettingsFieldVisibility.USER}


def merge_user_values(agent_values: dict[str, Any], user_values: dict[str, Any], schema: "SettingsSchema | None") -> dict[str, Any]:
    """The agent's values with this person's own values on top — only for ``USER`` fields.

    A person who never saved a field keeps the agent's value (what everyone saw before
    per-user settings existed), then the schema default.
    """
    allowed = user_field_ids(schema)
    personal = {k: v for k, v in (user_values or {}).items() if k in allowed}
    return {**(agent_values or {}), **personal}


def normalize_setting_value(field: SettingsField, value: Any) -> Any:
    """``value`` as stored for ``field``; raises ``ValueError`` when it does not fit.

    Only ``multiselect`` is checked: a list of option values, de-duplicated in option order.
    """
    if field.type != SettingsFieldType.MULTISELECT:
        return value
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("multiselect value must be a list of strings")
    if field.options is None:
        return list(dict.fromkeys(value))
    order = [opt.value for opt in field.options]
    unknown = sorted(set(value) - set(order))
    if unknown:
        raise ValueError(f"unknown option(s): {', '.join(unknown)}")
    chosen = set(value)
    return [option for option in order if option in chosen]


def _collect_all_fields(items: list["SettingsField | SettingsFieldGroup"]) -> list[SettingsField]:
    result: list[SettingsField] = []
    for item in items:
        if isinstance(item, SettingsFieldGroup):
            result.extend(item.fields)
        else:
            result.append(item)
    return result


class SettingsSchema(BaseModel):
    version: str = "1.0"
    fields: list[SettingsField | SettingsFieldGroup]

    @model_validator(mode="after")
    def validate_unique_ids(self) -> "SettingsSchema":
        all_fields = _collect_all_fields(self.fields)
        ids = [f.id for f in all_fields]
        if len(ids) != len(set(ids)):
            raise ValueError("Field IDs must be unique")
        return self

    def get_field(self, field_id: str) -> SettingsField | None:
        for item in self.fields:
            if isinstance(item, SettingsFieldGroup):
                for field in item.fields:
                    if field.id == field_id:
                        return field
            elif item.id == field_id:
                return item
        return None

    def get_defaults(self) -> dict[str, Any]:
        return {f.id: f.value for f in _collect_all_fields(self.fields)}

    def get_fields_for_audience(self, audience: Literal["creator", "user"]) -> list["SettingsField | SettingsFieldGroup"]:
        """Fields visible to the given WebSocket subscription audience (never internal)."""

        def _field_visible(f: SettingsField) -> bool:
            if f.visibility == SettingsFieldVisibility.INTERNAL:
                return False
            if audience == "creator":
                # Studio: non-internal fields (both user- and creator-scoped).
                return f.visibility in (
                    SettingsFieldVisibility.CREATOR,
                    SettingsFieldVisibility.USER,
                )
            return f.visibility == SettingsFieldVisibility.USER

        result: list[SettingsField | SettingsFieldGroup] = []
        for item in self.fields:
            if isinstance(item, SettingsFieldGroup):
                if item.visibility == SettingsFieldVisibility.INTERNAL:
                    continue
                public_children = [f for f in item.fields if _field_visible(f)]
                if public_children:
                    group_copy = item.model_copy(update={"fields": public_children})
                    result.append(group_copy)
            elif _field_visible(item):
                result.append(item)
        return result

    def get_public_fields(self) -> list["SettingsField | SettingsFieldGroup"]:
        """Deprecated: use get_fields_for_audience('user'). Kept for backward compatibility."""
        return self.get_fields_for_audience("user")

    def for_instance(self, values: dict[str, Any]) -> "SettingsSchema":
        """Override to project instance-specific options on a copy. Never expose stored values wholesale."""
        return self

    def to_public_http_dict(self, *, include_internal: bool = False) -> dict[str, Any]:

        def field_ok(f: SettingsField) -> bool:
            if f.visibility == SettingsFieldVisibility.INTERNAL and not include_internal:
                return False
            return True

        def dump_field(f: SettingsField) -> dict[str, Any]:
            return f.model_dump(mode="json")

        items: list[dict[str, Any]] = []
        for item in self.fields:
            if isinstance(item, SettingsFieldGroup):
                if item.visibility == SettingsFieldVisibility.INTERNAL and not include_internal:
                    continue
                children = [dump_field(f) for f in item.fields if field_ok(f)]
                if not children:
                    continue
                g = item.model_dump(mode="json")
                g["fields"] = children
                items.append(g)
            elif isinstance(item, SettingsField) and field_ok(item):
                items.append(dump_field(item))

        return {"version": self.version, "fields": items}
