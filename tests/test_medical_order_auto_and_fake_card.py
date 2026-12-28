from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.auditor.anti_glosa import AntiGlosaAuditor, validate_card_number
from core.config.settings import AppSettings
from core.connectors.igut_medical_order import (
    MedicalOrderLookupResult,
    build_order_request_spec,
    parse_igut_date,
    select_best_valid_order,
)
from core.domain.models import GuideJob, GuideJobStatus, PortalExecutionResult
from core.orchestrator.runner import GuideOrchestrator


def test_parse_igut_date_accepts_single_digit_day_and_month():
    assert parse_igut_date("10/3/2022") == date(2022, 3, 10)
    assert parse_igut_date("7/3/2022") == date(2022, 3, 7)
    assert parse_igut_date("2026-12-20") == date(2026, 12, 20)
    assert parse_igut_date("invalida") is None


@pytest.mark.parametrize(
    "fake_card",
    [
        "",
        "123",
        "123456",
        "12345678",
        "0123456789",
        "987654",
        "000000",
        "11111111",
        "9999999",
        "123123",
        "teste",
        "sem carteirinha",
        "NAO INFORMADO",
    ],
)
def test_validate_card_number_blocks_fake_and_missing(fake_card: str):
    ok, code, msg = validate_card_number(fake_card)
    assert ok is False
    assert code in ("MISSING_CARD_NUMBER", "FAKE_CARD_NUMBER")
    assert msg


@pytest.mark.parametrize(
    "valid_card",
    [
        "10121058287",
        "024100083749001",
        "001500048291003",
        "48291-03756-19",
    ],
)
def test_validate_card_number_accepts_real_cards(valid_card: str):
    ok, code, msg = validate_card_number(valid_card)
    assert ok is True
    assert code is None
    assert msg is None


def test_select_best_valid_order_across_exames_and_relatorios_within_30_days():
    ref = date(2026, 12, 20)
    records = [
        # Guia autorizada antiga não deve ser confundida com pedido médico
        {"tab": "Arquivos", "record_id": "1", "raw_date": "18/12/2026", "title": "AUT EXAME - DRA MARCONDES (18/12)"},
        # Pedido vencido (45 dias)
        {"tab": "Exames", "record_id": "2", "raw_date": "5/11/2026", "title": "Ecografia Obstetrica"},
        # Pedido válido na aba Relatorios/Laudos (12 dias)
        {"tab": "Relatorios/Laudos", "record_id": "3", "raw_date": "8/12/2026", "title": "Pedido Medico Ecografia Morfologica"},
    ]

    result = select_best_valid_order(
        records,
        procedure_name="Ecografia Morfologica",
        specialty="Ginecologia e Obstetricia",
        reference_date=ref,
        max_age_days=30,
    )
    assert result.found is True
    assert result.source == "igut_relatorios"
    assert result.record_id == "3"
    assert result.age_days == 12
    assert len(result.expired_orders_found) == 1


def test_select_best_valid_order_rejects_orders_older_than_30_days():
    ref = date(2026, 12, 20)
    old_date = (ref - timedelta(days=31)).strftime("%d/%m/%Y")
    records = [
        {"tab": "Exames", "record_id": "10", "raw_date": old_date, "title": "Hemograma Completo"},
    ]
    result = select_best_valid_order(
        records,
        procedure_name="Hemograma Completo",
        reference_date=ref,
        max_age_days=30,
    )
    assert result.found is False
    assert len(result.expired_orders_found) == 1
    assert result.expired_orders_found[0]["age_days"] == 31


def test_auditor_uses_real_drive_card_when_igut_has_fake_placeholder():
    from core.config.settings import load_tenant_pack
    from core.orchestrator.router import PortalRouter

    router = PortalRouter(load_tenant_pack("nova-gesta"))
    route = router.resolve(insurance_name="Saúde Caixa", specialty="Ginecologia", appointment_type="Consulta")
    assert route is not None

    job = GuideJob(
        id="job-fake-igut",
        tenant_slug="nova-gesta",
        igut_appointment_id="99901",
        patient_name="Paciente Teste",
        insurance_name="Saúde Caixa",
        card_number="123456",  # Recepcionista salvou placeholder no iGUT
        appointment_date="2026-12-20",
    )
    auditor = AntiGlosaAuditor(max_medical_order_age_days=30)

    # Sem carteirinha real no Drive -> bloqueia com FAKE_CARD_NUMBER
    blocked = auditor.audit(job, route, dossier={})
    assert blocked.approved is False
    assert any(i.code == "FAKE_CARD_NUMBER" for i in blocked.issues)

    # Com carteirinha real no Drive -> aproveita a do Drive e aprova!
    approved = auditor.audit(
        job,
        route,
        dossier={"convenio_atual": {"numero_carteirinha": "024100083749001"}},
    )
    assert approved.approved is True
    assert approved.extracted_card_number == "024100083749001"


