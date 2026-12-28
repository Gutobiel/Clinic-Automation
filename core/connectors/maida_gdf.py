"""Conector determinístico para o portal INAS — GDF Saúde (Maida Health).

Fluxo completo observado no vídeo operacional de 27/11/2026:
1. Login em https://gdf.maida.health/sso/login (CNPJ/CPF -> "Iniciar sessão" -> senha -> "Entrar").
2. Seleção de perfil "Workspace" (se exibida) e fechamento do modal "COMUNICADO".
3. Solicitações -> Consulta (https://gdf.maida.health/solicitacoes/consulta).
4. Busca do beneficiário por carteirinha (fallback por CPF) e seleção do paciente.
5. Preenchimento dos campos:
   - Profissional solicitante (padrão: MARCONDES CARNEIRO LEITE JUNIOR / CRM 17641) e CBO (999999).
   - Profissional executante (médico da consulta) e CBO (padrão: 225250).
   - Regime (01 - Ambulatorial), Especialidade da guia (ex.: GINECOLOGIA E OBSTETRICIA),
     Caráter (1 - Eletivo), Data de atendimento, Tipo de consulta (1 - Primeira Consulta),
     Procedimento (10101012 sem espaço final) e CID-10 Principal obrigatório
     (Z014 para Ginecologia, Z34 para Obstetrícia/Pré-natal, Z001/Z000 fallback).
6. Resumo ("Próximo" -> "Concluir") gerando o número da guia.
7. Etapa obrigatória pós-autorização: "Capturar guia" -> marcar procedimento ->
   "Solicitar itens" (ou "Executar itens") -> aguardar status Capturada -> "Imprimir Guia" (PDF blob).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

logger = logging.getLogger(__name__)

DEFAULT_LOGIN_URL = "https://gdf.maida.health/sso/login"
DEFAULT_CONSULT_URL = "https://gdf.maida.health/solicitacoes/consulta"
DEFAULT_SP_SADT_URL = "https://gdf.maida.health/solicitacoes/sp-sadt"
DEFAULT_HISTORY_URL = "https://gdf.maida.health/solicitacoes/historico/solicitacao"
DEFAULT_REQUESTER_DOCTOR = "MARCONDES CARNEIRO LEITE JUNIOR"
DEFAULT_REQUESTER_CRM = "17641"
DEFAULT_CBO = "225250"
MAX_GDF_ATTACHMENT_BYTES = 15 * 1024 * 1024  # Limite informado na tela SP/SADT GDF Saúde: 15 MB
ALLOWED_GDF_ATTACHMENT_EXTS = {".pdf", ".jpg", ".jpeg", ".png"}


def validate_gdf_attachment(file_path: str | Path) -> Path:
    """Valida arquivo de pedido médico antes do upload no portal INAS — GDF Saúde."""
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        raise MaidaGdfError(f"Arquivo de pedido médico não encontrado: {path}")
    ext = path.suffix.lower()
    if ext not in ALLOWED_GDF_ATTACHMENT_EXTS:
        raise MaidaGdfError(
            f"Extensão '{ext}' não suportada pelo GDF Saúde (use PDF, JPG, JPEG ou PNG)."
        )
    size = path.stat().st_size
    if size <= 0:
        raise MaidaGdfError(f"Arquivo de pedido médico está vazio: {path}")
    if size > MAX_GDF_ATTACHMENT_BYTES:
        mb = size / (1024 * 1024)
        raise MaidaGdfError(
            f"Pedido médico ({mb:.2f} MB) excede o limite de 15 MB do portal GDF Saúde."
        )
    return path


def resolve_gdf_service_type(appointment_type: str, specialty: str = "") -> list[str]:
    """Resolve os tokens preferidos para 'Tipo de Atendimento*' na guia SP/SADT do GDF Saúde."""
    appt = _norm(appointment_type)
    spec = _norm(specialty)
    if any(k in appt for k in ("ECOGRAFIA", "ULTRASSOM", "EXAME", "DOPPLER", "MORFOLOG", "HEMOGRAMA", "LAB", "COLPOSCOPIA", "BIOPSIA")):
        return ["05 - EXAME", "EXAME"]
    if any(k in appt or k in spec for k in ("TERAPIA", "SESSAO", "FISIOT", "PSICOL", "FONO", "NUTRI", "LASER")):
        return ["03 - OUTRAS TERAPIAS", "OUTRAS TERAPIAS", "04 - CONSULTA", "05 - EXAME"]
    return ["04 - CONSULTA", "CONSULTA", "05 - EXAME"]


class MaidaGdfError(RuntimeError):
    """Erro genérico no fluxo do portal INAS — GDF Saúde (Maida)."""


class MaidaLookupError(MaidaGdfError):
    """Pesquisa de beneficiário, profissional ou opção obrigatória não retornou resultado."""


class MaidaPortalInstabilityError(MaidaGdfError):
    """Portal GDF Saúde / WAF retornou erro de instabilidade (400/502/503/504/500)."""


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.upper().strip().split())


def resolve_gdf_cid(
    specialty: str,
    appointment_type: str = "",
    explicit_cid: str = "",
) -> str:
    """Resolve o CID-10 Principal obrigatório para consultas no GDF Saúde."""
    raw = str(explicit_cid or "").strip().upper().replace(".", "")
    if raw:
        return raw

    spec = _norm(specialty)
    appt = _norm(appointment_type)

    if any(k in appt for k in ("PRE-NATAL", "PRE NATAL", "PRENATAL", "GESTA", "OBSTET")):
        return "Z34"
    if "OBSTET" in spec and "GINEC" not in spec:
        return "Z34"
    if "GINEC" in spec or "GINEC" in appt or "OBSTET" in spec:
        return "Z014"
    if "PEDIATR" in spec:
        return "Z001"
    return "Z000"


def resolve_gdf_specialty(specialty: str) -> str:
    """Mapeia especialidade do iGUT para a nomenclatura esperada em 'Especialidade da guia'."""
    spec = _norm(specialty)
    if "GINEC" in spec or "OBSTET" in spec:
        return "GINECOLOGIA E OBSTETRICIA"
    if "PEDIATR" in spec:
        return "PEDIATRIA"
    if "CLINIC" in spec:
        return "CLINICA MEDICA"
    if "CARDIO" in spec:
        return "CARDIOLOGIA"
    if "ENDOCRIN" in spec:
        return "ENDOCRINOLOGIA"
    if "DERMAT" in spec:
        return "DERMATOLOGIA"
    if "NUTRI" in spec:
        return "NUTRICAO"
    if "PSICO" in spec:
        return "PSICOLOGIA"
    if "FISIO" in spec:
        return "FISIOTERAPIA"
    if "FONO" in spec:
        return "FONOAUDIOLOGIA"
    return spec or "GINECOLOGIA E OBSTETRICIA"


def resolve_gdf_consultation_type(appointment_type: str) -> str:
    """Mapeia tipo de agendamento do iGUT para o campo 'Tipo de consulta' do GDF Saúde."""
    appt = _norm(appointment_type)
    if "RETORNO" in appt:
        return "2 - Retorno"
    if any(k in appt for k in ("PRE-NATAL", "PRE NATAL", "PRENATAL")):
        return "3 - Pré-natal"
    if "ENCAMINHAMENTO" in appt:
        return "4 - Por encaminhamento"
    return "1 - Primeira Consulta"


def build_gdf_doctor_search_terms(doctor_name: str, doctor_crm: str = "") -> list[str]:
    """Monta termos de busca ordenados para Profissional executante no GDF Saúde.

    A API do Maida/GDF trunca nomes longos em 40 caracteres (ex.: MARCIA MARIA
    HOLANDA RODRIGUES VASCONCEL), limita a 5 resultados em ordem alfabética e
    permite colisão de número de CRM entre estados diferentes (ex.: CRM 33717
    de outro estado aparecendo antes da Dra. Larissa).
    Por isso priorizamos nome completo, prefixo de 40 chars, primeiros 3/2 nomes
    e só por último o CRM — nunca sobrenome isolado.
    """
    terms: list[str] = []
    doc_norm = _norm(doctor_name)
    if doc_norm:
        terms.append(doc_norm)
        if len(doc_norm) > 40:
            terms.append(doc_norm[:40].strip())
        doc_tokens = [t for t in doc_norm.split() if len(t) > 1]
        if len(doc_tokens) >= 3:
            terms.append(" ".join(doc_tokens[:3]))
        if len(doc_tokens) >= 2:
            terms.append(" ".join(doc_tokens[:2]))

    crm = re.sub(r"\D", "", str(doctor_crm or "")).strip()
    if crm:
        terms.append(crm)

    # Deduplica preservando ordem
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out or [DEFAULT_REQUESTER_DOCTOR]


def detect_gdf_portal_instability(body: str, title: str = "") -> str | None:
    """Detecta páginas de erro externo (Azion WAF, 502/503/504, 500 ou manutenção)."""
    text = body or ""
    norm = _norm(f"{title or ''} {text}")
    if "BAD REQUEST" in norm and any(k in norm for k in ("EDGE LOCATION", "REQUEST ID", "AZION")):
        return f"WAF Azion retornou Bad Request: {text[:240].strip()}"
    for marker, label in (
        ("502 BAD GATEWAY", "502 Bad Gateway"),
        ("503 SERVICE UNAVAILABLE", "503 Service Unavailable"),
        ("504 GATEWAY TIMEOUT", "504 Gateway Timeout"),
        ("INTERNAL SERVER ERROR", "500 Internal Server Error"),
        ("ERRO INTERNO NO SERVIDOR", "Erro interno no servidor"),
        ("SISTEMA TEMPORARIAMENTE INDISPONIVEL", "Sistema temporariamente indisponível"),
        ("SERVICO TEMPORARIAMENTE INDISPONIVEL", "Serviço temporariamente indisponível"),
        ("SERVICO INDISPONIVEL", "Serviço indisponível"),
    ):
        if marker in norm:
            return f"Instabilidade detectada no portal GDF Saúde ({label}): {text[:240].strip()}"
    return None


_RE_GDF_GUIDE_CREATED = re.compile(
    r"Guia\s+de\s+(?:Consulta|SP/?SADT)\s*(?:N[º°o\.]*|-)\s*(\d{5,})",
    re.IGNORECASE,
)


def parse_gdf_guide_created(body: str) -> dict[str, Any]:
    """Extrai número da guia e situação da tela de resultado do portal Maida/GDF Saúde."""
    text = body or ""
    norm = _norm(text)
    m = _RE_GDF_GUIDE_CREATED.search(text)
    guide_number = m.group(1) if m else ""
    if not guide_number:
        m2 = re.search(r"N[uú]mero\s+da\s+guia\s*(?:no\s+prestador)?\s*[:\n\s]+(\d{5,})", text, re.IGNORECASE)
        if m2:
            guide_number = m2.group(1)

    status = "IN_ANALYSIS"
    if "NEGAD" in norm or "CANCELAD" in norm:
        status = "DENIED"
    elif any(k in norm for k in ("EM ANALISE", "EM AUDITORIA", "AGUARDANDO AUDITORIA", "EM ESTUDO")):
        status = "IN_ANALYSIS"
    elif (
        "GERADA COM SUCESSO" in norm
        or "ITENS EXECUTADOS" in norm
        or "CAPTURADA" in norm
        or "AUTORIZADA" in norm
        or "AUTORIZADO" in norm
    ) and guide_number:
        status = "AUTHORIZED"

    return {
        "status": status,
        "guide_number": guide_number,
        "authorization": guide_number,
        "captured": "CAPTURADA" in norm or "ITENS EXECUTADOS" in norm,
        "raw_excerpt": text[:600],
    }


def can_capture_gdf_guide(body: str) -> tuple[bool, str]:
    """Garante que a captura no GDF Saúde só ocorra quando a guia está explicitamente autorizada/aprovada."""
    text = body or ""
    norm = _norm(text)
    if any(k in norm for k in ("EM ANALISE", "EM AUDITORIA", "AGUARDANDO AUDITORIA", "EM ESTUDO")):
        return False, "Guia está Em Análise/Auditoria — captura não permitida."
    if any(k in norm for k in ("NEGADA", "NEGADO", "CANCELADA", "CANCELADO")):
        return False, "Guia está Negada/Cancelada — captura não permitida."

    # Verifica 'Quantidade autorizada' na aba Capturar guia (se exibida, exige >= 1)
    m_qty = re.search(r"QUANTIDADE\s+AUTORIZADA\s*[:\n\r\s]*(\d+)", norm)
    if m_qty:
        if int(m_qty.group(1)) <= 0:
            return False, "Quantidade autorizada é 0 — guia não aprovada para captura."
        return True, "Quantidade autorizada >= 1."

    if any(k in norm for k in ("AUTORIZADA", "AUTORIZADO", "CAPTURADA", "GERADA COM SUCESSO")):
        return True, "Guia explicitamente autorizada/aprovada."

    return False, "Status da guia não confirma autorização explícita — captura bloqueada por segurança."


def _format_date_br(date_raw: str) -> str:
    s = (date_raw or "").strip()
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", s):
        return s
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s[:10], fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    return datetime.now().strftime("%d/%m/%Y")


class MaidaGdfConnector:
    """Conector Playwright determinístico para emissão de guias no portal INAS — GDF Saúde."""

    def __init__(
        self,
        *,
        login_url: str | None = None,
        consult_url: str | None = None,
        sp_sadt_url: str | None = None,
        history_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        headless: bool = True,
        slow_mo: int = 200,
        timeout_ms: int = 45_000,
        downloads_dir: str | Path = "downloads",
        screenshots_dir: str | Path = "screenshots",
        dry_run: bool = False,
        record_video_dir: str | Path | None = None,
        in_analysis_wait_seconds: int = 300,
        in_analysis_poll_interval_seconds: int = 20,
    ) -> None:
        self.login_url = login_url or os.getenv("GDF_SAUDE_LOGIN_URL") or DEFAULT_LOGIN_URL
        self.consult_url = consult_url or os.getenv("GDF_SAUDE_CONSULT_URL") or DEFAULT_CONSULT_URL
        self.sp_sadt_url = sp_sadt_url or os.getenv("GDF_SAUDE_SP_SADT_URL") or DEFAULT_SP_SADT_URL
        self.history_url = history_url or os.getenv("GDF_SAUDE_HISTORY_URL") or DEFAULT_HISTORY_URL
        self.username = (
            username
            or os.getenv("PORTAL_GDF_SAUDE_USER")
            or os.getenv("GDF_SAUDE_USER")
            or ""
        ).strip()
        self.password = (
            password
            or os.getenv("PORTAL_GDF_SAUDE_PASS")
            or os.getenv("GDF_SAUDE_PASS")
            or ""
        )
        self.headless = headless
        self.slow_mo = slow_mo
        self.timeout_ms = timeout_ms
        self.downloads_dir = Path(downloads_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.dry_run = dry_run
        self.record_video_dir = Path(record_video_dir) if record_video_dir else None
        self.in_analysis_wait_seconds = max(0, int(in_analysis_wait_seconds))
        self.in_analysis_poll_interval_seconds = max(1, int(in_analysis_poll_interval_seconds))

        self._pw: Any = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    async def __aenter__(self) -> "MaidaGdfConnector":
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        args = [] if self.headless else ["--start-maximized"]
        self._browser = await self._pw.chromium.launch(
            headless=self.headless,
            slow_mo=self.slow_mo,
            args=args,
        )
        ctx_kwargs: dict[str, Any] = {
            "accept_downloads": True,
            "viewport": {"width": 1280, "height": 800} if self.headless else None,
        }
        if self.record_video_dir:
            self.record_video_dir.mkdir(parents=True, exist_ok=True)
            ctx_kwargs["record_video_dir"] = str(self.record_video_dir)
            ctx_kwargs["record_video_size"] = {"width": 1280, "height": 720}
        self._context = await self._browser.new_context(**ctx_kwargs)
        self._page = await self._context.new_page()

    async def stop(self) -> None:
        try:
            if self._context:
                await self._context.close()
        finally:
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
            self._page = None
            self._context = None
            self._browser = None
            self._pw = None

    @property
    def _p(self) -> Page:
        if not self._page:
            raise MaidaGdfError("Conector Maida GDF não iniciado (chame start() ou use async with).")
        return self._page

    async def _body_text(self) -> str:
        try:
            return await self._p.evaluate("() => (document.body && document.body.innerText) || ''")
        except Exception:
            return ""

    async def _screenshot(self, label: str) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.screenshots_dir / f"{stamp}_{label}.png"
        try:
            await self._p.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as exc:
            logger.debug("Falha ao salvar screenshot %s: %s", label, exc)
            return ""

    async def _check_portal_instability(self, stage: str = "") -> None:
        body = await self._body_text()
        title = ""
        try:
            title = await self._p.title()
        except Exception:
            pass
        reason = detect_gdf_portal_instability(body, title=title)
        if reason:
            raise MaidaPortalInstabilityError(f"{reason} [etapa={stage or self._p.url}]")

    async def _close_comunicado_modal(self) -> None:
        """Fecha o modal COMUNICADO que abre ao entrar no Workspace."""
        try:
            closed = await self._p.evaluate(
                """() => {
                    const txt = (document.body?.innerText || '').toUpperCase();
                    if (!txt.includes('COMUNICADO')) return false;
                    const btns = [...document.querySelectorAll('button, [role="button"], .close, [aria-label*="close" i], [aria-label*="fechar" i]')];
                    for (const b of btns) {
                        const t = (b.innerText || '').trim();
                        const rect = b.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0 && (t === '×' || t === 'X' || t === '' || /fechar|close/i.test(b.getAttribute('aria-label') || ''))) {
                            const modal = b.closest('[role="dialog"], .modal, [class*="modal"], [class*="dialog"]');
                            if (modal && (modal.innerText || '').toUpperCase().includes('COMUNICADO')) {
                                b.click();
                                return true;
                            }
                        }
                    }
                    return false;
                }"""
            )
            if closed:
                await asyncio.sleep(0.5)
        except Exception:
            pass

    async def _login(self) -> None:
        if not self.username or not self.password:
            raise MaidaGdfError(
                "Credenciais do GDF Saúde ausentes: defina PORTAL_GDF_SAUDE_USER / PORTAL_GDF_SAUDE_PASS "
                "(ou GDF_SAUDE_USER / GDF_SAUDE_PASS) em tenants/nova-gesta/.env."
            )

        await self._p.goto(self.login_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        await asyncio.sleep(1.5)
        await self._check_portal_instability("página de login")

        # Se já está autenticado no workspace/solicitações, não precisa logar novamente
        if "/sso/" not in self._p.url.lower() and "/login" not in self._p.url.lower():
            await self._close_comunicado_modal()
            return

        # Passo 0 (novo fluxo MVOnePass): botão "Acessar com MVOnePass"
        onepass_btn = self._p.locator("button, a").filter(
            has_text=re.compile(r"MVOnePass|Acessar\s+com", re.I)
        ).first
        if await onepass_btn.count() and await onepass_btn.is_visible():
            logger.info("GDF Saúde: clicando em 'Acessar com MVOnePass'...")
            await onepass_btn.click(timeout=15_000)
            await asyncio.sleep(2.5)
            await self._check_portal_instability("redirecionamento MVOnePass")

        # Passo 1: e-mail / CPF / CNPJ
        user_input = self._p.locator(
            'input[placeholder*="CNPJ" i], input[placeholder*="CPF" i], input[type="email"], input[type="text"]'
        ).first
        await user_input.wait_for(state="visible", timeout=20_000)
        await user_input.fill(self.username)

        # Verifica se a senha já está visível na mesma tela (fluxo MVOnePass) ou se é fluxo de 2 etapas
        pwd_input = self._p.locator('input[type="password"], input[placeholder*="senha" i], input[placeholder*="password" i]').first
        if await pwd_input.count() and await pwd_input.is_visible():
            await pwd_input.fill(self.password)
            submit_btn = self._p.get_by_role(
                "button", name=re.compile(r"Start\s+session|Iniciar\s+sess|Entrar|Acessar", re.I)
            ).first
            await submit_btn.click(timeout=15_000)
        else:
            start_btn = self._p.get_by_role("button", name=re.compile(r"Iniciar\s+sess|Start\s+session", re.I)).first
            await start_btn.click(timeout=15_000)

            # Passo 2 (fluxo antigo de 2 etapas): senha
            await pwd_input.wait_for(state="visible", timeout=20_000)
            await pwd_input.fill(self.password)
            enter_btn = self._p.get_by_role("button", name=re.compile(r"^Entrar$|Start\s+session|Iniciar\s+sess", re.I)).first
            await enter_btn.click(timeout=15_000)

        await asyncio.sleep(3.5)
        await self._check_portal_instability("após login")

        body = await self._body_text()
        norm_body_low = _norm(body).lower()
        if any(
            err in norm_body_low
            for err in (
                "login ou senha incorret",
                "senha incorret",
                "invalid credentials",
                "invalid email",
                "credenciais invalid",
                "usuario ou senha",
            )
        ) or "onepass.mv.com.br/login" in self._p.url.lower():
            raise MaidaGdfError(
                "Login ou senha incorreto/não migrado no MVOnePass do GDF Saúde "
                "(verifique as credenciais MVOnePass em tenants/nova-gesta/.env)."
            )

        # Passo 3: seleção de perfil "Workspace"
        if "selecionar-perfil" in self._p.url.lower() or "COM QUAL PERFIL" in _norm(body):
            ws_card = self._p.get_by_text(re.compile(r"Workspace", re.I)).first
            await ws_card.click(timeout=15_000)
            await asyncio.sleep(2.0)

        await self._close_comunicado_modal()
        logger.info("Portal GDF Saúde autenticado: %s", self._p.url)

    async def _open_consultation_form(self) -> None:
        await self._p.goto(self.consult_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        await asyncio.sleep(2.0)
        await self._close_comunicado_modal()
        await self._check_portal_instability("abrir Solicitação de consulta")

        # Fallback por cliques se redirecionou para home/solicitacoes
        if "/solicitacoes/consulta" not in self._p.url.lower():
            sol_card = self._p.get_by_text(re.compile(r"^Solicitações$", re.I)).first
            if await sol_card.count():
                await sol_card.click(timeout=10_000)
                await asyncio.sleep(1.5)
            cons_card = self._p.get_by_text(re.compile(r"^Consulta$", re.I)).first
            if await cons_card.count():
                await cons_card.click(timeout=10_000)
                await asyncio.sleep(1.5)

        search_input = self._p.locator('input[placeholder*="benefici" i]').first
        await search_input.wait_for(state="visible", timeout=20_000)

    async def _open_sp_sadt_form(self) -> None:
        await self._p.goto(self.sp_sadt_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        await asyncio.sleep(2.5)
        await self._check_portal_instability("abrir Solicitação de SP/SADT")

        if "/solicitacoes/sp-sadt" not in self._p.url.lower():
            sol_card = self._p.get_by_text(re.compile(r"^Solicitações$", re.I)).first
            if await sol_card.count():
                await sol_card.click(timeout=10_000)
                await asyncio.sleep(1.5)
            sadt_card = self._p.get_by_text(re.compile(r"SP/?SADT", re.I)).first
            if await sadt_card.count():
                await sadt_card.click(timeout=10_000)
                await asyncio.sleep(1.5)

        search_input = self._p.locator('input[placeholder*="benefici" i]').first
        await search_input.wait_for(state="visible", timeout=20_000)

    async def _select_beneficiary(
        self,
        *,
        card_number: str,
        patient_cpf: str,
        patient_name: str,
    ) -> None:
        attempts: list[tuple[str, str]] = []
        card_digits = re.sub(r"\D", "", card_number or "")
        cpf_digits = re.sub(r"\D", "", patient_cpf or "")
        if card_digits:
            attempts.append(("carteirinha", card_digits))
        elif (card_number or "").strip():
            attempts.append(("carteirinha", card_number.strip()))
        if cpf_digits and cpf_digits != card_digits:
            attempts.append(("CPF", cpf_digits))

        if not attempts:
            raise MaidaLookupError(
                "Beneficiário GDF Saúde requer carteirinha ou CPF para busca."
            )

        search_input = self._p.locator('input[placeholder*="benefici" i]').first
        target_name = _norm(patient_name)
        name_tokens = [t for t in target_name.split() if len(t) > 2]

        for label, term in attempts:
            await search_input.click()
            await search_input.fill("")
            await search_input.fill(term)
            await asyncio.sleep(2.0)

            hit = await self._p.evaluate(
                """({tokens}) => {
                    const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toUpperCase().replace(/\\s+/g, ' ').trim();
                    const raw = [...document.querySelectorAll('div, li, button, a')]
                        .filter(el => {
                            const r = el.getBoundingClientRect();
                            if (r.width < 120 || r.height < 28 || r.height > 180) return false;
                            const t = norm(el.innerText || '');
                            return (t.includes('CARTAO:') || t.includes('CPF:')) && !t.includes('PROCURE PELO CPF');
                        });
                    // Mantém apenas os elementos mais internos (deduplica ancestrais)
                    const candidates = raw.filter(el => !raw.some(other => other !== el && el.contains(other)));
                    const pool = candidates.length ? candidates : raw;
                    if (!pool.length) return null;
                    let best = pool[0];
                    let bestScore = -1;
                    for (const el of pool) {
                        const t = norm(el.innerText || '');
                        let score = 0;
                        for (const tok of tokens) {
                            if (t.includes(tok)) score += 1;
                        }
                        if (score > bestScore) {
                            bestScore = score;
                            best = el;
                        }
                    }
                    const target = best.querySelector('button, a') || best;
                    target.scrollIntoView({block: 'center'});
                    const rect = target.getBoundingClientRect();
                    return {
                        text: (best.innerText || '').trim().slice(0, 140),
                        x: rect.left + rect.width / 2,
                        y: rect.top + rect.height / 2,
                    };
                }""",
                {"tokens": name_tokens},
            )
            if not hit:
                continue

            await self._p.mouse.click(hit["x"], hit["y"])
            form_opened = False
            for _ in range(6):
                await asyncio.sleep(0.5)
                body_now = _norm(await self._body_text())
                if "CONTRATADO EXECUTANTE" in body_now or "PROFISSIONAL EXECUTANTE" in body_now:
                    form_opened = True
                    break

            # Fallbacks caso o componente React exija clique no texto exato ou teclado
            if not form_opened and (patient_name or "").strip():
                try:
                    by_name = self._p.get_by_text(patient_name.strip(), exact=False).first
                    if await by_name.count():
                        await by_name.click(force=True, timeout=5_000)
                        for _ in range(6):
                            await asyncio.sleep(0.5)
                            body_now = _norm(await self._body_text())
                            if "CONTRATADO EXECUTANTE" in body_now or "PROFISSIONAL EXECUTANTE" in body_now:
                                form_opened = True
                                break
                except Exception:
                    pass

            if not form_opened:
                try:
                    await search_input.press("ArrowDown")
                    await search_input.press("Enter")
                    for _ in range(6):
                        await asyncio.sleep(0.5)
                        body_now = _norm(await self._body_text())
                        if "CONTRATADO EXECUTANTE" in body_now or "PROFISSIONAL EXECUTANTE" in body_now:
                            form_opened = True
                            break
                except Exception:
                    pass

            if form_opened:
                logger.info("GDF Beneficiário (%s) selecionado: %s", label, hit["text"].replace("\n", " | "))
                return

        raise MaidaLookupError(
            f"Beneficiário '{patient_name}' não encontrado no GDF Saúde (tentativas: {[a[0] for a in attempts]})."
        )

    async def _select_maida_dropdown(
        self,
        label_prefix: str,
        *,
        occurrence: int = 0,
        search_terms: list[str] | None = None,
        preferred_tokens: list[str] | None = None,
        required_any_tokens: list[str] | None = None,
        required: bool = True,
        fallback_first: bool = False,
    ) -> str:
        """Opera dropdowns customizados do portal Maida (select/searchable box)."""
        opened = await self._p.evaluate(
            """({prefix, occ}) => {
                const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').replace(/\\*/g, '').toUpperCase().replace(/\\s+/g, ' ').trim();
                const want = norm(prefix);
                const rawLabels = [...document.querySelectorAll('label, span, div, p')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0 || r.height > 45) return false;
                    return norm(el.innerText) === want;
                });
                const labels = rawLabels.filter(el => !rawLabels.some(other => other !== el && el.contains(other)));
                const lbl = labels[occ];
                if (!lbl) return {ok: false, reason: 'label_not_found', count: labels.length};
                let container = lbl.parentElement;
                for (let i = 0; i < 4 && container; i++) {
                    const trigger = container.querySelector('input, [role="combobox"], [class*="select"], [class*="control"], button');
                    if (trigger && trigger !== lbl) {
                        trigger.scrollIntoView({block: 'center'});
                        const r = trigger.getBoundingClientRect();
                        return {ok: true, x: r.left + r.width / 2, y: r.top + r.height / 2};
                    }
                    container = container.parentElement;
                }
                lbl.scrollIntoView({block: 'center'});
                const r = lbl.getBoundingClientRect();
                return {ok: true, x: r.left + r.width / 2, y: r.top + r.height / 2};
            }""",
            {"prefix": label_prefix, "occ": occurrence},
        )
        if not opened or not opened.get("ok"):
            if required:
                raise MaidaLookupError(
                    f"Campo dropdown '{label_prefix}' (occ={occurrence}) não localizado: {opened}"
                )
            return ""

        await self._p.mouse.click(opened["x"], opened["y"])
        await asyncio.sleep(0.5)

        terms = [t for t in (search_terms or []) if str(t).strip()]
        pref = [_norm(t) for t in (preferred_tokens or []) if str(t).strip()]
        req_any = [_norm(t) for t in (required_any_tokens or []) if str(t).strip()]

        async def _try_pick(extra_tokens: list[str], *, wait_for_match: bool = False) -> str:
            attempts_max = 8 if wait_for_match else 1
            for attempt in range(attempts_max):
                # Aguarda eventual estado "carregando..."
                for _ in range(10):
                    loading = await self._p.evaluate(
                        "() => (document.body.innerText || '').toLowerCase().includes('carregando')"
                    )
                    if not loading:
                        break
                    await asyncio.sleep(0.35)

                allow_fallback = fallback_first and (attempt == attempts_max - 1) and not req_any
                pick = await self._p.evaluate(
                    """({tokens, requiredAny, fallbackFirst}) => {
                        const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toUpperCase().replace(/\\s+/g, ' ').trim();
                        const listSelectors = '[role="listbox"] [role="option"], [role="listbox"] li, [role="listbox"] div, .ng-dropdown-panel .ng-option, ul li, [class*="option"], [class*="menu"] [class*="item"]';
                        const rawNodes = [...document.querySelectorAll(listSelectors)].filter(el => {
                            const st = window.getComputedStyle(el);
                            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                            const r = el.getBoundingClientRect();
                            if (r.width < 40 || r.height < 16 || r.height > 110) return false;
                            const t = norm(el.innerText || '');
                            if (!t || t === 'CARREGANDO' || t === 'NENHUM RESULTADO' || t.includes('SELECIONE')) return false;
                            return true;
                        });
                        const nodes = rawNodes.filter(el => !rawNodes.some(other => other !== el && el.contains(other)));
                        const pool = nodes.length ? nodes : rawNodes;
                        if (!pool.length) return null;
                        let chosen = null;
                        let bestScore = 0;
                        for (const el of pool) {
                            const t = norm(el.innerText || '');
                            if (requiredAny && requiredAny.length && !requiredAny.some(rt => rt && t.includes(rt))) {
                                continue;
                            }
                            let score = 0;
                            for (const tok of tokens) {
                                if (tok && t.includes(tok)) score += 10;
                            }
                            if (score > bestScore) {
                                bestScore = score;
                                chosen = el;
                            }
                        }
                        if (!chosen && fallbackFirst) {
                            chosen = pool[0];
                        }
                        if (!chosen) return null;
                        chosen.scrollIntoView({block: 'nearest'});
                        const r = chosen.getBoundingClientRect();
                        return {
                            text: (chosen.innerText || '').trim(),
                            x: r.left + r.width / 2,
                            y: r.top + r.height / 2,
                        };
                    }""",
                    {"tokens": extra_tokens, "requiredAny": req_any, "fallbackFirst": allow_fallback},
                )
                if pick:
                    await self._p.mouse.click(pick["x"], pick["y"])
                    return str(pick["text"] or "")
                if attempt < attempts_max - 1:
                    await asyncio.sleep(0.45)
            return ""

        if terms:
            for term in terms:
                # Digita no input focado ou input dentro do bloco do dropdown aberto
                typed = await self._p.evaluate(
                    """({prefix, occ, val}) => {
                        const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').replace(/\\*/g, '').toUpperCase().replace(/\\s+/g, ' ').trim();
                        const active = document.activeElement;
                        if (active && active.tagName === 'INPUT' && !active.readOnly) {
                            active.focus();
                            return 'active';
                        }
                        const labels = [...document.querySelectorAll('label, span, div, p')].filter(el => norm(el.innerText) === norm(prefix));
                        const lbl = labels[occ];
                        if (lbl) {
                            let c = lbl.parentElement;
                            for (let i = 0; i < 4 && c; i++) {
                                const inp = c.querySelector('input:not([type="hidden"])');
                                if (inp && !inp.readOnly) {
                                    inp.focus();
                                    return 'container';
                                }
                                c = c.parentElement;
                            }
                        }
                        return '';
                    }""",
                    {"prefix": label_prefix, "occ": occurrence, "val": term},
                )
                if typed:
                    await self._p.keyboard.press("Control+A")
                    await self._p.keyboard.press("Backspace")
                    await self._p.keyboard.type(str(term).strip(), delay=25)
                    await asyncio.sleep(0.9)

                picked = await _try_pick(pref + [_norm(term)], wait_for_match=True)
                if picked:
                    await asyncio.sleep(0.35)
                    return picked
        else:
            picked = await _try_pick(pref, wait_for_match=False)
            if picked:
                await asyncio.sleep(0.35)
                return picked

        # Fecha menu aberto caso não encontrado antes de levantar erro ou retornar
        try:
            await self._p.keyboard.press("Escape")
        except Exception:
            pass

        if required:
            raise MaidaLookupError(
                f"Nenhuma opção compatível selecionada no campo '{label_prefix}' (termos={terms}, pref={pref})."
            )
        return ""

    async def _fill_consultation_form(
        self,
        *,
        doctor_name: str,
        doctor_crm: str,
        cbo: str,
        specialty: str,
        appointment_date: str,
        appointment_type: str,
        tuss_code: str,
        cid: str,
        requester_doctor: str = DEFAULT_REQUESTER_DOCTOR,
    ) -> None:
        # 1. Contratado solicitante
        req_terms = [requester_doctor, DEFAULT_REQUESTER_CRM]
        await self._select_maida_dropdown(
            "Profissional solicitante",
            occurrence=0,
            search_terms=req_terms,
            preferred_tokens=[_norm(requester_doctor), DEFAULT_REQUESTER_CRM],
            required=False,
            fallback_first=True,
        )
        await self._select_maida_dropdown(
            "Código CBO",
            occurrence=0,
            search_terms=None,
            preferred_tokens=["999999", _norm(cbo or DEFAULT_CBO)],
            required=False,
            fallback_first=True,
        )

        # 2. Contratado executante
        # O primeiro nome do médico é obrigatório para evitar colisão de CRM entre estados
        # (ex.: 33717 - ADRIEL FELIPE DE REZENDE no lugar de 33717 - LARISSA ABU KAMEL LASMAR).
        doc_norm = _norm(doctor_name)
        doc_tokens = [t for t in doc_norm.split() if len(t) > 2]
        doc_crm_digits = re.sub(r"\D", "", str(doctor_crm or "")).strip()
        doc_searches = build_gdf_doctor_search_terms(doctor_name, doctor_crm)
        required_doc_tokens: list[str] = []
        if doc_tokens:
            required_doc_tokens.append(doc_tokens[0])
        elif doc_crm_digits:
            required_doc_tokens.append(doc_crm_digits)

        picked_doc = await self._select_maida_dropdown(
            "Profissional executante",
            occurrence=0,
            search_terms=doc_searches,
            preferred_tokens=[doc_norm[:40].strip(), doc_norm] + doc_tokens + ([doc_crm_digits] if doc_crm_digits else []),
            required_any_tokens=required_doc_tokens,
            required=True,
            fallback_first=False,
        )
        logger.info("GDF Profissional executante selecionado: %s", picked_doc)
        await asyncio.sleep(0.8)

        # CBO do executante (2ª ocorrência de "Código CBO" na página; lista vinculada ao médico selecionado)
        picked_cbo = await self._select_maida_dropdown(
            "Código CBO",
            occurrence=1,
            search_terms=None,
            preferred_tokens=[cbo or DEFAULT_CBO, "GINECOLOGISTA", "OBSTETRA", "PEDIATRA", "999999"],
            required=True,
            fallback_first=True,
        )
        logger.info("GDF Código CBO executante selecionado: %s", picked_cbo)

        # 3. Dados do atendimento e procedimento realizado
        await self._select_maida_dropdown(
            "Regime de atendimento",
            preferred_tokens=["01 - AMBULATORIAL", "AMBULATORIAL"],
            required=True,
            fallback_first=True,
        )

        target_spec = resolve_gdf_specialty(specialty)
        await self._select_maida_dropdown(
            "Especialidade da guia",
            search_terms=[target_spec, target_spec.split()[0]],
            preferred_tokens=[target_spec],
            required=True,
            fallback_first=False,
        )

        await self._select_maida_dropdown(
            "Caráter do atendimento",
            preferred_tokens=["1 - ELETIVO", "ELETIVO"],
            required=True,
            fallback_first=True,
        )

        # Data do atendimento* (componente react-datepicker: clica no input e seleciona o dia no calendário)
        today_dt = datetime.now()
        target_dt = today_dt
        if appointment_date:
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y"):
                try:
                    target_dt = datetime.strptime(str(appointment_date).strip()[:10], fmt)
                    break
                except ValueError:
                    continue

        date_input = self._p.locator(".react-datepicker__input-container input").first
        if await date_input.count():
            await date_input.scroll_into_view_if_needed()
            is_disabled = await date_input.is_disabled()
            cur_val = (await date_input.input_value()).strip()
            logger.info(
                "GDF Data do atendimento (react-datepicker): disabled=%s val='%s' target=%s",
                is_disabled,
                cur_val,
                target_dt.strftime("%d/%m/%Y"),
            )
            if not is_disabled and not cur_val:
                # O wrapper do GDF tem um <input required opacity:0> que intercepta pointer events;
                # force=True + focus() garante que o react-datepicker abra o calendário popup!
                await date_input.click(force=True)
                await date_input.focus()
                await asyncio.sleep(0.6)

                # Tenta clicar primeiro no dia do agendamento (se mesmo mês e habilitado);
                # se desabilitado/outro mês (ex.: portal limita até hoje), clica no dia de hoje!
                day_str = f"{target_dt.day:02d}"
                today_day_str = f"{today_dt.day:02d}"
                picked_day = False

                if target_dt.year == today_dt.year and target_dt.month == today_dt.month:
                    target_cell = self._p.locator(
                        f".react-datepicker__day--0{day_str}"
                        ":not(.react-datepicker__day--outside-month)"
                        ":not(.react-datepicker__day--disabled)"
                    ).first
                    if await target_cell.count() and await target_cell.is_visible():
                        await target_cell.click(timeout=5_000)
                        picked_day = True
                        logger.info("GDF Data do atendimento selecionada no calendário: %s", target_dt.strftime("%d/%m/%Y"))

                if not picked_day:
                    today_cell = self._p.locator(
                        ".react-datepicker__day--today:not(.react-datepicker__day--disabled), "
                        f".react-datepicker__day--0{today_day_str}"
                        ":not(.react-datepicker__day--outside-month)"
                        ":not(.react-datepicker__day--disabled)"
                    ).first
                    if await today_cell.count() and await today_cell.is_visible():
                        await today_cell.click(timeout=5_000)
                        picked_day = True
                        logger.info("GDF Data do atendimento (fallback hoje) selecionada no calendário: %s", today_dt.strftime("%d/%m/%Y"))

                await asyncio.sleep(0.4)
                final_val = (await date_input.input_value()).strip()
                logger.info("GDF Data do atendimento após clique no calendário: '%s'", final_val)

        consult_type = resolve_gdf_consultation_type(appointment_type)
        await self._select_maida_dropdown(
            "Tipo de consulta",
            preferred_tokens=[_norm(consult_type), "PRIMEIRA CONSULTA"],
            required=True,
            fallback_first=True,
        )

        clean_tuss = str(tuss_code or "10101012").strip()
        await self._select_maida_dropdown(
            "Procedimento",
            search_terms=[clean_tuss],
            preferred_tokens=[clean_tuss],
            required=True,
            fallback_first=False,
        )

        resolved_cid = resolve_gdf_cid(specialty, appointment_type, explicit_cid=cid)
        cid_terms = [resolved_cid]
        if resolved_cid != "Z014" and "GINEC" in _norm(specialty):
            cid_terms.append("Z014")
        if "Z000" not in cid_terms:
            cid_terms.append("Z000")
        await self._select_maida_dropdown(
            "CID-10 (Principal)",
            search_terms=cid_terms,
            preferred_tokens=cid_terms,
            required=True,
            fallback_first=False,
        )

    async def _attach_medical_order_sp_sadt(self, pdf_path: Path) -> dict[str, Any]:
        """Anexa o PDF do pedido médico no modal 'Anexar arquivo' da tela SP/SADT do GDF Saúde."""
        validated = validate_gdf_attachment(pdf_path)

        # 1. Abre o modal clicando em '+ Anexar arquivo'
        attach_btn = self._p.get_by_role("button", name=re.compile(r"Anexar\s+arquivo", re.I)).first
        if not await attach_btn.count():
            raise MaidaGdfError(
                "Botão '+ Anexar arquivo' não encontrado na seção Anexos da tela SP/SADT."
            )
        await attach_btn.scroll_into_view_if_needed()
        await attach_btn.click(timeout=10_000)
        await asyncio.sleep(1.2)

        # 2. Seleciona 'Tipo de documento*' no modal (obrigatório no Maida/GDF)
        chosen_doc_type = await self._select_maida_dropdown(
            "Tipo de documento",
            preferred_tokens=["PEDIDO MEDICO", "PEDIDO", "SOLICITACAO MEDICA", "SOLICITACAO", "ENCAMINHAMENTO", "LAUDO"],
            required=False,
            fallback_first=True,
        )
        await asyncio.sleep(0.5)

        # 3. Envia o arquivo para o <input type="file" id="file"> dentro do modal
        file_input = self._p.locator('input[type="file"]#file, input[type="file"]').first
        if not await file_input.count():
            raise MaidaGdfError("Input de upload (input#file) não encontrado no modal Anexar arquivo.")
        await file_input.set_input_files(str(validated))
        await asyncio.sleep(1.5)

        # 4. Clica em 'Concluir' dentro do modal para efetivar o anexo na solicitação
        conclude_btn = self._p.locator(
            'button:visible:not([disabled])',
            has_text=re.compile(r"^Concluir$", re.I),
        ).first
        await conclude_btn.wait_for(state="visible", timeout=10_000)
        await conclude_btn.click(timeout=10_000)
        await asyncio.sleep(1.8)

        body_after = await self._body_text()
        stem_prefix = validated.stem[:16].lower()
        confirmed = (
            validated.name.lower() in body_after.lower()
            or (bool(stem_prefix) and stem_prefix in body_after.lower())
        )
        logger.info(
            "Pedido médico '%s' anexado na solicitação SP/SADT do GDF Saúde (tipo=%s, confirmado_ui=%s).",
            validated.name,
            chosen_doc_type or "padrão",
            confirmed,
        )
        return {
            "attached": True,
            "confirmed_in_ui": confirmed,
            "file_name": validated.name,
            "document_type": chosen_doc_type or "",
        }

    async def _fill_sp_sadt_form(
        self,
        *,
        doctor_name: str,
        doctor_crm: str,
        cbo: str,
        specialty: str,
        appointment_type: str,
        procedure_codes: list[str],
        cid: str,
        requester_doctor: str = DEFAULT_REQUESTER_DOCTOR,
        medical_order_pdf_path: Path | None = None,
    ) -> dict[str, Any]:
        """Preenche o formulário de Solicitação de SP/SADT e anexa o pedido médico no GDF Saúde."""
        # 1. Contratado solicitante
        req_terms = [requester_doctor, DEFAULT_REQUESTER_CRM]
        await self._select_maida_dropdown(
            "Profissional solicitante",
            occurrence=0,
            search_terms=req_terms,
            preferred_tokens=[_norm(requester_doctor), DEFAULT_REQUESTER_CRM],
            required=False,
            fallback_first=True,
        )
        await self._select_maida_dropdown(
            "Código CBO",
            occurrence=0,
            search_terms=None,
            preferred_tokens=["999999", _norm(cbo or DEFAULT_CBO)],
            required=False,
            fallback_first=True,
        )

        # 2. Dados da solicitação
        await self._select_maida_dropdown(
            "Regime de Atendimento",
            preferred_tokens=["01 - AMBULATORIAL", "AMBULATORIAL"],
            required=True,
            fallback_first=True,
        )

        target_spec = resolve_gdf_specialty(specialty)
        await self._select_maida_dropdown(
            "Especialidade da guia",
            search_terms=[target_spec, target_spec.split()[0]],
            preferred_tokens=[target_spec],
            required=True,
            fallback_first=False,
        )

        await self._select_maida_dropdown(
            "Caráter do Atendimento",
            preferred_tokens=["1 - ELETIVO", "ELETIVO"],
            required=True,
            fallback_first=True,
        )

        service_tokens = resolve_gdf_service_type(appointment_type, specialty)
        await self._select_maida_dropdown(
            "Tipo de Atendimento",
            preferred_tokens=service_tokens,
            required=True,
            fallback_first=True,
        )

        resolved_cid = resolve_gdf_cid(specialty, appointment_type, explicit_cid=cid)
        cid_terms = [resolved_cid]
        if resolved_cid != "Z014" and "GINEC" in _norm(specialty):
            cid_terms.append("Z014")
        if "Z000" not in cid_terms:
            cid_terms.append("Z000")
        await self._select_maida_dropdown(
            "CID-10 (Principal)",
            search_terms=cid_terms,
            preferred_tokens=cid_terms,
            required=True,
            fallback_first=False,
        )

        # 3. Contratado executante
        doc_norm = _norm(doctor_name)
        doc_tokens = [t for t in doc_norm.split() if len(t) > 2]
        doc_crm_digits = re.sub(r"\D", "", str(doctor_crm or "")).strip()
        doc_searches = build_gdf_doctor_search_terms(doctor_name, doctor_crm)
        required_doc_tokens: list[str] = []
        if doc_tokens:
            required_doc_tokens.append(doc_tokens[0])
        elif doc_crm_digits:
            required_doc_tokens.append(doc_crm_digits)

        await self._select_maida_dropdown(
            "Profissional executante",
            occurrence=0,
            search_terms=doc_searches,
            preferred_tokens=[doc_norm[:40].strip(), doc_norm]
            + doc_tokens
            + ([doc_crm_digits] if doc_crm_digits else []),
            required_any_tokens=required_doc_tokens,
            required=True,
            fallback_first=False,
        )
        await asyncio.sleep(0.8)

        await self._select_maida_dropdown(
            "Código CBO",
            occurrence=1,
            search_terms=None,
            preferred_tokens=[cbo or DEFAULT_CBO, "GINECOLOGISTA", "OBSTETRA", "PEDIATRA", "999999"],
            required=True,
            fallback_first=True,
        )

        # 4. Adicionar procedimento(s) ou item(ns) assistencial(is)
        for code in procedure_codes:
            clean_code = str(code).strip()
            if not clean_code:
                continue
            await self._select_maida_dropdown(
                "Tabela",
                preferred_tokens=["22 - TUSS", "TUSS", "22", "PROPRIA"],
                required=True,
                fallback_first=True,
            )
            await asyncio.sleep(0.5)
            await self._select_maida_dropdown(
                "Código e descrição do procedimento ou item",
                search_terms=[clean_code],
                preferred_tokens=[clean_code],
                required=True,
                fallback_first=False,
            )
            await asyncio.sleep(0.4)

            # Quantidade inicia em 0: clica no botão '+' para incrementar para 1
            plus_clicked = await self._p.evaluate(
                """() => {
                    const labels = [...document.querySelectorAll('label, span, p, div')];
                    const qLabel = labels.find(el => /^quantidade\\*?$/i.test((el.innerText || '').trim()));
                    if (!qLabel) return false;
                    let box = qLabel.parentElement;
                    for (let i = 0; i < 4 && box; i++) {
                        const btns = [...box.querySelectorAll('button')];
                        const plusBtn = btns.find(b => (b.innerText || '').trim() === '+');
                        if (plusBtn) { plusBtn.click(); return true; }
                        box = box.parentElement;
                    }
                    return false;
                }"""
            )
            if not plus_clicked:
                plus_loc = self._p.locator("button", has_text=re.compile(r"^\+$")).first
                if await plus_loc.count():
                    await plus_loc.click(timeout=5_000)
            await asyncio.sleep(0.4)

            add_btn = self._p.locator(
                "button:visible:not([disabled])",
                has_text=re.compile(r"Adicionar$", re.I),
            ).first
            await add_btn.wait_for(state="visible", timeout=10_000)
            await add_btn.click(timeout=10_000)
            await asyncio.sleep(1.0)

        # 5. Anexos (Pedido Médico)
        attach_info: dict[str, Any] = {"attached": False}
        if medical_order_pdf_path is not None:
            attach_info = await self._attach_medical_order_sp_sadt(medical_order_pdf_path)

        return attach_info

    async def _submit_and_confirm(self) -> dict[str, Any]:
        next_btn = self._p.get_by_role("button", name=re.compile(r"Pr[oó]ximo", re.I)).first
        await next_btn.click(timeout=15_000)
        await asyncio.sleep(2.5)
        await self._check_portal_instability("avançar para resumo")

        body_summary = await self._body_text()
        if "PREENCHA ESTE CAMPO" in _norm(body_summary):
            raise MaidaGdfError(
                f"Formulário GDF Saúde recusou envio por campo obrigatório faltante: {body_summary[:400]}"
            )

        conclude_btn = self._p.locator(
            'button:visible:not([disabled])',
            has_text=re.compile(r"^Concluir$", re.I),
        ).first
        await conclude_btn.wait_for(state="visible", timeout=20_000)
        await conclude_btn.scroll_into_view_if_needed()
        await conclude_btn.click(timeout=15_000)

        # Aguarda o card com o número da guia renderizar (o portal pode exibir o botão
        # "Capturar guia" antes de finalizar o carregamento do número da guia).
        parsed: dict[str, Any] = {}
        for _ in range(10):
            await asyncio.sleep(1.5)
            await self._check_portal_instability("após Concluir guia")
            parsed = parse_gdf_guide_created(await self._body_text())
            if parsed.get("guide_number"):
                return parsed

        # Fallback: se o botão "Capturar guia" já apareceu mas o número não renderizou na tela inicial,
        # abre "Capturar guia" para ler o número da guia e o status na página de detalhes.
        cap_btn = self._p.get_by_role("button", name=re.compile(r"Capturar guia", re.I)).first
        if await cap_btn.count() and await cap_btn.is_visible():
            logger.info("GDF Saúde: número da guia não apareceu no card inicial; abrindo 'Capturar guia'...")
            await cap_btn.click(timeout=15_000)
            for _ in range(6):
                await asyncio.sleep(1.5)
                parsed = parse_gdf_guide_created(await self._body_text())
                if parsed.get("guide_number"):
                    return parsed

        raise MaidaGdfError(
            f"Portal GDF Saúde não exibiu o número da guia criada: {parsed.get('raw_excerpt', '')[:400]}"
        )

    async def _capture_and_print_guide(self, guide_number: str, dest: Path) -> str:
        """Etapa obrigatória no GDF Saúde: Capturar guia > Solicitar itens > Imprimir Guia."""
        # 1. Abre a tela da guia / aba Capturar guia (se já não estiver em /detalhes/)
        if "/detalhes/" not in self._p.url.lower():
            cap_btn = self._p.get_by_role("button", name=re.compile(r"Capturar guia", re.I)).first
            if await cap_btn.count():
                await cap_btn.click(timeout=15_000)
                await asyncio.sleep(2.0)
            else:
                # Fallback via Histórico de solicitações
                await self._p.goto(self.history_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                await asyncio.sleep(3.0)
                guide_link = self._p.get_by_text(re.compile(re.escape(guide_number))).first
                await guide_link.wait_for(state="visible", timeout=15_000)
                await guide_link.click(timeout=15_000)
                await asyncio.sleep(2.0)

        await self._check_portal_instability("abrir Capturar guia")

        cap_tab = self._p.get_by_text(re.compile(r"^Capturar guia$", re.I)).first
        if await cap_tab.count():
            await cap_tab.click(timeout=10_000)
            await asyncio.sleep(1.5)

        # Trava obrigatória: só captura se a guia estiver explicitamente autorizada/aprovada
        allowed, cap_reason = can_capture_gdf_guide(await self._body_text())
        if not allowed:
            raise MaidaGdfError(
                f"Captura bloqueada para guia {guide_number}: {cap_reason}"
            )

        # 2. Marca checkbox estilizado do item (o <input type="checkbox"> nativo fica oculto)
        exec_btn = self._p.get_by_role(
            "button", name=re.compile(r"(Solicitar|Executar)\s+itens", re.I)
        ).first
        await exec_btn.wait_for(state="visible", timeout=15_000)

        checkbox = self._p.locator('input[type="checkbox"]').first
        if await checkbox.count():
            checked = False
            try:
                if await checkbox.is_checked():
                    checked = True
            except Exception:
                pass
            if not checked:
                try:
                    await checkbox.check(force=True, timeout=5_000)
                except Exception:
                    try:
                        await checkbox.click(force=True, timeout=5_000)
                    except Exception:
                        pass
                await asyncio.sleep(0.4)

            # Se o botão Executar itens ainda estiver desabilitado, clica no label/container visual do checkbox
            if await exec_btn.is_disabled():
                box_pos = await self._p.evaluate(
                    """() => {
                        const cb = document.querySelector('input[type="checkbox"]');
                        if (!cb) return null;
                        let target = cb.closest('label') || cb.parentElement;
                        for (let i = 0; i < 3 && target; i++) {
                            const r = target.getBoundingClientRect();
                            if (r.width >= 14 && r.height >= 14) {
                                target.scrollIntoView({block: 'center'});
                                const r2 = target.getBoundingClientRect();
                                return {x: r2.left + Math.min(14, r2.width / 2), y: r2.top + r2.height / 2};
                            }
                            target = target.parentElement;
                        }
                        return null;
                    }"""
                )
                if box_pos:
                    await self._p.mouse.click(box_pos["x"], box_pos["y"])
                    await asyncio.sleep(0.5)

        await exec_btn.click(timeout=15_000)
        await asyncio.sleep(3.0)
        await self._check_portal_instability("após Executar itens (captura)")

        # 3. Imprime e salva PDF (blob URL em nova aba ou download direto)
        dest.parent.mkdir(parents=True, exist_ok=True)
        print_btn = self._p.get_by_text(re.compile(r"Imprimir\s+Guia", re.I)).first
        await print_btn.wait_for(state="visible", timeout=15_000)

        loop = asyncio.get_running_loop()
        download_future: asyncio.Future[Any] = loop.create_future()

        def on_download(dl: Any) -> None:
            if not download_future.done():
                download_future.set_result(dl)

        self._context.on("download", on_download)  # type: ignore[union-attr]
        popup_page: Page | None = None
        try:
            try:
                async with self._context.expect_page(timeout=12_000) as popup_info:  # type: ignore[union-attr]
                    await print_btn.click(timeout=15_000)
                popup_page = await popup_info.value
                await asyncio.sleep(1.5)
            except Exception:
                pass

            if download_future.done():
                dl = download_future.result()
                await dl.save_as(str(dest))
                return str(dest)

            if popup_page is not None:
                pdf_b64 = await popup_page.evaluate(
                    """async (url) => {
                        const resp = await fetch(url);
                        const buf = await resp.arrayBuffer();
                        const bytes = new Uint8Array(buf);
                        let bin = '';
                        for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
                        return btoa(bin);
                    }""",
                    popup_page.url,
                )
                if pdf_b64:
                    dest.write_bytes(base64.b64decode(pdf_b64))
                    return str(dest)
        finally:
            try:
                self._context.remove_listener("download", on_download)  # type: ignore[union-attr]
            except Exception:
                pass
            if popup_page is not None:
                try:
                    await popup_page.close()
                except Exception:
                    pass

        return ""

    async def _wait_for_authorization(
        self,
        guide_number: str,
        *,
        max_wait_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Aguarda até max_wait_seconds (padrão 5 min) atualizando a página quando a guia fica Em Análise."""
        max_wait = float(self.in_analysis_wait_seconds if max_wait_seconds is None else max_wait_seconds)
        poll_interval = float(
            self.in_analysis_poll_interval_seconds
            if poll_interval_seconds is None
            else poll_interval_seconds
        )
        if max_wait <= 0:
            return {"status": "IN_ANALYSIS", "guide_number": guide_number}

        logger.info(
            "Guia GDF %s ficou EM ANÁLISE. Aguardando até %ds (atualizando a cada %ds)...",
            guide_number,
            int(max_wait),
            int(poll_interval),
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_wait
        last_parsed: dict[str, Any] = {"status": "IN_ANALYSIS", "guide_number": guide_number}

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval, remaining))
            if "/detalhes/" in self._p.url.lower():
                await self._p.reload(wait_until="domcontentloaded", timeout=self.timeout_ms)
                await asyncio.sleep(min(1.5, poll_interval))
            else:
                await self._p.goto(self.history_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                await asyncio.sleep(2.0)
                guide_link = self._p.get_by_text(re.compile(re.escape(guide_number))).first
                if await guide_link.count():
                    await guide_link.click(timeout=15_000)
                    await asyncio.sleep(2.0)
            await self._check_portal_instability("aguardando autorização (Em Análise)")
            last_parsed = parse_gdf_guide_created(await self._body_text())
            if not last_parsed.get("guide_number"):
                last_parsed["guide_number"] = guide_number
            if last_parsed["status"] == "AUTHORIZED":
                logger.info("Guia GDF %s AUTORIZADA durante a espera!", guide_number)
                return last_parsed
            if last_parsed["status"] == "DENIED":
                logger.warning("Guia GDF %s NEGADA durante a espera.", guide_number)
                return last_parsed
            logger.info(
                "Guia GDF %s ainda EM ANÁLISE (restam ~%ds)...",
                guide_number,
                max(0, int(deadline - loop.time())),
            )

        logger.warning(
            "Guia GDF %s permaneceu EM ANÁLISE após %ds. Acompanhar manualmente no portal.",
            guide_number,
            int(max_wait),
        )
        return last_parsed

    async def authorize_consultation(
        self,
        *,
        card_number: str,
        patient_cpf: str = "",
        patient_name: str,
        doctor_name: str = "",
        doctor_crm: str = "",
        cbo: str = DEFAULT_CBO,
        specialty: str = "Ginecologia e Obstetrícia",
        procedure_codes: list[str] | None = None,
        appointment_date: str = "",
        appointment_type: str = "Consulta",
        cid: str = "",
        guide_type: str = "Consulta",
        medical_order_pdf_path: str | Path | None = None,
        pdf_dest: str | Path | None = None,
    ) -> dict[str, Any]:
        """Emite e captura uma guia de Consulta ou SP/SADT (com anexo) no portal INAS — GDF Saúde."""
        codes = [str(c).strip() for c in (procedure_codes or ["10101012"]) if str(c).strip()]
        tuss_code = codes[0] if codes else "10101012"
        resolved_cid = resolve_gdf_cid(specialty, appointment_type, explicit_cid=cid)
        use_sp_sadt = _norm(guide_type) != "CONSULTA" or bool(medical_order_pdf_path)

        validated_order_pdf: Path | None = None
        if medical_order_pdf_path:
            validated_order_pdf = validate_gdf_attachment(medical_order_pdf_path)

        result: dict[str, Any] = {
            "status": "FAILED",
            "portal_unstable": False,
            "authorization": "",
            "guide_number": "",
            "auth_password": "",
            "validity_date": "",
            "pdf_path": "",
            "medical_order_attached": False,
            "guide_type": "SP/SADT" if use_sp_sadt else "Consulta",
            "screenshot_path": "",
            "steps": [],
            "errors": [],
        }

        if self.dry_run:
            result["status"] = "DRY_RUN"
            anexo_msg = f", anexo={validated_order_pdf.name}" if validated_order_pdf else ""
            tipo_label = "SP/SADT" if use_sp_sadt else "consulta"
            result["message"] = (
                f"[DRY RUN] Emitiria guia de {tipo_label} GDF Saúde para {patient_name} "
                f"(cartão={card_number}, CPF={patient_cpf}, TUSS={codes}, CID={resolved_cid}{anexo_msg})."
            )
            return result

        try:
            await self._login()
            result["steps"].append("Login GDF Saúde / Workspace concluído")

            if use_sp_sadt:
                await self._open_sp_sadt_form()
                result["steps"].append("Tela Solicitação de SP/SADT aberta")
            else:
                await self._open_consultation_form()
                result["steps"].append("Tela Solicitação de consulta aberta")

            await self._select_beneficiary(
                card_number=card_number,
                patient_cpf=patient_cpf,
                patient_name=patient_name,
            )
            result["steps"].append("Beneficiário selecionado")

            if use_sp_sadt:
                att_info = await self._fill_sp_sadt_form(
                    doctor_name=doctor_name,
                    doctor_crm=doctor_crm,
                    cbo=cbo,
                    specialty=specialty,
                    appointment_type=appointment_type,
                    procedure_codes=codes,
                    cid=resolved_cid,
                    medical_order_pdf_path=validated_order_pdf,
                )
                result["steps"].append(
                    f"Formulário SP/SADT preenchido (TUSS {codes}, CID {resolved_cid})"
                )
                if att_info.get("attached"):
                    result["medical_order_attached"] = True
                    result["steps"].append(f"Pedido médico anexado ({att_info.get('file_name')})")
            else:
                await self._fill_consultation_form(
                    doctor_name=doctor_name,
                    doctor_crm=doctor_crm,
                    cbo=cbo,
                    specialty=specialty,
                    appointment_date=appointment_date,
                    appointment_type=appointment_type,
                    tuss_code=tuss_code,
                    cid=resolved_cid,
                )
                result["steps"].append(f"Formulário preenchido (TUSS {tuss_code}, CID {resolved_cid})")

            created = await self._submit_and_confirm()
            guide_number = created.get("guide_number") or ""
            result["guide_number"] = guide_number
            result["authorization"] = guide_number
            result["steps"].append(f"Guia emitida: {guide_number} (status inicial: {created.get('status')})")

            # Mantém aprovação imediata (sem esperar 5 min quando já saiu autorizada na hora).
            # Apenas se ficar Em Análise, aguarda até 5 minutos atualizando a página.
            if created.get("status") == "IN_ANALYSIS":
                waited = await self._wait_for_authorization(guide_number)
                created = waited
                result["steps"].append(f"Após espera Em Análise: {created.get('status')}")

            if created.get("status") == "DENIED":
                result["status"] = "DENIED"
                result["denial_reason"] = "Guia negada pelo portal GDF Saúde."
                result["screenshot_path"] = await self._screenshot("negada_gdf")
                return result

            if created.get("status") != "AUTHORIZED":
                result["status"] = "IN_ANALYSIS"
                result["denial_reason"] = (
                    f"Guia GDF {guide_number} permaneceu EM ANÁLISE após aguardar "
                    f"{self.in_analysis_wait_seconds}s. Acompanhar autorização no portal."
                )
                result["screenshot_path"] = await self._screenshot("em_analise_gdf")
                return result

            dest = Path(pdf_dest) if pdf_dest else (
                self.downloads_dir / "guias" / f"guia_gdf_{guide_number}.pdf"
            )
            try:
                pdf_saved = await self._capture_and_print_guide(guide_number, dest)
                result["pdf_path"] = pdf_saved
                result["steps"].append("Guia capturada (itens executados) e PDF baixado")
                result["status"] = "AUTHORIZED"
            except MaidaPortalInstabilityError:
                raise
            except Exception as cap_exc:
                # Guia foi emitida, mas captura/PDF falhou: guarda evidência sem perder o nº da guia
                logger.warning("Guia GDF %s gerada, falha na captura/PDF: %s", guide_number, cap_exc)
                result["status"] = "IN_ANALYSIS"
                result["errors"].append(f"Guia gerada ({guide_number}), mas falhou na captura/PDF: {cap_exc}")
                result["screenshot_path"] = await self._screenshot("captura_gdf")
        except MaidaPortalInstabilityError as exc:
            logger.exception("Instabilidade de portal detectada no GDF Saúde (Maida)")
            result["status"] = "FAILED"
            result["portal_unstable"] = True
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            result["screenshot_path"] = await self._screenshot("instabilidade_gdf")
            result["body_excerpt"] = (await self._body_text())[:1500]
        except Exception as exc:
            logger.exception("Erro ao emitir guia no portal GDF Saúde (Maida)")
            result["status"] = "FAILED"
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            result["screenshot_path"] = await self._screenshot("erro_gdf")
            result["body_excerpt"] = (await self._body_text())[:1500]

        return result
