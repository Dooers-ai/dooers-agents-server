"""``ToolSet`` and the public connector API: ``tools()``, ``call()`` and ``list_connectors()`` (exported as ``list``).

Agent, workspace, thread, channel and presence come from the active handler turn. The person (``on_behalf_of``) is
only ever the one the dev passes. ``ToolSet.run`` and the framework adapters never raise for connector, network or
permission errors: the LLM gets ``status`` and ``message``. ``call()`` raises the typed errors instead.

Search mode (``tools(search=...)``, automatic above ``SEARCH_THRESHOLD`` tools): the model does not get every tool.
It gets ``search_tools`` (ranked by the platform, by keyword and meaning) and ``load_tools``; a loaded tool joins
``specs`` and stays loaded for the rest of the thread. Pinned tools and the ones this agent used most in the last
30 days start loaded. Call ``openai()`` (or the provider's method) on every model call: the list changes.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from dooers.tools.connectors.errors import (
    ApprovalDeclined,
    ConnectionRequired,
    ConnectorError,
    InteractionTimeout,
    InvalidArguments,
    PermissionDenied,
)
from dooers.tools.connectors.executor import _emit, _send, execute
from dooers.tools.connectors.formats import (
    ParsedCall,
    ToolSpec,
    parse_call,
    result_message,
    to_anthropic,
    to_gemini,
    to_openai,
    to_openai_responses,
)
from dooers.tools.connectors.runtime import current_turn
from dooers.tools.connectors.transport import ConnectorTransport

_LIST_PATH = "/v1/tools/list"
_SEARCH_PATH = "/v1/tools/search"

#: ``search=None``: search mode turns on when the agent has more tools than this.
SEARCH_THRESHOLD = 30
#: Tools loaded at most at once (pinned ones do not count); the least recently loaded leaves first.
MAX_LOADED = 30
#: The most used tools (last 30 days) that start loaded.
PRELOAD_MOST_USED = 8
#: Results ``search_tools`` returns when the model does not ask for a number.
SEARCH_RESULTS = 8
logger = logging.getLogger(__name__)
SEARCH_TOOL = "search_tools"
#: What the chat card of a search says.
SEARCH_TITLE = "Buscar ferramentas"
LOAD_TOOL = "load_tools"
CALL_TOOL = "call_tool"
_META = (SEARCH_TOOL, LOAD_TOOL, CALL_TOOL)
#: What this SDK tells the service it can do when the agent gives it ``files``: swap a file id for a link.
FILE_ARGS = "file_args"

#: ``files=`` of ``tools()``: the id (or name) the model wrote for a file of the conversation -> a temporary
#: HTTPS link the connector service can download, or ``None`` when there is no such file.
FileResolver = Callable[[str], Awaitable[str | None]]
#: Threads whose loaded tools this process remembers between turns.
_THREADS_REMEMBERED = 2000
_loaded_by_thread: OrderedDict[tuple[str, str], list[str]] = OrderedDict()
_DESCRIPTION_CHARS = 200
_CATALOG_CHARS = 1500

_ERRORS: dict[str, type[ConnectorError]] = {
    "declined": ApprovalDeclined,
    "interaction_timeout": InteractionTimeout,
    "denied": PermissionDenied,
    "invalid_arguments": InvalidArguments,
}


def _timeouts(interaction_timeout: float | None) -> dict[str, float]:
    """One number overrides both deadlines (connect and approval); ``None`` keeps the executor's defaults."""
    if interaction_timeout is None:
        return {}
    return {"connect": float(interaction_timeout), "approval": float(interaction_timeout)}


def _for_llm(out: dict[str, Any]) -> dict[str, Any]:
    """The service body as the LLM sees it: no ``interaction`` (already handled here) and no null fields."""
    return {key: value for key, value in out.items() if key != "interaction" and value is not None}


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


