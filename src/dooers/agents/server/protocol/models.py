from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator

Actor = Literal["user", "assistant", "system", "tool"]
EventType = Literal[
    "message",
    "reasoning",
    "run.started",
    "run.finished",
    "tool.call",
    "tool.result",
    "tool.transaction",
    "form",
    "form.response",
    "chart",
    "carousel",
    "thread.update",
    "connector.interaction",
]
ChartType = Literal["bar", "bar_horizontal", "stacked_bar", "line", "area", "pie", "donut", "scatter"]
RunStatus = Literal["running", "succeeded", "failed", "canceled"]


# --- Handler format (what the agent developer receives in incoming.content) ---


class TextPart(BaseModel):
    type: Literal["text"] = "text"
    text: str


class AudioPart(BaseModel):
    type: Literal["audio"] = "audio"
    data: bytes
    mime_type: str
    duration: float | None = None
    filename: str | None = None
    url: str | None = Field(
        default=None,
        description="Public HTTP(S) URL when available (e.g. persisted upload); UI can replay, LLM may see link.",
    )


class ImagePart(BaseModel):
    type: Literal["image"] = "image"
    data: bytes = b""
    mime_type: str
    width: int | None = None
    height: int | None = None
    filename: str | None = None
    url: str | None = Field(
        default=None,
        description="Public HTTP(S) URL when available; LLM may fetch the image instead of using inline bytes.",
    )


class DocumentPart(BaseModel):
    type: Literal["document"] = "document"
    data: bytes
    mime_type: str
    filename: str
    size_bytes: int
    url: str | None = Field(
        default=None,
        description="Public HTTP(S) URL when available; UI can open/download from thread history.",
    )


class VideoPart(BaseModel):
    """A video the person attached. Only agents that list ``video`` in ``allowed_content_types`` get one."""

    type: Literal["video"] = "video"
    data: bytes = b""
    mime_type: str
    filename: str | None = None
    size_bytes: int | None = None
    duration: float | None = None
    url: str | None = Field(
        default=None,
        description="Public HTTP(S) URL when available (e.g. persisted upload); UI can play it from thread history.",
    )


class ContactPart(BaseModel):
    """User or assistant contact card (aligns with WhatsApp / Cloud API contact + vCard)."""

    type: Literal["contact"] = "contact"
    display_name: str = ""
    vcard: str | None = Field(
        default=None,
        description="Raw vCard 3.0 string when the channel provided one (FN/TEL/END:VCARD).",
    )
    phones: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Structured phones: items like {phone, type} per Cloud API contacts.",
    )


ContentPart = Annotated[
    TextPart | AudioPart | ImagePart | DocumentPart | VideoPart | ContactPart,
    Field(discriminator="type"),
]


# --- Wire C2S format (ref_id from client uploads) ---


class WireC2S_TextPart(BaseModel):
    type: Literal["text"] = "text"
    text: str


class WireC2S_AudioPart(BaseModel):
    type: Literal["audio"] = "audio"
    ref_id: str | None = None
    duration: float | None = None
    filename: str | None = Field(
        default=None,
        description="Original filename from POST /uploads; include for blob fallback when WS hits another replica.",
    )
    mime_type: str | None = Field(
        default=None,
        description="Optional MIME from client; used as hint when resolving from blob storage.",
    )
    url: str | None = Field(
        default=None,
        description="Optional URL from POST /uploads when the attachment was persisted.",
    )
    data_base64: str | None = Field(
        default=None,
        description="Inline audio from a channel adapter (e.g. WhatsApp). Stripped after ingest; not persisted.",
    )


class WireC2S_ImagePart(BaseModel):
    type: Literal["image"] = "image"
    ref_id: str | None = None
    filename: str | None = Field(
        default=None,
        description="Original filename from POST /uploads; include for blob fallback when WS hits another replica.",
    )
    mime_type: str | None = Field(
        default=None,
        description="Optional MIME from client; used as hint when resolving from blob storage.",
    )
    url: str | None = Field(
        default=None,
        description="Optional URL from POST /uploads when the attachment was persisted (fetchable HTTP(S)).",
    )
    data_base64: str | None = Field(
        default=None,
        description="Inline image from a channel adapter (e.g. WhatsApp). Stripped after ingest; not persisted.",
    )


