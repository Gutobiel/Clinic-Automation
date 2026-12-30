"""Laboratório nunca vira guia de consulta; os códigos vêm da tabela do convênio; cancelar no Saúde Caixa tem dois passos.

Caso real de 29/12/2026: "Rotina 2o Tri" e "Rotina Pre Eclampsia", na agenda LABORATORIO, saíram com 10101012 no Saúde Caixa.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from test_medical_orders import appt

from core.config.settings import AppSettings
from core.connectors import igut_tables
from core.connectors.benner_wes import BennerWesConnector
from core.connectors.igut_records import IgutRecords
from core.domain.medical_order_catalog import MedicalOrderCatalog
from core.orchestrator.runner import GuideOrchestrator

CATALOGO = MedicalOrderCatalog.load(Path(__file__).resolve().parents[1] / "tenants" / "nova-gesta" / "medical_orders.json")


def atendimento(tipo: str, prof: str = "DRA. FICTICIA", especialidade: str = "Ginecologia", convenio: str = "SAUDE CAIXA") -> dict:
    a = appt(tipo)
    a["professional"] = {**(a.get("professional") or {}), "name": prof, "specialty": especialidade}
    a["insurance"] = {**(a.get("insurance") or {}), "name": convenio}
    a.setdefault("unit", {"name": "Unidade Asa Norte"})
    return a


@pytest.mark.parametrize("tipo", ["Rotina 2o Tri", "Rotina Pre Eclampsia", "Laboratorio", "Consulta", "Rotina Preventivo"])
def test_agenda_do_laboratorio_nunca_pede_guia(tipo: str) -> None:
    assert "aboratório" in CATALOGO.no_guide(atendimento(tipo, "LABORATORIO", ""))


@pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
def test_rotina_ginecologica_e_exame_com_ginecologista_e_laboratorio_com_biomedico(convenio: str) -> None:
    """Out. a dez./2026: com ginecologista, sempre a coleta (41301099); com biomédico, só exames de laboratório."""
    com_medica = atendimento("Rotina Ginecológica - 30 min", convenio=convenio)
    assert CATALOGO.no_guide(com_medica) == ""
    sem_codigo = CATALOGO.plan(com_medica)
    assert sem_codigo.decisao == "CONFERIR"  # sem código lançado, ninguém adivinha o exame nem pede consulta
    com_medica["igut_codes"] = ["41301099"]
    pedido = CATALOGO.plan(com_medica)
    assert (pedido.decisao, pedido.cids) == ("PREPARAR", ["Z01.4"])
    biomedico = atendimento("Rotina Ginecológica - 30 min", "FULANO EXEMPLO", "Biomédico", convenio)
    biomedico["igut_codes"] = ["40316467"]
    assert "aboratório" in CATALOGO.no_guide(biomedico)


@pytest.mark.parametrize("tipo", ["Rotina 2o Tri", "Rotina 3o Tri", "Rotina Pre Eclampsia", "Laboratorio", "Vacina"])
def test_tipo_que_nao_pede_guia_com_qualquer_profissional(tipo: str) -> None:
    assert CATALOGO.no_guide(atendimento(tipo))


@pytest.mark.parametrize("tipo", ["Consulta 30 MIN", "CONSULTA - 20 MIN", "PRIMEIRA CONSULTA - 30 MIN", "Retorno", "Triagem", "COMBO",
                                  "US Transvaginal", "Consulta + Laboratorio", "Consulta Pediatria", "Rotina Preventivo"])
def test_o_resto_continua_pedindo(tipo: str) -> None:
    assert CATALOGO.no_guide(atendimento(tipo)) == ""


def test_a_automacao_nao_cria_guia_de_laboratorio(tmp_path: Path) -> None:
    orch = GuideOrchestrator(AppSettings(db_path=str(tmp_path / "jobs.db")))
    lab, consulta = atendimento("Rotina 2o Tri", "LABORATORIO", ""), atendimento("CONSULTA - 20 MIN")
    consulta["appointment_id"] = "777"
    asyncio.run(orch._create_jobs_from_appointments([lab, consulta]))
    assert orch.store.jobs_of_appointment("nova-gesta", str(lab["appointment_id"])) == []
    assert [j.procedure_codes for j in orch.store.jobs_of_appointment("nova-gesta", "777")] == [["10101012"]]


@pytest.mark.parametrize(("convenio", "tabela"), [
    ("INAS - GDF", "GDF"), ("SAUDE CAIXA", "SAUDE CAIXA"), ("TJDF", "TJDFT"), ("SIS - SENADO", "SIS SENADO"),
    ("PRO-SAUDE (CAMARA DOS DEPUTADOS)", "PRO-SAUDE (CAMARA DOS DEPUTADOS)"), ("CONVENIO QUE NAO EXISTE", ""), ("", ""),
])
def test_cada_convenio_com_a_sua_tabela(convenio: str, tabela: str) -> None:
    assert CATALOGO.table(convenio) == tabela


def test_endovaginal_usa_o_codigo_da_tabela_nos_dois_convenios() -> None:
    regra = CATALOGO._rule("endovaginal")
    assert regra["tuss"] == ["40901297"]


class PaginaDoIgut:
    """Config > Tabelas: 250 códigos em páginas de 100 (o iGUT não passa disso) e uma tabela desativada de mesmo nome."""

    def __init__(self, corta_em: int = 10_000) -> None:
        self.lidos: list[str] = []
        self.corta_em = corta_em

    async def evaluate(self, _js: str, path: str) -> str:
        self.lidos.append(path)
        if "datatable2" in path:
            linha = lambda nome, n, st: [nome, "22", "", "", "", f"<center>{st}</center>", f'<a onclick="carregaTabelas({n});">']  # noqa: E731
            return json.dumps({"data": [linha("<center>GDF</center>", 16, "ATIVO"), linha("GDF", 99, "DESATIVADO"), linha("GDF ANTIGO", 98, "ATIVO")]})
        assert "/datatable3/16?" in path
        inicio = int(path.split("iDisplayStart=")[1].split("&")[0])
        fim = min(inicio + 100, 250, self.corta_em)
        return json.dumps({"recordsTotal": 250, "data": [[f"<center>{40901000 + i}</center>", f"EXAME {i}"] for i in range(inicio, fim)]})


@pytest.fixture(autouse=True)
def _sem_memoria() -> None:
    igut_tables._lidas.clear()


def test_a_tabela_vem_inteira_e_e_lida_uma_vez_so() -> None:
    pagina = PaginaDoIgut()

    async def duas_vezes() -> tuple[dict, dict]:
        return await igut_tables.table(pagina, "GDF"), await igut_tables.table(pagina, "GDF")

    primeira, segunda = asyncio.run(duas_vezes())
    assert len(primeira) == 250 and primeira is segunda and primeira["40901249"] == "EXAME 249"
    assert len(pagina.lidos) == 4  # a lista de tabelas e três páginas


def test_tabela_pela_metade_ou_que_nao_existe_da_erro() -> None:
    with pytest.raises(igut_tables.TableError, match="pela metade"):
        asyncio.run(igut_tables.table(PaginaDoIgut(corta_em=100), "GDF"))
    with pytest.raises(igut_tables.TableError, match="0 tabelas"):
        asyncio.run(igut_tables.table(PaginaDoIgut(), "NAO EXISTE"))


def test_codigo_da_tabela_vale_sem_procurar_nas_listas_do_atendimento() -> None:
    registros = IgutRecords(PaginaDoIgut())

    async def listas(_aid: str) -> set[str]:
        pytest.fail("não precisava olhar as listas do atendimento")

    registros.insurance_codes = listas  # type: ignore[method-assign]
    assert asyncio.run(registros.accepted("1", ["40901001", "40901249"], "GDF")) == {"40901001", "40901249"}


def _portal(botoes: list[str], fica_na_lista: bool = False) -> tuple[BennerWesConnector, list[str]]:
    """Tela Cancelamento: cada clique consome um botão; a guia sai da lista quando a autorização é cancelada."""
    c, cliques = BennerWesConnector(dry_run=False, username="x", password="x"), []

    async def lista(_aut: str) -> str:
        return "" if "Cancelar Autorização" in cliques and not fica_na_lista else "guia.aspx"

    async def clicar(nome: str, timeout_ms: int | None = None) -> bool:
        if nome in botoes:
            cliques.append(nome)
            return True
        return False

    async def nada(*_a: object, **_k: object) -> None:
        return None

    async def texto() -> str:
        return "Solicitações Canceladas Cancelamento efetuado com sucesso."

    c._find_in_cancel_list, c._click_link_exact, c._wait, c._body_text = lista, clicar, nada, texto  # type: ignore[method-assign]
    c._benner = type("P", (), {"goto": staticmethod(nada)})()
    return c, cliques


def test_cancelar_guia_e_depois_a_autorizacao() -> None:
    c, cliques = _portal(["Cancelar Guia", "Cancelar Autorização"])
    assert asyncio.run(c.cancel_guide("90000001"))["status"] == "CANCELLED"
    assert cliques == ["Cancelar Guia", "Cancelar Autorização"]


def test_mensagem_de_sucesso_nao_basta_para_dizer_que_cancelou() -> None:
    c, _ = _portal(["Cancelar Guia"])  # o portal disse "sucesso", mas a autorização continua valendo
    r = asyncio.run(c.cancel_guide("90000001"))
    assert r["status"] == "FAILED" and "continua valendo" in r["errors"][0]
    c, _ = _portal(["Cancelar Guia", "Cancelar Autorização"], fica_na_lista=True)
    assert asyncio.run(c.cancel_guide("90000001"))["status"] == "FAILED"
