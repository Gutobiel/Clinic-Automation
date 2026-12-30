"""Documento único (29/12/2026), erro 3: "O iGUT não está aberto" parava uma paciente atrás da outra, com um aviso para cada uma."""
from __future__ import annotations

import asyncio
import time
import types

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright
from test_erro1_aprovacao import CONVENIOS, Automacao, preparar
from test_painel import AMANHA, entrar, esperar, situacao

from core.api import painel as modulo
from core.api.app import create_app
from core.api.painel import AutomacaoReal, Painel
from core.config.settings import AppSettings
from core.connectors import igut_session
from core.connectors.igut_session import IgutForaDoAr, falha_do_igut, garantir, tela_inicial
from core.orchestrator.runner import GuideOrchestrator

MEDICO = "DR MARCONDES GADELHA JUNIOR"
URL = "http://igut.exemplo/"
CASA = '<style>.modal{display:none;position:fixed;top:0;left:0;background:#fff}.modal.in{display:block}</style><header><a href="#">MARCONDES.JUNIOR</a></header>'
JANELA = '''<div class="modal in" id="myModal2"><button class="close" onclick="this.parentNode.classList.remove('in')">x</button><span>ana.exemplo</span></div>'''


@pytest.fixture
async def igut(monkeypatch):
    """Um iGUT de mentira: `telas` é o que ele mostra a cada vez que a tela inicial é aberta (a última se repete)."""
    monkeypatch.setattr(igut_session, "ESPERAS", (0, 0.05, 0.05))
    monkeypatch.setattr(igut_session, "OLHAR", 0.5)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        page.telas, page.vezes = [CASA], 0  # type: ignore[attr-defined]

        async def serve(route) -> None:
            tela = page.telas[min(page.vezes, len(page.telas) - 1)]
            page.vezes += 1
            await route.fulfill(content_type="text/html; charset=utf-8", body=tela)

        await page.route("**/*", serve)
        yield page
        await browser.close()


async def test_janela_esquecida_aberta_nao_e_queda(igut) -> None:
    igut.telas = [CASA + JANELA]
    await igut.goto(URL)
    await garantir(igut, URL, MEDICO)
    assert igut.vezes == 1  # nem precisou recarregar


async def test_tenta_tres_vezes_antes_de_dizer_que_caiu(igut) -> None:
    igut.telas = ["<p>Carregando</p>", "<p>Erro 502</p>", CASA]
    await igut.goto(URL)
    await garantir(igut, URL, MEDICO)
    assert igut.vezes == 3


@pytest.mark.parametrize("tela, aviso", [
    ("<p>Erro 502</p>", "não está aberto com o login de"), (CASA.replace("MARCONDES.JUNIOR", "CARLA.OUTRA"), "aberto com o login CARLA.OUTRA")])
async def test_caiu_mesmo_diz_o_que_fazer(igut, tela, aviso) -> None:
    igut.telas = [tela]
    await igut.goto(URL)
    with pytest.raises(IgutForaDoAr, match=aviso):
        await garantir(igut, URL, MEDICO)
    assert igut.vezes == 3


async def test_tela_inicial_fecha_os_avisos(igut) -> None:
    igut.telas = [CASA + JANELA]
    assert await tela_inicial(igut, URL)
    assert await igut.locator(".modal.in").count() == 0


@pytest.mark.parametrize("texto, sim", [
    ("Não pedi a guia: O iGUT não mostrou a guia. Confira se o login ainda está aberto.", True),
    ("Não comecei este. O login do iGUT caiu.", True), ("O login é 'não identificado', mas este pedido é de DR X. Entre com o login certo.", True),
    ("PRECISA DE ALGUÉM: nome diferente no GDF", False), ("Não encontrei na tela: exame US Transvaginal.", False), ("", False)])
def test_o_que_e_falha_do_igut(texto, sim) -> None:
    assert falha_do_igut(texto) is sim


# ---------------------------------------------------------------- a automação de verdade, entre uma paciente e outra


@pytest.mark.parametrize("erro", [False, True])
async def test_volta_para_a_tela_inicial_com_ou_sem_erro(igut, tmp_path, monkeypatch, erro) -> None:
    await igut.goto(URL)
    chamadas: list[str] = []

    async def igut_page(*_a) -> object:
        return igut

    async def authorize(_browser, _settings, _unidade, plans, renew) -> dict:
        chamadas.append("guia")
        await igut.evaluate("document.body.insertAdjacentHTML('beforeend', '<div class=\"modal in\"><span>ana.exemplo</span></div>')")
        if erro:
            raise RuntimeError("o portal caiu no meio")
        return {plans[0].chave: {"situacao": "pessoa", "mensagem": "Não pedi a guia: O iGUT não mostrou a guia.", "guia": ""}}

    programa = types.SimpleNamespace(cdp_ready=lambda: True, DEBUG_PORT=9223, igut_page=igut_page, refuse=None, load_done=dict, drop_expired=lambda *_a: None, authorize=authorize)
    real = AutomacaoReal(AppSettings(db_path=str(tmp_path / "x.db"), igut_web_url=URL))
    monkeypatch.setattr(real, "_programa", lambda: programa)
    monkeypatch.setattr(real, "_medico", lambda: MEDICO)

    async def browser(_pw) -> None:
        return None

    monkeypatch.setattr(real, "_browser", browser)
    plano = types.SimpleNamespace(decisao="PULAR", chave="1", appointment={})
    if erro:
        with pytest.raises(RuntimeError, match="portal caiu"):
            await real.processar([plano], None, set())
    else:
        res = await real.processar([plano], None, set())
        assert res["1"]["situacao"] == "igut_fora"  # não vira problema da paciente
    assert chamadas == ["guia"] and igut.vezes == 2 and await igut.locator(".modal.in").count() == 0


