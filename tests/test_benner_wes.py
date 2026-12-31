"""Testes unitários do conector Benner WES (sem abrir navegador)."""
from __future__ import annotations

import pytest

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

from core.connectors.benner_wes import BennerNeedsPersonError, BennerWesConnector, BennerWesError, GUIA_RECENTE_DIAS  # noqa: E402


def _sem_portal(guias: list[dict], codigos: dict[str, set[str]] | None = None) -> BennerWesConnector:
    """Sem portal: a lista de guias da paciente e, para cada guia, os códigos da aba Resumo (padrão: consulta)."""
    b = BennerWesConnector(dry_run=False, username="u", password="p")
    abertas: list[str] = []

    async def lista(nome: str) -> list[dict]:
        return guias

    async def eventos(autorizacao: str, href: str = "") -> set[str]:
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


def _abre_guia(guias: list[dict], codigos: dict[str, set[str]] | None = None, situacao: str = "Fechada", evento: str = "Autorizado"):
    b = _sem_portal(guias, codigos)
    b.links = []  # type: ignore[attr-defined]

    async def abre(autorizacao: str, href: str = "") -> None:
        b.links.append((autorizacao, href))

    async def corpo() -> str:
        return f"Autorização\n{b.links[-1][0]}\nSituação\n{situacao}\nEventos Solicitados\nExame 1 {evento}\n"

    b.open_guide, b._body_text = abre, corpo  # type: ignore[method-assign]
    return b


DA_PACIENTE = [{"authorization": "95000001", "guide_number": "700001", "date": "01/12/2026 10:00:00", "href": "/guia/1"}]


@pytest.mark.parametrize("numero", ["95000001", "700001", "0700001"])  # a equipe digita a autorização ou o número da guia
def test_guia_da_equipe_e_achada_na_lista_da_paciente(numero: str) -> None:
    b = _abre_guia(DA_PACIENTE, {"95000001": {"41401514"}})
    r = _asyncio.run(b.fetch_guide(numero, patient_name="PACIENTE TESTE", codes=("41401514",)))
    assert r["status"] == "AUTHORIZED" and b.links == [("95000001", "/guia/1")], r


@pytest.mark.parametrize(("numero", "codigos", "motivo"), [
    ("95999999", ("41401514",), "não está na lista de guias desta paciente"),
    ("95000001", ("40901297",), "é de outro procedimento (não tem 40901297)"),
])
def test_guia_da_equipe_de_outra_paciente_ou_exame_vai_para_uma_pessoa(numero: str, codigos: tuple, motivo: str) -> None:
    b = _abre_guia(DA_PACIENTE, {"95000001": {"41401514"}})
    r = _asyncio.run(b.fetch_guide(numero, patient_name="PACIENTE TESTE", codes=codigos))
    assert r["status"] == "NEEDS_PERSON" and motivo in r["denial_reason"] and b.links == [] and b.abertas == [], r


def test_guia_cancelada_nao_fica_em_analise_para_sempre() -> None:
    b = _abre_guia(DA_PACIENTE, situacao="Cancelada", evento="-")
    r = _asyncio.run(b.fetch_guide("95000001"))
    assert r["status"] == "NEEDS_PERSON" and "está cancelada no Saúde Caixa" in r["denial_reason"], r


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

    async def quebra(autorizacao: str, href: str = "") -> set[str]:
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


# ---------------------------------------------------------------- abrir a guia pelo link da lista

LISTA_DO_PORTAL = """<table>
<tr><td><a href="/Guia/1?k=a"><i></i></a></td><td>90000001</td><td>90000001</td><td>10/12/2026 09:00</td><td>ANA FICTICIA</td></tr>
<tr><td></td><td>90000002</td><td>90000002</td><td>11/12/2026 09:00</td><td>ANA FICTICIA</td></tr></table>"""


async def _nada(*_, **__) -> None:
    return None


