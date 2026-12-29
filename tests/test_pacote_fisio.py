"""Fisioterapia no GDF: uma guia por mês, com todas as sessões do mês (como a equipe faz)."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from scripts import preparar_pedidos_medicos as programa
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog

ROOT = Path(__file__).resolve().parents[1]
CAT = MedicalOrderCatalog.load(ROOT / "tenants/nova-gesta/medical_orders.json")


def sessao(aid: str, dia: date, conv: str = "INAS - GDF", pid: str = "7") -> dict:
    return {
        "appointment_id": aid, "date": dia.isoformat(), "time": "08:30", "appointment_type": "Consulta Semanal",
        "patient": {"id": pid, "name": "Paciente Teste", "cpf": "529.982.247-25", "phone": ""},
        "professional": {"name": "FISIO TESTE", "specialty": "Fisioterapeuta geral"}, "insurance": {"name": conv},
    }


class Agenda:
    def __init__(self, sessoes: list[dict], falha: bool = False) -> None:
        self.sessoes, self.falha = sessoes, falha

    async def list_appointments_by_patient(self, *, patient_id: str) -> list[dict]:
        if self.falha:
            raise RuntimeError("iGUT fora do ar")
        return [s for s in self.sessoes if s["patient"]["id"] == patient_id]


def mes_que_vem(dia: int) -> date:
    d = date.today().replace(day=1) + timedelta(days=32)
    return d.replace(day=dia)


async def test_a_guia_do_mes_vai_com_a_primeira_sessao_e_conta_todas() -> None:
    dias = [mes_que_vem(7), mes_que_vem(14), mes_que_vem(27)]
    sessoes = [sessao(str(900 + n), d) for n, d in enumerate(dias)]
    planos = [CAT.plan(s) for s in sessoes]
    assert all(p.decisao == PREPARAR for p in planos)  # "Consulta Semanal" da fisioterapia: relatório de fisioterapia
    await programa.monthly_packages(Agenda(sessoes), CAT, planos)
    primeira, *outras = planos
    pacote = primeira.appointment["pacote_mensal"]
    assert (pacote["mes"], pacote["sessoes"], pacote["codigo_da_sessao"]) == (dias[0].isoformat()[:7], 3, "50000179")
    assert primeira.decisao == PREPARAR and primeira.codigos == ["50000179", "20203020", "20103131"]
    for p in outras:  # nunca uma guia por sessão
        assert p.decisao == PULAR and "pacote_mensal" not in p.appointment
        assert f"pedida com a sessão de {dias[0]:%d/%m}" in p.appointment["coberto_por"]


async def test_sessao_que_ja_passou_nao_segura_a_guia_do_mes() -> None:
    """Se a primeira sessão do mês já passou, a guia vai com a próxima (o GDF mostra se a equipe já pediu)."""
    ontem, hoje = date.today() - timedelta(days=1), date.today()
    if ontem.month != hoje.month:
        ontem = hoje  # dia 1: não há sessão anterior no mês
    sessoes = [sessao("801", ontem), sessao("802", hoje)]
    planos = [CAT.plan(s) for s in sessoes]
    await programa.monthly_packages(Agenda(sessoes), CAT, planos)
    com_guia = [p for p in planos if p.appointment.get("pacote_mensal")]
    assert [p.appointment["appointment_id"] for p in com_guia] == ["802" if ontem != hoje else "801"]


async def test_outro_convenio_e_agenda_fora_do_ar() -> None:
    outro = [sessao("701", mes_que_vem(5), conv="POSTAL SAUDE (ECT)")]
    planos = [CAT.plan(s) for s in outro]
    await programa.monthly_packages(Agenda(outro), CAT, planos)
    assert "pacote_mensal" not in planos[0].appointment and "coberto_por" not in planos[0].appointment  # só no GDF
    gdf = [sessao("702", mes_que_vem(5))]
    planos = [CAT.plan(s) for s in gdf]
    await programa.monthly_packages(Agenda(gdf, falha=True), CAT, planos)
    assert planos[0].decisao == CONFERIR and "não consegui ler as sessões" in planos[0].motivo  # nunca uma guia por sessão


async def test_psicologia_no_saude_caixa_tambem_vai_numa_guia_por_mes() -> None:
    """Saúde Caixa: a equipe pede uma guia por mês com 50000470 e as sessões do mês (portal, out a dez/2026)."""
    dias = [mes_que_vem(5), mes_que_vem(12), mes_que_vem(19)]
    sessoes = [{**sessao(str(600 + n), d, conv="SAUDE CAIXA"), "appointment_type": "Consulta - 1 hora",
                "professional": {"name": "PSICO TESTE", "specialty": "Psicóloga"}} for n, d in enumerate(dias)]
    planos = [CAT.plan(s) for s in sessoes]
    assert all(p.decisao == PREPARAR and p.regras == ["psicologia"] for p in planos), [p.motivo for p in planos]
    await programa.monthly_packages(Agenda(sessoes), CAT, planos)
    primeira, *outras = planos
    pacote = primeira.appointment["pacote_mensal"]
    assert (pacote["sessoes"], pacote["codigo_da_sessao"], pacote["nome"]) == (3, "50000470", "Psicologia")
    assert primeira.codigos == ["50000470"] and all(p.decisao == PULAR for p in outras)