class ToolSet:
    """The connector tools of this turn, in each provider's format, executed by Dooers.

    ``all_specs`` are the ``/v1/tools/list`` items (bound arguments already removed from ``input_schema``).
    ``specs`` is what the model sees now: every tool, or in search mode the search tools plus the loaded ones.
    """

    def __init__(
        self,
        specs: list[ToolSpec],
        *,
        on_behalf_of: str | None = None,
        interaction_timeout: dict[str, float] | None = None,
        bound: dict[str, dict[str, Any]] | None = None,
        search: bool = False,
        pinned: list[str] | None = None,
        loaded: list[str] | None = None,
        only: list[str] | None = None,
        read_only: bool = False,
        thread_key: tuple[str, str] | None = None,
        files: FileResolver | None = None,
    ) -> None:
        self._all = specs
        self._files = files
        self._by_name = {spec["name"]: spec for spec in specs}
        self._on_behalf_of = on_behalf_of
        self._interaction_timeout = dict(interaction_timeout or {})
        self._bound = {name: dict(values) for name, values in (bound or {}).items()}
        self.searching = bool(search) and bool(specs)
        self._only = only
        self._read_only = read_only
        self._thread_key = thread_key
        self._pinned = [name for name in _expand(pinned or [], specs) if name in self._by_name]
        self._loaded: list[str] = []
        #: Set once ``langchain()`` / ``openai_agents()`` built fixed tools: no loading, schemas in search results.
        self._static = False
        if self.searching:
            self.load(loaded or [], remember=False)

    @property
    def all_specs(self) -> list[ToolSpec]:
        return self._all

    @property
    def specs(self) -> list[ToolSpec]:
        if not self.searching:
            return self._all
        return [*self._meta_specs(), *(self._by_name[name] for name in self.visible_tools)]

    @property
    def names(self) -> list[str]:
        """Every name ``run`` accepts: all the tools (loaded or not) and, in search mode, the search tools."""
        return [*(_META[:2] if self.searching else ()), *self._by_name]

    @property
    def visible_tools(self) -> list[str]:
        """The connector tools the model sees now (pinned first, then loaded)."""
        if not self.searching:
            return list(self._by_name)
        return [*self._pinned, *(name for name in self._loaded if name not in self._pinned)]

    @property
    def loaded(self) -> list[str]:
        return list(self._loaded)

    def load(self, names: list[str], *, remember: bool = True) -> tuple[list[str], list[str]]:
        """Load tools (by name, or every tool of a connector by its slug). Returns ``(loaded, not_found)``."""
        found, missing = [], []
        for name in names:
            matches = _expand([name], self._all)
            if not matches:
                missing.append(name)
            for match in matches:
                if match in self._loaded:
                    self._loaded.remove(match)
                self._loaded.append(match)
                found.append(match)
        while len([n for n in self._loaded if n not in self._pinned]) > MAX_LOADED:
            oldest = next(n for n in self._loaded if n not in self._pinned)
            self._loaded.remove(oldest)
        if remember and self._thread_key is not None:
            _remember(self._thread_key, self._loaded)
        return found, missing

    async def search(self, query: str, limit: int = SEARCH_RESULTS) -> list[ToolSpec]:
        """The tools of this set that best answer ``query``, best first (with ``score``). Raises ``ConnectorError``."""
        body = await self._search_body(query, limit)
        return [{**self._by_name[item["name"]], "score": item.get("score")} for item in _tool_items(body) if item["name"] in self._by_name]

    async def _search_body(self, query: str, limit: int) -> dict[str, Any]:
        return await ConnectorTransport().post(
            _SEARCH_PATH,
            {
                "query": query,
                "limit": limit,
                "only": self._only,
                "read_only": self._read_only,
                **_capabilities(self._files),
            },
            on_behalf_of=self._on_behalf_of,
        )

    def bind(self, name: str, **values: Any) -> ToolSet:
        """A new ``ToolSet`` where ``name`` always gets ``values`` and the LLM no longer sees those arguments.

        ``values`` go to the service as JSON, so they must be JSON-serializable (``str``, numbers, lists, dicts):
        a ``datetime`` or an object makes every call return ``invalid_arguments``. A ``name`` not in this set
        (for example, unavailable in this channel) changes nothing.
        """
        specs = copy.deepcopy(self._all)
        for spec in specs:
            schema = spec.get("input_schema")
            if spec["name"] != name or not isinstance(schema, dict):
                continue
            properties = schema.get("properties")
            if isinstance(properties, dict):
                for key in values:
                    properties.pop(key, None)
            required = schema.get("required")
            if isinstance(required, list):
                schema["required"] = [key for key in required if key not in values]
        bound = {**self._bound, name: {**self._bound.get(name, {}), **values}}
        return ToolSet(
            specs,
            on_behalf_of=self._on_behalf_of,
            interaction_timeout=self._interaction_timeout,
            bound=bound,
            search=self.searching,
            pinned=self._pinned,
            loaded=self._loaded,
            only=self._only,
            read_only=self._read_only,
            thread_key=self._thread_key,
            files=self._files,
        )

    def openai(self) -> list[dict[str, Any]]:
        return [to_openai(spec) for spec in self.specs]

    def openai_responses(self) -> list[dict[str, Any]]:
        return [to_openai_responses(spec) for spec in self.specs]

    def anthropic(self) -> list[dict[str, Any]]:
        return [to_anthropic(spec) for spec in self.specs]

    def gemini(self) -> list[dict[str, Any]]:
        return [to_gemini(spec) for spec in self.specs]

    def _static_specs(self) -> list[ToolSpec]:
        """For frameworks that fix the tools when the agent is built (LangChain, OpenAI Agents): no ``load_tools``;
        ``search_tools`` returns each tool's schema and ``call_tool`` runs any of them."""
        if not self.searching:
            return self._all
        self._static = True  # search results must carry schemas: these frameworks cannot load tools later
        meta = self._meta_specs(static=True)
        return [*meta, *(self._by_name[name] for name in self.visible_tools)]

    def langchain(self) -> list[Any]:
        """``StructuredTool``s that run themselves; each returns the JSON the LLM reads."""
        try:
            from langchain_core.tools import StructuredTool
        except ImportError as exc:
            raise ImportError("ToolSet.langchain() precisa do LangChain: pip install langchain-core") from exc
        return [
            StructuredTool(
                name=spec["name"],
                description=spec.get("description", ""),
                args_schema=spec["input_schema"],
                coroutine=self._langchain_coroutine(spec["name"]),
            )
            for spec in self._static_specs()
        ]

    def openai_agents(self) -> list[Any]:
        """``FunctionTool``s for the OpenAI Agents SDK that run themselves; each returns the JSON the LLM reads."""
        try:
            from agents import FunctionTool
        except ImportError as exc:
            raise ImportError("ToolSet.openai_agents() precisa do OpenAI Agents SDK: pip install openai-agents") from exc
        return [
            FunctionTool(
                name=spec["name"],
                description=spec.get("description", ""),
                params_json_schema=spec["input_schema"],
                on_invoke_tool=self._agents_invoker(spec["name"]),
                strict_json_schema=False,
            )
            for spec in self._static_specs()
        ]

    def _meta_specs(self, *, static: bool = False) -> list[ToolSpec]:
        catalog = _catalog(self._all)
        search: ToolSpec = {
            "name": SEARCH_TOOL,
            "title": "Buscar ferramentas",
            "description": (
                "Find the connector tools for a task. Only some of the connected services' tools are loaded; "
                + (
                    "search, then run the one you need with call_tool. "
                    if static
                    else "search, then load the ones you need with load_tools. "
                )
                + "Describe the action in a few words (e.g. 'list store orders by date'). "
                + f"Connected services: {catalog}"
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What you need to do, in a few words."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "How many tools to return (default 8)."},
                },
                "required": ["query"],
            },
        }
        if static:
            call: ToolSpec = {
                "name": CALL_TOOL,
                "title": "Usar ferramenta",
                "description": "Run a connector tool found with search_tools, with arguments that follow its input_schema.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "The tool name, as search_tools returned it."},
                        "arguments": {"type": "object", "description": "The tool's arguments."},
                    },
                    "required": ["name"],
                },
            }
            return [search, call]
        load: ToolSpec = {
            "name": LOAD_TOOL,
            "title": "Carregar ferramentas",
            "description": (
                "Load connector tools found with search_tools so you can call them; they stay available for the rest "
                "of the conversation. Pass the tool names (or a service name to load all of its tools)."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"names": {"type": "array", "items": {"type": "string"}, "maxItems": 10}},
                "required": ["names"],
            },
        }
        return [search, load]

    async def run(self, call: Any) -> dict[str, Any] | Any:
        """Execute a provider tool call and return the result message in that provider's format.

        Raises ``ValueError`` only when ``call`` has no known provider shape (a bug in the caller's code).
        """
        parsed = parse_call(call)
        return result_message(parsed, await self._run_parsed(parsed))

    async def _run_parsed(self, parsed: ParsedCall) -> dict[str, Any]:
        if parsed.arguments is None:
            return {"status": "invalid_arguments", "message": parsed.raw_arguments_error or "Argumentos inválidos."}
        if self.searching and parsed.name in _META:
            return await self._run_meta(parsed)
        if parsed.name not in self._by_name:  # never send the service a tool this set does not offer (only / read_only)
            hint = " Use search_tools para achar a tool certa." if self.searching else " Use só as tools oferecidas."
            return {"status": "denied", "message": f"A tool {parsed.name!r} não está disponível.{hint}"}
        if self.searching and parsed.name not in self.visible_tools:
            self.load([parsed.name])  # called straight from the search results: keep it for the next calls
        arguments, problem = await self._with_file_links(parsed.name, parsed.arguments)
        if problem:
            return {"status": "invalid_arguments", "message": problem}
        out = await execute(
            parsed.name,
            arguments,
            call_id=parsed.call_id,
            bound=self._bound.get(parsed.name, {}),
            on_behalf_of=self._on_behalf_of,
            interaction_timeout=self._interaction_timeout,
            emit_tool_events=True,
            display_name=self._title(parsed.name),
        )
        return _for_llm(out)

    async def export(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        format: str = "csv",
        columns: list[str] | None = None,
        max_rows: int | None = None,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Every page of the read tool ``name`` in one file, fetched by the service without the 32 KB cut.

        Returns the service body; on ``status == "ok"``, ``content["export"]`` carries ``data`` (CSV or JSON
        text), ``rows``, ``columns``, ``pages``, ``complete`` and ``stopped_reason``. Approval and connect
        cards work as in a normal call. Only tools of this set, and only read tools (the service refuses others).
        """
        if name not in self._by_name:
            return {"status": "denied", "message": f"A tool {name!r} não está disponível."}
        spec: dict[str, Any] = {"format": format}
        if columns:
            spec["columns"] = list(columns)
        if max_rows:
            spec["max_rows"] = int(max_rows)
        out = await execute(
            name,
            dict(arguments or {}),
            call_id=call_id or "",
            bound=self._bound.get(name, {}),
            on_behalf_of=self._on_behalf_of,
            interaction_timeout=self._interaction_timeout,
            emit_tool_events=False,
            display_name=self._title(name),
            export=spec,
        )
        return {key: value for key, value in out.items() if key != "interaction"}

    def tool_spec(self, name: str) -> ToolSpec | None:
        """The ``/v1/tools/list`` item of ``name`` (also for tools not loaded yet in search mode)."""
        return self._by_name.get(name)

    async def _with_file_links(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """The file arguments of ``name`` (``file_args`` of its spec, one file or a list) as the links ``files`` gives."""
        file_args = self._by_name[name].get("file_args") or []
        if not file_args or self._files is None:
            return arguments, None
        out = dict(arguments)
        for key in file_args:
            value = out.get(key)
            refs = value if isinstance(value, list) else [value]
            links = []
            for ref in refs:
                if not isinstance(ref, str) or not ref.strip():
                    continue
                try:
                    link = await self._files(ref.strip())
                except Exception:  # noqa: BLE001 — the agent's resolver must not break the turn
                    logger.warning("connectors: could not resolve the file %r", ref, exc_info=True)
                    link = None
                if not link:
                    return arguments, f"O arquivo {ref!r} não está nesta conversa. Use o id de um arquivo da conversa."
                links.append(link)
            if isinstance(value, list):
                out[key] = links
            elif links:
                out[key] = links[0]
        return out, None

    async def _run_meta(self, parsed: ParsedCall) -> dict[str, Any]:
        args = parsed.arguments or {}
        if parsed.name == LOAD_TOOL:
            names = args.get("names")
            if isinstance(names, str):
                names = [names]
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                return {"status": "invalid_arguments", "message": "names precisa ser uma lista de nomes de tools."}
            found, missing = self.load(names[:10])
            message = "Carregadas: já podem ser chamadas." if found else "Nenhuma tool com esses nomes; use search_tools."
            content: dict[str, Any] = {"loaded": found}
            if missing:
                content["not_found"] = missing
            return {"status": "ok", "content": content, "message": message}
        if parsed.name == CALL_TOOL:
            name, arguments = args.get("name"), args.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict) or name in _META:
                return {"status": "invalid_arguments", "message": "Passe name (uma tool de search_tools) e arguments (objeto)."}
            return await self._run_parsed(ParsedCall("generic", parsed.call_id, name, arguments))
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return {"status": "invalid_arguments", "message": "query precisa descrever a ação em poucas palavras."}
        limit = args.get("limit")
        limit = min(max(limit, 1), 20) if isinstance(limit, int) and not isinstance(limit, bool) else SEARCH_RESULTS
        query = query.strip()[:1000]
        # The person sees that the agent looked for tools (and for what), like any other tool call.
        call_id = parsed.call_id or f"call_{uuid.uuid4().hex}"
        await _emit_quietly(_send.tool_call(name=SEARCH_TOOL, args={"query": query}, display_name=SEARCH_TITLE, id=call_id))
        out = await self._search_for_model(query, limit)
        content = out.get("content") or {}
        shown = {"status": out["status"], "content": {"tools": [t["name"] for t in content.get("tools", [])]}, "truncated": False}
        await _emit_quietly(_send.tool_result(name=SEARCH_TOOL, result=shown, args={"query": query}, display_name=SEARCH_TITLE, id=call_id))
        return out

    async def _search_for_model(self, query: str, limit: int) -> dict[str, Any]:
        try:
            body = await self._search_body(query, limit)
        except ConnectorError as exc:
            return {"status": exc.status, "message": exc.message}
        visible = set(self.visible_tools)
        found = [self._by_name[item["name"]] for item in _tool_items(body) if item["name"] in self._by_name]
        tools = [_search_hit(spec, visible, with_schema=not self._can_load()) for spec in found]
        suggestions = _suggestions(body)
        content: dict[str, Any] = {"tools": tools}
        if suggestions:
            content["not_available_yet"] = suggestions
        if tools:
            message = "Carregue com load_tools as que for usar." if self._can_load() else "Use call_tool com o nome e os argumentos."
        elif suggestions:
            message = (
                "Nenhuma tool liberada para isso agora. Os serviços em not_available_yet existem na plataforma: "
                "diga à pessoa que um admin da organização pode adicioná-los (not_connected) ou liberá-los para "
                "este agente (not_enabled) na tela de conectores (url), em vez de dizer que não existem."
            )
        else:
            message = "Nenhuma tool encontrada; tente outras palavras."
        return {"status": "ok", "content": content, "message": message}

    def _can_load(self) -> bool:
        return not self._static

    def _title(self, name: str) -> str | None:
        """The catalog title (``Criar evento``) the chat shows on ``tool.call`` and ``tool.result``."""
        return next((spec.get("title") for spec in self.specs if spec["name"] == name), None)

    def _langchain_coroutine(self, name: str) -> Callable[..., Coroutine[Any, Any, str]]:
        async def invoke(**arguments: Any) -> str:
            return _dumps(await self._run_parsed(ParsedCall("generic", "", name, arguments)))

        return invoke

    def _agents_invoker(self, name: str) -> Callable[[Any, str], Coroutine[Any, Any, str]]:
        async def invoke(ctx: Any, arguments: str) -> str:
            call = {"id": getattr(ctx, "tool_call_id", "") or "", "type": "function", "function": {"name": name, "arguments": arguments}}
            return _dumps(await self._run_parsed(parse_call(call)))

        return invoke


def _expand(names: list[str], specs: list[ToolSpec]) -> list[str]:
    """Tool names as given; a connector slug stands for all of its tools."""
    out: list[str] = []
    for name in names:
        exact = [spec["name"] for spec in specs if spec["name"] == name]
        matches = exact or [spec["name"] for spec in specs if (spec.get("connector") or {}).get("slug") == name]
        out.extend(match for match in matches if match not in out)
    return out


def _catalog(specs: list[ToolSpec]) -> str:
    """``Agenda Recepção (agenda, 9 tools); VTEX Loja (vtex_loja, 7 tools)`` for the search tool's description."""
    groups: dict[str, list[Any]] = {}
    for spec in specs:
        connector = spec.get("connector") or {}
        slug = connector.get("slug") or spec["name"].partition("__")[0]
        entry = groups.setdefault(slug, [connector.get("name") or slug, 0])
        entry[1] += 1
    text = "; ".join(f"{name} ({slug}, {count} tools)" for slug, (name, count) in groups.items())
    return text if len(text) <= _CATALOG_CHARS else text[: _CATALOG_CHARS - 1] + "…"


def _search_hit(spec: ToolSpec, visible: set[str], *, with_schema: bool) -> dict[str, Any]:
    description = spec.get("description") or ""
    hit: dict[str, Any] = {
        "name": spec["name"],
        "title": spec.get("title"),
        "description": description if len(description) <= _DESCRIPTION_CHARS else description[: _DESCRIPTION_CHARS - 1] + "…",
        "loaded": spec["name"] in visible,
    }
    if spec.get("state") == "needs_approval":
        hit["needs_approval"] = True
    if spec.get("status") == "connection_required":
        hit["connection_required"] = True
    if with_schema:
        hit["input_schema"] = spec.get("input_schema")
    return hit


def _suggestions(body: Any) -> list[dict[str, Any]]:
    """Connectors of the organization that answer the search but this agent cannot use yet (and where to fix it)."""
    items = body.get("suggestions") if isinstance(body, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get("status") in ("not_enabled", "not_connected") and item.get("name"):
            out.append({key: item[key] for key in ("name", "type", "status", "url", "description") if item.get(key)})
    return out


async def _emit_quietly(event: Any) -> None:
    """A card for the chat; never let the emitter break the search the model asked for."""
    try:
        await _emit(event)
    except Exception:  # noqa: BLE001
        logger.warning("connectors: could not emit the tool search card", exc_info=True)


def _remember(key: tuple[str, str], names: list[str]) -> None:
    _loaded_by_thread[key] = list(names)
    _loaded_by_thread.move_to_end(key)
    while len(_loaded_by_thread) > _THREADS_REMEMBERED:
        _loaded_by_thread.popitem(last=False)


def _thread_key() -> tuple[str, str] | None:
    turn = current_turn()
    return (turn.agent_id, turn.thread_id) if turn is not None and turn.thread_id else None


def reset_search_state() -> None:
    """Forget the tools loaded per thread. For tests."""
    _loaded_by_thread.clear()


def _tool_items(body: Any) -> list[dict[str, Any]]:
    items = body.get("tools") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise ConnectorError("Resposta inválida do serviço de conectores", status="provider_error")
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("name"), str)]


