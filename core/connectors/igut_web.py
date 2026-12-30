"""Integração Playwright com o iGUT Web para fechamento de guias autorizadas.

Fonte de dados:
- Carteirinha, validade, CPF e pedido médico vêm do GOOGLE DRIVE (qualidade
  garantida; fotos do iGUT podem estar desfocadas/ilegíveis).
- Agenda (data, paciente, convênio, médico) vem da API REST do iGUT.

Este módulo é responsável APENAS pelas ações de escrita pós-autorização:
    1. Preenche "Códigos e Guia" (Nº Guia Operadora, Senha, Validade, Data
       Autorização, Tipo de Atendimento, Código + Quantidade).
    2. Envia o PDF autorizado como arquivo do paciente (padrão
       "AUT CONSULTA - DRA <MÉDICO> (<DD/MM>)").
    3. Altera o status da consulta para "Autorizado".

Login usa Cloudflare Turnstile — requer Chrome real via CDP (remote debugging)
ou storage_state salvo de uma sessão manual prévia.

Nenhuma ação de escrita é feita sem que `dry_run=False` seja explicitamente
passado — padrão é `dry_run=True` para segurança em desenvolvimento.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from core.connectors.igut_records import IgutRecords, igut_tab

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Seletores observados no vídeo 27/11/2026 e mapeados via inspecção DOM.
# Prefixo "?" indica seletor a ser confirmado com calibrar_portal.py.
# ---------------------------------------------------------------------------

_SEL = {
    # Agenda — botão do horário do agendamento (ex: "09:00:00")
    # URL do agendamento: /Agendamentos/<id>/Atendimento
    "appt_btn": "button.btn-agendamento, td.hora button, button[data-hora], .fc-event",

    # Tela do agendamento — barra de botões inferior (observada nas screenshots)
    # Botões: Log's | Enviar N/As | Vincular Fatura | arquivos e imagens | Reagendar
    #         | Bloquear | Desmarcar | NF | Códigos e Guia | Enviar MSG | Fechar

    # Códigos e Guia — link/botão na barra inferior
    "codigos_guia_btn": "a:has-text('Códigos e Guia'), button:has-text('Códigos e Guia'), a[href*='codigos'], a[href*='guia']",

    # Modal "Pré pagamento PRE-OP" / Códigos e Guia
    # Campos observados: Token/Número (carteirinha) | Validade | STATUS (select)
    # + campo Senha e campo Nº Guia Operadora (a confirmar via inspect)
    "guia_token": "input[id*='token'], input[placeholder*='Token'], input[placeholder*='Número']",
    "guia_validade_carteira": "input[id*='validade'], input[placeholder*='Validade']",
    "guia_numero_operadora": "input[id*='guia_operadora'], input[id*='numero_guia'], input[placeholder*='Nº Guia'], input[placeholder*='Guia Operadora']",
    "guia_senha": "input[id*='senha'], input[placeholder*='Senha']",
    "guia_data_autorizacao": "input[id*='data_autorizacao'], input[placeholder*='Data Autorização'], input[placeholder*='Data Auto']",
    "guia_status": "select[id*='status'], select[placeholder*='Status']",
    "guia_salvar": "button:has-text('SALVAR'), button[value='SALVAR'], input[value='SALVAR'], button:has-text('Salvar')",
    "guia_fechar": "button:has-text('Fechar'), a:has-text('Fechar')",

    # Enviar arquivo — botão "arquivos e imagens" na barra inferior
    "arquivos_imagens_btn": "button:has-text('arquivos e imagens'), a:has-text('arquivos e imagens'), button:has-text('Arquivos e Imagens')",
    # Depois clica em "ARQUIVOS"
    "arquivos_tab": "button:has-text('ARQUIVOS'), a:has-text('ARQUIVOS')",
    # Botão com "?" que abre o upload (visto no passo 40)
    "arquivo_novo_btn": "a:has-text('Incluir Documento'), button:has-text('Incluir Documento')",
    # Input de arquivo — abre diálogo "Envio de arquivos"
    "arquivo_procurar_btn": "button:has-text('Procurar'), input[value='Procurar']",
    "arquivo_input": "input[type='file']",
    # Campo nome do documento (texto livre)
    "arquivo_nome": "input[id*='nome'], input[placeholder*='Nome'], input[id*='descricao']",
    "arquivo_salvar": "button:has-text('Salvar'), input[value='Salvar']",
    "arquivo_fechar": "button:has-text('Fechar'), a:has-text('Fechar')",

    # Status da consulta — select na tela do agendamento (lado direito)
    # Valores observados: Agendado | Autorizado | Em Análise | Retorno | Particular com desconto | Finalizado | etc.
    "status_select": "select[id*='status'], .select-status select, select:near(:text('STATUS'))",
    "status_salvar": "button:has-text('Salvar'), input[value='Salvar']",
}

DEFAULT_CBO = "225250"
SEPARATE_GUIDE_NOTE = "Falta lançar no iGUT: em Códigos e Guia, na aba da guia de {guia}, o número {numero}. O sistema ainda não faz isso sozinho."
# Segunda guia de um atendimento com códigos demais para uma só (o COMBO no GDF). A primeira ficou em Códigos e Guia.
SECOND_GUIDE_NOTE = (
    "Falta lançar no iGUT a segunda guia deste atendimento, nº {numero} ({codigos}). A primeira já está em Códigos e Guia. "
    "A equipe costuma criar um segundo horário igual, só para ela. O sistema ainda não faz isso sozinho."
)


# Linhas da lista "Arquivos e Imagens" de um atendimento, como o próprio iGUT pede (por XHR). null se caiu no login.
_PDF_ROWS = r"""async path => {
    const answer = await fetch(path, {headers: {'X-Requested-With': 'XMLHttpRequest'}});
    const html = await answer.text();
    if (!answer.ok || answer.url.includes('/usuarios/login') || html.includes('Entrar no Sistema')) return null;
    const page = new DOMParser().parseFromString(html, 'text/html');
    return [...page.querySelectorAll('tr')].map(r => r.textContent.replace(/\s+/g, ' ').trim()).filter(Boolean);
}"""

# Só fecha as janelas que o lançamento da guia abre; não grava nada.
_CLOSE_WINDOWS = """() => {
    for (const id of ['#myModalExamesNovo', '#myModalConsultaPdf', '#myModal2']) {
        const box = document.querySelector(id);
        if (!box || !(box.classList.contains('in') || box.classList.contains('show'))) continue;
        if (window.jQuery && window.jQuery.fn && window.jQuery.fn.modal) window.jQuery(box).modal('hide');
        else box.classList.remove('in', 'show');
    }
}"""


class IgutWebScraper:
    """Integração Playwright com o iGUT Web para leitura e fechamento de guias."""

    def __init__(
        self,
        *,
        base_url: str = "https://novagesta.igutclinicas.com.br",
        username: str = "",
        password: str = "",
        storage_state_path: str | None = None,
        cdp_url: str | None = None,
        headless: bool = True,
        slow_mo: int = 300,
        dry_run: bool = True,
        timeout_ms: int = 15_000,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.storage_state_path = storage_state_path
        self.cdp_url = cdp_url  # ex: "http://localhost:9222" para Chrome real
        self.headless = headless
        self.slow_mo = slow_mo
        self.dry_run = dry_run
        self.timeout_ms = timeout_ms

        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Inicializa o navegador e faz login se necessário."""
        try:
            from playwright.async_api import async_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("Playwright não instalado. Execute: pip install playwright && playwright install chromium") from exc

        self._pw = await async_playwright().__aenter__()

        # O iGUT usa Cloudflare Turnstile — browsers Playwright são bloqueados.
        # Estratégia 1: conectar via CDP a um Chrome real já aberto pelo usuário.
        # Estratégia 2: reutilizar storage_state de uma sessão manual prévia.
        cdp_url = getattr(self, "cdp_url", None)
        if cdp_url:
            logger.info("iGUT: conectando via CDP em %s", cdp_url)
            self._browser = await self._pw.chromium.connect_over_cdp(cdp_url)
            self._context = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
            pages = self._context.pages
            self._page = igut_tab(pages, self.base_url) or await self._context.new_page()
        elif self.storage_state_path and Path(self.storage_state_path).exists():
            logger.info("iGUT: reutilizando storage_state de %s", self.storage_state_path)
            ua_file = Path(self.storage_state_path).with_suffix(".ua.txt")
            saved_ua = ua_file.read_text(encoding="utf-8").strip() if ua_file.exists() else ""
            try:
                self._browser = await self._pw.chromium.launch(
                    channel="chrome", headless=self.headless, slow_mo=self.slow_mo
                )
            except Exception:
                self._browser = await self._pw.chromium.launch(
                    headless=self.headless, slow_mo=self.slow_mo
                )
            ctx_kwargs: dict[str, Any] = {
                "storage_state": self.storage_state_path,
                "viewport": {"width": 1366, "height": 900},
            }
            if saved_ua:
                ctx_kwargs["user_agent"] = saved_ua
            self._context = await self._browser.new_context(**ctx_kwargs)
            self._page = await self._context.new_page()
            await self._verify_session()
        else:
            raise RuntimeError(
                "iGUT Web requer autenticação via CDP ou storage_state.\n"
                "Execute scripts/calibrar_igut_cdp.bat para gerar a sessão salva."
            )

    async def stop(self) -> None:
        if self.cdp_url:
            # É o Chrome em que a pessoa entrou no iGUT: só solta. Fechar a janela perderia o login.
            if getattr(self, "_pw", None):
                await self._pw.stop()
            return
        if self._context:
            if self.storage_state_path:
                try:
                    await self._context.storage_state(path=self.storage_state_path)
                except Exception:
                    pass
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if hasattr(self, "_pw") and self._pw:
            await self._pw.stop()

    async def __aenter__(self) -> "IgutWebScraper":
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.stop()

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def _verify_session(self) -> None:
        """Verifica se o storage_state ainda está válido navegando para a base URL."""
        page = self._page
        await page.goto(self.base_url, wait_until="domcontentloaded", timeout=self.timeout_ms * 2)
        try:
            await page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            pass
        if "/usuarios/login" in page.url:
            raise RuntimeError(
                "Sessão iGUT expirada. Execute scripts/calibrar_igut_cdp.bat para renovar."
            )
        logger.debug("iGUT: sessão válida via storage_state.")

    # ------------------------------------------------------------------
    # Fechamento da guia (passo pós-autorização)
    # ------------------------------------------------------------------

    async def close_guide(self, **guide: Any) -> dict[str, Any]:
        """Fecha a guia no iGUT (ver `_close_guide`) e deixa a tela limpa para o próximo passo."""
        try:
            return await self._close_guide(**guide)
        finally:
            if not self.dry_run:
                await self._close_windows()

    async def _close_windows(self) -> None:
        """Fecha as janelas que o lançamento da guia abriu. Abertas, atrapalham quem usa a mesma aba depois (o pedido da próxima paciente)."""
        try:
            await self._page.evaluate(_CLOSE_WINDOWS)
        except Exception as exc:
            logger.warning("iGUT: não consegui fechar a janela do agendamento: %s", exc)

    async def _close_guide(
        self,
        *,
        appointment_id: str,
        guide_number: str,
        auth_password: str,
        validity_date: str,
        authorization_date: str,
        procedure_codes: list[str],
        appointment_type: str = "Consulta",
        pdf_local_path: str | None = None,
        doctor_name: str = "",
        appointment_date_ddmm: str = "",
        separate_guide: str = "",
        expected_patient_id: str = "",
        card_number: str = "",
    ) -> dict[str, Any]:
        """Fecha a guia no iGUT:
        1. Preenche 'Códigos e Guia'.
        2. Envia o PDF autorizado como arquivo do paciente.
        3. Altera o status da consulta para 'Autorizado'.

        `separate_guide`: guia da triagem, da coleta ou do exame de uma consulta. O status e os
        campos de 'Códigos e Guia' são os da consulta, então só o PDF é enviado; o número da
        guia separada tem de ser lançado por uma pessoa, na aba dela.

        `expected_patient_id`: de quem é a guia. Se o horário passou para outra paciente, nada é gravado.

        Retorna dict com as ações realizadas e eventuais erros.
        """
        result: dict[str, Any] = {
            "appointment_id": appointment_id,
            "codigos_guia_filled": False,
            "pdf_uploaded": False,
            "status_changed": False,
            "errors": [],
        }

        if self.dry_run:
            logger.info(
                "[DRY RUN] iGUT close_guide appt=%s guia=%s senha=%s validade=%s",
                appointment_id, guide_number, auth_password, validity_date,
            )
            result["dry_run"] = True
            return result

        page = self._page
        appt_id_str = str(appointment_id).strip()
        patient_id = await self._open_appointment(appt_id_str, result)

        if expected_patient_id and patient_id != str(expected_patient_id):
            who = "é de outra paciente" if patient_id else "não mostrou de quem é"
            result["errors"].append(f"Não lancei a guia: no iGUT, o horário {appt_id_str} {who}. Lance à mão no atendimento certo.")
            result["success"] = False
            return result

        pdf = {
            "patient_id": patient_id, "appt_id_str": appt_id_str, "guide_number": guide_number, "pdf_local_path": pdf_local_path,
            "doctor_name": doctor_name, "appointment_type": appointment_type, "appointment_date_ddmm": appointment_date_ddmm,
            "procedure_codes": procedure_codes,
        }
        if separate_guide:
            await self._send_pdf(result, **pdf)
            if separate_guide == "segunda":
                result["errors"].append(SECOND_GUIDE_NOTE.format(numero=guide_number or "sem número", codigos=", ".join(procedure_codes) or "?"))
            else:
                result["errors"].append(SEPARATE_GUIDE_NOTE.format(guia=separate_guide, numero=guide_number or "da guia"))
            result["success"] = False
            return result

        # -- 1. Altera status do agendamento para "Autorizado" ------------
        result["status_changed"] = await self._set_status(appt_id_str, "Autorizado", result["errors"])

        # -- 2. Envia o PDF como arquivo do paciente (Arquivos e Imagens) -
        await self._send_pdf(result, **pdf)

        # -- 3. Preenche "Códigos e Guia" (#myModalExamesNovo) ------------
        if guide_number or auth_password:
            try:
                # Fecha os avisos que ficaram na frente (ex.: "Informações do Paciente"), sem aceitar nada.
                await self._answer_notices()
                await asyncio.sleep(0.3)

                await page.evaluate(
                    "(id) => { if (typeof abrirCodigoeGuia === 'function') abrirCodigoeGuia(id, 'CONSULTA', ''); }",
                    int(appt_id_str) if appt_id_str.isdigit() else appt_id_str,
                )
                await page.locator("#formSelecionarExames").wait_for(state="visible", timeout=10_000)

                if guide_number:
                    await self._fill_if_present(
                        "#formSelecionarExames input[name='ConsultaGuiaOperadora']",
                        guide_number,
                    )
                if auth_password:
                    await self._fill_if_present(
                        "#formSelecionarExames input[name='Consultasenha']",
                        auth_password,
                    )
                # "8- Carteirinha", como a equipe faz: só se estiver vazia (nunca troca a que alguém digitou).
                card_filled = await self._fill_card(card_number) if card_number else False
                if authorization_date:
                    await self._type_date("#formSelecionarExames input[name='Consultadataautorizacao']", authorization_date)
                if validity_date:
                    await self._type_date("#formSelecionarExames input[name='Consultavalidadedasenha']", validity_date)

                salvar_btn = page.locator("#myModalExamesNovo button[onclick*='salvarExamesPai']").first
                if await salvar_btn.count():
                    why = ""
                    try:
                        async with page.expect_response(lambda r: f"consultas/salvarexames/{appt_id_str}" in r.url, timeout=12_000) as answer:
                            await salvar_btn.click(timeout=self.timeout_ms, force=True)
                        reply = await (await answer.value).json()
                        if isinstance(reply, dict) and reply.get("status") == "ERRO":
                            why = f" Ele respondeu: {reply.get('erro')}."
                    except PlaywrightTimeoutError:
                        # Sem avisar, a tela não salva com a carteirinha vencida ou, no Particular, sem o pagamento.
                        why = " A tela não deixou salvar. Veja a validade da carteirinha na guia."
                    # "Salvo" na tela não basta: lê de novo o que o iGUT guardou.
                    kept = await IgutRecords(page).guide(appt_id_str)
                    want = {"numero": guide_number, "senha": auth_password, "autorizada_em": authorization_date, "validade": validity_date}
                    if card_filled:
                        want["carteirinha"] = card_number
                    wrong = [k for k, v in want.items() if v and kept.get(k) != v]
                    result["codigos_guia_filled"] = not wrong
                    if wrong and kept["numero"] == guide_number:
                        names = {"senha": "a senha", "autorizada_em": "a data da autorização", "validade": "a validade da senha", "carteirinha": "a carteirinha"}
                        result["errors"].append(
                            f"Em Códigos e Guia, o iGUT guardou a guia {guide_number}, mas não "
                            + " nem ".join(names[k] for k in wrong) + ". Confira e corrija à mão."
                        )
                    elif wrong:
                        if not why and not await IgutRecords(page).codes(appt_id_str):
                            why = " O atendimento está sem código lá."
                        result["errors"].append(f"O iGUT não guardou a guia {guide_number} em Códigos e Guia.{why} Confira e lance à mão.")
                    logger.info("iGUT: Códigos e Guia (appt %s), gravado: %s.", appt_id_str, result["codigos_guia_filled"])

                fechar_btn = page.locator("#myModalExamesNovo button:has-text('Fechar')").first
                if await fechar_btn.count():
                    try:
                        await fechar_btn.click(timeout=3_000, force=True)
                    except Exception:
                        pass
            except Exception as exc:
                msg = f"Erro ao preencher Códigos e Guia: {exc}"
                logger.warning(msg)
                result["errors"].append(msg)

        result["success"] = not result["errors"]
        return result

    # Os nomes do status no iGUT, sem acento.
    _STATUS = {"Autorizado": ["autorizado", "autorizada"], "Em Análise": ["em analise"]}

    async def _open_appointment(self, appt_id_str: str, result: dict[str, Any]) -> str:
        """Abre o agendamento na tela do iGUT e devolve o número da paciente ("" se não mostrou)."""
        page = self._page
        # A aplicação iGUT é uma SPA carregada na raiz (/) onde moram os modais oficiais
        # (#myModal2 / #formPacienteAgendado, #myModalExamesNovo e #myModalConsultaPdf).
        if not page.url.startswith(self.base_url) or "/usuarios/login" in page.url:
            await page.goto(self.base_url, wait_until="domcontentloaded", timeout=self.timeout_ms * 2)
            await self._wait_idle()

        if "/usuarios/login" in page.url:
            raise RuntimeError(
                "Sessão iGUT expirada. Execute scripts/renovar_sessao_igut.bat para renovar."
            )

        patient_id = ""

        # -- 0. Abre o agendamento oficial na SPA (consultasAgendadas) ----
        try:
            # Limpa o que ficou na tela: se o mesmo atendimento já foi aberto, os dados velhos passariam por novos.
            await page.evaluate(
                """(id) => {
                    for (const sel of ['#consultaIdPacienteAgendado', '#idPacienteAgendado']) { const e = document.querySelector(sel); if (e) e.value = ''; }
                    const status = document.querySelector('#consultaestadoavulsoPacienteAgendado');
                    if (status) status.innerHTML = '';
                    if (typeof consultasAgendadas === 'function') consultasAgendadas(id);
                }""",
                int(appt_id_str) if appt_id_str.isdigit() else appt_id_str,
            )
            # Aguarda o formulário #formPacienteAgendado carregar os dados reais do agendamento
            for _ in range(30):
                loaded = await page.evaluate(
                    """(expectedId) => {
                        const cid = (document.querySelector('#consultaIdPacienteAgendado')?.value || '').trim();
                        const pid = (document.querySelector('#idPacienteAgendado')?.value || '').trim();
                        const sel = document.querySelector('#consultaestadoavulsoPacienteAgendado');
                        const opts = sel ? sel.options.length : 0;
                        return {cid, pid, opts, ok: cid === String(expectedId) && pid !== '' && opts > 1};
                    }""",
                    appt_id_str,
                )
                if loaded.get("ok"):
                    patient_id = str(loaded["pid"])
                    break
                await asyncio.sleep(0.35)
        except Exception as exc:
            msg = f"Erro ao abrir agendamento {appt_id_str} no iGUT: {exc}"
            logger.warning(msg)
            result["errors"].append(msg)

        # Fallback para descobrir paciente_id via /consultas/edit/{id} caso o modal não tenha carregado
        if not patient_id:
            try:
                html_edit = await page.evaluate(
                    "async (id) => { const r = await fetch('/consultas/edit/' + id); return await r.text(); }",
                    appt_id_str,
                )
                m_pid = re.search(r"Prontu[aá]rio:\s*(\d+)", html_edit or "")
                if m_pid:
                    patient_id = m_pid.group(1)
            except Exception:
                pass
        return patient_id

    async def _set_status(self, appt_id_str: str, wanted: str, errors: list[str]) -> bool:
        """Muda o status do agendamento aberto e confere que o iGUT guardou."""
        page = self._page
        try:
            status_set = await page.evaluate(
                """names => {
                    const sel = document.querySelector('#consultaestadoavulsoPacienteAgendado');
                    if (!sel) return {ok: false, reason: 'select_not_found'};
                    let targetVal = '';
                    for (const opt of sel.options) {
                        const t = (opt.text || '').trim().toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '');
                        if (names.includes(t)) {
                            targetVal = opt.value;
                            break;
                        }
                    }
                    if (!targetVal) return {ok: false, reason: 'option_not_found', opts: [...sel.options].map(o => o.value + ':' + o.text.trim()).slice(0, 15)};
                    if (sel.value === targetVal) return {ok: true, already: true, val: targetVal};
                    sel.value = targetVal;
                    sel.dispatchEvent(new Event('change', {bubbles: true}));
                    if (window.jQuery) {
                        window.jQuery(sel).val(targetVal).trigger('change');
                    }
                    return {ok: true, val: targetVal};
                }""", self._STATUS[wanted]
            )
            if status_set.get("already"):
                return True  # já estava assim: não grava de novo
            elif status_set.get("ok"):
                try:
                    async with page.expect_response(
                        lambda r: f"consultas/editagendada/{appt_id_str}" in r.url and r.status == 200,
                        timeout=12_000,
                    ):
                        await page.evaluate("() => salvarPacienteAgendado('fechar')")
                    # Com outros horários da paciente no mesmo dia, o iGUT pergunta se replica o status.
                    # A guia é só deste atendimento: nunca replica.
                    for _ in range(10):
                        if await self._answer_notices():
                            break
                        await asyncio.sleep(0.3)
                    # O servidor pode recusar por falta de um campo obrigatório e a tela dizer "Salvo": lê de novo.
                    kept_status = await page.evaluate(
                        "async id => String(((await (await fetch('/consultas/agendada/' + id)).json()).Consulta || {}).consultaestadoavulso_id ?? '')",
                        appt_id_str,
                    )
                    if kept_status != str(status_set.get("val")):
                        raise RuntimeError("o iGUT não guardou. Pode faltar um campo obrigatório no agendamento; mude à mão")
                    logger.info("iGUT: status alterado para %s (val=%s, appt %s).", wanted, status_set.get("val"), appt_id_str)
                    return True
                except Exception as exc:
                    msg = f"Erro ao salvar status {wanted} (editagendada): {exc}"
                    logger.warning(msg)
                    errors.append(msg)
            else:
                msg = f"Select de status do agendamento não pronto: {status_set}"
                logger.warning(msg)
                errors.append(msg)
        except Exception as exc:
            msg = f"Erro ao alterar status da consulta: {exc}"
            logger.warning(msg)
            errors.append(msg)
        return False

    async def attach_print(
        self, *, appointment_id: str, image_path: str, guide_number: str, em_analise: bool, expected_patient_id: str = "",
        doctor_name: str = "", appointment_type: str = "Consulta", appointment_date_ddmm: str = "", procedure_codes: list[str] | None = None,
        separate_guide: str = "", print_there: bool = False,
    ) -> dict[str, Any]:
        """Guia em análise ou autorizada em parte: guarda o print do convênio em "Arquivos e Imagens". Em análise, muda o status para "Em Análise".

        O nome não começa com "AUT": esse começo quer dizer guia autorizada. A guia da triagem, da coleta e a segunda não mudam o status da consulta.
        """
        result: dict[str, Any] = {"appointment_id": appointment_id, "print_uploaded": print_there, "status_changed": False, "errors": []}
        if self.dry_run:
            return {**result, "dry_run": True}
        appt_id_str = str(appointment_id).strip()
        try:
            patient_id = await self._open_appointment(appt_id_str, result)
            if not patient_id or (expected_patient_id and patient_id != str(expected_patient_id)):
                who = "é de outra paciente" if patient_id else "não mostrou de quem é"
                result["errors"].append(f"Não guardei o print da guia: no iGUT, o horário {appt_id_str} {who}.")
                return {**result, "success": False}
            if em_analise and not separate_guide:
                result["status_changed"] = await self._set_status(appt_id_str, "Em Análise", result["errors"])
            if not print_there:
                await self._send_print(result, patient_id, appt_id_str, Path(image_path), _build_doc_name(
                    doctor_name=doctor_name, appointment_type=appointment_type, appointment_date_ddmm=appointment_date_ddmm, procedure_codes=procedure_codes,
                ).replace("AUT ", "EM ANALISE - " if em_analise else "PARCIAL - ", 1), guide_number)
        finally:
            await self._close_windows()
        return {**result, "success": not result["errors"]}

    async def _send_print(self, result: dict[str, Any], patient_id: str, appt_id_str: str, image: Path, name: str, guide_number: str) -> None:
        if not str(image) or not image.is_file():
            result["errors"].append("O print da tela do convênio não foi feito. Tire e guarde nos arquivos da paciente.")
            return
        try:
            answer = await self._context.request.post(
                f"{self.base_url}/unidades/salvarprontuariospdf/{patient_id}",
                multipart={
                    "file": {"name": image.name, "mimeType": "image/png", "buffer": image.read_bytes()},
                    "prontuariopdfNome": name, "prontuariopdfValidade": datetime.now().strftime("%Y-%m-%d"), "prontuariopdfTipo": "DOCUMENTOS",
                    "prontuariopdfConsultaid": appt_id_str,
                    # Sem "Guia N": é por esse texto que o sistema acha o PDF da guia já autorizada.
                    "prontuariopdfObs": f"Print do convênio, pedido {guide_number or 'sem número'}",
                },
                timeout=30_000,
            )
            said = (await answer.text()).strip()
            result["print_uploaded"] = bool(answer.ok and said == "1")
            if not result["print_uploaded"]:
                result["errors"].append(f"O iGUT não guardou o print da guia (resposta {answer.status}). Guarde à mão nos arquivos da paciente.")
        except Exception as exc:
            logger.warning("iGUT: o print não foi enviado: %s", exc)
            result["errors"].append("Não consegui guardar o print da guia no iGUT. Guarde à mão nos arquivos da paciente.")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    _NOTICES = r"""() => {
        const out = [];
        for (const box of document.querySelectorAll('.jconfirm.jconfirm-open')) {
            const text = (box.innerText || '').replace(/\s+/g, ' ').trim();
            const buttons = [...box.querySelectorAll('.jconfirm-buttons button')];
            const no = buttons.find(b => /^\s*(cancelar?|n[aã]o|fechar)\s*$/i.test(b.innerText));
            const close = box.querySelector('.jconfirm-closeIcon');
            if (/replicar o status/i.test(text)) { if (no) { no.click(); out.push('replicar: cancelado'); } else out.push('replicar: sem botao de cancelar'); }
            else if (no) { no.click(); out.push('fechado'); }
            else if (close && close.offsetParent) { close.click(); out.push('fechado'); }
            else if (buttons.length === 1) { buttons[0].click(); out.push('ciente'); }  // aviso só informativo
            else out.push('desconhecido: ' + text.slice(0, 120));
        }
        return out;
    }"""

    async def _answer_notices(self) -> bool:
        """Responde aos avisos do iGUT sem aceitar nada: não replica status nem confirma o que não conhece."""
        answered = await self._page.evaluate(self._NOTICES)
        odd = [a for a in answered if a.startswith(("desconhecido", "replicar: sem"))]
        if odd:
            raise RuntimeError(f"Aviso do iGUT que o programa não sabe responder: {odd[0]}")
        return bool(answered)

    async def _guide_pdf_in_appointment(self, appt_id_str: str, guide_number: str) -> bool | None:
        """O atendimento já tem o PDF desta guia em "Arquivos e Imagens"? None quando o iGUT não mostrou a lista.

        Procura pela observação que o próprio sistema escreve ("Guia N autorizada automaticamente").
        """
        if not guide_number:
            return None
        try:
            rows = await self._page.evaluate(_PDF_ROWS, f"/consultas/dadosconsulta/{appt_id_str}/PRONTUARIOPDF")
        except Exception as exc:
            logger.warning("iGUT: não consegui ler os arquivos do atendimento %s: %s", appt_id_str, exc)
            return None
        if not isinstance(rows, list):
            return None
        wanted = re.compile(rf"\bGUIA {re.escape(str(guide_number).strip())}\b", re.I)
        return any(wanted.search(str(row)) for row in rows)

    async def _send_pdf(
        self, result: dict[str, Any], *, patient_id: str, appt_id_str: str, guide_number: str, pdf_local_path: str | None,
        doctor_name: str, appointment_type: str, appointment_date_ddmm: str, procedure_codes: list[str] | None = None,
    ) -> None:
        """Envia o PDF autorizado para "Arquivos e Imagens" da paciente e confere que ele apareceu no atendimento.

        Se o PDF desta guia já está lá (outra tentativa), não envia de novo.
        """
        if pdf_local_path and Path(pdf_local_path).exists():
            if await self._guide_pdf_in_appointment(appt_id_str, guide_number):
                result["pdf_uploaded"] = result["pdf_conferido"] = True
                logger.info("iGUT: o PDF da guia %s já estava no atendimento %s; não enviei de novo.", guide_number, appt_id_str)
                return
            if not patient_id:
                msg = f"paciente_id não encontrado para enviar PDF (appt {appt_id_str})."
                logger.warning(msg)
                result["errors"].append(msg)
            else:
                try:
                    doc_name = _build_doc_name(
                        doctor_name=doctor_name,
                        appointment_type=appointment_type,
                        appointment_date_ddmm=appointment_date_ddmm,
                        procedure_codes=procedure_codes,
                    )
                    pdf_path_obj = Path(pdf_local_path)
                    pdf_bytes = pdf_path_obj.read_bytes()
                    upload_url = f"{self.base_url}/unidades/salvarprontuariospdf/{patient_id}"
                    resp = await self._context.request.post(
                        upload_url,
                        multipart={
                            "file": {
                                "name": pdf_path_obj.name,
                                "mimeType": "application/pdf",
                                "buffer": pdf_bytes,
                            },
                            "prontuariopdfNome": doc_name,
                            "prontuariopdfValidade": datetime.now().strftime("%Y-%m-%d"),
                            "prontuariopdfTipo": "DOCUMENTOS",
                            "prontuariopdfConsultaid": appt_id_str,
                            "prontuariopdfObs": f"Guia {guide_number} autorizada automaticamente",
                        },
                        timeout=30_000,
                    )
                    body_text = (await resp.text()).strip()
                    if resp.ok and body_text == "1":
                        result["pdf_uploaded"] = True
                        logger.info(
                            "iGUT: PDF '%s' enviado para paciente %s (appt %s).",
                            doc_name,
                            patient_id,
                            appt_id_str,
                        )
                        # O "1" é só a resposta do envio: confere que o arquivo aparece no atendimento.
                        seen = await self._guide_pdf_in_appointment(appt_id_str, guide_number)
                        result["pdf_conferido"] = seen
                        if seen is False:
                            result["errors"].append(
                                f"O iGUT disse que guardou o PDF da guia {guide_number}, mas ele não aparece em "
                                f"'Arquivos e Imagens' do atendimento {appt_id_str}. Confira antes de enviar de novo."
                            )
                        elif seen is None:
                            logger.warning("iGUT: não consegui conferir o PDF da guia %s no atendimento %s.", guide_number, appt_id_str)
                    else:
                        msg = f"Upload PDF iGUT retornou status={resp.status} body={body_text[:120]!r}"
                        logger.warning(msg)
                        result["errors"].append(msg)
                except Exception as exc:
                    msg = f"Erro ao enviar PDF: {exc}"
                    logger.warning(msg)
                    result["errors"].append(msg)

    async def _wait_idle(self) -> None:
        try:
            await self._page.wait_for_load_state("networkidle", timeout=6_000)
        except Exception:
            try:
                await self._page.wait_for_load_state("load", timeout=4_000)
            except Exception:
                pass

    async def _fill_if_present(self, selector: str, value: str) -> bool:
        el = self._page.locator(selector).first
        if await el.count():
            await el.fill(value, timeout=self.timeout_ms)
            return True
        return False

    async def _fill_card(self, card_number: str) -> bool:
        """Escreve a carteirinha no campo "8- Carteirinha" da guia, se ele estiver vazio. True se escreveu."""
        marked = await self._page.evaluate(
            """() => {
                const form = document.querySelector('#formSelecionarExames');
                if (!form) return false;
                // O campo que vem logo depois do rótulo "8- Carteirinha" (ou um campo com "carteir" no nome).
                const rotulo = [...form.querySelectorAll('label')].find(l => /carteirinha/i.test(l.textContent) && !/valid/i.test(l.textContent));
                const card = (rotulo && [...form.querySelectorAll('input')].find(i => rotulo.compareDocumentPosition(i) & Node.DOCUMENT_POSITION_FOLLOWING))
                    || [...form.querySelectorAll('input')].find(e => /carteir/i.test(e.name || ''));
                if (!card || card.value.trim()) return false;
                card.setAttribute('data-aegis-carteirinha', '1');
                return true;
            }"""
        )
        if not marked:
            return False
        await self._page.locator("[data-aegis-carteirinha]").first.fill(card_number, timeout=self.timeout_ms)
        return True

    async def _type_date(self, selector: str, value: str) -> None:
        """Data com máscara: o iGUT ignora o preenchimento direto; só aceita apagar e digitar, como uma pessoa."""
        field = self._page.locator(selector).first
        if not await field.count():
            return
        await field.click(timeout=self.timeout_ms)
        await self._page.keyboard.press("End")
        for _ in range(len(await field.input_value()) + 2):
            await self._page.keyboard.press("Backspace")
        await self._page.keyboard.type(re.sub(r"\D", "", value), delay=40)
        await self._page.keyboard.press("Escape")  # fecha o calendário
        if await field.input_value() != value:  # campo sem máscara
            await field.fill(value, timeout=self.timeout_ms)

    async def _click_if_present(self, selector: str) -> bool:
        el = self._page.locator(selector).first
        if await el.count():
            await el.click(timeout=self.timeout_ms)
            return True
        return False


