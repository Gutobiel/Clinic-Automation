"""Guia com pedido médico no GDF, numa réplica das telas do portal. Tudo aqui é fictício."""
from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_medical_orders import MARCONDES, ROOT

from core.config.settings import load_tenant_pack
from core.connectors import maida_gdf
from core.connectors.maida_gdf import (
    MaidaGdfConnector,
    SpSadtRequest,
    check_sp_sadt_summary,
    gdf_beneficiary_matches,
    gdf_guide_status,
    gdf_professional_matches,
)

REGRAS = load_tenant_pack("nova-gesta").portals["gdf_saude"]["sp_sadt"]
HOJE = date.today().isoformat()
NOME, CARTAO, CPF = "PACIENTE TESTE SILVA", "0012345678", "52998224725"
MARCIA = "MARCIA MARIA HOLANDA RODRIGUES VASCONCELOS"
TELA = (ROOT / "tests/fixtures/gdf_replica.html").read_text(encoding="utf-8")


def pedido(tmp_path: Path, **muda) -> SpSadtRequest:
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(b"%PDF-1.4 pedido assinado")
    base = {
        "card_number": CARTAO, "patient_cpf": CPF, "patient_name": NOME, "requester_name": MARCONDES, "requester_crm": "17641",
        "executor_name": f"Dra. {MARCIA}", "executor_crm": "17506", "specialty": "Ginecologista", "codes": ("41401514",), "cid": "R06.0",
        "order_pdf": pdf, "order_date": HOJE,
    }
    return SpSadtRequest(**{**base, **muda})


class Portal:
    """O lado do convênio: responde às telas e à leitura do histórico, e guarda tudo o que chega."""

    def __init__(self, resposta: str = "AUTORIZADA", **cenario) -> None:
        self.resposta, self.cenario = resposta, cenario
        self.guias: list[dict] = []
        self.enviados: list[dict] = []
        self.capturados: list[str] = []
        self.cancelamentos = 0
        self.linha: list[str] = []  # a ordem em que as coisas aconteceram
        self.cai_no_envio = False  # o envio chega ao convênio, mas a resposta se perde
        self.some_no_envio = False  # o envio nem chega
        self.recusa = ""  # o aviso vermelho que o portal mostra no lugar de criar a guia

    def guia(self, codigo: str = "41401514", situacao: str = "AUTORIZADA", cartao: str = CARTAO, dia: str = HOJE, tipo: str = "SP_SADT") -> dict:
        n = len(self.guias) + 1
        nova = {
            "idGuia": f"guia-{n}", "tipoGuia": tipo, "data": f"{dia}T10:00:00", "codBeneficiario": cartao, "cpfBeneficiario": "",
            "numeroGuia": f"1320000{n}", "senha": f"90{n}", "situacaoAtual": situacao, "codigo": codigo,
        }
        self.guias.insert(0, nova)
        return nova

    def le(self, url: str) -> dict:
        if "historico/prestador" in url:
            return {"content": [dict(g) for g in self.guias]}
        guia = next(g for g in self.guias if g["idGuia"] == url.split("guiaspsadt-v2/" if "guiaspsadt-v2/" in url else "guia-consulta-cadastro/")[1].split("/")[0])
        itens = [{"codigoProcedimento": c} for c in guia["codigo"].split()]
        return {"numeroGuia": guia["numeroGuia"], "situacao": guia["situacaoAtual"], "dataVencimento": "2027-01-26", "procedimentosSolicitados": itens}

    async def atende(self, route) -> None:
        url, metodo = route.request.url, route.request.method
        if metodo == "OPTIONS" or "maida.health" not in url:
            await route.fulfill(status=204, headers=CORS)
        elif url.startswith("https://gdf.maida.health"):
            await route.fulfill(body=TELA, content_type="text/html")
        elif metodo == "GET":
            await route.fulfill(json=self.le(url), headers=CORS)
        elif url.endswith("/guiaspsadt-v2"):
            self.linha.append("envio")
            if self.some_no_envio:
                await route.abort()
                return
            if self.recusa:
                await route.fulfill(status=400, body=self.recusa, headers=CORS)
                return
            corpo = json.loads(route.request.post_data)
            self.enviados.append(corpo)
            self.guia(" ".join(i[0] for i in corpo["itens"]), self.resposta)
            await (route.abort() if self.cai_no_envio else route.fulfill(json={}, headers=CORS))
        elif url.endswith("/executar"):
            guia = next(g for g in self.guias if g["idGuia"] in url)
            guia["situacaoAtual"] = "EXECUTADA"
            self.capturados.append(route.request.post_data)
            await route.fulfill(json={}, headers=CORS)
        else:
            self.cancelamentos += 1
            await route.fulfill(json={}, headers=CORS)


