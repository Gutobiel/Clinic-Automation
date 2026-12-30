"""O painel aberto num navegador de verdade, clicando como uma pessoa. Pacientes fictícias; nada vai ao iGUT nem aos portais."""
from __future__ import annotations

import asyncio
import re
import socket
import threading
import time

import pytest
import uvicorn
from test_painel import AMANHA, AutomacaoFalsa

from core.api.app import create_app
from core.api.painel import Painel
from core.config.settings import AppSettings
from core.orchestrator.runner import GuideOrchestrator


@pytest.fixture
def servidor(tmp_path, monkeypatch):
    monkeypatch.setenv("PAINEL_SENHA_MEDICO", "senha-do-medico")
    monkeypatch.setenv("PAINEL_SENHA_EQUIPE", "senha-da-equipe")
    settings = AppSettings(db_path=str(tmp_path / "jobs.db"), downloads_dir=str(tmp_path / "baixados"))
    falsa = AutomacaoFalsa()
    app = create_app(settings, GuideOrchestrator(settings), Painel(settings, falsa, medico="DR. FICTICIO"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        porta = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=porta, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{porta}", falsa
    server.should_exit = True
    thread.join(5)


async def test_o_painel_no_navegador_faz_tudo_pelos_botoes(servidor) -> None:
    from playwright.async_api import async_playwright, expect

    url, falsa = servidor
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1400, "height": 900})
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))  # as confirmações ("Iniciar?", "Aprovar?")
        await page.goto(f"{url}/painel")

        # Entrar: senha errada, depois a certa.
        await expect(page.locator("#entrada")).to_be_visible()
        await page.fill("#nome", "Ana da Recepção")
        await page.fill("#senha", "errada")
        await page.click("#form-entrada button[type=submit]")
        await expect(page.locator("#erro-entrada")).to_have_text("Senha errada.")
        await page.fill("#senha", "senha-da-equipe")
        await page.click("#form-entrada button[type=submit]")
        await expect(page.locator("#app")).to_be_visible()
        await expect(page.locator("#quem")).to_contain_text("Ana da Recepção · Equipe")
        await expect(page.locator("#aprovar")).to_be_hidden()  # só o médico aprova
        await expect(page.locator("#ver-igut")).to_have_text("iGUT: pronto")

        # Sem lista: indicadores zerados e mensagem de vazio, nada inventado.
        await page.fill("#dia", AMANHA)
        await page.dispatch_event("#dia", "change")
        await expect(page.locator("#i-total")).to_have_text("0")
        await expect(page.locator("#vazio")).to_be_visible()
        await expect(page.locator("#iniciar")).to_be_disabled()
        await expect(page.locator("#proximo")).to_contain_text("clique em Carregar lista")
        await expect(page.locator("#carregar")).to_have_class("botao destaque")

        await page.click("#carregar")
        await expect(page.locator("#aviso")).to_contain_text("Lista carregada: 7 atendimento(s) de convênios que o sistema faz (e 1 de outros")
        await expect(page.locator("#aviso")).to_contain_text("Já conferida no iGUT, sem gravar nada.")  # carregar já confere
        await expect(page.locator("#carregando")).to_be_hidden()
        await expect(page.locator("#tabela tbody tr", has_text="BIA FICTICIA")).to_contain_text("Autorizada (equipe)")
        await expect(page.locator("#tabela tbody tr")).to_have_count(7)  # só GDF; a Helo (Saúde Caixa) fica escondida
        await expect(page.locator("#todos-texto")).to_contain_text("(1)")
        await page.check("#todos")
        await expect(page.locator("#tabela tbody tr")).to_have_count(8)
        await expect(page.locator("#tabela tbody tr", has_text="HELO FICTICIA")).to_contain_text("Com a equipe")
        await page.uncheck("#todos")

        # Calendário: o dia escolhido aparece marcado e ganha o ponto de "lista carregada"; a rosca mostra a lista.
        dia_n = str(int(AMANHA[-2:]))
        await expect(page.locator(f'#calendario button[data-dia="{AMANHA}"]')).to_have_class("escolhido")
        await expect(page.locator(f'#calendario button[data-dia="{AMANHA}"] .ponto')).to_have_count(1)
        await expect(page.locator(f'#calendario button[data-dia="{AMANHA}"]')).to_contain_text(dia_n)
        await expect(page.locator("#rosca .legenda li", has_text="Pendentes")).to_contain_text("6")  # a Bia já tem guia da equipe
        await expect(page.locator("#rosca .legenda li", has_text="Autorizadas")).to_contain_text("1")
        await expect(page.locator("#i-pendentes")).to_have_text("6")
        # Filtros por especialidade e profissional.
        await expect(page.locator("#f-profissional option")).to_have_count(2)
        await page.select_option("#f-profissional", index=1)
        await expect(page.locator("#tabela tbody tr")).to_have_count(7)
        await page.select_option("#f-profissional", "")
        # Clicar em outro dia no calendário troca a lista (vazia) e volta.
        await page.click("#cal-prox")
        outro = page.locator("#calendario button:not(.fora)").first
        await outro.click()
        await expect(page.locator("#i-total")).to_have_text("0")
        await page.fill("#dia", AMANHA)
        await page.dispatch_event("#dia", "change")
        await expect(page.locator("#tabela tbody tr")).to_have_count(7)
        await expect(page.locator("#i-total")).to_have_text("7")
        await expect(page.locator("#proximo")).to_contain_text("O médico precisa entrar no painel")  # já conferida: falta aprovar

        # Tirar a Bia da lista e conferir sem gravar.
        bia = page.locator("#tabela tbody tr", has_text="BIA FICTICIA")
        await bia.get_by_role("button", name="Tirar").click()
        await expect(bia).to_have_class("removido ")
        await expect(page.locator("#i-total")).to_have_text("6")
        await page.click("#conferir")
        await expect(page.locator("#tabela tbody tr", has_text="ANA FICTICIA")).to_contain_text("Conferido: faz o pedido")
        await expect(page.locator("#aprovacao")).to_contain_text("0 de 5 pedidos aprovados")
        await expect(page.locator("#proximo")).to_contain_text("O médico precisa entrar no painel")
        assert falsa.feitos == []

        # O médico entra e aprova.
        await page.click("#sair")
        await page.select_option("#perfil", "medico")
        await page.fill("#senha", "senha-do-medico")
        await page.click("#form-entrada button[type=submit]")
        await expect(page.locator("#aprovar")).to_have_text("Aprovar 5 pedido(s)")  # a Bia tirada é consulta: não tem pedido médico
        await expect(page.locator("#aprovar")).to_have_class("botao aprovar destaque")
        await page.click("#aprovar")
        await expect(page.locator("#aprovacao")).to_contain_text("5 de 5 pedidos aprovados · DR. FICTICIO")
        await expect(page.locator("#aprovar")).to_have_text("Pedidos aprovados")
        await expect(page.locator("#aprovar")).to_be_disabled()
        await expect(page.locator("#proximo")).to_contain_text("Clique em Iniciar")

        # Iniciar, pausar no meio de uma paciente, retomar, parar e retomar de novo.
        falsa.segurar.clear()
        await page.click("#iniciar")
        await expect(page.locator("#estado")).to_have_text("Rodando")
        await expect(page.locator("#agora")).to_contain_text("ANA FICTICIA")
        await expect(page.locator("#tabela tbody tr.atual")).to_contain_text("ANA FICTICIA")
        await page.click("#pausar")
        await expect(page.locator("#estado")).to_have_text("Pausando…")
        falsa.segurar.set()
        await expect(page.locator("#estado")).to_have_text("Pausada")
        await expect(page.locator("#tabela tbody tr", has_text="ANA FICTICIA")).to_contain_text("Autorizada")
        await expect(page.locator("#i-autorizadas")).to_have_text("1")
        falsa.segurar.clear()
        falsa.entrou.clear()
        await page.click("#retomar")
        await expect(page.locator("#estado")).to_have_text("Rodando")
        await page.click("#parar")
        await expect(page.locator("#estado")).to_have_text("Parando…")
        falsa.segurar.set()
        await expect(page.locator("#estado")).to_have_text("Parada")
        await expect(page.locator("#retomar")).to_be_enabled()
        await page.click("#retomar")
        await expect(page.locator("#i-pendentes")).to_have_text("0", timeout=15000)
        await expect(page.locator("#estado")).to_have_text("Parada")
        await expect(page.locator("#i-progresso")).to_contain_text("(100%)")
        await expect(page.locator("#i-analise")).to_have_text("1")
        await expect(page.locator("#i-negadas")).to_have_text("1")
        await expect(page.locator("#registro")).to_contain_text("Execução concluída.")
        # A Bia foi tirada; cada uma foi feita uma vez só. A Carla (7002) ficou em análise: ao retomar, o sistema só vê se o
        # convênio respondeu (que ele não pede outra guia está em test_em_analise_um_print_so_e_autorizado_so_depois_de_ver).
        assert sorted(falsa.feitos) == ["7000", "7002", "7002", "7003", "7004", "7005"]

        # Detalhe de uma paciente, com o passo a passo dela.
        await page.locator("#tabela tbody tr", has_text="DORA FICTICIA").get_by_role("button", name="Ver").click()
        await expect(page.locator("#detalhe")).to_be_visible()
        await expect(page.locator("#d-registro")).to_contain_text("NEGADA")
        await page.click("#detalhe button[value=fechar]")

        # O menu fica escondido: aparece pelo botão do topo (ou pela borda esquerda) e some ao escolher.
        await expect(page.locator("#lado")).to_be_hidden()
        await page.click("#menu-abrir")
        await expect(page.locator("#lado")).to_be_visible()
        await expect(page.locator("#menu-abrir")).to_have_attribute("aria-expanded", "true")
        # Problemas: resolver um, com nota.
        await page.click("button.aba[data-aba=problemas]")
        await expect(page.locator("#lado")).to_be_hidden()
        primeiro = page.locator("#lista-problemas li", has_text="DORA FICTICIA")
        await primeiro.get_by_role("button", name="Marcar como resolvido").click()
        await page.fill("#r-nota", "convênio avisado")
        await page.click("#form-resolver button[value=ok]")
        await expect(primeiro).to_contain_text("Resolvido por DR. FICTICIO")

        # Histórico com as execuções (pela borda esquerda, como quem usa o mouse).
        await page.mouse.move(2, 400)
        await expect(page.locator("#lado")).to_be_visible()
        await page.click("button.aba[data-aba=historico]")
        await expect(page.locator("#tabela-historico tbody tr")).to_have_count(2)
        await expect(page.locator("#tabela-historico tbody")).to_contain_text("Parada")
        await expect(page.locator("#tabela-historico tbody")).to_contain_text("Concluída")

        # Perguntas para a equipe: responder uma; ela sai de "Sem resposta" e mostra quem respondeu.
        await page.click("#menu-abrir")
        await page.click("button.aba[data-aba=perguntas]")
        await expect(page.locator("#n-perguntas")).to_be_visible()
        abertas = int(await page.locator("#q-abertas").inner_text())
        assert abertas >= 10
        cartao = page.locator("#lista-perguntas article[data-id=teleatendimento]")
        await cartao.get_by_role("button", name="Enviar resposta").click()  # vazio: não envia
        await expect(page.locator("#q-abertas")).to_have_text(str(abertas))
        await cartao.locator("textarea").fill("Retorno até 30 dias não tem guia nova no GDF.")
        await cartao.get_by_role("button", name="Enviar resposta").click()
        await expect(page.locator("#aviso")).to_contain_text("Resposta guardada")
        await expect(page.locator("#q-abertas")).to_have_text(str(abertas - 1))
        await expect(page.locator("#lista-perguntas article[data-id=teleatendimento]")).to_have_count(0)  # saiu das abertas
        await page.click(".filtros-perguntas .chip[data-filtro=respondidas]")
        respondida = page.locator("#lista-perguntas article[data-id=teleatendimento]")
        await expect(respondida).to_contain_text("Retorno até 30 dias não tem guia nova no GDF.")
        await expect(respondida).to_contain_text("DR. FICTICIO")
        await browser.close()


