"""Motor de Insights Operacionais para o Acordeão de IA da Central de Operações.

Compila sinais reais do SQLite (filas por convênio, carteirinhas falsas/ausentes,
portais fora do ar, guias em análise, glosas e pedidos médicos automáticos) e
produz cards objetivos com diagnóstico + ação sugerida (incluindo destaques
positivos). O Hermes também pode publicar insights adicionais via API.
"""

from __future__ import annotations

from typing import Any

from core.config.settings import TenantPack
from core.database.store import JobStore


def compute_operational_insights(
    store: JobStore,
    tenant_slug: str,
    pack: TenantPack,
) -> list[dict[str, Any]]:
    counts = store.summary_counts(tenant_slug)
    by_portal = store.summary_by_portal(tenant_slug)
    breakers = store.list_portal_breakers(tenant_slug)
    open_alerts = store.list_alerts(tenant_slug, status="OPEN", limit=200)
    jobs = store.list_jobs(tenant_slug=tenant_slug, limit=300)

    insights: list[dict[str, Any]] = []

    # 1. Portais fora do ar (Crítico)
    open_breakers = [b for b in breakers if b.get("is_open")]
    if open_breakers:
        names = [
            (pack.portals.get(b["portal_key"]) or {}).get("display_name", b["portal_key"])
            for b in open_breakers
        ]
        deferred_total = counts.get("PORTAL_UNSTABLE_DEFERRED", 0)
        insights.append(
            {
                "level": "critical",
                "title": f"{len(open_breakers)} portal(is) fora do ar com pausa automática",
                "summary": (
                    f"Convênios pausados no momento: {', '.join(names)}. "
                    f"Há {deferred_total} guia(s) aguardando na fila segura sem afetar os demais convênios."
                ),
                "recommended_action": (
                    "Nenhuma ação manual obrigatória: o agendador retesta sozinho periodicamente. "
                    "Confira o print na aba de Avisos apenas para ciência da recepção."
                ),
                "metrics": {"open_breakers": len(open_breakers), "deferred_jobs": deferred_total},
            }
        )

    # 2. Carteirinhas ausentes ou falsas preenchidas pela recepção (Atenção)
    fake_card_alerts = [a for a in open_alerts if a["category"] == "FAKE_OR_MISSING_CARD"]
    if fake_card_alerts:
        sample_names = [a["patient_name"] for a in fake_card_alerts[:3] if a.get("patient_name")]
        insights.append(
            {
                "level": "warning",
                "title": f"{len(fake_card_alerts)} paciente(s) pulado(s) por carteirinha ausente ou inválida",
                "summary": (
                    "Foram detectados cadastros sem número válido ou com preenchimento placeholder "
                    f"(ex.: 123456). Exemplos: {', '.join(sample_names) or 'ver fila de avisos'}."
                ),
                "recommended_action": (
                    "Solicitar foto da carteirinha atualizada na recepção, corrigir no iGUT e clicar "
                    "em 'Tentar novamente' no card do aviso."
                ),
                "metrics": {"fake_or_missing_card": len(fake_card_alerts)},
            }
        )

    # 3. Glosas / Negativas abertas (Crítico)
    glosa_alerts = [a for a in open_alerts if a["category"] == "GLOSA_DENIED"]
    if glosa_alerts:
        insights.append(
            {
                "level": "critical",
                "title": f"{len(glosa_alerts)} guia(s) negada(s) ou com glosa exigindo revisão",
                "summary": (
                    "Operadoras recusaram autorizações pendentes. Os motivos exatos e prints foram "
                    "capturados automaticamente na Central de Avisos."
                ),
                "recommended_action": (
                    "Abrir a aba de Avisos, revisar o motivo da negativa (carência, código TUSS ou "
                    "documentação) e tratar manualmente com o convênio ou paciente."
                ),
                "metrics": {"glosa_alerts": len(glosa_alerts)},
            }
        )

    # 4. Sessão iGUT / 2FA pendente (Crítico)
    session_or_2fa = [
        a for a in open_alerts if a["category"] in ("IGUT_SESSION_EXPIRED", "HUMAN_2FA_REQUIRED")
    ]
    if session_or_2fa:
        insights.append(
            {
                "level": "critical",
                "title": f"{len(session_or_2fa)} pendência(s) de autenticação (2FA ou sessão iGUT)",
                "summary": (
                    "Um portal solicitou CAPTCHA/2FA ou a sessão do iGUT (admin ou Dr. Marcondes) expirou."
                ),
                "recommended_action": (
                    "Renovar a sessão/autenticação indicada no card de aviso para liberar a continuidade automática."
                ),
                "metrics": {"auth_alerts": len(session_or_2fa)},
            }
        )

    # 5. Guias em Análise sendo monitoradas pela IA (Oportunidade / Status)
    in_analysis = counts.get("IN_ANALYSIS", 0)
    if in_analysis > 0:
        insights.append(
            {
                "level": "opportunity",
                "title": f"{in_analysis} guia(s) em análise sob monitoramento contínuo",
                "summary": (
                    "Guias que não autorizaram nos 5 minutos iniciais estão na fila de acompanhamento "
                    "e são reconsultadas automaticamente pelo robô até a liberação."
                ),
                "recommended_action": (
                    "Apenas acompanhar: assim que o convênio liberar, a IA baixa o PDF, anexa no iGUT e "
                    "muda o status para Autorizado."
                ),
                "metrics": {"in_analysis": in_analysis},
            }
        )

    # 6. Pedidos médicos emitidos automaticamente pelo Dr. Marcondes (Destaque Positivo)
    auto_orders = sum(
        1 for j in jobs if (j.metadata or {}).get("medical_order_resolved", {}).get("issued_automatically")
    )
    if auto_orders > 0:
        insights.append(
            {
                "level": "positive",
                "title": f"{auto_orders} pedido(s) médico(s) emitido(s) automaticamente",
                "summary": (
                    "A IA verificou o prontuário (Exames e Relatórios, validade ≤ 30 dias) e emitiu "
                    "novos pedidos pelo usuário do Dr. Marcondes sem atrasar a fila."
                ),
                "recommended_action": (
                    "Fluxo 100% automático operando normalmente; revisar apenas se algum convênio "
                    "exigir CID específico."
                ),
                "metrics": {"auto_issued_orders": auto_orders},
            }
        )

    # 7. Destaque positivo de taxa de aprovação ou operação saudável
    authorized = counts.get("AUTHORIZED", 0) + counts.get("COMPLETED", 0)
    denied = counts.get("DENIED", 0)
    decided = authorized + denied
    if decided > 0:
        rate = round((authorized / decided) * 100, 1)
        level = "positive" if rate >= 80 else "warning"
        insights.append(
            {
                "level": level,
                "title": f"Taxa de autorização atual em {rate}% ({authorized}/{decided})",
                "summary": (
                    f"Total de {authorized} guia(s) autorizada(s)/concluída(s) frente a {denied} negativa(s) "
                    f"distribuídas em {len(by_portal)} convênio(s) ativo(s)."
                ),
                "recommended_action": (
                    "Manter o monitoramento diário de D+0 a D+2 e usar o filtro por convênio para "
                    "identificar operadoras com maior tempo de análise."
                    if rate >= 80
                    else "Auditar os motivos de negativa por convênio na aba de Avisos para reduzir glosas."
                ),
                "metrics": {"approval_rate_pct": rate, "authorized": authorized, "denied": denied},
            }
        )
    elif not insights:
        active_names = [
            cfg.get("display_name", k)
            for k, cfg in pack.portals.items()
            if str(cfg.get("automation_status") or "coming_soon").lower() == "active"
        ]
        insights.append(
            {
                "level": "positive",
                "title": "Operação pronta e monitorada em tempo real",
                "summary": (
                    f"Convênios com automação ativa nesta fase: {', '.join(active_names) or 'nenhum'}. "
                    "Os demais portais aparecem bloqueados como 'Em breve' até a conclusão das integrações."
                ),
                "recommended_action": (
                    "Clique em 'Varrer Agenda iGUT' ou aguarde o próximo ciclo automático do agendador."
                ),
                "metrics": {"open_alerts": 0, "portals_active": len(active_names)},
            }
        )

    return insights