async def tools(
    *,
    only: list[str] | None = None,
    read_only: bool = False,
    on_behalf_of: str | None = None,
    interaction_timeout: float | None = None,
    search: bool | None = None,
    pinned: list[str] | None = None,
    files: FileResolver | None = None,
) -> ToolSet:
    """The connector tools this agent may use in this turn. Raises ``ConnectorError`` if the list cannot be fetched.

    ``search``: ``None`` turns search mode on above ``SEARCH_THRESHOLD`` tools; ``True`` / ``False`` force it.
    ``pinned``: tool names (or connector slugs) the model always sees in search mode.
    ``files``: how this agent turns a file of the conversation (the id or name the model writes) into a temporary
    HTTPS link. With it, tools that take a file (``file_args``, e.g. saving a file to OneDrive) are offered too;
    without it they are left out.
    """
    body = await ConnectorTransport().post(
        _LIST_PATH,
        {"only": only, "read_only": read_only, "include_unavailable": False, **_capabilities(files)},
        on_behalf_of=on_behalf_of,
    )
    off, use = _turn_switches()
    specs = [item for item in _tool_items(body) if item.get("status") != "unavailable" and _connector_slug(item) not in off]
    searching = len(specs) > SEARCH_THRESHOLD if search is None else search
    key = _thread_key()
    loaded: list[str] = []
    if searching:
        most_used = sorted(
            (spec for spec in specs if isinstance(spec.get("recent_uses"), int) and spec["recent_uses"] > 0),
            key=lambda spec: -spec["recent_uses"],
        )
        loaded = [spec["name"] for spec in most_used[:PRELOAD_MOST_USED]]
        # What this thread loaded in earlier turns comes last: it is the most recent.
        loaded += _loaded_by_thread.get(key, []) if key else []
    return ToolSet(
        specs,
        on_behalf_of=on_behalf_of,
        interaction_timeout=_timeouts(interaction_timeout),
        search=searching,
        # Connectors called with @ in this message: the model sees their tools right away.
        pinned=[*(pinned or []), *(slug for slug in use if slug not in (pinned or []))],
        loaded=loaded,
        only=only,
        read_only=read_only,
        thread_key=key,
        files=files,
    )


