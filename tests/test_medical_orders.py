from __future__ import annotations

import asyncio
import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from core.connectors.igut_orders import IgutOrderAssistant, OrderPreparationError, dedupe_cids, find_cids, find_sessions, same_doctor
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog

ROOT = Path(__file__).resolve().parents[1]
MARCONDES = "MARCONDES CARNEIRO LEITE JUNIOR"
EM_USO = MedicalOrderCatalog.load(ROOT / "tenants/nova-gesta/medical_orders.json")
# Com "acrescentar" ligado, para as regras da triagem e da coleta continuarem testadas enquanto a clínica o deixa desligado.
CAT = MedicalOrderCatalog({**EM_USO.data, "consulta": {**EM_USO.data["consulta"], "acrescentar": True}})


def appt(tipo: str, *, esp: str = "Ginecologia e Obstetrícia", conv: str = "Saúde Caixa", aid: str = "1") -> dict:
    return {
        "appointment_id": aid, "date": "2026-12-24", "time": "09:00", "appointment_type": tipo,
        "patient": {"id": "2", "name": "Paciente Teste Silva", "cpf": "529.982.247-25", "phone": ""},
        "professional": {"name": MARCONDES, "specialty": esp}, "insurance": {"name": conv},
    }


@pytest.mark.parametrize(("codigos", "decisao"), [
    (["41301099"], PREPARAR), ([], CONFERIR), (["10101012"], CONFERIR), (["41301099", "41401514"], CONFERIR),
])
def test_marcacao_generica_vale_pelo_codigo_do_igut(codigos: list[str], decisao: str) -> None:
    """"Procedimento - Ambulatório" não diz o que é; o código lançado em Códigos, no iGUT, diz."""
    plan = EM_USO.plan({**appt("Procedimento - Ambulatório", conv="INAS - GDF"), "igut_codes": codigos})
    assert plan.decisao == decisao
    if decisao == PREPARAR:
        # A marcação é a própria coleta: a guia é a dela, como na triagem.
        assert (plan.exames[0].subgrupo, plan.cids, plan.guias, plan.codigos) == ("COLETA DE PREVENTIVO", ["Z01.4"], [""], ["41301099"])


@pytest.mark.parametrize(("tipo", "subgrupo", "cid"), [
    ("Ecografia Morfológica 1º Trimestre", "MORFOLÓGICA DO I TRIMESTRE", "Z34"),
    ("Morfológica do II trimestre", "MORFOLÓGICA DO II TRIMESTRE", "Z34"),
    ("US Transvaginal", "ECOGRAFIA TRANSVAGINAL", "Z01.4"),
    ("Ecografia transvaginal com doppler", "COMBO GINECOLÓGICO", "Z01.4"),
    ("US Obstétrica com Doppler", "OBSTÉTRICA COM DOPPLERFLUXOMETRIA", "Z34"),
    ("Ecografia endovaginal", "ENDOVAGINAL", "Z34"),
    ("Ecocardiograma fetal", "ECOCARDIOGRAMA FETAL", "Z34"),
    ("Cardiotocografia", "CARDIOTOCOGRAFIA ANTEPARTO", "Z34"),
    ("Coleta de preventivo", "COLETA DE PREVENTIVO", "Z01.4"),
    ("Triagem", "SEM CATEGORIA", "R06.0"),
])
def test_exame_da_agenda_vira_pedido(tipo: str, subgrupo: str, cid: str) -> None:
    plan = CAT.plan(appt(tipo))
    assert (plan.decisao, plan.exames[0].subgrupo, plan.cids) == (PREPARAR, subgrupo, [cid])


@pytest.mark.parametrize("tipo", [
    "Ecografia Morfológica", "Morfológica III trimestre", "Morfológica 1 ou 2 trim", "Ecografia pélvica", "Triagem + Procedimento X",
    "Ecografia", "Ecografia Ambulatorial - 20 MIN", "Ecocardiograma", "Exames cardiológicos", "Rotina Preventivo", "Retorno fono",
    "Transvaginal simples", "Us mama direita", "Consulta implanon", "Procedimento",
])
def test_na_duvida_confere(tipo: str) -> None:
    assert CAT.plan(appt(tipo)).decisao == CONFERIR


@pytest.mark.parametrize("tipo", [
    "Teste do pezinho", "Fisioterapia infantil", "Osteopatia infantil", "Transvaginal com preparo intestinal",
    "Exame lab mulher", "Vacina", "Ressonância",
])
def test_nao_precisa_de_pedido(tipo: str) -> None:
    assert CAT.plan(appt(tipo)).decisao == PULAR


def test_particular_so_entra_no_teste() -> None:
    a = appt("US Transvaginal", conv="PARTICULAR")
    assert CAT.plan(a).decisao == PULAR
    assert CAT.plan(a, incluir_particular=True).decisao == PREPARAR


@pytest.mark.parametrize(("tipo", "esp", "modelo"), [
    ("Consulta", "Nutrição", "Pedido nutri"),
    ("Sessão", "Fonoaudiologia", "SESSÃO FONO"),
    ("Fisioterapia pélvica", "Fisioterapia", "Relatório Clínico Fisioterapeutico"),
    ("Consulta Psicologia", "Psicologia", "Encaminho paciente para acompanhamento com psicólogo"),
])
def test_terapias_usam_relatorio(tipo: str, esp: str, modelo: str) -> None:
    plan = CAT.plan(appt(tipo, esp=esp))
    assert plan.relatorio and (plan.relatorio.modelo, plan.medico) == (modelo, MARCONDES)


def test_consulta_gineco_triagem_e_coleta_sem_repetir() -> None:
    plan = CAT.plan(appt("Consulta + coleta de preventivo"))
    assert plan.decisao == CONFERIR or plan.cids == ["R06.0", "Z01.4"]
    assert CAT.plan(appt("Consulta com coleta de preventivo")).cids == ["R06.0", "Z01.4"]
    plans = CAT.plan_agenda([appt("Consulta"), appt("Triagem", aid="2")])
    assert [p.decisao for p in plans] == [PULAR, PREPARAR]


@pytest.mark.parametrize(("tipo", "pedidos"), [
    # Numa consulta, a guia do atendimento é só da consulta: cada pedido vai em uma guia à parte.
    ("Consulta", {"1-triagem": "R06.0"}),
    ("Consulta com coleta de preventivo", {"1-triagem": "R06.0", "1-coleta": "Z01.4"}),
    ("Consulta + US Obstétrica com Doppler + Oximetria", {"1-triagem": "R06.0", "1-exame": "Z34"}),
    ("Consulta + US Transvaginal + US Mamária + Coleta de preventivo", {"1-triagem": "R06.0", "1-exame": "Z01.4", "1-coleta": "Z01.4"}),
    ("Consulta gestante + coleta de preventivo", {"1-triagem": "R06.0", "1-coleta": "Z34"}),
    # Fora da consulta, o pedido é da guia do próprio atendimento. Só a triagem não vai junto com um exame.
    ("Triagem", {"1": "R06.0"}), ("Coleta de preventivo", {"1": "Z01.4"}), ("US Mamária + US Transvaginal", {"1": "Z01.4"}),
    ("US Obstétrica com Doppler + Triagem", {"1": "Z34", "1-triagem": "R06.0"}),
])
def test_cada_guia_tem_o_seu_pedido_com_um_cid_so(tipo: str, pedidos: dict[str, str]) -> None:
    """Como nas guias que a equipe já autorizou no iGUT. Antes, a triagem e a coleta iam no mesmo pedido, com dois CIDs."""
    plans = CAT.orders(appt(tipo))
    assert {p.chave: p.cids for p in plans} == {chave: [cid] for chave, cid in pedidos.items()}
    codes = {"triagem": ["41401514"], "coleta": ["41301099"], "exame": []}
    assert all(p.codigos == codes[p.guia] for p in plans if p.guia)
    # Nada some nem se repete ao separar os pedidos.
    assert sorted(r for p in plans for r in p.regras) == sorted(CAT.plan(appt(tipo)).regras)