class WireC2S_DocumentPart(BaseModel):
    type: Literal["document"] = "document"
    ref_id: str | None = None
    filename: str | None = Field(
        default=None,
        description="Original filename from POST /uploads; include for blob fallback when WS hits another replica.",
    )
    mime_type: str | None = Field(
        default=None,
        description="Optional MIME from client; used as hint when resolving from blob storage.",
    )
    size_bytes: int | None = None
    url: str | None = Field(
        default=None,
        description="Optional URL from POST /uploads when the attachment was persisted.",
    )
    data_base64: str | None = Field(
        default=None,
        description="Inline document from a channel adapter (e.g. WhatsApp). Stripped after ingest; not persisted.",
    )


class WireC2S_VideoPart(BaseModel):
    type: Literal["video"] = "video"
    ref_id: str | None = None
    filename: str | None = Field(
        default=None,
        description="Original filename from POST /uploads; include for blob fallback when WS hits another replica.",
    )
    mime_type: str | None = Field(
        default=None,
        description="Optional MIME from client; used as hint when resolving from blob storage.",
    )
    size_bytes: int | None = None
    duration: float | None = None
    url: str | None = Field(
        default=None,
        description="Optional URL from POST /uploads when the attachment was persisted.",
    )


class WireC2S_ContactPart(BaseModel):
    type: Literal["contact"] = "contact"
    display_name: str = ""
    vcard: str | None = None
    phones: list[dict[str, Any]] = Field(default_factory=list)


WireC2S_ContentPart = Annotated[
    WireC2S_TextPart
    | WireC2S_AudioPart
    | WireC2S_ImagePart
    | WireC2S_DocumentPart
    | WireC2S_VideoPart
    | WireC2S_ContactPart,
    Field(discriminator="type"),
]


# --- Wire S2C format (URLs/metadata for client display) ---


class WireS2C_TextPart(BaseModel):
    type: Literal["text"] = "text"
    text: str


class WireS2C_AudioPart(BaseModel):
    type: Literal["audio"] = "audio"
    url: str | None = None
    mime_type: str | None = None
    duration: float | None = None
    filename: str | None = None
    ref_id: str | None = Field(
        default=None,
        description=(
            "When the part came from the WebSocket upload path (C2S ref_id), the same id "
            "used in POST /uploads. Persisted for replay: rebuild blob keys or mint signed URLs without a separate metadata table."
        ),
    )


class WireS2C_ImagePart(BaseModel):
    type: Literal["image"] = "image"
    url: str | None = None
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None
    alt: str | None = None
    filename: str | None = None
    ref_id: str | None = Field(
        default=None,
        description=(
            "When the part came from the WebSocket upload path (C2S ref_id), the same id "
            "used in POST /uploads. Persisted for replay signing / durable object paths."
        ),
    )


class WireS2C_DocumentPart(BaseModel):
    type: Literal["document"] = "document"
    url: str | None = None
    filename: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    ref_id: str | None = Field(
        default=None,
        description=(
            "When the part came from the WebSocket upload path (C2S ref_id), the same id "
            "used in POST /uploads. Persisted for replay signing / durable object paths."
        ),
    )


class WireS2C_VideoPart(BaseModel):
    type: Literal["video"] = "video"
    url: str | None = None
    filename: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    duration: float | None = None
    ref_id: str | None = Field(
        default=None,
        description=(
            "When the part came from the WebSocket upload path (C2S ref_id), the same id "
            "used in POST /uploads. Persisted for replay signing / durable object paths."
        ),
    )


class WireS2C_ContactPart(BaseModel):
    type: Literal["contact"] = "contact"
    display_name: str = ""
    vcard: str | None = None
    phones: list[dict[str, Any]] = Field(default_factory=list)


WireS2C_ContentPart = Annotated[
    WireS2C_TextPart
    | WireS2C_AudioPart
    | WireS2C_ImagePart
    | WireS2C_DocumentPart
    | WireS2C_VideoPart
    | WireS2C_ContactPart,
    Field(discriminator="type"),
]

# --- Wire S2C form elements (content parts for form events) ---


class FormOption(BaseModel):
    value: str
    label: str


class WireS2C_FormTextElement(BaseModel):
    type: Literal["text_input"] = "text_input"
    name: str
    label: str
    order: int = 0
    required: bool = False
    disabled: bool = False
    placeholder: str | None = None
    default: str | None = None
    input_type: Literal["text", "password", "email", "number", "date"] = "text"


class WireS2C_FormTextareaElement(BaseModel):
    type: Literal["textarea_input"] = "textarea_input"
    name: str
    label: str
    order: int = 0
    required: bool = False
    disabled: bool = False
    placeholder: str | None = None
    default: str | None = None
    rows: int | None = None


class WireS2C_FormSelectElement(BaseModel):
    type: Literal["select_input"] = "select_input"
    name: str
    label: str
    options: list[FormOption]
    order: int = 0
    required: bool = False
    disabled: bool = False
    default: str | None = None
    placeholder: str | None = None


