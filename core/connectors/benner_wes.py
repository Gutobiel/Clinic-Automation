"""Conector determinístico para o Benner WES (Saúde Caixa) via Portal AMHP.

Este conector automatiza o fluxo já mapeado e validado ao vivo para o convênio
SAÚDE CAIXA:

1. Login no Portal do Associado AMHP (``PORTAL_AMHP_USER/PASS``).
2. Faturamento > Convênios > SAÚDE CAIXA > AUTORIZAÇÕES > "Entrar no portal".
3. No Benner WES: SP-SADT > Solicitação.
4. Preenche beneficiário (carteirinha), CBO, tipo de atendimento, CID.
5. Salva o cabeçalho, insere um ou mais eventos TUSS e clica em Validar.
6. Lê autorização, nº da guia, senha, validade, valor e situação.
7. Baixa o PDF da guia ("Imprimir" -> ``report.pdf``).

O módulo também expõe operações auxiliares para reimpressão e cancelamento de
guias já existentes.

O fluxo usa janelas popup (``PagePopup.aspx``) e links ``lkp_ok(this)``. Os
popups fecham sozinhos ao selecionar um resultado, por isso os cliques são
tolerantes a "target closed".

Nada é gravado no portal quando ``dry_run=True`` (padrão). Para emitir de
verdade, instancie com ``dry_run=False``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import unicodedata
import urllib.parse
from datetime import date, datetime, timedelta
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.domain.guide_decision import ANALISE, AUTORIZADA, CANCELADA, COMECADA, DOCUMENTOS, ESPERAR, NEGADA, PARCIAL, PESSOA, USAR, Decisao, Guia

logger = logging.getLogger(__name__)

BENNER_BASE = "https://credenciadosaude.caixa.gov.br/"
DEFAULT_AMHP_URL = "https://portal.amhp.com.br/"
DEFAULT_SAUDE_CAIXA_URL = "https://portal.amhp.com.br/faturamento/convenios/25163"
DEFAULT_CID = ""  # CID é opcional em consultas no Saúde Caixa (regra TISS/ANS)
DEFAULT_CBO = "225250"
MAX_LIST_PAGES = 15  # páginas de 40 guias da mesma paciente; mais que isso, uma pessoa confere
# Guia da mesma paciente pedida há menos de 10 dias: pode ser deste atendimento, pedida pela equipe e ainda fora do iGUT
# (caso real: 28/12/2026, 3 guias da equipe no mesmo dia). Para e chama uma pessoa, como na consulta do GDF.
GUIA_RECENTE_DIAS = 10
GUIAS_ANTES_DIAS = 120  # com a conferência do iGUT (de que atendimento é cada guia): a guia do Saúde Caixa vale 120 dias
CONSULTAS = "101010"  # 1.01.01.xxx: consulta em consultório, em outro horário, etc. Para guia repetida, todas contam como consulta


class BennerWesError(RuntimeError):
    """Erro genérico no fluxo do Benner WES."""


class BennerNeedsPersonError(BennerWesError):
    """Algo não bate (guia que já existe, arquivo grande demais, opção que não existe): para sem enviar."""


PATIENT_NOT_FOUND = ("Paciente não encontrada no portal do Saúde Caixa. Confira nome e carteirinha. "
                     "Procurei pela carteirinha e depois pelo nome sem acento. Nada foi pedido.")


class BennerLookupError(BennerWesError):
    """Um popup de pesquisa não retornou o resultado esperado."""


class BennerPortalInstabilityError(BennerWesError):
    """Portal do convênio/WAF retornou erro de instabilidade (400/502/503/504/Azion)."""


# O portal mostra o nome sem acento, e o iGUT com acento: na página, a comparação é a mesma de `_norm`.
_JS_NORM = "const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toUpperCase().replace(/\\s+/g, ' ').trim(); name = norm(name);"


_OPCAO = 'a[onclick*="lkp_ok"]'  # as linhas que dá para escolher na janela de pesquisa; "Cancelar" e os títulos ficam de fora
_FECHAR_MS = 15_000  # com o portal lento, fechar antes disso perdia a escolha


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.upper().strip().split())


# ---------------------------------------------------------------------------
# Parsing puro (testável sem navegador)
# ---------------------------------------------------------------------------

_RE_AUTH = re.compile(r"Autoriza\S*\s+(\d{6,})", re.IGNORECASE)
_RE_GUIDE = re.compile(r"Guia\s+Solicita\S*\s+(\d{6,})", re.IGNORECASE)
_RE_PASSWORD = re.compile(r"Senha\s+da\s+Solicita\S*\s+(\d{4,})", re.IGNORECASE)
_RE_VALIDITY = re.compile(r"Data\s+de\s+validade\s+(\d{2}/\d{2}/\d{4})", re.IGNORECASE)
_RE_VALUE = re.compile(r"Valor\s+total\s+([\d.,]+)", re.IGNORECASE)
_RE_SITUATION = re.compile(
    r"Situa\S*\s+(Fechada|Aberta|Cancelada|Finalizada|Em\s+an\S*lise)",
    re.IGNORECASE,
)


# Aba Resumo. Exame que passa pela auditoria fica "Aberta" na tela principal, mesmo depois de autorizado: a resposta está só aqui.
_RE_RESUMO = re.compile(r"Situa\S*\s+da\s+Autoriza\S*\s+(Aguardando\s+\S+|Autorizada|Negada|Cancelada|Em\s+an\S*lise)", re.IGNORECASE)


def _documents_asked(text: str) -> str:
    """O recado do convênio na aba Resumo: quando pediu, quais documentos e o prazo."""
    flat = " ".join(text.split())
    notes = list(re.finditer(r"Aguardando documenta\S* do prestador Data (\d{2})/(\d{2})/(\d{4}) (\d{2}:\d{2})", flat, re.I))
    if not notes:
        return "O Saúde Caixa pediu documentos para esta guia."
    last = max(notes, key=lambda n: (n[3], n[2], n[1], n[4]))
    rest = flat[last.end():]
    needed = re.search(r"DOCUMENTOS NECESS\S*RIOS:\s*-?\s*(.{5,300}?)\s*(?:FUNDAMENTA|Prazo:|$)", rest, re.I)
    term = re.search(r"Prazo:\s*([^.]{3,80})", rest, re.I)
    return (f"O Saúde Caixa pediu documentos para esta guia em {last[1]}/{last[2]}/{last[3]} às {last[4]}"
            + (f" (prazo: {term[1].strip()})" if term else "") + (f": {needed[1].strip().rstrip('.')}." if needed else "."))


def _event_lines(text: str) -> list[tuple[str, str]]:
    """(exame, situação) de cada linha de "Eventos Solicitados"."""
    titles = {"AUTORIZADO": "Autorizado", "NEGADO": "Negado", "EM ANALISE": "Em análise", "CANCELADO": "Cancelado"}
    lines, found = [" ".join(line.split()) for line in text.splitlines() if line.strip()], []
    for n, line in enumerate(lines):
        end = re.search(r"(?:^|\s)(autorizado|negado|em an[áa]lise|cancelado)$", line, re.I)
        if end and "conclu" not in line.lower():
            name = line[:end.start()].strip() or next((x for x in reversed(lines[:n]) if re.search(r"[A-Za-z]{4}", x)), "")
            found.append((re.sub(r"\s+\d+(?:,\d+)?$", "", name).strip(), titles[_norm(end[1])]))
    return found


def parse_authorization_result(body: str) -> dict[str, Any]:
    """Extrai os dados da guia a partir do texto da página do Benner.

    Aceita tanto a tela logo após "Validar" quanto a tela de detalhe da guia.
    """
    text = body or ""
    events_idx = text.lower().find("eventos solicitados")
    before_events = text[:events_idx] if events_idx >= 0 else text
    after_events = text[events_idx:] if events_idx >= 0 else ""

    auth = _RE_AUTH.search(before_events) or _RE_AUTH.search(text)
    guide = _RE_GUIDE.search(before_events) or _RE_GUIDE.search(text)
    password = _RE_PASSWORD.search(before_events) or _RE_PASSWORD.search(text)
    validity = _RE_VALIDITY.search(before_events) or _RE_VALIDITY.search(text)
    value = _RE_VALUE.search(before_events) or _RE_VALUE.search(text)
    situation = _RE_SITUATION.search(before_events)

    event_situation = ""
    events_norm = _norm(after_events)
    events = _event_lines(after_events)
    said = {s for _, s in events}
    partial = "Autorizado" in said and "Negado" in said
    if partial:
        event_situation = "Autorizado em parte"
    elif "Autorizado" in said and "Em análise" in said:  # falta a resposta de um dos exames: ainda não está autorizada
        event_situation = "Em análise"
    elif "AUTORIZADO" in events_norm:
        event_situation = "Autorizado"
    elif "EM ANALISE" in events_norm:
        event_situation = "Em análise"
    elif "NEGADO" in events_norm:
        event_situation = "Negado"
    elif "CANCELADO" in events_norm:
        event_situation = "Cancelado"

    upper = _norm(text)
    guide_norm = _norm(situation.group(1) if situation else "")
    if partial:
        status = "NEEDS_PERSON"
    elif event_situation == "Em análise" and "Autorizado" in said:
        status = "IN_ANALYSIS"
    elif "OPERACAO CONCLUIDA: AUTORIZADA" in upper or "AUTORIZADA." in upper:
        status = "AUTHORIZED"
    elif "OPERACAO CONCLUIDA: NEGADA" in upper or "NEGAD" in upper:
        status = "DENIED"
    elif event_situation == "Autorizado":
        status = "AUTHORIZED"
    elif event_situation == "Em análise":
        status = "IN_ANALYSIS"
    elif event_situation in ("Negado", "Cancelado"):
        status = "DENIED"
    elif guide_norm in ("CANCELADA",):
        status = "CANCELLED"
    elif guide_norm in ("FECHADA", "FINALIZADA", "AUTORIZADA") and auth:
        # Tela de detalhe da guia: "Fechada" = autorização concluída.
        status = "AUTHORIZED"
    else:
        status = "IN_ANALYSIS"

    resumo = _RE_RESUMO.search(text)
    header = _norm(resumo[1]) if resumo else ""
    awaiting = header.startswith("AGUARDANDO DOC")
    if awaiting:  # caso real: os eventos gerados dizem "Negado", mas o convênio só está esperando a clínica
        event_situation, status, partial = "Aguardando documentação", "NEEDS_PERSON", False
    elif header.startswith(("AGUARDANDO", "EM AN")):
        event_situation, status, partial = "Em análise", "IN_ANALYSIS", False

    denial_reason = f"{_documents_asked(text)} A equipe envia no portal, em SP/SADT Aguardando Documentação; o sistema não pede outra guia." if awaiting else ""
    if partial:
        denial_reason = "O Saúde Caixa autorizou só uma parte da guia. " + " ".join(
            f"{title}: {', '.join(n for n, s in events if s == title) or 'veja no portal'}." for title in ("Autorizado", "Negado"))
    if status == "IN_ANALYSIS" and "Verifique a situa" in text:
        denial_reason = (
            "Portal não autorizou na hora: verifique a situação do(s) evento(s). "
            "Pode ser análise assíncrona ou duplicidade de guia/evento."
        )

    return {
        "authorization": auth.group(1) if auth else "",
        "guide_number": guide.group(1) if guide else (auth.group(1) if auth else ""),
        "auth_password": password.group(1) if password else "",
        "validity_date": validity.group(1) if validity else "",
        "value": value.group(1) if value else "",
        "guide_situation": situation.group(1) if situation else "",
        "event_situation": event_situation,
        "partial": partial,
        "awaiting_documents": awaiting,
        "status": status,
        "denial_reason": denial_reason,
    }


def benner_situation(parsed: dict[str, Any]) -> str:
    """A situação da guia aberta no portal, nas palavras da regra de decisão."""
    event, guide = _norm(parsed.get("event_situation")), _norm(parsed.get("guide_situation"))
    if "CANCELAD" in event or "CANCELAD" in guide or parsed.get("status") == "CANCELLED":
        return CANCELADA
    if parsed.get("awaiting_documents"):
        return DOCUMENTOS
    if parsed.get("partial"):
        return PARCIAL
    if parsed.get("status") == "AUTHORIZED":
        return AUTORIZADA
    if parsed.get("status") == "DENIED":
        return NEGADA
    return ANALISE if event or guide != "ABERTA" else COMECADA


def format_appointment(date_iso: str, time_hhmm: str) -> tuple[str, str]:
    """Converte ``YYYY-MM-DD`` + ``HH:MM`` para ``DD/MM/YYYY`` + ``HH:MM``."""
    date_out = date_iso
    try:
        date_out = datetime.strptime(date_iso[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except (ValueError, TypeError):
        pass
    time_out = (time_hhmm or "00:00")[:5]
    return date_out, time_out


# ---------------------------------------------------------------------------
# Conector
# ---------------------------------------------------------------------------


class BennerWesConnector:
    """Automação do Benner WES / Saúde Caixa através do Portal AMHP."""

    card_confirmed = ""  # a carteirinha com que o portal achou esta paciente (vazia se ele a achou pelo CPF ou pelo nome)

    def __init__(
        self,
        *,
        amhp_url: str | None = None,
        saude_caixa_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        headless: bool = True,
        slow_mo: int = 0,
        timeout_ms: int = 30_000,
        popup_timeout_ms: int = 10_000,
        downloads_dir: str | Path = "downloads",
        screenshots_dir: str | Path = "screenshots",
        default_cid: str = DEFAULT_CID,
        dry_run: bool = True,
        record_video_dir: str | None = None,
        in_analysis_wait_seconds: int = 300,
        in_analysis_poll_interval_seconds: int = 20,
    ) -> None:
        self.amhp_url = (amhp_url or os.getenv("PORTAL_AMHP_URL") or DEFAULT_AMHP_URL).rstrip("/") + "/"
        self.saude_caixa_url = (
            saude_caixa_url
            or os.getenv("AMHP_SAUDE_CAIXA_URL")
            or DEFAULT_SAUDE_CAIXA_URL
        )
        self.username = username if username is not None else os.getenv("PORTAL_AMHP_USER", "")
        self.password = password if password is not None else os.getenv("PORTAL_AMHP_PASS", "")
        self.headless = headless
        self.slow_mo = slow_mo
        self.timeout_ms = timeout_ms
        self.popup_timeout_ms = popup_timeout_ms
        self.downloads_dir = Path(downloads_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.default_cid = default_cid or DEFAULT_CID
        self.on_number: Callable[[str], None] | None = None  # chamado assim que o número da guia aparece
        self.dry_run = dry_run
        self.record_video_dir = record_video_dir
        self.in_analysis_wait_seconds = max(0, int(in_analysis_wait_seconds))
        self.in_analysis_poll_interval_seconds = max(1, int(in_analysis_poll_interval_seconds))

        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._amhp: Any = None
        self._benner: Any = None
        self._print_page: Any = None
        self._lidas: dict[str, Any] | None = None  # só na conferência sem gravar: o que já foi lido no portal

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        try:
            from playwright.async_api import async_playwright  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - dependência externa
            raise RuntimeError(
                "Playwright não instalado. Execute: pip install playwright && playwright install chromium"
            ) from exc

        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self.headless,
            slow_mo=self.slow_mo,
            # Evita que o Chromium "congele" timers da aba de impressão em
            # segundo plano: formwaitreport.aspx depende de polling em JS.
            args=[
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
            ],
        )
        context_kwargs: dict[str, Any] = {
            "viewport": {"width": 1440, "height": 1000},
            "accept_downloads": True,
        }
        if self.record_video_dir:
            Path(self.record_video_dir).mkdir(parents=True, exist_ok=True)
            context_kwargs["record_video_dir"] = self.record_video_dir
        self._context = await self._browser.new_context(**context_kwargs)
        self._amhp = await self._context.new_page()
        await self._login_amhp()
        await self._enter_benner()

    async def stop(self) -> None:
        for page in (self._print_page, self._benner, self._amhp):
            try:
                if page is not None and not page.is_closed():
                    await page.close()
            except Exception:
                pass
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass

    async def __aenter__(self) -> "BennerWesConnector":
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.stop()

    # ------------------------------------------------------------------
    # Login / entrada no Benner
    # ------------------------------------------------------------------

    async def _login_amhp(self) -> None:
        page = self._amhp
        await page.goto(self.amhp_url, wait_until="domcontentloaded", timeout=self.timeout_ms * 2)
        await page.wait_for_timeout(1200)

        # Se a sessão já estiver ativa, o formulário pode não existir.
        user_input = page.locator("#usuario").first
        if await user_input.count():
            if not self.username or not self.password:
                raise BennerWesError("PORTAL_AMHP_USER/PASS não configurados no .env.")
            await user_input.fill(self.username)
            await page.locator("#senha").first.fill(self.password)
            await page.locator("button[type=submit]").first.click()
            await page.wait_for_timeout(3000)

        # Fecha o tour guiado, se aparecer.
        try:
            close_btn = page.locator(".driver-popover-close-btn").first
            if await close_btn.is_visible(timeout=800):
                await close_btn.click()
        except Exception:
            pass

    async def _enter_benner(self) -> None:
        """Abre o cartão AUTORIZAÇÕES e entra no portal Benner (nova aba)."""
        page = self._amhp
        await page.goto(self.saude_caixa_url, wait_until="domcontentloaded", timeout=self.timeout_ms * 2)
        await page.wait_for_timeout(1500)

        await page.locator("button", has_text="AUTORIZA").first.click()
        await page.wait_for_timeout(1500)
        await page.locator("button[aria-expanded]", has_text="AUTORIZA").first.click()
        await page.wait_for_timeout(800)

        try:
            async with self._context.expect_page(timeout=self.popup_timeout_ms) as new_page_info:
                await page.locator("button", has_text="Entrar no portal").first.click()
            benner = await new_page_info.value
        except Exception as exc:
            # Fallback: alguns fluxos abrem na mesma aba.
            if "credenciadosaude" in page.url:
                benner = page
            else:
                raise BennerWesError(
                    "Não foi possível abrir o Benner WES a partir do Portal AMHP."
                ) from exc

        try:
            await benner.wait_for_load_state("domcontentloaded", timeout=20_000)
        except Exception:
            pass
        await benner.wait_for_timeout(2000)
        benner.on(
            "dialog",
            lambda dialog: asyncio.ensure_future(self._handle_dialog(dialog)),
        )
        if "credenciadosaude" not in benner.url:
            raise BennerWesError(f"Aba inesperada ao entrar no Benner: {benner.url}")
        self._benner = benner
        await self._install_formpost_sanitizer(benner)
        logger.info("Benner WES aberto: %s", benner.url[:120])

    @staticmethod
    async def _install_formpost_sanitizer(page: Any) -> None:
        """Higieniza rótulos de lookup no DOM antes do submit do formulário.

        O WAF da Caixa (Edge FRC) rejeita com HTTP 400 Bad Request descrições do
        próprio catálogo TUSS/CID que contenham parênteses/acentos (ex.: 'Consulta
        em consultório (no horário normal ou preestabelecido)'). O Benner WES
        utiliza o handle numérico (*_hnd) para persistência. Limpar no DOM antes
        do submit garante que o próprio Chromium calcule Content-Length e headers
        nativamente sem interceptar a rede.
        """
        init_js = r"""
        (() => {
            const TARGETS = new Set(['EVENTO', 'CODIGOTABELA', 'CID']);
            const cleanText = (val) => {
                if (!val) return val;
                return String(val)
                    .normalize('NFD')
                    .replace(/[\u0300-\u036f]/g, '')
                    .replace(/[^A-Za-z0-9 ]+/g, ' ')
                    .replace(/\s+/g, ' ')
                    .trim()
                    .slice(0, 60);
            };
            const sanitizeForm = (form) => {
                if (!form || !form.elements) return;
                for (const prefix of TARGETS) {
                    const hnd = form.elements[prefix + '_hnd'];
                    if (!hnd || !String(hnd.value || '').trim()) continue;
                    const inp = form.elements[prefix];
                    const val = form.elements[prefix + '_val'];
                    if (inp && inp.value) inp.value = cleanText(inp.value);
                    if (val && val.value) val.value = cleanText(val.value);
                }
            };
            const origSubmit = HTMLFormElement.prototype.submit;
            HTMLFormElement.prototype.submit = function () {
                try { sanitizeForm(this); } catch (e) {}
                return origSubmit.apply(this, arguments);
            };
            document.addEventListener('submit', (ev) => {
                try { sanitizeForm(ev.target); } catch (e) {}
            }, true);
        })();
        """
        await page.add_init_script(init_js)
        try:
            await page.evaluate(init_js)
        except Exception:
            pass

    @staticmethod
    async def _handle_dialog(dialog: Any) -> None:
        logger.info("Diálogo do portal: %s", getattr(dialog, "message", ""))
        try:
            await dialog.accept()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Navegação e popups
    # ------------------------------------------------------------------

    async def _wait(self, seconds: float) -> None:
        await self._benner.wait_for_timeout(int(seconds * 1000))

    async def _body_text(self) -> str:
        try:
            return await self._benner.locator("body").inner_text(timeout=20_000)
        except Exception:
            return ""

    async def _screenshot(self, name: str) -> str:
        path = self.screenshots_dir / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{name}.png"
        try:
            await self._benner.screenshot(path=str(path), full_page=True, timeout=20_000)
        except Exception:
            logger.debug("Não foi possível salvar screenshot %s", path)
        return str(path)

    async def _field_empty(self, button_id: str) -> bool:
        """Verdadeiro só se o campo do botão (ex.: CID_btn -> CID) existe na tela e está vazio."""
        field = self._benner.locator(f"input[name='{button_id.removesuffix('_btn')}']").first
        return bool(await field.count()) and not (await field.input_value()).strip()

    async def _refused_fields(self) -> str:
        """O portal recarregou o formulário com "Verifique mensagens nos campos": os avisos que ele pôs. Vazio se salvou."""
        body = await self._body_text()
        if "VERIFIQUE MENSAGENS NOS CAMPOS" not in _norm(body):
            return ""
        lines = [re.sub(r"\s+", " ", x).strip() for x in body.splitlines()]
        at = [i for i, x in enumerate(lines) if re.search(r"CAMPO OBRIGATORIO|INVALID", _norm(x))]
        return "; ".join(dict.fromkeys(" ".join(x for x in lines[max(0, i - 1):i + 1] if x)[:120] for i in at)) or "sem detalhe"

    async def _open_popup(self, trigger: Any) -> Any:
        """Clica em um botão de lookup e devolve a janela popup aberta."""
        try:
            async with self._context.expect_page(timeout=self.popup_timeout_ms) as info:
                await trigger.click()
            popup = await info.value
        except Exception as exc:
            raise BennerLookupError("Popup de pesquisa não abriu.") from exc
        try:
            await popup.wait_for_load_state("domcontentloaded", timeout=15_000)
        except Exception:
            pass
        await popup.wait_for_timeout(900)
        return popup

    async def _popup_search(self, popup: Any, term: str, *, wait_rows: bool = False) -> None:
        """Pesquisa na janela. Com `wait_rows`, espera a resposta aparecer (até 15 s): com o portal lento, o programa lia a
        janela antes do resultado e dizia que a paciente não existia (caso real, 29/12/2026)."""
        field = popup.locator("input[name=srch]").first
        if await field.count():
            await field.fill(str(term))
            await popup.locator("input[type=image]").first.click()
            await popup.wait_for_timeout(1800)
            for _ in range(22 if wait_rows else 0):
                try:
                    if await popup.locator("a[name=fcsFld]").count():
                        break
                    if re.search(r"NENHUM|NAO (FOI|FORAM|HA) ", _norm(await popup.locator("body").inner_text(timeout=2_000))):
                        break
                except Exception:  # a janela está recarregando com a resposta
                    pass
                await popup.wait_for_timeout(600)

    async def _popup_pick(
        self,
        popup: Any,
        *,
        contains: str = "",
        startswith: str = "",
        exact: str = "",
        prefer_index: int = 0,
        require_match: bool = False,
    ) -> str:
        """Seleciona um resultado no popup e fecha a janela."""
        links = popup.locator(_OPCAO)  # todas as linhas: só a primeira tem name="fcsFld" (portal, 30/12/2026)
        total = await links.count()
        if total == 0:
            links = popup.locator("a[name=fcsFld]")
            total = await links.count()
        if total == 0:
            links = popup.locator("a")
            total = await links.count()
        if total == 0:
            raise BennerLookupError("Popup sem resultados para selecionar.")

        target_idx = -1
        texts: list[str] = []
        for idx in range(total):
            try:
                text = (await links.nth(idx).inner_text(timeout=3_000)).strip()
            except Exception:
                continue
            texts.append(text)
            norm = _norm(text)
            if exact and norm == _norm(exact):
                target_idx = idx
                break
            if startswith and norm.startswith(_norm(startswith)):
                target_idx = idx
                break
            if contains and _norm(contains) in norm:
                target_idx = idx
                break

        if target_idx < 0:
            if not require_match and prefer_index < total:
                target_idx = prefer_index
            else:
                try:
                    if not popup.is_closed():
                        await popup.close()
                except Exception:
                    pass
                raise BennerLookupError(
                    f"Nenhum resultado compatível no popup para '{exact or startswith or contains}'. Opções: {texts[:8]}"
                )

        chosen_text = texts[target_idx] if target_idx < len(texts) else ""
        try:
            async with popup.expect_event("close", timeout=_FECHAR_MS):
                await links.nth(target_idx).click(timeout=6_000)
        except Exception:
            # O popup pode já ter fechado ao clicar ou demorar mais que o timeout.
            pass
        await self._wait(1.5)
        try:
            await self._benner.wait_for_load_state("domcontentloaded", timeout=5_000)
        except Exception:
            pass
        try:
            if not popup.is_closed():
                await popup.close()
        except Exception:
            pass
        return chosen_text

    async def _lookup(
        self,
        button_id: str,
        *,
        search: str = "",
        contains: str = "",
        startswith: str = "",
        exact: str = "",
        label: str = "",
        require_match: bool = False,
    ) -> str:
        trigger = self._benner.locator(f"#{button_id}").first
        if not await trigger.count():
            raise BennerWesError(f"Botão de lookup não encontrado: {button_id}")
        popup = await self._open_popup(trigger)
        if search:
            await self._popup_search(popup, search, wait_rows=require_match)
        chosen = await self._popup_pick(
            popup,
            contains=contains,
            startswith=startswith,
            exact=exact,
            require_match=require_match,
        )
        logger.info("Lookup %s -> %s", label or button_id, chosen)
        if require_match and await self._field_empty(button_id):
            raise BennerLookupError(f"O campo {label or button_id} continuou vazio depois da escolha.")
        return chosen

    async def _lookup_row(self, button_id: str, value: str, *, label: str = "") -> str:
        """Pesquisa `value` e escolhe só a linha em que alguma coluna é exatamente `value` (sem pontos). Nunca a primeira.

        A janela real tem tabelas dentro de tabelas: a linha de fora também "contém" o valor, e o primeiro link dela é "Cancelar"
        (caso real, 30/12/2026). Por isso valem só as linhas sem outra linha dentro, e o campo é conferido depois do clique.
        """
        trigger = self._benner.locator(f"#{button_id}").first
        if not await trigger.count():
            raise BennerWesError(f"Botão de lookup não encontrado: {button_id}")
        popup = await self._open_popup(trigger)
        await self._popup_search(popup, value, wait_rows=True)
        wanted = re.sub(r"\W", "", value).upper()
        index = await popup.evaluate(
            """([wanted, option]) => {
                const clean = t => (t || '').replace(/\\W/g, '').toUpperCase();
                return [...document.querySelectorAll(option)].findIndex(a => {
                    const tr = a.closest('tr');
                    return tr && !tr.querySelector('tr') && [...tr.querySelectorAll('td')].some(td => clean(td.innerText) === wanted);
                });
            }""",
            [wanted, _OPCAO],
        )
        if index < 0:
            seen = await popup.evaluate("() => [...document.querySelectorAll('tr')].map(tr => (tr.innerText||'').replace(/\\s+/g,' ').trim()).filter(Boolean).slice(0, 8)")
            await popup.close()
            raise BennerNeedsPersonError(f"No campo {label or button_id} do Saúde Caixa não há '{value}'. Opções: {seen}")
        option = popup.locator(_OPCAO).nth(index)
        text = re.sub(r"\s+", " ", await option.evaluate("a => a.closest('tr').innerText")).strip()
        try:
            async with popup.expect_event("close", timeout=_FECHAR_MS):
                await option.click(timeout=6_000)
        except Exception:
            pass
        await self._wait(1.5)
        if not popup.is_closed():
            await popup.close()
        if await self._field_empty(button_id):
            raise BennerWesError(f"O Saúde Caixa não aceitou a escolha de '{value}' no campo {label or button_id}: o campo continuou vazio.")
        logger.info("Lookup %s -> %s", label or button_id, text)
        return text

    async def _click_link_exact(self, name: str, timeout_ms: int | None = None) -> bool:
        link = self._benner.get_by_role("link", name=name, exact=True).first
        if await link.count():
            try:
                await link.click(timeout=timeout_ms or self.timeout_ms)
                return True
            except Exception as exc:
                logger.warning("Falha ao clicar em '%s': %s", name, exc)
        return False

    async def _wait_for_link(self, name: str, timeout_ms: int = 25_000) -> bool:
        link = self._benner.get_by_role("link", name=name).first
        try:
            await link.wait_for(state="visible", timeout=timeout_ms)
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Abertura de telas
    # ------------------------------------------------------------------

    async def _open_sp_sadt_menu(self) -> None:
        await self._benner.locator("a", has_text="SP-SADT").first.click()
        await self._wait(1.8)

    async def _goto_guia_list(self) -> None:
        await self._open_sp_sadt_menu()
        href = await self._benner.locator("a", has_text="SP/SADT Solicitadas").first.get_attribute(
            "href"
        )
        if not href:
            raise BennerWesError("Link 'SP/SADT Solicitadas' não encontrado.")
        try:
            await self._benner.goto(BENNER_BASE + href, wait_until="commit", timeout=90_000)
        except Exception as exc:  # noqa: BLE001 - o portal ainda carregava a página anterior e cancelou esta: abre de novo, uma vez
            if "ERR_ABORTED" not in str(exc):
                raise
            await self._wait(8)
            await self._benner.goto(BENNER_BASE + href, wait_until="commit", timeout=90_000)
        await self._wait(10)

    async def _search_guia_list(self, term: str) -> None:
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        field = self._benner.locator("input[name=srch]").first
        try:
            await field.fill(term)
            await field.press("Enter", timeout=90_000)  # a tela só responde quando a lista começa a vir; em 30/12/2026 passou de 30 s
        except PlaywrightTimeout as exc:
            raise BennerWesError("O Saúde Caixa demorou demais para mostrar as guias da paciente. Tente de novo em alguns minutos.") from exc
        await self._wait(9)

    async def _open_new_guide(self) -> None:
        await self._open_sp_sadt_menu()
        # "Solicitação" abre uma nova guia; "SP/SADT Solicitadas" é a lista.
        link = self._benner.get_by_role("link", name="Solicitação", exact=True).first
        if not await link.count():
            link = self._benner.locator("a", has_text="Solicita").first
        await link.click()
        await self._wait(3)

    # ------------------------------------------------------------------
    # Guias existentes
    # ------------------------------------------------------------------

    async def find_guides_by_patient(self, patient_name: str) -> list[dict[str, str]]:
        """Lista TODAS as guias do paciente na tela "SP/SADT Solicitadas".

        A tela mostra 20 por página, da mais antiga para a mais nova: só a primeira página esconde justamente as
        guias recentes (caso real, 28/12/2026). Por isso passa para 40 por página e lê página por página.
        """
        for term in dict.fromkeys((patient_name, _norm(patient_name))):  # com acento e, se não vier nada, sem acento
            if rows := await self._guides_named(term):
                return rows
        return []

    async def _guides_named(self, patient_name: str) -> list[dict[str, str]]:
        await self._goto_guia_list()
        await self._search_guia_list(patient_name)
        if not await self._list_ready(patient_name):
            raise BennerNeedsPersonError(
                "A lista de guias do Saúde Caixa não carregou a busca desta paciente (portal lento): sem ver as guias dela, "
                "o programa não pede guia nova. Tente de novo em alguns minutos."
            )
        more = self._benner.get_by_role("link", name="40", exact=True).first
        try:
            if await more.count() and await more.is_visible():
                await more.click(timeout=8_000)
                await self._wait(6)
        except Exception as exc:  # sem "Ver 40", lê de 20 em 20: dá o mesmo resultado, só demora mais
            logger.info("Ver 40 por página não respondeu (%s); seguindo de 20 em 20.", exc)
        result: list[dict[str, str]] = []
        seen: set[str] = set()
        for page_no in range(1, MAX_LIST_PAGES + 1):
            rows = await self._benner.evaluate(
                """(name) => { %s return [...document.querySelectorAll('tr')].map(tr => {
                    const tds = [...tr.querySelectorAll(':scope > td')];
                    const texts = tds.map(td => (td.innerText||'').replace(/\\s+/g,' ').trim());
                    const link = tr.querySelector('a');
                    return {cls: tr.className, texts, href: link ? link.getAttribute('href') || '' : ''};
                }).filter(r => r.texts.some(t => norm(t).includes(name)) && r.texts.length >= 3); }""" % _JS_NORM,
                patient_name,
            )
            for row in rows:
                texts = [t for t in row.get("texts", []) if t]
                if len(texts) >= 4 and texts[0].isdigit() and texts[0] not in seen:
                    seen.add(texts[0])
                    result.append(
                        {
                            "authorization": texts[0],
                            "guide_number": texts[1],
                            "date": texts[2],
                            "patient_name": texts[3],
                            "href": row.get("href") or "",
                        }
                    )
            following = self._benner.get_by_role("link", name=str(page_no + 1), exact=True).first
            if not await following.count() or not await following.is_visible():
                return result
            try:
                await following.click(timeout=15_000)
            except Exception as exc:
                raise BennerNeedsPersonError(
                    f"Não consegui abrir a página {page_no + 1} da lista de guias desta paciente no Saúde Caixa ({exc.__class__.__name__}): "
                    "sem ver todas, o programa não pede guia nova."
                ) from exc
            await self._wait(6)
        raise BennerNeedsPersonError(
            f"A lista de guias desta paciente no Saúde Caixa tem mais de {MAX_LIST_PAGES} páginas: confira à mão se já há guia."
        )

    async def _list_ready(self, patient_name: str, seconds: int = 45) -> bool:
        """A lista mostra o resultado DESTA busca: todas as linhas com o nome da paciente, ou "Nenhum registro foi encontrado".
        Caso real (28/12/2026): com o portal lento, a lista ainda era a de antes e a paciente parecia não ter guia."""
        for _ in range(seconds // 3):
            state = await self._benner.evaluate(
                """(name) => { %s
                    if ((document.body.innerText || '').includes('Nenhum registro foi encontrado')) return 'vazia';
                    const rows = [...document.querySelectorAll('tr')]
                        .map(tr => [...tr.querySelectorAll(':scope > td')].map(td => (td.innerText || '').trim()).filter(Boolean))
                        .filter(t => t.length >= 4 && /^\\d+$/.test(t[0]));
                    if (!rows.length) return 'carregando';
                    return rows.every(t => t.some(x => norm(x).includes(name))) ? 'pronta' : 'outra';
                }""" % _JS_NORM,
                patient_name,
            )
            if state in ("vazia", "pronta"):
                return True
            await asyncio.sleep(3)
        return False

    async def _open_by_link(self, authorization: str, href: str) -> bool:
        """Abre a guia pelo link que a lista já mostrou (8 s em vez de 30 s). Falso se a página não for a desta guia."""
        if not href or href.startswith("#") or "javascript" in href.lower():
            return False
        try:
            await self._benner.goto(BENNER_BASE + href, wait_until="domcontentloaded", timeout=60_000)
            for _ in range(10):
                await self._wait(1)
                if authorization in await self._body_text():
                    return True
        except Exception as exc:  # noqa: BLE001 - o caminho pela lista, abaixo, tenta de novo
            logger.info("A guia %s não abriu pelo link direto (%s); procuro na lista.", authorization, exc.__class__.__name__)
        return False

    async def open_guide(self, authorization: str, href: str = "") -> str:
        """Abre o detalhe de uma guia pela autorização; com o `href` da lista, vai direto. Devolve o link, para abrir de novo sem procurar."""
        if await self._open_by_link(authorization, href):
            return href
        await self._goto_guia_list()
        await self._search_guia_list(authorization)
        href = await self._benner.evaluate(
            """(auth) => {
                const tr = [...document.querySelectorAll('tr')].find(tr => {
                    const tds = [...tr.querySelectorAll(':scope > td')];
                    return tds.some(td => (td.innerText||'').trim() === auth);
                });
                return tr ? (tr.querySelector('a')?.getAttribute('href') || '') : '';
            }""",
            authorization,
        )
        if not href:
            raise BennerWesError(f"Guia {authorization} não encontrada na lista.")
        await self._benner.goto(BENNER_BASE + href, wait_until="commit", timeout=60_000)
        await self._wait(5)
        return href

    async def _print_for_igut(self, parsed: dict[str, Any]) -> dict[str, str]:
        """Guia em análise ou autorizada em parte, já na tela: o print que vai para os arquivos da paciente no iGUT."""
        kind = {ANALISE: "em_analise", PARCIAL: "parcial"}.get(benner_situation(parsed), "")
        return {"igut_print": kind, "screenshot_path": await self._screenshot("resposta_benner")} if kind else {}

    async def fetch_guide(
        self,
        authorization: str,
        pdf_dest: str | Path | None = None,
        *,
        patient_name: str = "",
        codes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Abre uma guia existente, lê os dados e (opcionalmente) baixa o PDF.

        Operação somente-leitura no portal; serve para reaproveitar uma guia já
        autorizada sem criar duplicidade.

        `patient_name`: o número foi digitado pela equipe no iGUT. Como no GDF, a guia tem de estar na lista desta
        paciente e, com `codes`, ter algum destes códigos. Senão, uma pessoa confere.
        """
        href = ""
        if patient_name:
            try:
                authorization, href = await self._own_guide(authorization, patient_name, codes)
            except BennerNeedsPersonError as exc:
                return {"status": "NEEDS_PERSON", "authorization": "", "guide_number": authorization, "denial_reason": str(exc),
                        "errors": [str(exc)], "screenshot_path": await self._screenshot("guia_da_equipe_benner")}
        parsed = await self._read_guide(authorization, href)
        if parsed.get("status") == "CANCELLED":  # sem isto, a guia cancelada ficava "em análise" para sempre
            parsed["status"], parsed["denial_reason"] = "NEEDS_PERSON", f"A guia {authorization} está cancelada no Saúde Caixa."
        parsed["authorization"] = parsed.get("authorization") or authorization
        parsed["guide_number"] = parsed.get("guide_number") or authorization
        if pdf_dest and parsed.get("status") == "AUTHORIZED":
            parsed["pdf_path"] = str(await self._download_print(authorization, pdf_dest))
        parsed.update(await self._print_for_igut(parsed))
        return parsed

    async def _read_guide(self, authorization: str, href: str = "") -> dict[str, Any]:
        """Abre a guia e lê a situação. Se a tela principal não traz a resposta ("Aberta"), vale a da aba Resumo. Termina na tela principal.

        Caso real (29/12/2026): ecografia autorizada pela auditoria às 09:22 seguia "Aberta" na tela principal, e o sistema a
        acompanharia para sempre; outras duas esperavam documentos da clínica, com prazo de 2 dias úteis."""
        href = await self.open_guide(authorization, href) or href
        parsed = parse_authorization_result(await self._body_text())
        if benner_situation(parsed) not in (ANALISE, COMECADA):
            return parsed
        await self.guide_codes(authorization, href)  # abre a aba Resumo e espera ela carregar
        resumo = parse_authorization_result(await self._body_text())
        await self.open_guide(authorization, href)  # o Imprimir e o print para o iGUT são da tela principal
        if benner_situation(resumo) == COMECADA:
            return parsed
        return {**parsed, **{k: resumo[k] for k in ("event_situation", "partial", "awaiting_documents", "status", "denial_reason")}}

    async def _confirm_answer(self, parsed: dict[str, Any]) -> dict[str, Any]:
        """Antes de dizer "autorizada": relê a guia na aba Resumo, que traz a situação de cada código. Termina na tela principal.

        Caso real (30/12/2026): nutrição com 4 códigos. Depois de Validar, a tela dizia autorizada; no Resumo, 3 códigos estavam
        autorizados e a bioimpedância, em análise. Sem conseguir ler o Resumo, a guia fica "em análise" e o sistema a acompanha."""
        number = str(parsed.get("authorization") or parsed.get("guide_number") or "")
        if parsed.get("status") != "AUTHORIZED" or not number:
            return parsed
        await self.guide_codes(number)
        text = await self._body_text()
        resumo = parse_authorization_result(text)
        await self.open_guide(number)
        main = parse_authorization_result(await self._body_text())
        if not _RE_RESUMO.search(text):
            resumo.update(status="IN_ANALYSIS", event_situation="Em análise", partial=False, awaiting_documents=False)
        return {**parsed, **{k: main[k] for k in ("auth_password", "validity_date", "value") if main[k]},
                **{k: resumo[k] for k in ("event_situation", "partial", "awaiting_documents", "status", "denial_reason")}}

    async def _own_guide(self, number: str, patient_name: str, codes: tuple[str, ...]) -> tuple[str, str]:
        """A autorização e o link da guia com este número na lista da paciente. Só lê; para se for de outra pessoa ou de outro exame."""
        wanted = number.strip().lstrip("0")
        mine = [g for g in await self.find_guides_by_patient(patient_name)
                if wanted and wanted in (str(g.get("authorization") or "").lstrip("0"), str(g.get("guide_number") or "").lstrip("0"))]
        if len(mine) != 1:
            raise BennerNeedsPersonError(f"A guia {number} não está na lista de guias desta paciente no Saúde Caixa. Confira no portal; o programa não pede outra.")
        authorization, href = mine[0]["authorization"], str(mine[0].get("href") or "")
        if codes and not set(codes) & await self.guide_codes(authorization, href):
            raise BennerNeedsPersonError(
                f"A guia {number} do Saúde Caixa é de outro procedimento (não tem {', '.join(codes)}). Confira; o programa não pede outra.")
        return authorization, href

    async def print_guide(self, authorization: str, dest_path: str | Path) -> Path:
        """Baixa o PDF da guia (relatório ``report.pdf``) para ``dest_path``."""
        await self.open_guide(authorization)
        return await self._download_print(authorization, dest_path)

    async def _download_print(self, authorization: str, dest_path: str | Path) -> Path:
        """Clica em Imprimir na tela de detalhe já aberta e salva o PDF."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        print_link = self._benner.get_by_role("link", name="Imprimir", exact=True).first
        if not await print_link.count():
            print_link = self._benner.get_by_role("link", name="Imprimir guia SP/SADT").first
        if not await print_link.count():
            raise BennerWesError("Link de impressão da guia não encontrado.")

        loop = asyncio.get_running_loop()
        download_future: asyncio.Future = loop.create_future()

        def on_download(download: Any) -> None:
            if not download_future.done():
                download_future.set_result(download)

        def on_page(page: Any) -> None:
            self._print_page = page

        self._context.on("download", on_download)
        self._context.on("page", on_page)
        try:
            # O link "Imprimir" abre formwaitreport.aspx em outra aba. A aba
            # espera o relatório e navega para report.aspx?info=...:
            # - no modo headless o Chromium dispara o download (report.pdf);
            # - no modo visível o PDF abre no visualizador interno (não há
            #   evento de download), então buscamos o mesmo URL via
            #   context.request, que compartilha os cookies da sessão.
            try:
                async with self._context.expect_page(timeout=15_000) as info:
                    await print_link.click(timeout=self.timeout_ms)
                self._print_page = await info.value
            except Exception as exc:
                logger.debug("Impressão sem nova aba (%s); aguardando download.", type(exc).__name__)

            report_url = ""
            deadline = loop.time() + 150
            while loop.time() < deadline:
                if download_future.done():
                    break
                for page in self._context.pages:
                    if "report.aspx?info=" in page.url:
                        report_url = page.url
                        break
                if report_url:
                    break
                await asyncio.sleep(1)

            if report_url:
                response = await self._context.request.get(report_url, timeout=90_000)
                if not response.ok:
                    raise BennerWesError(
                        f"Falha ao baixar o relatório da guia ({response.status})."
                    )
                dest.write_bytes(await response.body())
            elif download_future.done():
                download = download_future.result()
                await download.save_as(str(dest))
            else:
                raise BennerWesError(
                    "O portal não gerou o relatório da guia dentro do tempo esperado."
                )
        finally:
            try:
                self._context.remove_listener("download", on_download)
                self._context.remove_listener("page", on_page)
            except Exception:
                pass
        logger.info("PDF da guia %s salvo em %s", authorization, dest)
        return dest

    # ------------------------------------------------------------------
    # Emissão de nova guia
    # ------------------------------------------------------------------

    async def _fill_header(
        self,
        *,
        card_number: str,
        patient_name: str,
        cbo: str,
        appointment_type: str,
        cid: str,
        exact: bool = False,
    ) -> None:
        """`exact` (guia com pedido médico): tipo de atendimento e CID têm de existir como estão; nunca o primeiro da lista."""
        card_clean = re.sub(r"\D", "", card_number or "") or (card_number or "").strip()
        beneficiario_found = False
        if card_clean:
            try:
                await self._lookup(
                    "BENEFICIARIO_btn",
                    search=card_clean,
                    contains=patient_name,
                    label="BENEFICIÁRIO (carteirinha)",
                    require_match=True,
                )
                beneficiario_found = True
                self.card_confirmed = card_clean
            except BennerLookupError as exc:
                logger.warning(
                    "Lookup BENEFICIÁRIO pela carteirinha '%s' não bateu com '%s' (%s). Tentando fallback pelo nome...",
                    card_clean,
                    patient_name,
                    exc,
                )
        if not beneficiario_found:
            if not (patient_name or "").strip():
                raise BennerNeedsPersonError("Falta o nome e a carteirinha da paciente. Complete o cadastro no iGUT.")
            try:  # a carteirinha não achou: o nome, sem acento
                await self._lookup(
                    "BENEFICIARIO_btn",
                    search=_norm(patient_name),
                    contains=patient_name.strip(),
                    label="BENEFICIÁRIO (pelo nome)",
                    require_match=True,
                )
            except BennerLookupError as exc:
                raise BennerNeedsPersonError(PATIENT_NOT_FOUND) from exc
        await self._lookup(
            "CBOSSOLICITANTE_btn",
            search=cbo or DEFAULT_CBO,
            label="CBO",
        )
        await self._lookup(
            "TIPOATENDIMENTO_btn",
            exact=appointment_type or "Consulta",
            label="TIPO DE ATENDIMENTO",
            require_match=exact,
        )
        effective_cid = (cid or ("" if exact else self.default_cid) or "").strip()
        if exact and not effective_cid:
            raise BennerNeedsPersonError("Não sei o CID do pedido médico.")
        if effective_cid:
            if exact:  # com pedido, só a linha cujo código é o CID do pedido (o link mostra só a descrição)
                await self._lookup_row("CID_btn", effective_cid, label="CID")
            else:
                await self._lookup("CID_btn", search=effective_cid, label="CID")

    async def _check_portal_instability(self, stage: str = "") -> None:
        """Detecta páginas de erro de WAF/portal (Azion Bad Request, 502/503/504, manutenção)."""
        body = await self._body_text()
        norm = _norm(body)
        is_azion_bad_request = "BAD REQUEST" in norm and any(
            k in norm for k in ("EDGE LOCATION", "REQUEST ID", "AZION")
        )
        is_gateway_or_maintenance = any(
            k in norm
            for k in (
                "502 BAD GATEWAY",
                "503 SERVICE UNAVAILABLE",
                "504 GATEWAY TIMEOUT",
                "SISTEMA TEMPORARIAMENTE INDISPONIVEL",
                "SERVICO INDISPONIVEL",
            )
        )
        if is_azion_bad_request or is_gateway_or_maintenance:
            raise BennerPortalInstabilityError(
                f"Instabilidade detectada no portal Saúde Caixa ({stage or 'página atual'}): "
                f"{body[:240].strip()}"
            )

    async def _save_header(self) -> None:
        if not await self._click_link_exact("Salvar"):
            await self._check_portal_instability("salvar cabeçalho")
            raise BennerWesError("Link 'Salvar' do cabeçalho não encontrado.")
        await self._wait(4)
        if not await self._wait_for_link("Inserir eventos", timeout_ms=25_000):
            await self._check_portal_instability("após salvar cabeçalho")
            body = await self._body_text()
            raise BennerWesError(
                "Cabeçalho não foi salvo (link 'Inserir eventos' não apareceu). "
                f"Trecho: {body[:500]}"
            )

    async def _insert_event(
        self,
        *,
        tuss_code: str,
        event_date: str,
        event_time: str,
        quantity: int = 1,
        exact: bool = False,
    ) -> None:
        if not await self._click_link_exact("Inserir eventos"):
            await self._check_portal_instability("abrir Inserir eventos")
            raise BennerWesError("Link 'Inserir eventos' não encontrado.")
        await self._wait(3)
        if exact:  # com pedido, só a linha com o código do pedido
            await self._lookup_row("EVENTO_btn", tuss_code, label="EVENTO")
        else:
            await self._lookup("EVENTO_btn", search=tuss_code, label="EVENTO")
        await self._lookup("CODIGOTABELA_btn", contains="TUSS", label="CÓDIGO TABELA")

        date_field = self._benner.locator("[name=DATA]").first
        time_field = self._benner.locator("[name=DATA_time]").first
        if await date_field.count():
            await date_field.fill(event_date)
        if await time_field.count():
            await time_field.fill(event_time)
        qty_field = self._benner.locator("[name=QUANTIDADE]").first
        if quantity and await qty_field.count():
            try:
                await qty_field.fill(str(quantity))
            except Exception:
                pass

        if not await self._click_link_exact("Salvar"):
            await self._check_portal_instability("salvar evento")
            raise BennerWesError("Link 'Salvar' do evento não encontrado.")
        await self._wait(4)
        await self._check_portal_instability("após salvar evento")
        if refused := await self._refused_fields():
            raise BennerWesError(f"O Saúde Caixa não salvou o evento {tuss_code}: {refused}.")
        # Depois de salvar o evento, a guia volta para o modo de edição.
        await self._wait_for_link("Validar", timeout_ms=20_000)

    @staticmethod
    def _check_pdf(pdf: Path, order_date: str) -> date:
        """O PDF do pedido existe e cabe no portal. Devolve a data do pedido."""
        if not pdf.is_file():
            raise BennerNeedsPersonError("O PDF do pedido médico não chegou a este computador.")
        if pdf.stat().st_size > 3 * 1024 * 1024:
            raise BennerNeedsPersonError("O PDF do pedido médico passa de 3 MB, o limite do Saúde Caixa.")
        if not order_date:
            raise BennerNeedsPersonError("Não sei a data do pedido médico.")
        return datetime.strptime(order_date[:10], "%Y-%m-%d").date()

    async def _check_before_order(self, pdf: Path, patient_name: str, order_date: str, codes: list[str] | None = None) -> None:
        """Antes de abrir uma guia com pedido: o PDF existe e cabe no portal, e não há guia da paciente desde o pedido."""
        since = self._check_pdf(pdf, order_date)
        # Desde o pedido, ou dos últimos dias se o pedido é de hoje: a equipe pode ter pedido a guia com outro pedido.
        await self._check_recent_guides(patient_name, min(since, datetime.now().date() - timedelta(days=GUIA_RECENTE_DIAS)), codes)

    async def _check_recent_guides(self, patient_name: str, since: Any, codes: list[str] | None = None) -> None:
        """Para se a paciente já tem, desde `since`, guia no Saúde Caixa com algum destes códigos (todas as páginas da lista).

        Cada guia recente é aberta no "Resumo" (eventos solicitados), como no GDF: uma guia de outro exame não impede.
        Sem `codes`, qualquer guia recente impede. Guia que não abre também impede: sem ver, não pede outra."""
        recent = []
        for guide in await self.find_guides_by_patient(patient_name):
            try:
                day = datetime.strptime(guide.get("date", "")[:10], "%d/%m/%Y").date()
            except ValueError:
                continue
            if day >= since:
                recent.append(guide)
        if recent and codes:
            wanted = {re.sub(r"\D", "", c) for c in codes}
            same = []
            for guide in recent:
                try:
                    events = await self.guide_codes(guide["authorization"], guide.get("href", ""))
                except Exception as exc:  # noqa: BLE001
                    raise BennerNeedsPersonError(
                        f"Não consegui ler a guia {guide['authorization']} de {guide['date'][:10]} no Saúde Caixa ({exc.__class__.__name__}): "
                        "sem ver os códigos dela, o programa não pede outra."
                    ) from exc
                consult = any(w.startswith(CONSULTAS) for w in wanted) and any(e.startswith(CONSULTAS) for e in events)
                if not events or events & wanted or consult:  # guia sem código legível conta como igual
                    same.append(guide)
            recent = same
        if recent:
            numbers = ", ".join(f"{g['authorization']} de {g['date'][:10]}" for g in recent)
            raise BennerNeedsPersonError(
                f"O Saúde Caixa já tem guia desta paciente pedida desde {since:%d/%m/%Y} ({numbers}). "
                "Pode ser deste atendimento, pedida pela equipe e ainda fora do iGUT: confira; o programa não pede outra."
            )

    async def _as_guide(self, row: dict[str, str], day: date) -> Guia:
        """Abre a guia e devolve situação, códigos e validade, na forma da regra de decisão. Só lê."""
        codes = await self.guide_codes(row["authorization"], row.get("href", ""))  # aba Resumo: os eventos e a situação de cada um
        parsed = parse_authorization_result(await self._body_text())
        valid = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", (parsed.get("validity_date") or "")[:10])
        return Guia(
            numero=row["authorization"], pedida_em=day, situacao=benner_situation(parsed), codigos=frozenset(codes),
            consulta=any(c.startswith(CONSULTAS) for c in codes), validade=date(int(valid[3]), int(valid[2]), int(valid[1])) if valid
            else day + timedelta(days=GUIAS_ANTES_DIAS),  # a tela nem sempre mostra a validade. Caso real: a de 18/09/2026 parecia valer em 26/01/2027
        )

    async def abrir_para_ler(self, _since: str) -> None:
        """Conferência sem gravar: o portal já abre em `start`, e a busca é por paciente. Nunca usar para pedir guia."""
        self._lidas = {}

    async def _uma_vez(self, chave: str, ler: Callable[[], Any]) -> Any:
        """Na conferência, a paciente com consulta, triagem e coleta é lida uma vez só (1 a 3 minutos cada). Para pedir, lê sempre de novo."""
        if self._lidas is None:
            return await ler()
        if chave not in self._lidas:
            self._lidas[chave] = await ler()
        return self._lidas[chave]

    async def olhar(self, check: Any, *, patient_name: str, codes: tuple[str, ...], **_: Any) -> Decisao:
        """A decisão que a execução tomaria com as guias que a paciente já tem no Saúde Caixa. Só lê."""
        return (await self._look(check, patient_name, list(codes)))[1]

    async def _before_request(self, check: Any, patient_name: str, codes: list[str], steps: list[str]) -> tuple[set[str], str]:
        """Antes de pedir: os números das guias que a paciente já tem e, se uma delas serve, o número dela."""
        numbers, decision, seen = await self._look(check, patient_name, codes)
        steps.append(f"Guias da paciente no Saúde Caixa conferidas com o iGUT ({seen}): {decision.motivo}")
        if decision.fazer == PESSOA:
            raise BennerNeedsPersonError(decision.motivo)
        return numbers, decision.numero if decision.fazer in (USAR, ESPERAR) else ""

    async def _look(self, check: Any, patient_name: str, codes: list[str]) -> tuple[set[str], Decisao, str]:
        """Os números das guias da paciente, a decisão e quantas foram vistas. Só lê.

        `check` diz no iGUT de que atendimento é cada guia. A que já é de outro atendimento não precisa ser aberta (30 s cada)."""
        rows = await self._uma_vez(f"paciente {patient_name}", lambda: self.find_guides_by_patient(patient_name))
        numbers = {r["authorization"] for r in rows}
        since = date.today() - timedelta(days=GUIAS_ANTES_DIAS)
        recent = []
        for row in rows:
            try:
                day = datetime.strptime(row.get("date", "")[:10], "%d/%m/%Y").date()
            except ValueError:
                raise BennerNeedsPersonError(f"Não li a data da guia {row['authorization']} no Saúde Caixa: sem ver todas, o programa não pede outra.") from None
            if day >= since:
                recent.append((row, day))
        found, others = [], 0
        for row, day in reversed(recent):  # da mais nova para a mais antiga
            if await check.de_outro([row["authorization"], row.get("guide_number", "")], day):
                others += 1
                continue
            try:
                guide = await self._uma_vez(f"guia {row['authorization']}", lambda: self._as_guide(row, day))
            except Exception as exc:  # noqa: BLE001
                raise BennerNeedsPersonError(
                    f"Não consegui ler a guia {row['authorization']} de {row['date'][:10]} no Saúde Caixa ({exc.__class__.__name__}): "
                    "sem ver os códigos dela, o programa não pede outra."
                ) from exc
            if not guide.codigos:  # sem código legível, não dá para dizer que é de outro exame
                raise BennerNeedsPersonError(f"A guia {guide} do Saúde Caixa não mostrou os códigos. Confira de qual atendimento é; o programa não pede outra.")
            found.append(guide)
        return numbers, await check.decidir(found), f"{len(recent)} em {GUIAS_ANTES_DIAS} dias, {others} de outros atendimentos"

    async def _still_none(self, known: set[str], patient_name: str) -> None:
        """Logo antes de abrir a guia nova: ninguém pediu outra enquanto as antigas eram conferidas."""
        new = [g for g in await self.find_guides_by_patient(patient_name) if g["authorization"] not in known]
        if new:
            raise BennerNeedsPersonError(f"Enquanto o sistema conferia, apareceu no Saúde Caixa a guia {new[0]['authorization']} desta paciente. Nada foi enviado.")

    async def _find_sent(self, known: set[str], patient_name: str) -> dict[str, Any] | None:
        """O envio falhou no meio: procura a guia que ele criou, para não pedir outra na próxima vez."""
        new = [g for g in await self.find_guides_by_patient(patient_name) if g["authorization"] not in known]
        if not new:
            return None
        if len(new) > 1:
            return {"status": "NEEDS_PERSON", "denial_reason": f"O envio falhou e há {len(new)} guias novas desta paciente no Saúde Caixa "
                    f"({', '.join(g['authorization'] for g in new)}). Confira no portal; o programa não pede outra."}
        number = new[0]["authorization"]
        await self.guide_codes(number)
        parsed = parse_authorization_result(await self._body_text())
        if benner_situation(parsed) == COMECADA:
            return {"status": "NEEDS_PERSON", "denial_reason": f"A guia {number} foi começada no Saúde Caixa, mas o envio falhou. "
                    "Termine ou apague essa guia no portal; o programa não pede outra."}
        return {**parsed, "authorization": number, "guide_number": parsed.get("guide_number") or number}

    async def _month_guide(self, patient_name: str, package_month: str, session_code: str) -> dict[str, str] | None:
        """A guia do mês desta terapia, se a equipe (ou o sistema) já pediu: a mais nova com o código da sessão, pedida a partir
        da última semana do mês anterior. Só lê."""
        start = datetime.strptime(f"{package_month}-01", "%Y-%m-%d").date()
        floor = start - timedelta(days=7)
        for guide in reversed(await self.find_guides_by_patient(patient_name)):  # da mais nova para a mais antiga
            try:
                day = datetime.strptime(guide.get("date", "")[:10], "%d/%m/%Y").date()
            except ValueError:
                continue
            if day < floor:
                break
            if day.strftime("%Y-%m") > package_month:
                continue
            if session_code in await self.guide_codes(guide["authorization"], guide.get("href", "")):
                return guide
        return None

    async def guide_codes(self, authorization: str, href: str = "") -> set[str]:
        """Os códigos dos eventos de uma guia (aba Resumo: '5.00.00.233' vira 50000233; pacote vem sem pontos: 'Evento 86010379 -'). Só lê."""
        await self.open_guide(authorization, href)
        tab = self._benner.get_by_role("link", name="Resumo", exact=True).first
        if await tab.count():
            await tab.click(timeout=15_000)
        codes: set[str] = set()
        for _ in range(12):  # a aba carrega aos poucos: espera a lista de códigos parar de crescer
            await self._wait(1)
            text = await self._body_text()
            found = {"".join(m) for m in re.findall(r"\b(\d)\.(\d{2})\.(\d{2})\.(\d{3})\b", text)} | set(re.findall(r"\bEvento\s*:?\s*(\d{8})\b", text))
            if found and found == codes:
                break
            codes = found
        return codes

    async def _attach_order(self, pdf: Path) -> None:
        """Anexa o pedido médico na guia: Inserir anexos > SOLICITAÇÃO MÉDICA > arquivo > Salvar (como no vídeo da equipe)."""
        # A guia tem também "Inserir Anexos - Quimioterapia" e outros (portal, 30/12/2026): vale só o que não diz mais nada.
        link = self._benner.locator("a").filter(has_text=re.compile(r"^\s*(Inserir anexos?|Anexar arquivos?)\s*$", re.I)).first
        if not await link.count():
            seen = await self._benner.locator("a").filter(has_text=re.compile("anex", re.I)).all_inner_texts()
            raise BennerWesError(f"Link 'Inserir anexos' não encontrado na guia. Opções: {seen}")
        await link.click()
        await self._wait(3)
        chosen = await self._lookup("TIPODOCUMENTO_btn", exact="SOLICITAÇÃO MÉDICA", label="TIPO DO DOCUMENTO", require_match=True)
        if _norm(chosen) != _norm("SOLICITAÇÃO MÉDICA"):
            raise BennerWesError(f"Tipo do documento escolhido não é SOLICITAÇÃO MÉDICA: {chosen}")
        upload = await self._open_popup(self._benner.locator("#ANEXO_btn").first)
        await upload.locator("input[type=file][name=arquivo]").first.set_input_files(str(pdf))
        try:
            async with upload.expect_event("close", timeout=60_000):
                await upload.locator("input[type=submit], input[type=button], button").filter(has_text="Enviar").first.click()
        except Exception:
            send = upload.locator("input[value='Enviar']").first
            if not upload.is_closed() and await send.count():
                await send.click()
                await upload.wait_for_event("close", timeout=60_000)
        await self._wait(2)
        shown = await self._body_text()
        if pdf.stem[:20] not in shown and pdf.name[:20] not in shown:
            raise BennerWesError("O arquivo do pedido não apareceu no campo Anexo do Saúde Caixa.")
        if not await self._click_link_exact("Salvar"):
            raise BennerWesError("Link 'Salvar' do anexo não encontrado.")
        await self._wait(4)
        await self._check_portal_instability("após anexar o pedido")
        if refused := await self._refused_fields():
            raise BennerWesError(f"O Saúde Caixa não salvou o anexo do pedido: {refused}.")
        if not await self._wait_for_link("Validar", timeout_ms=20_000):
            # Depois do anexo, volta para a guia pelo número no caminho (SP/SADT Solicitadas > nº > ...).
            crumbs = self._benner.locator("a").filter(has_text=re.compile(r"^\d{6,}$"))
            if await crumbs.count():
                await crumbs.first.click()
                await self._wait(4)
            if not await self._wait_for_link("Validar", timeout_ms=20_000):
                raise BennerWesError("Depois do anexo, a guia não voltou para a tela com 'Validar'.")

    async def _validate(self) -> dict[str, Any]:
        if not await self._click_link_exact("Validar"):
            raise BennerWesError("Link 'Validar' não encontrado.")
        result: dict[str, Any] = {}
        for _ in range(3):
            await self._wait(8)
            body = await self._body_text()
            result = parse_authorization_result(body)
            result["body_excerpt"] = body[:1500]
            if result["status"] == "AUTHORIZED" or result.get("event_situation") in (
                "Autorizado",
                "Negado",
                "Cancelado",
            ):
                return result
            if "Verifique a situa" in body:
                break

        # Se não saiu autorizado de imediato (ficou Em Análise), aguarda até 5 min atualizando a tela
        if result.get("status") == "IN_ANALYSIS" and self.in_analysis_wait_seconds > 0:
            logger.info(
                "Guia Benner %s ficou EM ANÁLISE. Aguardando até %ds (atualizando a cada %ds)...",
                result.get("authorization") or result.get("guide_number") or "-",
                self.in_analysis_wait_seconds,
                self.in_analysis_poll_interval_seconds,
            )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.in_analysis_wait_seconds
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(self.in_analysis_poll_interval_seconds, remaining))
                await self._benner.reload(wait_until="domcontentloaded", timeout=self.timeout_ms)
                await self._wait(3)
                await self._check_portal_instability("aguardando autorização (Em Análise)")
                body = await self._body_text()
                result = parse_authorization_result(body)
                result["body_excerpt"] = body[:1500]
                if result["status"] in ("AUTHORIZED", "DENIED", "CANCELLED") or result.get(
                    "event_situation"
                ) in ("Autorizado", "Negado", "Cancelado"):
                    logger.info(
                        "Guia Benner mudou para %s durante a espera!",
                        result.get("status"),
                    )
                    return result
                logger.info(
                    "Guia Benner ainda EM ANÁLISE (restam ~%ds)...",
                    max(0, int(deadline - loop.time())),
                )
            logger.warning(
                "Guia Benner permaneceu EM ANÁLISE após %ds. Acompanhar manualmente no portal.",
                self.in_analysis_wait_seconds,
            )
        return result

    async def authorize_consultation(
        self,
        *,
        card_number: str,
        patient_name: str,
        cbo: str = DEFAULT_CBO,
        procedure_codes: list[str] | None = None,
        appointment_date: str = "",
        appointment_time: str = "09:00",
        appointment_type: str = "Consulta",
        cid: str = "",
        quantity: int = 1,
        pdf_dest: str | Path | None = None,
        reuse_existing: bool = False,
        order_pdf: str | Path | None = None,
        order_date: str = "",
        quantities: dict[str, int] | None = None,
        package_month: str = "",
        sessions: int = 0,
        session_code: str = "",
        guide_check: Any = None,
    ) -> dict[str, Any]:
        """Emite (ou reutiliza) uma guia de consulta/SP-SADT no Saúde Caixa.

        Retorna um dicionário com ``status``, ``authorization``, ``guide_number``,
        ``auth_password``, ``validity_date``, ``value``, ``pdf_path`` etc.
        """
        codes = [str(c) for c in (procedure_codes or ["10101012"]) if str(c).strip()]
        event_date, event_time = format_appointment(appointment_date, appointment_time)

        result: dict[str, Any] = {
            "status": "FAILED",
            "authorization": "",
            "guide_number": "",
            "auth_password": "",
            "validity_date": "",
            "value": "",
            "guide_situation": "",
            "event_situation": "",
            "pdf_path": "",
            "steps": [],
            "errors": [],
        }

        if not str(card_number or "").strip() and not str(patient_name or "").strip():
            result["status"] = "FAILED"
            result["errors"].append(
                "Carteirinha e nome do beneficiário vazios: informe ao menos um identificador."
            )
            return result

        if self.dry_run:
            result["status"] = "DRY_RUN"
            result["message"] = (
                f"[DRY RUN] Emitiria guia para {patient_name} (cartão {card_number}) "
                f"em {event_date} {event_time}, TUSS {codes}, CBO {cbo}, CID {cid or self.default_cid}."
            )
            return result

        if reuse_existing:
            existing = await self.find_guides_by_patient(patient_name)
            today = datetime.now().strftime("%d/%m/%Y")
            candidates = [g for g in existing if g.get("date", "").startswith(today)]
            for candidate in reversed(candidates):
                auth = candidate.get("authorization", "")
                if not auth:
                    continue
                try:
                    await self.open_guide(auth)
                    parsed = parse_authorization_result(await self._body_text())
                    if parsed["status"] == "AUTHORIZED":
                        logger.info("Guia existente reutilizada: %s", auth)
                        parsed["reused"] = True
                        if pdf_dest:
                            parsed["pdf_path"] = str(await self.print_guide(auth, pdf_dest))
                        return parsed
                except Exception as exc:
                    logger.debug("Falha ao reutilizar guia %s: %s", auth, exc)

        known: set[str] | None = None  # as guias que já existiam; depois de abrir a nova, serve para achar a que foi criada
        opened = False
        try:
            if package_month:  # terapia do mês (ex.: psicologia): a guia do mês que já existe só é acompanhada
                month_guide = await self._month_guide(patient_name, package_month, session_code)
                if month_guide:
                    found = await self.fetch_guide(month_guide["authorization"], pdf_dest)
                    found["steps"] = [f"A guia de {package_month[5:]}/{package_month[:4]} já existe no Saúde Caixa "
                                      f"({month_guide['authorization']} de {month_guide['date'][:10]}): nada foi enviado", *(found.get("steps") or [])]
                    found.setdefault("errors", [])
                    return found
                if sessions < 1:
                    raise BennerNeedsPersonError("Não sei quantas sessões a paciente tem no mês.")
                quantities = {c: sessions for c in codes}
                result["steps"].append(f"Pacote de {package_month[5:]}/{package_month[:4]}: {sessions} sessões ({', '.join(codes)})")
            if order_pdf:
                self._check_pdf(Path(order_pdf), order_date)
            if guide_check and not package_month:
                known, mine = await self._before_request(guide_check, patient_name, codes, result["steps"])
                if mine:
                    dest = Path(pdf_dest) if pdf_dest else self.downloads_dir / "guias" / f"guia_{mine}.pdf"
                    found = await self.fetch_guide(mine, dest)
                    return {**result, **found, "steps": [*result["steps"], f"Usada a guia {mine}, que a paciente já tinha: nada foi enviado"]}
                await self._still_none(known, patient_name)
            elif order_pdf:
                await self._check_before_order(Path(order_pdf), patient_name, order_date, codes)
                result["steps"].append("Sem guia recente da paciente no Saúde Caixa; PDF do pedido conferido")
            else:
                await self._check_recent_guides(patient_name, datetime.now().date() - timedelta(days=GUIA_RECENTE_DIAS), codes)
                result["steps"].append(f"Sem guia da paciente no Saúde Caixa nos últimos {GUIA_RECENTE_DIAS} dias")
            await self._open_new_guide()
            opened = True
            result["steps"].append("Nova guia aberta")

            await self._fill_header(
                card_number=card_number,
                patient_name=patient_name,
                cbo=cbo,
                appointment_type=appointment_type,
                cid=cid,
                exact=bool(order_pdf),
            )
            result["steps"].append("Cabeçalho preenchido")

            await self._save_header()
            result["steps"].append("Cabeçalho salvo")

            for code in codes:
                qty = int((quantities or {}).get(code) or quantity or 1)
                await self._insert_event(
                    tuss_code=code,
                    event_date=event_date,
                    event_time=event_time,
                    quantity=qty,
                    exact=bool(order_pdf),
                )
                result["steps"].append(f"Evento {code} inserido" + (f" (quantidade {qty})" if qty > 1 else ""))

            if order_pdf:
                await self._attach_order(Path(order_pdf))
                result["steps"].append("Pedido médico anexado como SOLICITAÇÃO MÉDICA")

            parsed = await self._validate()
            result.update(parsed)
            if self.on_number and parsed.get("status") in ("AUTHORIZED", "IN_ANALYSIS") and parsed.get("guide_number"):
                self.on_number(parsed["guide_number"])  # guarda já: se algo falhar daqui em diante, o número não se perde
            if order_pdf or len(codes) > 1:
                parsed = await self._confirm_answer(parsed)
                result.update(parsed)
            result["steps"].append(f"Validação: {parsed.get('status')}")
            result.update(await self._print_for_igut(parsed))

            if parsed.get("status") == "AUTHORIZED" and parsed.get("authorization"):
                dest = Path(pdf_dest) if pdf_dest else (
                    self.downloads_dir
                    / "guias"
                    / f"guia_{parsed['authorization']}.pdf"
                )
                try:
                    result["pdf_path"] = str(await self.print_guide(parsed["authorization"], dest))
                    result["steps"].append("PDF baixado")
                except Exception as exc:
                    msg = f"Guia autorizada, mas falhou ao baixar PDF: {exc}"
                    logger.warning(msg)
                    result["errors"].append(msg)
            elif parsed.get("status") == "DENIED":
                result["denial_reason"] = parsed.get("denial_reason") or "Guia negada pelo portal."
        except BennerNeedsPersonError as exc:
            result["status"] = "NEEDS_PERSON"
            result["denial_reason"] = str(exc)
            result["errors"].append(str(exc))
            result["screenshot_path"] = await self._screenshot("benner_precisa_de_alguem")
        except BennerPortalInstabilityError as exc:
            logger.exception("Instabilidade de portal detectada no Benner WES")
            result["status"] = "FAILED"
            result["portal_unstable"] = True
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            result["screenshot_path"] = await self._screenshot("instabilidade_benner")
            try:
                result["body_excerpt"] = (await self._body_text())[:1500]
            except Exception:
                pass
        except Exception as exc:
            logger.exception("Erro ao emitir guia no Benner WES")
            result["status"] = "FAILED"
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            result["screenshot_path"] = await self._screenshot("erro_benner")
            try:
                result["body_excerpt"] = (await self._body_text())[:1500]
            except Exception:
                pass
            if opened and known is not None:
                try:
                    sent = await self._find_sent(known, patient_name)
                except Exception as again:  # noqa: BLE001 - o portal continua fora: na próxima vez, a conferência acha a guia
                    logger.warning("Não deu para procurar a guia do envio que falhou: %s", again)
                    sent = {"status": "NEEDS_PERSON", "denial_reason": "O envio ao Saúde Caixa falhou no meio e o portal não deixou ver se a guia foi criada. "
                            "Confira no portal antes de pedir de novo."}
                if sent:
                    result.update(sent)
        return result

    # ------------------------------------------------------------------
    # Cancelamento
    # ------------------------------------------------------------------

    async def _find_in_cancel_list(self, authorization: str) -> str:
        """O link da guia na tela Cancelamento, que só mostra as que ainda podem ser canceladas. Vazio se não está lá."""
        await self._open_sp_sadt_menu()
        cancel_href = await self._benner.evaluate(
            """() => [...document.querySelectorAll('a')]
                .filter(a => (a.innerText||'').trim() === 'Cancelamento')
                .map(a => a.getAttribute('href') || '')[0] || ''"""
        )
        if not cancel_href:
            raise BennerWesError("Menu 'Cancelamento' não encontrado.")
        await self._benner.goto(BENNER_BASE + cancel_href, wait_until="commit", timeout=90_000)
        await self._wait(8)
        field = self._benner.locator("input[name=srch]").first
        await field.fill(authorization)
        await field.press("Enter")
        await self._wait(8)
        return await self._benner.evaluate(
            """(auth) => {
                const tr = [...document.querySelectorAll('tr')].find(tr => {
                    const tds = [...tr.querySelectorAll(':scope > td')];
                    return tds.some(td => (td.innerText||'').trim() === auth);
                });
                return tr ? (tr.querySelector('a')?.getAttribute('href') || '') : '';
            }""",
            authorization,
        )

    async def cancel_guide(self, authorization: str) -> dict[str, Any]:
        """Cancela uma guia na tela Cancelamento do Benner WES."""
        result: dict[str, Any] = {"status": "FAILED", "authorization": authorization}
        if self.dry_run:
            result["status"] = "DRY_RUN"
            result["message"] = f"[DRY RUN] Cancelaria a guia {authorization}."
            return result

        try:
            href = await self._find_in_cancel_list(authorization)
            if not href:
                raise BennerWesError(f"Guia {authorization} não encontrada para cancelamento.")
            await self._benner.goto(BENNER_BASE + href, wait_until="commit", timeout=60_000)
            await self._wait(5)
            # São dois passos: "Cancelar Guia" (só na finalizada) e depois "Cancelar Autorização". O portal diz "Cancelamento
            # efetuado com sucesso" já no primeiro, com a autorização ainda valendo (caso real, 29/12/2026).
            clicked = await self._click_link_exact("Cancelar Guia")
            if clicked:
                await self._wait(8)
            if not await self._click_link_exact("Cancelar Autorização"):
                raise BennerWesError(
                    "Cancelei a guia, mas não achei 'Cancelar Autorização': a autorização continua valendo." if clicked
                    else "Não achei o botão de cancelar nesta guia."
                )
            await self._wait(8)
            body = await self._body_text()
            # A prova é a guia sair da tela Cancelamento. "Cancelada" não serve: está no menu do portal em toda página.
            if "Cancelamento efetuado com sucesso" in body and not await self._find_in_cancel_list(authorization):
                result["status"] = "CANCELLED"
                result["message"] = "Cancelamento efetuado com sucesso."
            else:
                result["errors"] = [body[:500]]
        except Exception as exc:
            logger.exception("Erro ao cancelar guia %s", authorization)
            result["errors"] = [f"{type(exc).__name__}: {exc}"]
        return result