@pytest.mark.parametrize(("conv", "pede"), [
    ("SAUDE CAIXA", True), ("INAS - GDF", True), ("TJDF", True), ("PLAN ASSISTE (MPU)", True), ("TRE SAUDE", True), ("STF-MED", True),
    ("POSTAL SAUDE (ECT)", False), ("AMIL", False), ("FASCAL", False), ("CBMDF", False), ("PLENUM SAUDE", False), ("TST SAUDE", False),
    ("BRB SAUDE", False), ("PMDF - AMHP", False), ("TRT SAUDE", False),
])
def test_a_triagem_da_consulta_segue_o_que_a_equipe_faz_em_cada_convenio(conv: str, pede: bool) -> None:
    plan = CAT.plan(appt("CONSULTA GINECOLOGIA", conv=conv))
    assert (plan.decisao, plan.regras) == ((PREPARAR, ["triagem"]) if pede else (PULAR, []))
    assert pede or "não pede triagem neste convênio" in plan.motivo
    # A coleta e a triagem escrita na agenda não dependem do convênio.
    assert CAT.plan(appt("Consulta com coleta de preventivo", conv=conv)).regras == ["triagem"] * pede + ["coleta_preventivo"]
    assert CAT.plan(appt("Consulta Oximetria Nao Invasiva", conv=conv)).regras == ["triagem"] == CAT.plan(appt("Triagem", conv=conv)).regras


@pytest.mark.parametrize(("tipo", "regras"), [
    ("Consulta", []), ("CONSULTA GINECOLOGIA", []), ("PRIMEIRA CONSULTA - 20 MIN", []),
    ("Consulta + Triagem", ["triagem"]), ("Triagem", ["triagem"]), ("CONSULTA GINECOLOGIA Oximetria Não Invasiva", ["triagem"]),
    ("Consulta com coleta de preventivo", ["coleta_preventivo"]), ("Consulta + US Transvaginal", ["transvaginal"]),
    ("Consulta + Triagem + coleta de preventivo", ["triagem", "coleta_preventivo"]),
])
def test_por_enquanto_so_entra_a_triagem_ou_a_coleta_que_a_agenda_escreve(tipo: str, regras: list[str]) -> None:
    assert EM_USO.data["consulta"]["acrescentar"] is False
    slot = appt(tipo)
    plans = EM_USO.plan_agenda([slot])
    assert sorted(r for p in plans for r in p.regras) == sorted(regras)
    assert {p.decisao for p in plans} == {PREPARAR if regras else PULAR}
    assert regras or "o programa não acrescenta sozinho" in plans[0].motivo
    assert EM_USO.possible_coletas([slot]) == []


GO, G, O = "Ginecologia e Obstetrícia", "Ginecologia", "Obstetrícia"


@pytest.mark.parametrize(("tipo", "esp", "grupo", "subgrupo", "exame", "cid"), [
    ("Preventivo", O, "Obstetrícia", "PREVENTIVO", "CITOLOGIA ONCÓTICA", "Z34"),
    ("Coleta de preventivo", O, "Obstetrícia", "PREVENTIVO", "CITOLOGIA ONCÓTICA", "Z34"),
    ("Coleta de preventivo - gestante", GO, "Obstetrícia", "PREVENTIVO", "CITOLOGIA ONCÓTICA", "Z34"),
    ("Coleta de preventivo", G, "Ginecologia", "COLETA DE PREVENTIVO", "COLETA DE MATERIAL CÉRVICO-VAGINAL", "Z01.4"),
    ("Citologia oncótica", G, "Ginecologia", "PREVENTIVO", "CITOLOGIA ONCÓTICA", "Z01.4"),
    # Resposta da clínica: "preventivo" sozinho é a coleta.
    ("Preventivo", G, "Ginecologia", "COLETA DE PREVENTIVO", "COLETA DE MATERIAL CÉRVICO-VAGINAL", "Z01.4"),
    ("Mamografia digital bilateral", G, "Ginecologia", "MAMOGRAFIA DIGITAL BILATERAL", "MAMOGRAFIA DIGITAL BILATERAL", "Z01.4"),
    ("Holter 24h", GO, "Cardiologia", "MAPA E HOLTER", "HOLTER 24H", "I10"),
    ("Doppler das carótidas", GO, "Cardiologia", "CARDIOLÓGICOS", "DOPPLER COLORIDO DAS ARETRIAS E CAROTIDAS", "I10"),
    ("Ecografia obstétrica sem doppler", O, "Ecografia", "OBSTÉTRICA SIMPLES + TRANSVAGINAL", "ECOGRAFIA OBSTÉTRICA SIMPLES", "Z34"),
    ("US Obstétrico com Doppler", O, "Ecografia", "OBSTÉTRICA COM DOPPLERFLUXOMETRIA", "ECOGRAFIA OBSTÉTRICA COM DOPPLERFLUXOMETRIA", "Z34"),
    ("Obstétrica 1 trimestre endovaginal", O, "Ecografia", "ENDOVAGINAL", "ECOGRAFIA OBSTÉTRICA DO I TRIMESTRE - ENDOVAGINAL", "Z34"),
    ("Ecografia obstétrica", O, "Ecografia", "OBSTÉTRICA SIMPLES + TRANSVAGINAL", "ECOGRAFIA OBSTÉTRICA SIMPLES", "Z34"),
    ("US Transvaginal c/ doppler", G, "Ecografia", "COMBO GINECOLÓGICO", "ECOGRAFIA TRANSVAGINAL COM DOPPLER FLUXOMETRIA", "Z01.4"),
])
def test_cada_linha_do_documento(tipo: str, esp: str, grupo: str, subgrupo: str, exame: str, cid: str) -> None:
    plan = CAT.plan(appt(tipo, esp=esp))
    assert plan.decisao == PREPARAR, plan.motivo
    [item] = plan.exames
    assert (item.grupo, item.subgrupo, item.marcar, item.cid) == (grupo, subgrupo, [exame], cid)


def test_todo_pedido_leva_cid_e_so_modelo_permitido() -> None:
    assert all(r["cid"] for r in CAT.data["exames"]) and all(r["cids"] for r in CAT.data["relatorios"])
    proibido = {**CAT.data, "relatorios": [{**CAT.data["relatorios"][1], "modelo": "Relatório fono"}]}
    with pytest.raises(ValueError, match="proibido"):
        MedicalOrderCatalog(proibido)