class WireS2C_FormRadioElement(BaseModel):
    type: Literal["radio_input"] = "radio_input"
    name: str
    label: str
    options: list[FormOption]
    order: int = 0
    required: bool = False
    disabled: bool = False
    default: str | None = None
    variant: Literal["native", "button"] = "native"


class WireS2C_FormCheckboxElement(BaseModel):
    type: Literal["checkbox_input"] = "checkbox_input"
    name: str
    label: str
    options: list[FormOption]
    order: int = 0
    required: bool = False
    disabled: bool = False
    default: list[str] | None = None
    variant: Literal["native", "button"] = "native"


class WireS2C_FormFileElement(BaseModel):
    type: Literal["file_input"] = "file_input"
    name: str
    label: str
    upload_url: str
    order: int = 0
    required: bool = False
    disabled: bool = False
    accept: str | None = None
    multiple: bool = False


WireS2C_FormElement = Annotated[
    WireS2C_FormTextElement
    | WireS2C_FormTextareaElement
    | WireS2C_FormSelectElement
    | WireS2C_FormRadioElement
    | WireS2C_FormCheckboxElement
    | WireS2C_FormFileElement,
    Field(discriminator="type"),
]


class WireS2C_ChartSeries(BaseModel):
    key: str
    label: str | None = None
    color: str | None = None


class WireS2C_ChartEventData(BaseModel):
    title: str = ""
    message: str = ""
    chart_type: ChartType
    size: Literal["small", "medium", "large"] = "medium"
    x_key: str
    y_keys: list[str]
    data: list[dict[str, Any]]
    series: list[WireS2C_ChartSeries] = []
    x_label: str | None = None
    y_label: str | None = None


_S2C_TYPE_MAP: dict[str, type] = {
    "text": WireS2C_TextPart,
    "audio": WireS2C_AudioPart,
    "image": WireS2C_ImagePart,
    "document": WireS2C_DocumentPart,
    "video": WireS2C_VideoPart,
    "contact": WireS2C_ContactPart,
}


def deserialize_s2c_part(data: dict) -> WireS2C_ContentPart:
    """Deserialize a dict into a typed WireS2C content part."""
    cls = _S2C_TYPE_MAP.get(data.get("type", ""))
    if cls is None:
        raise ValueError(f"Unknown content part type: {data.get('type')!r}")
    return cls(**data)


class ChatConnectors(BaseModel):
    """Which of the agent's connectors the person turned off or called for this conversation.

    Slugs of the organization's connectors (``google_agenda``, ``gmail``). The client sends the
    conversation's switches on every turn; the server keeps no state. Unknown slugs are ignored.
    """

    #: Connectors the person turned off in this conversation: their tools are left out.
    off: list[str] = []
    #: Connectors the person called with ``@`` in this message: their tools are loaded (search mode).
    use: list[str] = []


class ChatContext(BaseModel):
    """Client-supplied per-turn execution hints (``event.create`` ``chat_context``).

    Values are suggestions: handlers must validate against the agent settings schema
    (reserved field ``llm_models``) before applying. ``reasoning_effort`` is a well-known
    Responses API enum (``none`` / ``low`` / ``medium`` / ``high``); handlers should ignore
    it when the selected model does not support reasoning.
    """

    llm_model: str | None = None
    reasoning_effort: str | None = None
    #: IANA time zone of the person typing (e.g. ``America/Sao_Paulo``). Used for local
    #: dates in prompts and for scheduling; validate before use.
    timezone: str | None = None
    #: BCP 47 UI locale (e.g. ``pt-BR``) — a hint for the answer language.
    locale: str | None = None
    #: The person's connector switches for this conversation (applied by ``connectors.tools()``).
    connectors: ChatConnectors | None = None


class User(BaseModel):
    user_id: str
    user_name: str | None = None
    user_email: str | None = None
    user_mobile_number: str | None = None
    user_whatsapp_number: str | None = None
    identity_ids: list[str] = []
    system_role: str = "user"
    organization_role: str = "member"
    workspace_role: str = "member"
    #: The member's actual organization role. ``organization_role`` above is the role
    #: the platform lets the runtime act on for thread supervision (core reports a
    #: plain member when the user lacks ``thread:view_others``); creator settings use
    #: this one. ``None`` on older cores — fall back to ``organization_role``.
    organization_member_role: str | None = None
    #: Platform permissions for this connection (e.g. ``thread:view_others``).
    permissions: list[str] = []
    # How this session connected — "dashboard" (authenticated platform user),
    # "public_authenticated" (signed in via public chat link),
    # "guest" (anonymous public chat visitor). Set from the validation
    # webhook's ConnectionContext; defaults to "dashboard" for legacy paths.
    connection_type: str = "dashboard"