async def test_a_lista_de_guias_traz_o_link_de_cada_uma(monkeypatch) -> None:
    from playwright.async_api import async_playwright

    b = BennerWesConnector(dry_run=False, username="u", password="p")
    for nome in ("_goto_guia_list", "_search_guia_list", "_wait"):
        monkeypatch.setattr(b, nome, _nada)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        b._benner = await browser.new_page()
        await b._benner.set_content(LISTA_DO_PORTAL)
        guias = await b.find_guides_by_patient("ANA FICTICIA")
        await browser.close()
    assert [(g["authorization"], g["href"]) for g in guias] == [("90000001", "/Guia/1?k=a"), ("90000002", "")]


@pytest.mark.parametrize(("no_igut", "no_portal"), [
    ("ANA LÚCIA FICTÍCIA CONCEIÇÃO", "ANA LUCIA FICTICIA CONCEICAO"), ("Ana Lucia  Ficticia", "ANA LUCIA FICTICIA"), ("ANA LUCIA FICTICIA", "ANA LÚCIA FICTÍCIA"),
])
async def test_nome_com_acento_acha_as_guias_da_paciente(monkeypatch, no_igut: str, no_portal: str) -> None:
    """Caso real (29/12/2026, 18/01 às 10:00): o iGUT tem o nome com acento, e o portal sem. O sistema dizia "portal lento"."""
    from playwright.async_api import async_playwright

    b = BennerWesConnector(dry_run=False, username="u", password="p")
    buscas: list[str] = []

    async def busca(term: str) -> None:
        buscas.append(term)

    for nome in ("_goto_guia_list", "_wait"):
        monkeypatch.setattr(b, nome, _nada)
    monkeypatch.setattr(b, "_search_guia_list", busca)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        b._benner = await browser.new_page()
        await b._benner.set_content(LISTA_DO_PORTAL.replace("ANA FICTICIA", no_portal))
        assert [g["authorization"] for g in await b.find_guides_by_patient(no_igut)] == ["90000001", "90000002"]
        assert buscas == [no_igut]
        # A busca com acento não trouxe nada: tenta sem acento antes de dizer que não há guia.
        await b._benner.set_content("<table><tr><td>Nenhum registro foi encontrado.</td></tr></table>")
        buscas.clear()
        assert await b.find_guides_by_patient("ANA LÚCIA FICTÍCIA") == [] and buscas == ["ANA LÚCIA FICTÍCIA", "ANA LUCIA FICTICIA"]
        buscas.clear()
        assert await b.find_guides_by_patient("ANA FICTICIA") == [] and buscas == ["ANA FICTICIA"]
        # Outra pessoa na lista continua não valendo.
        await b._benner.set_content(LISTA_DO_PORTAL)
        assert await b._list_ready("ANA LÚCIA FICTÍCIA", seconds=3) is False
        await browser.close()


@pytest.mark.parametrize(("href", "paginas", "pela_lista"), [
    ("/Guia/1?k=a", {"/Guia/1?k=a": "Autorização 90000001 Situação Aberta"}, False),
    ("/Guia/1?k=a", {"/Guia/1?k=a": "Autorização 90000099"}, True),  # abriu a guia de outra pessoa: não lê, procura na lista
    ("/Guia/1?k=a", {}, True),  # o link não abriu
    ("", {}, True),
    ("#", {}, True),
])
async def test_abre_pelo_link_so_se_a_pagina_for_a_da_guia(monkeypatch, href: str, paginas: dict, pela_lista: bool) -> None:
    b = BennerWesConnector(dry_run=False, username="u", password="p")
    passos: list[str] = []

    class Pagina:
        texto = ""

        async def goto(self, url: str, **_) -> None:
            caminho = next((p for p in [*paginas, "/pela-lista"] if url.endswith(p)), "")
            if not caminho:
                raise TimeoutError
            self.texto = paginas.get(caminho, "Autorização 90000001")

        async def evaluate(self, *_) -> str:
            return "/pela-lista"

    async def corpo() -> str:
        return b._benner.texto

    async def lista() -> None:
        passos.append("lista")

    b._benner = Pagina()
    monkeypatch.setattr(b, "_wait", _nada)
    monkeypatch.setattr(b, "_body_text", corpo)
    monkeypatch.setattr(b, "_goto_guia_list", lista)
    monkeypatch.setattr(b, "_search_guia_list", _nada)
    await b.open_guide("90000001", href)
    assert (passos == ["lista"]) is pela_lista and "90000001" in b._benner.texto

