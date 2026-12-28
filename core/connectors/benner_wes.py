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
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BENNER_BASE = "https://credenciadosaude.caixa.gov.br/"
DEFAULT_AMHP_URL = "https://portal.amhp.com.br/"
DEFAULT_SAUDE_CAIXA_URL = "https://portal.amhp.com.br/faturamento/convenios/25163"
DEFAULT_CID = ""  # CID é opcional em consultas no Saúde Caixa (regra TISS/ANS)
DEFAULT_CBO = "225250"
MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024  # Limite Saúde Caixa / AMHP-DF: 3 MB
ALLOWED_ATTACHMENT_EXTS = {".pdf", ".jpg", ".jpeg", ".png"}


def validate_benner_attachment(file_path: str | Path) -> Path:
    """Valida arquivo de pedido médico antes do upload no Saúde Caixa (Benner WES)."""
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        raise BennerWesError(f"Arquivo de pedido médico não encontrado: {path}")
    ext = path.suffix.lower()
    if ext not in ALLOWED_ATTACHMENT_EXTS:
        raise BennerWesError(
            f"Extensão '{ext}' não suportada pelo Saúde Caixa (use PDF, JPG ou PNG)."
        )
    size = path.stat().st_size
    if size <= 0:
        raise BennerWesError(f"Arquivo de pedido médico está vazio: {path}")
    if size > MAX_ATTACHMENT_BYTES:
        mb = size / (1024 * 1024)
        raise BennerWesError(
            f"Pedido médico ({mb:.2f} MB) excede o limite de 3 MB do portal Saúde Caixa."
        )
    return path


class BennerWesError(RuntimeError):
    """Erro genérico no fluxo do Benner WES."""


class BennerLookupError(BennerWesError):
    """Um popup de pesquisa não retornou o resultado esperado."""