CORS = {"access-control-allow-origin": "*", "access-control-allow-headers": "*", "access-control-allow-methods": "*"}


@pytest.fixture
def conector(monkeypatch, tmp_path):
    rapido = SimpleNamespace(
        sleep=lambda s: asyncio.sleep(s * 0.06), get_running_loop=asyncio.get_running_loop, Future=asyncio.Future,
    )
    monkeypatch.setattr(maida_gdf, "asyncio", rapido)

    def novo(portal: Portal, **opcoes) -> MaidaGdfConnector:
        class NaReplica(MaidaGdfConnector):
            _TYPING_MS = 0

            async def start(self) -> None:
                await super().start()
                await self._context.route("**/*", portal.atende)
                await self._context.add_init_script(f"sessionStorage.cenario = {json.dumps(json.dumps(portal.cenario))}")

            async def _read(self, url: str) -> dict:  # esta leitura não passa pelas telas
                if not self._history:
                    await self._open_history()
                assert self._history["headers"]["authorization"] == "Bearer teste"
                return portal.le(url)

        return NaReplica(
            username="clinica", password="senha", headless=True, slow_mo=0, downloads_dir=tmp_path / "baixados", screenshots_dir=tmp_path / "telas",
            in_analysis_wait_seconds=0, in_analysis_poll_interval_seconds=1, **opcoes,
        )

    return novo


async def pede(conector, portal: Portal, tmp_path: Path, **muda) -> dict:
    async with conector(portal) as gdf:
        return await gdf.authorize_with_order(
            pedido(tmp_path, **muda), REGRAS, sent=lambda: portal.linha.append("aviso"), pdf_dest=tmp_path / "guia.pdf",
        )


async def procura(conector, portal: Portal, tmp_path: Path, numero: str = "", codigos: tuple[str, ...] = ()) -> dict:
    async with conector(portal) as gdf:
        return await gdf.fetch_guide(numero, card_number=CARTAO, patient_cpf=CPF, since=HOJE, codes=codigos, pdf_dest=tmp_path / "guia.pdf")


async def test_pede_a_guia_com_o_pedido_anexado_uma_vez_so(conector, tmp_path) -> None:
    portal = Portal()
    r = await pede(conector, portal, tmp_path)
    assert (r["status"], r["guide_number"], r["auth_password"], r["validity_date"]) == ("AUTHORIZED", "13200001", "901", "26/01/2027"), r
    [enviado] = portal.enviados
    assert enviado["cartao"] == CARTAO and enviado["arquivo"] == "%PDF-1.4 pedido assinado"
    assert enviado["itens"] == [["41401514", "Oximetria Nao Invasiva", "1"]]
    assert enviado["campos"][:9] == [
        "17641 - MARCONDES CARNEIRO LEITE JUNIOR", "999999 - CBO do prestador solicitante desconhecido ou não informado", "01 - Ambulatorial",
        "GINECOLOGIA E OBSTETRICIA", "1 - Eletivo", "23 - Exame", "R060 - Dispnéia", "17506 - MARCIA MARIA HOLANDA RODRIGUES VASCONCEL",
        "999999 - CBO do prestador solicitante desconhecido ou não informado",
    ]
    assert portal.linha == ["aviso", "envio"]  # o registro de que foi enviado vem antes do clique
    assert portal.capturados == ["1"] and portal.cancelamentos == 0
    assert Path(r["pdf_path"]).read_bytes() == b"%PDF-1.4 guia 13200001"