@pytest.mark.parametrize(("tipo", "esp", "motivo"), [
    ("MAPA", GO, "não existe na lista do iGUT"),
    ("MAPA e Holter", GO, "não existe na lista do iGUT"),
    ("RPG", "Fisioterapia", "não está no documento"),
    ("Holter 48h", GO, "Não reconheci"),
    ("Ecografia de carótidas com doppler", GO, "dois lugares"),
    ("Ecografia de tireoide", GO, "doppler"),
    ("Ecografia obstétrica + transvaginal com doppler", O, "CIDs diferentes"),
    ("Consulta US - Obstétrica com Doppler colorido US - Transvaginal (útero, ovário, anexos e vagina)", GO, "CIDs diferentes"),
    ("Consulta US - Obstétrica morfológica US - Transvaginal (útero, ovário, anexos e vagina)", GO, "I e o II trimestre"),
    ("Implante de dispositivo intra uterino (DIU) hormonal", GO, "Não reconheci"),
    ("Consulta retorno", "Nutrição", "RETORNO"),
    ("Consulta online", "Psicologia", "ONLINE"),
    ("Consulta", "", "especialidade"),
    ("", GO, "não diz o tipo"),
    ("Vacina + Procedimento X", GO, "PROCEDIMENTO X"),
    ("Triagem neonatal", "Pediatria", "NEONATAL"),
    ("Ecografia transvaginal", "Nutrição", "não é médico"),
    ("Fisioterapia", "Nutrição", "de outra"),
    ("Consulta + sessão de fisioterapia", GO, "pedidos diferentes"),
    ("Nutrição + Fonoaudiologia", "Nutrição", "de outra"),
    ("CONSULTA - 20 MIN + ECOGRAFIA AMBULATORIAL - 15 MIN", GO, "clareza"),
])
def test_para_e_explica_quando_ha_duvida(tipo: str, esp: str, motivo: str) -> None:
    plan = CAT.plan(appt(tipo, esp=esp))
    assert plan.decisao == CONFERIR and motivo in plan.motivo, (plan.decisao, plan.motivo)


@pytest.mark.parametrize(("tipo", "esp"), [
    ("Encaminhamento endocrinologista", GO), ("Encaminhamento angiologista", GO), ("Encaminhamento psiquiatra", GO),
    ("Encaminhamento cardiologia", GO), ("Pré-parto com pediatra", GO), ("Receita de remédio", GO), ("Reembolso de parto", GO),
    ("Rotina pediatria", "Pediatria"), ("Puericultura", "Pediatria"), ("Consulta", "Pediatria"), ("Exame lab homem", GO),
    ("Laboratório", GO), ("Revisão de laudo de mamografia", GO), ("Coprológico funcional", GO), ("Atestado", GO),
    ("Liberação para atividade física", GO), ("Relatório de viagem", GO), ("Relatório para trabalho remoto", GO),
    # Respostas da clínica em 23/12/2026.
    ("Laser", "Fonoaudiologia"), ("LASER CO2", GO), ("Acupuntura", GO), ("Pilates", "Fisioterapia"), ("Drenagem", "Fisioterapia"),
    ("Hidroginástica", GO), ("Contagem de folículos", GO), ("Amniocentese para cariótipo fetal", GO), ("Câmara hiperbárica", GO),
    ("Implanon", GO), ("Implanom", GO), ("Implante subdérmico hormonal para contracepção", GO), ("Consulta retorno", GO), ("Retorno - 30 MIN", GO), ("Consulta online", GO),
    ("Teleatendimento", GO), ("Rotina 1o Tri", O), ("Cardiotocografia anteparto - Cortesia", O), ("Horário bloqueado", GO),
    ("EMERGENCIA", GO),
])
def test_pula_o_que_o_documento_manda_pular(tipo: str, esp: str) -> None:
    plan = CAT.plan(appt(tipo, esp=esp))
    assert plan.decisao == PULAR and plan.motivo and not plan.exames and not plan.relatorio


@pytest.mark.parametrize("falta", [
    {"insurance": {"name": ""}}, {"patient": {"name": "Paciente Teste Silva", "cpf": "123"}},
    {"professional": {"name": "", "specialty": G}}, {"appointment_type": "Consulta", "procedures": []},
])
def test_dado_faltando_na_agenda_nao_vira_pedido(falta: dict) -> None:
    assert CAT.plan({**appt("US Transvaginal"), **falta}).decisao == CONFERIR


def test_agendamento_com_varios_exames() -> None:
    plan = CAT.plan(appt("Ecografia mamária e axilar"))
    assert [e.marcar for e in plan.exames] == [["ECOGRAFIA MAMÁRIA BILATERAL"], ["ECOGRAFIA AXILAR BILATERAL"]]
    assert plan.cids == ["Z01.4"]
    todos = CAT.plan(appt("Obstétrica simples + transvaginal", esp=O))
    assert todos.exames[0].marcar is None and todos.exames[0].lista_tem and todos.cids == ["Z34"]
    com_vacina = CAT.plan(appt("Vacina + triagem"))
    assert com_vacina.regras == ["triagem"] and any("Vacina" in a for a in com_vacina.avisos)
    extra = CAT.plan({**appt("Triagem"), "procedures": [{"name": "TRIAGEM"}, {"name": "ECOGRAFIA PÉLVICA"}]})
    assert any("ECOGRAFIA PÉLVICA" in a for a in extra.avisos)


def test_avisos_ao_medico() -> None:
    def avisos(tipo: str, esp: str = GO) -> str:
        return " ".join(CAT.plan(appt(tipo, esp=esp)).avisos)

    assert avisos("Triagem") == "" and avisos("Holter 24h") == ""  # a clínica confirmou estes CIDs
    assert "carótidas de fora" in avisos("COMBO") and "seis exames" in avisos("COMBO com carótidas")
    assert "gestante" in avisos("Coleta de preventivo") and "gestante" not in avisos("Coleta de preventivo", G)
    # Cada pedido leva só os seus avisos.
    assert "com coleta de preventivo" in avisos("Consulta")
    triagem, coleta = CAT.orders(appt("Consulta com coleta de preventivo"))
    assert triagem.avisos == [] and "gestante" in " ".join(coleta.avisos)
    assert "marca todos" in avisos("Morfológica do I trimestre", O)


def test_todo_pedido_sai_no_login_do_dr_marcondes() -> None:
    """A clínica respondeu que tudo é feito no perfil dele; antes, valia o médico do atendimento."""
    for tipo, esp in (("Triagem", GO), ("US Transvaginal", GO), ("Encaminhamento para nutricionista", GO), ("Triagem", "Enfermagem")):
        outra = {"professional": {"name": "CAMILA LOPES GUERRA DE OLIVEIRA", "specialty": esp}}
        plan = CAT.plan({**appt(tipo), **outra})
        assert (plan.decisao, plan.medico) == (PREPARAR, MARCONDES)