class BennerPortalInstabilityError(BennerWesError):
    """Portal do convênio/WAF retornou erro de instabilidade (400/502/503/504/Azion)."""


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
    if "AUTORIZADO" in events_norm:
        event_situation = "Autorizado"
    elif "EM ANALISE" in events_norm:
        event_situation = "Em análise"
    elif "NEGADO" in events_norm:
        event_situation = "Negado"
    elif "CANCELADO" in events_norm:
        event_situation = "Cancelado"

    upper = _norm(text)
    guide_norm = _norm(situation.group(1) if situation else "")
    if "OPERACAO CONCLUIDA: AUTORIZADA" in upper or "AUTORIZADA." in upper:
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

    denial_reason = ""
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
        "status": status,
        "denial_reason": denial_reason,
    }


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

    async def _popup_search(self, popup: Any, term: str) -> None:
        field = popup.locator("input[name=srch]").first
        if await field.count():
            await field.fill(str(term))
            await popup.locator("input[type=image]").first.click()
            await popup.wait_for_timeout(1800)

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
            async with popup.expect_event("close", timeout=4_000):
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
            await self._popup_search(popup, search)
        chosen = await self._popup_pick(
            popup,
            contains=contains,
            startswith=startswith,
            exact=exact,
            require_match=require_match,
        )
        logger.info("Lookup %s -> %s", label or button_id, chosen)
        return chosen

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
        await self._benner.goto(BENNER_BASE + href, wait_until="commit", timeout=90_000)
        await self._wait(10)

    async def _search_guia_list(self, term: str) -> None:
        field = self._benner.locator("input[name=srch]").first
        await field.fill(term)
        await field.press("Enter")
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
        """Lista guias do paciente na tela "SP/SADT Solicitadas"."""
        await self._goto_guia_list()
        await self._search_guia_list(patient_name)
        rows = await self._benner.evaluate(
            """(name) => [...document.querySelectorAll('tr')].map(tr => {
                const tds = [...tr.querySelectorAll(':scope > td')];
                const texts = tds.map(td => (td.innerText||'').replace(/\\s+/g,' ').trim());
                return {cls: tr.className, texts};
            }).filter(r => r.texts.some(t => t.includes(name)) && r.texts.length >= 3)""",
            patient_name,
        )
        result: list[dict[str, str]] = []
        for row in rows:
            texts = [t for t in row.get("texts", []) if t]
            if len(texts) >= 4 and texts[0].isdigit():
                result.append(
                    {
                        "authorization": texts[0],
                        "guide_number": texts[1],
                        "date": texts[2],
                        "patient_name": texts[3],
                    }
                )
        return result

    async def open_guide(self, authorization: str) -> None:
        """Abre o detalhe de uma guia pela autorização."""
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

    async def fetch_guide(
        self,
        authorization: str,
        pdf_dest: str | Path | None = None,
    ) -> dict[str, Any]:
        """Abre uma guia existente, lê os dados e (opcionalmente) baixa o PDF.

        Operação somente-leitura no portal; serve para reaproveitar uma guia já
        autorizada sem criar duplicidade.
        """
        await self.open_guide(authorization)
        parsed = parse_authorization_result(await self._body_text())
        parsed["authorization"] = parsed.get("authorization") or authorization
        parsed["guide_number"] = parsed.get("guide_number") or authorization
        if pdf_dest and parsed.get("status") == "AUTHORIZED":
            parsed["pdf_path"] = str(await self._download_print(authorization, pdf_dest))
        return parsed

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
    ) -> None:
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
            except BennerLookupError as exc:
                logger.warning(
                    "Lookup BENEFICIÁRIO pela carteirinha '%s' não bateu com '%s' (%s). Tentando fallback pelo nome...",
                    card_clean,
                    patient_name,
                    exc,
                )
        if not beneficiario_found:
            if not (patient_name or "").strip():
                raise BennerLookupError("Beneficiário não localizado: carteirinha e nome vazios.")
            await self._lookup(
                "BENEFICIARIO_btn",
                search=patient_name.strip(),
                contains=patient_name.strip(),
                label="BENEFICIÁRIO (fallback nome)",
                require_match=True,
            )
        await self._lookup(
            "CBOSSOLICITANTE_btn",
            search=cbo or DEFAULT_CBO,
            label="CBO",
        )
        await self._lookup(
            "TIPOATENDIMENTO_btn",
            exact=appointment_type or "Consulta",
            label="TIPO DE ATENDIMENTO",
        )
        effective_cid = (cid or self.default_cid or "").strip()
        if effective_cid:
            await self._lookup(
                "CID_btn",
                search=effective_cid,
                label="CID",
            )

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
    ) -> None:
        if not await self._click_link_exact("Inserir eventos"):
            await self._check_portal_instability("abrir Inserir eventos")
            raise BennerWesError("Link 'Inserir eventos' não encontrado.")
        await self._wait(3)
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
        # Depois de salvar o evento, a guia volta para o modo de edição.
        await self._wait_for_link("Validar", timeout_ms=20_000)

    async def _upload_file_to_anexo_field(self, file_path: Path) -> None:
        """Anexa o arquivo no campo Anexo do Benner WES (input direto, filechooser ou popup/iframe)."""
        # 1. Input[type=file] já presente no DOM principal
        direct_input = self._benner.locator('input[type="file"]').first
        if await direct_input.count():
            await direct_input.set_input_files(str(file_path))
            await self._wait(1.5)
            return

        anexo_btn = self._benner.locator("#ANEXO_btn, img[title*='Procurar arquivo' i]").first
        if not await anexo_btn.count():
            raise BennerWesError("Botão de anexo (#ANEXO_btn / Procurar arquivo) não encontrado.")

        # 2. Tenta FileChooser nativo ao clicar em #ANEXO_btn
        try:
            async with self._benner.expect_file_chooser(timeout=6_000) as fc_info:
                await anexo_btn.click(timeout=self.timeout_ms)
            file_chooser = await fc_info.value
            await file_chooser.set_files(str(file_path))
            await self._wait(2.0)
            return
        except Exception:
            pass

        # 3. Se abriu iframe/modal na mesma página ou nova aba popup após o clique
        await self._wait(1.5)
        for frame in self._benner.frames:
            f_input = frame.locator('input[type="file"]').first
            if await f_input.count():
                await f_input.set_input_files(str(file_path))
                await self._wait(1.2)
                submit = frame.locator(
                    'input[type="submit"], button[type="submit"], a:has-text("Enviar"), a:has-text("Confirmar"), a:has-text("OK")'
                ).first
                if await submit.count():
                    try:
                        await submit.click(timeout=10_000)
                    except Exception:
                        pass
                await self._wait(2.0)
                return

        for page in list(self._context.pages):
            if page is self._benner or page is self._amhp or page.is_closed():
                continue
            p_input = page.locator('input[type="file"]').first
            if await p_input.count():
                await p_input.set_input_files(str(file_path))
                await page.wait_for_timeout(1200)
                submit = page.locator(
                    'input[type="submit"], button[type="submit"], a:has-text("Enviar"), a:has-text("Confirmar"), a:has-text("OK")'
                ).first
                if await submit.count():
                    try:
                        await submit.click(timeout=10_000)
                    except Exception:
                        pass
                await self._wait(2.0)
                return

        raise BennerWesError(
            "Não foi possível anexar o arquivo no campo Anexo (#ANEXO_btn não abriu filechooser nem input[type=file])."
        )

    async def attach_medical_order(
        self,
        pdf_path: str | Path,
        *,
        document_type_query: str = "SOLICITACAO",
    ) -> dict[str, Any]:
        """Anexa o PDF do pedido médico na guia atual via 'Inserir anexos' do Benner WES."""
        file_path = validate_benner_attachment(pdf_path)

        if not await self._click_link_exact("Inserir anexos"):
            return {
                "attached": False,
                "skipped_reason": "Link 'Inserir anexos' não disponível na tela atual.",
            }
        await self._wait(3.5)
        await self._check_portal_instability("abrir Inserir anexos")

        chosen_type = ""
        tipo_btn = self._benner.locator("#TIPODOCUMENTO_btn").first
        if await tipo_btn.count():
            try:
                chosen_type = await self._lookup(
                    "TIPODOCUMENTO_btn",
                    search=document_type_query,
                    contains="SOLICITACAO",
                    label="TIPO DO DOCUMENTO",
                    require_match=False,
                )
            except BennerLookupError:
                chosen_type = await self._lookup(
                    "TIPODOCUMENTO_btn",
                    search="PEDIDO",
                    contains="PEDIDO",
                    label="TIPO DO DOCUMENTO (fallback)",
                    require_match=False,
                )

        await self._upload_file_to_anexo_field(file_path)

        if not await self._click_link_exact("Salvar"):
            await self._check_portal_instability("salvar anexo do pedido médico")
            raise BennerWesError("Link 'Salvar' da tela Inserir anexos não encontrado.")
        await self._wait(4)
        await self._check_portal_instability("após salvar anexo do pedido médico")

        logger.info(
            "Pedido médico '%s' anexado no Saúde Caixa (Tipo=%s).",
            file_path.name,
            chosen_type or document_type_query,
        )
        return {
            "attached": True,
            "file_name": file_path.name,
            "document_type": chosen_type or document_type_query,
        }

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
        medical_order_pdf_path: str | Path | None = None,
        reuse_existing: bool = False,
    ) -> dict[str, Any]:
        """Emite (ou reutiliza) uma guia de consulta/SP-SADT no Saúde Caixa.

        Quando ``medical_order_pdf_path`` é informado, anexa automaticamente o
        PDF do pedido médico via ``Inserir anexos`` (Tipo = SOLICITAÇÃO MÉDICA).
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
            "medical_order_attached": False,
            "steps": [],
            "errors": [],
        }

        validated_order_pdf: Path | None = None
        if medical_order_pdf_path:
            validated_order_pdf = validate_benner_attachment(medical_order_pdf_path)

        if not str(card_number or "").strip() and not str(patient_name or "").strip():
            result["status"] = "FAILED"
            result["errors"].append(
                "Carteirinha e nome do beneficiário vazios: informe ao menos um identificador."
            )
            return result

        if self.dry_run:
            result["status"] = "DRY_RUN"
            anexo_msg = f", anexo={validated_order_pdf.name}" if validated_order_pdf else ""
            result["message"] = (
                f"[DRY RUN] Emitiria guia para {patient_name} (cartão {card_number}) "
                f"em {event_date} {event_time}, TUSS {codes}, CBO {cbo}, CID {cid or self.default_cid}{anexo_msg}."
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

        try:
            await self._open_new_guide()
            result["steps"].append("Nova guia aberta")

            await self._fill_header(
                card_number=card_number,
                patient_name=patient_name,
                cbo=cbo,
                appointment_type=appointment_type,
                cid=cid,
            )
            result["steps"].append("Cabeçalho preenchido")

            await self._save_header()
            result["steps"].append("Cabeçalho salvo")

            for code in codes:
                await self._insert_event(
                    tuss_code=code,
                    event_date=event_date,
                    event_time=event_time,
                    quantity=quantity,
                )
                result["steps"].append(f"Evento {code} inserido")

            pending_attachment = False
            if validated_order_pdf is not None:
                att = await self.attach_medical_order(validated_order_pdf)
                if att.get("attached"):
                    result["medical_order_attached"] = True
                    result["steps"].append(
                        f"Pedido médico anexado ({validated_order_pdf.name} — {att.get('document_type')})"
                    )
                else:
                    pending_attachment = True

            parsed = await self._validate()
            result.update(parsed)
            result["steps"].append(f"Validação: {parsed.get('status')}")

            # Fallback: em alguns cenários do Benner WES, 'Inserir anexos' só aparece
            # após Validar (quando a guia entra em Aguardando Documentação / Em Análise).
            if pending_attachment and validated_order_pdf is not None:
                att_after = await self.attach_medical_order(validated_order_pdf)
                if att_after.get("attached"):
                    result["medical_order_attached"] = True
                    result["steps"].append(
                        f"Pedido médico anexado pós-validação ({validated_order_pdf.name})"
                    )
                else:
                    result["steps"].append(
                        f"Aviso: pedido médico não anexado ({att_after.get('skipped_reason')})"
                    )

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
        return result

    # ------------------------------------------------------------------
    # Cancelamento
    # ------------------------------------------------------------------

    async def cancel_guide(self, authorization: str) -> dict[str, Any]:
        """Cancela uma guia na tela Cancelamento do Benner WES."""
        result: dict[str, Any] = {"status": "FAILED", "authorization": authorization}
        if self.dry_run:
            result["status"] = "DRY_RUN"
            result["message"] = f"[DRY RUN] Cancelaria a guia {authorization}."
            return result

        try:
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
                raise BennerWesError(f"Guia {authorization} não encontrada para cancelamento.")
            await self._benner.goto(BENNER_BASE + href, wait_until="commit", timeout=60_000)
            await self._wait(5)
            if not await self._click_link_exact("Cancelar Autorização"):
                raise BennerWesError("Link 'Cancelar Autorização' não encontrado.")
            await self._wait(8)
            body = await self._body_text()
            if "Cancelamento efetuado com sucesso" in body or "Cancelada" in body:
                result["status"] = "CANCELLED"
                result["message"] = "Cancelamento efetuado com sucesso."
            else:
                result["errors"] = [body[:500]]
        except Exception as exc:
            logger.exception("Erro ao cancelar guia %s", authorization)
            result["errors"] = [f"{type(exc).__name__}: {exc}"]
        return result
