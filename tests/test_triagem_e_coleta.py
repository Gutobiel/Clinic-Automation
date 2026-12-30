"""Triagem e coleta que o agendamento não marca (Lucas, 30/12/2026): quem autoriza acrescenta, no GDF e no Saúde Caixa.

Conferido nas guias e na agenda do ano: triagem em toda consulta de ginecologia e obstetrícia; coleta só com ginecologista.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.database.store import JobStore
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog
from core.domain.models import GuideJob, GuideJobStatus
from scripts import preparar_pedidos_medicos as programa

ROOT = Path(__file__).resolve().parents[1]
CAT = MedicalOrderCatalog.load(ROOT / "tenants/nova-gesta/medical_orders.json")
DIA = date.today() + timedelta(days=7)
CONVENIOS = ("INAS - GDF", "SAUDE CAIXA")


def marcado(aid: str = "10", tipo: str = "CONSULTA - 20 MIN", *, conv: str = "INAS - GDF", esp: str = "Ginecologista", dia: date = DIA,
            nasceu: str = "21/03/1990", medico: str = "ANA EXEMPLO", **mais) -> dict:
    return {
        "appointment_id": aid, "date": dia.isoformat(), "time": "09:00", "appointment_type": tipo, "status_avulso": "",
        "patient": {"id": "7", "name": "Paciente Teste", "cpf": "529.982.247-25", "phone": "", "birth_date": nasceu},
        "professional": {"id": "1", "name": medico, "specialty": esp}, "insurance": {"name": conv}, **mais,
    }


class Agenda:
    """`antes`: o que a paciente já fez. `depois`: o que está marcado."""

    def __init__(self, antes: list[dict] = (), depois: list[dict] = (), falha: bool = False) -> None:
        self.antes, self.depois, self.falha, self.lidas = list(antes), list(depois), falha, 0

    async def list_appointments_by_patient(self, *, patient_id: str, status: int = 3) -> list[dict]:
        self.lidas += 1
        if self.falha:
            raise RuntimeError("iGUT fora do ar")
        return self.depois if status == 3 else self.antes


def feito(aid: str, dias_antes: int, tipo: str = "CONSULTA - 20 MIN", **mais) -> dict:
    return {**marcado(aid, tipo, dia=DIA - timedelta(days=dias_antes), **mais), "status": "Finalizado"}


async def montar(appts: list[dict], agenda: Agenda | None = None, feitos: dict | None = None, pedidas: set[str] = frozenset()) -> dict[str, programa.OrderPlan]:
    """A mesma ordem de `plans_of_day`: agenda, retorno e, por fim, triagem e coleta."""
    plans = CAT.plan_agenda(appts)
    api = agenda or Agenda()
    await programa.mark_returns(api, CAT, plans)
    await programa.add_triage_and_smear(api, CAT, plans, appts, feitos or {}, pedidas=pedidas)
    return {p.chave: p for p in plans}


@pytest.mark.parametrize("conv", CONVENIOS)
@pytest.mark.parametrize(("esp", "guias"), [
    ("Ginecologista", ["triagem", "coleta"]), ("Médica ginecologista", ["triagem", "coleta"]), ("Ginecologista e Obstetra", ["triagem", "coleta"]),
    ("Obstetra", ["triagem"]), ("Obstetrícia", ["triagem"]), ("Obstetra e Ecografista", ["triagem"]),
    ("Pediatria", []), ("Cardiologista", []), ("Endocrinologista", []),
])
async def test_o_que_entra_com_cada_profissional(conv, esp, guias) -> None:
    planos = await montar([marcado(conv=conv, esp=esp)])
    assert sorted(planos) == sorted(["10", *(f"10-{g}" for g in guias)])
    assert planos["10"].decisao == PULAR and not planos["10"].guia  # a guia da consulta continua, sem pedido médico
    codigos = {"triagem": ["41401514"], "coleta": ["41301099"]}
    for g in guias:
        p = planos[f"10-{g}"]
        assert (p.decisao, p.guia, p.codigos) == (PREPARAR, g, codigos[g])
        assert any("acrescentada pelo sistema" in w for w in p.avisos)  # o médico vê, na aprovação, que não veio da agenda
    if "coleta" in guias:  # com a coleta no mesmo dia, a triagem leva o CID dela, como a equipe faz
        assert planos["10-coleta"].cids == ["Z01.4"] == planos["10-triagem"].cids
    elif guias:
        assert planos["10-triagem"].cids == ["R06.0"]


@pytest.mark.parametrize("conv", ["POSTAL SAUDE (ECT)", "AMIL", "TJDF", "PARTICULAR"])
async def test_nos_outros_convenios_nada_muda(conv) -> None:
    assert list(await montar([marcado(conv=conv)])) == ["10"]


@pytest.mark.parametrize("conv", CONVENIOS)
@pytest.mark.parametrize(("outro", "entram"), [
    ({"tipo": "TRIAGEM"}, ["10-coleta"]),
    ({"tipo": "ROTINA PREVENTIVO"}, ["10-triagem"]),
    ({"tipo": "PROCEDIMENTO - AMBULATORIO", "igut_codes": ["41301099"]}, ["10-triagem"]),
    ({"tipo": "PROCEDIMENTO - AMBULATORIO"}, ["10-triagem"]),  # não dá para saber se é a coleta: não duplica
])
async def test_o_que_a_equipe_ja_marcou_nao_entra_de_novo(conv, outro, entram) -> None:
    tipo = outro.pop("tipo") if "tipo" in outro else ""
    planos = await montar([marcado(conv=conv), marcado("11", tipo, conv=conv, **outro)])
    outro["tipo"] = tipo
    assert sorted(k for k in planos if k.startswith("10-")) == entram
    # De outra paciente, no mesmo dia, não conta.
    alheio = marcado("12", tipo, conv=conv)
    alheio["patient"] = {**alheio["patient"], "id": "8"}
    assert sorted(k for k in await montar([marcado(conv=conv), alheio]) if k.startswith("10-")) == ["10-coleta", "10-triagem"]


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_consulta_que_ja_diz_triagem_ganha_so_a_coleta(conv) -> None:
    slot = marcado(conv=conv, tipos_secundarios=["TRIAGEM"])
    plans = CAT.plan_agenda([slot])
    assert [p.chave for p in plans] == ["10-triagem"]
    plans.append(CAT.plan({**slot, "tipos_secundarios": []}))  # como plans_of_day faz com a guia da consulta
    await programa.add_triage_and_smear(Agenda(), CAT, plans, [slot], {})
    assert sorted(p.chave for p in plans) == ["10", "10-coleta", "10-triagem"]


@pytest.mark.parametrize("conv", CONVENIOS)
@pytest.mark.parametrize(("antes", "motivo"), [
    ([feito("1", 40, "ROTINA PREVENTIVO"), feito("2", 300, "ROTINA PREVENTIVO")], "já tem 2 nos últimos 365 dias"),
    ([feito("1", 40, "Ecografia Obstétrica com Doppler")], "em pré-natal"),
])
async def test_quando_a_coleta_nao_entra(conv, antes, motivo) -> None:
    planos = await montar([marcado(conv=conv)], Agenda(antes))
    assert sorted(planos) == ["10", "10-triagem"]
    assert any(motivo in w for w in planos["10"].avisos)


@pytest.mark.parametrize("conv", CONVENIOS)
@pytest.mark.parametrize("antes", [
    [feito("1", 40, "ROTINA PREVENTIVO")], [feito("1", 40, "ROTINA PREVENTIVO"), feito("2", 400, "ROTINA PREVENTIVO")],
])
async def test_ate_uma_coleta_no_ano_a_segunda_ainda_entra(conv, antes) -> None:
    assert "10-coleta" in await montar([marcado(conv=conv)], Agenda(antes))


async def test_a_coleta_que_o_proprio_sistema_fez_tambem_conta() -> None:
    antes = [feito("1", 40), feito("2", 200)]
    feitos = {"1-coleta": {"pdf": "x"}, "2-coleta": {"pdf": "x"}}
    assert "10-coleta" not in await montar([marcado()], Agenda(antes), feitos)
    assert "10-coleta" in await montar([marcado()], Agenda(antes), {"1-coleta": {"pdf": "x"}})


async def test_gestante_e_menor_de_idade_nao_ganham_coleta() -> None:
    assert sorted(await montar([marcado(tipo="CONSULTA PRE-NATAL", esp="Ginecologista e Obstetra")])) == ["10", "10-triagem"]
    nova = await montar([marcado(nasceu=f"01/01/{DIA.year - 15}")])
    assert sorted(nova) == ["10", "10-triagem"] and any("15 anos" in w for w in nova["10"].avisos)


async def test_sem_ver_as_consultas_anteriores_so_a_triagem_entra() -> None:
    planos = await montar([marcado()], Agenda(falha=True))
    assert sorted(planos) == ["10", "10-triagem"]
    assert any("não consegui ver as consultas anteriores" in w for w in planos["10"].avisos)


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_retorno_nao_ganha_triagem_nem_coleta(conv) -> None:
    planos = await montar([marcado(conv=conv)], Agenda([feito("1", 10)]))
    assert list(planos) == ["10"] and planos["10"].motivo.startswith("Retorno")
    assert sorted(await montar([marcado(conv=conv)], Agenda([feito("1", 16)]))) == ["10", "10-coleta", "10-triagem"]


@pytest.mark.parametrize("estado", ["Autorizado", "Em Análise"])
async def test_consulta_que_a_equipe_ja_autorizou_fica_como_esta(estado) -> None:
    slot = marcado(status_avulso=estado)
    assert not [k for k in await montar([slot]) if "-" in k]
    # Se o pedido da triagem já foi feito por este sistema, a guia dela não some da lista quando a consulta sai.
    assert "10-triagem" in await montar([slot], feitos={"10-triagem": {"pdf": "x"}})


@pytest.mark.parametrize("conv", CONVENIOS)
@pytest.mark.parametrize(("guia", "metadata", "nossa"), [
    ("123", {}, True), ("123", {"guia_da_equipe": True, "existing_authorization": "123"}, False), (None, {}, False),
])
async def test_consulta_que_este_sistema_autorizou_ainda_ganha_triagem_e_coleta(tmp_path, conv, guia, metadata, nossa) -> None:
    """Caso real (30/12/2026): 15 consultas de janeiro que o sistema pediu antes da regra ficariam sem a triagem para sempre."""
    ajustes = SimpleNamespace(db_path=str(tmp_path / "t.db"), tenant_slug="nova-gesta")
    JobStore(ajustes.db_path).upsert_job(GuideJob(id="j", tenant_slug="nova-gesta", igut_appointment_id="10", patient_name="Paciente Teste",
                                                 status=GuideJobStatus.AUTHORIZED, guide_number=guia, metadata=metadata))
    slot = marcado(conv=conv, status_avulso="Autorizado")
    pedidas = programa.guias_nossas(ajustes, CAT.plan_agenda([slot]))
    assert pedidas == ({"10"} if nossa else set())
    extras = {k for k in await montar([slot], pedidas=pedidas) if "-" in k}
    assert extras == ({"10-triagem", "10-coleta"} if nossa else set())


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_agenda_diz_retorno_e_o_prazo_passou_vai_guia_nova(conv) -> None:
    dentro = await montar([marcado(conv=conv, status_avulso="Retorno")], Agenda([feito("1", 15)]))
    assert list(dentro) == ["10"] and dentro["10"].decisao == PULAR and dentro["10"].appointment["retorno"]
    fora = await montar([marcado(conv=conv, status_avulso="Retorno")], Agenda([feito("1", 20)]))
    assert fora["10"].decisao == PULAR and not fora["10"].appointment.get("retorno") and not fora["10"].appointment["status_avulso"]
    assert any("há 20 dias" in w and "vai guia nova" in w for w in fora["10"].avisos)
    assert {"10-triagem", "10-coleta"} <= set(fora)
    sem_ver = await montar([marcado(conv=conv, status_avulso="Retorno")], Agenda(falha=True))
    assert list(sem_ver) == ["10"] and sem_ver["10"].decisao == CONFERIR  # sem ler o iGUT, não decide


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_o_pedido_guardado_no_painel_volta_igual(conv) -> None:
    """O painel guarda o plano e o lê de novo na hora de pedir: a guia separada tem de nascer do mesmo atendimento."""
    from dataclasses import asdict

    planos = await montar([marcado(conv=conv)])
    volta = programa.plan_from_dict(asdict(planos["10-coleta"]))
    assert volta.chave == "10-coleta" and volta.codigos == ["41301099"]
    de_novo = {o.chave for o in CAT.plan_agenda([volta.appointment])}
    assert de_novo == {"10-triagem", "10-coleta"}


ELLEN = {"esp": "Obstetrícia", "medico": "ELLEN TIEKO TSUGAMI DALLA COSTA"}


def lancadas(monkeypatch, *dias: str | None) -> list[list[str]]:
    """O que "Códigos e Guia" mostra das consultas recentes. None = o iGUT não respondeu."""
    lidas: list[list[str]] = []

    async def ler(rows, appointment_id, since, until):
        assert (appointment_id, until - since) == ("10", timedelta(days=30))
        lidas.append([o["appointment_id"] for o in rows])
        return None if dias == (None,) else set(dias)

    monkeypatch.setattr(programa, "recent_smears", ler)
    return lidas


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_dra_ellen_pede_coleta_mesmo_em_gestante_se_nao_houve_outra_ha_pouco(monkeypatch, conv) -> None:
    lidas = lancadas(monkeypatch)
    prenatal = [feito("1", 28, "Ecografia Obstétrica com Doppler", conv=conv), feito("2", 45, conv=conv, **ELLEN)]
    planos = await montar([marcado(conv=conv, **ELLEN)], Agenda(prenatal))
    assert sorted(planos) == ["10", "10-coleta", "10-triagem"], [p.avisos for p in planos.values()]
    assert planos["10-coleta"].decisao == PREPARAR and planos["10-coleta"].codigos == ["41301099"]
    assert lidas == [["1"]]  # só olha as consultas dos últimos 30 dias
    # A mesma paciente com outra obstetra continua só com a triagem.
    assert sorted(await montar([marcado(conv=conv, esp="Obstetrícia")], Agenda(prenatal))) == ["10", "10-triagem"]


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_dra_ellen_nao_repete_coleta_recente(monkeypatch, conv) -> None:
    lancadas(monkeypatch, (DIA - timedelta(days=20)).isoformat())
    planos = await montar([marcado(conv=conv, **ELLEN)], Agenda([feito("1", 20, conv=conv, **ELLEN)]))
    ultima = DIA - timedelta(days=20)
    assert "10-coleta" not in planos and any(
        f"já fez uma nos últimos 30 dias, em {ultima:%d/%m/%Y}" in w and f"a partir de {ultima + timedelta(days=31):%d/%m/%Y}" in w for w in planos["10"].avisos)
    lancadas(monkeypatch)
    pela_agenda = await montar([marcado(conv=conv, **ELLEN)], Agenda([feito("1", 20, "ROTINA PREVENTIVO", conv=conv)]))
    assert "10-coleta" not in pela_agenda
    # O limite do ano, que é do convênio, vale para ela também.
    duas = [feito("1", 60, "ROTINA PREVENTIVO", conv=conv), feito("2", 200, "ROTINA PREVENTIVO", conv=conv)]
    planos = await montar([marcado(conv=conv, **ELLEN)], Agenda(duas))
    assert "10-coleta" not in planos and any("já tem 2" in w for w in planos["10"].avisos)


@pytest.mark.parametrize("conv", CONVENIOS)
async def test_dra_ellen_sem_ver_o_igut_a_coleta_vai_para_uma_pessoa(monkeypatch, conv) -> None:
    """Nem pede no escuro, nem some da lista: aparece para conferir, dizendo o que fazer."""
    lancadas(monkeypatch, None)
    planos = await montar([marcado(conv=conv, **ELLEN)], Agenda([feito("1", 20, conv=conv)]))
    assert sorted(planos) == ["10", "10-coleta", "10-triagem"]
    coleta = planos["10-coleta"]
    assert coleta.decisao == CONFERIR and "Abra o iGUT e carregue a lista de novo" in coleta.motivo
    assert "coleta" not in planos["10"].motivo and "triagem" in planos["10"].motivo


class Prontuario:
    """Códigos e Guia por atendimento e os arquivos da paciente, com as falhas que o iGUT dá no começo."""

    def __init__(self, codigos: dict[str, list[str]], falhas: int = 0) -> None:
        self.codigos, self.falhas, self.vezes = codigos, falhas, 0

    async def codes(self, aid, *, linked=False):
        self.vezes += 1
        if self.vezes <= self.falhas:
            raise RuntimeError("iGUT lento")
        return [(c, "") for c in self.codigos.get(aid, [])]


@pytest.mark.parametrize(("codigos", "guias", "falhas", "esperado"), [
    ({}, [], 0, set()),
    ({"1": ["10101012", "41301099"]}, [], 0, {-20}),  # lançada em Códigos e Guia
    ({"1": ["10101012"]}, [(-19, -20, "Código 41301099")], 0, {-20}),  # só na guia guardada, com o dia no nome
    ({}, [(-10, None, "4.13.01.09-9")], 0, {-10}),  # sem o dia no nome, vale o dia em que foi guardada
    ({}, [(-10, None, "41401514")], 0, set()),  # guia de outro exame
    ({}, [(-10, 5, "41301099")], 0, set()),  # guia de um dia depois desta consulta
    ({"1": ["41301099"]}, [], 2, {-20}),  # o iGUT falhou duas vezes e respondeu na terceira
    ({"1": ["41301099"]}, [], 9, None),  # não respondeu: ninguém adivinha
])
async def test_onde_o_programa_procura_a_coleta_dos_ultimos_30_dias(monkeypatch, codigos, guias, falhas, esperado) -> None:
    from contextlib import asynccontextmanager

    ficha = Prontuario(codigos, falhas)

    @asynccontextmanager
    async def aberto():
        yield ficha

    async def arquivos(records, aid, tipo, desde, hoje):
        assert (records, aid, tipo) == (ficha, "10", "coleta")
        for salvo, dia, texto in guias:
            yield "guia", DIA + timedelta(days=salvo), dia and DIA + timedelta(days=dia), texto

    async def sem_espera(_):
        return None

    monkeypatch.setattr(programa, "igut_records", aberto)
    monkeypatch.setattr(programa, "guias_nos_arquivos", arquivos)
    monkeypatch.setattr(programa.asyncio, "sleep", sem_espera)
    achadas = await programa.recent_smears([feito("1", 20)], "10", DIA - timedelta(days=30), DIA)
    assert achadas == (None if esperado is None else {(DIA + timedelta(days=d)).isoformat() for d in esperado})


@pytest.mark.parametrize("conv", ["TJDF", "TJDFT", "PRO-SAUDE TJDFT"])
def test_tjdft_nao_paga_triagem(conv) -> None:
    """Nem marcada na agenda. Grazi, do faturamento, 30/12/2026."""
    sozinha = marcado(tipo="TRIAGEM", conv=conv)
    [plano] = CAT.plan_agenda([sozinha])
    assert plano.decisao == PULAR and "TJDFT" in plano.motivo and "TJDFT" in CAT.no_guide(sozinha)
    junto = marcado(conv=conv, tipos_secundarios=["TRIAGEM", "COLETA DE PREVENTIVO"])
    assert [p.guia for p in CAT.plan_agenda([junto]) if p.decisao == PREPARAR] == ["coleta"]
    assert not any("triagem" in p.regras for p in CAT.plan_agenda([junto]))
    # A consulta continua pedindo a guia dela, e nos outros convênios a triagem marcada continua valendo.
    assert not CAT.no_guide(marcado(conv=conv))
    assert CAT.plan_agenda([marcado(tipo="TRIAGEM", conv="BACEN")])[0].decisao == PREPARAR