def test_caixa_le_o_codigo_de_pacote_que_vem_sem_pontos() -> None:
    """A guia de fisioterapia antiga mostra 'Evento 86010379 - PACOTE ...', sem pontos. O número da guia, também de 8 dígitos, não é código."""
    b = BennerWesConnector(dry_run=False, username="u", password="p")
    corpos = {
        "91000001": "Autorização 91000001 Situação da Autorização Autorizada EVENTOS SOLICITADOS 1 Evento 86010379 - PACOTE SESSÃO FISIOTERAPIA Quantidade 10",
        "95000002": "Autorização 95000002 EVENTOS SOLICITADOS 1 Evento 5.00.00.233 - SESSÃO Quantidade 4 2 Evento 1.01.01.012 - CONSULTA Quantidade 1",
    }
    agora: list[str] = []

    async def abre(numero: str, href: str = "") -> None:
        agora[:] = [numero]

    async def corpo() -> str:
        return corpos[agora[0]]

    class SemAba:  # a página de mentira não tem a aba Resumo para clicar
        first = property(lambda self: self)

        def get_by_role(self, *_: object, **__: object) -> "SemAba":
            return self

        async def count(self) -> int:
            return 0

    async def nada(_s: float) -> None: ...

    b.open_guide, b._body_text, b._wait, b._benner = abre, corpo, nada, SemAba()  # type: ignore[assignment,method-assign]
    assert _asyncio.run(b.guide_codes("91000001")) == {"86010379"}
    assert _asyncio.run(b.guide_codes("95000002")) == {"50000233", "10101012"}

# A aba Resumo, com o texto das telas reais de 29/12/2026 e números inventados.
PRINCIPAL = "Autorização\n{n}\nSituação\nAberta\nSituação da validação da autorização\nAberta\nData de validade\n28/04/2027\nTipo Atendimento\nExames\n"
EVENTO = ("EVENTOS SOLICITADOS\n1\nEvento\t4.09.01.300 - US - Transvaginal\nQuantidade\t1\nSituação\t{sol}\nEVENTOS GERADOS\n1\n"
          "Evento\t4.09.01.300 - US - Transvaginal\nSituação\t{ger}\nNEGAÇÕES\n1\nEVENTO ULTRAPASSOU A QUANTIDADE PARA O PRAZO INTERVALAR\nSituação\t{neg}\n")
RESUMO_AUTORIZADA = "Autorização\t{n}\nSituação da Autorização\tAutorizada\n" + EVENTO.format(sol="Autorizado", ger="Autorizado", neg="Revertida")
RESUMO_DOCUMENTOS = (
    "Autorização\t{n}\nSituação da Autorização\tAguardando documentação do prestador\n"
    + EVENTO.format(sol="Aguardando documentação do prestador", ger="Negado", neg="Pendente")
    + "ANOTAÇÕES ADMINISTRATIVAS\n1\nAnotação\tAguardando documentação do prestador\nData\t28/12/2026 17:04\nUsuário\tp000001\nTexto\tInformamos que sua "
      "solicitação possui pendência documental.\nDOCUMENTOS NECESSÁRIOS:\n- Pedido médico com indicação clínica e CID.\nFUNDAMENTAÇÃO\nPrazo: 2 dias úteis para envio.\n")
RESUMO_ANALISE = "Autorização\t{n}\nSituação da Autorização\tEm análise\n" + EVENTO.format(sol="Em análise", ger="Negado", neg="Pendente")