def _capabilities(files: FileResolver | None) -> dict[str, Any]:
    """``capabilities`` for the service: older services ignore the field, so it goes only when it says something."""
    return {"capabilities": [FILE_ARGS]} if files is not None else {}


def _connector_slug(spec: dict[str, Any]) -> str:
    return (spec.get("connector") or {}).get("slug") or str(spec.get("name", "")).partition("__")[0]


def _turn_switches() -> tuple[frozenset[str], tuple[str, ...]]:
    """The person's connector switches for this conversation: slugs turned off, slugs called with @."""
    turn = current_turn()
    if turn is None:
        return frozenset(), ()
    off = frozenset(turn.connectors_off)
    return off, tuple(slug for slug in turn.connectors_use if slug not in off)


async def search(
    query: str,
    *,
    limit: int = SEARCH_RESULTS,
    only: list[str] | None = None,
    read_only: bool = False,
    on_behalf_of: str | None = None,
) -> list[dict[str, Any]]:
    """The connector tools this agent may use that best answer ``query``, best first, each with ``score``."""
    body = await ConnectorTransport().post(
        _SEARCH_PATH,
        {"query": query, "limit": limit, "only": only, "read_only": read_only},
        on_behalf_of=on_behalf_of,
    )
    off, _ = _turn_switches()
    return [item for item in _tool_items(body) if _connector_slug(item) not in off]


