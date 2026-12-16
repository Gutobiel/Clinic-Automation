from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.api.app import create_app
from core.config.settings import AppSettings
from core.database.store import JobStore
from core.domain.models import GuideJob, GuideJobStatus, PortalExecutionResult
from core.orchestrator.runner import GuideOrchestrator


def _settings(tmp_path: Path) -> AppSettings:
    s = AppSettings.load("nova-gesta")
    s.db_path = str(tmp_path / "cb_test.db")
    s.storage_state_dir = str(tmp_path / "state")
    s.downloads_dir = str(tmp_path / "downloads")
    s.screenshots_dir = str(tmp_path / "screenshots")
    s.playwright_headless = True
    s.automation_mode = "ASSISTED"
    s.ai_provider = "heuristic"
    s.circuit_breaker_cooldown_hours = 4.0
    s.circuit_breaker_pause_until_next_day = False
    return s


def test_job_store_circuit_breaker_lifecycle(tmp_path: Path) -> None:
    store = JobStore(str(tmp_path / "store_cb.db"))
    now = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)

    assert store.is_portal_open("nova-gesta", "saude_caixa", now=now) is None

    res1 = store.open_portal_breaker(
        "nova-gesta",
        "saude_caixa",
        reason="WAF Azion Bad Request",
        cooldown_hours=4.0,
        screenshot_path="screenshots/erro_1.png",
        now=now,
    )
    assert res1["already_open"] is False
    assert res1["breaker"]["state"] == "OPEN"
    assert res1["breaker"]["consecutive_failures"] == 1
    assert res1["breaker"]["is_open"] is True

    # Segunda falha dentro da janela mantém already_open=True e preserva opened_at
    res2 = store.open_portal_breaker(
        "nova-gesta",
        "saude_caixa",
        reason="WAF Azion Bad Request (reincidente)",
        cooldown_hours=4.0,
        now=now + timedelta(minutes=10),
    )
    assert res2["already_open"] is True
    assert res2["breaker"]["consecutive_failures"] == 2
    assert res2["breaker"]["opened_at"] == res1["breaker"]["opened_at"]

    # Após passar o cooldown de 4h, não está mais aberto
    assert store.is_portal_open("nova-gesta", "saude_caixa", now=now + timedelta(hours=5)) is None

    # Modo pause_until_next_day calcula 07:00 BRT do dia seguinte (10:00 UTC)
    res_day = store.open_portal_breaker(
        "nova-gesta",
        "gdf_saude",
        reason="503 Service Unavailable",
        pause_until_next_day=True,
        now=now,
    )
    assert res_day["breaker"]["cooldown_until"] == "2026-12-05T10:00:00+00:00"

    store.close_portal_breaker("nova-gesta", "saude_caixa")
    b = store.get_portal_breaker("nova-gesta", "saude_caixa", now=now)
    assert b is not None
    assert b["state"] == "CLOSED"
    assert b["is_open"] is False


