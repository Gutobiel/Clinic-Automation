"""Testes unitários do conector Benner WES (sem abrir navegador)."""
from __future__ import annotations

from core.connectors.benner_wes import (
    format_appointment,
    parse_authorization_result,
)


AUTHORIZED_BODY = """
Guia de solicitação SADT
Autorização
94484940
Nº Guia Solicitação
94484940
Senha da Solicitação
944849407
Data de validade
01/04/2027
Situação
Finalizada
Valor total
104,53

Eventos Solicitados
Ações Evento Quantidade Situação
Consulta em consultório (no horário normal ou preestabelecido) 1 Autorizado

Operação concluída: AUTORIZADA.
"""

IN_ANALYSIS_BODY = """
Autorização
94485190
Nº Guia Solicitação
94485190
Data de validade
01/04/2027
Situação
Aberta
Valor total
0,00

Eventos Solicitados
Ações Evento Quantidade Situação
Consulta em consultório (no horário normal ou preestabelecido) 1 Em análise

Operação concluída: Verifique a situação do(s) evento(s).
"""

DENIED_BODY = """
Autorização
94485999
Situação
Fechada
Valor total
0,00

Eventos Solicitados
Consulta em consultório 1 Negado

Operação concluída: NEGADA.
"""


DETAIL_AUTHORIZED_BODY = """
Autorização
94484940
Tipo da autorização
WEB - SP/SADT
Situação
Fechada
Situação da validação da autorização
Aberta
Data
02/12/2026 17:26:00
Data de validade
01/04/2027
Nº Guia Solicitação
94484940
Senha da Solicitação
944849407
"""


def test_parse_authorized_guide() -> None:
    parsed = parse_authorization_result(AUTHORIZED_BODY)
    assert parsed["status"] == "AUTHORIZED"
    assert parsed["authorization"] == "94484940"
    assert parsed["guide_number"] == "94484940"
    assert parsed["auth_password"] == "944849407"
    assert parsed["validity_date"] == "01/04/2027"
    assert parsed["value"] == "104,53"
    assert parsed["event_situation"] == "Autorizado"


def test_parse_detail_page_fechada_is_authorized() -> None:
    parsed = parse_authorization_result(DETAIL_AUTHORIZED_BODY)
    assert parsed["status"] == "AUTHORIZED"
    assert parsed["authorization"] == "94484940"
    assert parsed["auth_password"] == "944849407"
    assert parsed["validity_date"] == "01/04/2027"
    assert parsed["guide_situation"] == "Fechada"
    assert parsed["event_situation"] == ""


def test_parse_in_analysis_guide() -> None:
    parsed = parse_authorization_result(IN_ANALYSIS_BODY)
    assert parsed["status"] == "IN_ANALYSIS"
    assert parsed["authorization"] == "94485190"
    assert parsed["event_situation"] == "Em análise"
    assert "duplicidade" in parsed["denial_reason"]


def test_parse_denied_guide() -> None:
    parsed = parse_authorization_result(DENIED_BODY)
    assert parsed["status"] == "DENIED"
    assert parsed["event_situation"] == "Negado"


def test_parse_empty_body() -> None:
    parsed = parse_authorization_result("")
    assert parsed["status"] == "IN_ANALYSIS"
    assert parsed["authorization"] == ""


def test_format_appointment() -> None:
    date_out, time_out = format_appointment("2026-12-07", "09:00:00")
    assert date_out == "07/12/2026"
    assert time_out == "09:00"


def test_format_appointment_keeps_invalid_date() -> None:
    date_out, time_out = format_appointment("07/12/2026", "09:00")
    assert date_out == "07/12/2026"
    assert time_out == "09:00"


# ---------------------------------------------------------------------------
# Guia repetida: a lista inteira (todas as páginas) e as guias recentes
# ---------------------------------------------------------------------------

import asyncio as _asyncio  # noqa: E402
from datetime import datetime as _dt, timedelta as _td  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

from core.connectors.benner_wes import BennerWesConnector, GUIA_RECENTE_DIAS  # noqa: E402


