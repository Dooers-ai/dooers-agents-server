# Conectores

Guia para **criadores de agentes** que usam os conectores da organização (Google Agenda, Outlook, SharePoint, GitHub, VTEX, Kommo, os apps da organização…) no handler.

A Dooers guarda as credenciais, aplica as permissões do Studio e executa as tools. O seu código recebe as tools no formato do framework e repassa a ela as chamadas do LLM. Nenhuma chave de provedor passa pelo agente.

## Pré-requisitos

- O conector está ativo na organização e liberado para o agente, com cada tool em "Sempre permitir", "Pedir aprovação" ou bloqueada.
- `DOOERS_CONNECTOR_SERVICE_URL` está definida. O Dooers Host já injeta essa variável; fora dele, quem roda o agente a define.
- A autenticação usa a chave de runtime do agente, como em `dooers.tools.rag`. Não há token para configurar.
- As chamadas acontecem **dentro do handler**. Fora de um turno, `tools()`, `call()` e `list()` levantam `ConnectorError("connectors precisa de um turno ativo do handler")`.

## Exemplo mínimo: OpenAI Chat Completions

```python
from openai import AsyncOpenAI
from dooers.tools import connectors
from dooers.tools.connectors import ConnectorError, ToolSet

openai = AsyncOpenAI()


async def agent_handler(incoming, send, memory, analytics, settings):
    yield send.run_start()  # antes dos conectores: veja "Conectar e aprovar no chat"
    try:
        tools = await connectors.tools()
    except ConnectorError:  # serviço fora do ar ou não configurado: o agente segue sem conectores
        tools = ToolSet([])
    messages = [
        {"role": "system", "content": "Você agenda consultas da clínica."},
        *await memory.get_history(limit=20, format="openai"),
    ]
    while True:
        # A cada volta: com muitas tools, a lista muda quando o modelo carrega uma (veja "Muitas tools").
        extra = {"tools": tools.openai()} if tools.names else {}
        completion = await openai.chat.completions.create(model="gpt-4.1", messages=messages, **extra)
        message = completion.choices[0].message
        if not message.tool_calls:
            break
        messages.append(message.model_dump(exclude_none=True))
        for call in message.tool_calls:
            messages.append(await tools.run(call))

    yield send.text(message.content or "")
    yield send.run_end()
```

- `tools.run(call)` executa a chamada e devolve a mensagem `{"role": "tool", ...}` pronta para a próxima volta.
- `run` **nunca levanta** por erro de conector, rede ou permissão. O LLM recebe `status` e `message` e explica à pessoa. Só levanta `ValueError` quando `call` não tem o formato de nenhum provedor, o que é erro no seu código.
- `connectors.tools()` levanta `ConnectorError` quando não consegue buscar a lista. Sem o `except`, o turno falha inteiro; com `ToolSet([])`, o agente responde sem tools.
- Passe `tools` só quando `tools.names` não estiver vazio. A OpenAI recusa `tools=[]`.
- O chat mostra cada chamada como `tool.call` e `tool.result`.
- Se você mistura tools suas com as do conector, só passe a `run` as chamadas com `call.function.name in tools.names`. Um nome fora do conjunto volta como `denied`, sem chegar ao serviço.

## OpenAI Agents

```python
from agents import Agent, Runner

tools = await connectors.tools()
agent = Agent(name="Recepção", instructions="Você agenda consultas da clínica.", tools=tools.openai_agents())
result = await Runner.run(agent, input=incoming.message)
yield send.text(result.final_output)
```

Precisa de `pip install openai-agents`. Cada `FunctionTool` executa sozinha e devolve ao LLM o mesmo JSON que `run` devolve.

## LangChain e LangGraph

```python
from langchain_openai import ChatOpenAI
from langgraph.prebuilt import create_react_agent

tools = await connectors.tools()
graph = create_react_agent(ChatOpenAI(model="gpt-4.1"), tools=tools.langchain())
result = await graph.ainvoke({"messages": [("user", incoming.message)]})
yield send.text(result["messages"][-1].content)
```

Precisa de `pip install langchain-core`. Cada `StructuredTool` usa o JSON Schema do conector como `args_schema` e executa sozinha. `run` não aceita o `ToolCall` do LangChain: use `tools.langchain()`.

## Outros provedores

| Provedor | Definições | `run(call)` recebe | e devolve |
|----------|------------|--------------------|-----------|
| OpenAI Chat Completions | `tools.openai()` | um item de `message.tool_calls` | `{"role": "tool", "tool_call_id", "content"}` |
| OpenAI Responses | `tools.openai_responses()` | o item `function_call` | `{"type": "function_call_output", "call_id", "output"}` |
| Anthropic | `tools.anthropic()` | o bloco `tool_use` | `{"type": "tool_result", "tool_use_id", "content"}`, para o `content` de uma mensagem `user` |
| Gemini | `tools.gemini()`, em `types.Tool(function_declarations=...)` | o `function_call` | `{"function_response": {"id", "name", "response"}}`, com `id` só quando o `function_call` traz um |
| Qualquer um | `tools.specs` | a tupla `(nome, argumentos)`, ou `{"name", "arguments"}` com os argumentos em string JSON (o `function_call` antigo da OpenAI) | o dicionário de resultado |

