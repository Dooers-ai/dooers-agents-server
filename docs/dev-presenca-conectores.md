# Presença em execuções de Tasks

Nos logs de dev houve duas recusas 401 na troca de token de presença. Seis ações com autorização permanente funcionaram. Os registros são compatíveis com o fluxo abaixo. Falta correlacionar cada 401 com o turno que o originou.

O servidor passa o token do responsável no handshake de Tasks. O SDK usava esse mesmo campo para pedir sessão de presença de chat. O Core rejeita tokens emitidos para outra finalidade.

## Mudança

O pipeline marca turnos com trigger como não interativos. Nesses turnos o SDK pula a troca e a consulta ao cache de presença, preservando a identidade para Tasks. As regras de autorização do Core continuam valendo. Um conector que exige presença precisa continuar bloqueado sem chat válido.

## Verificação

219 testes passaram com `pytest -q tests/test_connectors*.py tests/test_tasks_tool.py tests/test_pipeline_execute.py`. Os novos casos cobrem task e schedule. O ambiente local precisou de socksio para inicializar o transporte HTTP de testes.

A suíte completa também passou com 600 testes e 9 subtestes. Usei PostgreSQL local descartável, TEST_PG_HOST, TEST_PG_PORT e AGENT_TEST_POSTGRES_DSN apontando para ele. No processo de teste usei `OTEL_TRACES_SAMPLER=always_on uv run --frozen --extra dev --extra observability --with socksio python -m pytest -q`. Os testes de exportação esperam cada trace. A amostragem do sandbox suprimia traces e provocava falhas. A configuração dos serviços não mudou.

1. Publicar uma versão de teste do SDK e atualizar o runtime que executa o agente em dev. Só o merge do SDK não atualiza agentes instalados.
2. Comparar um chat e uma tarefa do mesmo usuário. Conferir a identidade em Tasks, ausência de troca de presença na tarefa e funcionamento da troca no chat.
3. Validar uma ação permanente e uma que exige presença. Conferir os logs por turno. Se houver outro tipo de trigger interativo, revisar a classificação antes de promover.

Para reverter, fixar o runtime na versão anterior do SDK. Não há migração.