def diagnose_glosa_causes(
    *,
    denial_reason: str = "",
    appointment_type: str = "",
    procedure_codes: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analisa uma negativa/glosa e lista causas prováveis quando o portal não explica o motivo exato."""
    reason_raw = (denial_reason or "").strip()
    reason_low = reason_raw.lower()
    meta = metadata or {}
    causes: list[str] = []

    if any(k in reason_low for k in ("parcial", "parte", "nao cobre", "não cobre", "sem cobertura", "cobertura", "exclu")):
        causes.append("Cobertura parcial ou procedimento não coberto pelo plano do paciente (algum item da guia pode não ter cobertura).")
    if any(k in reason_low for k in ("carencia", "carência", "prazo")):
        causes.append("Possível carência ativa no plano de saúde para este procedimento/especialidade.")
    if any(k in reason_low for k in ("carteir", "benefici", "inativo", "suspenso", "cancelad")):
        causes.append("Carteirinha vencida, incorreta ou beneficiário inativo/suspenso na operadora.")
    if any(k in reason_low for k in ("pedido", "laudo", "anexo", "validade", "30 dias", "vencido")):
        causes.append("Pedido médico ausente, ilegível ou com mais de 30 dias de validade.")
    if any(k in reason_low for k in ("tuss", "procedimento", "codigo", "código", "cbo", "especialidade")):
        causes.append("Código TUSS, CBO ou procedimento incompatível com a tabela desta operadora ou faltando item complementar.")
    if any(k in reason_low for k in ("duplic", "ja existe", "já existe", "limite", "quantidade")):
        causes.append("Guia duplicada no período ou limite mensal de sessões/consultas atingido.")

    # Checa indícios estruturais do próprio job mesmo quando o portal não devolve mensagem clara
    order_meta = meta.get("medical_order_resolved") or {}
    if order_meta.get("age_days") and int(order_meta["age_days"]) > 30:
        causes.append(f"O pedido médico vinculado está com {order_meta['age_days']} dias (acima do limite de 30 dias).")
    if not procedure_codes:
        causes.append("Nenhum código TUSS explícito foi enviado na solicitação (pode ter faltado procedimento).")
    if not meta.get("cid"):
        causes.append("CID-10 não informado — alguns convênios exigem CID para aprovar exames ou consultas especializadas.")

    if not causes:
        causes = [
            "Pedido médico pode estar com mais de 30 dias, sem assinatura/CRM ou incompatível com o procedimento.",
            "Pode ter faltado algum código TUSS/procedimento ou o plano não cobre integralmente todos os itens solicitados.",
            "Verifique possível carência ativa, limite de sessões ou pendência cadastral da carteirinha na operadora.",
        ]

    return {
        "original_reason": reason_raw or "Operadora não informou o motivo detalhado da glosa/negativa.",
        "probable_causes": causes,
        "summary": " • ".join(causes[:3]),
    }
