"""Agendador autônomo 24/7 para recuperação de portais, reconsulta Em Análise e fila por convênio.

Garante que:
1. Quando um portal cai, a IA retoma os testes sozinha periodicamente até o portal voltar
   (sem nenhum clique humano) e fecha os alertas de `PORTAL_DOWN` automaticamente.
2. Guias que ficaram `IN_ANALYSIS` após os 5 minutos iniciais são reconsultadas em background.
3. Cada execução fica registrada em `cron_runs` para observabilidade total na Central de Operações.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from core.orchestrator.insights import compute_operational_insights

if TYPE_CHECKING:
    from core.orchestrator.runner import GuideOrchestrator

logger = logging.getLogger(__name__)


class AutonomousScheduler:
    """Loop assíncrono em background acoplado ao lifespan do FastAPI."""

    def __init__(self, orchestrator: "GuideOrchestrator") -> None:
        self.orch = orchestrator
        self.settings = orchestrator.settings
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._last_portal_retry: float = 0.0
        self._last_in_analysis: float = 0.0
        self._last_agenda_scan: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.settings.scheduler_enabled,
            "running": self.is_running,
            "portal_retry_interval_minutes": self.settings.scheduler_portal_retry_minutes,
            "in_analysis_interval_minutes": self.settings.scheduler_in_analysis_minutes,
            "agenda_scan_interval_minutes": self.settings.scheduler_agenda_scan_minutes,
        }

    def start(self) -> None:
        if self.is_running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="clinic-autonomous-scheduler")
        logger.info(
            "AutonomousScheduler iniciado (portal_retry=%dmin, in_analysis=%dmin, agenda_scan=%dmin).",
            self.settings.scheduler_portal_retry_minutes,
            self.settings.scheduler_in_analysis_minutes,
            self.settings.scheduler_agenda_scan_minutes,
        )

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                now_mono = time.monotonic()
                if now_mono - self._last_portal_retry >= max(self.settings.scheduler_portal_retry_minutes, 1) * 60:
                    self._last_portal_retry = now_mono
                    await self.run_portal_retry_cycle()

                if now_mono - self._last_in_analysis >= max(self.settings.scheduler_in_analysis_minutes, 1) * 60:
                    self._last_in_analysis = now_mono
                    await self.run_in_analysis_cycle()

                if now_mono - self._last_agenda_scan >= max(self.settings.scheduler_agenda_scan_minutes, 5) * 60:
                    self._last_agenda_scan = now_mono
                    await self.run_agenda_scan_cycle()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Erro inesperado no loop do AutonomousScheduler: %s", exc)
            await asyncio.sleep(30)

    async def run_portal_retry_cycle(self) -> dict[str, Any]:
        started = datetime.now(timezone.utc).isoformat()
        t0 = time.monotonic()
        tenant = self.settings.tenant_slug
        try:
            res = await self.orch.retry_deferred_portal_jobs()
            self.refresh_insights()
            dur_ms = int((time.monotonic() - t0) * 1000)
            summary = (
                f"Retestados {res.get('retried', 0)}/{res.get('total_deferred', 0)} jobs adiados "
                f"(pulados por cooldown: {res.get('skipped_open_breaker', 0)})."
            )
            self.orch.store.record_cron_run(
                tenant,
                job_name="portal_breaker_auto_retry",
                status="OK",
                summary=summary,
                duration_ms=dur_ms,
                details=res,
                started_at=started,
            )
            return res
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            self.orch.store.record_cron_run(
                tenant,
                job_name="portal_breaker_auto_retry",
                status="ERROR",
                summary=str(exc),
                duration_ms=dur_ms,
                started_at=started,
            )
            return {"error": str(exc)}

    async def run_in_analysis_cycle(self) -> dict[str, Any]:
        started = datetime.now(timezone.utc).isoformat()
        t0 = time.monotonic()
        tenant = self.settings.tenant_slug
        try:
            res = await self.orch.recheck_in_analysis_jobs()
            self.refresh_insights()
            dur_ms = int((time.monotonic() - t0) * 1000)
            summary = f"Reconsultadas {res.get('checked', 0)} guia(s) em análise."
            self.orch.store.record_cron_run(
                tenant,
                job_name="in_analysis_recheck",
                status="OK",
                summary=summary,
                duration_ms=dur_ms,
                details=res,
                started_at=started,
            )
            return res
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            self.orch.store.record_cron_run(
                tenant,
                job_name="in_analysis_recheck",
                status="ERROR",
                summary=str(exc),
                duration_ms=dur_ms,
                started_at=started,
            )
            return {"error": str(exc)}

    async def run_agenda_scan_cycle(self) -> dict[str, Any]:
        started = datetime.now(timezone.utc).isoformat()
        t0 = time.monotonic()
        tenant = self.settings.tenant_slug
        if not self.orch.igut.is_configured():
            self.refresh_insights()
            return {"skipped": True, "reason": "API iGUT não configurada."}
        try:
            lookahead = int((self.orch.pack.config.get("schedule") or {}).get("lookahead_days", 2))
            today = datetime.now(timezone(timedelta(hours=-3))).date()
            end_day = today + timedelta(days=lookahead)
            scan_res = await self.orch.scan_igut_appointments(today.isoformat(), end_day.isoformat())
            self.refresh_insights()
            dur_ms = int((time.monotonic() - t0) * 1000)
            summary = (
                f"Agenda {today.isoformat()}..{end_day.isoformat()}: "
                f"{scan_res.get('created', 0)} novo(s) job(s), {scan_res.get('already_existing', 0)} já existente(s)."
            )
            self.orch.store.record_cron_run(
                tenant,
                job_name="igut_agenda_scan",
                status="OK",
                summary=summary,
                duration_ms=dur_ms,
                details={"created": scan_res.get("created", 0), "found": scan_res.get("total_appointments_found", 0)},
                started_at=started,
            )
            return scan_res
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            self.orch.store.record_cron_run(
                tenant,
                job_name="igut_agenda_scan",
                status="ERROR",
                summary=str(exc),
                duration_ms=dur_ms,
                started_at=started,
            )
            return {"error": str(exc)}

    def refresh_insights(self) -> list[dict[str, Any]]:
        insights = compute_operational_insights(self.orch.store, self.settings.tenant_slug, self.orch.pack)
        return self.orch.store.replace_ai_insights(self.settings.tenant_slug, insights, source="auto")