class _FakeMedicalOrderClient:
    def __init__(self, *, scan_result: MedicalOrderLookupResult, issue_result: MedicalOrderLookupResult) -> None:
        self.scan_result = scan_result
        self.issue_result = issue_result
        self.scan_calls = 0
        self.issue_calls = 0

    async def scan_patient_medical_orders(self, **_: Any) -> MedicalOrderLookupResult:
        self.scan_calls += 1
        return self.scan_result

    async def issue_medical_order_as_doctor(self, **_: Any) -> MedicalOrderLookupResult:
        self.issue_calls += 1
        return self.issue_result


class _FakeBrowserAgent:
    async def execute_guide_flow(self, **_: Any) -> PortalExecutionResult:
        return PortalExecutionResult(
            final_status="AUTHORIZED",
            guide_number="GUIA-AUTO-123",
            auth_password="SENHA-999",
            validity_date="2027-01-20",
            ai_provider_used="fake-agent",
        )


@pytest.mark.asyncio
async def test_orchestrator_reuses_valid_igut_order_without_issuing_new(tmp_path: Path):
    settings = AppSettings(
        tenant_slug="nova-gesta",
        automation_mode="ASSISTED",
        db_path=str(tmp_path / "test.db"),
        downloads_dir=str(tmp_path / "dl"),
        screenshots_dir=str(tmp_path / "shots"),
        auto_issue_medical_order=True,
    )
    pdf = tmp_path / "pedido_existente.pdf"
    pdf.write_bytes(b"%PDF-1.4 existing")

    fake_client = _FakeMedicalOrderClient(
        scan_result=MedicalOrderLookupResult(
            found=True,
            source="igut_exames",
            tab="Exames",
            record_id="55",
            title="Consulta Nutrição",
            order_date=date.today().isoformat(),
            age_days=5,
            doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
            pdf_local_path=str(pdf),
        ),
        issue_result=MedicalOrderLookupResult(found=True, issued_automatically=True),
    )

    orch = GuideOrchestrator(
        settings,
        browser_agent=_FakeBrowserAgent(),  # type: ignore[arg-type]
        medical_order_client=fake_client,  # type: ignore[arg-type]
    )
    job = GuideJob(
        id="job-nutri-existing",
        tenant_slug="nova-gesta",
        igut_appointment_id="5001",
        patient_name="Maria Teste",
        insurance_name="Amil",
        card_number="482910375619",
        specialty="Nutrição",
        appointment_type="Consulta",
        appointment_date=date.today().isoformat(),
        procedure_codes=["10101012"],
    )
    orch.store.upsert_job(job)

    res = await orch.process_job(job.id, skip_igut_close=True)
    assert fake_client.scan_calls == 1
    assert fake_client.issue_calls == 0  # Não emitiu duplicado pois já tinha pedido <= 30d!
    assert res["job"]["status"] == GuideJobStatus.AUTHORIZED.value