def _guia_aberta(resumo: str):
    """A tela principal diz só "Aberta"; a resposta do convênio está na aba Resumo."""
    b = BennerWesConnector(dry_run=False, username="u", password="p")
    b.tela = ""  # type: ignore[attr-defined]

    async def principal(numero: str, href: str = "") -> None:
        b.tela = PRINCIPAL.format(n=numero)

    async def aba(numero: str, href: str = "") -> set[str]:
        b.tela = resumo.replace("{n}", numero)
        return {"40901300"}

    async def corpo() -> str:
        return b.tela

    async def pdf(numero: str, destino) -> str:
        assert b.tela.startswith("Autorização\n"), "o Imprimir é da tela principal"
        return str(destino)

    async def foto(_nome: str) -> str:
        return "foto.png"

    b.open_guide, b.guide_codes, b._body_text, b._download_print, b._screenshot = principal, aba, corpo, pdf, foto  # type: ignore[method-assign]
    return b


def test_exame_autorizado_pela_auditoria_nao_fica_em_analise_para_sempre(tmp_path) -> None:
    r = _asyncio.run(_guia_aberta(RESUMO_AUTORIZADA).fetch_guide("95000001", tmp_path / "guia.pdf"))
    assert (r["status"], r["guide_number"], r["validity_date"]) == ("AUTHORIZED", "95000001", "28/04/2027") and r["pdf_path"].endswith("guia.pdf"), r


def test_convenio_pediu_documentos_uma_pessoa_recebe_o_que_falta_e_o_prazo(tmp_path) -> None:
    r = _asyncio.run(_guia_aberta(RESUMO_DOCUMENTOS).fetch_guide("95000001", tmp_path / "guia.pdf"))
    assert r["status"] == "NEEDS_PERSON" and "pdf_path" not in r, r
    for parte in ("28/12/2026 às 17:04", "prazo: 2 dias úteis", "Pedido médico com indicação clínica e CID", "o sistema não pede outra"):
        assert parte in r["denial_reason"], r["denial_reason"]


def test_exame_em_analise_nao_vira_negado() -> None:
    r = _asyncio.run(_guia_aberta(RESUMO_ANALISE).fetch_guide("95000001"))
    assert r["status"] == "IN_ANALYSIS" and r["denial_reason"] == "", r


@pytest.mark.parametrize(("resumo", "situacao"), [
    (RESUMO_AUTORIZADA, "autorizada"), (RESUMO_DOCUMENTOS, "esperando documentos da clínica"), (RESUMO_ANALISE, "em análise"),
])
def test_situacao_da_guia_pela_aba_resumo(resumo: str, situacao: str) -> None:
    from core.connectors.benner_wes import benner_situation
    assert benner_situation(parse_authorization_result(resumo.replace("{n}", "95000001"))) == situacao


# ---------------------------------------------------------------- a janela de pesquisa, como no portal real (30/12/2026)

def _janela(campo: str, linhas: list[tuple[str, str]]) -> str:
    """Tabelas dentro de tabelas, "Cancelar" como primeiro link, e name="fcsFld" só na primeira linha."""
    corpo = "".join(f"<tr><td><a href='#' {'name=fcsFld' if n == 0 else ''} onclick='lkp_ok(this); return false;'>{d}</a></td><td>{c}</td></tr>"
                    for n, (d, c) in enumerate(linhas))
    return ("<script>function lkp_cancel(){window.close()} function lkp_ok(a){window.opener.document.getElementsByName('" + campo + "')[0].value=a.innerText;window.close()}"
            "</script><table><tr><td><table><tr><td><input name='srch'><input type='image'></td></tr>"
            "<tr><td><a href='#' onclick='lkp_cancel(); return false;'>Cancelar</a></td></tr><tr><td><table>"
            f"<tr><td><a href='#'>Descrição</a></td><td><a href='#'>Código</a></td></tr>{corpo}</table></td></tr></table></td></tr></table>")


