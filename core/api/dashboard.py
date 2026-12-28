"""API e entrega da Central de Operações (Dashboard White-Label) do clinic-automation.

Projetada para replicação imediata entre clínicas via `tenants/<slug>/config.json`
(`theme`, `portals`, `medical_order_issuer`) e compatível com o ecossistema
Hermes Agent (publicação de módulos, cron jobs, insights de IA e mídia).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from core.domain.models import GuideJobStatus
from core.orchestrator.insights import compute_operational_insights, diagnose_glosa_causes

BASE_DIR = Path(__file__).resolve().parents[2]
DASHBOARD_DIR = BASE_DIR / "dashboard"

_basic_security = HTTPBasic(auto_error=False)


def _verify_optional_basic_auth(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(_basic_security),
) -> None:
    settings = request.app.state.settings
    expected_user = (settings.dashboard_basic_auth_user or "").strip()
    expected_pass = (settings.dashboard_basic_auth_pass or "").strip()
    if not expected_user or not expected_pass:
        return
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticação necessária.",
            headers={"WWW-Authenticate": 'Basic realm="Central de Operacoes"'},
        )
    user_ok = secrets.compare_digest(credentials.username.encode("utf-8"), expected_user.encode("utf-8"))
    pass_ok = secrets.compare_digest(credentials.password.encode("utf-8"), expected_pass.encode("utf-8"))
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas.",
            headers={"WWW-Authenticate": 'Basic realm="Central de Operacoes"'},
        )


class ResolveAlertRequest(BaseModel):
    status: str = "RESOLVED_MANUAL"
    resolution_note: str = ""
    resolved_by: str = "equipe"


class ResolveJobManualRequest(BaseModel):
    note: str = "Resolvido manualmente pela equipe."
    resolved_by: str = "equipe"
    mark_completed: bool = False


class UpdateCardAndRetryRequest(BaseModel):
    card_number: str
    card_validity: str = ""
    run_now: bool = True
    updated_by: str = "equipe"


class RenewIgutSessionRequest(BaseModel):
    role: str = "doctor"  # "doctor" | "admin"


class RunQueueRequest(BaseModel):
    portal_key: str | None = None
    limit: int = 50


class PublishInsightItem(BaseModel):
    level: str = "info"  # critical | warning | opportunity | positive | info
    title: str
    summary: str
    recommended_action: str = ""
    metrics: dict[str, Any] = Field(default_factory=dict)


class PublishInsightsRequest(BaseModel):
    insights: list[PublishInsightItem]
    source: str = "hermes"


class RecordCronRunRequest(BaseModel):
    job_name: str
    status: str = "OK"
    summary: str = ""
    duration_ms: int = 0
    details: dict[str, Any] = Field(default_factory=dict)


class CreatePublicationRequest(BaseModel):
    module_key: str
    module_name: str
    title: str
    summary: str = ""
    content_markdown: str = ""
    thumbnail_url: str = ""
    detail_url: str = ""
    status: str = "PUBLISHED"
    duration_seconds: float | None = None
    model_used: str = ""
    tokens_estimated: int | None = None
    cost_usd: float | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


def _artifact_url_from_path(raw_path: str | None, *, kind: str) -> str | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if not p.name:
        return None
    if kind == "screenshot":
        return f"/api/v1/dashboard/artifacts/screenshot/{p.name}"
    return f"/api/v1/dashboard/artifacts/download/{p.name}"


def _serialize_alert(alert: dict[str, Any]) -> dict[str, Any]:
    return {
        **alert,
        "screenshot_url": _artifact_url_from_path(alert.get("screenshot_path"), kind="screenshot"),
    }


def _serialize_job_for_dashboard(job_dict: dict[str, Any]) -> dict[str, Any]:
    meta = job_dict.get("metadata") or {}
    return {
        **job_dict,
        "screenshot_url": _artifact_url_from_path(meta.get("screenshot_path"), kind="screenshot"),
        "pdf_url": _artifact_url_from_path(meta.get("pdf_local_path"), kind="download"),
        "medical_order_pdf_url": _artifact_url_from_path(meta.get("medical_order_local_path"), kind="download"),
    }


_ATTENTION_JOB_STATUSES = {
    "BLOCKED_MISSING_DOCS",
    "DENIED",
    "AWAITING_HUMAN_2FA",
    "CREDENTIAL_LOCKED",
    "IGUT_CLOSE_FAILED",
}


def _synthesize_alert_from_job(job: Any) -> dict[str, Any]:
    """Converte um job em estado de erro/bloqueio sem alerta formal em um item completo de Aviso."""
    st = job.status.value
    reason = (job.denial_reason or "").strip()
    reason_low = reason.lower()
    meta = job.metadata or {}
    shot_path = meta.get("screenshot_path")

    if st == "BLOCKED_MISSING_DOCS":
        if not job.card_number or "carteirinha" in reason_low or "fake_card" in reason_low or "missing_card" in reason_low:
            category = "FAKE_OR_MISSING_CARD"
            severity = "WARNING"
            title = f"Carteirinha ausente/inválida — {job.patient_name} ({job.insurance_name})"
            message = reason or "Paciente sem carteirinha válida no iGUT e no Drive (pulado na fila sem travar os demais)."
            action = (
                "Aviso operacional: a IA não envia mensagem ao paciente nesta fase. "
                "Peça à recepção para solicitar a carteirinha real e, quando tiver o número, informe manualmente pelo botão abaixo."
            )
        elif "pedido" in reason_low:
            category = "MEDICAL_ORDER_ERROR"
            severity = "WARNING"
            title = f"Pedido médico pendente — {job.patient_name} ({job.insurance_name})"
            message = reason or "Pedido médico ausente ou com validade acima de 30 dias."
            action = "Acione 'Reemitir Pedido (Dr. Marcondes)' ou anexe um pedido válido (≤ 30 dias) no prontuário iGUT."
        else:
            category = "ANTI_GLOSA_BLOCK"
            severity = "WARNING"
            title = f"Bloqueio Anti-Glosa — {job.patient_name} ({job.insurance_name})"
            message = reason or "Documentação pendente bloqueou o envio automático."
            action = "Conferir a pendência indicada e corrigir antes de reprocessar."
    elif st == "DENIED":
        diag = diagnose_glosa_causes(
            denial_reason=reason,
            appointment_type=job.appointment_type,
            procedure_codes=job.procedure_codes,
            metadata=meta,
        )
        causes_text = "\n".join(f"• {c}" for c in diag["probable_causes"])
        category = "GLOSA_DENIED"
        severity = "CRITICAL"
        title = f"Glosa / Guia Negada — {job.patient_name} ({job.insurance_name})"
        message = f"Retorno do portal: {diag['original_reason']}\n\nPossíveis causas analisadas pela IA:\n{causes_text}"
        action = "Revisar as possíveis causas (validade do pedido ≤ 30d, cobertura parcial, TUSS faltante ou carência) e tratar com o convênio."
    elif st == "AWAITING_HUMAN_2FA":
        category = "HUMAN_2FA_REQUIRED"
        severity = "CRITICAL"
        title = f"2FA / CAPTCHA exigido — {job.patient_name} ({job.insurance_name})"
        message = reason or "O portal exigiu verificação humana."
        action = "Concluir o 2FA/CAPTCHA no portal e retomar a guia."
    elif "sessão" in reason_low or "sessao" in reason_low or "/usuarios/login" in reason_low or "expirada" in reason_low:
        category = "IGUT_SESSION_EXPIRED"
        severity = "CRITICAL"
        title = f"Sessão iGUT expirada — {job.patient_name}"
        message = reason or "A sessão autenticada no iGUT expirou e precisa ser renovada."
        action = "Clique em 'Renovar Sessão iGUT' para abrir o procedimento de login e salvar a nova sessão."
    else:
        category = "EXECUTION_ERROR"
        severity = "CRITICAL"
        title = f"Erro na automação — {job.patient_name} ({job.insurance_name})"
        message = reason or "Ocorreu uma falha durante a execução ou fechamento desta guia."
        action = "Verifique o print/timeline da guia, tente novamente ou marque como resolvida manualmente."

    return {
        "id": f"job:{job.id}",
        "synthetic": True,
        "tenant_slug": job.tenant_slug,
        "category": category,
        "severity": severity,
        "status": "OPEN",
        "title": title,
        "message": message,
        "recommended_action": action,
        "job_id": job.id,
        "portal_key": job.portal_key,
        "patient_name": job.patient_name,
        "insurance_name": job.insurance_name,
        "screenshot_path": shot_path,
        "screenshot_url": _artifact_url_from_path(shot_path, kind="screenshot"),
        "requires_human_action": True,
        "resolution_note": "",
        "resolved_by": "",
        "resolved_at": None,
        "metadata": {"card_number_found": job.card_number, "job_status": st},
        "created_at": job.updated_at or job.created_at,
        "updated_at": job.updated_at or job.created_at,
    }


def _build_unified_open_alerts(
    raw_open_alerts: list[dict[str, Any]],
    jobs: list[Any],
) -> list[dict[str, Any]]:
    """Garante 100% de consistência entre o contador vermelho e a lista de avisos exibidos."""
    unified = [_serialize_alert(a) for a in raw_open_alerts]
    covered_job_ids = {str(a.get("job_id")) for a in unified if a.get("job_id")}

    for j in jobs:
        if j.status.value not in _ATTENTION_JOB_STATUSES:
            continue
        if j.id in covered_job_ids:
            continue
        unified.append(_synthesize_alert_from_job(j))

    unified.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return unified


router = APIRouter(dependencies=[Depends(_verify_optional_basic_auth)])


@router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
@router.get("/dashboard/", response_class=HTMLResponse, include_in_schema=False)
async def serve_dashboard_index() -> FileResponse:
    index_file = DASHBOARD_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Dashboard não encontrado.")
    return FileResponse(
        path=str(index_file),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.get("/dashboard/assets/{asset_path:path}", include_in_schema=False)
async def serve_dashboard_asset(asset_path: str) -> FileResponse:
    target = (DASHBOARD_DIR / asset_path).resolve()
    root = DASHBOARD_DIR.resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Asset não encontrado.")
    return FileResponse(
        path=str(target),
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.get("/api/v1/dashboard/theme")
async def get_dashboard_theme(request: Request) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    cfg = orch.pack.config or {}
    theme = cfg.get("theme") or {
        "brand_name": cfg.get("clinic_name", orch.settings.tenant_slug),
        "central_title": f"Central de Operações — {cfg.get('clinic_name', orch.settings.tenant_slug)}",
        "subtitle": "Automação Inteligente de Operações Clínicas",
        "primary": "#733938",
        "primary_dark": "#562827",
        "primary_soft": "#f4ece9",
        "accent": "#e0c5b5",
        "accent_soft": "#faf5f2",
        "surface": "#ffffff",
        "background": "#f8f6f4",
        "text": "#231c1b",
        "muted": "#6e615e",
    }
    return {
        "tenant_slug": orch.settings.tenant_slug,
        "clinic_name": cfg.get("clinic_name", orch.settings.tenant_slug),
        "theme": theme,
        "medical_order_issuer": cfg.get("medical_order_issuer") or {},
    }


def _resolve_period_bounds(period: str, appointment_date: str | None) -> tuple[date | None, date | None, str, str]:
    """Retorna (start_date, end_date, normalized_period, label) no fuso de Brasília (UTC-3)."""
    brt_today = datetime.now(timezone(timedelta(hours=-3))).date()
    if appointment_date:
        try:
            chosen = date.fromisoformat(appointment_date[:10])
            return chosen, chosen, "custom", f"Dia {chosen.strftime('%d/%m/%Y')}"
        except ValueError:
            pass

    p = (period or "all").strip().lower()
    if p == "day":
        return brt_today, brt_today, "day", f"Hoje ({brt_today.strftime('%d/%m')})"
    if p == "week":
        start = brt_today - timedelta(days=6)
        return start, brt_today, "week", f"Últimos 7 dias ({start.strftime('%d/%m')} – {brt_today.strftime('%d/%m')})"
    if p == "month":
        start = brt_today.replace(day=1)
        return start, brt_today, "month", f"Este mês ({start.strftime('%m/%Y')})"
    return None, None, "all", "Todo o período"


def _job_effective_date(job: Any) -> date | None:
    for raw in (getattr(job, "appointment_date", None), getattr(job, "created_at", None)):
        if not raw:
            continue
        s = str(raw).strip()[:10]
        try:
            return date.fromisoformat(s)
        except ValueError:
            continue
    return None


def _status_bucket(status_val: str) -> str:
    if status_val in ("AUTHORIZED", "COMPLETED"):
        return "authorized"
    if status_val in ("PORTAL_RUNNING", "IGUT_CLOSING", "DOCS_COLLECTING", "ANTI_GLOSA_AUDIT"):
        return "running"
    if status_val in ("DISCOVERED", "READY_FOR_PORTAL", "PORTAL_UNSTABLE_DEFERRED"):
        return "pending"
    if status_val == "IN_ANALYSIS":
        return "in_analysis"
    return "attention"


@router.get("/api/v1/dashboard/overview")
async def get_dashboard_overview(
    request: Request,
    period: str = "all",
    appointment_date: str | None = None,
    portal_key: str | None = None,
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    settings = orch.settings
    slug = settings.tenant_slug
    cfg = orch.pack.config or {}

    start_dt, end_dt, norm_period, period_label = _resolve_period_bounds(period, appointment_date)

    all_jobs = orch.store.list_jobs(tenant_slug=slug, limit=1000)
    jobs = []
    for j in all_jobs:
        if portal_key and j.portal_key != portal_key:
            continue
        if start_dt and end_dt:
            eff = _job_effective_date(j)
            if eff is None or eff < start_dt or eff > end_dt:
                continue
        jobs.append(j)

    counts: dict[str, int] = {}
    by_portal: dict[str, dict[str, int]] = {}
    timeline_map: dict[str, dict[str, Any]] = {}
    status_breakdown = {"authorized": 0, "running": 0, "pending": 0, "in_analysis": 0, "attention": 0}

    for j in jobs:
        st = j.status.value
        counts[st] = counts.get(st, 0) + 1
        pk = j.portal_key or "unmapped"
        by_portal.setdefault(pk, {})[st] = by_portal.setdefault(pk, {}).get(st, 0) + 1

        bucket = _status_bucket(st)
        status_breakdown[bucket] += 1

        eff = _job_effective_date(j)
        day_key = eff.isoformat() if eff else "sem-data"
        day_label = eff.strftime("%d/%m") if eff else "Sem data"
        entry = timeline_map.setdefault(
            day_key,
            {
                "date": day_key,
                "label": day_label,
                "authorized": 0,
                "running": 0,
                "pending": 0,
                "in_analysis": 0,
                "attention": 0,
                "total": 0,
            },
        )
        entry[bucket] += 1
        entry["total"] += 1

    # Para filtros de semana/mês, garante que mesmo sem jobs haja eixo ordenado cronologicamente
    timeline_series = [timeline_map[k] for k in sorted(timeline_map.keys())]

    breakers = orch.store.list_portal_breakers(slug)
    breaker_map = {b["portal_key"]: b for b in breakers}

    open_alerts_raw = orch.store.list_alerts(slug, status="OPEN", limit=200)
    unified_open_alerts = _build_unified_open_alerts(open_alerts_raw, jobs)
    recent_cron_runs = orch.store.list_cron_runs(slug, limit=25)

    insights = orch.store.list_ai_insights(slug)
    if not insights:
        computed = compute_operational_insights(orch.store, slug, orch.pack)
        insights = orch.store.replace_ai_insights(slug, computed, source="auto")

    # Monta visão consolidada de todos os portais configurados no tenant + eventuais extras
    all_portal_keys = list(orch.pack.portals.keys())
    for pk in by_portal.keys():
        if pk not in all_portal_keys:
            all_portal_keys.append(pk)

    portals_summary: list[dict[str, Any]] = []
    for pk in all_portal_keys:
        pcfg = orch.pack.portals.get(pk) or {}
        automation_status = str(pcfg.get("automation_status") or "coming_soon").lower()
        is_active = automation_status == "active"
        p_counts = by_portal.get(pk, {})
        brk = breaker_map.get(pk)
        is_down = is_active and bool(brk and brk.get("is_open"))
        running = p_counts.get("PORTAL_RUNNING", 0) + p_counts.get("IGUT_CLOSING", 0) + p_counts.get("DOCS_COLLECTING", 0) + p_counts.get("ANTI_GLOSA_AUDIT", 0)
        pending = p_counts.get("DISCOVERED", 0) + p_counts.get("READY_FOR_PORTAL", 0)
        deferred = p_counts.get("PORTAL_UNSTABLE_DEFERRED", 0)
        in_analysis = p_counts.get("IN_ANALYSIS", 0)
        done = p_counts.get("AUTHORIZED", 0) + p_counts.get("COMPLETED", 0)
        blocked = (
            p_counts.get("BLOCKED_MISSING_DOCS", 0)
            + p_counts.get("DENIED", 0)
            + p_counts.get("AWAITING_HUMAN_2FA", 0)
            + p_counts.get("CREDENTIAL_LOCKED", 0)
            + p_counts.get("IGUT_CLOSE_FAILED", 0)
        )
        total = sum(p_counts.values())
        portal_state = (
            "COMING_SOON"
            if not is_active
            else ("DOWN" if is_down else ("RUNNING" if running > 0 else "ONLINE"))
        )
        portals_summary.append(
            {
                "portal_key": pk,
                "display_name": pcfg.get("display_name", pk),
                "motor": pcfg.get("motor", "GenericAiBrowserWorker"),
                "automation_status": automation_status,
                "is_active": is_active,
                "status": portal_state,
                "breaker": (
                    {
                        **brk,
                        "screenshot_url": _artifact_url_from_path(brk.get("screenshot_path"), kind="screenshot"),
                    }
                    if (is_active and brk)
                    else None
                ),
                "counts": {
                    "total": total,
                    "running": running,
                    "pending": pending,
                    "deferred": deferred,
                    "in_analysis": in_analysis,
                    "done": done,
                    "blocked": blocked,
                },
                "raw_counts": p_counts,
            }
        )

    # Portais ativos sempre primeiro; portais "Em breve" logo depois
    portals_summary.sort(key=lambda item: (0 if item["is_active"] else 1))

    running_now = status_breakdown["running"]
    pending_queue = status_breakdown["pending"]
    in_analysis_total = status_breakdown["in_analysis"]
    done_total = status_breakdown["authorized"]
    attention_jobs_total = status_breakdown["attention"]
    # Contador unificado: exatamente igual ao número de cards mostrados na aba Avisos & Ação Humana
    attention_total = len(unified_open_alerts)
    auto_orders_total = sum(
        1 for j in jobs if (j.metadata or {}).get("medical_order_resolved", {}).get("issued_automatically")
    )
    active_portals = [p for p in portals_summary if p["is_active"]]
    portals_down = sum(1 for p in active_portals if p["status"] == "DOWN")
    portals_coming_soon = sum(1 for p in portals_summary if not p["is_active"])
    total_jobs_period = sum(counts.values())
    success_rate_pct = round((done_total / total_jobs_period) * 100, 1) if total_jobs_period > 0 else 0.0

    by_portal_chart = [
        {
            "portal_key": p["portal_key"],
            "label": p["display_name"],
            "authorized": p["counts"]["done"],
            "pending": p["counts"]["pending"] + p["counts"]["deferred"] + p["counts"]["running"],
            "in_analysis": p["counts"]["in_analysis"],
            "attention": p["counts"]["blocked"],
            "total": p["counts"]["total"],
        }
        for p in active_portals
    ]

    scheduler = getattr(request.app.state, "scheduler", None)
    return {
        "tenant_slug": slug,
        "clinic_name": cfg.get("clinic_name", slug),
        "automation_mode": settings.automation_mode,
        "period": {
            "key": norm_period,
            "label": period_label,
            "start": start_dt.isoformat() if start_dt else None,
            "end": end_dt.isoformat() if end_dt else None,
        },
        "theme": cfg.get("theme") or {},
        "medical_order_issuer": cfg.get("medical_order_issuer") or {},
        "scheduler": scheduler.status_snapshot() if scheduler else {"enabled": False, "running": False},
        "kpis": {
            "total_jobs": total_jobs_period,
            "running_now": running_now,
            "pending_queue": pending_queue,
            "in_analysis": in_analysis_total,
            "completed_or_authorized": done_total,
            "attention_needed": attention_total,
            "attention_jobs": attention_jobs_total,
            "open_alerts": attention_total,
            "success_rate_pct": success_rate_pct,
            "portals_active": len(active_portals),
            "portals_down": portals_down,
            "portals_online": max(len(active_portals) - portals_down, 0),
            "portals_coming_soon": portals_coming_soon,
            "auto_issued_orders": auto_orders_total,
        },
        "charts": {
            "timeline": timeline_series,
            "status_breakdown": status_breakdown,
            "by_portal": by_portal_chart,
        },
        "counts": counts,
        "portals": portals_summary,
        "insights": insights,
        "open_alerts": unified_open_alerts[:80],
        "recent_jobs": [_serialize_job_for_dashboard(j.model_dump()) for j in jobs[:150]],
        "recent_cron_runs": recent_cron_runs,
    }


@router.get("/api/v1/dashboard/alerts")
async def list_dashboard_alerts(
    request: Request,
    status: str = "OPEN",
    category: str | None = None,
    portal_key: str | None = None,
    limit: int = 150,
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    slug = orch.settings.tenant_slug
    st_upper = (status or "OPEN").upper()

    if st_upper in ("OPEN", "ALL"):
        raw_open = orch.store.list_alerts(slug, status="OPEN", limit=300)
        all_jobs = orch.store.list_jobs(tenant_slug=slug, limit=500)
        unified = _build_unified_open_alerts(raw_open, all_jobs)
        if st_upper == "ALL":
            closed = [
                _serialize_alert(a)
                for a in orch.store.list_alerts(slug, status="ALL", limit=300)
                if a.get("status") != "OPEN"
            ]
            unified.extend(closed)
            unified.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    else:
        unified = [
            _serialize_alert(a)
            for a in orch.store.list_alerts(
                slug,
                status=st_upper,
                category=category,
                portal_key=portal_key,
                limit=limit,
            )
        ]

    if category:
        unified = [a for a in unified if a.get("category") == category]
    if portal_key:
        unified = [a for a in unified if a.get("portal_key") == portal_key]

    sliced = unified[:limit]
    return {
        "count": len(sliced),
        "alerts": sliced,
    }


@router.post("/api/v1/dashboard/alerts/{alert_id}/resolve")
async def resolve_dashboard_alert(
    request: Request,
    alert_id: str,
    body: ResolveAlertRequest,
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    # Suporta resolver diretamente um aviso sintetizado a partir de job histórico ("job:<job_id>")
    if alert_id.startswith("job:"):
        target_job_id = alert_id.split("job:", 1)[1]
        job = orch.store.get_job(target_job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job não encontrado.")
        orch.store.update_job(
            target_job_id,
            status=GuideJobStatus.COMPLETED,
            metadata_patch={
                "manual_resolution": {
                    "note": body.resolution_note or "Resolvido manualmente pela equipe.",
                    "resolved_by": body.resolved_by,
                }
            },
        )
        orch.store.record_event(
            target_job_id,
            "MANUAL_RESOLUTION",
            f"Aviso resolvido manualmente por {body.resolved_by}: {body.resolution_note}",
        )
        orch.store.auto_resolve_job_alerts(target_job_id, note=body.resolution_note or "Resolvido manualmente.")
        scheduler = getattr(request.app.state, "scheduler", None)
        if scheduler:
            scheduler.refresh_insights()
        return {
            "alert": {
                "id": alert_id,
                "status": body.status,
                "resolution_note": body.resolution_note,
                "resolved_by": body.resolved_by,
                "job_id": target_job_id,
            }
        }

    updated = orch.store.resolve_alert(
        alert_id,
        status=body.status,
        resolution_note=body.resolution_note,
        resolved_by=body.resolved_by,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Alerta não encontrado.")
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.refresh_insights()
    return {"alert": _serialize_alert(updated)}


@router.post("/api/v1/dashboard/igut/renew-session")
async def trigger_igut_session_renewal(
    request: Request,
    body: RenewIgutSessionRequest | None = None,
) -> dict[str, Any]:
    """Abre o procedimento real de renovação de sessão do iGUT (noVNC remoto na VPS ou .bat local no Windows)."""
    req = body or RenewIgutSessionRequest()
    role = (req.role or "doctor").strip().lower()
    settings = request.app.state.settings

    # 1. Na VPS com Tailscale + noVNC configurado: retorna link privado para concluir pelo celular
    if settings.remote_vnc_url:
        script_path = (
            BASE_DIR / "scripts" / "calibrar_sessao_medico_igut.py"
            if role == "doctor"
            else BASE_DIR / "scripts" / "calibrar_igut_cdp.py"
        )
        if script_path.exists() and os.name != "nt":
            env = {**os.environ, "DISPLAY": os.getenv("REMOTE_VNC_DISPLAY", ":99")}
            subprocess.Popen([sys.executable, str(script_path)], cwd=str(BASE_DIR), env=env)
        return {
            "mode": "remote_vnc",
            "role": role,
            "url": settings.remote_vnc_url,
            "message": "Tela remota aberta! Acesse o link via Tailscale no celular ou navegador para concluir o login do iGUT.",
        }

    # 2. Localmente no Windows: abre o .bat / script de renovação em nova janela de console
    if role == "doctor":
        bat_candidates = [BASE_DIR / "scripts" / "renovar_sessao_medico_igut.bat"]
        py_fallback = BASE_DIR / "scripts" / "calibrar_sessao_medico_igut.py"
    else:
        bat_candidates = [
            BASE_DIR / "scripts" / "renovar_sessao_igut.bat",
            BASE_DIR / "scripts" / "calibrar_igut_cdp.bat",
        ]
        py_fallback = BASE_DIR / "scripts" / "calibrar_sessao_medico_igut.py"

    chosen_bat = next((p for p in bat_candidates if p.exists()), None)
    if os.name == "nt":
        if chosen_bat:
            subprocess.Popen(
                ["cmd", "/c", "start", "", str(chosen_bat)],
                cwd=str(BASE_DIR),
                shell=False,
            )
            return {
                "mode": "local_bat",
                "role": role,
                "launched": str(chosen_bat.name),
                "message": f"Janela '{chosen_bat.name}' aberta no computador! Conclua o login do iGUT para salvar a nova sessão.",
            }
        if py_fallback.exists():
            subprocess.Popen(
                ["cmd", "/c", "start", "", sys.executable, str(py_fallback)],
                cwd=str(BASE_DIR),
                shell=False,
            )
            return {
                "mode": "local_script",
                "role": role,
                "launched": str(py_fallback.name),
                "message": f"Script '{py_fallback.name}' aberto! Conclua o login no navegador.",
            }

    return {
        "mode": "manual_instruction",
        "role": role,
        "message": "Execute 'scripts/calibrar_sessao_medico_igut.py' no terminal para renovar a sessão do iGUT.",
    }


@router.post("/api/v1/dashboard/jobs/{job_id}/resolve-manual")
async def resolve_job_manually(
    request: Request,
    job_id: str,
    body: ResolveJobManualRequest,
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    job = orch.store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado.")

    new_status = GuideJobStatus.COMPLETED if body.mark_completed else job.status
    updated = orch.store.update_job(
        job_id,
        status=new_status,
        metadata_patch={
            "manual_resolution": {
                "note": body.note,
                "resolved_by": body.resolved_by,
            }
        },
    )
    orch.store.record_event(
        job_id,
        "MANUAL_RESOLUTION",
        f"Resolvido manualmente por {body.resolved_by}: {body.note}",
        {"mark_completed": body.mark_completed},
    )
    resolved_alerts = orch.store.auto_resolve_job_alerts(job_id, note=f"Resolvido manualmente: {body.note}")
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.refresh_insights()
    return {
        "job": _serialize_job_for_dashboard(updated.model_dump()) if updated else None,
        "resolved_alerts": resolved_alerts,
    }


@router.post("/api/v1/dashboard/jobs/{job_id}/update-card-and-retry")
async def update_card_and_retry(
    request: Request,
    job_id: str,
    body: UpdateCardAndRetryRequest,
) -> dict[str, Any]:
    """Atualiza a carteirinha real do paciente (validando contra fake/placeholder), fecha o alerta e reprocessa."""
    from core.auditor.anti_glosa import validate_card_number

    orch = request.app.state.orchestrator
    job = orch.store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado.")

    ok, code, msg = validate_card_number(body.card_number)
    if not ok:
        raise HTTPException(
            status_code=400,
            detail=msg or f"Carteirinha inválida ({code}). Informe o número real da carteirinha.",
        )

    clean_card = body.card_number.strip()
    meta_patch: dict[str, Any] = {"card_updated_by": body.updated_by}
    if body.card_validity.strip():
        meta_patch["card_validity_manual"] = body.card_validity.strip()

    updated = orch.store.update_job(
        job_id,
        card_number=clean_card,
        status=GuideJobStatus.DISCOVERED,
        denial_reason="",
        metadata_patch=meta_patch,
    )
    orch.store.record_event(
        job_id,
        "CARD_UPDATED_MANUAL",
        f"Carteirinha atualizada manualmente por {body.updated_by} para '{clean_card}'.",
        {"card_number": clean_card, "card_validity": body.card_validity.strip()},
    )
    resolved_alerts = orch.store.auto_resolve_job_alerts(
        job_id,
        note=f"Carteirinha corrigida manualmente para '{clean_card}'.",
    )

    execution_result: dict[str, Any] | None = None
    if body.run_now:
        execution_result = await orch.process_job(job_id)
        updated = orch.store.get_job(job_id)

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.refresh_insights()

    return {
        "job": _serialize_job_for_dashboard(updated.model_dump()) if updated else None,
        "resolved_alerts": resolved_alerts,
        "execution": execution_result,
    }


@router.post("/api/v1/dashboard/queue/run")
async def run_dashboard_queue(request: Request, body: RunQueueRequest | None = None) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    req = body or RunQueueRequest()
    res = await orch.process_queue(portal_key=req.portal_key, limit=req.limit)
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.refresh_insights()
    return res


@router.post("/api/v1/dashboard/insights/refresh")
async def refresh_dashboard_insights(request: Request) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    slug = orch.settings.tenant_slug
    computed = compute_operational_insights(orch.store, slug, orch.pack)
    saved = orch.store.replace_ai_insights(slug, computed, source="auto")
    return {"count": len(saved), "insights": saved}


@router.post("/api/v1/dashboard/insights")
async def publish_dashboard_insights(request: Request, body: PublishInsightsRequest) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    slug = orch.settings.tenant_slug
    saved = orch.store.replace_ai_insights(
        slug,
        [i.model_dump() for i in body.insights],
        source=body.source,
    )
    return {"count": len(saved), "insights": saved}


@router.get("/api/v1/dashboard/cron-runs")
async def list_dashboard_cron_runs(request: Request, limit: int = 40) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    runs = orch.store.list_cron_runs(orch.settings.tenant_slug, limit=limit)
    return {"count": len(runs), "cron_runs": runs}


@router.post("/api/v1/dashboard/cron-runs")
async def record_dashboard_cron_run(request: Request, body: RecordCronRunRequest) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    run = orch.store.record_cron_run(
        orch.settings.tenant_slug,
        job_name=body.job_name,
        status=body.status,
        summary=body.summary,
        duration_ms=body.duration_ms,
        details=body.details,
    )
    return {"cron_run": run}


@router.get("/api/v1/dashboard/publications")
async def list_hub_publications(
    request: Request,
    module_key: str | None = None,
    q: str | None = None,
    limit: int = 80,
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    pubs = orch.store.list_publications(
        orch.settings.tenant_slug,
        module_key=module_key,
        query=q,
        limit=limit,
    )
    return {"count": len(pubs), "publications": pubs}


@router.post("/api/v1/dashboard/publications")
async def create_hub_publication(request: Request, body: CreatePublicationRequest) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    pub = orch.store.create_publication(
        orch.settings.tenant_slug,
        **body.model_dump(),
    )
    return {"publication": pub}


@router.get("/api/v1/dashboard/artifacts/screenshot/{filename}")
async def serve_screenshot_artifact(request: Request, filename: str) -> FileResponse:
    safe_name = Path(filename).name
    shots_dir = Path(request.app.state.settings.screenshots_dir).resolve()
    target = (shots_dir / safe_name).resolve()
    if not str(target).startswith(str(shots_dir)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Print não encontrado.")
    return FileResponse(path=str(target))


@router.get("/api/v1/dashboard/artifacts/download/{filename}")
async def serve_download_artifact(request: Request, filename: str) -> FileResponse:
    safe_name = Path(filename).name
    dl_dir = Path(request.app.state.settings.downloads_dir).resolve()
    # Procura na raiz de downloads e subpastas conhecidas (guias, pedidos)
    candidates = [
        (dl_dir / safe_name).resolve(),
        (dl_dir / "guias" / safe_name).resolve(),
        (dl_dir / "pedidos" / safe_name).resolve(),
    ]
    for target in candidates:
        if str(target).startswith(str(dl_dir)) and target.is_file():
            return FileResponse(path=str(target))
    raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