async def test_lista_que_muda_no_meio_do_clique_nao_troca_a_escolha(conector, tmp_path) -> None:
    portal = Portal(redesenha=1)
    r = await pede(conector, portal, tmp_path, codes=("40901300", "40901122"))
    assert r["status"] == "AUTHORIZED", r
    assert portal.enviados[0]["campos"][2:8] == [
        "01 - Ambulatorial", "GINECOLOGIA E OBSTETRICIA", "1 - Eletivo", "23 - Exame", "R060 - Dispnéia", "17506 - MARCIA MARIA HOLANDA RODRIGUES VASCONCEL",
    ]
    assert [i[0] for i in portal.enviados[0]["itens"]] == ["40901300", "40901122"]


async def test_opcao_repetida_na_lista_e_uma_so(conector, tmp_path) -> None:
    """No GDF real, "Z014 - Exame ginecológico (geral) (de rotina)" aparece duas vezes, igual."""
    portal = Portal(cidduplo=1)
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "AUTHORIZED" and portal.enviados[0]["campos"][6] == "R060 - Dispnéia", r


async def test_item_que_demora_a_entrar_na_lista(conector, tmp_path) -> None:
    """No GDF real, a coleta (41301099) leva alguns segundos para aparecer na lista de itens."""
    portal = Portal(devagar=1)
    r = await pede(conector, portal, tmp_path, codes=("40901300", "40901122"))
    assert r["status"] == "AUTHORIZED" and [i[0] for i in portal.enviados[0]["itens"]] == ["40901300", "40901122"], r


async def test_guia_pelo_numero_de_outro_procedimento_para(conector, tmp_path) -> None:
    portal = Portal()
    portal.guia("41401514", "EXECUTADA")
    r = await procura(conector, portal, tmp_path, numero="13200001", codigos=("41301099",))
    assert r["status"] == "NEEDS_PERSON" and "outro procedimento" in r["denial_reason"], r
    certo = await procura(conector, portal, tmp_path, numero="13200001", codigos=("41401514",))
    assert certo["status"] == "AUTHORIZED", certo


async def test_guia_com_varios_itens_captura_todos(conector, tmp_path) -> None:
    portal = Portal()
    r = await pede(conector, portal, tmp_path, codes=("40901300", "40901122"))
    assert r["status"] == "AUTHORIZED" and [i[0] for i in portal.enviados[0]["itens"]] == ["40901300", "40901122"]
    assert portal.capturados == ["2"]


async def test_campo_que_demora_a_mostrar_a_escolha_nao_vira_problema(conector, tmp_path) -> None:
    """Portal lento: o valor aparece no campo só uns 2 s depois do clique (aqui o relógio do programa anda 16 vezes mais rápido)."""
    portal = Portal(campolento=120)
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "AUTHORIZED" and len(portal.enviados) == 1, r


async def test_campo_que_nunca_fica_com_a_escolha_para_antes_de_enviar(conector, tmp_path) -> None:
    portal = Portal(campolento=60_000)
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "NEEDS_PERSON" and "não ficou com" in r["denial_reason"] and portal.enviados == [], r


