"""A carteirinha pela foto dos arquivos do iGUT: só o número certo, da paciente certa, do convênio certo. Dados fictícios."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from core.connectors import card_photo as cp
from core.connectors.igut_patient import save_card
from core.connectors.igut_records import igut_tab
from core.domain.medical_order_catalog import MedicalOrderCatalog

CATALOGO = MedicalOrderCatalog.load(Path(__file__).resolve().parents[1] / "tenants" / "nova-gesta" / "medical_orders.json")
GDF, CAIXA = CATALOGO.card_rule("INAS - GDF"), CATALOGO.card_rule("SAUDE CAIXA")
ANA = "ANA CLARA EXEMPLO DE SOUZA"
CARTAO_GDF = ["GDF SAÚDE", "12345678901234", "ANA CLARA EXEMPLO DE SOUZA", "INÍCIO:", "VALIDADE:", "17/06/2025", "SEGMENTAÇÃO:", "Ambulatorial", "inas"]
CARTAO_CAIXA = ["SAÚDE", "CAIXA", "NÚMERO DO CARTÃO DE SAÚDE", "01012345678900-56", "BENEFICIÁRIO", ANA, "VÁLIDO ATÉ", "31/12/2027", "TITULAR",
                "JOSE EXEMPLO DE SOUZA", "CÓDIGO BENEFICIÁRIO", "010123456789", "SAÚDE CAIXA - ATIVOS"]


def ler(*fotos: list[str], nome: str = ANA, regra: dict = GDF, vezes: int = 5) -> cp.CardResult:
    leituras = [{"arquivo": f"f{n}.jpg", "giro": 0, "tamanho": t, "linhas": linhas} for n, linhas in enumerate(fotos) for t in (3200, 2400, 1900, 1500, 1100)[:vezes]]
    return cp.decide(leituras, nome, regra)


def test_le_o_numero_dos_dois_convenios() -> None:
    assert ler(CARTAO_GDF).numero == "12345678901234"
    assert ler([*CARTAO_GDF[:1], "00-123456-7", *CARTAO_GDF[2:]]).numero == "001234567"  # o cartão antigo do GDF, com 9
    assert ler(CARTAO_CAIXA, regra=CAIXA).numero == "0101234567890056"
    assert ler([x.replace("900-56", "9OO-56") for x in CARTAO_CAIXA], regra=CAIXA).numero == "0101234567890056"  # leu a letra O no lugar do zero


@pytest.mark.parametrize(("porque", "linhas", "regra"), [
    ("de outra pessoa", ["CARLA OUTRA PESSOA" if x == ANA else x for x in CARTAO_GDF], GDF),
    ("da irmã, com o resto do nome igual", ["BIANCA CLARA EXEMPLO DE SOUZA" if x == ANA else x for x in CARTAO_GDF], GDF),
    ("de outro convênio", CARTAO_CAIXA, GDF),
    ("da dependente, em que a paciente é a titular", ["JULIA EXEMPLO DE SOUZA" if x == ANA else ANA if x.startswith("JOSE") else x for x in CARTAO_CAIXA], CAIXA),
    ("com o código do beneficiário diferente do cartão", ["010123456780" if x == "010123456789" else x for x in CARTAO_CAIXA], CAIXA),
    ("com um dígito a menos", ["1234567890123" if x == "12345678901234" else x for x in CARTAO_GDF], GDF),
    ("um RG", ["REPÚBLICA FEDERATIVA DO BRASIL", "12345678901234", ANA, "VALIDADE"], GDF),
    ("uma guia do GDF", ["GDF Solicitações", "Guia de SP/SADT", "NÚMERO DA GUIA", "123456789", "VALIDADE", ANA], GDF),
])
def test_o_que_nao_e_a_carteirinha_dela_nao_vale(porque: str, linhas: list[str], regra: dict) -> None:
    assert ler(linhas, regra=regra).numero == "", porque


def test_leitura_que_nao_se_repete_nao_vale() -> None:
    r = ler(CARTAO_GDF, vezes=2)
    assert not r.numero and "não deu para confirmar" in r.motivo
    leituras = [{"arquivo": "f.jpg", "tamanho": t, "linhas": [n if x == "12345678901234" else x for x in CARTAO_GDF]}
                for t, n in ((3200, "12345678901234"), (2400, "12345678901234"), (1900, "12345678901234"), (1500, "12345678901284"))]
    assert not cp.decide(leituras, ANA, GDF).numero  # três iguais, mas uma diferente


def test_duas_carteirinhas_na_pasta() -> None:
    assert ler(CARTAO_GDF, CARTAO_CAIXA).numero == "12345678901234"  # de dois convênios: vale a do atendimento
    r = ler(CARTAO_GDF, ["99999999999999" if x == "12345678901234" else x for x in CARTAO_GDF])
    assert not r.numero and "carteirinhas diferentes" in r.motivo and "final 1234" in r.motivo and "final 9999" in r.motivo


@pytest.mark.skipif(sys.platform != "win32", reason="usa o leitor de texto do Windows")
@pytest.mark.parametrize("giro", [0, 90, 180])
async def test_foto_de_verdade_deitada_ou_de_cabeca_para_baixo(tmp_path: Path, giro: int) -> None:
    linhas = "".join(f"<p>{x}</p>" for x in ("INAS - GDF SAÚDE", "89300123456789", ANA, "INÍCIO 17/06/2025", "SEGMENTAÇÃO"))
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        page = await b.new_page(viewport={"width": 900, "height": 900})
        await page.set_content(f"<body style='margin:0;display:grid;place-items:center;height:900px;background:#ddd'><div style='transform:rotate({giro}deg);"
                               f"background:#fff;padding:40px;font:34px Arial'>{linhas}</div>")
        await page.screenshot(path=str(tmp_path / "cartao.png"))
        await page.set_content(f"<body style='font:34px Arial'><p>CARTEIRA DE IDENTIDADE</p><p>12345678901234</p><p>{ANA}</p>")
        await page.screenshot(path=str(tmp_path / "rg.png"))
        await b.close()
    try:
        leituras = await cp.read_photos([tmp_path / "rg.png", tmp_path / "cartao.png"], "INAS|GDF")
    except cp.CardPhotoError as exc:
        pytest.skip(str(exc))
    assert {Path(r["arquivo"]).name for r in leituras} == {"cartao.png"}  # o RG nem volta
    assert cp.decide(leituras, ANA, GDF).numero == "89300123456789"


def test_procura_so_nas_fotos_e_comeca_pela_que_diz_carteirinha(monkeypatch: pytest.MonkeyPatch) -> None:
    baixados: list[str] = []

    class Registros:
        async def files(self, _aid: str) -> list[tuple[str, str]]:
            return [("29/12 guia.pdf", "/g.pdf"), ("11/12 attachment_1", "/a1"), ("10/12 CARTEIRINHA", "/cart")]

        async def file(self, url: str) -> str:
            baixados.append(url)
            return cp.base64.b64encode(b"\xff\xd8\xff" + url.encode()).decode()

    async def ler_fotos(caminhos: list[Path], marcas: str) -> list[dict]:
        assert marcas == "INAS|GDF" and all(p.exists() for p in caminhos)
        return [{"arquivo": str(caminhos[0]), "tamanho": t, "linhas": CARTAO_GDF} for t in (1, 2, 3)]

    monkeypatch.setattr(cp, "read_photos", ler_fotos)
    assert asyncio.run(cp.card_from_files(Registros(), "1", ANA, GDF)).numero == "12345678901234"
    assert baixados == ["/cart", "/a1"]


def test_a_aba_certa_do_igut() -> None:
    aba = lambda url: type("P", (), {"url": url})()  # noqa: E731
    casa = "https://clinica.igutclinicas.com.br"
    replica, texto, certa = aba("file:///C:/tests/fixtures/igut_replica.html"), aba(casa + "/robots.txt"), aba(casa + "/#")
    assert igut_tab([replica, texto, certa], casa) is certa
    assert igut_tab([replica, texto], casa) is None


TELA = """<script>
let banco = DADOS, extra = EXTRA;
window.fetch = async u => ({ok: true, url: u, json: async () => ({Paciente: {...banco}})});
const $ = s => ({modal(x) { window.aberta = x === 'show' ? true : x === 'hide' ? false : !window.aberta;
  document.getElementById('myModalEditProntuario').style.display = window.aberta ? 'block' : 'none'; }, hasClass: c => c === 'in' && !!window.aberta});