async def test_calendario_escolhe_varios_dias_e_explica_os_botoes(servidor) -> None:
    from datetime import date, timedelta

    from playwright.async_api import async_playwright, expect

    url, _ = servidor
    # Três dias seguidos dentro do mesmo mês (para não depender de virar o mês na tela).
    base = date.today() + timedelta(days=1)
    if base.day > 25:
        base = (base.replace(day=1) + timedelta(days=32)).replace(day=5)
    d1, d2, d3 = (base + timedelta(days=n) for n in range(3))
    iso = [d.isoformat() for d in (d1, d2, d3)]
    curta = lambda d: f"{d.day:02d}/{d.month:02d}"  # noqa: E731
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1400, "height": 900})
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await page.goto(f"{url}/painel")
        await page.fill("#nome", "Ana da Recepção")
        await page.fill("#senha", "senha-da-equipe")
        await page.click("#form-entrada button[type=submit]")
        await expect(page.locator("#app")).to_be_visible()
        await page.fill("#dia", iso[0])
        await page.dispatch_event("#dia", "change")

        # Um por um: 1º, 2º e 3º dia -> o intervalo vai até o último clicado.
        for dia in iso:
            await page.click(f'#calendario button[data-dia="{dia}"]')
        await expect(page.locator("#cal-escolha")).to_contain_text(f"{curta(d1)} a {curta(d3)} · 3 dias")
        await expect(page.locator("#calendario button.no-intervalo")).to_have_count(3)
        await expect(page.locator("#carregar")).to_have_text("Carregar 3 dias")
        # Clicar num dia anterior recomeça: um dia só.
        await page.click(f'#calendario button[data-dia="{iso[1]}"]')
        await expect(page.locator("#cal-escolha")).to_contain_text(f"Escolhido: ")
        await expect(page.locator("#calendario button.no-intervalo")).to_have_count(0)
        # Primeiro e último, sem o do meio: o do meio entra junto (como hotel).
        await page.click(f'#calendario button[data-dia="{iso[0]}"]')
        await page.click(f'#calendario button[data-dia="{iso[2]}"]')
        await expect(page.locator("#cal-escolha")).to_contain_text("3 dias")

        await page.click("#carregar")
        await expect(page.locator("#aviso")).to_contain_text("Lista carregada (3 dias)")
        await expect(page.locator("#tabela tbody tr")).to_have_count(21)  # 7 por dia
        await expect(page.locator("#tabela tbody tr").first.locator(".dia-linha")).to_have_text(curta(d1))
        await expect(page.locator("#i-tempo")).to_have_text(re.compile(r"^~\d+ (h|min)"))
        await expect(page.locator("#i-tempo-det")).to_contain_text("paciente(s)")

        # Passar o mouse: a explicação aparece; num botão desligado, diz também o porquê.
        await page.hover("#conferir")
        await expect(page.locator("#dica")).to_be_visible()
        await expect(page.locator("#dica")).to_contain_text("Não grava nem envia nada")
        await page.hover("#pausar")
        await expect(page.locator("#dica")).to_contain_text("Agora está desligado: Só dá para pausar enquanto a automação está rodando.")
        await page.hover("#carregar")
        await expect(page.locator("#dica")).to_contain_text("para os 3 dias")
        await page.mouse.move(5, 890)
        await expect(page.locator("#dica")).to_be_hidden()

        # Quadro da agenda: conta sem carregar a lista (2 dias com GDF: hoje e amanhã), e o clique leva ao dia.
        await expect(page.locator("#ar-quando")).to_contain_text("lido às")
        await expect(page.locator("#ar-dias li")).to_have_count(2)
        await expect(page.locator("#ar-rosca .legenda li.ar-total")).to_contain_text("5")
        amanha = (date.today() + timedelta(days=1)).isoformat()
        await page.locator(f'#ar-dias button[data-dia="{amanha}"]').click()
        await expect(page.locator("#cal-escolha")).to_contain_text(f"Escolhido: ")
        await expect(page.locator(f'#calendario button[data-dia="{amanha}"] .falta')).to_have_text("2")  # 1 falta + 1 com aviso
        await page.click("#ar-atualizar")
        await expect(page.locator("#ar-quando")).to_contain_text("lido às")
        await browser.close()