@pytest.mark.asyncio
async def test_orchestrator_circuit_breaker_defers_portal_and_isolates_others(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    orch = GuideOrchestrator(s)

    job1, _ = orch.store.upsert_job(
        GuideJob(
            id=str(uuid.uuid4()),
            tenant_slug="nova-gesta",
            igut_appointment_id="CB-CAIXA-1",
            patient_name="PACIENTE CAIXA 1",
            insurance_name="Saúde Caixa",
            card_number="010124142100112",
            doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
            specialty="Ginecologia e Obstetrícia",
            appointment_date="2026-12-10",
            portal_key="saude_caixa",
        )
    )
    job2, _ = orch.store.upsert_job(
        GuideJob(
            id=str(uuid.uuid4()),
            tenant_slug="nova-gesta",
            igut_appointment_id="CB-CAIXA-2",
            patient_name="PACIENTE CAIXA 2",
            insurance_name="Saúde Caixa",
            card_number="010138543300115",
            doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
            specialty="Ginecologia e Obstetrícia",
            appointment_date="2026-12-10",
            portal_key="saude_caixa",
        )
    )
    job3, _ = orch.store.upsert_job(
        GuideJob(
            id=str(uuid.uuid4()),
            tenant_slug="nova-gesta",
            igut_appointment_id="CB-CAIXA-3",
            patient_name="PACIENTE CAIXA 3",
            insurance_name="Saúde Caixa",
            card_number="010199999900111",
            doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
            specialty="Ginecologia e Obstetrícia",
            appointment_date="2026-12-10",
            portal_key="saude_caixa",
        )
    )
    job_gdf, _ = orch.store.upsert_job(
        GuideJob(
            id=str(uuid.uuid4()),
            tenant_slug="nova-gesta",
            igut_appointment_id="CB-GDF-1",
            patient_name="PACIENTE GDF OK",
            patient_cpf="12345678900",
            insurance_name="INAS - GDF",
            card_number="03667115121000",
            doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
            specialty="Ginecologia e Obstetrícia",
            appointment_date="2026-12-10",
            portal_key="gdf_saude",
        )
    )

    calls: list[str] = []

    async def fake_benner(**kwargs) -> PortalExecutionResult:
        calls.append(f"benner:{kwargs['job'].id}")
        if fake_benner.should_fail:  # type: ignore[attr-defined]
            return PortalExecutionResult(
                final_status="PORTAL_UNSTABLE",
                portal_unstable=True,
                denial_reason="Bad Request Azion FRC",
                screenshot_path=str(tmp_path / "instabilidade_benner.png"),
                ai_provider_used="benner-wes-deterministic",
            )
        return PortalExecutionResult(
            final_status="AUTHORIZED",
            guide_number="99887766",
            auth_password="123",
            ai_provider_used="benner-wes-deterministic",
        )

    fake_benner.should_fail = True  # type: ignore[attr-defined]

    async def fake_gdf(**kwargs) -> PortalExecutionResult:
        calls.append(f"gdf:{kwargs['job'].id}")
        return PortalExecutionResult(
            final_status="AUTHORIZED",
            guide_number="13154716",
            ai_provider_used="maida-gdf-deterministic",
        )

    orch._execute_benner_wes = fake_benner  # type: ignore[method-assign]
    orch._execute_maida_gdf = fake_gdf  # type: ignore[method-assign]

    dossier = {"convenio": {"validade": "Indeterminada", "numero_carteirinha": "010124142100112"}}

    # 1. Job 1 falha por instabilidade -> abre breaker e adia job2 e job3
    res1 = await orch.process_job(job1.id, dossier_override=dossier, skip_igut_close=True)
    assert res1["job"]["status"] == GuideJobStatus.PORTAL_UNSTABLE_DEFERRED.value
    assert res1["circuit_breaker"] is not None
    assert res1["circuit_breaker"]["is_open"] is True
    assert res1["execution"]["screenshot_path"].endswith("instabilidade_benner.png")

    j2_after = orch.store.get_job(job2.id)
    j3_after = orch.store.get_job(job3.id)
    assert j2_after is not None and j2_after.status == GuideJobStatus.PORTAL_UNSTABLE_DEFERRED
    assert j3_after is not None and j3_after.status == GuideJobStatus.PORTAL_UNSTABLE_DEFERRED

    # Apenas 1 notificação consolidada de abertura
    cb_notifs = [m for m in orch.notifier.sent_messages if m["event_type"] == "portal_circuit_opened"]
    assert len(cb_notifs) == 1
    assert cb_notifs[0]["metadata"]["deferred_count"] == 3

    # 2. Tentar rodar job2 com breaker aberto não chama o conector Benner
    res2 = await orch.process_job(job2.id, dossier_override=dossier, skip_igut_close=True)
    assert res2["job"]["status"] == GuideJobStatus.PORTAL_UNSTABLE_DEFERRED.value
    assert res2["execution"] is None
    assert calls == [f"benner:{job1.id}"]

    # 3. Outro convênio (GDF Saúde) NÃO é bloqueado pelo breaker do Saúde Caixa
    res_gdf = await orch.process_job(
        job_gdf.id,
        dossier_override={"convenio": {"validade": "Indeterminada", "numero_carteirinha": "03667115121000"}},
        skip_igut_close=True,
    )
    assert res_gdf["job"]["status"] == GuideJobStatus.AUTHORIZED.value
    assert f"gdf:{job_gdf.id}" in calls

    # 4. Retry após estabilização (force_reset_breaker=True) reprocessa e fecha o breaker
    fake_benner.should_fail = False  # type: ignore[attr-defined]
    retry_res = await orch.retry_deferred_portal_jobs(
        portal_key="saude_caixa",
        force_reset_breaker=True,
    )
    assert retry_res["total_deferred"] == 3
    assert retry_res["retried"] == 3
    assert orch.store.is_portal_open("nova-gesta", "saude_caixa") is None


def test_api_circuit_breaker_endpoints(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    app = create_app(settings=s)
    orch: GuideOrchestrator = app.state.orchestrator
    orch.store.open_portal_breaker(
        "nova-gesta",
        "saude_caixa",
        reason="WAF instável",
        cooldown_hours=4.0,
    )
    client = TestClient(app)

    r_list = client.get("/api/v1/circuit-breakers")
    assert r_list.status_code == 200
    breakers = r_list.json()["breakers"]
    assert len(breakers) == 1
    assert breakers[0]["portal_key"] == "saude_caixa"
    assert breakers[0]["is_open"] is True

    r_reset = client.post("/api/v1/circuit-breakers/saude_caixa/reset")
    assert r_reset.status_code == 200
    assert r_reset.json()["status"] == "reset"
    assert orch.store.is_portal_open("nova-gesta", "saude_caixa") is None