JANELAS = {
    "CID": [("Deficiência nutricional", "E63.0"), ("Deficiência nutricional não especificada", "E63.9")],
    "EVENTO": [("Consulta com nutricionista", "5.00.00.560")],
    "CODIGOTABELA": [("Outras Tabelas", "00"), ("Terminologia Unificada (TUSS)", "22")],
    "TIPOATENDIMENTO": [("Consulta", "4"), ("Exames", "23"), ("Outras Terapias", "3")],
    "TIPODOCUMENTO": [("LAUDO", "1"), ("SOLICITAÇÃO MÉDICA", "2")],
}
PAGINAS = {
    "guia": "<a href='/quimio'>Inserir Anexos - Quimioterapia</a> <a href='/anexo'>Inserir anexos</a> <a href='#'>Validar</a>",
    "quimio": "<p>Peso Beneficiário</p>",
    "so-quimio": "<a href='/quimio'>Inserir Anexos - Quimioterapia</a>",
    "anexo": "<input name='TIPODOCUMENTO'><img id='TIPODOCUMENTO_btn' width=9 height=9 onclick=\"window.open('/TIPODOCUMENTO')\"><span id='nome'></span>"
             "<img id='ANEXO_btn' width=9 height=9 onclick=\"window.open('/arquivo')\"><a href='/guia'>Salvar</a>",
    "arquivo": "<input type='file' name='arquivo'><input type='button' value='Enviar' onclick=\"window.opener.document.getElementById('nome').innerText="
               "document.getElementsByName('arquivo')[0].files[0].name;window.close()\">",
}


@pytest.fixture
async def tela_do_portal(monkeypatch):
    from playwright.async_api import async_playwright

    b = BennerWesConnector(dry_run=False, username="u", password="p")
    campos = "".join(f"<input name='{c}'><img id='{c}_btn' width=9 height=9 onclick=\"window.open('/{c}')\">" for c in JANELAS)

    async def responde(route) -> None:
        campo = route.request.url.rsplit("/", 1)[-1]
        corpo = _janela(campo, JANELAS[campo]) if campo in JANELAS else PAGINAS.get(campo, campos)
        await route.fulfill(content_type="text/html; charset=utf-8", body=f"<html><body>{corpo}</body></html>")

    monkeypatch.setattr(b, "_wait", _nada)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        b._context = await browser.new_context()
        await b._context.route("**/*", responde)
        b._benner = await b._context.new_page()
        await b._benner.goto("https://portal.ficticio/")
        yield b
        await browser.close()


async def test_janela_escolhe_a_linha_certa_e_nunca_o_cancelar(tela_do_portal) -> None:
    b = tela_do_portal
    valor = b._benner.locator
    await b._lookup_row("CID_btn", "E63.9", label="CID")
    assert await valor("[name=CID]").input_value() == "Deficiência nutricional não especificada"
    await b._lookup_row("EVENTO_btn", "50000560", label="EVENTO")
    assert await valor("[name=EVENTO]").input_value() == "Consulta com nutricionista"
    # Só a primeira linha tem name="fcsFld": antes, qualquer outra opção era impossível de escolher.
    await b._lookup("TIPOATENDIMENTO_btn", exact="Outras Terapias", require_match=True)
    assert await valor("[name=TIPOATENDIMENTO]").input_value() == "Outras Terapias"
    with pytest.raises(BennerNeedsPersonError, match="E66"):
        await b._lookup_row("CID_btn", "E66", label="CID")


async def test_campo_que_ficou_vazio_ou_evento_recusado_para_na_hora(tela_do_portal) -> None:
    b = tela_do_portal
    await b._benner.evaluate("() => { const c = document.getElementsByName('CID')[0]; Object.defineProperty(c, 'value', {get: () => '', set: () => {}}); }")
    with pytest.raises(BennerWesError, match="continuou vazio"):
        await b._lookup_row("CID_btn", "E63.9", label="CID")
    await b._benner.set_content("<p>Verifique mensagens nos campos</p><div>Evento</div><div>Campo obrigatório</div>")
    assert await b._refused_fields() == "Evento Campo obrigatório"
    await b._benner.set_content("<p>Operação concluída</p>")
    assert await b._refused_fields() == ""