async def call(
    connector: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    on_behalf_of: str | None = None,
    interaction_timeout: float | None = None,
) -> dict[str, Any]:
    """Run one connector tool without an LLM. Returns the ``/v1/tools/execute`` body; any status but ``ok`` raises."""
    out = await execute(
        f"{connector}__{tool}",
        dict(arguments),
        call_id="",
        bound={},
        on_behalf_of=on_behalf_of,
        interaction_timeout=_timeouts(interaction_timeout),
        emit_tool_events=False,
    )
    status = out.get("status")
    if status == "ok":
        return out
    message = out.get("message") or f"O conector respondeu {status}."
    if status == "connection_required":
        raise ConnectionRequired(message, connect_url=out.get("connect_url"))
    error = _ERRORS.get(status)
    raise error(message) if error else ConnectorError(message, status=status or "error")


async def list_connectors(*, on_behalf_of: str | None = None, unattended: bool = False) -> list[dict[str, Any]]:
    """The agent's connectors in this turn, each with the tools it may use and why the others are missing.

    Shape: ``[{"slug", "name", "type", "tools": [tool], "unavailable": [{"tool", "reason"}]}]``.

    ``unattended=True``: what the agent could use with nobody in the chat (a scheduled task, a
    webhook), acting for ``on_behalf_of`` — as the platform will answer then, even if the person is
    here now. A tool missing for ``person_required`` or ``needs_approval_without_presence`` needs
    the person to let this agent use it when they are not in the chat (their connections page).
    """
    body = await ConnectorTransport().post(
        _LIST_PATH,
        {"only": None, "read_only": False, "include_unavailable": True},
        on_behalf_of=on_behalf_of,
        presence=not unattended,
    )
    groups: dict[str, dict[str, Any]] = {}
    for item in _tool_items(body):
        prefix, _, suffix = item["name"].partition("__")  # the LLM name is "{slug}__{tool}"
        connector = item.get("connector") if isinstance(item.get("connector"), dict) else {}
        slug = connector.get("slug") or prefix
        tool = item.get("tool") or suffix
        entry = groups.setdefault(slug, {"slug": slug, "name": None, "type": None, "tools": [], "unavailable": []})
        entry["name"] = entry["name"] or connector.get("name")
        entry["type"] = entry["type"] or connector.get("type")
        if item.get("status") == "unavailable":
            entry["unavailable"].append({"tool": tool, "reason": item.get("reason")})
        else:
            entry["tools"].append(tool)
    for entry in groups.values():
        entry["name"] = entry["name"] or entry["slug"]
    return [*groups.values()]
