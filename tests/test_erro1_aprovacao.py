"""Documento único (29/12/2026), erro 1: a aprovação cobre todos os pedidos da tela, de todos os dias, no GDF e no Saúde Caixa."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_medical_orders import EM_USO, appt
from test_painel import AMANHA, AutomacaoFalsa, cpf, entrar, esperar, situacao

from core.api.app import create_app
from core.api.painel import Painel
from core.config.settings import AppSettings
from core.domain.order_approval import DailyApproval
from core.orchestrator.runner import GuideOrchestrator

DEPOIS = (date.today() + timedelta(days=2)).isoformat()
CONVENIOS = ["INAS - GDF", "SAUDE CAIXA"]


def planos(dia: str, conv: str) -> list:
    """ANA: pedido novo. BETE: a conferência acha que dá para usar um pedido já assinado. CORA: só consulta. DUDA: para uma pessoa."""
    out = []
    for n, (nome, tipo) in enumerate([("ANA FICTICIA", "Triagem"), ("BETE FICTICIA", "US Transvaginal"), ("CORA FICTICIA", "Consulta - 20 min"), ("DUDA FICTICIA", "Exame qualquer")]):
        slot = {**appt(tipo, conv=conv, aid=f"{dia[-2:]}{n}"), "date": dia, "time": f"09:{n:02d}"}
        slot["patient"] = {"id": f"{dia[-2:]}{n}", "name": nome, "cpf": cpf(n + int(dia[-2:]) * 10), "phone": ""}
        out += EM_USO.orders(slot)
    return out


class Automacao(AutomacaoFalsa):
    def __init__(self, conv: str) -> None:
        super().__init__()
        self.conv, self.muda = conv, None

    async def lista(self, dia: str) -> list:
        plans = planos(dia, self.conv)
        return self.muda(plans) if self.muda else plans

    async def conferir(self, plans: list) -> dict:
        def fala(p) -> tuple[str, str]:
            nome = p.appointment["patient"]["name"]
            if p.decisao == "CONFERIR":
                return "PARA UMA PESSOA", p.motivo
            if nome == "BETE FICTICIA":
                return "O PROGRAMA FARIA", "usa o pedido que já existe; pede a guia"
            return "O PROGRAMA FARIA", f"faz o pedido ({p.resumo()}); pede a guia" if p.decisao == "PREPARAR" else "pede a guia da consulta, sem pedido médico"
        return {p.chave: fala(p) for p in plans}

    async def processar(self, plans: list, approval, renew: set) -> dict:
        out = {}
        for p in plans:
            why = (approval or DailyApproval.nenhuma()).why_not(p, date.today()) if p.decisao == "PREPARAR" else ""
            out[p.chave] = {"situacao": "sem_aprovacao", "mensagem": why} if why else {"situacao": "autorizada", "mensagem": "ok", "guia": "1"}
            self.feitos.append(p.chave)
        return out


@pytest.fixture(params=CONVENIOS)
def painel(request, tmp_path, monkeypatch):
    monkeypatch.setenv("PAINEL_SENHA_MEDICO", "senha-do-medico")
    monkeypatch.setenv("PAINEL_SENHA_EQUIPE", "senha-da-equipe")
    settings = AppSettings(db_path=str(tmp_path / "jobs.db"), downloads_dir=str(tmp_path / "baixados"))
    falsa = Automacao(request.param)
    central = Painel(settings, falsa, medico="DR. FICTICIO")
    with TestClient(create_app(settings, GuideOrchestrator(settings), central)) as cliente:
        entrar(cliente, "medico")
        yield cliente, falsa, central


def preparar(cliente: TestClient, dias: list[str]) -> None:
    assert cliente.post("/painel/api/lista/carregar", json={"dias": dias}).status_code == 200
    assert cliente.post("/painel/api/lista/conferir", json={"dias": dias}).status_code == 200


def de(cliente: TestClient, dias: list[str]) -> dict:
    return cliente.get(f"/painel/api/situacao?dias={','.join(dias)}").json()


def test_aprova_todos_os_dias_inclusive_quem_usaria_um_pedido_antigo(painel) -> None:
    """Caso real: 5 pedidos de 04, 13 e 20/01 iam reaproveitar um pedido antigo e ficaram fora da aprovação."""
    cliente, falsa, _ = painel
    preparar(cliente, [AMANHA, DEPOIS])
    antes = de(cliente, [AMANHA, DEPOIS])["cobertura"]
    assert (antes["aprovados"], antes["total"], len(antes["faltam"])) == (0, 4, 4)
    assert {f["paciente"] for f in antes["fora"]} == {"DUDA FICTICIA"} and all(f["motivo"] for f in antes["fora"])
    r = cliente.post("/painel/api/lista/aprovar", json={"dias": [AMANHA, DEPOIS]}).json()
    assert (r["aprovados"], r["total"], r["faltam"]) == (4, 4, [])
    depois = de(cliente, [AMANHA, DEPOIS])["cobertura"]
    assert (depois["aprovados"], depois["total"]) == (4, 4)
    cliente.post("/painel/api/execucao/iniciar", json={"dias": [AMANHA, DEPOIS]})
    esperar(cliente, lambda d: d["estado"] == "parada" and not d["dia_em_execucao"])
    feitos = de(cliente, [AMANHA, DEPOIS])["itens"]
    assert all(i["situacao"] == "Autorizada" for i in feitos if i["paciente"] in ("ANA FICTICIA", "BETE FICTICIA"))


def test_horario_texto_e_ordem_nao_derrubam_a_aprovacao(painel) -> None:
    cliente, falsa, _ = painel
    preparar(cliente, [AMANHA])
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})

    def mexer(plans: list) -> list:
        for p in plans:
            p.appointment["time"] = "17:45"
            p.appointment["anotacao"] = "ligar antes"
            p.avisos.append("texto novo")
        return plans[::-1]

    falsa.muda = mexer
    preparar(cliente, [AMANHA])
    assert situacao(cliente)["cobertura"]["faltam"] == []


@pytest.mark.parametrize("o_que, mudar", [
    ("o exame", lambda p: setattr(p.exames[0], "marcar", ["Outro exame"])),
    ("o CID", lambda p: setattr(p.exames[0], "cid", "Z99")),
    ("o código ou a quantidade", lambda p: p.appointment.update(igut_codes=["40901300"], igut_qtd={"40901300": 2})),
    ("a paciente", lambda p: p.appointment["patient"].update(name="OUTRA FICTICIA")),
])
def test_mudanca_no_pedido_pede_nova_aprovacao_e_diz_o_que_mudou(painel, o_que, mudar) -> None:
    cliente, falsa, _ = painel
    preparar(cliente, [AMANHA])
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})

    def mexer(plans: list) -> list:
        mudar(next(p for p in plans if p.regras == ["triagem"] or p.appointment["patient"]["name"] == "ANA FICTICIA"))
        return plans

    falsa.muda = mexer
    preparar(cliente, [AMANHA])
    cob = situacao(cliente)["cobertura"]
    [falta] = cob["faltam"]
    assert o_que in falta["motivo"] and "mudou" in falta["motivo"] and (cob["aprovados"], cob["total"]) == (1, 2)
    # Uma aprovação só resolve os que mudaram, sem apagar os outros.
    r = cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA}).json()
    assert r["faltam"] == [] and r["total"] == 2


def test_sem_aprovacao_fica_na_lista_sem_virar_problema(painel) -> None:
    cliente, falsa, _ = painel
    preparar(cliente, [AMANHA])
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    d = esperar(cliente, lambda d: d["estado"] == "parada")
    ana = next(i for i in d["itens"] if i["paciente"] == "ANA FICTICIA")
    assert (ana["etapa"], ana["situacao"]) == ("na_lista", "Falta aprovação do médico") and "ainda não foi aprovado" in ana["mensagem"]
    assert not [p for p in d["problemas"] if p["paciente"] == "ANA FICTICIA"]
    # Aprovou: entra na próxima execução, sem recarregar nada.
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    d = esperar(cliente, lambda d: d["estado"] == "parada")
    assert next(i for i in d["itens"] if i["paciente"] == "ANA FICTICIA")["situacao"] == "Autorizada"


def test_aprovacao_vale_30_dias_e_a_execucao_atravessa_a_meia_noite(painel) -> None:
    """Lucas, 30/12/2026: "A aprovação dele vale 30 dias". Antes valia só no dia."""
    cliente, _, central = painel
    preparar(cliente, [AMANHA])
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    salvo = central.store.aprovacao(AMANHA)
    ha_30, ha_31 = datetime.now() - timedelta(days=30), datetime.now() - timedelta(days=31)
    central.store.aprovar(AMANHA, "DR. FICTICIO", ha_30.isoformat(timespec="seconds"), salvo["conteudos"])
    assert situacao(cliente)["cobertura"]["faltam"] == []  # último dia em que vale
    central.store.aprovar(AMANHA, "DR. FICTICIO", ha_31.isoformat(timespec="seconds"), salvo["conteudos"])
    faltam = situacao(cliente)["cobertura"]["faltam"]
    assert len(faltam) == 2 and all(f"{ha_31:%d/%m/%Y}" in f["motivo"] and "30 dias" in f["motivo"] for f in faltam)
    central._inicio = date.today() - timedelta(days=1)  # a execução começou ontem à noite, quando ainda valia, e está rodando
    assert situacao(cliente)["cobertura"]["faltam"] == []
    central._inicio = None


def test_a_aprovacao_guardada_nao_tem_nome_nem_cpf(painel) -> None:
    cliente, _, central = painel
    preparar(cliente, [AMANHA])
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    texto = str(central.store.aprovacao(AMANHA))
    assert "FICTICIA" not in texto and cpf(int(AMANHA[-2:]) * 10) not in texto