@pytest.mark.parametrize(("tipo", "regras"), [
    ("Consulta Em Consultorio (No Horario Normal Ou Preestabelecido)", ["triagem"]), ("Consulta em consultório", ["triagem"]),
    ("CONSULTA GINECOLOGIA Oximetria Não Invasiva", ["triagem"]), ("Oximetria", ["triagem"]), ("PRIMEIRA CONSULTA - 1 Hora", ["triagem"]),
    ("Consulta + preventivo", ["triagem", "coleta_preventivo"]), ("Consulta + Implanon", ["triagem"]),
    ("US - Transvaginal (útero, ovário, anexos e vagina)", ["transvaginal"]), ("US Simples e TV", ["obstetrica_simples_transvaginal"]),
    ("Obstétrica Simples e TV - Marcondes", ["obstetrica_simples_transvaginal"]), ("Transvaginal - Marcondes", ["transvaginal"]),
    ("Obstétrica convencio com doppler colorido", ["obstetrica_doppler"]), ("Us Gestacional com Doppler", ["obstetrica_doppler"]),
    ("Us Gestacional", ["obstetrica_simples"]), ("Us Mama", ["mamaria"]), ("Us Regiao Axilar", ["axilar"]),
    ("Ecodopplercardiograma Fetal com Mapeamento de Fluxo em Cores", ["ecocardiograma_fetal"]),
    ("US Outros exames - COMBO", ["combo"]), ("COMBO COM CARÓTIDAS", ["combo_carotidas"]), ("Holter 24 horas", ["holter"]),
    # Uma consulta com os nomes da tabela de códigos, um depois do outro e sem nada que os separe.
    ("GINECOLOGIA - Consulta realizada por especialista cadastrado Oximetria não invasiva", ["triagem"]),
    ("Consulta em consultório (no horário normal ou preestabelecido) Coleta de material cérvico-vaginal", ["triagem", "coleta_preventivo"]),
    ("CONSULTA GINECOLOGIA Coleta de material cervico-vaginal Oximetria Nao Invasiva", ["triagem", "coleta_preventivo"]),
    ("Consulta US - Obstétrica com Doppler colorido Cardiotocografia anteparto Oximetria Nao Invasiva", ["triagem", "obstetrica_doppler", "cardiotocografia"]),
    ("CONSULTA GINECOLOGIA Obstétrica convencional com Doppler colorido Oximetria não invasiva", ["triagem", "obstetrica_doppler"]),
    ("Consulta US - Obstétrica 1º trimestre (endovaginal) Oximetria Nao Invasiva", ["triagem", "endovaginal"]),
    ("Obstétrica 1º trimestre (endovaginal)", ["endovaginal"]),
    ("Consulta US - Obstétrica US - Transvaginal (útero, ovário, anexos e vagina) Oximetria Nao Invasiva", ["triagem", "obstetrica_simples_transvaginal"]),
    ("Consulta US - Transvaginal (útero, ovário, anexos e vagina) US - Obstétrica", ["triagem", "obstetrica_simples_transvaginal"]),
])
def test_nomes_que_a_agenda_real_usa(tipo: str, regras: list[str]) -> None:
    plan = CAT.plan(appt(tipo))
    assert (plan.decisao, plan.regras) == (PREPARAR, regras), plan.motivo


def test_nome_de_outro_profissional_no_tipo_nao_e_ignorado() -> None:
    assert CAT.plan(appt("Transvaginal - Outra Pessoa")).decisao == CONFERIR
    assert CAT.plan(appt("Transvaginal - Marcondes + Procedimento X")).decisao == CONFERIR
    assert len(CAT.plan(appt("COMBO")).exames[0].marcar) == 5 and CAT.plan(appt("COMBO com carótidas")).exames[0].marcar is None


def test_numero_de_sessoes_no_texto_do_pedido() -> None:
    assert find_sessions("1- Sessão de terapia ——— 10 sessões") == "10"
    assert find_sessions("Paciente realizará 4 (quatro) sessões.") == "4"
    assert find_sessions("Sessão individual") == "" == find_sessions("4 sessões ou 10 sessões")


def test_triagem_em_horario_proprio_nao_tira_a_coleta() -> None:
    plans = CAT.plan_agenda([appt("Consulta com coleta de preventivo"), appt("Triagem", aid="2")])
    assert [p.regras for p in plans] == [["coleta_preventivo"], ["triagem"]]
    outra = {**appt("Triagem", aid="2"), "patient": {"id": "3", "name": "Outra Pessoa", "cpf": "111.444.777-35"}}
    assert CAT.plan_agenda([appt("Consulta"), outra])[0].regras == ["triagem"]


def test_cids_e_login() -> None:
    assert dedupe_cids("CID: Z01.4 CID: Z01.4 CID: Z01.4") == "CID: Z01.4"
    assert dedupe_cids("CID: R06.0 CID: Z01.4 CID: R06.0") == "CID: R06.0 CID: Z01.4"
    assert same_doctor("MARCONDES.JUNIOR", MARCONDES)
    assert not same_doctor("CAMILA.OLIVEIRA", MARCONDES)
    assert not same_doctor("", MARCONDES)


@asynccontextmanager
async def chromium():
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome")
            if not chrome:
                pytest.skip("Chromium do Playwright não instalado")
            browser = await pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        yield browser
        await browser.close()


async def open_replica(browser, query: str = ""):
    page = await browser.new_page()
    await page.goto((ROOT / "tests/fixtures/igut_replica.html").as_uri() + query)
    return page


@asynccontextmanager
async def replica(query: str = ""):
    async with chromium() as browser:
        yield await open_replica(browser, query)


async def prepare(page, tipo: str, esp: str = "Ginecologia e Obstetrícia", **changes):
    plan = CAT.plan({**appt(tipo, esp=esp, conv="PARTICULAR"), **changes}, incluir_particular=True)
    return await IgutOrderAssistant(page, timeout_ms=2500).prepare(plan, unidade="Asa Norte")


@pytest.mark.asyncio
@pytest.mark.parametrize(("tipo", "esp", "marcados", "texto"), [
    ("Morfológica I trimestre", "Obstetrícia", 4, "CID: Z34"),
    ("US Transvaginal", "Ginecologia", 1, "CID: Z01.4"),
    ("Triagem", "Ginecologia", 2, "CID: R06.0"),
    ("Consulta", "Ginecologia", 2, "CID: R06.0"),
    ("US Mamária + Coleta de preventivo", "Ginecologia", 1, "CID: Z01.4"),  # dois grupos: as marcas do primeiro somem da tela
    ("Consulta", "Nutrição", 0, "E63.9"),
    ("Sessão", "Fonoaudiologia", 0, "P925"),
])
async def test_preenche_e_nunca_salva(tipo: str, esp: str, marcados: int, texto: str) -> None:
    async with replica("?aberta") as page:
        result = await prepare(page, tipo, esp)
        assert texto in result["conteudo"]
        assert await page.locator("input[type=checkbox]:checked").count() == marcados
        assert await page.evaluate("[window.salvou, window.finalizou, window.novo].every(x => x === undefined)")


@pytest.mark.asyncio
async def test_para_quando_algo_nao_bate() -> None:
    async with replica("?antiga") as page:
        with pytest.raises(OrderPreparationError, match="não de hoje"):
            await prepare(page, "Triagem")
    async with replica("?login=CAMILA.OLIVEIRA") as page:
        with pytest.raises(OrderPreparationError, match="Entre com o login certo"):
            await prepare(page, "US Transvaginal", professional={"name": "CAMILA LOPES GUERRA DE OLIVEIRA", "specialty": ""})
    async with replica() as page:
        with pytest.raises(OrderPreparationError, match="CPF da agenda"):
            await prepare(page, "Triagem", patient={"name": "Paciente Teste Silva", "cpf": "12345678909"})
    async with replica() as page:
        with pytest.raises(OrderPreparationError, match="convênio"):
            plan = CAT.plan(appt("Triagem"))
            await IgutOrderAssistant(page, timeout_ms=2500).prepare(plan, unidade="Asa Norte")