Para filtrar, use `connectors.tools(only=["agenda_recepcao"], read_only=True)`. O nome de cada tool para o LLM é `{conector}__{tool}`, por exemplo `agenda_recepcao__create_event`.

## Muitas tools: busca (0.34.0+)

Acima de 30 tools, `connectors.tools()` liga o **modo de busca**. O modelo não recebe todas as tools, que encheriam o
contexto e o fariam errar a escolha. Ele recebe duas:

- `search_tools(query)`: a plataforma procura, por palavra e por sentido, **só entre as tools que este agente pode
  usar agora**, e devolve as melhores (nome, título, descrição curta, se pede aprovação). A descrição dela já lista
  os serviços conectados, para o modelo saber o que existe.
- `load_tools(names)`: carrega as escolhidas (ou todas de um serviço, pelo slug). A partir daí elas vêm em
  `tools.openai()` com o schema completo e ficam carregadas até o fim da conversa.

Já começam carregadas as tools que este agente mais usou nos últimos 30 dias e as que você fixar:

```python
tools = await connectors.tools(pinned=["agenda_recepcao"])  # um slug fixa todas as tools do conector
```

- O seu loop não muda, só peça `tools.openai()` (ou o formato do seu provedor) **a cada chamada do modelo**, como no
  exemplo mínimo. `tools.run(call)` trata `search_tools` e `load_tools` sozinho.
- Cada busca aparece no chat como um card "Buscar ferramentas", com o que foi procurado e o que achou.
- Quando nada liberado responde, o resultado traz `not_available_yet`: conectores da organização que responderiam
  mas que este agente ainda não usa (`not_enabled`) ou que ninguém adicionou (`not_connected`), com o link da tela
  de conectores. O modelo explica como conseguir, em vez de dizer que não existe.
- `tools.names` tem todas as tools que `run` aceita, carregadas ou não, e as duas de busca. Uma tool chamada direto
  dos resultados da busca também roda e fica carregada.
- `search=True` liga a busca com qualquer número de tools; `search=False` desliga (todas vão ao modelo).
- Fixe só o essencial: cada tool visível ocupa contexto. Carregadas há mais tempo saem depois de 30.
- O que a conversa carregou fica guardado neste processo, por conversa. Se o agente roda em várias instâncias, a
  outra instância começa só com as fixadas e as mais usadas, e o modelo busca de novo.
- `langchain()` e `openai_agents()` fixam as tools quando o agente é montado. No modo de busca eles recebem
  `search_tools` (com o schema nos resultados) e `call_tool(name, arguments)` no lugar de `load_tools`.
- Sem modelo: `await connectors.search("pedidos da loja", limit=5)` devolve as tools mais próximas, com `score`.

## Escolhas da pessoa no chat (0.35.0+)

No composer do chat web, a pessoa vê os conectores do agente e pode desligar algum só naquela conversa, ou chamar um com `@` numa mensagem. O app manda isso a cada mensagem em `chat_context.connectors` (`off` e `use`, com os slugs dos conectores), e `connectors.tools()` aplica sozinho:

- conector em `off`: as tools dele saem da lista, e uma chamada a uma delas volta `denied`;
- conector em `use`: no modo de busca, as tools dele já aparecem para o modelo nesta mensagem, como `pinned`;
- `connectors.search()` também ignora os conectores em `off`.

O handler não precisa fazer nada. Para ler as escolhas, use `incoming.context.chat_context.connectors` ou `current_turn().connectors_off` / `connectors_use`.

## `bind`: argumentos fixados no código

```python
tools = (await connectors.tools()).bind("agenda_recepcao__suggest_time", duration_minutes=45)
```

- Devolve um `ToolSet` novo. O argumento sai do schema que o LLM vê (inclusive de `required`) e o valor vai em toda chamada, acima do que o LLM mandar.
- Argumentos travados pelo admin no Studio vencem o `bind` e o LLM.
- Se a tool não está no conjunto (por exemplo, indisponível neste canal), `bind` não muda nada.

## `call`: sem LLM

```python
from dooers.tools.connectors import ConnectionRequired, ConnectorError

try:
    resultado = await connectors.call(
        "agenda_recepcao",
        "create_event",
        {"summary": "Consulta Ana", "start": "2026-11-17T10:00", "end": "2026-11-17T10:45"},
    )
    yield send.text(f"Agendado: {resultado['content']['id']}")
except ConnectionRequired as exc:
    yield send.text(f"Conecte a agenda para continuar: {exc.connect_url}")
except ConnectorError as exc:
    yield send.text(f"Não consegui agendar: {exc.message}")
```

