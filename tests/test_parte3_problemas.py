"""Parte 3 do documento único (29/12/2026): CBO, busca da paciente, histórico do GDF, avisos simples e a lista de problemas.

Pacientes, números e portais são fictícios.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta

import pytest
import test_painel
from test_medical_orders import EM_USO, appt
from test_painel import AMANHA, entrar, esperar, painel, situacao  # noqa: F401 - painel é fixture

from core.api.painel import grupo_do_problema
from core.config.settings import AppSettings
from core.connectors.benner_wes import PATIENT_NOT_FOUND, BennerLookupError, BennerNeedsPersonError, BennerWesConnector
from core.connectors.maida_gdf import MaidaGdfConnector, MaidaGdfError, gdf_only_cbo
from core.database.painel_store import JA_PASSOU, PainelStore
from core.domain.models import GuideJob
from core.domain.simple_notice import aviso_simples
from core.orchestrator.runner import GuideOrchestrator

ONTEM = (date.today() - timedelta(days=1)).isoformat()


# ---------------------------------------------------------------- 3.3 CBO

@pytest.mark.parametrize(("lista", "escolhe"), [
    (["999999 - CBO NAO INFORMADO"], "999999 - CBO NAO INFORMADO"),  # o cadastro do GDF do Dr. Marcondes e de outros
    (["225124 - PEDIATRA", "999999 - CBO NAO INFORMADO"], "999999 - CBO NAO INFORMADO"),
    (["225120 - CARDIOLOGISTA"], "225120 - CARDIOLOGISTA"),  # o único que o profissional tem
    (["225120 - CARDIOLOGISTA", "225125 - CLINICO"], ""),  # dois de verdade: não escolhe
    ([], ""),
])
def test_gdf_usa_o_cbo_que_o_cadastro_do_profissional_tem(lista, escolhe) -> None:
    assert gdf_only_cbo(lista) == escolhe


@pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
@pytest.mark.parametrize(("profissional", "especialidade", "cbo"), [
    ("DRA FICTICIA PEDIATRA", "PEDIATRIA", "225124"), ("DRA FICTICIA CARDIO", "CARDIOLOGIA", "225120"),
    ("DRA FICTICIA GINECO", "GINECOLOGIA E OBSTETRICIA", "225250"), ("DRA FICTICIA SEM NADA", "", ""),
])
def test_o_trabalho_leva_o_cbo_do_profissional_da_agenda(tmp_path, convenio, profissional, especialidade, cbo) -> None:
    orch = GuideOrchestrator(AppSettings(db_path=str(tmp_path / "j.db"), downloads_dir=str(tmp_path)))
    slot = {**appt("Consulta - 20 min", conv=convenio, aid="9001"), "unit": {"id": "1", "name": "UNIDADE"}, "professional": {"name": profissional, "specialty": especialidade}}
    asyncio.run(orch._create_jobs_from_appointments([slot]))
    [job] = orch.store.jobs_of_appointment("nova-gesta", "9001")
    assert job.doctor_cbo == cbo


def test_saude_caixa_sem_cbo_para_com_um_aviso_igual_para_o_profissional(tmp_path) -> None:
    orch = GuideOrchestrator(AppSettings(db_path=str(tmp_path / "j.db"), downloads_dir=str(tmp_path)))
    avisos = set()
    for aid in ("1", "2"):
        slot = {**appt("Consulta - 20 min", conv="SAUDE CAIXA", aid=aid), "unit": {"id": "1", "name": "UNIDADE"}, "professional": {"name": "DRA FICTICIA", "specialty": ""}}
        asyncio.run(orch._create_jobs_from_appointments([slot]))
        [job] = orch.store.jobs_of_appointment("nova-gesta", aid)
        out = asyncio.run(orch._execute_benner_wes(job=job, route=orch._route(slot)))
        assert out.final_status == "AWAITING_HUMAN_2FA"
        avisos.add(out.denial_reason)
    [aviso] = avisos
    assert "Falta o CBO" in aviso and "DRA FICTICIA" in aviso and "nome" not in aviso.lower()


# ---------------------------------------------------------------- 3.7 Saúde Caixa: a busca da paciente

class Janela:
    """A janela de pesquisa do Benner: a resposta só aparece depois de algumas leituras."""

    def __init__(self, demora: int, corpo: str = "") -> None:
        self.demora, self.corpo, self.digitado, self.esperas = demora, corpo, "", 0

    def locator(self, sel: str):
        janela = self

        class Loc:
            first = property(lambda s: s)

            async def count(self) -> int:
                return 1 if sel != "a[name=fcsFld]" else int(janela.esperas > janela.demora)

            async def fill(self, texto: str) -> None:
                janela.digitado = texto

            async def click(self) -> None:
                return None

            async def inner_text(self, **_) -> str:
                return janela.corpo

        return Loc()

    async def wait_for_timeout(self, _ms: int) -> None:
        self.esperas += 1


def test_saude_caixa_espera_a_busca_terminar() -> None:
    lenta = Janela(demora=9)
    asyncio.run(BennerWesConnector(dry_run=False)._popup_search(lenta, "123", wait_rows=True))
    assert lenta.esperas == 10 and lenta.digitado == "123"
    vazia = Janela(demora=999, corpo="Nenhum registro encontrado")
    asyncio.run(BennerWesConnector(dry_run=False)._popup_search(vazia, "123", wait_rows=True))
    assert vazia.esperas == 1  # o portal já disse que não achou: não espera à toa


def _cabecalho(acha: set[str], *, cartao: str = "1234567890123456", nome: str = "Júlia Conceição Fictícia") -> tuple[list[str], str]:
    b, buscas = BennerWesConnector(dry_run=False), []

    async def lookup(botao: str, *, search: str = "", **_) -> None:
        if botao == "BENEFICIARIO_btn":
            buscas.append(search)
            if search not in acha:
                raise BennerLookupError("Popup sem resultados para selecionar.")
        else:
            raise RuntimeError("passou da paciente")

    b._lookup = lookup
    try:
        asyncio.run(b._fill_header(card_number=cartao, patient_name=nome, cbo="225250", appointment_type="", cid=""))
    except (BennerNeedsPersonError, RuntimeError) as exc:
        return buscas, str(exc)
    raise AssertionError


def test_saude_caixa_procura_pela_carteirinha_e_depois_pelo_nome_sem_acento() -> None:
    assert _cabecalho({"1234567890123456"}) == (["1234567890123456"], "passou da paciente")
    assert _cabecalho({"JULIA CONCEICAO FICTICIA"}) == (["1234567890123456", "JULIA CONCEICAO FICTICIA"], "passou da paciente")
    buscas, aviso = _cabecalho(set())
    assert buscas == ["1234567890123456", "JULIA CONCEICAO FICTICIA"] and aviso == PATIENT_NOT_FOUND
    assert aviso.startswith("Paciente não encontrada no portal do Saúde Caixa. Confira nome e carteirinha.")


# ---------------------------------------------------------------- 3.7 GDF: o histórico que não abriu

@pytest.mark.parametrize(("falhas", "abre"), [(0, True), (2, True), (3, False)])
def test_gdf_tenta_abrir_o_historico_tres_vezes(falhas, abre) -> None:
    gdf, vezes = MaidaGdfConnector(dry_run=False), []
    gdf._HISTORY_RETRY_SECONDS = 0

    async def uma_vez() -> None:
        vezes.append(1)
        if len(vezes) <= falhas:
            raise MaidaGdfError("O histórico de guias do GDF não abriu, em 3 tentativas. Nada foi pedido.")

    gdf._open_history_once = uma_vez
    if abre:
        asyncio.run(gdf._open_history())
        assert len(vezes) == falhas + 1
    else:
        with pytest.raises(MaidaGdfError, match="Nada foi pedido"):
            asyncio.run(gdf._open_history())
        assert len(vezes) == 3


# ---------------------------------------------------------------- 3.8 avisos

TECNICO = re.compile(r"[A-Z]\w+(?:Error|Exception)|\[[A-Z_]{4,}\]|Timeout|termos=|net::|Locator|Anti-Glosa|Call log")


@pytest.mark.parametrize(("bruto", "tem"), [
    ("PRECISA DE ALGUÉM: Auditoria Anti-Glosa bloqueou a guia de ANA FICTICIA (INAS - GDF):\n- [MISSING_CARD_NUMBER] Número da carteirinha ausente.", "carteirinha ausente"),
    ("PRECISA DE ALGUÉM: MaidaLookupError: Nenhuma opção compatível selecionada no campo 'Código CBO' (termos=['225250'])", "Código CBO"),
    ("BennerLookupError: Popup sem resultados para selecionar.", "sem resultados"),
    ("Locator.click: Timeout 30000ms exceeded.\nCall log:\n  - waiting for locator('#x')", "demorou demais"),
    ("Page.goto: net::ERR_CONNECTION_RESET at https://exemplo.invalido/x", "internet"),
    ("TimeoutError: ", "demorou demais"),
])
def test_nenhum_nome_tecnico_na_tela(bruto, tem) -> None:
    simples = aviso_simples(bruto)
    assert tem in simples and not TECNICO.search(simples) and "\n" not in simples


def test_aviso_que_ja_e_simples_nao_muda() -> None:
    for texto in ("faz o pedido (Exames > US Transvaginal); pede a guia", "Fora da automação: laboratório.", PATIENT_NOT_FOUND, ""):
        assert aviso_simples(texto) == texto


# ---------------------------------------------------------------- a lista de problemas

def _item(chave: str = "1", tipo: str = "TRIAGEM", especialidade: str = "", **mais) -> dict:
    return {"chave": chave, "atendimento": chave, "horario": "08:00", "paciente": "ANA FICTICIA", "cpf": "", "tipo": tipo, "convenio": "GDF",
            "profissional": "DRA FICTICIA", "decisao": "PULAR", "resumo": "", "situacao": "Aguardando", "mensagem": "", "portal": "gdf_saude",
            "plano": {"appointment": {"professional": {"specialty": especialidade}}}, **mais}


def test_um_problema_por_atendimento_e_o_motivo_novo_substitui(tmp_path) -> None:
    store = PainelStore(str(tmp_path / "p.db"))
    store.salvar_lista(AMANHA, [_item()])
    for texto in ("motivo antigo", "motivo antigo", "motivo novo"):
        store.problema(AMANHA, "1", texto)
    assert [p["mensagem"] for p in store.problemas(AMANHA, abertos=True)] == ["motivo novo"]
    assert [p["resolvido_por"] for p in store.problemas(AMANHA) if p["resolvido_em"]] == ["Sistema"]


def test_o_que_ja_passou_vai_para_o_historico_menos_ginecologia_e_laboratorio(tmp_path) -> None:
    store, hoje = PainelStore(str(tmp_path / "p.db")), date.today().isoformat()
    store.salvar_lista(ONTEM, [_item("1", especialidade="PEDIATRIA"), _item("2", especialidade="GINECOLOGIA E OBSTETRICIA"), _item("3", tipo="LABORATORIO")])
    store.salvar_lista(AMANHA, [_item("4", especialidade="PEDIATRIA")])
    for dia, chave in ((ONTEM, "1"), (ONTEM, "2"), (ONTEM, "3"), (AMANHA, "4")):
        store.problema(dia, chave, "falta algo")
    assert store.guardar_passados(hoje) == 1 and store.guardar_passados(hoje) == 0
    abertos = {p["chave"] for p in store.problemas(abertos=True)}
    passados = store.passados(hoje)
    assert abertos == {"2", "3", "4"}
    assert {p["chave"] for p in passados["podem_ter_guia"]} == {"2", "3"}
    assert [(p["chave"], p["nota"]) for p in passados["guardados"]] == [("1", JA_PASSOU)]


@pytest.mark.parametrize(("dia", "texto", "grupo"), [
    (AMANHA, "Para uma pessoa: FALTA a carteirinha no agendamento e no cadastro.", "carteirinha"),
    (AMANHA, "Precisa de alguém: Carteirinha vencida em 01/12/2026.", "carteirinha"),
    (AMANHA, f"Precisa de alguém: {PATIENT_NOT_FOUND}", "resolver"),
    (AMANHA, "Precisa de alguém: O nome e a carteirinha não batem no GDF.", "resolver"),
    (AMANHA, "Precisa de alguém: Falta o CBO (código da especialidade) de DRA FICTICIA no cadastro.", "cbo"),
    (AMANHA, "Negada: sem cobertura", "resolver"),
    (ONTEM, "Precisa de alguém: Carteirinha vencida.", "passou"),
])
def test_cada_problema_na_sua_lista(dia, texto, grupo) -> None:
    assert grupo_do_problema({"dia": dia, "mensagem": texto}, date.today().isoformat()) == grupo


def test_problema_some_sozinho_quando_a_causa_foi_resolvida(painel) -> None:  # noqa: F811
    cliente, falsa, _ = painel
    entrar(cliente)
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    dados = esperar(cliente, lambda d: d["itens"] and not d["ocupado"])
    item = {i["paciente"]: i for i in dados["itens"]}
    store = cliente.app.state.painel.store
    for nome, texto in (("BIA FICTICIA", "não achei a guia"), ("CARLA FICTICIA", "o iGUT não abriu"), ("GABI FICTICIA", "motivo antigo"), ("DORA FICTICIA", "Guia parcial")):
        store.atualizar_item(AMANHA, item[nome]["chave"], etapa="concluido", situacao="Precisa de alguém", mensagem=texto, guia="123" if nome == "DORA FICTICIA" else "")
        store.problema(AMANHA, item[nome]["chave"], texto)
    assert situacao(cliente)["indicadores"]["problemas"] == 4
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    esperar(cliente, lambda d: not d["ocupado"])
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    dados = esperar(cliente, lambda d: not d["ocupado"])
    abertos = {p["paciente"]: p["mensagem"] for p in dados["problemas"] if not p["resolvido_em"]}
    # A equipe já fez a da Bia; a da Carla o sistema já consegue; a da Gabi continua, com o motivo de agora; a da Dora tem guia com problema.
    assert set(abertos) == {"GABI FICTICIA", "DORA FICTICIA"} and "motivo antigo" not in abertos["GABI FICTICIA"]
    assert all(p["resolvido_por"] == "Sistema" and p["nota"].startswith("Conferido de novo") for p in dados["problemas"] if p["resolvido_em"])


def test_quem_saiu_da_agenda_nao_fica_como_problema_para_sempre(painel, monkeypatch) -> None:  # noqa: F811
    """Caso real (29/12/2026): 6 dos 137 problemas eram de atendimentos que a recepção tinha remarcado ou desmarcado."""
    cliente, falsa, _ = painel
    entrar(cliente)

    def carregar() -> dict:
        cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
        return esperar(cliente, lambda d: d["itens"] and not d["ocupado"])

    chave = {i["paciente"]: i["chave"] for i in carregar()["itens"]}
    store = cliente.app.state.painel.store
    # Bia: remarcada, sem guia. Dora: remarcada, mas já tem guia no convênio. Carla: remarcada depois de um envio sem resposta. Eva: continua.
    casos = {"BIA FICTICIA": ("O iGUT não abriu", ""), "DORA FICTICIA": ("Guia parcial", "123"),
             "CARLA FICTICIA": ("O programa parou. Confira no portal.", ""), "EVA FICTICIA": ("Carteirinha vencida", "")}
    for nome, (texto, guia) in casos.items():
        store.atualizar_item(AMANHA, chave[nome], etapa="concluido", situacao="Precisa de alguém", mensagem=texto, guia=guia)
        store.problema(AMANHA, chave[nome], texto)
    todos = test_painel.agenda()
    monkeypatch.setattr(test_painel, "agenda", lambda: [p for p in todos if p.appointment["patient"]["name"] not in list(casos)[:3]])
    dados = carregar()
    assert not {"BIA FICTICIA"} & {i["paciente"] for i in dados["itens"]}
    problemas = {p["chave"]: p for p in store.problemas(AMANHA)}
    bia = problemas[chave["BIA FICTICIA"]]
    assert bia["resolvido_por"] == "Sistema" and "BIA FICTICIA" in bia["nota"] and "saiu da agenda" in bia["nota"]
    assert not any(problemas[chave[n]]["resolvido_em"] for n in ("DORA FICTICIA", "CARLA FICTICIA"))  # há guia, ou pode haver: uma pessoa vê
    assert store.problemas(AMANHA, abertos=True)
    # A agenda que veio vazia (o iGUT falhou) não fecha nada.
    antes = len(store.problemas(AMANHA, abertos=True))
    monkeypatch.setattr(test_painel, "agenda", lambda: [])
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    esperar(cliente, lambda d: not d["ocupado"])
    assert len(store.problemas(AMANHA, abertos=True)) == antes


# ---------------------------------------------------------------- 3.2 fora da automação

@pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
@pytest.mark.parametrize(("tipo", "profissional"), [("MEDICACAO", "DRA FICTICIA"), ("NORIPURUM", "DRA FICTICIA"), ("LABORATORIO", "LABORATORIO"),
                                                    ("Consulta - 20 min", "THAUANA DIAS FICTICIA")])
def test_fora_da_automacao_nao_e_problema(convenio, tipo, profissional) -> None:
    slot = {**appt(tipo, conv=convenio), "professional": {"name": profissional, "specialty": ""}}
    assert EM_USO.no_guide(slot).startswith("Fora da automação")