NADA_SALVO = "[window.salvou, window.finalizou, window.novo, window.unidadeErrada, window.exportou].every(x => x === undefined)"


async def fill_many(cases: list[tuple], *, timeout_ms: int) -> list[dict]:
    """Preenche vários casos no mesmo navegador, três por vez. Em todos, confere que nada foi salvo."""
    async with chromium() as browser:
        turn = asyncio.Semaphore(3)

        async def one(query: str, tipo: str, esp: str, changes: dict) -> dict:
            async with turn:
                page = await open_replica(browser, query)
                plan = CAT.plan({**appt(tipo, esp=esp, conv="PARTICULAR"), **changes}, incluir_particular=True)
                assert plan.decisao == PREPARAR, (tipo, plan.motivo)
                try:
                    result = await IgutOrderAssistant(page, timeout_ms=timeout_ms).prepare(plan, unidade="Asa Norte")
                except OrderPreparationError as exc:
                    result = {"parou": str(exc)}
                assert await page.evaluate(NADA_SALVO), (query, tipo)
                assert await page.locator("#novomodelo").input_value() == ""
                result["obs"] = await page.locator("#obs").input_value()
                result["cid1"] = await page.locator("#cid1").input_value()
                await page.close()
                return result

        return await asyncio.gather(*[one(q, t, e, c) for q, t, e, c, *_ in cases])


@pytest.mark.asyncio
async def test_preenche_os_grupos_novos_sem_consulta_aberta() -> None:
    cases = [
        ("", "Preventivo", O, {}, ["CITOLOGIA ONCÓTICA"], "CID: Z34"),
        ("?icones", "Citologia oncótica", G, {}, ["CITOLOGIA ONCÓTICA"], "CID: Z01.4"),
        ("", "Cardiotocografia", O, {}, ["IC: AVALIAR VITALIDADE FETAL"], "CID: Z34"),
        ("", "Mamografia digital bilateral", G, {}, ["MAMOGRAFIA DIGITAL BILATERAL"], "CID: Z01.4"),
        ("?estoque", "Holter 24h", GO, {}, ["HOLTER 24H"], "CID: I10"),
        ("?redesenha", "Holter 24h", GO, {}, ["HOLTER 24H"], "CID: I10"),
        ("?aberta", "Doppler das carótidas", GO, {}, ["DOPPLER COLORIDO DAS ARETRIAS E CAROTIDAS"], "CID: I10"),
        ("", "COMBO", G, {}, ["ECOGRAFIA AXILAR BILATERAL", "ECOGRAFIA DE ABDOME TOTAL", "ECOGRAFIA MAMÁRIA BILATERAL",
                              "ECOGRAFIA TIREÓIDE COM DOPPLERFLUXOMETRIA", "ECOGRAFIA TRANSVAGINAL COM DOPPLER FLUXOMETRIA"], "CID: Z01.4"),
        ("?convenio=SAUDE CAIXA", "Ecografia mamária e axilar", G, {"insurance": {"name": "Saúde Caixa"}},
         ["ECOGRAFIA AXILAR BILATERAL", "ECOGRAFIA MAMÁRIA BILATERAL"], "CID: Z01.4"),
        ("?aberta&icones", "Obstétrica simples + transvaginal", O, {"unit": {"name": "Unidade Asa Norte"}},
         ["ECOGRAFIA OBSTÉTRICA SIMPLES", "ECOGRAFIA TRANSVAGINAL PARA AVALIAR COLO UTERINO"], "CID: Z34"),
    ]
    for case, result in zip(cases, await fill_many(cases, timeout_ms=6000), strict=True):
        assert (result.get("marcados"), result["obs"], result["cid1"]) == (case[4], case[5], ""), (case[:3], result)


@pytest.mark.asyncio
async def test_relatorio_cid_digitado_e_avisos() -> None:
    cases = [
        ("", "Fisioterapia pélvica", "Fisioterapia", {}, "N80.0 / R10.2", ""),
        ("?lacuna", "Consulta Psicologia", "Psicologia", {}, "CID: F41", "espaço em branco"),
        ("", "Consulta", "Nutrição", {}, "Acompanhamento Nutricional", ""),
        ("?semcid", "US Transvaginal", G, {}, "CID-10: Z01.4", "campo CID-10"),
        ("?semcid", "Triagem", G, {}, "CID-10: R06.0", "campo CID-10"),
        ("?jatem", "Triagem", G, {}, "CID: R06.0", "Já existe pedido salvo hoje"),
        ("?observacao", "Triagem", G, {}, "CID: R06.0", "Observação da paciente no iGUT: PACIENTE COM ALERGIA A LÁTEX"),
    ]
    results = await fill_many(cases, timeout_ms=6000)
    for case, result in zip(cases, results, strict=True):
        assert case[4] in result.get("conteudo", ""), (case[:3], result)
        assert case[5] in " ".join(result["avisos"]) and bool(case[5]) == bool(result["avisos"]), (case[:3], result)
    assert results[3]["cid1"] == "Z01.4" and results[0]["cid1"] == ""


@pytest.mark.asyncio
async def test_para_quando_a_paciente_ou_a_consulta_nao_bate() -> None:
    cases = [
        ("?dobrado", "Triagem", G, {}, "2 cadastros"),
        ("?outronome", "Triagem", G, {}, "diferente do nome"),
        ("?soporcpf&outronome", "Triagem", G, {}, "diferente do nome"),  # achada pelo CPF, o nome continua sendo conferido
        ("?fichaerrada", "Triagem", G, {}, "CPF da ficha"),
        ("?aberta&antiga", "Triagem", G, {}, "não de hoje"),
        ("?aberta&outra", "Triagem", G, {}, "não é da paciente"),
        ("?aberta&convconsulta=SAUDE CAIXA", "Triagem", G, {}, "convênio da consulta"),
        ("", "Triagem", G, {"unit": {"name": "Sudoeste"}}, "não está na lista"),
        ("?login=CAMILA.OLIVEIRA", "Triagem", G, {}, "Entre com o login certo"),
        ("?login=MARCONDES", "Triagem", G, {}, "não identificado"),
    ]
    for case, result in zip(cases, await fill_many(cases, timeout_ms=2500), strict=True):
        assert case[4] in result.get("parou", ""), (case[:3], result)