@pytest.mark.parametrize(("cenario", "muda", "motivo"), [
    ({"nome": "PACIENTE TESTE SOUZA"}, {}, "não mostrou este nome com este número"),
    ({}, {"card_number": "0099999999"}, "não mostrou este nome com este número"),
    ({"trocacartao": "0099999999"}, {}, "a carteirinha"),
    ({"semcid": 1}, {}, "CID-10 (Principal)"),
    ({}, {"cid": "Z34.9"}, "CID-10 (Principal)"),
    ({"semexecutante": 1}, {}, "Profissional executante"),
    ({}, {"executor_crm": "11111"}, "Profissional executante"),
    ({"apaga": 1}, {}, "mudou sozinho"),
    ({}, {"codes": ("41401599",)}, "41401599"),
    ({}, {"requester_name": "Outro Médico Qualquer"}, "Profissional solicitante"),
])
async def test_qualquer_diferenca_para_antes_de_enviar(conector, tmp_path, cenario: dict, muda: dict, motivo: str) -> None:
    portal = Portal(**cenario)
    r = await pede(conector, portal, tmp_path, **muda)
    assert r["status"] == "NEEDS_PERSON" and motivo in r["denial_reason"], r
    assert portal.enviados == [] and portal.linha == []


async def test_guia_que_ja_existe_nao_e_pedida_de_novo(conector, tmp_path) -> None:
    portal = Portal()
    portal.guia(situacao="AUTORIZADA")
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "NEEDS_PERSON" and "já tem guia deste exame" in r["denial_reason"] and "13200001" in r["denial_reason"]
    assert portal.enviados == []


async def test_guia_antiga_negada_ou_de_outra_pessoa_nao_impede(conector, tmp_path) -> None:
    portal = Portal()
    portal.guia(situacao="NEGADA")
    portal.guia(situacao="CANCELADA")
    portal.guia(cartao="0088888888")
    portal.guia(codigo="40901300")
    portal.guia(dia="2026-01-05")
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "AUTHORIZED" and r["guide_number"] == "13200006" and len(portal.enviados) == 1


async def test_se_a_internet_cai_no_envio_procura_a_guia_em_vez_de_mandar_outra(conector, tmp_path) -> None:
    portal = Portal()
    portal.cai_no_envio = True
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "AUTHORIZED" and len(portal.enviados) == 1

    # O envio não chegou, mas o programa não tem como saber: chama uma pessoa, sem insistir.
    perdido = Portal()
    perdido.some_no_envio = True
    r = await pede(conector, perdido, tmp_path)
    assert r["status"] == "NEEDS_PERSON" and "não envia de novo" in r["denial_reason"] and perdido.linha == ["aviso", "envio"]


async def test_depois_de_uma_parada_no_meio_so_procura_a_guia(conector, tmp_path) -> None:
    portal = Portal()
    portal.guia()
    portal.guia(codigo="40901300")
    portal.guia(codigo="10101012", tipo="GUIA_DE_CONSULTA")
    r = await procura(conector, portal, tmp_path, codigos=("41401514",))
    assert (r["status"], r["guide_number"]) == ("AUTHORIZED", "13200001")
    r = await procura(conector, portal, tmp_path)  # a da consulta, que não tem pedido
    assert (r["status"], r["guide_number"], portal.linha) == ("AUTHORIZED", "13200003", [])
    vazio = Portal()
    r = await procura(conector, vazio, tmp_path, codigos=("41401514",))
    assert r["status"] == "NEEDS_PERSON" and "não pede outra" in r["denial_reason"] and vazio.linha == []


@pytest.mark.parametrize(("resposta", "status"), [("EM_ANALISE", "IN_ANALYSIS"), ("NEGADA", "DENIED"), ("AUTORIZADA_PARCIALMENTE", "NEEDS_PERSON")])
async def test_o_que_nao_foi_autorizado_nao_e_capturado(conector, tmp_path, resposta: str, status: str) -> None:
    portal = Portal(resposta)
    r = await pede(conector, portal, tmp_path)
    assert (r["status"], r["guide_number"]) == (status, "13200001") and "13200001" in r["denial_reason"]
    assert len(portal.enviados) == 1 and portal.capturados == [] and not r["pdf_path"]


