"""Terapia e nutrição precisam de dois documentos: o relatório e um pedido com CID em Exames (documento único de 29/12/2026, 4.4).

O modelo desse pedido não existe no iGUT. Até o médico conferir o texto, o sistema não pede a guia só com o relatório.
"""
from __future__ import annotations

import copy
from datetime import date, timedelta

import pytest
from test_medical_orders import EM_USO, appt
from test_pedido_ate_autorizacao import programa

from core.config.settings import AppSettings
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, MedicalOrderCatalog

DOIS = pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
TERAPIAS = pytest.mark.parametrize(("tipo", "especialidade", "nome"), [
    ("Consulta 30 MIN", "Nutricionista", "Nutrição"), ("SESSAO DE FONOAUDIOLOGIA", "Fonoaudiólogo", "Fonoaudiologia"),
    ("FISIOTERAPIA PELVICA", "Fisioterapeuta", "Fisioterapia"), ("PSICOTERAPIA", "Psicólogo", "Psicologia"),
])


def conferido(sim: bool) -> MedicalOrderCatalog:
    dados = copy.deepcopy(EM_USO.data)
    dados["segundo_documento"]["conferido_pelo_medico"] = sim
    return MedicalOrderCatalog(dados)


@DOIS
@TERAPIAS
def test_sem_o_modelo_conferido_diz_o_que_falta(convenio: str, tipo: str, especialidade: str, nome: str) -> None:
    plan = EM_USO.plan(appt(tipo, esp=especialidade, conv=convenio))
    motivo = conferido(False).second_document(plan)
    assert motivo.startswith(nome) and "dois documentos" in motivo and "médico confere" in motivo
    assert conferido(True).second_document(plan) == ""


@DOIS
@pytest.mark.parametrize(("tipo", "especialidade"), [("TRIAGEM", "Ginecologista"), ("US Transvaginal", "Ginecologista"), ("Consulta - 20 min", "Ginecologista")])
def test_exame_triagem_e_consulta_medica_nao_mudam(convenio: str, tipo: str, especialidade: str) -> None:
    assert conferido(False).second_document(EM_USO.plan(appt(tipo, esp=especialidade, conv=convenio))) == ""


@DOIS
@pytest.mark.parametrize(("sim", "estado", "decisao"), [
    (False, "", CONFERIR), (True, "", PREPARAR), (False, "Autorizado", PREPARAR), (False, "Em Análise", PREPARAR)])
async def test_na_lista_do_dia(monkeypatch, convenio: str, sim: bool, estado: str, decisao: str) -> None:
    """Guia que a equipe já pediu segue: o sistema só confere ou acompanha. A nova espera o segundo documento."""
    dia = (date.today() + timedelta(days=5)).isoformat()
    slot = {**appt("Consulta 30 MIN", esp="Nutricionista", conv=convenio), "date": dia, "status_avulso": estado}

    async def agenda(*_):
        return [slot]

    async def nada(*_):
        return None

    monkeypatch.setattr(programa.MedicalOrderCatalog, "load", staticmethod(lambda *_: conferido(sim)))
    monkeypatch.setattr(programa.IgutApiConnector, "is_configured", lambda _: True)
    monkeypatch.setattr(programa, "load_agenda", agenda)
    for nome in ("read_codes", "learned_codes", "monthly_packages", "follow_last_guides", "mark_returns"):
        monkeypatch.setattr(programa, nome, nada)
    [plan] = await programa.plans_of_day(AppSettings(), dia)
    assert plan.decisao == decisao, plan.motivo
    assert ("dois documentos" in plan.motivo) is (decisao == CONFERIR)