@pytest.mark.asyncio
async def test_para_quando_o_pedido_nao_bate() -> None:
    cases = [
        ("?convexame=SAUDE CAIXA", "Triagem", G, {}, "convênio da aba Exames"),
        ("?urgencia", "Triagem", G, {}, "ELETIVA"),
        ("?comecado", "Triagem", G, {}, "pedido começado"),
        ("?outrosexames", "Triagem", G, {}, "pedido começado"),
        ("?cidtrocado=I20", "Holter 24h", GO, {}, "CID diferente do documento: I20"),
        ("", "Consulta com coleta de preventivo", G, {}, "mais de um pedido"),
        ("?avisonovo", "Triagem", G, {}, "certificado digital vence"),
        ("?desmarca", "US Mamária + Coleta de preventivo", G, {}, "marcações"),
        ("?doisholter", "Holter 24h", GO, {}, "Achei 2 exames"),
        ("?relcomecado", "Sessão", "Fonoaudiologia", {}, "relatório começado"),
        ("?modeloerrado", "Sessão", "Fonoaudiologia", {}, "modelo escolhido na tela é 'Relatório fono'"),
        ("?fonodobrado", "Sessão", "Fonoaudiologia", {}, "Achei 2 vezes"),
        ("?cidextra", "Sessão", "Fonoaudiologia", {}, "fora do documento: F41"),
        ("?semnome", "Fisioterapia pélvica", "Fisioterapia", {}, "nome do procedimento"),
    ]
    for case, result in zip(cases, await fill_many(cases, timeout_ms=2500), strict=True):
        assert case[4] in result.get("parou", ""), (case[:3], result)


@pytest.mark.asyncio
async def test_fechar_avisos_nao_gasta_o_tempo_do_clique() -> None:
    """No iGUT real, os dois avisos de estoque aparecem um depois do outro e, juntos, passavam do limite do clique."""
    async with replica("?estoque") as page:
        plan = CAT.plan(appt("US Transvaginal", conv="PARTICULAR"), incluir_particular=True)
        result = await IgutOrderAssistant(page, timeout_ms=1500).prepare(plan, unidade="Asa Norte")
        assert "CID: Z01.4" in result["conteudo"] and await page.evaluate(NADA_SALVO)


@pytest.mark.asyncio
async def test_janela_minimizada_volta_para_a_frente() -> None:
    async with replica() as page:
        session = await page.context.new_cdp_session(page)

        async def window() -> dict:
            return await session.send("Browser.getWindowForTarget")

        await session.send("Browser.setWindowBounds", {"windowId": (await window())["windowId"], "bounds": {"windowState": "minimized"}})
        assert (await window())["bounds"]["windowState"] == "minimized"
        plan = CAT.plan(appt("US Transvaginal", conv="PARTICULAR"), incluir_particular=True)
        await IgutOrderAssistant(page).open(plan, unidade="Asa Norte")
        assert (await window())["bounds"]["windowState"] == "maximized"


@pytest.mark.asyncio
async def test_nome_que_nao_existe_na_tela_mostra_o_que_ha() -> None:
    async with replica() as page:
        plan = CAT.plan(appt("Holter 24h", conv="PARTICULAR"), incluir_particular=True)
        plan.exames[0].marcar = ["HOLTER DE TRÊS CANAIS"]
        with pytest.raises(OrderPreparationError, match="Na tela aparece: ECG CONVENCIONAL DE 12 DERIVAÇÕES, HOLTER 24H"):
            await IgutOrderAssistant(page, timeout_ms=2500).prepare(plan, unidade="Asa Norte")


@pytest.mark.asyncio
async def test_nunca_clica_em_botao_que_salva_e_reconhece_o_que_o_medico_salvou() -> None:
    source = (ROOT / "core/connectors/igut_orders.py").read_text(encoding="utf-8")
    assert len(re.findall(r"\.(?:click|dblclick|tap|press|check|dispatch_event)\(", source)) == 1
    async with replica() as page:
        assistant = IgutOrderAssistant(page, timeout_ms=6000)
        plan = CAT.plan(appt("US Transvaginal", conv="PARTICULAR"), incluir_particular=True)
        # O nome do login pode demorar a aparecer depois que a página abre.
        await page.locator("#login").evaluate("e => { e.style.visibility = 'hidden'; setTimeout(() => e.style.visibility = '', 1000); }")
        result = await assistant.prepare(plan, unidade="Asa Norte")
        for name in ("Salvar Exames", "Finalizar", "Enviar Arquivos", "Atestado"):
            with pytest.raises(OrderPreparationError, match="só do médico"):
                await assistant._click(page.get_by_text(name, exact=True), name)
        assert await page.evaluate(NADA_SALVO)
        assert (result["pedidos_hoje"], await assistant.orders_today()) == (0, 0)
        await page.locator("#salvar").click()  # aqui é o médico
        assert await assistant.saved(result["pedidos_hoje"])


def test_leitura_de_cids_na_tela() -> None:
    assert find_cids("SOLICITO: sessão CID: P925   , N 640") == ["P925", "N640"]
    assert find_cids("CID: N80.0 / R10.2") == ["N800", "R102"]
    assert find_cids("CID: Z34\nA 12 semanas") == ["Z34"] and find_cids("CID: E63.9 F41") == ["E639", "F41"]
    assert find_cids("Placa ABC 2026, sem código") == []
    assert dedupe_cids("CID: R060 CID: R06.0 exame de rotina") == "CID: R060 exame de rotina"


def test_cid_da_triagem_sozinha_ou_junto_com_o_exame() -> None:
    """Regra da equipe: triagem sozinha é R06.0; junto com transvaginal + doppler da mesma paciente no mesmo dia, Z01.4."""
    def dia(*tipos: str) -> dict:
        slots = [{**appt(t, conv="INAS - GDF", aid=str(100 + n)), "date": "2026-12-28"} for n, t in enumerate(tipos)]
        return {p.appointment["appointment_type"]: p for p in EM_USO.plan_agenda(slots) if p.decisao == PREPARAR}

    assert dia("Triagem")["Triagem"].cids == ["R06.0"]
    junto = dia("Triagem", "Ecografia transvaginal com doppler")["Triagem"]
    assert junto.cids == ["Z01.4"] and "sozinha seria R06.0" in " ".join(junto.avisos)
    assert dia("Triagem", "US Obstétrica com Doppler")["Triagem"].cids == ["R06.0"]  # obstetrícia (Z34): não muda
    outra = {**appt("Ecografia transvaginal com doppler", conv="INAS - GDF", aid="200"), "date": "2026-12-28",
             "patient": {"id": "9", "name": "OUTRA PACIENTE", "cpf": "11144477735", "phone": ""}}
    slots = [{**appt("Triagem", conv="INAS - GDF", aid="100"), "date": "2026-12-28"}, outra]
    assert next(p for p in EM_USO.plan_agenda(slots) if "triagem" in p.regras).cids == ["R06.0"]  # exame de outra paciente não conta


def test_coleta_e_triagem_com_agendamento_proprio_nao_entram_na_consulta() -> None:
    """Como a equipe marca no GDF (28/12/2026): consulta, coleta e triagem em três agendamentos do mesmo horário.

    O iGUT repete "Procedimento - Ambulatório" e "TRIAGEM" como tipos secundários da consulta; eles já têm o próprio
    agendamento (e a própria guia), então a consulta é só a consulta, sem "Não reconheci" e sem o aviso de triagem.
    """
    consulta = {**appt("CONSULTA - 20 MIN", conv="INAS - GDF", aid="10"), "tipos_secundarios": ["Procedimento - Ambulatório", "TRIAGEM"]}
    coleta = {**appt("Procedimento - Ambulatório", conv="INAS - GDF", aid="11"), "igut_codes": ["41301099"]}
    triagem = appt("TRIAGEM", conv="INAS - GDF", aid="12")
    planos = {p.chave: p for p in EM_USO.plan_agenda([consulta, coleta, triagem])}
    assert planos["10"].decisao == PULAR and "agendamento próprio" in planos["10"].motivo
    assert "Não reconheci" not in planos["10"].motivo and "não acrescenta" not in planos["10"].motivo
    assert planos["11"].decisao == PREPARAR and planos["11"].exames[0].subgrupo == "COLETA DE PREVENTIVO"
    assert planos["12"].decisao == PREPARAR and "triagem" in planos["12"].regras
    # Sem os outros agendamentos, o tipo secundário continua valendo (e o que não se reconhece vai para uma pessoa).
    sozinha = EM_USO.plan_agenda([consulta])
    assert [p.decisao for p in sozinha] != [PULAR] or "agendamento próprio" not in sozinha[0].motivo


