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

def test_cbo_vem_do_cadastro_do_profissional_ou_da_especialidade_dele() -> None:
    """Documento único de 29/12/2026, 3.3: o CBO é o do profissional do agendamento. Nunca o de outra especialidade."""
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

    # A cardiologista que estava cadastrada como ginecologista (caso real, 18/01/2027)
    assert orch._enrich_doctor("MARIANA FURTADO SILVA")[1:] == ("225120", "Cardiologia")

    # Fora do cadastro: o CBO da especialidade da agenda; sem especialidade conhecida, vazio (antes virava 225250)
    assert orch._enrich_doctor("DRA FICTICIA NOVA", "PEDIATRIA")[1] == "225124"
    assert orch._enrich_doctor("DR DESCONHECIDO") == ("", "", "")


@pytest.mark.asyncio
async def test_pdf_da_guia_conferido_no_atendimento_e_sem_repetir(tmp_path) -> None:
    """Caso real (28/12/2026): o iGUT responde "1" ao envio, mas só a lista do atendimento prova que o PDF ficou lá.
    Se o PDF desta guia já está no atendimento (outra tentativa), não envia de novo."""
    from types import SimpleNamespace

    from core.connectors import igut_web

    pdf = tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-1.4 guia")
    for files_before, keeps, sends, conferido, erro in (
        ([], True, 1, True, False),                                   # envia e aparece
        (["AUT CONSULTA DOCUMENTOS Guia 55 autorizada automaticamente"], True, 0, True, False),  # já estava: não repete
        ([], False, 1, False, True),                                  # o iGUT diz "1", mas não aparece
        (["AUT CONSULTA DOCUMENTOS Guia 555 autorizada automaticamente"], True, 1, True, False),  # 555 não é a guia 55
    ):
        files, posts = list(files_before), []

        class Page:
            async def evaluate(self, script, *_):
                assert script is igut_web._PDF_ROWS
                return list(files)

        class Request:
            async def post(self, url, *, multipart, timeout):
                posts.append(multipart["prontuariopdfObs"])
                if keeps:
                    files.append(f"{multipart['prontuariopdfNome']} {multipart['prontuariopdfObs']}")

                async def text() -> str:
                    return "1"
                return SimpleNamespace(ok=True, status=200, text=text)

        s = IgutWebScraper(base_url="https://igut.exemplo", dry_run=False)
        s._page, s._context = Page(), SimpleNamespace(request=Request())
        result = {"pdf_uploaded": False, "errors": []}
        await s._send_pdf(result, patient_id="2", appt_id_str="777", guide_number="55", pdf_local_path=str(pdf),
                          doctor_name="DRA TESTE", appointment_type="Consulta", appointment_date_ddmm="04/01")
        assert len(posts) == sends and result["pdf_uploaded"], (files_before, posts, result)
        assert result.get("pdf_conferido") is conferido and bool(result["errors"]) is erro, result
