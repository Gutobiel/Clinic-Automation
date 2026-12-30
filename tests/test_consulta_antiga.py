"""Documento único 3.4: a consulta que ficou aberta de um dia anterior é finalizada, e começa uma nova. A de hoje não é tocada."""
from __future__ import annotations

from datetime import datetime

import pytest
from test_medical_orders import EM_USO
from test_pedido_ate_autorizacao import CPF, HOJE, drive, horario, igut, programa, respostas, settings, tela  # noqa: F401 - fixtures

from core.connectors.igut_orders import IgutOrderAssistant
from core.database.painel_store import PainelStore
from core.domain.order_approval import DailyApproval

CONV = pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])


async def roda(tela, settings, convenio: str, query: str):  # noqa: F811
    [plan] = EM_USO.orders(horario("US Transvaginal", conv=convenio))
    browser, page = await tela(f"?convenio={convenio}{query}")
    plan.medico = await IgutOrderAssistant(page).logged_doctor()
    return plan, page, await programa.run_list(browser, settings, "Asa Norte", [plan], approval=DailyApproval.of("Dr. Marcondes", [plan]))


@CONV
async def test_finaliza_a_antiga_comeca_uma_nova_e_registra(convenio, tela, drive, settings, igut, capsys) -> None:  # noqa: F811
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    igut.codes["777"] = [("40901300", "US - Transvaginal")]
    _, page, problemas = await roda(tela, settings, convenio, "&aberta&antiga&lembretes")
    dito = capsys.readouterr().out
    assert problemas == [] and [s["itens"] for s in igut.sent] == ["ECOGRAFIA TRANSVAGINAL"]
    assert igut.finished == 2  # a antiga e a nova
    [linha] = [x.strip() for x in dito.splitlines() if "Consulta antiga finalizada:" in x]
    assert "aberta desde 01/01/2020" in linha and f"{datetime.now():%d/%m/%Y}" in linha and "não foi mudado" in linha
    assert not await page.evaluate("window.emitiu || window.novo")


@CONV
async def test_consulta_aberta_hoje_por_outra_pessoa_nao_e_tocada(convenio, tela, drive, settings, igut) -> None:  # noqa: F811
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    _, page, problemas = await roda(tela, settings, convenio, "&aberta")
    [(_, motivo)] = problemas
    assert "alguém pode estar atendendo" in motivo and "Não mexi" in motivo
    assert (igut.sent, igut.finished, igut.autosaves) == ([], 0, 0)  # nem a gravação automática da consulta dela saiu
    await page.evaluate("fetch('/consultas/edit/9', {method: 'POST', body: new URLSearchParams({sozinho: 1})})")
    assert igut.autosaves == 1  # depois de sair, o iGUT volta ao normal


async def test_se_a_antiga_nao_fecha_nada_e_feito(tela, drive, settings, igut) -> None:  # noqa: F811
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    igut.closes = False
    _, _, problemas = await roda(tela, settings, "INAS - GDF", "&aberta&antiga")
    [(_, motivo)] = problemas
    assert "Não consegui finalizar a consulta antiga, de 01/01/2020" in motivo and igut.sent == []


def test_a_finalizacao_aparece_no_historico(tmp_path) -> None:
    store = PainelStore(str(tmp_path / "p.db"))
    store.log(HOJE.isoformat(), "Consulta antiga finalizada: ANA FICTICIA, aberta desde 01/12/2026")
    store.log(HOJE.isoformat(), "Outra coisa")
    [c] = store.passados(HOJE.isoformat())["consultas_finalizadas"]
    assert "aberta desde 01/12/2026" in c["texto"]