async def test_chrome_fechado_nao_marca_a_paciente(tmp_path, monkeypatch) -> None:
    real = AutomacaoReal(AppSettings(db_path=str(tmp_path / "x.db")))
    monkeypatch.setattr(real, "_programa", lambda: types.SimpleNamespace(cdp_ready=lambda: False, DEBUG_PORT=9223))
    with pytest.raises(IgutForaDoAr, match="Chrome do iGUT está fechado"):
        await real.processar([], None, set())
    assert "Chrome do iGUT está fechado" in await real.igut_pronto()


# ---------------------------------------------------------------- a fila do painel, no GDF e no Saúde Caixa


class ComQuedas(Automacao):
    """`caido`: o iGUT está fora. `falhas`: chave -> quantas vezes o iGUT falha no meio dela, mesmo estando de pé."""

    def __init__(self, conv: str) -> None:
        super().__init__(conv)
        self.caido, self.falhas = "", {}

    async def igut_pronto(self) -> str:
        return self.caido

    async def processar(self, plans: list, approval, renew: set) -> dict:
        if self.caido:
            raise IgutForaDoAr(self.caido)
        out = await super().processar(plans, approval, renew)
        for p in plans:
            nome = p.appointment["patient"]["name"]
            if self.falhas.get(nome):
                self.falhas[nome] -= 1
                out[p.chave] = {"situacao": "igut_fora", "mensagem": "O iGUT não mostrou a guia.", "guia": ""}
        return out


@pytest.fixture(params=CONVENIOS)
def fila(request, tmp_path, monkeypatch):
    monkeypatch.setenv("PAINEL_SENHA_MEDICO", "senha-do-medico")
    monkeypatch.setenv("PAINEL_SENHA_EQUIPE", "senha-da-equipe")
    settings = AppSettings(db_path=str(tmp_path / "jobs.db"), downloads_dir=str(tmp_path / "baixados"))
    falsa = ComQuedas(request.param)
    central = Painel(settings, falsa, medico="DR. FICTICIO")
    central.espera_igut = 0.05
    with TestClient(create_app(settings, GuideOrchestrator(settings), central)) as cliente:
        entrar(cliente, "medico")
        preparar(cliente, [AMANHA])
        cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
        yield cliente, falsa, central


def prontas(d: dict) -> set[str]:
    return {i["paciente"] for i in d["itens"] if i["situacao"] == "Autorizada"}


TODAS = {"ANA FICTICIA", "BETE FICTICIA", "CORA FICTICIA"}


def test_fila_espera_com_um_aviso_so_e_continua_sozinha(fila) -> None:
    cliente, falsa, _ = fila
    falsa.caido = "O iGUT saiu do login. Entre no iGUT com o login do médico."
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "pausada")
    time.sleep(0.4)  # várias conferências depois, continua um aviso só
    d = situacao(cliente)
    assert "saiu do login" in d["aviso_igut"] and prontas(d) == set() and d["indicadores"]["problemas"] == 0
    assert sum("A fila parou para esperar o iGUT" in linha["texto"] for linha in d["log"]) == 1
    falsa.caido = ""  # alguém entrou de novo no iGUT; ninguém clica em nada no painel
    esperar(cliente, lambda d: d["estado"] == "parada")
    d = situacao(cliente)
    assert prontas(d) == TODAS and d["aviso_igut"] == "" and len(falsa.feitos) == len(set(falsa.feitos)) == 3
    assert not [p for p in d["problemas"] if "iGUT" in p["mensagem"]]


def test_falha_no_meio_e_refeita_uma_vez_e_depois_vai_para_uma_pessoa(fila) -> None:
    cliente, falsa, _ = fila
    falsa.falhas = {"ANA FICTICIA": 1, "CORA FICTICIA": 5}
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "parada")
    d = situacao(cliente)
    assert prontas(d) == {"ANA FICTICIA", "BETE FICTICIA"}
    [cora] = [i for i in d["itens"] if i["paciente"] == "CORA FICTICIA"]
    assert cora["situacao"] == "Precisa de alguém" and falsa.falhas["CORA FICTICIA"] == 3  # tentou duas vezes, não para sempre


def test_parar_funciona_enquanto_espera_o_igut(fila) -> None:
    cliente, falsa, _ = fila
    falsa.caido = "O iGUT não respondeu."
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "pausada")
    assert cliente.post("/painel/api/execucao/parar").status_code == 200
    esperar(cliente, lambda d: d["estado"] == "parada")
    assert situacao(cliente)["indicadores"]["pendentes"] == 4 and falsa.feitos == []  # as 3 dela e a que é para uma pessoa


def test_o_que_parou_na_versao_antiga_volta_sozinho_para_a_fila(fila) -> None:
    """Os 45 de 29/12/2026: marcados com "O programa parou nesta paciente: O iGUT não está aberto..."."""
    cliente, falsa, central = fila
    for item in central.itens_ativos(AMANHA):
        if item["paciente"] in TODAS:
            aviso = f"O programa parou nesta paciente: O iGUT não está aberto com o login de {MEDICO}. Entre no iGUT e tente de novo."
            central.store.atualizar_item(AMANHA, item["chave"], etapa="concluido", situacao="Precisa de alguém", mensagem=aviso)
            central.store.problema(AMANHA, item["chave"], f"Precisa de alguém: {aviso}")
    assert situacao(cliente)["indicadores"]["problemas"] == 3
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "parada")
    d = situacao(cliente)
    assert prontas(d) == TODAS and all(p["resolvido_por"] == "Sistema" for p in d["problemas"] if "iGUT" in p["mensagem"])


def test_erro_em_branco_vira_frase(fila) -> None:
    assert "demorou demais" in modulo._motivo(asyncio.TimeoutError())
