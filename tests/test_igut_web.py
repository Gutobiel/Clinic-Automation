"""Testes unitários para IgutWebScraper e helpers (sem abrir navegador)."""
from __future__ import annotations

import pytest

from core.connectors.igut_web import _build_doc_name, IgutWebScraper


# ---------------------------------------------------------------------------
# _build_doc_name
# ---------------------------------------------------------------------------

def test_consulta_nomeia_aut_consulta() -> None:
    name = _build_doc_name(
        doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
        appointment_type="Consulta 30 MIN",
        appointment_date_ddmm="01/12",
    )
    assert name.startswith("AUT CONSULTA")
    assert "JUNIOR" in name
    assert "01/12" in name


def test_exame_nomeia_aut_exame() -> None:
    name = _build_doc_name(
        doctor_name="MARCONDES CARNEIRO LEITE JUNIOR",
        appointment_type="Ecografia Morfológica",
        appointment_date_ddmm="10/11",
    )
    assert name.startswith("AUT EXAME")


def test_triagem_nomeia_aut_triagem() -> None:
    name = _build_doc_name(
        doctor_name="DRA CAMILA",
        appointment_type="Triagem",
        appointment_date_ddmm="05/12",
    )
    assert name.startswith("AUT TRIAGEM")


def test_marcacao_generica_ganha_o_nome_pelo_codigo() -> None:
    def name(codes: list[str]) -> str:
        return _build_doc_name(doctor_name="DRA X", appointment_type="Procedimento - Ambulatório", appointment_date_ddmm="28/12", procedure_codes=codes)

    assert name(["41301099"]).startswith("AUT COLETA") and name(["41401514"]).startswith("AUT TRIAGEM")
    assert name(["10101012"]).startswith("AUT CONSULTA") and name([]).startswith("AUT CONSULTA")


def test_nome_vazio_usa_medico_fallback() -> None:
    name = _build_doc_name(
        doctor_name="",
        appointment_type="Consulta",
        appointment_date_ddmm="",
    )
    assert "MEDICO" in name


# ---------------------------------------------------------------------------
# IgutWebScraper — dry_run não abre navegador
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_close_guide_dry_run_returns_dry_run_flag() -> None:
    scraper = IgutWebScraper(dry_run=True)
    # dry_run=True: não abre navegador, retorna imediatamente
    scraper._page = None  # garante que não há página real
    result = await scraper.close_guide(
        appointment_id="12345",
        guide_number="94200520",
        auth_password="942005201",
        validity_date="27/03/2027",
        authorization_date="27/11/2026",
        procedure_codes=["50000560", "20101090"],
    )
    assert result.get("dry_run") is True
    assert result.get("codigos_guia_filled") is False
    assert result.get("pdf_uploaded") is False


# ---------------------------------------------------------------------------
# Runner — CBO padrão
# ---------------------------------------------------------------------------

def test_runner_enrich_doctor_uses_default_cbo_when_missing() -> None:
    from core.config.settings import load_tenant_pack
    from core.config.settings import AppSettings
    from core.orchestrator.runner import GuideOrchestrator

    pack = load_tenant_pack("nova-gesta")
    settings = AppSettings(tenant_slug="nova-gesta")
    orch = GuideOrchestrator(settings, tenant_pack=pack)

    # Médica sem CRM/CBO no doctors.json
    crm, cbo, specialty = orch._enrich_doctor("MARCIA MARIA HOLANDA RODRIGUES VASCONCELOS")
    assert cbo == "225250"
    assert specialty == "Ginecologia e Obstetrícia"

    # Nome desconhecido → retorna CBO padrão
    crm2, cbo2, spec2 = orch._enrich_doctor("DR DESCONHECIDO")
    assert cbo2 == "225250"
    assert crm2 == ""