async def test_filtro_por_convenio(servidor) -> None:
    """A lista filtra por convênio, como já filtra por especialidade e profissional."""
    from playwright.async_api import async_playwright, expect

    from test_painel import AMANHA

    url, _ = servidor
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1400, "height": 900})
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await page.goto(f"{url}/painel")
        await page.fill("#nome", "Ana da Recepção")
        await page.fill("#senha", "senha-da-equipe")
        await page.click("#form-entrada button[type=submit]")
        await expect(page.locator("#app")).to_be_visible()
        await page.fill("#dia", AMANHA)
        await page.dispatch_event("#dia", "change")
        await page.click("#carregar")
        await expect(page.locator("#tabela tbody tr").first).to_be_visible(timeout=15_000)
        await page.check("#todos")  # com os convênios que o sistema ainda não faz, há mais de um convênio na lista
        opcoes = await page.eval_on_selector("#f-convenio", "s => [...s.options].map(o => o.value).filter(Boolean)")
        assert len(opcoes) >= 2, opcoes
        todas = await page.locator("#tabela tbody tr").count()
        await page.select_option("#f-convenio", opcoes[0])
        await expect(page.locator("#tabela tbody tr")).not_to_have_count(todas)
        convenios = await page.eval_on_selector_all("#tabela tbody tr", "rs => rs.map(r => r.innerText)")
        assert convenios and all(opcoes[0].split()[0] in t for t in convenios), convenios
        await browser.close()