async def test_acompanha_a_guia_em_analise_sem_pedir_outra(conector, tmp_path) -> None:
    portal = Portal()
    guia = portal.guia(situacao="EM_ANALISE")

    assert (await procura(conector, portal, tmp_path, guia["numeroGuia"]))["status"] == "IN_ANALYSIS"
    guia["situacaoAtual"] = "AUTORIZADA"
    r = await procura(conector, portal, tmp_path, guia["numeroGuia"])
    assert (r["status"], r["validity_date"]) == ("AUTHORIZED", "26/01/2027") and portal.capturados == ["1"]
    # A equipe já capturou: só imprime.
    r = await procura(conector, portal, tmp_path, guia["numeroGuia"])
    assert r["status"] == "AUTHORIZED" and portal.capturados == ["1"] and Path(r["pdf_path"]).is_file()
    assert (await procura(conector, portal, tmp_path, "99999999"))["status"] == "NEEDS_PERSON"
    assert portal.enviados == [] and portal.cancelamentos == 0


def test_so_aceita_o_mesmo_profissional_e_a_mesma_paciente() -> None:
    opcao = "17506 - MARCIA MARIA HOLANDA RODRIGUES VASCONCEL"  # o portal corta em 40 letras
    assert gdf_professional_matches(opcao, f"Dra. {MARCIA}")
    assert not gdf_professional_matches("17506 - MARCIA MARIA HOLANDA", MARCIA) and not gdf_professional_matches(opcao, "MARCIA MARIA")
    linha = f"{NOME}\nCartão: {CARTAO}"
    assert gdf_beneficiary_matches(linha, name="Paciente  Teste Silva", card="0012345678", cpf="")
    for errado in ({"name": "Paciente Teste"}, {"card": "0012345679"}, {"card": "12345678"}, {"card": ""}, {"name": ""}):
        certo = {"name": "Paciente Teste Silva Souza" if errado.get("name") == "Paciente Teste" else NOME, "card": CARTAO, "cpf": ""}
        assert not gdf_beneficiary_matches(linha, **{**certo, **{k: v for k, v in errado.items() if v != "Paciente Teste"}})


def test_resposta_do_convenio_so_vale_se_for_conhecida() -> None:
    seen = {s: gdf_guide_status(s) for s in ("AUTORIZADA", "EXECUTADA", "NEGADA", "CANCELADA", "AUTORIZADA_PARCIALMENTE", "EM_ANALISE", "COISA_NOVA", "")}
    assert seen == {
        "AUTORIZADA": "AUTHORIZED", "EXECUTADA": "AUTHORIZED", "NEGADA": "DENIED", "CANCELADA": "NEEDS_PERSON",
        "AUTORIZADA_PARCIALMENTE": "NEEDS_PERSON", "EM_ANALISE": "IN_ANALYSIS", "COISA_NOVA": "IN_ANALYSIS", "": "IN_ANALYSIS",
    }


def test_resumo_vazio_ou_trocado_nunca_libera(tmp_path) -> None:
    assert len(check_sp_sadt_summary("", pedido(tmp_path), REGRAS)) == 8


async def test_quantidade_do_igut_vai_na_guia(conector, tmp_path) -> None:
    """Axilas bilaterais vão com quantidade 2, como a equipe pede no GDF. O resto vai com 1."""
    portal = Portal()
    r = await pede(conector, portal, tmp_path, codes=("40901122", "40901203", "40901211"), quantities=(("40901211", 2),))
    assert r["status"] == "AUTHORIZED", r
    assert [(i[0], i[2]) for i in portal.enviados[0]["itens"]] == [("40901122", "1"), ("40901203", "1"), ("40901211", "2")]


def test_resumo_com_outra_quantidade_nao_libera(tmp_path) -> None:
    pedido2 = pedido(tmp_path, codes=("40901211", "40901122"), quantities=(("40901211", 2),))

    def resumo(*qtd: str) -> str:
        return "".join(f"25- Código do procedimento\n{c}\n27- Qtde. solicitada\n{q}\n" for c, q in zip(("40901211", "40901122"), qtd))

    assert "a quantidade" not in check_sp_sadt_summary(resumo("2", "1"), pedido2, REGRAS)
    for errado in (("1", "1"), ("2", "2"), ("1", "2")):
        assert "a quantidade" in check_sp_sadt_summary(resumo(*errado), pedido2, REGRAS), errado
    assert "a quantidade" in check_sp_sadt_summary(resumo("2", "1"), pedido(tmp_path, codes=("40901211", "40901122")), REGRAS)