def _sem_portal(guias: list[dict], codigos: dict[str, set[str]] | None = None) -> BennerWesConnector:
    """Sem portal: a lista de guias da paciente e, para cada guia, os códigos da aba Resumo (padrão: consulta)."""
    b = BennerWesConnector(dry_run=False, username="u", password="p")
    abertas: list[str] = []

    async def lista(nome: str) -> list[dict]:
        return guias

    async def eventos(autorizacao: str) -> set[str]:
        return (codigos or {}).get(autorizacao, {"10101012"})

    b.guide_codes = eventos  # type: ignore[method-assign]

    async def foto(nome: str) -> str:
        return ""

    async def abre() -> None:
        abertas.append("nova")

    b.find_guides_by_patient = lista  # type: ignore[method-assign]
    b._screenshot = foto  # type: ignore[method-assign]
    b._open_new_guide = abre  # type: ignore[method-assign]
    b.abertas = abertas  # type: ignore[attr-defined]
    return b


def _dia(dias_atras: int) -> str:
    return (_dt.now() - _td(days=dias_atras)).strftime("%d/%m/%Y 10:00:00")


def test_consulta_com_guia_recente_da_paciente_nao_pede_outra() -> None:
    b = _sem_portal([{"authorization": "1", "date": _dia(400)}, {"authorization": "90000001", "date": _dia(0)}])
    r = _asyncio.run(b.authorize_consultation(card_number="0045012345678901", patient_name="PACIENTE TESTE"))
    assert r["status"] == "NEEDS_PERSON" and "90000001" in r["denial_reason"] and b.abertas == []  # nem abriu guia nova


def test_consulta_sem_guia_recente_segue() -> None:
    b = _sem_portal([{"authorization": "1", "date": _dia(GUIA_RECENTE_DIAS + 5)}])

    async def para(**_):
        raise RuntimeError("parou aqui, depois da conferência")

    b._fill_header = para  # type: ignore[method-assign]
    r = _asyncio.run(b.authorize_consultation(card_number="0045012345678901", patient_name="PACIENTE TESTE"))
    assert b.abertas == ["nova"] and "parou aqui" in " ".join(r["errors"])


def test_pedido_com_guia_da_equipe_dos_ultimos_dias_nao_pede_outra(tmp_path) -> None:
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(b"%PDF-1.4 pedido")
    b = _sem_portal([{"authorization": "90000003", "date": _dia(3)}], {"90000003": {"40901300"}})
    hoje = _dt.now().date().isoformat()
    r = _asyncio.run(b.authorize_consultation(card_number="0045012345678901", patient_name="PACIENTE TESTE", procedure_codes=["40901300"],
                                              order_pdf=pdf, order_date=hoje, cid="Z01.4"))
    assert r["status"] == "NEEDS_PERSON" and "90000003" in r["denial_reason"] and b.abertas == []


def test_pedido_grande_demais_ou_sem_arquivo_nao_sai(tmp_path) -> None:
    grande = tmp_path / "grande.pdf"
    grande.write_bytes(b"%PDF" + b"0" * (3 * 1024 * 1024 + 1))
    hoje = _dt.now().date().isoformat()
    for arquivo, motivo in ((grande, "3 MB"), (_Path(tmp_path / "nao_existe.pdf"), "não chegou")):
        b = _sem_portal([])
        r = _asyncio.run(b.authorize_consultation(card_number="1", patient_name="P", procedure_codes=["40901300"],
                                                  order_pdf=arquivo, order_date=hoje, cid="Z01.4"))
        assert r["status"] == "NEEDS_PERSON" and motivo in r["denial_reason"] and b.abertas == []


def _tabela(linhas: list[tuple[str, str, str]]) -> str:
    corpo = "".join(f"<tr><td><img></td><td>{a}</td><td>{a}</td><td>{d}</td><td>{n}</td><td>{n}</td></tr>" for a, d, n in linhas)
    return f"<html><body><table>{corpo}</table></body></html>"


def test_lista_so_vale_quando_mostra_a_busca_desta_paciente() -> None:
    """Caso real (28/12/2026): com o portal lento, a lista ainda era a de antes e a paciente parecia não ter guia."""
    from playwright.async_api import async_playwright

    async def rodar() -> list[bool]:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            b = BennerWesConnector(dry_run=False)
            b._benner = page
            resultados = []
            for html in (
                _tabela([("90000001", "28/12/2026 10:00:00", "PACIENTE TESTE"), ("90000002", "28/12/2026 10:05:00", "PACIENTE TESTE")]),
                "<html><body><table><tr><td>Nenhum registro foi encontrado.</td></tr></table></body></html>",
                _tabela([("1", "01/01/2026 10:00:00", "OUTRA PESSOA")]),  # a lista de antes da busca
            ):
                await page.set_content(html)
                resultados.append(await b._list_ready("PACIENTE TESTE", seconds=3))
            await browser.close()
            return resultados

    assert _asyncio.run(rodar()) == [True, True, False]


