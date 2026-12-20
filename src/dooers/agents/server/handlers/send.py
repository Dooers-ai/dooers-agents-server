import uuid
from dataclasses import dataclass
from typing import Any, Literal

from ..protocol.carousel import CardVariant, CarouselCard, CarouselEventData


@dataclass
class AgentEvent:
    send_type: str
    data: dict


class _WhatsappSend:
    """``send.whatsapp.*`` — same send_types as :class:`AgentSend` plus ``data['whatsapp']``."""

    def __init__(self, base: "AgentSend") -> None:
        self._b = base

    @staticmethod
    def _tag(
        event: AgentEvent, *, to_e164: str, instance_id: str, extra: dict[str, Any] | None = None
    ) -> AgentEvent:
        w = {"to_e164": to_e164, "instance_id": instance_id}
        if extra:
            w.update(extra)
        event.data = {**event.data, "whatsapp": w}
        return event

    def text(
        self, text: str, *, to_e164: str, instance_id: str, author: str | None = None
    ) -> AgentEvent:
        return self._tag(self._b.text(text, author=author), to_e164=to_e164, instance_id=instance_id)

    def image(
        self,
        url: str,
        to_e164: str,
        instance_id: str,
        *,
        mime_type: str | None = None,
        alt: str | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return self._tag(
            self._b.image(url, mime_type=mime_type, alt=alt, author=author),
            to_e164=to_e164,
            instance_id=instance_id,
        )

    def document(
        self,
        url: str,
        filename: str,
        mime_type: str,
        to_e164: str,
        instance_id: str,
        *,
        author: str | None = None,
    ) -> AgentEvent:
        return self._tag(
            self._b.document(url, filename=filename, mime_type=mime_type, author=author),
            to_e164=to_e164,
            instance_id=instance_id,
        )

    def audio(
        self,
        url: str,
        to_e164: str,
        instance_id: str,
        *,
        mime_type: str,
        duration: float | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return self._tag(
            self._b.audio(url, mime_type=mime_type, duration=duration, author=author),
            to_e164=to_e164,
            instance_id=instance_id,
        )

    def contact(
        self,
        to_e164: str,
        instance_id: str,
        *,
        display_name: str,
        vcard: str | None = None,
        phones: list[dict] | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return self._tag(
            self._b.contact(
                display_name=display_name,
                vcard=vcard,
                phones=phones,
                author=author,
            ),
            to_e164=to_e164,
            instance_id=instance_id,
        )

    def template(
        self,
        template_name: str,
        template_language: str,
        *,
        to_e164: str,
        instance_id: str,
        template_components: list[dict[str, Any]] | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return self._tag(
            self._b.template(
                template_name,
                template_language,
                template_components=template_components,
                author=author,
            ),
            to_e164=to_e164,
            instance_id=instance_id,
        )


class AgentSend:
    def __init__(self) -> None:
        self.whatsapp = _WhatsappSend(self)

    def text(self, text: str, author: str | None = None, *, stream_id: str | None = None) -> AgentEvent:
        """Assistant message. With ``stream_id``, finalizes a stream opened by :meth:`text_delta`
        (same event id; ``text`` replaces what was streamed)."""
        data: dict[str, Any] = {"text": text, "author": author}
        if stream_id:
            data["stream_id"] = stream_id
        return AgentEvent(send_type="text", data=data)

    def text_delta(self, delta: str, *, stream_id: str, author: str | None = None) -> AgentEvent:
        """Append ``delta`` to the streaming message ``stream_id`` (opened on first use).

        Deltas are broadcast live (``event.delta``) and coalesced; nothing is persisted until
        ``send.text(..., stream_id=...)`` or the end of the run finalizes the message.
        """
        return AgentEvent(send_type="text_delta", data={"delta": delta, "stream_id": stream_id, "author": author})

    @staticmethod
    def new_stream_id() -> str:
        return f"stream_{uuid.uuid4().hex}"

    def image(
        self,
        url: str,
        mime_type: str | None = None,
        alt: str | None = None,
        author: str | None = None,
        *,
        ref_id: str | None = None,
        filename: str | None = None,
    ) -> AgentEvent:
        """``ref_id`` from :meth:`AgentServer.store_artifact` keeps the URL re-signable on replay."""
        return AgentEvent(
            send_type="image",
            data={
                "url": url,
                "mime_type": mime_type,
                "alt": alt,
                "author": author,
                "ref_id": ref_id,
                "filename": filename,
            },
        )

    def document(
        self,
        url: str,
        filename: str,
        mime_type: str,
        author: str | None = None,
        *,
        ref_id: str | None = None,
        size_bytes: int | None = None,
    ) -> AgentEvent:
        """``ref_id`` from :meth:`AgentServer.store_artifact` keeps the URL re-signable on replay."""
        return AgentEvent(
            send_type="document",
            data={
                "url": url,
                "filename": filename,
                "mime_type": mime_type,
                "author": author,
                "ref_id": ref_id,
                "size_bytes": size_bytes,
            },
        )

    def video(
        self,
        url: str,
        filename: str,
        mime_type: str,
        author: str | None = None,
        *,
        ref_id: str | None = None,
        size_bytes: int | None = None,
        duration: float | None = None,
    ) -> AgentEvent:
        """A video the chat plays inline. ``ref_id`` from :meth:`AgentServer.store_artifact` keeps the URL
        re-signable on replay. On WhatsApp it goes out as a document."""
        return AgentEvent(
            send_type="video",
            data={
                "url": url,
                "filename": filename,
                "mime_type": mime_type,
                "author": author,
                "ref_id": ref_id,
                "size_bytes": size_bytes,
                "duration": duration,
            },
        )

    def audio(
        self,
        url: str,
        mime_type: str,
        duration: float | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="audio",
            data={"url": url, "mime_type": mime_type, "duration": duration, "author": author},
        )

    def contact(
        self,
        *,
        display_name: str,
        vcard: str | None = None,
        phones: list[dict] | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="contact",
            data={
                "display_name": display_name,
                "vcard": vcard,
                "phones": phones or [],
                "author": author,
            },
        )

    def template(
        self,
        template_name: str,
        template_language: str,
        *,
        template_components: list[dict[str, Any]] | None = None,
        author: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="template",
            data={
                "template_name": template_name,
                "template_language": template_language,
                "template_components": template_components or [],
                "author": author,
            },
        )

    def reasoning(self, text: str, author: str | None = None, *, stream_id: str | None = None) -> AgentEvent:
        """Assistant reasoning / chain-of-thought shown as a collapsible block (not sent to the LLM history).

        With ``stream_id``, finalizes a stream opened by :meth:`reasoning_delta`."""
        data: dict[str, Any] = {"text": text, "author": author}
        if stream_id:
            data["stream_id"] = stream_id
        return AgentEvent(send_type="reasoning", data=data)

    def reasoning_delta(self, delta: str, *, stream_id: str, author: str | None = None) -> AgentEvent:
        """Live reasoning text (same lifecycle as :meth:`text_delta`)."""
        return AgentEvent(send_type="reasoning_delta", data={"delta": delta, "stream_id": stream_id, "author": author})

    def tool_call(
        self,
        name: str,
        args: dict,
        display_name: str | None = None,
        id: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="tool_call",
            data={
                "id": id or str(uuid.uuid4()),
                "name": name,
                "display_name": display_name,
                "args": args,
            },
        )

    def tool_result(
        self,
        name: str,
        result: dict,
        args: dict | None = None,
        display_name: str | None = None,
        id: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="tool_result",
            data={
                "id": id or str(uuid.uuid4()),
                "name": name,
                "display_name": display_name,
                "args": args,
                "result": result,
            },
        )

    def tool_transaction(
        self,
        name: str,
        args: dict,
        result: dict,
        display_name: str | None = None,
        id: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="tool_transaction",
            data={
                "id": id or str(uuid.uuid4()),
                "name": name,
                "display_name": display_name,
                "args": args,
                "result": result,
            },
        )

    def run_start(self, agent_id: str | None = None) -> AgentEvent:
        return AgentEvent(
            send_type="run_start",
            data={"agent_id": agent_id},
        )

    def run_end(
        self,
        status: Literal["succeeded", "failed"] = "succeeded",
        error: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="run_end",
            data={"status": status, "error": error},
        )

    def update_user_event(self, event_id: str, content: list[dict]) -> AgentEvent:
        return AgentEvent(
            send_type="event_update",
            data={"event_id": event_id, "content": content},
        )

    def update_thread(self, *, title: str | None = None, queue: str | None = None) -> AgentEvent:
        data: dict[str, Any] = {}
        if title is not None:
            data["title"] = title
        if queue is not None:
            data["queue"] = queue
        return AgentEvent(
            send_type="thread_update",
            data=data,
        )

    def add_participant(
        self,
        user_id: str,
        *,
        user_name: str | None = None,
        user_email: str | None = None,
        identity_ids: list[str] | None = None,
    ) -> AgentEvent:
        """Add a human participant. Runtime must already be a participant (agent_id in users)."""
        return AgentEvent(
            send_type="participant_add",
            data={
                "user": {
                    "user_id": user_id,
                    "user_name": user_name,
                    "user_email": user_email,
                    "identity_ids": identity_ids or [],
                }
            },
        )

    # --- Form elements ---

    @staticmethod
    def form_text(
        name: str,
        *,
        label: str = "",
        order: int = 0,
        required: bool = False,
        disabled: bool = False,
        placeholder: str | None = None,
        default: str | None = None,
        input_type: Literal["text", "password", "email", "number", "date"] = "text",
    ) -> dict:
        return {
            "type": "text_input",
            "name": name,
            "label": label,
            "order": order,
            "required": required,
            "disabled": disabled,
            "placeholder": placeholder,
            "default": default,
            "input_type": input_type,
        }

    @staticmethod
    def form_textarea(
        name: str,
        *,
        label: str = "",
        order: int = 0,
        required: bool = False,
        disabled: bool = False,
        placeholder: str | None = None,
        default: str | None = None,
        rows: int | None = None,
    ) -> dict:
        return {
            "type": "textarea_input",
            "name": name,
            "label": label,
            "order": order,
            "required": required,
            "disabled": disabled,
            "placeholder": placeholder,
            "default": default,
            "rows": rows,
        }

    @staticmethod
    def form_select(
        name: str,
        *,
        label: str = "",
        options: list[dict] | None = None,
        order: int = 0,
        required: bool = False,
        disabled: bool = False,
        default: str | None = None,
        placeholder: str | None = None,
    ) -> dict:
        return {
            "type": "select_input",
            "name": name,
            "label": label,
            "options": options or [],
            "order": order,
            "required": required,
            "disabled": disabled,
            "default": default,
            "placeholder": placeholder,
        }

    @staticmethod
    def form_radio(
        name: str,
        *,
        label: str = "",
        options: list[dict] | None = None,
        order: int = 0,
        required: bool = False,
        disabled: bool = False,
        default: str | None = None,
        variant: Literal["native", "button"] = "native",
    ) -> dict:
        return {
            "type": "radio_input",
            "name": name,
            "label": label,
            "options": options or [],
            "order": order,
            "required": required,
            "disabled": disabled,
            "default": default,
            "variant": variant,
        }

    @staticmethod
    def form_checkbox(
        name: str,
        *,
        label: str = "",
        options: list[dict] | None = None,
        order: int = 0,
        required: bool = False,
        disabled: bool = False,
        default: list[str] | None = None,
        variant: Literal["native", "button"] = "native",
    ) -> dict:
        return {
            "type": "checkbox_input",
            "name": name,
            "label": label,
            "options": options or [],
            "order": order,
            "required": required,
            "disabled": disabled,
            "default": default,
            "variant": variant,
        }

    @staticmethod
    def form_file(
        name: str,
        *,
        label: str = "",
        upload_url: str = "",
        order: int = 0,
        required: bool = False,
        disabled: bool = False,
        accept: str | None = None,
        multiple: bool = False,
    ) -> dict:
        return {
            "type": "file_input",
            "name": name,
            "label": label,
            "upload_url": upload_url,
            "order": order,
            "required": required,
            "disabled": disabled,
            "accept": accept,
            "multiple": multiple,
        }

    def form(
        self,
        message: str,
        elements: list[dict],
        submit_label: str = "Send",
        cancel_label: str = "Cancel",
        size: Literal["small", "medium", "large"] = "medium",
    ) -> AgentEvent:
        return AgentEvent(
            send_type="form",
            data={
                "message": message,
                "elements": elements,
                "submit_label": submit_label,
                "cancel_label": cancel_label,
                "size": size,
            },
        )

    @staticmethod
    def card(
        title: str, *, variant: CardVariant | None = None, image_url: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Use a product layout by default for priced items, generic otherwise."""
        if variant is None:
            variant = "product" if fields.get("price") is not None else "generic"
        return CarouselCard(title=title, variant=variant, image_url=image_url, **fields).model_dump(
            exclude_none=True
        )

    def carousel(self, *, items: list[dict[str, Any]], message: str = "") -> AgentEvent:
        """Send one to twenty ordered cards in a single durable chat event."""
        payload = CarouselEventData.model_validate({"items": items, "message": message})
        return AgentEvent(send_type="carousel", data=payload.model_dump(exclude_none=True))

    @staticmethod
    def chart_series(
        key: str,
        *,
        label: str | None = None,
        color: str | None = None,
    ) -> dict:
        return {
            "key": key,
            "label": label,
            "color": color,
        }

    def chart(
        self,
        *,
        chart_type: Literal[
            "bar", "bar_horizontal", "stacked_bar", "line", "area", "pie", "donut", "scatter"
        ],
        data: list[dict],
        x_key: str,
        y_keys: list[str],
        title: str = "",
        message: str = "",
        size: Literal["small", "medium", "large"] = "medium",
        series: list[dict] | None = None,
        x_label: str | None = None,
        y_label: str | None = None,
    ) -> AgentEvent:
        return AgentEvent(
            send_type="chart",
            data={
                "title": title,
                "message": message,
                "chart_type": chart_type,
                "size": size,
                "x_key": x_key,
                "y_keys": y_keys,
                "data": data,
                "series": series or [],
                "x_label": x_label,
                "y_label": y_label,
            },
        )