@pytest.mark.parametrize(("estado", "trecho"), [
    ("Retorno", "Retorno"), ("Carteirinha vencida", "carteirinha como vencida"),
    ("Autorização Negada", "autorização como negada"), ("Cortesia", "cortesia"),
])
def test_estado_da_agenda_que_pede_uma_pessoa(estado: str, trecho: str) -> None:
    """Casos reais de 29/12/2026 e 05/01/2027: com estes estados no agendamento, nada de pedido nem de guia sozinho."""
    for tipo in ("CONSULTA - 20 MIN", "TRIAGEM", "Cardiotocografia Anteparto - Ambulatorio"):
        plan = EM_USO.plan({**appt(tipo, conv="INAS - GDF"), "status_avulso": estado})
        assert plan.decisao == CONFERIR and trecho in plan.motivo, (tipo, plan.motivo)
    # "Autorizado" e vazio seguem como sempre.
    assert EM_USO.plan({**appt("TRIAGEM", conv="INAS - GDF"), "status_avulso": "Autorizado"}).decisao == PREPARAR
    assert EM_USO.plan({**appt("TRIAGEM", conv="INAS - GDF"), "status_avulso": ""}).decisao == PREPARAR


def test_especialidade_informada_quando_o_cadastro_vem_vazio() -> None:
    """Caso real (29/12/2026): a Dra. Manuela (184185) vem sem especialidade no iGUT; a clínica informou que é ginecologista."""
    vazio = {**appt("CONSULTA - 20 MIN", conv="INAS - GDF", aid="20"), "professional": {"id": "184185", "name": "MANUELA LAGO MIRANDA", "specialty": ""}}
    assert "especialidade" in EM_USO.plan(vazio).motivo  # sozinho, sem a informação: para
    [plano] = EM_USO.plan_agenda([vazio])
    assert plano.decisao == PULAR and plano.appointment["professional"]["specialty"] == "Ginecologista", plano.motivo
    # Quem já tem especialidade no iGUT não muda; e outro profissional sem especialidade continua parando.
    proprio = {**vazio, "appointment_id": "21", "professional": {**vazio["professional"], "specialty": "Obstetra"}}
    assert EM_USO.plan_agenda([proprio])[0].appointment["professional"]["specialty"] == "Obstetra"
    outro = {**vazio, "appointment_id": "22", "professional": {"id": "999", "name": "OUTRA", "specialty": ""}}
    assert EM_USO.plan_agenda([outro])[0].decisao == CONFERIR
    # A Thauana (208677) é mastologista (informado pelo Lucas em 28/12/2026): consulta dela não pede pedido médico.
    masto = {**vazio, "appointment_id": "23", "professional": {"id": "208677", "name": "THAUANA DIAS DOS SANTOS", "specialty": ""}}
    [plano] = EM_USO.plan_agenda([masto])
    assert plano.appointment["professional"]["specialty"] == "Mastologista" and plano.decisao == PULAR, plano.motivo


def test_combo_sem_abdome_marca_os_quatro_exames_do_combo_sem_o_abdome() -> None:
    """Caso real (agenda do GDF): "COMBO SEM ABDOME", e em Códigos os ultrassons de tireoide, mamas, axila e transvaginal,
    mais o doppler. Antes o sistema não reconhecia e deixava para uma pessoa sem dizer por quê."""
    for tipo in ("COMBO SEM ABDOME", "US - COMBO SEM ABDOME TOTAL"):
        plan = CAT.plan(appt(tipo))
        assert plan.decisao == "PREPARAR", (tipo, plan.motivo)
        (exame,) = plan.exames
        assert exame.subgrupo == "COMBO GINECOLÓGICO" and plan.cids == ["Z01.4"]
        assert sorted(exame.marcar) == ["ECOGRAFIA AXILAR BILATERAL", "ECOGRAFIA MAMÁRIA BILATERAL",
                                        "ECOGRAFIA TIREÓIDE COM DOPPLERFLUXOMETRIA", "ECOGRAFIA TRANSVAGINAL COM DOPPLER FLUXOMETRIA"]
        assert "sem o abdome total" in " ".join(plan.avisos)
    assert "ECOGRAFIA DE ABDOME TOTAL" in CAT.plan(appt("COMBO")).exames[0].marcar  # o combo comum continua igual


@pytest.mark.parametrize(("tipo", "codigos", "decisao", "trecho"), [
    # O exame está em Códigos e Guia; o tipo não diz (casos reais de 06/01 e 15/01/2027).
    ("Ecografia ambulatorial - 30 min", ["40901300", "40901386"], PREPARAR, "ECOGRAFIA TRANSVAGINAL COM DOPPLER"),
    ("Procedimento", ["40901300"], PREPARAR, "ECOGRAFIA TRANSVAGINAL"),
    ("Procedimento - Ambulatório", ["41301099"], PREPARAR, "COLETA DE PREVENTIVO"),
    ("Rotina Preventivo", ["41401514"], PREPARAR, "TRIAGEM"),  # caso real de 06/01/2027: a oximetria é a triagem
    # Um código que o catálogo não sabe ler: uma pessoa, com o nome que o iGUT mostra.
    ("Ecografia ambulatorial - 30 min", ["40901211"], CONFERIR, "US - Órgãos superficiais (40901211)"),
    ("Ecografia ambulatorial - 30 min", ["40901211", "40901386"], CONFERIR, "US - Órgãos superficiais (40901211)"),
    # Junto dos outros exames são as axilas, mesmo com quantidade 1 na agenda (187 das 195 guias do GDF em 2026 levam 2).
    ("Ecografia ambulatorial - 30 min", ["40901211", "40901122", "40901300", "40901386"], PREPARAR, "AXILAR BILATERAL"),
    ("Procedimento", ["41301544"], PREPARAR, "COLPO/VULVO/ANUS"),  # tabela liberada pelo Lucas em 30/12/2026
    ("Procedimento", ["40901386"], CONFERIR, "(40901386)"),  # Doppler sozinho: de quê?
    ("Ecografia ambulatorial - 30 min", [], CONFERIR, "não diz com clareza"),
])
def test_marcacao_generica_le_os_codigos_do_igut(tipo: str, codigos: list[str], decisao: str, trecho: str) -> None:
    nomes = {"40901211": "US - Órgãos superficiais", "41301544": "Colposcopia por vídeo"}
    plan = EM_USO.plan({**appt(tipo, conv="INAS - GDF"), "igut_codes": codigos, "igut_nomes": nomes})
    assert plan.decisao == decisao, plan.motivo
    assert trecho in (plan.motivo if decisao == CONFERIR else plan.resumo()), (plan.motivo, plan.resumo())


