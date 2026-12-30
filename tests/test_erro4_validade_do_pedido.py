"""Documento único (29/12/2026), erro 4: o pedido vale 60 dias no GDF e 30 no Saúde Caixa; o que não serve vira um pedido novo."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from test_medical_orders import EM_USO
from test_pedido_ate_autorizacao import HOJE, LINHAS, igut, respostas, settings, tela  # noqa: F401
from test_pedido_ate_autorizacao import horario, order_pdf, programa

from core.domain.order_validity import pedido_vale

CONVENIOS = {"GDF": ("INAS - GDF", 60), "CAIXA": ("SAUDE CAIXA", 30)}
D = date(2027, 1, 15)


@pytest.mark.parametrize("dias, emitido, serve", [
    (60, date(2026, 12, 11), True),  # caso real: 15/01 09:45, GDF, pedido de 11/12, bloqueado como vencido
    (30, date(2026, 12, 11), False), (30, date(2026, 12, 16), True), (30, date(2026, 12, 15), False), (60, date(2026, 11, 16), True), (60, date(2026, 11, 15), False)])
def test_prazo_de_cada_convenio(dias, emitido, serve) -> None:
    assert pedido_vale(emitido, date(2026, 12, 29), D, dias) is serve


def test_atendimento_longe_nao_faz_um_pedido_por_dia() -> None:
    hoje, longe = date(2026, 12, 29), date(2027, 2, 20)
    assert pedido_vale(date(2026, 12, 28), hoje, longe, 30)  # nem um feito hoje chegaria até lá: este serve
    assert not pedido_vale(date(2026, 11, 20), hoje, longe, 30)  # mas tem de valer no dia em que a guia é pedida


@pytest.mark.parametrize("nome", CONVENIOS)
def test_o_prazo_vem_das_regras_da_clinica(nome) -> None:
    conv, dias = CONVENIOS[nome]
    assert EM_USO.order_days(conv) == dias and EM_USO.order_days("POSTAL SAUDE") == 30


def linhas(emitido: date, cid: str = "Obs: CID: Z01.4") -> list[str]:
    return [*LINHAS[:2], "ECOGRAFIA TRANSVAGINAL", cid, f"Brasília, {emitido:%d/%m/%Y}"]


@pytest.fixture(params=list(CONVENIOS))
def eco(request, igut, monkeypatch):  # noqa: F811
    """Uma ecografia transvaginal daqui a 5 dias, no GDF e no Saúde Caixa."""
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    conv, dias = CONVENIOS[request.param]
    [plan] = EM_USO.orders({**horario("US Transvaginal", aid="850", conv=conv), "date": (HOJE + timedelta(days=5)).isoformat()})
    igut.slots["850"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789" if "GDF" in conv else "0045012345678901"}, "Paciente": {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}}
    igut.codes["850"] = [("40901300", "US - Transvaginal")]
    return plan, dias


async def confere(tela, settings, plan) -> str:  # noqa: F811
    browser, _ = await tela()
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    grupo, texto = out[plan.chave]
    assert grupo == "O PROGRAMA FARIA", out  # nunca vira problema
    return texto


async def test_dentro_do_prazo_usa_o_que_ja_existe(tela, settings, igut, eco) -> None:  # noqa: F811
    plan, dias = eco
    emitido = HOJE - timedelta(days=dias - 5)
    igut.save("61", order_pdf(linhas(emitido)), emitido)
    assert "usa o pedido que já existe" in await confere(tela, settings, plan)


async def test_vence_antes_do_atendimento_faz_um_novo_e_diz_por_que(tela, settings, igut, eco) -> None:  # noqa: F811
    plan, dias = eco
    emitido = HOJE - timedelta(days=dias - 4)
    igut.save("62", order_pdf(linhas(emitido)), emitido)
    texto = await confere(tela, settings, plan)
    assert "faz o pedido" in texto and f"vence em {emitido + timedelta(days=dias):%d/%m/%Y}, antes do atendimento" in texto


@pytest.mark.parametrize("codigo, usado", [("40901300", True), ("10101012", False)])
async def test_pedido_ja_usado_em_outro_atendimento_nao_serve(tela, settings, igut, eco, codigo, usado) -> None:  # noqa: F811
    """A ecografia feita dias atrás gastou o pedido; a consulta em que o médico o escreveu, não."""
    plan, _ = eco
    emitido = HOJE - timedelta(days=9)
    igut.save("63", order_pdf(linhas(emitido)), emitido)
    igut.appointments[2] = [{**plan.appointment, "appointment_id": "700", "date": (HOJE - timedelta(days=7)).isoformat(), "status": "2"}]
    igut.codes["700"] = [(codigo, "x")]
    texto = await confere(tela, settings, plan)
    assert (f"já foi usado no atendimento de {HOJE - timedelta(days=7):%d/%m/%Y}" in texto) is usado
    assert ("faz o pedido" in texto) is usado


async def test_pdf_sem_o_cid_faz_um_novo(tela, settings, igut, eco) -> None:  # noqa: F811
    plan, _ = eco
    igut.save("64", order_pdf(linhas(HOJE, "Obs:")), HOJE)
    texto = await confere(tela, settings, plan)
    assert "faz o pedido" in texto and "não bate com este atendimento" in texto and "Z01.4" in texto


async def test_o_que_o_programa_guardou_e_venceu_e_refeito(settings, respostas, eco) -> None:  # noqa: F811
    plan, dias = eco
    velho = HOJE - timedelta(days=dias + 1)
    programa.mark(plan.chave, assinado_em=velho.isoformat(), pdf="velho.pdf", igut="EXAMES/9")
    programa.drop_expired(settings, [plan])
    done = json.loads(programa.DONE_FILE.read_text(encoding="utf-8"))
    assert plan.chave not in done and [v["igut"] for v in done.values()] == ["EXAMES/9"]  # guardado, para não ser usado de novo
    programa.mark(plan.chave, assinado_em=HOJE.isoformat(), pdf="novo.pdf")
    programa.drop_expired(settings, [plan])
    assert programa.load_done()[plan.chave]["pdf"] == "novo.pdf"
