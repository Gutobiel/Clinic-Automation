"""Varredura e emissão automática de pedidos médicos no iGUT Web.

Fluxo oficial da Clínica Nova Gesta (validado por print do Prontuário e vídeo
do fluxo do Dr. Marcondes Carneiro Leite Junior):

1. Varredura no Prontuário do paciente (abas `Exames`, `Relatorios/Laudos` e
   `Arquivos`):
   - Pesquisa o paciente por CPF ou Nome na aba superior `Prontuário`.
   - Inspeciona os registros existentes e valida se há pedido compatível com
     idade <= 30 dias em relação à data de referência.
   - Se encontrar um pedido válido, baixa o PDF e retorna sem emitir um novo.

2. Emissão 100% automática de novo pedido médico (quando ausente ou > 30 dias):
   - Autentica no iGUT usando a sessão dedicada do médico emissor
     (`IGUT_DOCTOR_USER`, ex.: `marcondes.junior` / Dr. Marcondes).
   - Acessa `Emergência` (Atendimento de Emergência) -> `Buscar paciente...` ->
     seleciona paciente -> `+ Consulta` -> escolhe Unidade (`Unidade Asa Norte`
     por padrão) -> `ENVIAR` -> se houver consulta em aberto, clica em
     `CONTINUAR CONSULTA`.
   - Abre a aba `Exames`, escolhe convênio + caráter `ELETIVA`, seleciona o
     exame no Select2 pesquisável (ou preenche `Outros Exames` para consultas
     especializadas/sessões/procedimentos não listados), salva e baixa o PDF.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped.upper()).strip()


def parse_igut_date(raw: str | None) -> date | None:
    """Interpreta datas no formato iGUT, incluindo dias/meses sem zero à esquerda (ex.: `10/3/2022`, `7/3/2022`)."""
    if not raw:
        return None
    s = str(raw).strip()
    # YYYY-MM-DD (com eventual horário)
    m_iso = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    # D/M/YYYY ou DD/MM/YYYY
    m_br = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m_br:
        try:
            return date(int(m_br.group(3)), int(m_br.group(2)), int(m_br.group(1)))
        except ValueError:
            return None
    return None


def is_order_within_validity(
    order_date: date | None,
    reference_date: date,
    max_age_days: int = 30,
) -> tuple[bool, int | None]:
    """Valida se o pedido médico está dentro da janela de 30 dias (0 <= idade <= max_age_days)."""
    if order_date is None:
        return False, None
    age_days = (reference_date - order_date).days
    if age_days < 0:
        # Pedido datado no futuro (ex.: data alternativa/erro de digitação) — aceita apenas se <= 1 dia por fuso
        return (age_days >= -1), age_days
    return (age_days <= max_age_days), age_days


def _tokenize_meaningful(text: str) -> set[str]:
    stopwords = {
        "DE", "DA", "DO", "DOS", "DAS", "E", "OU", "PARA", "COM", "SEM", "POR",
        "EM", "NO", "NA", "NOS", "NAS", "CONSULTA", "AMBULATORIAL", "EXAME",
        "PEDIDO", "MEDICO", "SOLICITACAO", "GUIA", "UNIDADE", "ASA", "NORTE", "SUL",
    }
    tokens = {t for t in re.findall(r"[A-Z0-9]{3,}", _norm(text)) if t not in stopwords}
    return tokens


def score_order_relevance(
    record: dict[str, Any],
    *,
    procedure_name: str = "",
    specialty: str = "",
    procedure_codes: list[str] | None = None,
) -> int:
    """Pontua a compatibilidade de um registro encontrado no prontuário com o procedimento agendado."""
    haystack = _norm(
        " ".join(
            str(record.get(k) or "")
            for k in ("title", "tipo", "description", "file_name", "text", "tab")
        )
    )
    if not haystack:
        return 0

    score = 0
    tab = _norm(record.get("tab"))
    if "EXAME" in tab:
        score += 3
    elif "RELATORIO" in tab or "LAUDO" in tab:
        score += 2
    elif "ARQUIVO" in tab:
        score += 1

    # Penaliza documentos claramente de autorização/guia antiga (não são pedido médico)
    if any(k in haystack for k in ("AUT CONSULTA", "AUT EXAME", "AUT TRIAGEM", "GUIA AUTORIZADA", "NOTA FISCAL")):
        return -10

    if any(k in haystack for k in ("PEDIDO", "SOLICITACAO", "ENCAMINHAMENTO", "REQUISICAO")):
        score += 4

    for code in procedure_codes or []:
        c = str(code).strip()
        if c and c in haystack:
            score += 10

    target_tokens = _tokenize_meaningful(f"{procedure_name} {specialty}")
    hay_tokens = _tokenize_meaningful(haystack)
    overlap = target_tokens.intersection(hay_tokens)
    score += len(overlap) * 5

    return score


@dataclass
class MedicalOrderRecord:
    tab: str
    record_id: str = ""
    title: str = ""
    order_date: date | None = None
    raw_date: str = ""
    doctor_name: str = ""
    download_url: str = ""
    row_index: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class MedicalOrderLookupResult:
    found: bool
    source: str = ""  # "igut_exames" | "igut_relatorios" | "igut_arquivos" | "issued_auto" | ""
    tab: str = ""
    record_id: str = ""
    title: str = ""
    order_date: str | None = None  # YYYY-MM-DD
    age_days: int | None = None
    doctor_name: str = ""
    pdf_local_path: str | None = None
    screenshot_path: str | None = None
    video_path: str | None = None
    patient_id: str | None = None
    extracted_card_number: str | None = None
    expired_orders_found: list[dict[str, Any]] = field(default_factory=list)
    session_expired: bool = False
    issued_automatically: bool = False
    dry_run: bool = False
    error: str | None = None
    steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "source": self.source,
            "tab": self.tab,
            "record_id": self.record_id,
            "title": self.title,
            "order_date": self.order_date,
            "age_days": self.age_days,
            "doctor_name": self.doctor_name,
            "pdf_local_path": self.pdf_local_path,
            "screenshot_path": self.screenshot_path,
            "video_path": self.video_path,
            "patient_id": self.patient_id,
            "extracted_card_number": self.extracted_card_number,
            "expired_orders_found": self.expired_orders_found,
            "session_expired": self.session_expired,
            "issued_automatically": self.issued_automatically,
            "dry_run": self.dry_run,
            "error": self.error,
            "steps": self.steps,
        }


def select_best_valid_order(
    records: list[dict[str, Any]],
    *,
    procedure_name: str = "",
    specialty: str = "",
    procedure_codes: list[str] | None = None,
    reference_date: date | None = None,
    max_age_days: int = 30,
) -> MedicalOrderLookupResult:
    """Seleciona o melhor pedido médico válido (<= max_age_days) dentre os registros das abas do prontuário."""
    ref = reference_date or date.today()
    valid_candidates: list[tuple[int, date, int, dict[str, Any]]] = []
    expired_orders: list[dict[str, Any]] = []

    for rec in records:
        relevance = score_order_relevance(
            rec,
            procedure_name=procedure_name,
            specialty=specialty,
            procedure_codes=procedure_codes,
        )
        if relevance < 0:
            continue

        raw_date = str(rec.get("raw_date") or rec.get("date") or rec.get("data") or "")
        parsed = rec.get("order_date") if isinstance(rec.get("order_date"), date) else parse_igut_date(raw_date)
        is_valid, age_days = is_order_within_validity(parsed, ref, max_age_days=max_age_days)

        if is_valid and parsed is not None:
            valid_candidates.append((relevance, parsed, age_days or 0, rec))
        elif parsed is not None and age_days is not None and age_days > max_age_days:
            expired_orders.append(
                {
                    "tab": rec.get("tab", ""),
                    "record_id": str(rec.get("record_id") or rec.get("id") or ""),
                    "title": str(rec.get("title") or rec.get("tipo") or ""),
                    "date": parsed.isoformat(),
                    "age_days": age_days,
                    "doctor_name": str(rec.get("doctor_name") or rec.get("medico") or ""),
                }
            )

    if not valid_candidates:
        return MedicalOrderLookupResult(
            found=False,
            expired_orders_found=expired_orders,
        )

    # Ordena: maior relevância -> data mais recente
    valid_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, best_date, best_age, best = valid_candidates[0]
    tab_raw = str(best.get("tab") or "Exames")
    tab_norm = _norm(tab_raw)
    if "RELATORIO" in tab_norm or "LAUDO" in tab_norm:
        source = "igut_relatorios"
    elif "ARQUIVO" in tab_norm:
        source = "igut_arquivos"
    else:
        source = "igut_exames"

    return MedicalOrderLookupResult(
        found=True,
        source=source,
        tab=tab_raw,
        record_id=str(best.get("record_id") or best.get("id") or ""),
        title=str(best.get("title") or best.get("tipo") or ""),
        order_date=best_date.isoformat(),
        age_days=best_age,
        doctor_name=str(best.get("doctor_name") or best.get("medico") or ""),
        pdf_local_path=str(best.get("download_href") or "") or None,
        expired_orders_found=expired_orders,
    )


def build_order_request_spec(
    *,
    appointment_type: str = "",
    specialty: str = "",
    procedure_codes: list[str] | None = None,
    procedures: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Traduz o agendamento em termo de busca no Select2 da aba Exames + texto fallback para Outros Exames."""
    proc_names: list[str] = []
    for p in procedures or []:
        if isinstance(p, dict):
            n = str(p.get("name") or p.get("nome") or p.get("descricao") or "").strip()
            if n:
                proc_names.append(n)
        elif isinstance(p, str) and p.strip():
            proc_names.append(p.strip())

    clean_appt = (appointment_type or "").strip()
    clean_spec = (specialty or "").strip()
    codes_str = ", ".join(str(c).strip() for c in (procedure_codes or []) if str(c).strip())

    search_term = proc_names[0] if proc_names else clean_appt or clean_spec or "Consulta Especializada"
    # Para consultas especializadas / terapias (Nutrição, Fisio, Fono, Psico), descreve encaminhamento claro
    spec_norm = _norm(clean_spec)
    appt_norm = _norm(clean_appt)
    if any(k in spec_norm for k in ("NUTRI", "FONO", "FISIO", "PSICO")) and not proc_names:
        outros_text = f"Solicitação / Encaminhamento para {clean_appt or 'Consulta'} - {clean_spec}"
    else:
        all_names = "; ".join(proc_names) if proc_names else (clean_appt or clean_spec or "Procedimento")
        outros_text = all_names

    if codes_str:
        outros_text = f"{outros_text} (TUSS: {codes_str})"

    obs_text = (
        f"Pedido médico emitido automaticamente para autorização de convênio. "
        f"Especialidade: {clean_spec or 'Ginecologia e Obstetrícia'}. "
        f"Procedimento: {outros_text}."
    )
    return {
        "search_term": search_term,
        "outros_exames_text": outros_text,
        "obs_text": obs_text,
    }


