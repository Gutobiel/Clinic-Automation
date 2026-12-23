from __future__ import annotations

import shutil
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from core.connectors.igut_orders import IgutOrderAssistant, OrderPreparationError, dedupe_cids, same_doctor
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog

ROOT = Path(__file__).resolve().parents[1]
MARCONDES = "MARCONDES CARNEIRO LEITE JUNIOR"
CAT = MedicalOrderCatalog.load(ROOT / "tenants/nova-gesta/medical_orders.json")


def appt(tipo: str, *, esp: str = "Ginecologia e Obstetrícia", conv: str = "Saúde Caixa", aid: str = "1") -> dict:
    return {
        "appointment_id": aid, "date": "2026-12-24", "time": "09:00", "appointment_type": tipo,
        "patient": {"id": "2", "name": "Paciente Teste Silva", "cpf": "529.982.247-25", "phone": ""},
        "professional": {"name": MARCONDES, "specialty": esp}, "insurance": {"name": conv},
    }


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
    "Ecografia Morfológica", "Morfológica III trimestre", "COMBO gineco", "Consulta em consultório", "Ecografia pélvica",
    "Triagem + Procedimento X", "Ecografia",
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


def test_cids_e_login() -> None:
    assert dedupe_cids("CID: Z01.4 CID: Z01.4 CID: Z01.4") == "CID: Z01.4"
    assert dedupe_cids("CID: R06.0 CID: Z01.4 CID: R06.0") == "CID: R06.0 CID: Z01.4"
    assert same_doctor("MARCONDES.JUNIOR", MARCONDES)
    assert not same_doctor("CAMILA.OLIVEIRA", MARCONDES)
    assert not same_doctor("", MARCONDES)


@asynccontextmanager
async def replica(query: str = ""):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome")
            if not chrome:
                pytest.skip("Chromium do Playwright não instalado")
            browser = await pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        page = await browser.new_page()
        await page.goto((ROOT / "tests/fixtures/igut_replica.html").as_uri() + query)
        yield page
        await browser.close()


async def prepare(page, tipo: str, esp: str = "Ginecologia e Obstetrícia", **changes):
    plan = CAT.plan({**appt(tipo, esp=esp, conv="PARTICULAR"), **changes}, incluir_particular=True)
    return await IgutOrderAssistant(page, timeout_ms=2500).prepare(plan, unidade="Asa Norte")


@pytest.mark.asyncio
@pytest.mark.parametrize(("tipo", "esp", "marcados", "texto"), [
    ("Morfológica I trimestre", "Obstetrícia", 4, "CID: Z34"),
    ("US Transvaginal", "Ginecologia", 1, "CID: Z01.4"),
    ("Triagem", "Ginecologia", 2, "CID: R06.0"),
    ("Consulta com coleta de preventivo", "Ginecologia", 1, "CID: R06.0 CID: Z01.4"),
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
    async with replica() as page:
        with pytest.raises(OrderPreparationError, match="Entre com o login certo"):
            await prepare(page, "US Transvaginal", professional={"name": "CAMILA LOPES GUERRA DE OLIVEIRA", "specialty": ""})
        with pytest.raises(OrderPreparationError, match="CPF da agenda"):
            await prepare(page, "Triagem", patient={"name": "Paciente Teste Silva", "cpf": "12345678909"})
    async with replica() as page:
        with pytest.raises(OrderPreparationError, match="convênio"):
            plan = CAT.plan(appt("Triagem"))
            await IgutOrderAssistant(page, timeout_ms=2500).prepare(plan, unidade="Asa Norte")