# --- ConnectionContext models (returned by core backend validation endpoints) ---


class ConnectionUser(BaseModel):
    id: str
    email: str = ""
    name: str = ""
    identity_ids: list[str] = []
    system_role: str = "user"
    permissions: list[str] = []


class ConnectionOrganization(BaseModel):
    id: str
    role: str = "member"
    #: Actual org role (``role`` is the thread-supervision role). Missing on older cores.
    member_role: str | None = None
    plan: str = "free"


class WorkspaceQueueMember(BaseModel):
    """Person linked to a workspace queue — roster for agent transfer."""

    user_id: str
    user_name: str | None = None
    user_email: str | None = None
    identity_ids: list[str] = []
    claims: dict[str, Any] = Field(default_factory=dict)


class WorkspaceQueueCatalog(BaseModel):
    slug: str
    name: str = ""
    members: list[WorkspaceQueueMember] = Field(default_factory=list)


class ConnectionWorkspace(BaseModel):
    id: str
    role: str = "member"
    #: Slugs only — kept as ``list[str]`` so older SDKs can still parse connect.
    queues: list[str] = Field(default_factory=list)
    #: Roster (members/claims). Ignored by SDKs that only know ``queues``.
    queue_catalog: list[WorkspaceQueueCatalog] = Field(default_factory=list)

    @field_validator("queues", mode="before")
    @classmethod
    def coerce_queue_slugs(cls, value: object) -> object:
        if not value:
            return []
        if not isinstance(value, list):
            return []
        slugs: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                slugs.append(item)
            elif isinstance(item, dict):
                slug = item.get("slug")
                if isinstance(slug, str) and slug.strip():
                    slugs.append(slug)
        return slugs

    def catalog(self) -> list[WorkspaceQueueCatalog]:
        if self.queue_catalog:
            return list(self.queue_catalog)
        return [WorkspaceQueueCatalog(slug=slug, name=slug) for slug in self.queues]


class ConnectionAgent(BaseModel):
    id: str
    owner_user_id: str | None = None
    can_configure_settings: bool = False


class ConnectionPolicies(BaseModel):
    rate_limit_msgs_per_min: int | None = None
    thread_ttl_hours: int | None = None


class ConnectionContext(BaseModel):
    valid: bool
    connection_type: str = "dashboard"
    user: ConnectionUser
    organization: ConnectionOrganization
    workspace: ConnectionWorkspace
    agent: ConnectionAgent
    policies: ConnectionPolicies = ConnectionPolicies()
    #: ``chat`` (a person opened the chat) or ``task`` (the core started a scheduled task for them).
    purpose: str | None = None


class ThreadEvent(BaseModel):
    id: str
    thread_id: str
    run_id: str | None = None
    type: EventType
    actor: Actor
    author: str | None = None
    user: User = User(user_id="")
    content: list[WireS2C_ContentPart] | None = None
    data: dict | None = None
    created_at: datetime
    streaming: bool | None = None
    finalized: bool | None = None
    client_event_id: str | None = None


ArtifactKind = Literal["audio", "image", "document"]
ArtifactDirection = Literal["in", "out"]


class ThreadArtifact(BaseModel):
    """Media attachment surfaced from thread message events (session file index)."""

    event_id: str
    direction: ArtifactDirection
    kind: ArtifactKind
    filename: str | None = None
    mime_type: str | None = None
    url: str | None = None
    ref_id: str | None = None
    created_at: datetime
    user_id: str | None = None
    user_name: str | None = None


class ThreadAccess(BaseModel):
    """Per-session capabilities for a thread (computed on list/snapshot/upsert; not persisted)."""

    read: bool = False
    write: bool = False
    manage: bool = False


class Thread(BaseModel):
    id: str
    agent_id: str
    organization_id: str = ""
    workspace_id: str = ""
    owner: User = User(user_id="")
    users: list[User] = []
    title: str | None = None
    metadata: dict[str, Any] | None = None
    queue: str | None = None
    created_at: datetime
    updated_at: datetime
    last_event_at: datetime
    #: Filled by the router for the connected user; omitted when not applicable.
    access: ThreadAccess | None = None


class Run(BaseModel):
    id: str
    thread_id: str
    agent_id: str | None = None
    status: RunStatus
    started_at: datetime
    ended_at: datetime | None = None
    error: str | None = None