class IgutMedicalOrderClient:
    """Cliente Playwright dedicado à varredura de pedidos no Prontuário e emissão pelo usuário do médico."""

    def __init__(
        self,
        *,
        base_url: str = "https://novagesta.igutclinicas.com.br",
        admin_storage_state_path: str | None = None,
        doctor_storage_state_path: str | None = None,
        doctor_username: str = "",
        doctor_password: str = "",
        doctor_name: str = "MARCONDES CARNEIRO LEITE JUNIOR",
        default_unit: str = "Unidade Asa Norte",
        cdp_url: str | None = None,
        doctor_cdp_url: str | None = None,
        downloads_dir: str = "downloads",
        screenshots_dir: str = "screenshots",
        record_video_dir: str | None = None,
        headless: bool = True,
        slow_mo: int = 200,
        dry_run: bool = False,
        timeout_ms: int = 25_000,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.admin_storage_state_path = admin_storage_state_path
        self.doctor_storage_state_path = doctor_storage_state_path
        self.doctor_username = doctor_username
        self.doctor_password = doctor_password
        self.doctor_name = doctor_name
        self.default_unit = default_unit
        self.cdp_url = cdp_url
        self.doctor_cdp_url = doctor_cdp_url
        self.downloads_dir = Path(downloads_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.record_video_dir = Path(record_video_dir) if record_video_dir else None
        self.headless = headless
        self.slow_mo = slow_mo
        self.dry_run = dry_run
        self.timeout_ms = timeout_ms

    async def _dismiss_popups(self, page: Any) -> None:
        for _ in range(3):
            try:
                opened = await page.evaluate(
                    """() => {
                        const els = document.querySelectorAll('.jconfirm.jconfirm-open .jconfirm-buttons button, .jconfirm.jconfirm-open .jconfirm-closeIcon');
                        els.forEach(b => { try { b.click(); } catch (e) {} });
                        return els.length;
                    }"""
                )
                if not opened:
                    break
            except Exception:
                break
            await asyncio.sleep(0.4)

    async def _open_session(self, *, as_doctor: bool) -> tuple[Any, Any, Any, Any, bool]:
        """Abre Playwright conectado via CDP ou storage_state dedicado (admin ou médico).

        Retorna `(pw, browser, context, page, is_cdp)`.
        """
        from playwright.async_api import async_playwright  # type: ignore[import-not-found]

        pw = await async_playwright().__aenter__()
        cdp = self.doctor_cdp_url if as_doctor else self.cdp_url
        storage_path = self.doctor_storage_state_path if as_doctor else self.admin_storage_state_path

        if cdp:
            browser = await pw.chromium.connect_over_cdp(cdp)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            pages = context.pages
            page = next((p for p in pages if "igutclinicas" in p.url), pages[0] if pages else await context.new_page())
            return pw, browser, context, page, True

        browser = await pw.chromium.launch(headless=self.headless, slow_mo=self.slow_mo)

        ctx_kwargs: dict[str, Any] = {
            "viewport": {"width": 1366, "height": 900},
            "accept_downloads": True,
        }
        if self.record_video_dir:
            self.record_video_dir.mkdir(parents=True, exist_ok=True)
            ctx_kwargs["record_video_dir"] = str(self.record_video_dir)
            ctx_kwargs["record_video_size"] = {"width": 1280, "height": 720}
        if storage_path and Path(storage_path).exists():
            ctx_kwargs["storage_state"] = storage_path
            ua_file = Path(storage_path).with_suffix(".ua.txt")
            if ua_file.exists():
                saved_ua = ua_file.read_text(encoding="utf-8").strip()
                if saved_ua:
                    ctx_kwargs["user_agent"] = saved_ua

        context = await browser.new_context(**ctx_kwargs)
        page = await context.new_page()
        return pw, browser, context, page, False

    async def _close_session(
        self,
        pw: Any,
        browser: Any,
        context: Any,
        *,
        is_cdp: bool,
        storage_path: str | None = None,
        page: Any = None,
    ) -> str | None:
        video_path: str | None = None
        if page is not None and getattr(page, "video", None) is not None:
            try:
                video_path = str(await page.video.path())
            except Exception:
                video_path = None
        if not is_cdp:
            if context and storage_path:
                try:
                    Path(storage_path).parent.mkdir(parents=True, exist_ok=True)
                    await context.storage_state(path=storage_path)
                except Exception:
                    pass
            if context:
                await context.close()
            if browser:
                await browser.close()
        if pw:
            await pw.stop()
        return video_path

    async def _save_screenshot(self, page: Any, prefix: str) -> str | None:
        try:
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self.screenshots_dir / f"{prefix}_{ts}.png"
            await page.screenshot(path=str(path), full_page=False)
            return str(path)
        except Exception:
            return None

    async def _ensure_logged_in(self, page: Any, *, as_doctor: bool) -> bool:
        """Verifica se a sessão salva do iGUT está ativa (não automatiza login protegido por Turnstile)."""
        await page.goto(self.base_url, wait_until="domcontentloaded", timeout=max(self.timeout_ms * 2, 45_000))
        await asyncio.sleep(2.5)
        if "/usuarios/login" in page.url:
            return False
        await self._dismiss_popups(page)
        return True

    async def scan_patient_medical_orders(
        self,
        *,
        patient_name: str,
        patient_cpf: str = "",
        patient_id: str = "",
        procedure_name: str = "",
        specialty: str = "",
        procedure_codes: list[str] | None = None,
        appointment_id: str = "",
        reference_date: date | None = None,
        max_age_days: int = 30,
        search_tabs: list[str] | None = None,
    ) -> MedicalOrderLookupResult:
        """Varre o prontuário do paciente no iGUT nas abas Exames e Relatorios/Laudos (validando <= 30 dias)."""
        tabs_to_scan = search_tabs or ["Exames", "Relatorios/Laudos", "Arquivos"]
        steps: list[str] = []

        # Se não há sessão configurada e não há CDP, retorna rapidamente sem travar o fluxo
        if not self.cdp_url and (not self.admin_storage_state_path or not Path(self.admin_storage_state_path).exists()):
            return MedicalOrderLookupResult(
                found=False,
                session_expired=True,
                error="Sessão admin do iGUT não configurada (storage_state ausente).",
                steps=["Sessão admin iGUT ausente para varredura de prontuário."],
            )

        pw = browser = context = page = None
        is_cdp = False
        result: MedicalOrderLookupResult | None = None
        try:
            pw, browser, context, page, is_cdp = await self._open_session(as_doctor=False)
            logged = await self._ensure_logged_in(page, as_doctor=False)
            if not logged:
                shot = await self._save_screenshot(page, f"igut_admin_expired_{appointment_id or 'scan'}")
                result = MedicalOrderLookupResult(
                    found=False,
                    session_expired=True,
                    screenshot_path=shot,
                    error="Sessão iGUT Web (admin) expirada — necessário renovar sessão.",
                    steps=["Sessão iGUT expirada na varredura de prontuário."],
                )
                return result

            # 1. Abre aba Prontuário (#s3) no menu superior desktop
            prontuario_link = page.locator("a[href='#s3']:visible").first
            if await prontuario_link.count():
                await prontuario_link.click(force=True)
                await asyncio.sleep(1.8)
                await self._dismiss_popups(page)
                steps.append("Aba Prontuário (#s3) aberta no iGUT.")

            # 2. Abre o prontuário do paciente (via carregarProntuario se tivermos ID, ou busca por CPF/Nome)
            opened_prontuario = False
            if patient_id and str(patient_id).strip().isdigit():
                has_fn = await page.evaluate("() => typeof carregarProntuario === 'function'")
                if has_fn:
                    await page.evaluate("(pid) => carregarProntuario(pid)", int(str(patient_id).strip()))
                    await asyncio.sleep(3.0)
                    await self._dismiss_popups(page)
                    opened_prontuario = True
                    steps.append(f"Prontuário ({patient_id}) aberto diretamente via carregarProntuario().")

            if not opened_prontuario:
                cpf_digits = re.sub(r"\D+", "", patient_cpf or "")
                if cpf_digits and await page.locator("#s3 input[placeholder='CPF']").count():
                    inp = page.locator("#s3 input[placeholder='CPF']").first
                    await inp.fill(patient_cpf)
                    await inp.press("Enter")
                    steps.append(f"Busca no Prontuário por CPF ({patient_cpf}).")
                else:
                    inp = page.locator("#s3 input[placeholder='Nome']").first
                    await inp.wait_for(state="visible", timeout=self.timeout_ms)
                    await inp.fill(patient_name)
                    await inp.press("Enter")
                    steps.append(f"Busca no Prontuário por Nome ('{patient_name}').")
                await asyncio.sleep(3.0)

                first_open = page.locator("#s3 table tbody tr a[onclick*='carregarProntuario']").first
                if await first_open.count():
                    await first_open.click(force=True)
                    await asyncio.sleep(3.0)
                    await self._dismiss_popups(page)
                    opened_prontuario = True
                    steps.append(f"Prontuário de '{patient_name}' aberto a partir da tabela.")

            if not opened_prontuario:
                shot = await self._save_screenshot(page, f"igut_prontuario_not_found_{appointment_id or 'scan'}")
                result = MedicalOrderLookupResult(
                    found=False,
                    screenshot_path=shot,
                    error=f"Não foi possível abrir o prontuário de '{patient_name}' no iGUT.",
                    steps=steps,
                )
                return result

            # Extrai Nr. Carteirinha e ID do prontuário
            extracted_card = await page.evaluate(
                """() => {
                    const txt = document.body.innerText || '';
                    const m = txt.match(/Nr\\.?\\s*Carteirinha:?\\s*\\n?\\s*([^\\n]+)/i);
                    const val = m ? m[1].trim() : '';
                    return /n[aã]o informado/i.test(val) ? '' : val;
                }"""
            )
            extracted_pid = await page.evaluate(
                """() => {
                    const txt = document.body.innerText || '';
                    const m = txt.match(/Prontu[aá]rio\\s*\\((\\d+)\\)/i);
                    return m ? m[1] : '';
                }"""
            )

            # 3. Varre as abas oficiais do Prontuário: Exames (#paciente_tabpront_3), Relatorios/Laudos (#paciente_tabpront_6) e Arquivos (#paciente_tabpront_8)
            tab_pane_map = {
                "Exames": "#paciente_tabpront_3",
                "Relatorios/Laudos": "#paciente_tabpront_6",
                "Arquivos": "#paciente_tabpront_8",
            }
            collected_records: list[dict[str, Any]] = []
            for tab_name in tabs_to_scan:
                pane_sel = tab_pane_map.get(tab_name, "")
                tab_locator = (
                    page.locator(f"#s3 a[href='{pane_sel}']:visible").first
                    if pane_sel
                    else page.locator(f"#s3 .nav-tabs a:has-text('{tab_name}'):visible").first
                )
                if not await tab_locator.count():
                    continue
                await tab_locator.click(force=True)
                await asyncio.sleep(1.5)
                steps.append(f"Aba '{tab_name}' inspecionada no prontuário.")

                rows = await page.evaluate(
                    """({tabName, paneSel}) => {
                        const out = [];
                        const activePane = (paneSel && document.querySelector(paneSel)) || document.querySelector('#s3 .tab-pane.active') || document.querySelector('#s3');
                        if (!activePane) return out;
                        const trs = activePane.querySelectorAll('table tbody tr');
                        trs.forEach((tr, idx) => {
                            const text = (tr.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (!text || /nenhum registro|nenhum arquivo|sem registros|no matching/i.test(text)) return;
                            const dateMatch = text.match(/\\b(\\d{1,2}\\/\\d{1,2}\\/\\d{4})\\b/);
                            const pdfLink = tr.querySelector('a[href*="arquivopdf"], a[href*="pdf"], a[title*="PDF"]');
                            const href = pdfLink ? (pdfLink.getAttribute('href') || '') : '';
                            const idMatch = href.match(/arquivopdf\\/(\\d+)/);
                            out.push({
                                tab: tabName,
                                row_index: idx,
                                record_id: idMatch ? idMatch[1] : String(idx + 1),
                                raw_date: dateMatch ? dateMatch[1] : '',
                                title: text.slice(0, 140),
                                text: text,
                                download_href: href,
                            });
                        });
                        return out;
                    }""",
                    {"tabName": tab_name, "paneSel": pane_sel},
                )
                collected_records.extend(rows or [])

            shot = await self._save_screenshot(page, f"igut_scan_{appointment_id or patient_id or 'ok'}")
            selection = select_best_valid_order(
                collected_records,
                procedure_name=procedure_name,
                specialty=specialty,
                procedure_codes=procedure_codes,
                reference_date=reference_date,
                max_age_days=max_age_days,
            )
            selection.patient_id = extracted_pid or (str(patient_id) if patient_id else None)
            selection.extracted_card_number = extracted_card or None
            selection.screenshot_path = shot
            selection.steps = steps

            # 4. Se encontrou pedido válido <= 30 dias, baixa o PDF oficial diretamente via HTTP autenticado
            if selection.found:
                dl_href = selection.pdf_local_path or ""
                selection.pdf_local_path = None
                dest_dir = self.downloads_dir / "pedidos"
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_pdf = dest_dir / f"pedido_igut_{appointment_id or selection.record_id or 'doc'}.pdf"
                downloaded = False
                if dl_href and dl_href.startswith("/"):
                    try:
                        resp = await context.request.get(f"{self.base_url}{dl_href}", timeout=45_000)
                        if resp.ok:
                            body = await resp.body()
                            if body and len(body) > 200:
                                dest_pdf.write_bytes(body)
                                downloaded = True
                    except Exception as dl_exc:
                        logger.warning("Download direto PDF iGUT falhou (%s): %s", dl_href, dl_exc)
                if downloaded:
                    selection.pdf_local_path = str(dest_pdf)
                    selection.steps.append(f"PDF oficial do pedido existente baixado: {dest_pdf.name}")
                else:
                    selection.steps.append("Pedido válido identificado no prontuário dentro dos 30 dias.")

            result = selection
            return result
        except Exception as exc:
            logger.warning("Erro ao varrer prontuário iGUT para '%s': %s", patient_name, exc)
            shot = await self._save_screenshot(page, f"igut_scan_error_{appointment_id or 'err'}") if page else None
            result = MedicalOrderLookupResult(
                found=False,
                screenshot_path=shot,
                error=f"Falha ao varrer prontuário no iGUT: {exc}",
                steps=steps,
            )
            return result
        finally:
            vid = await self._close_session(
                pw, browser, context, is_cdp=is_cdp, storage_path=self.admin_storage_state_path, page=page
            )
            if result is not None and vid:
                result.video_path = vid

    async def _download_order_from_tab(
        self,
        page: Any,
        *,
        tab_name: str,
        record_id: str,
        dest_pdf: Path,
    ) -> bool:
        try:
            tab_locator = page.locator(f"ul.nav-tabs a:has-text('{tab_name}'), a:has-text('{tab_name}')").first
            if await tab_locator.count():
                await tab_locator.click()
                await asyncio.sleep(0.8)

            row = page.locator(f".tab-pane.active table tbody tr:has-text('{record_id}')").first
            if not await row.count():
                row = page.locator("table tbody tr").first
            btn = row.locator("a[href*='pdf'], button[title*='PDF'], button[title*='Baixar'], a.btn-warning, button.btn-warning, a.btn-success, button.btn-success").first
            if not await btn.count():
                return False

            try:
                async with page.expect_download(timeout=12_000) as dl_info:
                    await btn.click()
                dl = await dl_info.value
                await dl.save_as(str(dest_pdf))
                return dest_pdf.exists() and dest_pdf.stat().st_size > 100
            except Exception:
                # Fallback: botão abre nova aba com PDF/impressão
                try:
                    async with page.context.expect_page(timeout=8_000) as new_p_info:
                        await btn.click()
                    pdf_page = await new_p_info.value
                    await pdf_page.wait_for_load_state("load", timeout=10_000)
                    await pdf_page.pdf(path=str(dest_pdf))
                    await pdf_page.close()
                    return dest_pdf.exists() and dest_pdf.stat().st_size > 100
                except Exception:
                    return False
        except Exception:
            return False

    async def issue_medical_order_as_doctor(
        self,
        *,
        patient_name: str,
        patient_cpf: str = "",
        insurance_name: str = "",
        appointment_type: str = "",
        specialty: str = "",
        procedure_codes: list[str] | None = None,
        procedures: list[dict[str, Any]] | None = None,
        unit_name: str = "",
        cid: str = "",
        appointment_id: str = "",
    ) -> MedicalOrderLookupResult:
        """Emite automaticamente um pedido médico no iGUT logado como Dr. Marcondes (fluxo oficial do vídeo)."""
        spec = build_order_request_spec(
            appointment_type=appointment_type,
            specialty=specialty,
            procedure_codes=procedure_codes,
            procedures=procedures,
        )
        steps: list[str] = []
        chosen_unit = unit_name or self.default_unit or "Unidade Asa Norte"

        if self.dry_run:
            steps.append(
                f"[DRY RUN] Emitiria pedido médico como {self.doctor_name} "
                f"(unidade={chosen_unit}, termo='{spec['search_term']}', outros='{spec['outros_exames_text']}')."
            )
            return MedicalOrderLookupResult(
                found=True,
                source="issued_auto",
                tab="Exames",
                title=spec["outros_exames_text"],
                order_date=date.today().isoformat(),
                age_days=0,
                doctor_name=self.doctor_name,
                issued_automatically=True,
                dry_run=True,
                steps=steps,
            )

        pw = browser = context = page = None
        is_cdp = False
        result: MedicalOrderLookupResult | None = None
        try:
            pw, browser, context, page, is_cdp = await self._open_session(as_doctor=True)
            logged = await self._ensure_logged_in(page, as_doctor=True)
            if not logged:
                shot = await self._save_screenshot(page, f"igut_doctor_expired_{appointment_id or 'issue'}")
                result = MedicalOrderLookupResult(
                    found=False,
                    session_expired=True,
                    screenshot_path=shot,
                    error=(
                        f"Sessão do médico ({self.doctor_username or self.doctor_name}) no iGUT expirada — "
                        "renove a sessão do médico."
                    ),
                    steps=["Sessão do médico no iGUT expirada."],
                )
                return result

            # 1. Abre aba Emergência (#s2) no menu superior desktop
            emergencia_btn = page.locator("a[href='#s2']:visible").first
            await emergencia_btn.wait_for(state="visible", timeout=self.timeout_ms)
            await emergencia_btn.click(force=True)
            await asyncio.sleep(2.0)
            await self._dismiss_popups(page)
            steps.append("Tela 'Atendimento de Emergência' (#s2) aberta como Dr. Marcondes.")

            # 2. Preenche '#autocomplete-ajax-pacienteemergencia' — 00:04-00:08 do vídeo
            search_box = page.locator("#autocomplete-ajax-pacienteemergencia").first
            await search_box.wait_for(state="visible", timeout=self.timeout_ms)
            query = (patient_name or "").strip() or re.sub(r"\D+", "", patient_cpf or "")
            await search_box.click(force=True)
            await search_box.fill("")
            await search_box.press_sequentially(query, delay=35)
            await asyncio.sleep(2.2)

            # Seleciona paciente no dropdown autocomplete (prioriza CPF se disponível)
            cpf_digits = re.sub(r"\D+", "", patient_cpf or "")
            dropdown_items = page.locator(".autocomplete-suggestion:visible, ul.ui-autocomplete li:visible")
            item_count = await dropdown_items.count()
            clicked_patient = False
            for idx in range(min(item_count, 10)):
                item = dropdown_items.nth(idx)
                txt = (await item.inner_text()).strip()
                if not txt:
                    continue
                txt_digits = re.sub(r"\D+", "", txt)
                if (cpf_digits and cpf_digits in txt_digits) or (_norm(patient_name) and _norm(patient_name) in _norm(txt)):
                    await item.click(force=True)
                    clicked_patient = True
                    steps.append(f"Paciente selecionado no autocomplete: {txt[:85]}")
                    break
            if not clicked_patient and item_count > 0:
                await dropdown_items.first.click(force=True)
                clicked_patient = True
                steps.append("Primeiro paciente retornado no autocomplete selecionado.")

            if not clicked_patient:
                shot = await self._save_screenshot(page, f"igut_doctor_patient_not_found_{appointment_id}")
                result = MedicalOrderLookupResult(
                    found=False,
                    screenshot_path=shot,
                    error=f"Paciente '{patient_name}' não encontrado no Atendimento de Emergência do iGUT.",
                    steps=steps,
                )
                return result

            await asyncio.sleep(2.5)
            await self._dismiss_popups(page)

            # 3. Clica em '+ Consulta' (consultaAddEmergencia) — 00:11-00:15 do vídeo
            nova_consulta_btn = page.locator("a[onclick*='consultaAddEmergencia']:visible").first
            await nova_consulta_btn.wait_for(state="visible", timeout=self.timeout_ms)
            await nova_consulta_btn.click(force=True)
            await asyncio.sleep(2.0)
            steps.append("Botão '+ Consulta' (consultaAddEmergencia) acionado.")

            # 4. Modal 'Selecione a Unidade' (#select_unidade) -> ENVIAR — 00:16-00:19
            unit_select = page.locator("#select_unidade, .jconfirm.jconfirm-open select").first
            if await unit_select.count():
                try:
                    await unit_select.select_option(label=chosen_unit)
                except Exception:
                    opts = await unit_select.evaluate(
                        "(el) => [...el.options].map(o => ({value: o.value, text: o.text.trim()}))"
                    )
                    match_opt = next((o for o in opts if _norm(chosen_unit) in _norm(o["text"])), None)
                    if match_opt:
                        await unit_select.select_option(value=match_opt["value"])
                enviar_btn = page.locator(".jconfirm.jconfirm-open button:has-text('ENVIAR')").first
                if await enviar_btn.count():
                    await enviar_btn.click(force=True)
                    await asyncio.sleep(2.5)
                    steps.append(f"Unidade '{chosen_unit}' confirmada (ENVIAR).")

            # 5. Modal opcional 'Você tem uma consulta em aberto' -> CONTINUAR CONSULTA — 00:20-00:22
            continuar_btn = page.locator(".jconfirm.jconfirm-open button:has-text('CONTINUAR CONSULTA')").first
            if await continuar_btn.count() and await continuar_btn.is_visible():
                await continuar_btn.click(force=True)
                await asyncio.sleep(4.0)
                steps.append("Modal de consulta em aberto tratado com 'CONTINUAR CONSULTA'.")
            else:
                await asyncio.sleep(3.5)

            await self._dismiss_popups(page)

            # 6. Abre a aba 'Exames' dentro do atendimento — 00:26 do vídeo
            exames_tab = page.locator("a:visible").filter(has_text="Exames").first
            await exames_tab.wait_for(state="visible", timeout=self.timeout_ms)
            await exames_tab.click(force=True)
            await asyncio.sleep(2.5)
            steps.append("Aba 'Exames' aberta no atendimento médico.")

            # Coleta IDs de exames já existentes à esquerda antes de salvar (para identificar o novo ID depois!)
            before_ids: list[str] = await page.evaluate(
                """() => [...document.querySelectorAll('button[onclick*="examestiss/"], a[onclick*="examestiss/"]')]
                    .map(b => {
                        const m = (b.getAttribute('onclick') || '').match(/examestiss\\/(\\d+)/);
                        return m ? m[1] : '';
                    }).filter(Boolean)"""
            )

            # 7. Seleciona convênio (select[name='data[Exame][convenio_id]']:visible) + caráter ELETIVA
            if insurance_name:
                conv_select = page.locator("select[name='data[Exame][convenio_id]']:visible").first
                if await conv_select.count():
                    try:
                        opts = await conv_select.evaluate(
                            "(el) => [...el.options].map(o => ({value: o.value, text: o.text.trim()}))"
                        )
                        ins_norm = _norm(insurance_name)
                        match_conv = next(
                            (o for o in opts if ins_norm and (ins_norm in _norm(o["text"]) or _norm(o["text"]) in ins_norm)),
                            None,
                        )
                        if match_conv:
                            await conv_select.select_option(value=match_conv["value"], timeout=8_000)
                            steps.append(f"Convênio selecionado no pedido: {match_conv['text']}.")
                    except Exception as conv_exc:
                        logger.debug("Convênio não selecionado automaticamente na aba Exames: %s", conv_exc)

            carater_select = page.locator("select[name='data[Exame][caraterdesolicitacao]']:visible, #ExameCaraterdesolicitacao:visible").first
            if await carater_select.count():
                try:
                    await carater_select.select_option(label="ELETIVA", timeout=5_000)
                except Exception:
                    pass

            if cid:
                cid_input = page.locator("input[placeholder*='CID']").first
                if await cid_input.count():
                    await cid_input.fill(cid)

            # 8. Seleciona exame no Select2 (#selectExames) se existir correspondência exata/parcial
            selected_in_select2 = await page.evaluate(
                """(term) => {
                    const sel = document.querySelector('#selectExames');
                    if (!sel) return '';
                    const norm = (s) => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toUpperCase().trim();
                    const t = norm(term);
                    if (!t) return '';
                    let match = [...sel.options].find(o => norm(o.text) === t);
                    if (!match) match = [...sel.options].find(o => norm(o.text).includes(t));
                    if (!match) return '';
                    sel.value = match.value;
                    if (window.jQuery) {
                        window.jQuery(sel).val(match.value).trigger('change');
                    } else {
                        sel.dispatchEvent(new Event('change', {bubbles: true}));
                    }
                    return match.text.trim();
                }""",
                spec["search_term"],
            )
            if selected_in_select2:
                await asyncio.sleep(0.8)
                steps.append(f"Exame selecionado no #selectExames: '{selected_in_select2}'.")

            # 9. Caso não esteja no Select2 (ex.: consulta especializada / procedimento específico), preenche #outroradiologico ('Outros Exames')
            if not selected_in_select2:
                outros_box = page.locator("#outroradiologico").first
                if await outros_box.count():
                    await outros_box.fill(spec["outros_exames_text"])
                    steps.append(f"Preenchido campo 'Outros Exames' (#outroradiologico): {spec['outros_exames_text']}")

            obs_box = page.locator("#exameOBS").first
            if await obs_box.count():
                await obs_box.fill(spec["obs_text"])

            # 10. Clica em '#botaoSalvarConsulta' ('Salvar Exames')
            save_btn = page.locator("#botaoSalvarConsulta").first
            await save_btn.wait_for(state="visible", timeout=self.timeout_ms)
            await save_btn.click(force=True)
            await asyncio.sleep(3.5)
            await self._dismiss_popups(page)
            steps.append("Botão 'Salvar Exames' (#botaoSalvarConsulta) acionado no iGUT.")

            # 11. Identifica o novo ID do pedido gerado na lista lateral e baixa o PDF oficial via /consultas/arquivopdf/<id>/EXAMES
            after_ids: list[str] = await page.evaluate(
                """() => [...document.querySelectorAll('button[onclick*="examestiss/"], a[onclick*="examestiss/"]')]
                    .map(b => {
                        const m = (b.getAttribute('onclick') || '').match(/examestiss\\/(\\d+)/);
                        return m ? m[1] : '';
                    }).filter(Boolean)"""
            )
            new_ids = [i for i in after_ids if i not in before_ids]
            created_record_id = new_ids[0] if new_ids else (after_ids[0] if after_ids else "")

            dest_dir = self.downloads_dir / "pedidos"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_pdf = dest_dir / f"pedido_dr_marcondes_{appointment_id or created_record_id or 'auto'}.pdf"
            pdf_ok = False
            if created_record_id:
                try:
                    resp = await context.request.get(
                        f"{self.base_url}/consultas/arquivopdf/{created_record_id}/EXAMES",
                        timeout=45_000,
                    )
                    if resp.ok:
                        body = await resp.body()
                        if body and len(body) > 200:
                            dest_pdf.write_bytes(body)
                            pdf_ok = True
                except Exception as dl_exc:
                    logger.warning("Download PDF do pedido emitido falhou (id=%s): %s", created_record_id, dl_exc)

            shot = await self._save_screenshot(page, f"pedido_dr_marcondes_{appointment_id or created_record_id or 'auto'}")
            if pdf_ok:
                steps.append(f"PDF oficial do novo pedido #{created_record_id} baixado em {dest_pdf.name}.")
            else:
                steps.append(f"Pedido #{created_record_id or 'novo'} salvo no iGUT; screenshot salvo como evidência.")

            result = MedicalOrderLookupResult(
                found=True,
                source="issued_auto",
                tab="Exames",
                record_id=created_record_id,
                title=selected_in_select2 or spec["outros_exames_text"],
                order_date=date.today().isoformat(),
                age_days=0,
                doctor_name=self.doctor_name,
                pdf_local_path=str(dest_pdf) if pdf_ok else None,
                screenshot_path=shot,
                issued_automatically=True,
                steps=steps,
            )
            return result
        except Exception as exc:
            logger.error("Erro ao emitir pedido médico no iGUT (appt=%s): %s", appointment_id, exc)
            shot = await self._save_screenshot(page, f"pedido_dr_marcondes_err_{appointment_id or 'err'}") if page else None
            result = MedicalOrderLookupResult(
                found=False,
                screenshot_path=shot,
                error=f"Falha ao emitir pedido médico pelo usuário do médico ({self.doctor_username}): {exc}",
                steps=steps,
            )
            return result
        finally:
            vid = await self._close_session(
                pw, browser, context, is_cdp=is_cdp, storage_path=self.doctor_storage_state_path, page=page
            )
            if result is not None and vid:
                result.video_path = vid
