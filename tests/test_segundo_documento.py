"""Terapia e nutrição vão só com o Relatório, desde que ele traga o nome do procedimento e o CID (resposta da equipe em 30/12/2026).

Antes o sistema esperava um segundo documento em Exames e deixava todas com uma pessoa.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from test_medical_orders import EM_USO, appt
from test_pedido_ate_autorizacao import programa

from core.config.settings import AppSettings
from core.domain.medical_order_catalog import PREPARAR

DOIS = pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
# Trechos dos relatórios que o médico já assinou e os dois convênios autorizaram (out. a dez/2026), sem dados de ninguém.
TERAPIAS = pytest.mark.parametrize(("tipo", "especialidade", "textos"), [
    ("Consulta 30 MIN", "Nutricionista", ["SOLICITO: - Acompanhamento Nutricional - Avaliação da Composição Corporal por Bioimpedância CID: E63.9"]),
    ("SESSAO DE FONOAUDIOLOGIA", "Fonoaudiólogo", ["SOLICITO: -ACOMPANHAMENTO COM FONOAUDIOLOGIA -LASER POR SESSÃO 04 Sessões CID: P925 , N 640",
                                                   "SOLICITO: - 4 Sessão Individual Ambulatorial De Fonoaudiologia CID: P925 , N 640"]),
    ("FISIOTERAPIA PELVICA", "Fisioterapeuta", ["Justifica-se a realização dos seguintes procedimentos: Avaliação de RPG/Fisioterapia: avaliação funcional.",
                                                "A consulta ambulatorial em fisioterapia é necessária. A eletroestimulação é utilizada como recurso."]),
    ("PSICOTERAPIA", "Psicólogo", ["Encaminho paciente para acompanhamento com psicólogo 1- Sessão de terapia ------ 4 sessões CID: F41", "- 4 Sessão de psicologia CID: F41"]),
])


@DOIS
@TERAPIAS
def test_relatorio_com_o_procedimento_basta(convenio: str, tipo: str, especialidade: str, textos: list[str]) -> None:
    plan = EM_USO.plan(appt(tipo, esp=especialidade, conv=convenio))
    assert plan.decisao == PREPARAR and plan.relatorio and plan.relatorio.procedimento
    assert [plan.relatorio.sem_procedimento(t) for t in textos] == [""] * len(textos)
    assert "nome do procedimento" in plan.relatorio.sem_procedimento("Encaminho a paciente para acompanhamento. CID: F41")


@DOIS
@TERAPIAS
async def test_na_lista_do_dia_o_sistema_faz(monkeypatch, convenio: str, tipo: str, especialidade: str, textos: list[str]) -> None:
    dia = (date.today() + timedelta(days=5)).isoformat()
    slot = {**appt(tipo, esp=especialidade, conv=convenio), "date": dia, "status_avulso": ""}

    async def agenda(*_):
        return [slot]

    async def nada(*_):
        return None

    monkeypatch.setattr(programa.MedicalOrderCatalog, "load", staticmethod(lambda *_: EM_USO))
    monkeypatch.setattr(programa.IgutApiConnector, "is_configured", lambda _: True)
    monkeypatch.setattr(programa, "load_agenda", agenda)
    monkeypatch.setattr(programa, "cdp_ready", lambda: False)
    for nome in ("read_codes", "learned_codes", "monthly_packages", "follow_last_guides", "mark_returns"):
        monkeypatch.setattr(programa, nome, nada)
    [plan] = await programa.plans_of_day(AppSettings(), dia)
    assert plan.decisao == PREPARAR, plan.motivo