def test_guia_recente_de_outro_exame_nao_impede(tmp_path) -> None:
    """Como no GDF: guia recente de OUTRO código (fisioterapia, consulta) não impede o pedido deste exame."""
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(b"%PDF-1.4 pedido")
    b = _sem_portal([{"authorization": "1", "date": _dia(2)}, {"authorization": "2", "date": _dia(1)}],
                    {"1": {"50000233"}, "2": {"10101012"}})

    async def para(**_):
        raise RuntimeError("parou aqui, depois da conferência")

    b._fill_header = para  # type: ignore[method-assign]
    hoje = _dt.now().date().isoformat()
    r = _asyncio.run(b.authorize_consultation(card_number="1", patient_name="P", procedure_codes=["40901300"],
                                              order_pdf=pdf, order_date=hoje, cid="Z01.4"))
    assert b.abertas == ["nova"] and "parou aqui" in " ".join(r["errors"])


def test_consulta_com_guia_recente_de_outra_consulta_tambem_para() -> None:
    """Outro código de consulta (1.01.01.xxx) conta como consulta: não pede outra."""
    b = _sem_portal([{"authorization": "7", "date": _dia(4)}], {"7": {"10101039"}})
    r = _asyncio.run(b.authorize_consultation(card_number="1", patient_name="P"))
    assert r["status"] == "NEEDS_PERSON" and b.abertas == []


def test_guia_recente_que_nao_abre_impede() -> None:
    b = _sem_portal([{"authorization": "7", "date": _dia(4)}])

    async def quebra(autorizacao: str) -> set[str]:
        raise RuntimeError("portal fora")

    b.guide_codes = quebra  # type: ignore[method-assign]
    r = _asyncio.run(b.authorize_consultation(card_number="1", patient_name="P"))
    assert r["status"] == "NEEDS_PERSON" and "sem ver os códigos" in r["denial_reason"] and b.abertas == []


def _mes_que_vem() -> str:
    d = _dt.now().date().replace(day=1)
    return (d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)).isoformat()[:7]


def test_psicologia_do_mes_ja_pedida_so_e_acompanhada(tmp_path) -> None:
    """Saúde Caixa, psicologia: uma guia por mês (50000470). Se a guia do mês já existe, só a acompanha."""
    mes = _mes_que_vem()
    dia = f"03/{mes[5:]}/{mes[:4]} 10:00:00"
    b = _sem_portal([{"authorization": "90000010", "date": dia}], {"90000010": {"50000470"}})
    lidas: list[str] = []

    async def busca(autorizacao: str, pdf_dest=None) -> dict:
        lidas.append(autorizacao)
        return {"status": "AUTHORIZED", "authorization": autorizacao, "guide_number": autorizacao, "steps": []}

    b.fetch_guide = busca  # type: ignore[method-assign]
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(b"%PDF-1.4 pedido")
    r = _asyncio.run(b.authorize_consultation(card_number="1", patient_name="P", procedure_codes=["50000470"], order_pdf=pdf,
                                              order_date=_dt.now().date().isoformat(), cid="F41", package_month=mes, sessions=4,
                                              session_code="50000470"))
    assert r["status"] == "AUTHORIZED" and lidas == ["90000010"] and b.abertas == []  # nenhuma guia nova
    assert "nada foi enviado" in r["steps"][0]


def test_psicologia_sem_guia_do_mes_pede_com_as_sessoes(tmp_path) -> None:
    mes = _mes_que_vem()
    b = _sem_portal([{"authorization": "90000011", "date": _dia(40)}], {"90000011": {"50000470"}})  # a do mês anterior
    vistos: dict = {}

    async def para(**kw):
        raise RuntimeError("parou aqui, depois da conferência")

    async def evento(**kw):
        vistos[kw["tuss_code"]] = kw["quantity"]

    b._fill_header = para  # type: ignore[method-assign]
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(b"%PDF-1.4 pedido")
    r = _asyncio.run(b.authorize_consultation(card_number="1", patient_name="P", procedure_codes=["50000470"], order_pdf=pdf,
                                              order_date=_dt.now().date().isoformat(), cid="F41", package_month=mes, sessions=4,
                                              session_code="50000470"))
    assert b.abertas == ["nova"] and any(f"Pacote de {mes[5:]}/{mes[:4]}: 4 sessões" in p for p in r["steps"])
