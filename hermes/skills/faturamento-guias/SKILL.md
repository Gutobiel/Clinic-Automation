---
name: faturamento-guias
description: Orquestra a varredura da agenda iGUT, auditoria Anti-Glosa no Google Drive, solicitação de guias nos portais de convênio via Agente IA de Navegador e monitoramento contínuo até aprovação.
---

# Skill: Faturamento e Autorização de Guias (`faturamento-guias`)

## Quando usar
- Nas rotinas agendadas (07h, 13h, 18h) para preparar guias de D+0 a D+2.
- A cada 30 minutos para acompanhar guias em `IN_ANALYSIS`.
- Quando um humano pedir no Telegram/WhatsApp: *"emitir guia da paciente X"*, *"como estão as guias de amanhã?"* ou *"reconsultar guias em análise"*.

## Endpoints locais da API (`http://127.0.0.1:8000`)

1. **Saúde do serviço**:
   `GET /health`
2. **Varrer agenda iGUT (D+0 a D+2)**:
   `POST /api/v1/jobs/scan-igut`
   ```json
   { "date_start": "2026-11-24", "date_end": "2026-11-26" }
   ```
3. **Executar um job específico (Drive -> Anti-Glosa -> Agente IA -> Monitoramento)**:
   `POST /api/v1/jobs/{job_id}/run`
4. **Reconsultar guias `IN_ANALYSIS`**:
   `POST /api/v1/jobs/recheck-analysis`
5. **Resumo operacional**:
   `GET /api/v1/summary?appointment_date=2026-11-24`
6. **Processar fila completa por convênio (pula carteirinhas fake e respeita circuit breaker)**:
   `POST /api/v1/dashboard/queue/run`
   ```json
   { "portal_key": null, "limit": 50 }
   ```
7. **Visão consolidada da Central de Operações (Filas + Avisos + Portais + Insights)**:
   `GET /api/v1/dashboard/overview`
8. **Central de Avisos, Glosas & Ação Humana**:
   `GET /api/v1/dashboard/alerts?status=OPEN`
9. **Publicar Insights de IA no acordeão do topo do Dashboard**:
   `POST /api/v1/dashboard/insights`
10. **Registrar execução de cron job na Central de Operações** *(obrigatório em toda rotina)*:
    `POST /api/v1/dashboard/cron-runs`
11. **Publicar novo relatório / briefing / mídia na Central Hermes (Hub da Clínica)**:
    `POST /api/v1/dashboard/publications`

## Fluxo de Decisão
1. Sempre verifique `GET /api/v1/jobs?status=DISCOVERED` e `READY_FOR_PORTAL`.
2. Para cada job descoberto, acione `POST /api/v1/dashboard/queue/run` ou `POST /api/v1/jobs/{job_id}/run`.
   - Para exames e consultas especializadas que exigem pedido médico, o orquestrador **automaticamente** varre o Prontuário iGUT (abas `Exames` e `Relatorios/Laudos`, validade ≤ 30 dias) e, se ausente ou vencido, emite pedido novo 100% automático logado como Dr. Marcondes (`marcondes.junior`).
3. Se retornar `BLOCKED_MISSING_DOCS` (ex.: carteirinha ausente ou fake `123456`), o paciente é pulado na fila sem travar o convênio e o aviso já aparece na Central de Operações.
4. Se um portal estiver fora do ar (`PORTAL_UNSTABLE_DEFERRED`), apenas aquele convênio entra em pausa com print capturado; o agendador autônomo retesta sozinho periodicamente até voltar ao ar.
5. Se retornar `IN_ANALYSIS`, informe o número do protocolo e confirme que o monitoramento automático seguirá ativo.
6. Se retornar `AUTHORIZED`, informe `Nº Guia`, `Senha`, `Validade` e o arquivo PDF salvo em `06_Guias_Autorizadas/`.
7. Se retornar `DENIED` (glosa) ou `AWAITING_HUMAN_2FA`, o alerta crítico já é registrado no Dashboard com print e ação recomendada.
