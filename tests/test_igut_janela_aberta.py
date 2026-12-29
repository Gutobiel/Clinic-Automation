"""A janela do agendamento esquecida aberta não pode parar a paciente seguinte.

Caso real (29/12/2026): depois de lançar uma guia, a janela ficou aberta com o login de quem marcou o horário ("nome.sobrenome") no
topo da tela. O programa leu dois logins, achou que o iGUT não era do médico e parou 25 atendimentos.
"""
from __future__ import annotations

from datetime import date

import pytest
from playwright.async_api import async_playwright

from core.connectors.igut_orders import IgutOrderAssistant
from core.connectors.igut_web import IgutWebScraper

TELA = """<style>.modal{display:none;position:fixed;top:0;left:0;background:#fff}.modal.in{display:block}</style>
<header><a href="#">MARCONDES.JUNIOR</a></header>
<div class="modal in" id="myModal2"><b>Horário Agendado:</b> <span>ana.exemplo</span></div>
<div class="modal in" id="myModalExamesNovo">Códigos</div><div class="modal in" id="outraJanela">de outra pessoa</div>"""


@pytest.fixture
async def pagina():
    async with async_playwright() as pw:
        navegador = await pw.chromium.launch()
        page = await navegador.new_page()
        await page.set_content(TELA)
        yield page
        await navegador.close()


async def test_o_login_e_o_do_topo_e_nao_o_da_janela(pagina) -> None:
    assistente = IgutOrderAssistant(pagina, today=date(2026, 12, 29))
    assert await assistente.logged_doctor() == "MARCONDES.JUNIOR"
    await pagina.evaluate("document.querySelector('header a').textContent = 'CARLA.OUTRA'")
    assert await assistente.logged_doctor() == "CARLA.OUTRA"  # login errado continua sendo visto
    await pagina.evaluate("document.querySelector('header').remove()")
    assert await assistente.logged_doctor() == ""


@pytest.mark.parametrize("erro", [False, True])
async def test_lancar_a_guia_deixa_a_tela_limpa(pagina, erro) -> None:
    igut = IgutWebScraper(dry_run=False)
    igut._page = pagina

    async def lanca(**_guia) -> dict:
        if erro:
            raise RuntimeError("caiu no meio")
        return {"success": True}

    igut._close_guide = lanca  # type: ignore[method-assign]
    if erro:
        with pytest.raises(RuntimeError, match="caiu no meio"):
            await igut.close_guide(appointment_id="1")
    else:
        assert (await igut.close_guide(appointment_id="1"))["success"]
    assert await pagina.evaluate("[...document.querySelectorAll('.modal.in')].map(m => m.id)") == ["outraJanela"]  # só fecha as que ele abre
