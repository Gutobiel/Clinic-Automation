"""Guia "Em Análise" e guia autorizada em parte (documento único de 29/12/2026, parte 4.7).

Em análise: não pede outra, guarda o print do convênio no iGUT, deixa a agenda "Em Análise" e muda para "Autorizado" só depois de ver a
guia autorizada. Em parte: guarda o print e chama uma pessoa, dizendo o que saiu e o que não saiu. Testado no GDF e no Saúde Caixa.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_medical_orders import EM_USO, appt
from test_painel import AMANHA, agenda, entrar, esperar, painel, situacao  # noqa: F401 - painel é fixture
from test_pedido_ate_autorizacao import (  # noqa: F401 - fixtures
    CPF, HOJE, drive, horario, igut, job, maestro, order_pdf, orchestrator, programa, respostas, settings, tela,
)

from core.connectors.benner_wes import BennerWesConnector, parse_authorization_result
from core.connectors.igut_guides import IgutGuideCheck
from core.connectors.igut_web import IgutWebScraper
from core.connectors.maida_gdf import MaidaGdfConnector
from core.domain.guide_decision import ANALISE, AUTORIZADA, NEGADA, Guia
from core.domain.models import GuideJobStatus, PortalExecutionResult

DOIS = pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
DIA = HOJE + timedelta(days=9)


# ---------------------------------------------------------------------- o print e o status no iGUT


@pytest.fixture
async def scraper(tela, settings, igut):  # noqa: F811
    browser, page = await tela()
    await page.goto(f"{igut.address}/")
    s = IgutWebScraper(base_url=igut.address, dry_run=False)
    s._page, s._context = page, browser.contexts[0]
    return s


async def anexa(scraper, tmp_path, **mais) -> dict:
    foto = tmp_path / "resposta.png"
    foto.write_bytes(b"\x89PNG-tela")
    return await scraper.attach_print(**{
        "appointment_id": "777", "image_path": str(foto), "guide_number": "13200001", "em_analise": True, "expected_patient_id": "2",
        "doctor_name": "Dra. Ana Exemplo", "appointment_type": "TRIAGEM", "appointment_date_ddmm": "05/01", "procedure_codes": ["41401514"], **mais})


async def test_em_analise_guarda_o_print_e_muda_o_status(scraper, igut, tmp_path) -> None:  # noqa: F811
    feito = await anexa(scraper, tmp_path)
    assert (feito["success"], feito["print_uploaded"], feito["status_changed"]) == (True, True, True), feito
    assert igut.status["777"] == "estado=5"
    [nome] = igut.patient_files
    assert "EM ANALISE - TRIAGEM" in nome and "(05/01)" in nome and "pedido 13200001" in nome
    # O print não pode parecer guia autorizada para a conferência dos três lugares.
    assert " AUT " not in nome and "GUIA" not in nome.upper()


async def test_guia_da_triagem_ou_segunda_guia_nao_muda_o_status_da_consulta(scraper, igut, tmp_path) -> None:  # noqa: F811
    feito = await anexa(scraper, tmp_path, separate_guide="triagem")
    assert feito["print_uploaded"] and igut.status == {}


async def test_autorizada_em_parte_guarda_o_print_e_nao_mexe_no_status(scraper, igut, tmp_path) -> None:  # noqa: F811
    feito = await anexa(scraper, tmp_path, em_analise=False)
    assert feito["success"] and igut.status == {}
    assert "PARCIAL - TRIAGEM" in next(iter(igut.patient_files))


async def test_print_nunca_vai_para_outra_paciente(scraper, igut, tmp_path) -> None:  # noqa: F811
    igut.owner["777"] = "1"
    feito = await anexa(scraper, tmp_path)
    assert not feito["success"] and "outra paciente" in feito["errors"][0]
    assert igut.status == {} and igut.patient_files == {}


async def test_sem_print_diz_que_falta_e_o_status_muda(scraper, igut, tmp_path) -> None:  # noqa: F811
    feito = await anexa(scraper, tmp_path, image_path=str(tmp_path / "nao-existe.png"))
    assert feito["status_changed"] and not feito["print_uploaded"] and "print" in feito["errors"][0]


async def test_o_print_guardado_nao_conta_como_guia_autorizada(scraper, igut, tmp_path) -> None:  # noqa: F811
    from core.connectors.igut_records import IgutRecords

    await anexa(scraper, tmp_path)
    slot = {**horario("TRIAGEM", conv="INAS - GDF"), "date": f"{HOJE.year + (HOJE.month == 12)}-01-05", "patient": {"id": "2", "name": "PACIENTE TESTE SILVA", "cpf": CPF}}
    check = IgutGuideCheck(IgutRecords(scraper._page), None, slot, consulta=False, codigos={"41401514"})
    assert await check.arquivos(HOJE - timedelta(days=120)) == []


# ---------------------------------------------------------------------- o fluxo: uma vez só, e depois "Autorizado"


class IgutDeMentira:
    def __init__(self) -> None:
        self.prints: list[dict] = []
        self.fechadas: list[dict] = []
        self.falha = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_) -> None:
        return None

    async def attach_print(self, **call) -> dict:
        self.prints.append(call)
        if self.falha:
            raise RuntimeError("o iGUT caiu")
        return {"print_uploaded": True, "status_changed": call["em_analise"] and not call["separate_guide"], "errors": []}

    async def close_guide(self, **call) -> dict:
        self.fechadas.append(call)
        return {"success": True, "errors": [], "pdf_uploaded": True, "status_changed": True}


@pytest.fixture
def fluxo(settings, monkeypatch):  # noqa: F811
    """O maestro com o portal respondendo o que o teste mandar e o iGUT de mentira."""
    settings.automation_mode = "AUTONOMOUS"
    orch, usados = orchestrator(settings)
    tela_igut = IgutDeMentira()
    resposta = {"r": PortalExecutionResult(final_status="IN_ANALYSIS", guide_number="13200001", igut_print="em_analise", screenshot_path="tela.png")}

    async def portal(**call) -> PortalExecutionResult:
        usados.append(call["job"].guide_number or "novo pedido")
        return resposta["r"]

    orch._execute_benner_wes = orch._execute_maida_gdf = portal
    monkeypatch.setattr(orch, "_igut_scraper", lambda **_: tela_igut)
    monkeypatch.setattr(orch.drive, "is_configured", lambda: False)
    return SimpleNamespace(orch=orch, usados=usados, igut=tela_igut, resposta=resposta)


def consulta(convenio: str, **mais):
    return job(insurance_name=convenio, appointment_type="Consulta", procedure_codes=[], doctor_name="Dra. Ana Exemplo", doctor_crm="12345", **mais)


@DOIS
async def test_em_analise_um_print_so_e_autorizado_so_depois_de_ver(fluxo, convenio: str) -> None:
    salvo, _ = fluxo.orch.store.upsert_job(consulta(convenio, metadata={"patient_id": "2"}))
    for _ in range(3):  # acompanhar de novo não enche o prontuário de prints
        feito = (await fluxo.orch.process_job(salvo.id))["job"]
        assert feito["status"] == GuideJobStatus.IN_ANALYSIS
    assert len(fluxo.igut.prints) == 1 and fluxo.igut.fechadas == []
    [chamada] = fluxo.igut.prints
    assert (chamada["em_analise"], chamada["image_path"], chamada["expected_patient_id"]) == (True, "tela.png", "2")
    assert fluxo.usados == ["novo pedido", "13200001", "13200001"]  # depois do primeiro, só acompanha a mesma guia

    fluxo.resposta["r"] = PortalExecutionResult(final_status="AUTHORIZED", guide_number="13200001", auth_password="9", pdf_local_path="guia.pdf")
    assert (await fluxo.orch.process_job(salvo.id))["job"]["status"] == GuideJobStatus.COMPLETED
    assert [c["guide_number"] for c in fluxo.igut.fechadas] == ["13200001"] and len(fluxo.igut.prints) == 1


@DOIS
async def test_o_iguT_fora_do_ar_nao_perde_a_guia_e_o_print_vai_na_proxima(fluxo, convenio: str) -> None:
    salvo, _ = fluxo.orch.store.upsert_job(consulta(convenio))
    fluxo.igut.falha = True
    feito = (await fluxo.orch.process_job(salvo.id))["job"]
    assert (feito["status"], feito["guide_number"]) == (GuideJobStatus.IN_ANALYSIS, "13200001")
    assert feito["metadata"]["igut_print"]["erros"]
    fluxo.igut.falha = False
    feito = (await fluxo.orch.process_job(salvo.id))["job"]
    assert feito["metadata"]["igut_print"]["print"] and len(fluxo.igut.prints) == 2


@DOIS
async def test_autorizada_em_parte_chama_uma_pessoa_e_nunca_vira_autorizada(fluxo, convenio: str) -> None:
    salvo, _ = fluxo.orch.store.upsert_job(consulta(convenio))
    fluxo.resposta["r"] = PortalExecutionResult(
        final_status="AWAITING_HUMAN_2FA", guide_number="13200002", igut_print="parcial", screenshot_path="tela.png",
        denial_reason="Autorizado: A. Não autorizado: B.")
    feito = (await fluxo.orch.process_job(salvo.id))["job"]
    assert (feito["status"], feito["guide_number"]) == (GuideJobStatus.AWAITING_HUMAN_2FA, "13200002")
    assert "Não autorizado: B" in feito["denial_reason"] and fluxo.igut.fechadas == []
    assert [c["em_analise"] for c in fluxo.igut.prints] == [False]
    await fluxo.orch.process_job(salvo.id)
    assert fluxo.usados == ["novo pedido", "13200002"] and len(fluxo.igut.prints) == 1  # não pede de novo


@DOIS
async def test_na_demonstracao_ou_sem_fechar_no_igut_nada_e_gravado(fluxo, convenio: str) -> None:
    salvo, _ = fluxo.orch.store.upsert_job(consulta(convenio))
    await fluxo.orch.process_job(salvo.id, skip_igut_close=True)
    assert fluxo.igut.prints == []
    fluxo.orch.settings.automation_mode = "SHADOW"
    pronto = fluxo.orch.store.get_job(salvo.id)
    assert await fluxo.orch.igut_attach_print(pronto, fluxo.resposta["r"]) == pronto and fluxo.igut.prints == []


async def test_guia_da_triagem_em_analise_vai_no_atendimento_da_consulta(fluxo) -> None:
    salvo, _ = fluxo.orch.store.upsert_job(consulta("INAS - GDF", igut_appointment_id="777-triagem", metadata={"guia": "triagem", "igut_parent_id": "777"}))
    await fluxo.orch.process_job(salvo.id)
    assert [(c["appointment_id"], c["separate_guide"]) for c in fluxo.igut.prints] == [("777", "triagem")]
    await fluxo.orch.process_job(salvo.id)
    assert len(fluxo.igut.prints) == 1


# ---------------------------------------------------------------------- a agenda já diz "Em Análise": foi a equipe que pediu


class Convenio:
    """O portal dos dois convênios: diz as guias que a paciente tem e guarda o que foi pedido."""

    def __init__(self, resposta: dict, *guias: Guia) -> None:
        self.resposta, self.guias, self.pedidos, self.vistas = resposta, list(guias), [], []

    def __call__(self, **_):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_) -> None:
        return None

    async def fetch_guide(self, numero, *_, **__) -> dict:
        self.vistas.append(numero)
        return {**self.resposta, "guide_number": numero}

    async def _pede(self, *_, guide_check=None, **__) -> dict:
        escolha = await guide_check.decidir(self.guias)
        if escolha.fazer == "PESSOA":
            return {"status": "NEEDS_PERSON", "denial_reason": escolha.motivo}
        if escolha.fazer in ("USAR", "ESPERAR"):
            return await self.fetch_guide(escolha.numero)
        self.pedidos.append(escolha)
        return {"status": "IN_ANALYSIS", "guide_number": "novo"}

    authorize_consultation = authorize_with_order = _pede

    async def decidir(self, _portal, check, **_):
        return await check.decidir(self.guias)


EM_ANALISE = {"status": "IN_ANALYSIS", "igut_print": "em_analise", "screenshot_path": "tela.png"}
SAIU = {"status": "AUTHORIZED", "auth_password": "9", "pdf_path": "guia.pdf"}
PEDIDA = date.today() - timedelta(days=3)


@pytest.fixture
def equipe(tela, drive, settings, monkeypatch, igut):  # noqa: F811
    """Roda `authorize` num atendimento que a equipe deixou "Em Análise". Devolve o resultado, o portal e o que foi gravado no iGUT."""
    settings.automation_mode = "AUTONOMOUS"
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    gravado = IgutDeMentira()

    async def roda(convenio: str, tipo: str, portal: Convenio, *, numero: str = "", estado: str = "Em Análise", codigos: bool = True):
        monkeypatch.setattr(maestro, "MaidaGdfConnector", portal)
        monkeypatch.setattr(maestro, "BennerWesConnector", portal)
        monkeypatch.setattr(maestro.GuideOrchestrator, "_igut_scraper", lambda *_, **__: gravado)
        monkeypatch.setattr("core.connectors.portal_reader.LeitorDosPortais.decidir", portal.decidir)
        if numero:
            igut.guides["777"] = {"ConsultaGuiaOperadora": numero}
        [plan] = EM_USO.orders(horario(tipo, conv=convenio, esp="Ginecologista", status_avulso=estado, date=DIA.isoformat()))
        if tipo != "TRIAGEM":
            assert plan.decisao == "PULAR", plan.motivo
        elif codigos:
            igut.codes["777"] = [("41401514", "OXIMETRIA NAO INVASIVA")]
        else:
            plan.codigos = []
        browser, _ = await tela(f"?convenio={convenio}")
        return (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"], gravado

    return roda


def guia(convenio: str, numero: str = "13300077", situacao: str = ANALISE, tipo: str = "Consulta") -> Guia:
    codigo = "41401514" if tipo == "TRIAGEM" else "10101012"
    return Guia(numero, PEDIDA, situacao, frozenset({codigo}), consulta=tipo != "TRIAGEM")


@DOIS
@pytest.mark.parametrize("numero", ["13300077", ""])
@pytest.mark.parametrize("tipo", ["Consulta - 20 min", "TRIAGEM"])
async def test_a_equipe_pediu_e_o_sistema_so_acompanha(equipe, convenio: str, numero: str, tipo: str) -> None:
    portal = Convenio(EM_ANALISE, guia(convenio, tipo=tipo.split(" ")[0]))
    feito, gravado = await equipe(convenio, tipo, portal, numero=numero)
    assert (feito["situacao"], feito["guia"]) == ("em_analise", "13300077"), feito
    assert portal.pedidos == [] and portal.vistas == ["13300077"]
    assert gravado.prints == [] and gravado.fechadas == []  # o print e o status já são da equipe


@DOIS
@pytest.mark.parametrize("numero", ["13300077", ""])
@pytest.mark.parametrize("tipo", ["Consulta - 20 min", "TRIAGEM"])
async def test_quando_a_guia_da_equipe_sai_a_agenda_vira_autorizado(equipe, convenio: str, numero: str, tipo: str) -> None:
    portal = Convenio(SAIU, guia(convenio, situacao=AUTORIZADA, tipo=tipo.split(" ")[0]))
    feito, gravado = await equipe(convenio, tipo, portal, numero=numero)
    assert (feito["situacao"], feito["guia"]) == ("autorizada", "13300077"), feito
    assert portal.pedidos == [] and [c["guide_number"] for c in gravado.fechadas] == ["13300077"]


@DOIS
@pytest.mark.parametrize("estado", ["Em Análise", "Autorizado"])
@pytest.mark.parametrize("tipo", ["Consulta - 20 min", "TRIAGEM"])
async def test_guia_que_nao_aparece_no_portal_vai_para_uma_pessoa_e_nao_gera_outra(equipe, convenio: str, estado: str, tipo: str) -> None:
    portal = Convenio(EM_ANALISE)
    feito, gravado = await equipe(convenio, tipo, portal, estado=estado)
    assert feito["situacao"] == "pessoa" and estado in feito["mensagem"], feito
    assert portal.pedidos == [] and gravado.fechadas == [] and gravado.prints == []


@DOIS
async def test_guia_da_equipe_negada_avisa(equipe, convenio: str) -> None:
    portal = Convenio({"status": "DENIED", "denial_reason": "sem cobertura"}, guia(convenio, situacao=NEGADA))
    feito, gravado = await equipe(convenio, "Consulta - 20 min", portal, numero="13300077")
    assert feito["situacao"] in ("negada", "pessoa") and portal.pedidos == [] and gravado.fechadas == []


@DOIS
async def test_sem_codigo_no_igut_nao_chuta_qual_guia_e(equipe, convenio: str) -> None:
    portal = Convenio(SAIU, guia(convenio, situacao=AUTORIZADA, tipo="TRIAGEM"))
    feito, gravado = await equipe(convenio, "TRIAGEM", portal, codigos=False)
    assert feito["situacao"] == "pessoa" and "não há código de exame" in feito["mensagem"] and portal.pedidos == [] and gravado.fechadas == []


def test_em_analise_na_agenda_nao_faz_pedido_medico_novo() -> None:
    for convenio in ("INAS - GDF", "SAUDE CAIXA"):
        slot = {**appt("TRIAGEM", conv=convenio), "status_avulso": "Em Análise"}
        assert programa.guia_na_agenda(slot) == "Em Análise"
        assert EM_USO.plan(slot).decisao == "PREPARAR"  # sabe qual é o exame, para achar a guia no portal


@DOIS
@pytest.mark.parametrize("numero", ["13300077", ""])
async def test_conferir_sem_gravar_mostra_em_analise_e_nao_autorizada(tela, settings, igut, monkeypatch, convenio: str, numero: str) -> None:  # noqa: F811
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": "0045012345678901"}, "Paciente": {"id": "2", "numerocarteiraconvenio": ""}}
    if numero:
        igut.guides["777"] = {"ConsultaGuiaOperadora": numero}
    for tipo in ("Consulta - 20 min", "TRIAGEM", "Exame que ninguém conhece"):
        [plan] = EM_USO.orders(horario(tipo, conv=convenio, esp="Ginecologista", status_avulso="Em Análise", date=DIA.isoformat()))
        browser, _ = await tela(f"?convenio={convenio}")
        out: dict = {}
        await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
        grupo, texto = out["777"]
        assert grupo == "EM ANÁLISE" and "Não pede outra" in texto, (tipo, grupo, texto)


# ---------------------------------------------------------------------- o que cada portal diz


async def test_gdf_diz_item_por_item_o_que_saiu_e_o_que_nao_saiu(tmp_path) -> None:
    gdf = MaidaGdfConnector(username="u", password="p", dry_run=False, screenshots_dir=tmp_path)

    async def le(_url):
        return {"procedimentosSolicitados": [
            {"codigoProcedimento": "50000560", "descricaoProcedimento": "Consulta nutrição", "quantidadeSolicitada": 1, "quantidadeAprovada": 1, "status": "AUTORIZADA"},
            {"codigoProcedimento": "41301048", "descricaoProcedimento": "Bioimpedância", "quantidadeSolicitada": 1, "quantidadeAprovada": 0, "status": "NEGADA"},
            {"codigoProcedimento": "50000179", "descricaoProcedimento": "Sessão", "quantidadeSolicitada": 4, "quantidadeAprovada": 2, "status": "AUTORIZADA"}]}

    async def nada(*_, **__):
        return None

    async def foto(_nome):
        return "tela.png"

    gdf._read, gdf._show_guide, gdf._screenshot = le, nada, foto
    resultado: dict = {"steps": []}
    aberta = {"idGuia": 1, "tipoGuia": "SP_SADT", "numeroGuia": "13000140", "situacaoAtual": "AUTORIZADA_PARCIALMENTE"}
    await gdf._follow(aberta, resultado, None, card_number="1", patient_cpf="1", since="2026-12-01")
    assert (resultado["status"], resultado["igut_print"], resultado["screenshot_path"]) == ("NEEDS_PERSON", "parcial", "tela.png")
    autorizado, _, negado = resultado["denial_reason"].partition("Não autorizado: ")
    assert "Consulta nutrição (50000560)" in autorizado and "Sessão (50000179), 2 de 4" in autorizado and "Bioimpedância" not in autorizado
    assert "Bioimpedância (41301048)" in negado and "Sessão (50000179), 2 de 4" in negado and "50000560" not in negado


async def test_gdf_em_analise_manda_o_print(tmp_path) -> None:
    gdf = MaidaGdfConnector(username="u", password="p", dry_run=False, screenshots_dir=tmp_path, in_analysis_wait_seconds=0)
    abertas = []

    async def mostra(guia, numero):
        abertas.append(numero)

    async def foto(_nome):
        return "tela.png"

    gdf._show_guide, gdf._screenshot = mostra, foto
    for situacao_, espera in (("EM_ANALISE", "em_analise"), ("EM_REANALISE", "em_analise"), ("NEGADA", "")):
        resultado: dict = {"steps": []}
        await gdf._follow({"idGuia": 1, "tipoGuia": "SP_SADT", "numeroGuia": "133", "situacaoAtual": situacao_}, resultado, None,
                          card_number="1", patient_cpf="1", since="2026-12-01")
        assert (resultado["igut_print"], resultado["screenshot_path"]) == (espera, "tela.png")
    assert abertas == ["133"] * 3


def _tela_caixa(*linhas: str) -> str:
    return "Autorização: 95700001\nNúmero da guia: 95700001\nSituação: FECHADA\nEventos solicitados\n" + "\n".join(linhas)


@pytest.mark.parametrize(("linhas", "tipo"), [
    (("40901300 US TRANSVAGINAL Autorizado", "40901114 US MAMAS Negado"), "parcial"),
    (("40901300 US TRANSVAGINAL Autorizado", "40901114 US MAMAS Em análise"), "em_analise"),
    (("40901300 US TRANSVAGINAL Em análise",), "em_analise"),
    (("40901300 US TRANSVAGINAL Autorizado",), ""),
    (("40901300 US TRANSVAGINAL Negado",), ""),
])
async def test_saude_caixa_so_manda_print_em_analise_ou_em_parte(linhas, tipo: str) -> None:
    caixa = BennerWesConnector(dry_run=False)

    async def foto(_nome):
        return "tela.png"

    caixa._screenshot = foto
    lido = parse_authorization_result(_tela_caixa(*linhas))
    assert (await caixa._print_for_igut(lido)).get("igut_print", "") == tipo
    if tipo == "parcial":
        assert "Autorizado: 40901300 US TRANSVAGINAL" in lido["denial_reason"] and "Negado: 40901114 US MAMAS" in lido["denial_reason"]


# ---------------------------------------------------------------------- no painel


def _carla(d: dict) -> dict:
    return next(i for i in d["itens"] if i["paciente"].startswith("CARLA"))


def test_painel_acompanha_so_as_guias_em_analise(painel) -> None:  # noqa: F811
    cliente, falsa, _ = painel
    entrar(cliente, "medico")
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    assert cliente.post("/painel/api/execucao/acompanhar").status_code == 409  # ainda não há guia em análise
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    d = esperar(cliente, lambda d: d["estado"] == "parada" and _carla(d)["situacao"] == "Em análise")
    antes, chave = list(falsa.feitos), _carla(d)["chave"]
    assert cliente.post("/painel/api/execucao/acompanhar").status_code == 200
    d = esperar(cliente, lambda d: d["estado"] == "parada" and len(falsa.feitos) > len(antes))
    assert falsa.feitos[len(antes):] == [chave]  # só ela: o resto da lista não anda
    assert _carla(d)["situacao"] == "Em análise" and not any(p["chave"] == chave for p in d["problemas"])


def test_se_o_portal_cair_a_guia_continua_em_analise(painel, monkeypatch) -> None:  # noqa: F811
    cliente, falsa, _ = painel
    entrar(cliente, "medico")
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "parada" and _carla(d)["situacao"] == "Em análise")

    async def caiu(*_):
        raise RuntimeError("o portal caiu")

    monkeypatch.setattr(falsa, "processar", caiu)
    cliente.post("/painel/api/execucao/acompanhar")
    d = esperar(cliente, lambda d: d["estado"] == "parada" and "Não consegui ver" in _carla(d)["mensagem"])
    assert _carla(d)["situacao"] == "Em análise" and not any(p["chave"] == _carla(d)["chave"] for p in d["problemas"])


def test_em_analise_na_agenda_aparece_ao_carregar_e_nao_conta_como_autorizada(painel) -> None:  # noqa: F811
    cliente, falsa, _ = painel
    planos = agenda()
    for plano in planos[:2]:
        plano.appointment["status_avulso"] = "Em Análise"

    async def lista(_dia):
        return planos

    falsa.lista = lista
    entrar(cliente)
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    d = situacao(cliente)
    assert [i["situacao"] for i in d["itens"][:2]] == ["Em análise"] * 2
    assert (d["indicadores"]["em_analise"], d["indicadores"]["autorizadas"]) == (2, 0)


async def test_a_vigia_so_liga_se_a_regra_mandar(painel, monkeypatch) -> None:  # noqa: F811
    cliente, _, _ = painel
    p = cliente.app.state.painel
    assert p._horas_da_vigia() == 24  # uma vez por dia (Lucas, 30/12/2026)
    monkeypatch.setattr(p, "_horas_da_vigia", lambda: 0)
    if p._vigia:
        p._vigia.cancel()
        p._vigia = None
    p.vigiar()
    assert p._vigia is None
    vistas = []
    monkeypatch.setattr(p, "_horas_da_vigia", lambda: 0.01 / 3600)
    monkeypatch.setattr(p, "acompanhar", lambda por: vistas.append(por))
    p.vigiar()
    vigia = p._vigia
    p.vigiar()
    assert p._vigia is vigia  # uma só
    await asyncio.sleep(0.1)
    vigia.cancel()
    assert vistas and set(vistas) == {"Sistema"}


async def test_a_vigia_olha_uma_vez_por_dia_e_so_com_o_igut_aberto(painel, monkeypatch) -> None:  # noqa: F811
    """Abrir o painel de manhã não espera mais 24 horas, reabrir à tarde não repete, e sem o iGUT ela não prende a fila."""
    cliente, _, _ = painel
    central, vistas = cliente.app.state.painel, []
    monkeypatch.setattr("core.api.painel.VIGIA_OLHA_A_CADA", 0.01)
    monkeypatch.setattr(central, "acompanhar", lambda por: vistas.append(por))

    async def olha(aviso: str = "") -> int:
        async def pronto() -> str:
            return aviso
        monkeypatch.setattr(central.automacao, "igut_pronto", pronto)
        vistas.clear()
        vigia = asyncio.create_task(central._vigiar(24 * 3600))
        await asyncio.sleep(0.08)
        vigia.cancel()
        return len(vistas)

    assert await olha() > 0  # nunca olhou
    assert await olha("O iGUT está fechado.") == 0
    central.store.nova_execucao(AMANHA, "Sistema")
    assert await olha() == 0  # já olhou hoje
    with central.store._connect() as conn:
        conn.execute("UPDATE painel_execucoes SET iniciado_em = ?", ((datetime.now().astimezone() - timedelta(hours=25)).isoformat(),))
    assert await olha() > 0
    central.store.nova_execucao(AMANHA, "DR. FICTICIO")
    assert await olha() > 0  # execução de uma pessoa não conta