async def test_anexa_o_pedido_no_lugar_certo_e_nao_em_quimioterapia(tela_do_portal, tmp_path) -> None:
    b = tela_do_portal
    pdf = tmp_path / "2026-12-30_pedido_medico.pdf"
    pdf.write_bytes(b"%PDF-1.4 ficticio")
    await b._benner.goto("https://portal.ficticio/guia")
    await b._attach_order(pdf)
    assert b._benner.url.endswith("/guia")
    await b._benner.goto("https://portal.ficticio/so-quimio")
    with pytest.raises(BennerWesError, match="Quimioterapia"):  # sem o botão certo, para e diz quais viu
        await b._attach_order(pdf)


RESUMO_NUTRICAO = """Autorização 95000001
Situação da Autorização {geral}
EVENTOS SOLICITADOS
1 Evento 4.13.01.048 - Bioimpedanciometria (ambulatorial) exame
 Situação {bio}
2 Evento 5.00.00.560 - Consulta ambulatorial por nutricionista
 Situação Autorizado
"""


@pytest.mark.parametrize(("resumo", "esperado"), [
    (RESUMO_NUTRICAO.format(geral="Em análise", bio="Em análise"), "IN_ANALYSIS"),  # caso real de 30/12/2026
    (RESUMO_NUTRICAO.format(geral="Autorizada", bio="Autorizado"), "AUTHORIZED"),
    (RESUMO_NUTRICAO.format(geral="Autorizada", bio="Negado"), "NEEDS_PERSON"),
    ("A página não carregou", "IN_ANALYSIS"),  # sem ler o Resumo, nunca diz "autorizada"
])
async def test_so_diz_autorizada_depois_de_ver_cada_codigo_no_resumo(monkeypatch, resumo, esperado) -> None:
    b = BennerWesConnector(dry_run=False, username="u", password="p")
    tela = {"agora": ""}

    async def abre(_n, _href="") -> str:
        tela["agora"] = "Autorização\n95000001\nSituação\nAberta\nData de validade\n29/04/2027\n"
        return ""

    async def codigos(_n, _href="") -> set[str]:
        tela["agora"] = resumo
        return set()

    async def corpo() -> str:
        return tela["agora"]

    for nome, falso in (("open_guide", abre), ("guide_codes", codigos), ("_body_text", corpo)):
        monkeypatch.setattr(b, nome, falso)
    dito = {"status": "AUTHORIZED", "authorization": "95000001", "guide_number": "95000001", "event_situation": "Autorizado",
            "partial": False, "awaiting_documents": False, "denial_reason": "", "auth_password": "", "validity_date": "", "value": ""}
    r = await b._confirm_answer(dito)
    assert (r["status"], r["validity_date"], r["guide_number"]) == (esperado, "29/04/2027", "95000001")
    assert await b._confirm_answer({**dito, "status": "DENIED"}) == {**dito, "status": "DENIED"}  # só a "autorizada" precisa de prova


async def test_busca_lenta_espera_e_avisa_sem_pausar_o_convenio(monkeypatch) -> None:
    """Caso real (30/12/2026): a busca de guias passou de 30 segundos, e a tela mostrava o erro interno do navegador."""
    from types import SimpleNamespace

    from playwright.async_api import TimeoutError as PlaywrightTimeout

    from core.connectors.benner_wes import BennerPortalInstabilityError

    esperas: list[int] = []

    class Campo:
        async def fill(self, _term: str) -> None:
            return None

        async def press(self, _key: str, timeout: int = 30_000) -> None:
            esperas.append(timeout)
            raise PlaywrightTimeout("Locator.press: Timeout exceeded.\nCall log:")

    b = BennerWesConnector(dry_run=False, username="u", password="p")
    b._benner = SimpleNamespace(locator=lambda _s: SimpleNamespace(first=Campo()))
    monkeypatch.setattr(b, "_wait", _nada)
    with pytest.raises(BennerWesError, match="Tente de novo em alguns minutos") as erro:
        await b._search_guia_list("ANA FICTICIA")
    assert esperas == [90_000] and "Call log" not in str(erro.value)
    assert not isinstance(erro.value, BennerPortalInstabilityError)  # esse pausaria o convênio inteiro por horas