FISIO = ("50000179", "20203020", "20103131")


def mes_que_vem() -> str:
    d = date.today().replace(day=1)
    return (date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)).isoformat()[:7]


async def test_fisioterapia_pede_a_guia_do_mes_com_os_codigos_da_ultima(conector, tmp_path) -> None:
    """Fisioterapia no GDF: uma guia por mês. Os códigos vêm da última guia de fisioterapia; a quantidade, das sessões."""
    portal = Portal()
    antes = (date.fromisoformat(HOJE) - timedelta(days=30)).isoformat()
    portal.guia(codigo="50000179 20203020 40104010", situacao="EXECUTADA", dia=antes)  # a do mês passado, com dinamometria
    mes = mes_que_vem()
    r = await pede(conector, portal, tmp_path, codes=FISIO, cid="R10.2", package_month=mes, sessions=4, session_code="50000179")
    assert r["status"] == "AUTHORIZED", (r.get("denial_reason"), r.get("errors"), r.get("steps"))
    [enviado] = portal.enviados
    assert [i[0] for i in enviado["itens"]] == ["50000179", "20203020", "40104010"]  # os da última guia, não os padrão
    # Como a equipe: fisioterapia vai como "Outras Terapias", com o CID R10.2.
    assert "03 - Outras Terapias" in enviado["campos"] and any(str(v).startswith("R102") for v in enviado["campos"])
    assert any(f"Pacote de {mes}: 4 sessões" in p for p in r["steps"])


async def test_fisioterapia_com_a_guia_do_mes_ja_pedida_nao_envia_outra(conector, tmp_path) -> None:
    portal = Portal()
    mes = mes_que_vem()
    portal.guia(codigo="50000179 20203020 20103131", situacao="AUTORIZADA", dia=f"{mes}-03")  # a equipe já pediu
    r = await pede(conector, portal, tmp_path, codes=FISIO, package_month=mes, sessions=3, session_code="50000179")
    assert portal.enviados == [] and r["guide_number"] == "13200001", r
    assert any("já existe no GDF: nada foi enviado" in p for p in r["steps"])


async def test_guia_do_mes_negada_fica_com_uma_pessoa(conector, tmp_path) -> None:
    portal = Portal()
    portal.guia(codigo="40901300", situacao="AUTORIZADA")  # só um exame, nenhuma fisioterapia antes
    portal.guia(codigo="50000179 20203020", situacao="NEGADA", dia=f"{mes_que_vem()}-02")  # negada não serve de modelo
    r = await pede(conector, portal, tmp_path, codes=FISIO, package_month=mes_que_vem(), sessions=4, session_code="50000179")
    assert r["status"] == "NEEDS_PERSON" and "negou a guia de fisioterapia deste mês" in r["denial_reason"] and portal.enviados == []


async def test_guia_da_primeira_consulta_nao_serve_de_modelo_para_as_sessoes(conector, tmp_path) -> None:
    """A paciente já fez a primeira consulta (50000144): as sessões vão com sessão + biofeedback, uma por semana (documento único, 4.2)."""
    portal = Portal()
    antes = (date.fromisoformat(HOJE) - timedelta(days=20)).isoformat()
    portal.guia(codigo="50000179 50000144 40104010", situacao="AUTORIZADA", dia=antes)
    r = await pede(conector, portal, tmp_path, codes=("50000179", "20103131"), cid="R10.2", package_month=mes_que_vem(), sessions=4,
                   session_code="50000179", consult_codes=("50000144",))
    assert r["status"] == "AUTHORIZED", (r.get("denial_reason"), r.get("errors"), r.get("steps"))
    [enviado] = portal.enviados
    assert [i[0] for i in enviado["itens"]] == ["50000179", "20103131"]