# ---------------------------------------------------------------------------
# Utilitários de nomenclatura de arquivos
# ---------------------------------------------------------------------------

def _build_doc_name(
    *,
    doctor_name: str,
    appointment_type: str,
    appointment_date_ddmm: str,
    procedure_codes: list[str] | None = None,
) -> str:
    """Monta o nome do documento no padrão observado no vídeo.

    Exemplos:
        "AUT CONSULTA - DRA MARCOS (10/11)"
        "AUT EXAME - DR MARCOS (10/11)"
    """
    appt_norm = re.sub(r"\s+", " ", (appointment_type or "CONSULTA").upper().strip())
    codes = {re.sub(r"\D", "", str(c)) for c in procedure_codes or []}
    # "Procedimento - Ambulatório" não diz o que é; o código diz.
    if codes == {"41301099"}:
        appt_norm = "COLETA"
    elif codes == {"41401514"}:
        appt_norm = "TRIAGEM"
    if any(k in appt_norm for k in ("EXAME", "ECOGRAFIA", "ULTRASSOM", "MORFOLOG", "DOPPLER", "TOMOGRAFIA")):
        prefix = "AUT EXAME"
    elif any(k in appt_norm for k in ("TRIAGEM",)):
        prefix = "AUT TRIAGEM"
    elif any(k in appt_norm for k in ("COLETA", "PREVENTIVO")):
        prefix = "AUT COLETA"
    else:
        prefix = "AUT CONSULTA"

    # Pega o último sobrenome do médico para manter curto
    name_parts = re.sub(r"\s+", " ", (doctor_name or "").upper().strip()).split()
    short_name = name_parts[-1] if name_parts else "MEDICO"

    date_part = appointment_date_ddmm or datetime.now().strftime("%d/%m")
    return f"{prefix} - DRA {short_name} ({date_part})"