@pytest.mark.asyncio
async def test_orchestrator_auto_issues_order_as_dr_marcondes_when_expired_or_missing(tmp_path: Path):
    settings = AppSettings(
        tenant_slug="nova-gesta",
        automation_mode="ASSISTED",
        db_path=str(tmp_path / "test.db"),
        downloads_dir=str(tmp_path / "dl"),
        screenshots_dir=str(tmp_path / "shots"),
        auto_issue_medical_order=True,
    )
    pdf_new = tmp_path / "pedido_dr_marcondes.pdf"
    pdf_new.write_bytes(b"%PDF-1.4 dr marcondes")

    fake_client = _FakeMedicalOrderClient(
        scan_result=MedicalOrderLookupResult(
            found=False,
            expired_orders_found=[{"tab": "Exames", "date": "2026-10-01", "age_days": 80}],
        ),
        issue_result=MedicalOrderLookupResult(
            found=True,
            source="issued_auto",
            tab="Exames",
            title="Consulta Nutrição (TUSS: 10101012)",
            order_date=date.today().isoformat(),
            age_days=0,
            doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
            pdf_local_path=str(pdf_new),
            issued_automatically=True,
        ),
    )

    orch = GuideOrchestrator(
        settings,
        browser_agent=_FakeBrowserAgent(),  # type: ignore[arg-type]
        medical_order_client=fake_client,  # type: ignore[arg-type]
    )
    job = GuideJob(
        id="job-nutri-auto-issue",
        tenant_slug="nova-gesta",
        igut_appointment_id="5002",
        patient_name="Ana Clara",
        insurance_name="Amil",
        card_number="482910375619",
        specialty="Nutrição",
        appointment_type="Consulta",
        appointment_date=date.today().isoformat(),
        procedure_codes=["10101012"],
    )
    orch.store.upsert_job(job)

    res = await orch.process_job(job.id, skip_igut_close=True)
    assert fake_client.scan_calls == 1
    assert fake_client.issue_calls == 1  # Emitiu 100% automático como Dr. Marcondes!
    assert res["job"]["status"] == GuideJobStatus.AUTHORIZED.value
    assert res["job"]["metadata"]["medical_order_resolved"]["issued_automatically"] is True


@pytest.mark.asyncio
async def test_process_queue_skips_fake_card_creates_alert_and_continues_queue(tmp_path: Path):
    settings = AppSettings(
        tenant_slug="nova-gesta",
        automation_mode="SHADOW",
        db_path=str(tmp_path / "queue.db"),
        downloads_dir=str(tmp_path / "dl"),
        screenshots_dir=str(tmp_path / "shots"),
    )
    orch = GuideOrchestrator(settings)

    j_fake = GuideJob(
        id="job-fake-1",
        tenant_slug="nova-gesta",
        igut_appointment_id="6001",
        patient_name="Paciente Carteirinha Falsa",
        insurance_name="Amil",
        portal_key="amil",
        card_number="123456",
        specialty="Ginecologia",
        appointment_type="Consulta",
        appointment_date="2026-12-20",
        procedure_codes=["10101012"],
    )
    j_ok = GuideJob(
        id="job-valid-2",
        tenant_slug="nova-gesta",
        igut_appointment_id="6002",
        patient_name="Paciente Valida",
        insurance_name="Amil",
        portal_key="amil",
        card_number="778899112233",
        specialty="Ginecologia",
        appointment_type="Consulta",
        appointment_date="2026-12-20",
        procedure_codes=["10101012"],
    )
    orch.store.upsert_job(j_fake)
    orch.store.upsert_job(j_ok)

    q_res = await orch.process_queue(portal_key="amil")
    assert q_res["total_in_queue"] == 2
    assert q_res["skipped_blocked_docs"] == 1

    # Paciente 1 pulada com status BLOCKED_MISSING_DOCS e alerta FAKE_OR_MISSING_CARD criado
    assert orch.store.get_job(j_fake.id).status == GuideJobStatus.BLOCKED_MISSING_DOCS  # type: ignore[union-attr]
    # Paciente 2 seguiu normalmente na fila (READY_FOR_PORTAL em modo SHADOW)
    assert orch.store.get_job(j_ok.id).status == GuideJobStatus.READY_FOR_PORTAL  # type: ignore[union-attr]

    alerts = orch.store.list_alerts("nova-gesta", status="OPEN")
    assert len(alerts) == 1
    assert alerts[0]["category"] == "FAKE_OR_MISSING_CARD"
    assert alerts[0]["job_id"] == j_fake.id


def test_build_order_request_spec_formats_nutrition_and_exam():
    nutri = build_order_request_spec(
        appointment_type="Consulta",
        specialty="Nutrição",
        procedure_codes=["10101012"],
    )
    assert "Nutrição" in nutri["outros_exames_text"]
    assert "10101012" in nutri["outros_exames_text"]

    exam = build_order_request_spec(
        appointment_type="Exame",
        specialty="Ginecologia",
        procedures=[{"name": "Hemograma Completo"}],
    )
    assert exam["search_term"] == "Hemograma Completo"