function campo(k) { return document.getElementById(k + 'EditProntuario'); }
window.jQuery = {active: 5};  // o iGUT real nunca volta a zero
function carregarDadosPaciente(id) { document.cookie = 'paciente_id=' + id + '; path=/'; jQuery.active++;
  setTimeout(() => { jQuery.active--; for (const k of ['id', 'nome', 'cpf', 'telefone']) if (k !== extra.falta) campo(k).value = banco[k];
    $('#myModalEditProntuario').modal(); }, 300); }  // como no iGUT: abre se estava fechada e fecha se estava aberta
function salvarEditProntuario() { const x = new XMLHttpRequest(); x.open('POST', '/pacientes/editarprontuario');
  x.onload = () => { if (!x.responseText) { banco.numerocarteiraconvenio = campo('carteira').value; if (extra.estraga) banco.telefone = ''; } }; x.send(); }
</script><div id=myModalEditProntuario style="display:none"><input id=idEditProntuario><input id=nomeEditProntuario><input id=cpfEditProntuario><input id=telefoneEditProntuario>
<select id=convenioEditProntuario><option>CONV</option></select><input id=carteiraEditProntuario></div>"""


@pytest.mark.parametrize(("dados", "extra", "convenio", "resposta", "gravou", "diz"), [
    ({}, {}, "INAS - GDF", "", True, "gravada no cadastro"),
    ({"numerocarteiraconvenio": "123"}, {}, "INAS - GDF", "", False, "o cadastro tem outro número"),
    ({"numerocarteiraconvenio": "12345678901234"}, {}, "INAS - GDF", "", True, "já tem esta"),
    ({}, {}, "AMIL", "", False, "está com o convênio AMIL"),
    ({}, {"falta": "cpf"}, "INAS - GDF", "", False, "não carregou todos os dados"),
    ({}, {}, "INAS - GDF", "ERRONUMINICOCONV", False, "primeiros dígitos"),
    ({}, {"estraga": True}, "INAS - GDF", "", False, "mudou também em: telefone"),
])
async def test_grava_no_cadastro_so_a_carteirinha(dados, extra, convenio, resposta, gravou, diz) -> None:
    banco = {"id": "9", "nome": ANA, "cpf": "111.444.777-35", "telefone": "6199990000", "numerocarteiraconvenio": None, **dados}
    tela = TELA.replace("DADOS", json.dumps(banco)).replace("EXTRA", json.dumps(extra)).replace("CONV", convenio)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        page = await b.new_page()

        async def servidor(rota) -> None:
            await rota.fulfill(body=resposta if "editarprontuario" in rota.request.url else tela, content_type="text/html; charset=utf-8")

        await page.route("**/*", servidor)
        await page.goto("http://igut.teste/")
        await page.evaluate("document.cookie = 'paciente_id=77; path=/'")
        ok, texto = await save_card(page, "9", "INAS - GDF", "12345678901234")
        assert (ok, diz in texto) == (gravou, True), texto
        assert await page.evaluate("document.cookie") == "paciente_id=77" and not await page.evaluate("!!window.aberta")  # deixa a tela como estava
        await b.close()


@pytest.mark.parametrize("cartao, regra, numero", [(CARTAO_GDF, GDF, "12345678901234"), (CARTAO_CAIXA, CAIXA, "0101234567890056")])
def test_nascimento_tambem_e_sobrenome(cartao, regra, numero) -> None:
    nome = "ANA CLARA EXEMPLO DO NASCIMENTO"
    assert ler([nome if x == ANA else x for x in cartao], nome=nome, regra=regra).numero == numero
    data = ["DATA DE NASCIMENTO" if x == ANA else x for x in cartao]  # só o rótulo, sem o nome dela
    assert not ler(data, nome=nome, regra=regra).numero


@pytest.mark.parametrize("cartao, regra", [(CARTAO_GDF, GDF), ([CARTAO_CAIXA[3], *CARTAO_CAIXA[:3], CARTAO_CAIXA[3], *CARTAO_CAIXA[5:]], CAIXA)])
def test_nome_mais_curto_no_cartao_fica_com_uma_pessoa(cartao, regra) -> None:
    r = ler(["ANA CLARA DE SOUZA" if x == ANA else x for x in cartao], regra=regra)
    assert not r.numero and "mais curto que o do cadastro" in r.motivo


@pytest.mark.parametrize("regra, cartao", [(GDF, CARTAO_GDF), (CAIXA, CARTAO_CAIXA)])
async def test_pdf_sem_nome_pode_ser_a_carteirinha(monkeypatch, regra, cartao) -> None:
    import base64
    abertos = []

    class Arquivos:
        async def files(self, _a):
            return [("AUTORIZACAO 1.pdf", "u1.pdf"), ("PEDIDO.pdf", "u2.pdf"), ("", "u3.pdf")]

        async def file(self, url):
            abertos.append(url)
            return base64.b64encode(b"%PDF-1.4 ficticio").decode()

    async def ler_fotos(caminhos, _marcas):
        return [{"arquivo": str(p), "tamanho": t, "linhas": cartao} for p in caminhos for t in (1, 2, 3)]

    monkeypatch.setattr(cp, "read_photos", ler_fotos)
    assert (await cp.card_from_files(Arquivos(), "1", ANA, regra)).numero
    assert abertos == ["u3.pdf"]
