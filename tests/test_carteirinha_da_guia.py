"""A carteirinha pela última guia autorizada e pelo PDF, nos dois convênios (documento único, 3.5). Dados fictícios."""
from __future__ import annotations

import asyncio
import io

import pytest

from core.connectors import card_photo as cp
from tests.test_carteirinha_foto import ANA, CAIXA, CARTAO_CAIXA, GDF, ler
import scripts.preparar_pedidos_medicos as prog

GUIA_GDF = ("GUIA DE SERVIÇO PROFISSIONAL 1 - Registro ANS 2326 3 - Número da Guia 13000562 8 - Número da Carteira 12345678901234 9 - Validade 31/12/2027 "
            f"10 - Nome {ANA} 13 - Código na Operadora 11.222.333/0001-81 CNES 1234567")
GUIA_CAIXA = ("GUIA DE CONSULTA Registro ANS 31292-4 Número da Guia 95000120 Número da Carteira 0101234567890056N31/12/2027 "
              f"Nome {ANA} CNPJ 11222333000181")
CERTO = {"GDF": "12345678901234", "CAIXA": "0101234567890056"}
CASOS = [("GDF", GUIA_GDF, GDF), ("CAIXA", GUIA_CAIXA, CAIXA)]


@pytest.mark.parametrize(("convenio", "guia", "regra"), CASOS)
def test_le_o_numero_da_guia_autorizada(convenio, guia, regra):
    assert cp.card_in_guide(guia, ANA, regra) == CERTO[convenio]


@pytest.mark.parametrize(("convenio", "guia", "regra"), CASOS)
def test_guia_que_nao_prova_nao_vale(convenio, guia, regra):
    numero = CERTO[convenio]
    assert cp.card_in_guide(guia.replace(ANA, "CARLA OUTRA PESSOA"), ANA, regra) == ""
    assert cp.card_in_guide(guia.replace("ANA CLARA", "BIA CLARA"), ANA, regra) == "", "Irmã: o resto do nome é igual."
    assert cp.card_in_guide(guia, ANA, CAIXA if regra is GDF else GDF) == "", "Guia de outro convênio."
    assert cp.card_in_guide(guia.replace("Número da Carteira", "Contrato"), ANA, regra) == ""
    assert cp.card_in_guide(f"{guia} outra {numero[:-1]}{(int(numero[-1]) + 1) % 10}", ANA, regra) == "", "Dois números: nenhum."
    assert cp.card_in_guide(guia.replace(numero, numero[:-3]), ANA, regra) == "", "Número incompleto."


def pdf(texto: str) -> bytes:
    """Um PDF mínimo com este texto."""
    corpo = f"BT /F1 9 Tf 20 700 Td ({texto}) Tj ET".encode("latin-1")
    partes = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
              b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 2000 800]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
              b"<</Length %d>>stream\n%s\nendstream" % (len(corpo), corpo), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"]
    saida, onde = io.BytesIO(b""), []
    saida.write(b"%PDF-1.4\n")
    for n, p in enumerate(partes, 1):
        onde.append(saida.tell())
        saida.write(b"%d 0 obj" % n + p + b"endobj\n")
    xref = saida.tell()
    saida.write(b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in onde))
    saida.write(b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref)
    return saida.getvalue()


class Registros:
    def __init__(self, arquivos: list[tuple[str, bytes]], digitada: tuple[str, str] = ("", "")) -> None:
        self.arquivos, self.digitada, self.baixados = arquivos, digitada, []

    async def files(self, _aid):
        return [(nome, f"/{n}") for n, (nome, _) in enumerate(self.arquivos)]

    async def file(self, url):
        self.baixados.append(int(url[1:]))
        return cp.base64.b64encode(self.arquivos[int(url[1:])][1]).decode()

    async def card(self, _plan):
        return self.digitada


@pytest.mark.parametrize(("convenio", "guia", "regra"), CASOS)
def test_procura_nos_pdfs_a_guia_mais_nova_primeiro(convenio, guia, regra):
    outra = guia.replace(CERTO[convenio], "9" * len(CERTO[convenio]))
    registros = Registros([("28/12/2026 laudo.pdf", b"nao e um pdf"), ("27/12/2026 report---1.pdf", pdf(guia)), ("01/02/2026 AUT CONSULTA.pdf", pdf(outra))])
    achado = asyncio.run(cp.card_from_guides(registros, "1", ANA, regra))
    assert achado.numero == CERTO[convenio] and registros.baixados == [1], "Parou na primeira guia que serviu."
    assert not asyncio.run(cp.card_from_guides(Registros([("28/12/2026 foto.jpg", b"x")]), "1", ANA, regra)).numero


def plano(convenio: str):
    nome = "INAS - GDF" if convenio == "GDF" else "SAUDE CAIXA"
    return prog.OrderPlan("PREPARAR", appointment={"appointment_id": "1", "insurance": {"name": nome}, "patient": {"id": f"p{convenio}", "name": ANA}})


@pytest.mark.parametrize(("convenio", "guia", "regra"), CASOS)
@pytest.mark.parametrize("digitada", ["", "12345", "certa", "sem guia"])
def test_ordem_digitada_depois_guia(monkeypatch, convenio, guia, regra, digitada):
    """Número completo digitado vale; vazio ou incompleto, vale o da última guia; sem guia, fica o digitado (e o portal recusa)."""
    completa = "7" * len(CERTO[convenio])
    escrita = {"certa": completa, "sem guia": "12345"}.get(digitada, digitada)
    registros = Registros([] if digitada == "sem guia" else [("27/12/2026 AUT.pdf", pdf(guia))], (escrita, "31/12/2027"))
    monkeypatch.setattr(prog, "IgutRecords", lambda _page: registros)
    monkeypatch.setattr(prog, "_fotos_lidas", {})
    monkeypatch.setattr(prog, "card_from_files", lambda *_a: asyncio.sleep(0, cp.CardResult(motivo="sem foto")))
    numero, validade = asyncio.run(prog.insurance_card(None, plano(convenio)))
    assert numero == {"certa": completa, "sem guia": "12345"}.get(digitada, CERTO[convenio])
    assert validade == "31/12/2027"


def test_carteirinha_em_pdf_entra_na_leitura(monkeypatch):
    lidos: list[str] = []

    async def ler_fotos(caminhos, _marcas):
        lidos.extend(p.suffix for p in caminhos)
        return [{"arquivo": str(caminhos[0]), "tamanho": t, "linhas": CARTAO_CAIXA} for t in (1, 2, 3)]

    monkeypatch.setattr(cp, "read_photos", ler_fotos)
    registros = Registros([("28/12/2026 laudo.pdf", pdf("laudo")), ("20/12/2026 CARTEIRINHA.pdf", pdf("carteira"))])
    assert asyncio.run(cp.card_from_files(registros, "1", ANA, CAIXA)).numero == CERTO["CAIXA"]
    assert lidos == [".pdf"] and registros.baixados == [1], "O laudo não é aberto."


def test_carteirinha_antiga_de_plastico_do_saude_caixa_tem_o_nome_em_cima():
    antiga = ["PROGRAMA DE ASSISTÊNCIA MÉDICA SUPLETIVA", ANA, "01 012345678900-56", "NÚMERO", "CAIXA"]
    assert ler(antiga, regra=CAIXA).numero == CERTO["CAIXA"]
    assert ler([x.replace(ANA, "CARLA OUTRA PESSOA") for x in antiga], regra=CAIXA).numero == ""