- Devolve o corpo do serviço: `status`, `content`, `truncated` e `message`.
- Qualquer status diferente de `ok` levanta a exceção da tabela abaixo. Todas herdam de `ConnectorError` e trazem `status` e `message`.
- Usa o mesmo cartão e a mesma espera de `run`, mas não grava `tool.call` nem `tool.result` no chat.

## `list`: o que o agente pode usar agora

```python
for conector in await connectors.list():
    print(conector["slug"], conector["tools"], conector["unavailable"])
```

```python
[{"slug": "agenda_recepcao", "name": "Agenda Recepção", "type": "google_calendar",
  "tools": ["list_events", "suggest_time"],
  "unavailable": [{"tool": "create_event", "reason": "needs_approval_without_presence"}]}]
```

`unavailable` explica por que uma tool não veio em `tools()`:

| `reason` | Por quê |
|----------|---------|
| `needs_approval_without_presence` | A tool está em "Pedir aprovação" e não há pessoa no chat para aprovar. |
| `person_required` | O conector usa a conta de cada pessoa, e não há pessoa comprovada nem `on_behalf_of`. |
| `blocked` | Bloqueada pela organização, pelo agente ou pela pessoa. |

## Conectar e aprovar no chat

Quando falta conectar a conta ou a tool pede aprovação, o SDK põe um cartão no chat, espera a pessoa e repete a chamada sozinho. O seu código não trata a retomada.

- O prazo padrão é de 180 segundos para conectar e 120 para aprovar. `interaction_timeout` em `tools()` ou `call()` substitui os dois.
- Abra o run (`yield send.run_start()`) **antes** de chamar os conectores. Durante a espera o socket do chat fica em silêncio. Com um run aberto, o cliente aguenta 300 segundos assim; sem run, derruba a conexão depois de 90 segundos, antes de acabar a espera de aprovação, que é de 120.
- Mantenha `interaction_timeout` em **até 240 segundos**, para caber nos 300 segundos do cliente.
- Se o serviço falha no meio da espera (5xx ou rede), o SDK pergunta de novo até o prazo. O cartão continua valendo.
- Só a pessoa que está no chat aprova. A conta da empresa só é conectada por dono ou gerente da organização; para os outros, o cartão pede para chamar um admin.

## Status

| `status` | O que aconteceu | `call` levanta |
|----------|-----------------|----------------|
| `ok` | Executou. O resultado vem em `content`, com `truncated: true` se foi cortado. | nada, devolve o corpo |
| `connection_required` | Falta conectar a conta e não há pessoa no chat. `connect_url` leva à página de conexão, e o agente pode mandar o link. | `ConnectionRequired` (`exc.connect_url`) |
| `declined` | A pessoa recusou. | `ApprovalDeclined` |
| `interaction_timeout` | A pessoa não respondeu a tempo. | `InteractionTimeout` |
| `denied` | Sem permissão: organização, agente, pessoa ou tool fora do conjunto. | `PermissionDenied` |
| `invalid_arguments` | Argumentos inválidos, inclusive JSON malformado vindo do LLM ou valor do `bind` que não vira JSON. | `InvalidArguments` |
| `provider_error` | Erro do provedor, do serviço de conectores ou de rede. | `ConnectorError` |
| `error` | Chamada fora do turno ou `DOOERS_CONNECTOR_SERVICE_URL` ausente. | `ConnectorError` |

`tools()` e `list()` levantam `ConnectorError` quando o serviço não responde. Se o agente deve seguir sem conectores, trate a exceção.

## Canais sem chat web

No WhatsApp, em agendamentos e em `dispatch()`, não há ninguém no chat para aprovar ou conectar.

- As tools em "Pedir aprovação" **não aparecem**, porque não há quem aprove. Para o agente agir sozinho, o admin precisa colocar a tool em "Sempre permitir". `connectors.list()` mostra essas tools em `unavailable` com `needs_approval_without_presence`.
- Uma conta que falta conectar volta como `connection_required`, com `connect_url`.
- Para usar a conta pessoal de alguém, a pessoa autoriza o agente em "Minhas conexões", na seção "Agentes que podem usar sem eu estar no chat", e o código passa quem ela é:

```python
tools = await connectors.tools(on_behalf_of=tarefa.criada_por)
```

- O SDK **nunca** deduz a pessoa do canal ou dos metadados. Sem `on_behalf_of`, nenhuma conta pessoal é usada.
- Só passe `on_behalf_of` com a identidade da pessoa conhecida com segurança, como o `user_id` gravado quando uma pessoa logada criou a tarefa. No WhatsApp, quem decide o remetente é o agente: se ele errar, usa a conta de uma pessoa para responder a outra.