@pytest.mark.parametrize(("nome", "codigo", "consulta"), [("fonoaudiologia", "50000616", "50000586"), ("psicologia", "50000470", "")])
async def test_fono_e_psicologia_tambem_vao_numa_guia_por_mes(conector, tmp_path, nome, codigo, consulta) -> None:
    portal = Portal()
    portal.guia(codigo=codigo, situacao="AUTORIZADA", dia=f"{mes_que_vem()}-04")
    r = await pede(conector, portal, tmp_path, codes=(codigo,), package_month=mes_que_vem(), sessions=4, session_code=codigo,
                   package_name=nome, consult_codes=tuple(filter(None, [consulta])))
    assert portal.enviados == [] and r["guide_number"] == "13200001" and any(f"A guia de {nome} de" in p for p in r["steps"])


async def test_guia_da_equipe_pedida_antes_do_pedido_do_sistema_tambem_impede(conector, tmp_path) -> None:
    """A equipe pediu a mesma guia há poucos dias, com outro pedido (fora do iGUT): o sistema não pede outra."""
    portal = Portal()
    portal.guia(situacao="EM_ANALISE", dia=(date.fromisoformat(HOJE) - timedelta(days=5)).isoformat())
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "NEEDS_PERSON" and "já tem guia deste exame" in r["denial_reason"] and portal.enviados == []


def test_tipo_de_atendimento_pelo_codigo() -> None:
    """Exame, terapia e consulta de nutrição: o tipo de atendimento é o que a equipe usa no GDF."""
    from core.connectors.maida_gdf import MaidaNeedsPersonError, sp_sadt_rules
    assert sp_sadt_rules(REGRAS, ("41401514",))["tipo_atendimento"] == "23 - Exame"
    assert sp_sadt_rules(REGRAS, ("50000179", "20203020", "20103131"))["tipo_atendimento"] == "03 - Outras Terapias"
    assert sp_sadt_rules(REGRAS, ("50000560", "20101090", "41301048"))["tipo_atendimento"] == "04 - Consulta"
    with pytest.raises(MaidaNeedsPersonError):
        sp_sadt_rules(REGRAS, ("50000179", "50000560"))


async def test_aviso_do_portal_no_lugar_da_guia_e_lido_e_nada_fica_como_enviado(conector, tmp_path) -> None:
    """Caso real de 30/12/2026: o GDF mostrou um aviso vermelho e não criou a guia. O motivo tem que chegar à pessoa."""
    portal = Portal()
    portal.recusa = "O item 41401514 é incompatível com o tipo de guia solicitado."
    r = await pede(conector, portal, tmp_path)
    assert r["status"] == "NEEDS_PERSON" and r["refused"] and portal.recusa in r["denial_reason"] and "Nenhuma guia foi criada" in r["denial_reason"]
    assert portal.linha == ["aviso", "envio"] and portal.guias == []  # tentou uma vez só


async def test_diu_vai_com_o_dispositivo_na_tabela_dele(conector, tmp_path) -> None:
    portal = Portal()
    r = await pede(conector, portal, tmp_path, codes=("31303293", "0000064078"), cid="Z01.4")
    assert r["status"] == "AUTHORIZED", r
    assert [i[0] for i in portal.enviados[0]["itens"]] == ["31303293", "0000064078"]


