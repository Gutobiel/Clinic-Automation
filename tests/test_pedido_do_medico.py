"""DIU e polipectomia: o próprio médico escreve e assina o pedido no prontuário, com o código e o CID (casos reais de janeiro/2027).

O sistema nunca escreve esse pedido. Procura antes a guia que a equipe já pediu; sem ela, usa o pedido do médico, com o CID dele.
Pacientes, números e portais são fictícios. Cada regra é testada no GDF e no Saúde Caixa.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from test_conferencia_tres_lugares import CONV, DIA, PEDIDA, Leitor, confere
from test_erro2_guias import DRA, guia
from test_medical_orders import EM_USO
from test_pedido_ate_autorizacao import CPF, LINHAS, FakeGdf, drive, horario, igut, maestro, order_pdf, programa, respostas, settings, tela  # noqa: F401 - fixtures

from core.connectors.igut_order_pdf import check_order_pdf, written_by_doctor
from core.connectors.portal_reader import LeitorDosPortais
from core.domain.guide_decision import ANALISE, NEGADA, NOVA, Decisao
from core.domain.medical_order_catalog import CONFERIR, PREPARAR
from core.domain.order_approval import DailyApproval
from core.orchestrator.runner import GuideOrchestrator

POLIPO, HORMONAL, COMUM, MIRENA, KYLEENA = "31303072", "31303293", "31303269", "0000064078", "0000079787"
ASSINOU = "LARISSA ABU KAMEL LASMAR"
ONTEM = date.today() - timedelta(days=1)


@pytest.fixture(autouse=True)
def login(monkeypatch) -> None:
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")


def marcado(igut, convenio: str, codigo: str, **mais):  # noqa: F811
    igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789" if "GDF" in convenio else "0045012345678901"},
                         "Paciente": {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}}
    slot = {**horario("Procedimento", conv=convenio, esp="Ginecologista"), "date": DIA.isoformat(),
            "professional": {"name": DRA, "specialty": "Ginecologista", "crm": "12345"}, "igut_codes": [codigo], "igut_nomes": {codigo: "Procedimento de teste"}, **mais}
    [plan] = EM_USO.orders(slot)
    return plan


def relatorio(*linhas: str, dia: date = ONTEM, assina: str = ASSINOU) -> bytes:
    return order_pdf(["Relatorio Medico", LINHAS[1], *linhas, f"Brasília, {dia:%d/%m/%Y}"], signer=assina)


@pytest.mark.parametrize(("texto", "nota", "codigos", "cids", "falta"), [
    ("Solicito a inserção de DIU Mirena. Código TUSS: 31303293. CID Z30.1", "", [HORMONAL, MIRENA], ["Z30.1"], ""),
    ("DIU Kyleena TUSS 3.13.03.29-3 CID10: Z30 / N80", "", [HORMONAL, KYLEENA], ["Z30", "N80"], ""),
    ("DIU 31303269 CID-10 Z301", "Inserção de DIU Mirena - convênio", [COMUM, MIRENA], ["Z30.1"], ""),  # a agenda diz qual é
    ("DIU 31303293 CID Z30", "", [HORMONAL], ["Z30"], "dispositivo"),
    ("DIU Mirena ou Kyleena 31303293 CID Z30", "", [HORMONAL], ["Z30"], "dispositivo"),
    ("DIU Mirena 31303293", "", [HORMONAL], [], "CID"),  # nunca completa o CID por conta própria
    ("DIU Mirena CID Z30", "", [], [], "código"),
])
def test_le_o_que_o_medico_escreveu(texto, nota, codigos, cids, falta) -> None:
    own = EM_USO.doctors_order({"insurance": {"name": "INAS - GDF"}}, [HORMONAL])
    achou = written_by_doctor(texto, own, nota)
    assert achou[:2] == (codigos, cids) and (falta in achou[2] if falta else not achou[2])


@CONV
@pytest.mark.parametrize("codigo", [POLIPO, HORMONAL, COMUM])
def test_o_catalogo_manda_procurar_e_nunca_fazer(convenio, codigo, igut) -> None:  # noqa: F811
    plan = marcado(igut, convenio, codigo)
    assert (plan.decisao, plan.codigos, plan.cids) == (PREPARAR, [codigo], []) and programa.by_doctor(plan)
    assert "já escreveu" in plan.resumo() and codigo in plan.appointment["pedido_do_medico"]["procurar"]
    assert DailyApproval.nenhuma().why_not(plan, date.today()) == ""  # o sistema não assina nada aqui
    # Com um código que ninguém conhece junto, continua com uma pessoa.
    assert marcado(igut, convenio, codigo, igut_codes=[codigo, "99999999"]).decisao == CONFERIR


@CONV
async def test_acha_a_guia_que_a_equipe_ja_pediu(convenio, tela, settings, igut) -> None:  # noqa: F811
    """Casos reais (14/01 e 19/01/2027): DIU + Mirena já autorizados no GDF, sem o número no iGUT, apareciam como "para uma pessoa"."""
    plan = marcado(igut, convenio, HORMONAL)
    for codigos in ((HORMONAL, MIRENA), (COMUM, MIRENA), (HORMONAL,)):
        grupo, texto = await confere(tela, settings, plan, Leitor(guia("90000001", PEDIDA, consulta=False, codigos=codigos, validade=DIA + timedelta(days=9))))
        assert grupo == "O PROGRAMA FARIA" and "usa a guia que a paciente já tem" in texto and "90000001" in texto, (grupo, texto)
    grupo, _ = await confere(tela, settings, plan, Leitor(guia("90000001", PEDIDA, ANALISE, consulta=False, codigos=(HORMONAL, MIRENA))))
    assert grupo == "EM ANÁLISE"
    grupo, texto = await confere(tela, settings, plan, Leitor(guia("90000001", PEDIDA, NEGADA, consulta=False, codigos=(HORMONAL, MIRENA))))
    assert grupo == "PARA UMA PESSOA" and "negou" in texto
    # Guia de outra coisa que só leva o dispositivo, ou o DIU com mais um exame, não passa como se fosse a mesma.
    grupo, texto = await confere(tela, settings, plan, Leitor(guia("90000001", PEDIDA, consulta=False, codigos=(HORMONAL, "40901300"), validade=DIA + timedelta(days=9))))
    assert grupo == "PARA UMA PESSOA" and "parte dos exames" in texto


@CONV
async def test_sem_guia_usa_o_pedido_que_a_medica_assinou(convenio, tela, settings, igut) -> None:  # noqa: F811
    """Caso real (05/01/2027): polipectomia, com o relatório assinado em 29/12, código 31303072 e CID N84."""
    plan = marcado(igut, convenio, POLIPO)
    grupo, texto = await confere(tela, settings, plan, Leitor())
    assert grupo == "PARA UMA PESSOA" and "Falta o pedido do médico (polipectomia)" in texto and POLIPO in texto
    igut.save("61", relatorio("Polipectomia endocervical 31303072 CID N84", assina=""), ONTEM, kind="RELATORIOS")
    grupo, texto = await confere(tela, settings, plan, Leitor())
    assert grupo == "PARA UMA PESSOA" and "sem assinatura digital" in texto
    igut.save("62", relatorio("Remocao de DIU 40901235 CID Z30.0"), ONTEM, kind="RELATORIOS")  # outro pedido da mesma médica
    assert (await confere(tela, settings, plan, Leitor()))[0] == "PARA UMA PESSOA"
    igut.save("63", relatorio("Polipectomia endocervical 31303072 CID N84"), ONTEM, kind="RELATORIOS")
    grupo, texto = await confere(tela, settings, plan, Leitor())
    if "GDF" in convenio:  # o portal recusou este código de verdade em 30/12/2026
        assert grupo == "PARA UMA PESSOA" and "GDF não aceita o código 31303072" in texto and igut.sent == []
        return
    assert grupo == "O PROGRAMA FARIA" and "o pedido que o médico já escreveu (polipectomia, CID N84)" in texto and f"código {POLIPO}" in texto
    assert "faz o pedido" not in texto and igut.sent == [] and igut.finished == 0  # a palavra "faz o pedido" pediria aprovação


async def test_diu_leva_o_dispositivo_no_gdf_e_para_no_saude_caixa(tela, settings, igut) -> None:  # noqa: F811
    """No GDF, 45 das 53 guias de DIU de 2026 levam o dispositivo. No Saúde Caixa não há guia para seguir: uma pessoa decide."""
    igut.save("64", relatorio("DIU Mirena TUSS 31303293 CID Z30.1"), ONTEM, kind="RELATORIOS")
    grupo, texto = await confere(tela, settings, marcado(igut, "INAS - GDF", HORMONAL), Leitor())
    assert grupo == "O PROGRAMA FARIA" and f"{HORMONAL}, {MIRENA}" in texto and "CID Z30.1" in texto
    grupo, texto = await confere(tela, settings, marcado(igut, "SAUDE CAIXA", HORMONAL), Leitor())
    assert grupo == "PARA UMA PESSOA" and "ainda não fez guia de DIU" in texto


def test_pdf_do_medico_e_conferido(igut, tmp_path) -> None:  # noqa: F811
    plan, pdf = marcado(igut, "INAS - GDF", POLIPO), tmp_path / "r.pdf"
    pdf.write_bytes(relatorio("Polipectomia endocervical 31303072 CID N84"))
    certo = check_order_pdf(pdf, plan, ONTEM, clinic_doctors=[ASSINOU])
    assert certo.parecido and certo.assinado and not certo.duvidas and (certo.codigos, certo.cids) == ([POLIPO], ["N84"])
    assert any("assinado por" in d for d in check_order_pdf(pdf, plan, ONTEM).duvidas)  # quem assinou não é médico da clínica
    pdf.write_bytes(order_pdf(["Relatorio Medico", "Paciente: Outra Pessoa   CPF: 111.444.777-35", "Polipectomia 31303072 CID N84"], signer=ASSINOU))
    assert check_order_pdf(pdf, plan, ONTEM, clinic_doctors=[ASSINOU]).recusado


@pytest.mark.parametrize(("convenio", "conector", "codigo", "escrito", "vao", "cid"), [
    ("INAS - GDF", "MaidaGdfConnector", HORMONAL, "DIU Mirena TUSS 31303293 CID Z30.1", [HORMONAL, MIRENA], "Z30.1"),
    ("INAS - GDF", "MaidaGdfConnector", POLIPO, "Polipectomia endocervical 31303072 CID N84", [POLIPO], "N84"),
    ("SAUDE CAIXA", "BennerWesConnector", POLIPO, "Polipectomia endocervical 31303072 CID N84", [POLIPO], "N84"),
])
async def test_do_pedido_da_medica_ate_a_guia(convenio, conector, codigo, escrito, vao, cid, tela, settings, igut, drive, monkeypatch, tmp_path, capsys) -> None:  # noqa: F811
    """Ponta a ponta: acha o pedido assinado, guarda no Drive e pede a guia com o código e o CID da médica. Nada é escrito no iGUT antes."""
    drive.patient(f"PACIENTE TESTE SILVA - {CPF}", {"documentos": []})
    portal, saiu = FakeGdf(), tmp_path / "guia.pdf"
    saiu.write_bytes(b"%PDF-guia")
    portal.answer = {"status": "AUTHORIZED", "guide_number": "13200001", "auth_password": "901", "validity_date": "26/02/2027", "pdf_path": str(saiu)}
    monkeypatch.setattr(maestro, conector, portal)

    async def fechou(self, job, result, **_) -> dict:
        return {"success": True, "errors": [], "pdf_uploaded": True}

    procurou: list = []

    async def portal_vazio(self, qual, check, **pedido):
        procurou.append((qual, sorted(pedido["codes"])))
        return Decisao(NOVA, "Não há guia deste procedimento para a paciente.")

    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", fechou)
    monkeypatch.setattr(LeitorDosPortais, "decidir", portal_vazio)
    plan = marcado(igut, convenio, codigo)
    browser, _ = await tela()
    # Sem o pedido da médica: procura a guia, não acha e diz o que falta. Nada vai ao convênio.
    assert await programa.run_list(browser, settings, "Asa Norte", [plan], approval=DailyApproval.nenhuma()) == []
    res = await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert res["777"]["situacao"] == "sem_pedido" and "Falta o pedido do médico" in res["777"]["mensagem"] and portal.calls == []
    assert [q for q, _ in procurou] == ["gdf_saude" if "GDF" in convenio else "saude_caixa"] and codigo in procurou[0][1]

    igut.save("63", relatorio(escrito), ONTEM, kind="RELATORIOS")
    plan = marcado(igut, convenio, codigo)
    assert await programa.run_list(browser, settings, "Asa Norte", [plan], approval=DailyApproval.nenhuma()) == []
    assert igut.finished == 0 and igut.sent == []  # não escreveu pedido nenhum
    feito = programa.load_done()["777"]
    assert feito["codigos"] == vao and feito["cids"] == [cid] and feito["pdf"].endswith("_pedido_medico_igut-777.pdf")
    res = await programa.authorize(browser, settings, "Asa Norte", [marcado(igut, convenio, codigo)])
    if codigo == POLIPO and "GDF" in convenio:  # o portal recusa o código: não tenta de novo, e diz por quê
        assert res["777"]["situacao"] == "pessoa" and "GDF não aceita o código 31303072" in res["777"]["mensagem"] and portal.calls == []
        return
    if "CAIXA" in convenio:  # a equipe nunca pediu polipectomia lá: sem saber o tipo de atendimento, nada é enviado
        assert res["777"]["situacao"] == "pessoa" and "tipo de atendimento" in res["777"]["mensagem"] and portal.calls == []
        return
    assert res["777"]["situacao"] == "autorizada" and res["777"]["guia"] == "13200001", (res, capsys.readouterr().out)
    assert len(portal.calls) == 1
    # De novo: não pede outra.
    await programa.authorize(browser, settings, "Asa Norte", [marcado(igut, convenio, codigo)])
    assert len(portal.calls) == 1