def test_tipo_que_diz_o_exame_nao_e_generico() -> None:
    """'Procedimento - Implante...' diz o que é: os códigos não mudam a decisão."""
    sem = EM_USO.plan(appt("Procedimento - Implante subdérmico hormonal", conv="INAS - GDF"))
    com = EM_USO.plan({**appt("Procedimento - Implante subdérmico hormonal", conv="INAS - GDF"), "igut_codes": ["99999999"]})
    assert (sem.decisao, sem.motivo) == (com.decisao, com.motivo)
    assert not EM_USO.generic(appt("Procedimento - Implante subdérmico hormonal"))


@pytest.mark.parametrize(("codigos", "qtd", "decisao", "trecho"), [
    # 15/01/2027: tireoide (40901203) e transvaginal, cada uma com o seu Doppler (Doppler x2), e abdome total.
    (["40901203", "40901122", "40901300", "40901386"], {"40901386": 2}, PREPARAR, "TIREÓIDE COM DOPPLER"),
    # Axilas: 40901211 com quantidade 2, como em todos os COMBOs do GDF.
    (["40901203", "40901114", "40901211", "40901300", "40901386"], {"40901211": 2, "40901386": 2}, PREPARAR, "AXILAR BILATERAL"),
    # Um Doppler só para dois exames: o pedido da tireoide no iGUT só existe com Doppler, e a equipe o usa mesmo quando a guia não
    # leva o Doppler (65 guias de abdome, tireoide e axilas no GDF em 2026). Tabela liberada em 30/12/2026.
    (["40901203", "40901300", "40901386"], {"40901386": 1}, PREPARAR, "TIREÓIDE COM DOPPLER"),
    # 40901211 com quantidade 1: uma estrutura superficial só, não se sabe qual.
    (["40901211"], {"40901211": 1}, CONFERIR, "(40901211)"),
])
def test_codigos_do_igut_com_quantidade(codigos: list[str], qtd: dict, decisao: str, trecho: str) -> None:
    plan = EM_USO.plan({**appt("ECOGRAFIA AMBULATORIAL - 30 MIN", esp="Ultrassonografia Obstétrica e Ginecológica", conv="INAS - GDF"),
                        "igut_codes": codigos, "igut_qtd": qtd})
    assert plan.decisao == decisao, plan.motivo
    assert trecho in (plan.motivo if decisao == CONFERIR else plan.resumo()), (plan.motivo, plan.resumo())
    if decisao == PREPARAR:
        assert plan.cids == ["Z01.4"]


def test_tipo_desconhecido_usa_os_codigos_do_igut() -> None:
    """Um nome de agendamento que o catálogo não conhece não pode virar 'não reconheci' se o exame está em Códigos e Guia."""
    sem = EM_USO.plan(appt("Exame da Dra. Fulana", conv="INAS - GDF"))
    assert sem.decisao == CONFERIR
    com = EM_USO.plan({**appt("Exame da Dra. Fulana", conv="INAS - GDF"), "igut_codes": ["40901300", "40901386"]})
    assert com.decisao == PREPARAR and "TRANSVAGINAL COM DOPPLER" in com.resumo()
    assert any("valem os códigos lançados em Códigos e Guia" in a for a in com.avisos)
    estranho = EM_USO.plan({**appt("Exame da Dra. Fulana", conv="INAS - GDF"), "igut_codes": ["31303072"], "igut_nomes": {"31303072": "Excisão de pólipo cervical"}})
    assert estranho.decisao == CONFERIR and "Excisão de pólipo cervical (31303072)" in estranho.motivo


@pytest.mark.parametrize(("codigos", "trecho"), [
    (["40901246"], "OBSTÉTRICA COM DOPPLERFLUXOMETRIA"),
    (["40901238", "40901300"], "OBSTÉTRICA SIMPLES + TRANSVAGINAL"),
    (["40901254"], "TRANSLUCÊNCIA NUCAL"),
])
def test_ecografia_obstetrica_pelo_codigo_do_igut(codigos: list[str], trecho: str) -> None:
    plan = EM_USO.plan({**appt("ECOGRAFIA AMBULATORIAL - 15 MIN", esp="Ultrassonografia Obstétrica e Ginecológica", conv="SAUDE CAIXA"),
                        "igut_codes": codigos})
    assert plan.decisao == PREPARAR and trecho in plan.resumo() and plan.cids == ["Z34"], (plan.motivo, plan.resumo())
    # 40901262 é a do II trimestre (a do I é a translucência, 40901254): tabela liberada em 30/12/2026.
    morfo = EM_USO.plan({**appt("ECOGRAFIA AMBULATORIAL - 15 MIN", conv="SAUDE CAIXA"), "igut_codes": ["40901262"]})
    assert morfo.decisao == PREPARAR and "MORFOLÓGICA DO II TRIMESTRE" in morfo.resumo() and morfo.cids == ["Z34"]


@pytest.mark.parametrize(("tipo", "esp", "principais", "junto"), [
    ("Us obstétrica simples", "Obstetra", ["40901238"], []),
    ("US Simples e TV", "Obstetra", ["40901238", "40901300"], []),
    ("Consulta 30 MIN", "Nutricionista", ["50000560"], ["20101090", "20101104", "41301048"]),  # 7 de 7 guias da equipe no GDF
    ("US Transvaginal com doppler", "Ginecologista", ["40901300", "40901386"], []),
    ("COMBO", "Ultrassonografia", [], []),  # o COMBO vem sempre de Códigos e Guia (quantidades)
])
def test_codigo_da_guia_pela_regra_quando_a_equipe_nao_lancou(tipo: str, esp: str, principais: list[str], junto: list[str]) -> None:
    plan = EM_USO.plan(appt(tipo, esp=esp, conv="INAS - GDF"))
    assert plan.decisao == PREPARAR
    assert EM_USO.default_codes(plan) == (principais, junto)


def test_consulta_da_pediatra_sem_especialidade_no_igut_nao_pede_pedido() -> None:
    """Caso real (29/12/2026): a Josiane (100496) vem sem especialidade no iGUT; o Lucas informou que é pediatra."""
    a = {**appt("Consulta 30 MIN", conv="SAUDE CAIXA", aid="30"), "professional": {"id": "100496", "name": "DRA. FICTICIA", "specialty": ""}}
    [plan] = EM_USO.plan_agenda([a])
    assert plan.decisao == PULAR and "pediatria" in plan.motivo
    assert EM_USO.no_guide(plan.appointment) == ""  # sem pedido médico, mas a guia da consulta continua
    outra = {**a, "professional": {**a["professional"], "id": "1"}}
    assert EM_USO.plan_agenda([outra])[0].decisao == CONFERIR  # quem ninguém informou segue para uma pessoa


@pytest.mark.asyncio
async def test_paciente_que_o_igut_so_acha_pelo_cpf() -> None:
    """A busca pelo nome não traz ninguém; pelo CPF com pontos, traz, e o nome é conferido do mesmo jeito."""
    async with replica("?aberta&soporcpf") as page:
        assert "CID: R06.0" in (await prepare(page, "Triagem", "Ginecologia"))["conteudo"]