@pytest.mark.parametrize("falhas", [2, 3])
async def test_portal_lento_tenta_de_novo_e_nao_mostra_a_chave(falhas: int, caplog) -> None:
    """Caso real (30/12/2026): o tempo do GDF esgotou, e o aviso trazia o "authorization: Bearer" da sessão."""
    from types import SimpleNamespace

    from playwright.async_api import Error as PlaywrightError

    from core.connectors.maida_gdf import MaidaGdfConnector, MaidaGdfError

    pedidos: list[str] = []

    async def get(url: str, **_):
        pedidos.append(url)
        if len(pedidos) <= falhas:
            raise PlaywrightError("Timeout 20000ms exceeded.\nCall log:\n  - authorization: Bearer segredo")
        return "resposta"

    gdf = MaidaGdfConnector.__new__(MaidaGdfConnector)
    gdf._context, gdf._history = SimpleNamespace(request=SimpleNamespace(get=get)), {"headers": {"authorization": "Bearer segredo"}}
    caplog.set_level("DEBUG")
    if falhas < 3:
        assert await gdf._get("x") == "resposta"
    else:
        with pytest.raises(MaidaGdfError, match="3 tentativas") as erro:
            await gdf._get("x")
        assert "segredo" not in str(erro.value)
    assert len(pedidos) == 3 and "segredo" not in caplog.text


@pytest.mark.parametrize(("no_historico", "passa"), [
    ({"cpfBeneficiario": CPF}, True),  # o histórico prova: mesmo CPF e mesma carteirinha com o nome curto
    ({"cpfBeneficiario": ""}, False),  # sem o CPF na guia antiga, não dá para provar que é ela
    ({"cpfBeneficiario": CPF, "codBeneficiario": "0099999999"}, False),  # outra carteirinha
])
async def test_nome_curto_no_gdf_so_com_cpf_e_carteirinha_iguais(conector, tmp_path, no_historico: dict, passa: bool) -> None:
    """Caso real (30/12/2026): o GDF guarda só o primeiro nome e um sobrenome; o iGUT, o nome inteiro."""
    portal = Portal(nome="PACIENTE SILVA")
    antiga = portal.guia("40901300", "EXECUTADA", dia="2026-11-10")
    antiga.update(nomeBeneficiario="PACIENTE SILVA", **no_historico)
    r = await pede(conector, portal, tmp_path)
    if passa:
        assert r["status"] == "AUTHORIZED" and len(portal.enviados) == 1, r
    else:
        assert r["status"] == "NEEDS_PERSON" and "não mostrou este nome" in r["denial_reason"] and portal.enviados == [], r


@pytest.mark.parametrize(("completo", "curto", "serve"), [
    ("ANA LIMA COSTA DE SOUZA", "ANA LIMA", True), ("ANA LIMA COSTA DE SOUZA", "ANA SOUZA", True),
    ("ANA LIMA COSTA", "ANA COSTA LIMA", False), ("ANA LIMA COSTA", "ANA LIMA COSTA", False), ("ANA LIMA COSTA", "ANA", False),
    ("ANA LIMA COSTA", "ANA PEREIRA", False), ("ANA LIMA COSTA", "MARIA LIMA", False), ("ANA LIMA COSTA", "", False),
])
def test_nome_abreviado(completo: str, curto: str, serve: bool) -> None:
    assert maida_gdf.nome_abreviado(completo, curto) is serve


@pytest.mark.parametrize(("opcao", "crm", "serve"), [
    ("12345 - CAMILA LOPES GUERRA", "12345", True),  # como a equipe escolhe no GDF
    ("12345 - CAMILA LOPES GUERRA DE OLIVEIRA", "12345", True), ("12345 - CAMILA LOPES GUERRA DE OLIVEIRA", "", True),
    ("12345 - CAMILA LOPES GUERRA", "", False),  # nome curto sem o CRM para provar
    ("99999 - CAMILA LOPES GUERRA", "12345", False),  # outro CRM
    ("12345 - CAMILA SOUZA", "12345", False), ("12345 - CAMILA", "12345", False),  # outro sobrenome; só o primeiro nome
])
def test_executante_com_nome_curto_so_com_o_mesmo_crm(opcao: str, crm: str, serve: bool) -> None:
    assert maida_gdf.gdf_professional_option(opcao, "Dra. Camila Lopes Guerra de Oliveira", crm) is serve
