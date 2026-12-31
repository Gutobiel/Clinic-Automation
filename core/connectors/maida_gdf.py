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

Guia com pedido médico (SP/SADT), mapeada no portal em 27/12/2026: `authorize_with_order`. Aqui o programa
não escolhe opção parecida nem repete envio. O que não bate com o pedido para antes de "Enviar solicitação".
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

from core.domain.guide_decision import ANALISE, AUTORIZADA, CANCELADA, ESPERAR, EXECUTADA, NEGADA, PARCIAL, PESSOA, USAR, Decisao, Guia

logger = logging.getLogger(__name__)

DEFAULT_LOGIN_URL = "https://gdf.maida.health/sso/login"
DEFAULT_CONSULT_URL = "https://gdf.maida.health/solicitacoes/consulta"
DEFAULT_HISTORY_URL = "https://gdf.maida.health/solicitacoes/historico/solicitacao"
DEFAULT_SP_SADT_URL = "https://gdf.maida.health/solicitacoes/sp-sadt"
# De onde a página do histórico lê cada guia SP/SADT.
SP_SADT_API = "https://df-sp-sadt-api-live.gdf.live.maida.health/guiaspsadt-v2"
# E a guia de consulta (visto no portal em 29/12/2026: traz dataVencimento, 60 dias depois do pedido).
CONSULTA_API = "https://df-consulta-cadastro-api-live.gdf.live.maida.health/guia-consulta-cadastro"
DEFAULT_REQUESTER_DOCTOR = "MARCONDES CARNEIRO LEITE JUNIOR"
DEFAULT_REQUESTER_CRM = "17641"
DEFAULT_CBO = "225250"
# Antes de pedir guia de consulta: uma guia de consulta desta paciente pedida há menos de 10 dias para tudo e chama uma
# pessoa (pode ser desta consulta, pedida por outro computador ou pela equipe). Curto para não barrar o pré-natal mensal.
CONSULTA_RECENTE_DIAS = 10
# Com a conferência do iGUT (de que atendimento é cada guia), olha mais para trás: a equipe pede guia com até 3 meses de antecedência.
GUIAS_ANTES_DIAS = 90
MAX_ITENS_GUIA = 4  # o GDF aceita até 4 itens por guia SP/SADT (portal_flows.json); a conferência já barra antes


class MaidaGdfError(RuntimeError):
    """Erro genérico no fluxo do portal INAS — GDF Saúde (Maida)."""


class MaidaLookupError(MaidaGdfError):
    """Pesquisa de beneficiário, profissional ou opção obrigatória não retornou resultado."""


class MaidaPortalInstabilityError(MaidaGdfError):
    """Portal GDF Saúde / WAF retornou erro de instabilidade (400/502/503/504/500)."""


class MaidaRefusedError(MaidaGdfError):
    """O portal mostrou um aviso e não criou a guia: dá para corrigir e enviar de novo."""


class MaidaNeedsPersonError(MaidaGdfError):
    """Algo não bate, ou não dá para saber se a guia já foi pedida: uma pessoa olha antes de seguir."""


@dataclass(frozen=True)
class SpSadtRequest:
    """O que vai na guia com pedido. O portal tem de mostrar exatamente isto antes do envio."""

    card_number: str
    patient_cpf: str
    patient_name: str
    requester_name: str  # quem assinou o pedido
    requester_crm: str
    executor_name: str  # o profissional da agenda
    executor_crm: str
    specialty: str
    codes: tuple[str, ...]
    cid: str
    order_pdf: Path
    order_date: str  # AAAA-MM-DD
    # Quantidade de cada código, a de "Códigos e Guia" no iGUT (axilas bilaterais = 2). O que não estiver aqui vai com 1.
    quantities: tuple[tuple[str, int], ...] = ()
    # Pacote do mês (fisioterapia): AAAA-MM, número de sessões e o código da sessão, que acha as guias de fisioterapia.
    package_month: str = ""
    sessions: int = 0
    session_code: str = ""
    package_name: str = "fisioterapia"
    consult_codes: tuple[str, ...] = ()  # a guia da primeira consulta tem um destes: não serve de modelo para as sessões

    def quantity(self, code: str) -> int:
        return dict(self.quantities).get(code, 1)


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


GDF_NO_CBO = "999999"  # "CBO do prestador desconhecido ou não informado": é o que o GDF tem no cadastro de vários médicos


def gdf_only_cbo(options: list[str]) -> str:
    """O CBO que o cadastro do GDF tem para o profissional, quando não é o esperado: o único da lista ou o "não informado".

    A lista já é só daquele profissional. Caso real (29/12/2026): o Dr. Marcondes e outros só têm o 999999 lá, e o programa
    insistia no 225250; nas guias da equipe também sai 999999. Havendo mais de um CBO de verdade, não escolhe.
    """
    unknown = [o for o in options if _norm(o.partition(" - ")[0]) == GDF_NO_CBO]
    return unknown[0] if unknown else options[0] if len({_norm(o) for o in options}) == 1 else ""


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


def _br_date(value: Any) -> str:
    """'2026-12-28T10:00:00' -> '28/12/2026' (o histórico do GDF manda a data assim)."""
    text = str(value or "")[:10]
    return "/".join(reversed(text.split("-"))) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else text or "?"


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _doctor(name: str) -> str:
    return re.sub(r"^DRA?\.? ", "", _norm(name))


def sp_sadt_rules(rules: dict[str, Any], codes: tuple[str, ...] | list[str]) -> dict[str, Any]:
    """As regras da guia para estes códigos: o tipo de atendimento muda com o que é pedido (terapia, consulta, exame)."""
    table = {k: v for k, v in (rules.get("tipo_atendimento_por_codigo") or {}).items() if k != "_"}
    kinds = {table[c] for c in codes if c in table}
    if len(kinds) > 1:
        raise MaidaNeedsPersonError(f"Os códigos {', '.join(codes)} pedem tipos de atendimento diferentes ({', '.join(sorted(kinds))}).")
    return {**rules, "tipo_atendimento": kinds.pop()} if kinds else dict(rules)


def gdf_professional_matches(option: str, name: str) -> bool:
    """'17506 - MARCIA MARIA HOLANDA RODRIGUES VASCONCEL': o portal corta o nome em 40 letras."""
    shown, wanted = _norm(option.partition(" - ")[2]), _doctor(name)
    return bool(wanted) and shown in (wanted, wanted[:40].strip())


def gdf_professional_option(option: str, name: str, crm: str) -> bool:
    """A opção certa para o profissional. O mesmo CRM é de várias pessoas, em estados diferentes: quem decide é o nome.

    O nome inteiro serve com o CRM igual ou sem CRM. O nome com menos sobrenomes só serve com o CRM igual. Caso real (30/12/2026):
    no GDF a equipe escolhe "CAMILA LOPES GUERRA", e no iGUT ela é "CAMILA LOPES GUERRA DE OLIVEIRA"."""
    number, shown = _digits(option.partition(" - ")[0]), option.partition(" - ")[2]
    if gdf_professional_matches(option, name):
        return _digits(crm) in ("", number)
    return bool(_digits(crm)) and _digits(crm) == number and nome_abreviado(_doctor(name), shown)


def gdf_beneficiary_matches(row: str, *, name: str, card: str, cpf: str) -> bool:
    """A linha da busca serve com o nome inteiro e a mesma carteirinha (ou, sem ela, o mesmo CPF)."""
    numbers = {_digits(n) for n in re.findall(r"\d[\d.\-/ ]*\d", row)}
    number = _digits(card) or _digits(cpf)
    return bool(number) and number in numbers and bool(_norm(name)) and _norm(name) in _norm(row)


def nome_abreviado(completo: str, no_portal: str) -> bool:
    """O portal guarda o mesmo nome com menos sobrenomes ("ANA LIMA" para "ANA LIMA COSTA DE SOUZA"). Sobrenome diferente não serve."""
    todos, curto = _norm(completo).split(), _norm(no_portal).split()
    if not 2 <= len(curto) < len(todos) or curto[0] != todos[0]:
        return False
    resto = iter(todos)
    return all(palavra in resto for palavra in curto)  # na mesma ordem


def parse_sp_sadt_summary(body: str) -> dict[str, list[str]]:
    """Lê "Resumo - Solicitação de SP/SADT", em que cada título numerado vem seguido do valor."""
    lines = [line.strip() for line in (body or "").splitlines() if line.strip()]
    found: dict[str, list[str]] = {}
    for title, value in zip(lines, lines[1:]):
        numbered = re.match(r"\d+\s*-\s*(.+)$", title)
        if numbered:
            found.setdefault(_norm(numbered[1]), []).append(value)
    if "Anexos" in lines:
        found["ANEXOS"] = lines[lines.index("Anexos") + 1 :]
    return found


def check_sp_sadt_summary(body: str, request: SpSadtRequest, rules: dict[str, str], *, portal_name: str = "") -> list[str]:
    """O que está diferente entre o resumo do portal e o pedido. Lista vazia libera o envio. `portal_name`: o nome curto já provado."""
    seen = parse_sp_sadt_summary(body)

    def first(title: str) -> str:
        return (seen.get(title) or [""])[0]

    wrong = []
    if _digits(first("NUMERO DA CARTEIRA")) != _digits(request.card_number):
        wrong.append("a carteirinha")
    if _norm(first("NOME")) not in {_norm(request.patient_name), _norm(portal_name)} - {""}:
        wrong.append("o nome da paciente")
    if _norm(first("NOME DO PROFISSIONAL SOLICITANTE")) not in (_doctor(request.requester_name), _doctor(request.requester_name)[:40].strip()):
        wrong.append("o profissional solicitante")
    if _digits(first("NUMERO DO CONSELHO")) != _digits(request.requester_crm):
        wrong.append("o CRM do solicitante")
    shown_codes, shown_qty = seen.get("CODIGO DO PROCEDIMENTO") or [], seen.get("QTDE. SOLICITADA") or []
    if sorted(shown_codes) != sorted(request.codes):
        wrong.append("os códigos")
    if len(shown_qty) != len(shown_codes) or sorted(zip(shown_codes, shown_qty)) != sorted((c, str(request.quantity(c))) for c in request.codes):
        wrong.append("a quantidade")
    if _norm(first("TIPO DE ATENDIMENTO")) != _norm(rules["tipo_atendimento"].partition(" - ")[2]):
        wrong.append("o tipo de atendimento")
    if sum(_norm(line) == _norm(rules["anexo"]) for line in seen.get("ANEXOS") or []) != 1:
        wrong.append("o pedido médico anexado")
    return wrong


def gdf_situation(situation: str) -> str:
    """A situação do histórico nas palavras da regra de decisão. O que não é resposta final ainda está com o convênio."""
    text = _norm(situation).replace("_", " ")
    if "PARCIAL" in text:
        return PARCIAL
    return {"AUTORIZADA": AUTORIZADA, "EXECUTADA": EXECUTADA, "CAPTURADA": EXECUTADA, "NEGADA": NEGADA, "CANCELADA": CANCELADA}.get(text, ANALISE)


LIMITE_DO_PERIODO = "quantidade máxima"  # "O beneficiário atingiu a quantidade máxima de solicitações do item para o período."


def denial_text(details: dict[str, Any]) -> str:
    """Por que o GDF negou, pelas críticas de cada item da guia. Vazio quando nenhum item foi negado ou o portal não diz."""
    items = details.get("procedimentosSolicitados") or [(details.get("dadosAtendimento") or {}).get("procedimento") or {}]
    said = [str(c.get("mensagem") or "").strip() for i in items if "NEGAD" in str(i.get("status") or "").upper() for c in i.get("criticas") or [] if isinstance(c, dict)]
    return " ".join(dict.fromkeys(m for m in said if m))


def gdf_guide_status(situation: str) -> str:
    """Situação da guia no histórico do portal. O que não for resposta final conhecida fica com uma pessoa ou em análise."""
    text = _norm(situation).replace("_", " ")
    if text in ("AUTORIZADA", "EXECUTADA", "CAPTURADA"):
        return "AUTHORIZED"
    if text == "NEGADA":
        return "DENIED"
    if "CANCELADA" in text or "PARCIAL" in text or "AGUARDANDO DOCUMENTACAO" in text:
        return "NEEDS_PERSON"
    return "IN_ANALYSIS"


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

    card_confirmed = ""  # a carteirinha com que o portal achou esta paciente (vazia se ele a achou pelo CPF ou pelo nome)

    def __init__(
        self,
        *,
        login_url: str | None = None,
        consult_url: str | None = None,
        history_url: str | None = None,
        sp_sadt_url: str | None = None,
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
        self.history_url = history_url or os.getenv("GDF_SAUDE_HISTORY_URL") or DEFAULT_HISTORY_URL
        self.sp_sadt_url = sp_sadt_url or os.getenv("GDF_SAUDE_SP_SADT_URL") or DEFAULT_SP_SADT_URL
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
        self._names: dict[tuple[str, str], set[str]] = {}  # (carteirinha, CPF) -> nomes que o GDF guarda para ela
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._history: dict[str, Any] = {}  # como a página do histórico lê as guias desta clínica
        self._clinica: tuple[str, list[dict[str, Any]]] | None = None  # conferência: o histórico inteiro da clínica desde um dia, lido uma vez
        self._form_open = False  # guia preenchida na tela: ler o histórico não pode sair dela
        self.on_number: Callable[[str], None] | None = None  # chamado assim que o número da guia aparece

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
            # "Workspace" também é o título da página: aí o perfil é o cartão de prestadores.
            provider = self._p.get_by_text(re.compile(r"Gest[aã]o para prestadores", re.I)).first
            if "selecionar-perfil" in self._p.url.lower() and await provider.count():
                await provider.click(timeout=15_000)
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

    _ROWS = """() => {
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
        window.__linhas = pool;
        return pool.map(el => (el.innerText || '').trim());
    }"""

    def _short_name(self, name: str, card_number: str, patient_cpf: str) -> str:
        """O nome com menos sobrenomes que o GDF guarda, só quando uma guia do histórico prova o mesmo CPF e a mesma carteirinha.

        Caso real (30/12/2026): no GDF, só o primeiro nome e um sobrenome; no iGUT, o nome inteiro. A busca parava em "não mostrou este nome"."""
        seen = self._names.get((_digits(card_number), _digits(patient_cpf)), set())
        return next((n for n in sorted(seen) if nome_abreviado(name, n)), "")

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
        other_name = False

        names = [n for n in (patient_name, self._short_name(patient_name, card_number, patient_cpf)) if n]
        for label, term in attempts:
            await search_input.click()
            await search_input.fill("")
            await search_input.fill(term)
            # A guia sai para quem for escolhido aqui: só serve a linha com o nome e o número da agenda.
            rows: list[str] = []
            good: list[int] = []
            for _ in range(8):  # o portal pode demorar a responder à busca
                await asyncio.sleep(1.0)
                rows = await self._p.evaluate(self._ROWS)
                good = [
                    i for i, row in enumerate(rows)
                    if any(gdf_beneficiary_matches(row, name=n, card=card_number if label == "carteirinha" else "", cpf=patient_cpf) for n in names)
                ]
                if good:
                    break
            other_name = other_name or bool(rows and not good)
            if len(good) != 1:
                continue
            patient_name = next(n for n in names if _norm(n) in _norm(rows[good[0]]))  # como está escrito no portal
            hit = await self._p.evaluate(
                """i => {
                    const target = window.__linhas[i].querySelector('button, a') || window.__linhas[i];
                    target.scrollIntoView({block: 'center'});
                    const rect = target.getBoundingClientRect();
                    return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2};
                }""",
                good[0],
            )

            await self._p.mouse.click(hit["x"], hit["y"])
            form_opened = False
            for _ in range(6):
                await asyncio.sleep(0.5)
                body_now = _norm(await self._body_text())
                if "CONTRATADO EXECUTANTE" in body_now or "PROFISSIONAL EXECUTANTE" in body_now:
                    form_opened = True
                    break

            # Fallbacks caso o componente React exija clique no texto exato ou teclado
            # Só pelo nome, apenas quando uma linha só tem este nome: outra pessoa pode ter o nome igual.
            if not form_opened and sum(_norm(patient_name) in _norm(row) for row in rows) == 1 and (patient_name or "").strip():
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

            if not form_opened and len(rows) == 1:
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
                logger.info("GDF Beneficiário selecionado pela busca por %s", label)
                self.card_confirmed = card_digits if label == "carteirinha" else ""
                return

        if other_name:
            raise MaidaNeedsPersonError(
                "No GDF, a busca pela carteirinha e pelo CPF não mostrou este nome com este número. "
                "Confira o cadastro da paciente antes de pedir a guia."
            )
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

    async def _choose_requester(self, doctor_name: str, doctor_crm: str) -> str:
        """Solicitante da consulta: quem atende, como a equipe faz (Lucas, 30/12/2026). Sem CRM, ou fora da lista do GDF, o Dr. Marcondes."""
        both = [(doctor_name, _digits(doctor_crm)), (DEFAULT_REQUESTER_DOCTOR, DEFAULT_REQUESTER_CRM)]
        people = [(name, crm) for name, crm in both if name and crm]
        for position, (name, crm) in enumerate(people, 1):
            try:
                return await self._choose(
                    "Profissional solicitante", name,
                    lambda option, name=name, crm=crm: gdf_professional_matches(option, name) and _digits(option.partition(" - ")[0]) == crm,
                    searches=[t for t in dict.fromkeys([crm, *build_gdf_doctor_search_terms(_doctor(name))]) if t],
                )
            except MaidaLookupError as exc:
                if position == len(people):
                    raise
                logger.info("GDF: %s Vai o solicitante de sempre.", exc)
        raise MaidaLookupError("Sem médico solicitante para a guia do GDF.")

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
    ) -> None:
        # 1. Contratado solicitante: só o médico certo e só o CBO exato, como na guia com pedido.
        # Antes pegava o primeiro da lista quando não achava, e deixava o CBO vazio se a lista ainda não tinha chegado.
        await self._choose_requester(doctor_name, doctor_crm)
        await asyncio.sleep(1)  # a lista de CBO depende do profissional
        await self._choose("Código CBO", "999999", lambda option: _norm(option.partition(" - ")[0]) == "999999")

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

        # CBO do executante (2ª ocorrência de "Código CBO" na página; lista vinculada ao médico selecionado).
        # Só o CBO do cadastro: antes, sem ele na lista, pegava "ginecologista", "pediatra" ou o primeiro,
        # e a guia de uma mastologista sairia como ginecologista.
        # `_choose` espera a lista chegar: olhando uma vez só, com o portal lento, três consultas pararam aqui (29/12/2026).
        picked_cbo = await self._choose(
            "Código CBO", cbo or f"o CBO de {doctor_name}", lambda option: bool(cbo) and _norm(option.partition(" - ")[0]) == _norm(cbo),
            occurrence=1, fallback=gdf_only_cbo)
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

    async def _submit_and_confirm(
        self, sent: Callable[[], None] | None = None, ready: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        next_btn = self._p.get_by_role("button", name=re.compile(r"Pr[oó]ximo", re.I)).first
        await next_btn.click(timeout=15_000)
        await asyncio.sleep(2.5)
        await self._check_portal_instability("avançar para resumo")

        body_summary = await self._body_text()
        if "PREENCHA ESTE CAMPO" in _norm(body_summary):
            raise MaidaGdfError(
                f"Formulário GDF Saúde recusou envio por campo obrigatório faltante: {body_summary[:400]}"
            )

        # Campo obrigatório vazio: o navegador mostra um balão e o portal não avança. Diz qual é, sem esperar à toa.
        empty = await self._p.evaluate(
            r"""() => [...document.querySelectorAll('input:invalid, select:invalid, textarea:invalid')].filter(e => e.offsetParent).map(e => {
                let box = e.parentElement;
                for (let i = 0; i < 4 && box && !box.querySelector('label'); i++) box = box.parentElement;
                const label = box && box.querySelector('label');
                return ((label && label.innerText) || e.placeholder || e.name || 'campo sem nome').replace('*', '').trim();
            })"""
        )
        if empty and "RESUMO" not in _norm(body_summary):
            raise MaidaLookupError(f"O GDF não avançou: falta preencher {', '.join(dict.fromkeys(empty))}. Nada foi enviado.")
        conclude_btn = self._p.locator(
            'button:visible:not([disabled])',
            has_text=re.compile(r"^Concluir$", re.I),
        ).first
        await conclude_btn.wait_for(state="visible", timeout=20_000)
        await conclude_btn.scroll_into_view_if_needed()
        if ready:
            await ready()
        if sent:
            sent()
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

        # A guia com pedido pode ter até quatro itens: marca todos.
        boxes = self._p.locator('input[type="checkbox"]')
        for index in range(await boxes.count()):
            checkbox = boxes.nth(index)

            async def checked() -> bool:
                try:
                    return await checkbox.is_checked()
                except Exception:
                    return False

            if not await checked():
                try:
                    await checkbox.check(force=True, timeout=5_000)
                except Exception:
                    try:
                        await checkbox.click(force=True, timeout=5_000)
                    except Exception:
                        pass
                await asyncio.sleep(0.4)

            # Se este item não ficou marcado, ou o botão continua desligado, clica no label/container visual do checkbox
            if not await checked() or await exec_btn.is_disabled():
                box_pos = await self._p.evaluate(
                    """i => {
                        const cb = document.querySelectorAll('input[type="checkbox"]')[i];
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
                    }""",
                    index,
                )
                if box_pos:
                    await self._p.mouse.click(box_pos["x"], box_pos["y"])
                    await asyncio.sleep(0.5)

        await exec_btn.click(timeout=15_000)
        await asyncio.sleep(3.0)
        await self._check_portal_instability("após Executar itens (captura)")
        return await self._print_guide(dest)

    async def _print_guide(self, dest: Path) -> str:
        """Imprime e salva o PDF da guia aberta (blob URL em nova aba ou download direto)."""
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
        pdf_dest: str | Path | None = None,
        sent: Callable[[], None] | None = None,
        guide_check: Any = None,
    ) -> dict[str, Any]:
        """Emite e captura uma guia de Consulta no portal INAS — GDF Saúde (Maida).

        `sent` é chamado logo antes do clique que pede a guia: se o programa parar ali, a próxima execução procura em vez de repetir.
        """
        codes = [str(c).strip() for c in (procedure_codes or ["10101012"]) if str(c).strip()]
        tuss_code = codes[0] if codes else "10101012"
        resolved_cid = resolve_gdf_cid(specialty, appointment_type, explicit_cid=cid)

        result: dict[str, Any] = {
            "status": "FAILED",
            "portal_unstable": False,
            "authorization": "",
            "guide_number": "",
            "auth_password": "",
            "validity_date": "",
            "pdf_path": "",
            "screenshot_path": "",
            "steps": [],
            "errors": [],
        }

        if self.dry_run:
            result["status"] = "DRY_RUN"
            result["message"] = (
                f"[DRY RUN] Emitiria guia de consulta GDF Saúde para {patient_name} "
                f"(cartão={card_number}, CPF={patient_cpf}, TUSS={tuss_code}, CID={resolved_cid})."
            )
            return result

        try:
            await self._login()
            result["steps"].append("Login GDF Saúde / Workspace concluído")

            # Outro computador (ou a equipe) pode já ter pedido a guia desta consulta, e ela ainda não estar no iGUT
            # (em análise, ou pedida agora há pouco). O histórico do próprio GDF é o mesmo para todos: olha antes.
            same_patient = {"card_number": card_number, "patient_cpf": patient_cpf}
            known: list[dict[str, Any]] = []
            if guide_check:
                known, mine = await self._before_request(guide_check, **same_patient, codes=(tuss_code,), consulta=True, steps=result["steps"])
                if mine:
                    await self._follow(mine, result, pdf_dest, **same_patient, since=str(mine["data"])[:10])
                    return result
            recentes = [] if guide_check else await self.recent_consultation_guides(**same_patient)
            if recentes:
                quais = "; ".join(
                    f"nº {g.get('numeroGuia') or g.get('numeroGuiaPrestador') or 'sem número'} de {_br_date(g.get('data'))}"
                    f" ({str(g.get('situacaoAtual') or '').replace('_', ' ').lower()})" for g in recentes)
                raise MaidaNeedsPersonError(
                    f"O GDF já tem guia de consulta desta paciente pedida nos últimos {CONSULTA_RECENTE_DIAS} dias ({quais}). "
                    "Confira se é desta consulta; o programa não pede outra."
                )
            if not guide_check:
                result["steps"].append("Histórico do GDF conferido: nenhuma guia de consulta recente")

            await self._open_consultation_form()
            result["steps"].append("Tela Solicitação de consulta aberta")

            await self._select_beneficiary(
                card_number=card_number,
                patient_cpf=patient_cpf,
                patient_name=patient_name,
            )
            result["steps"].append("Beneficiário selecionado")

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

            async def ready() -> None:
                if guide_check:
                    await self._still_none(known, **same_patient, codes=(tuss_code,), consulta=True)

            created = await self._submit_and_confirm(sent, ready)
            guide_number = created.get("guide_number") or ""
            if guide_number and self.on_number:  # guarda já: se algo falhar daqui em diante, o número não se perde
                self.on_number(guide_number)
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
                result["igut_print"] = "em_analise"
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
                # A tela não mostra a senha; o histórico mostra. Sem ela, o iGUT ficaria com a senha de uma guia antiga.
                try:
                    since = datetime.now().date().isoformat()
                    for guide in await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=since):
                        if _digits(guide_number) and _digits(guide.get("numeroGuia")) == _digits(guide_number):
                            result["auth_password"] = str(guide.get("senha") or "")
                except Exception as exc:  # a guia está autorizada; a senha fica para conferir
                    result["errors"].append(f"Não li a senha da guia {guide_number} no histórico do GDF: {exc}")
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
        except MaidaNeedsPersonError as exc:
            result.update(status="NEEDS_PERSON", denial_reason=str(exc), errors=[str(exc)], screenshot_path=await self._screenshot("conferir_gdf"))
        except Exception as exc:
            logger.exception("Erro ao emitir guia no portal GDF Saúde (Maida)")
            result["status"] = "FAILED"
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            result["screenshot_path"] = await self._screenshot("erro_gdf")
            result["body_excerpt"] = (await self._body_text())[:1500]

        return result

    # ------------------------------------------------------------------ guia com pedido médico (SP/SADT)

    _FIELD = r"""([label, occurrence]) => {
        const norm = s => (s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace('*', '').replace(/\s+/g, ' ').trim().toUpperCase();
        const title = [...document.querySelectorAll('label')].filter(e => e.offsetParent && norm(e.innerText) === norm(label))[occurrence];
        const box = title && title.parentElement.querySelector('input[role=combobox]');
        if (!box) return null;
        const copy = title.parentElement.cloneNode(true);  // sem a lista aberta: opção na lista não é campo preenchido
        copy.querySelectorAll("[id*='-option'], [id*='-listbox']").forEach(e => e.remove());
        return {id: box.id, disabled: box.disabled, text: copy.textContent};
    }"""
    _TYPING_MS = 40

    async def _field(self, label: str, occurrence: int = 0) -> dict[str, Any]:
        field = await self._p.evaluate(self._FIELD, [label, occurrence])
        if not field:
            raise MaidaLookupError(f"Não achei o campo '{label}' na guia do GDF.")
        return field

    async def _choose(
        self, label: str, wanted: str, accept: Callable[[str], bool], *, searches: list[str] | None = None, occurrence: int = 0,
        fallback: Callable[[list[str]], str] | None = None,
    ) -> str:
        """Escolhe numa lista só quando exatamente uma opção serve. Nunca fica com uma parecida.

        `fallback` recebe a lista inteira, já parada, quando nenhuma opção serve, e diz qual usar (ou vazio).
        """
        field = await self._field(label, occurrence)
        if field["disabled"]:
            raise MaidaLookupError(f"O campo '{label}' está bloqueado na guia do GDF.")
        options = f"[id^='{field['id'].removesuffix('-input')}-option']"
        await self._p.locator(f"[id='{field['id']}']").click(force=True)
        for search in searches or [""]:
            if search:
                await self._p.keyboard.press("Control+A")
                await self._p.keyboard.type(search, delay=self._TYPING_MS)
            shown: list[str] = []
            still = 0  # quantas vezes seguidas a lista veio igual
            for _ in range(30):
                await asyncio.sleep(0.3)
                now = await self._p.evaluate(
                    r"s => [...document.querySelectorAll(s)].map(e => e.textContent.replace(/\s+/g, ' ').trim())", options
                )
                good = [option for option in now if accept(option)]
                settled, shown = now == shown, now
                still = still + 1 if settled and now else 0
                if not good and fallback and still >= 5 and (other := fallback(now)):
                    good = [other]
                if not good or not settled:  # a lista ainda está mudando
                    continue
                if len({_norm(option) for option in good}) > 1:  # a mesma opção repetida na lista é uma só
                    raise MaidaLookupError(f"No campo '{label}' do GDF há {len(good)} opções iguais a {wanted}.")
                # Pelo texto inteiro, nunca pela posição: a resposta da busca pode redesenhar a lista no meio do clique.
                text = re.compile(r"^\s*" + r"\s+".join(map(re.escape, good[0].split())) + r"\s*$")
                try:
                    await self._p.locator(options).filter(has_text=text).first.click(timeout=2_000)
                except PlaywrightError:
                    continue
                for _ in range(10):  # com o portal lento, o campo demora a mostrar o que foi escolhido
                    await asyncio.sleep(0.5)
                    if _norm(good[0]) in _norm((await self._field(label, occurrence))["text"]):
                        return good[0]
                raise MaidaLookupError(f"O campo '{label}' do GDF não ficou com {wanted}.")
        await self._p.keyboard.press("Escape")
        raise MaidaLookupError(f"No campo '{label}' do GDF não há a opção {wanted}.")

    async def _button(self, name: str) -> Any:
        """O único botão visível e ligado com esse texto."""
        found = self._p.locator("button:not([disabled])").filter(has_text=re.compile(rf"^\W*{re.escape(name)}\W*$", re.I)).filter(visible=True)
        try:
            await found.first.wait_for(state="visible", timeout=15_000)
        except PlaywrightError as exc:
            raise MaidaLookupError(f"Não achei o botão '{name}' na guia do GDF.") from exc
        if await found.count() != 1:
            raise MaidaLookupError(f"Há {await found.count()} botões '{name}' na guia do GDF. Não sei qual é o certo.")
        return found.first

    async def _open_sp_sadt_form(self) -> None:
        await self._p.goto(self.sp_sadt_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        await asyncio.sleep(1.5)
        await self._close_comunicado_modal()
        await self._check_portal_instability("abrir Solicitação de SP/SADT")
        await self._p.locator('input[placeholder*="benefici" i]').first.wait_for(state="visible", timeout=20_000)

    async def _fill_sp_sadt(self, request: SpSadtRequest, rules: dict[str, str]) -> None:
        """Preenche a guia, anexa o pedido e confere no formulário e no resumo. Não envia."""
        picked: list[tuple[str, int, str]] = []

        async def choose(label: str, wanted: str, accept: Callable[[str], bool], *, occurrence: int = 0, **how: Any) -> None:
            picked.append((label, occurrence, await self._choose(label, wanted, accept, occurrence=occurrence, **how)))

        def exact(text: str) -> Callable[[str], bool]:
            return lambda option: _norm(option) == _norm(text)

        def code(value: str) -> Callable[[str], bool]:
            return lambda option: _norm(option.partition(" - ")[0]) == _norm(value)

        def doctor(name: str, crm: str) -> tuple[Callable[[str], bool], list[str]]:
            """O mesmo CRM é de várias pessoas, em estados diferentes: quem decide é o nome inteiro."""
            def accept(option: str) -> bool:
                return gdf_professional_option(option, name, crm)
            return accept, [t for t in dict.fromkeys([_digits(crm), *build_gdf_doctor_search_terms(_doctor(name))]) if t]

        accept, searches = doctor(request.requester_name, request.requester_crm)
        await choose("Profissional solicitante", request.requester_name, accept, searches=searches)
        await asyncio.sleep(1)  # a lista de CBO depende do profissional
        await choose("Código CBO", rules["cbo"], code(rules["cbo"]))
        await choose("Regime de Atendimento", rules["regime"], exact(rules["regime"]))
        specialty = resolve_gdf_specialty(request.specialty)
        await choose("Especialidade da guia", specialty, exact(specialty), searches=[specialty])
        await choose("Caráter do Atendimento", rules["carater"], exact(rules["carater"]))
        await choose("Tipo de Atendimento", rules["tipo_atendimento"], exact(rules["tipo_atendimento"]))
        cid = _norm(request.cid).replace(".", "")
        await choose("CID-10 (Principal)", cid, code(cid), searches=[cid])
        accept, searches = doctor(request.executor_name, request.executor_crm)
        await choose("Profissional executante", request.executor_name, accept, searches=searches)
        await asyncio.sleep(1)
        await choose("Código CBO", rules["cbo"], code(rules["cbo"]), occurrence=1, fallback=gdf_only_cbo)

        row = r"^\s*(\d{10}|\d{8})\s+\S.*?\s(\d+)\s*$"
        for item in request.codes:
            if len(item) == 10:  # dispositivo do DIU: a equipe lança na tabela 20 (guias lidas no GDF em 30/12/2026)
                await self._choose("Tabela", rules["tabela_dispositivo"], code(rules["tabela_dispositivo"]))
            else:
                await self._choose("Tabela", rules["tabela"], exact(rules["tabela"]))
            await asyncio.sleep(0.8)
            await self._choose("Código e descrição do procedimento ou item", item, code(item), searches=[item])
            for _ in range(request.quantity(item)):  # o campo começa em 0; cada clique no "+" soma 1
                await self._p.locator("label", has_text="Quantidade").locator("xpath=../button").last.click(timeout=10_000)
                await asyncio.sleep(0.4)
            await (await self._button("Adicionar")).click(timeout=10_000)
            # O GDF confere o item antes de pôr na lista; para alguns códigos isso demora.
            for _ in range(30):
                await asyncio.sleep(0.5)
                if item in [shown for shown, _ in re.findall(row, await self._body_text(), re.M)]:
                    break
            else:
                raise MaidaLookupError(f"O GDF não pôs o item {item} na guia depois de 15 segundos.")
        added = re.findall(row, await self._body_text(), re.M)
        if sorted(added) != sorted((item, str(request.quantity(item))) for item in request.codes):
            raise MaidaLookupError("Os códigos ou as quantidades que ficaram na guia do GDF não são os do pedido.")

        await (await self._button("Anexar arquivo")).click(timeout=10_000)
        await asyncio.sleep(1)
        await self._choose("Tipo de documento", rules["anexo"], exact(rules["anexo"]))
        await self._p.locator("input[type=file]").first.set_input_files(str(request.order_pdf))
        await asyncio.sleep(1)
        await (await self._button("Concluir")).click(timeout=10_000)
        await asyncio.sleep(1.5)

        # Um campo pode apagar outro, e o resumo não mostra o CID nem o executante: confere os dois lugares.
        for label, occurrence, text in picked:
            if _norm(text) not in _norm((await self._field(label, occurrence))["text"]):
                raise MaidaLookupError(f"O campo '{label}' da guia do GDF mudou sozinho depois de preenchido.")
        await (await self._button("Próximo")).click(timeout=10_000)
        for _ in range(30):
            await asyncio.sleep(0.5)
            body = await self._body_text()
            if "RESUMO - SOLICITACAO DE SP/SADT" in _norm(body):
                break
        else:
            missing = "falta um campo obrigatório" if "PREENCHA ESTE CAMPO" in _norm(body) else "o resumo não abriu"
            raise MaidaLookupError(f"O GDF não aceitou o preenchimento: {missing}.")
        wrong = check_sp_sadt_summary(body, request, rules, portal_name=self._short_name(request.patient_name, request.card_number, request.patient_cpf))
        if wrong:
            raise MaidaNeedsPersonError(f"No resumo do GDF está diferente do pedido: {', '.join(wrong)}. Nada foi enviado.")

    # -- histórico: o que já foi pedido e a resposta do convênio

    async def _open_history(self) -> None:
        """Abre o histórico e guarda como a própria página lê as guias desta clínica. Se não abrir, tenta mais duas vezes."""
        for again in (True, True, False):
            try:
                return await self._open_history_once()
            except (MaidaGdfError, PlaywrightError):
                if not again:
                    raise
                await asyncio.sleep(self._HISTORY_RETRY_SECONDS)

    _HISTORY_RETRY_SECONDS = 4.0

    async def _open_history_once(self) -> None:
        found: dict[str, Any] = {}

        def listen(request: Any) -> None:
            provider = re.search(r"historico/prestador\?(?:.*&)?idPrestador=([\w-]+)", request.url)
            if provider and request.method == "GET":
                keep = {k: v for k, v in request.headers.items() if k in ("authorization", "accept", "origin", "referer") or k.startswith("x-")}
                found.update(url=request.url.split("?")[0], provider=provider[1], headers=keep)

        self._p.on("request", listen)
        try:
            await self._p.goto(self.history_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            for _ in range(60):
                if found:
                    break
                await asyncio.sleep(0.3)
        finally:
            self._p.remove_listener("request", listen)
        if not found:
            await self._check_portal_instability("abrir o histórico")
            raise MaidaGdfError("O histórico de guias do GDF não abriu, em 3 tentativas. Nada foi pedido. Tente de novo mais tarde.")
        self._history = found

    async def _get(self, url: str) -> Any:
        """Só leitura: com o portal lento, tenta de novo. O erro sai sem o texto do Playwright, que mostra a chave da sessão."""
        for _ in range(3):
            try:
                return await self._context.request.get(url, headers=self._history["headers"], timeout=20_000)  # type: ignore[union-attr]
            except PlaywrightError as exc:
                logger.info("GDF: a leitura das guias não respondeu (%s).", type(exc).__name__)
        raise MaidaGdfError("O GDF não respondeu ao ler as guias, em 3 tentativas. Tente de novo em alguns minutos.")

    async def _read(self, url: str) -> dict[str, Any]:
        for retry in (not self._form_open, False):
            if not self._history:
                if self._form_open:  # abrir o histórico agora tiraria a guia preenchida da tela
                    raise MaidaGdfError("O GDF não deixou conferir o histórico logo antes do envio. Nada foi enviado.")
                await self._open_history()
            answer = await self._get(url)
            if answer.ok:
                return await answer.json()
            if answer.status != 401 or not retry:
                raise MaidaGdfError(f"O GDF não mostrou as guias (erro {answer.status}).")
            self._history = {}  # a sessão da página venceu: abre de novo
        raise AssertionError("inalcançável")

    async def patient_guides(self, *, card_number: str, patient_cpf: str, since: str) -> list[dict[str, Any]]:
        """Guias desta beneficiária no histórico da clínica desde `since` (AAAA-MM-DD), da mais nova para a mais antiga."""
        card, cpf = _digits(card_number), _digits(patient_cpf)

        def dela(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if card and len(cpf) == 11:
                self._names.setdefault((card, cpf), set()).update(
                    str(g.get("nomeBeneficiario") or "") for g in rows
                    if _digits(g.get("codBeneficiario")) == card and _digits(g.get("cpfBeneficiario")) == cpf)
            return [g for g in rows if str(g.get("data") or "")[:10] >= since
                    and ((card and _digits(g.get("codBeneficiario")) == card) or (cpf and _digits(g.get("cpfBeneficiario")) == cpf))]

        if self._clinica and self._clinica[0] <= since:
            return dela(self._clinica[1])
        return dela(await self._clinic_rows(since))

    async def _clinic_rows(self, since: str) -> list[dict[str, Any]]:
        """As guias desta clínica desde `since`, de todas as pacientes, da mais nova para a mais antiga."""
        if not self._history:
            await self._open_history()
        every: list[dict[str, Any]] = []
        for page in range(40):
            url = f"{self._history['url']}?idPrestador={self._history['provider']}&page={page}&size=100"
            rows = (await self._read(url)).get("content") or []
            every += rows
            if len(rows) < 100 or str(rows[-1].get("data") or "")[:10] < since:
                return every
        raise MaidaGdfError("O histórico do GDF é maior do que o esperado; não deu para ver se a guia já existe.")

    async def abrir_para_ler(self, since: str) -> None:
        """Conferência sem gravar: entra e lê o histórico da clínica uma vez, para todas as pacientes. Nunca usar para pedir guia."""
        await self._login()
        self._clinica = (since, await self._clinic_rows(since))

    async def olhar(self, check: Any, *, card_number: str, patient_cpf: str, patient_name: str = "", codes: tuple[str, ...], consulta: bool) -> Decisao:
        """A decisão que a execução tomaria com as guias que a paciente já tem no GDF. Só lê."""
        since = (date.today() - timedelta(days=GUIAS_ANTES_DIAS)).isoformat()
        rows = await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=since)
        return await check.decidir([g for g, _ in await self._as_guides(rows, codes, consulta)])

    async def _why_denied(self, guide: dict[str, Any]) -> str:
        """O motivo da negativa, como o GDF escreve em cada item. A guia já foi negada: sem conseguir ler, manda ver no portal."""
        try:
            text = denial_text(await self._read(f"{SP_SADT_API if guide.get('tipoGuia') == 'SP_SADT' else CONSULTA_API}/{guide['idGuia']}"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Não li o motivo da negativa no GDF: %s", exc)
            text = ""
        return f'Motivo no portal: "{text}"' if text else "O motivo está na carta de negativa, no portal."

    async def _as_guides(self, rows: list[dict[str, Any]], codes: tuple[str, ...], consulta: bool) -> list[tuple[Guia, dict[str, Any]]]:
        """As guias do histórico que têm a ver com este pedido, na forma da regra de decisão: consulta com consulta, exame com exame."""
        found = []
        for row in rows:
            if (row.get("tipoGuia") == "GUIA_DE_CONSULTA") != consulta:
                continue
            details = await self._read(f"{CONSULTA_API if consulta else SP_SADT_API}/{row['idGuia']}")
            asked = frozenset() if consulta else frozenset(str(i.get("codigoProcedimento")) for i in details.get("procedimentosSolicitados") or [])
            if not consulta and not asked & set(codes):
                continue
            expires = str(details.get("dataVencimento") or "")[:10]
            found.append((Guia(
                numero=str(row.get("numeroGuia") or row.get("numeroGuiaPrestador") or ""), pedida_em=date.fromisoformat(str(row["data"])[:10]),
                situacao=gdf_situation(str(row.get("situacaoAtual") or "")), codigos=asked, consulta=consulta,
                validade=date.fromisoformat(expires) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires) else None,
                medico=str(row.get("nomeMedicoSolicitante") or ""), motivo=denial_text(details),
            ), row))
        return found

    async def _before_request(self, check: Any, *, card_number: str, patient_cpf: str, codes: tuple[str, ...], consulta: bool,
                              steps: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Antes de pedir: as guias que a paciente já tem no GDF e, se uma delas serve, ela. `check` diz no iGUT de que atendimento é cada uma."""
        since = (date.today() - timedelta(days=GUIAS_ANTES_DIAS)).isoformat()
        rows = await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=since)
        found = await self._as_guides(rows, codes, consulta)
        decision = await check.decidir([g for g, _ in found])
        steps.append(f"Guias da paciente no GDF conferidas com o iGUT ({len(found)} do mesmo tipo): {decision.motivo}")
        if decision.fazer == PESSOA:
            raise MaidaNeedsPersonError(decision.motivo)
        if decision.fazer in (USAR, ESPERAR):
            return rows, next(row for g, row in found if g is decision.guia)
        return rows, None

    async def _still_none(self, known: list[dict[str, Any]], *, card_number: str, patient_cpf: str, codes: tuple[str, ...], consulta: bool) -> None:
        """Logo antes do clique que envia: outra pessoa ou outro computador pode ter pedido esta guia enquanto a tela era preenchida."""
        before = {g["idGuia"] for g in known}
        self._form_open = True
        try:
            now = await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=(date.today() - timedelta(days=2)).isoformat())
            new = await self._as_guides([g for g in now if g["idGuia"] not in before], codes, consulta)
        finally:
            self._form_open = False
        if new:
            raise MaidaNeedsPersonError(f"Enquanto o pedido era preenchido, apareceu no GDF a guia {new[0][0]} para esta paciente. Nada foi enviado.")

    async def recent_consultation_guides(self, *, card_number: str, patient_cpf: str) -> list[dict[str, Any]]:
        """Guias de consulta desta paciente pedidas nos últimos CONSULTA_RECENTE_DIAS dias, sem as canceladas e as negadas."""
        since = (date.today() - timedelta(days=CONSULTA_RECENTE_DIAS)).isoformat()
        guides = await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=since)
        return [g for g in guides if g.get("tipoGuia") == "GUIA_DE_CONSULTA" and _norm(g.get("situacaoAtual")) not in ("CANCELADA", "NEGADA")]

    async def _same_guides(self, guides: list[dict[str, Any]], codes: tuple[str, ...], *, valid: bool = True) -> list[dict[str, Any]]:
        """Das guias SP/SADT, as que têm algum destes códigos. `valid` deixa de fora as negadas e as canceladas."""
        same = []
        for guide in guides:
            if guide.get("tipoGuia") != "SP_SADT" or (valid and _norm(guide.get("situacaoAtual")) in ("CANCELADA", "NEGADA")):
                continue
            details = await self._read(f"{SP_SADT_API}/{guide['idGuia']}")
            if {str(item.get("codigoProcedimento")) for item in details.get("procedimentosSolicitados") or []} & set(codes):
                same.append(guide)
        return same

    async def _package(self, request: SpSadtRequest) -> tuple[SpSadtRequest, dict[str, Any] | None]:
        """Terapia, uma guia por mês: a guia deste mês, se já existe; senão, os códigos da última guia de sessão.

        A paciente nova não chega aqui: a primeira guia dela é de consulta. Sem guia de sessão no histórico, vão os códigos do pedido.
        """
        start = date.fromisoformat(f"{request.package_month}-01")
        guides = await self.patient_guides(card_number=request.card_number, patient_cpf=request.patient_cpf,
                                           since=(start - timedelta(days=150)).isoformat())
        physio: list[tuple[dict[str, Any], list[str]]] = []
        for guide in sorted(guides, key=lambda g: str(g.get("data") or ""), reverse=True):
            if guide.get("tipoGuia") != "SP_SADT":
                continue
            details = await self._read(f"{SP_SADT_API}/{guide['idGuia']}")
            codes = list(dict.fromkeys(str(i.get("codigoProcedimento")) for i in details.get("procedimentosSolicitados") or []))
            if request.session_code in codes and not set(request.consult_codes) & set(codes):
                physio.append((guide, codes))
        valid = [(g, c) for g, c in physio if _norm(g.get("situacaoAtual")) not in ("CANCELADA", "NEGADA")]
        # A guia do mês costuma ser pedida nos primeiros dias; uma pedida na última semana do mês anterior também vale.
        floor = (start - timedelta(days=7)).isoformat()
        month = [g for g, _ in valid if floor <= str(g.get("data") or "")[:10] and str(g.get("data") or "")[:7] <= request.package_month]
        if month:
            return request, month[0]
        denied = [g for g, _ in physio if _norm(g.get("situacaoAtual")) == "NEGADA" and floor <= str(g.get("data") or "")[:10]]
        if denied:
            raise MaidaNeedsPersonError(f"O GDF negou a guia de {request.package_name} deste mês, pedida em {_br_date(denied[0].get('data'))}. "
                                        "Veja o motivo no portal antes de pedir outra.")
        if not valid and request.session_code not in request.codes:
            raise MaidaNeedsPersonError(f"Não achei no GDF uma guia de sessão de {request.package_name} desta paciente: a equipe diz quais códigos pedir.")
        codes = tuple(valid[0][1]) if valid else request.codes
        if len(codes) > MAX_ITENS_GUIA:
            raise MaidaNeedsPersonError(f"A última guia de {request.package_name} tem {len(codes)} códigos; o GDF aceita até {MAX_ITENS_GUIA}.")
        if request.sessions < 1:
            raise MaidaNeedsPersonError("Não sei quantas sessões a paciente tem no mês.")
        return replace(request, codes=codes, quantities=tuple((c, request.sessions) for c in codes)), None

    async def _show_guide(self, guide: dict[str, Any], number: str) -> None:
        """Abre a página da guia, para o print. Se ela não abrir, o print fica com a tela em que estava."""
        try:
            await self._p.goto(f"{self.history_url}/detalhes/{self._PAGES[guide['tipoGuia']]}/{guide['idGuia']}", wait_until="domcontentloaded", timeout=self.timeout_ms)
            for _ in range(20):
                await asyncio.sleep(0.5)
                if number and number in await self._body_text():
                    return
        except (PlaywrightError, KeyError) as exc:
            logger.info("GDF: a página da guia não abriu para o print: %s", type(exc).__name__)

    async def _partial_items(self, guide: dict[str, Any], number: str) -> str:
        """O que foi e o que não foi autorizado, item por item, em português."""
        head = f"O GDF autorizou só uma parte da guia {number}."
        try:
            details = await self._read(f"{SP_SADT_API if guide['tipoGuia'] == 'SP_SADT' else CONSULTA_API}/{guide['idGuia']}")
        except (MaidaGdfError, PlaywrightError):
            return f"{head} Não consegui ler os itens: veja no portal o que faltou."
        yes, no = [], []
        for item in details.get("procedimentosSolicitados") or []:
            asked, given = int(item.get("quantidadeSolicitada") or 1), int(item.get("quantidadeAprovada") or 0)
            name = f"{str(item.get('descricaoProcedimento') or '').strip()} ({item.get('codigoProcedimento')})"
            if given:
                yes.append(name + (f", {given} de {asked}" if asked > 1 or given != asked else ""))
            if given < asked:
                no.append(name + (f", {asked - given} de {asked}" if given else ""))
        return (f"{head} Autorizado: {'; '.join(yes) or 'nada'}. Não autorizado: {'; '.join(no) or 'o portal não diz'}. "
                "Uma pessoa decide se recorre ou se atende só com o que saiu.")

    async def _refusal(self, before: str) -> str:
        """O aviso que o GDF mostrou no lugar de criar a guia. Só vale se a tela continua no resumo, com o botão de enviar."""
        body = await self._body_text()
        if "RESUMO - SOLICITACAO DE SP/SADT" not in _norm(body) or "ENVIAR SOLICITACAO" not in _norm(body):
            return ""
        old = {line.strip() for line in before.splitlines()}
        return " ".join(line.strip() for line in body.splitlines() if len(line.strip()) > 10 and line.strip() not in old)[:300]

    async def _new_guide(self, known: list[dict[str, Any]], request: SpSadtRequest, summary: str = "") -> dict[str, Any]:
        """A guia que apareceu no histórico depois do envio. `summary`: o texto do resumo antes do clique."""
        before = {g["idGuia"] for g in known}
        warning = ""
        for turn in range(20):
            warning = (await self._refusal(summary) if summary else "") or warning  # o aviso pode sumir da tela
            await asyncio.sleep(3)
            guides = await self.patient_guides(card_number=request.card_number, patient_cpf=request.patient_cpf, since=request.order_date)
            new = await self._same_guides([g for g in guides if g["idGuia"] not in before], request.codes, valid=False)
            if new:
                return new[0]
            if warning and turn >= 5:  # caso real (30/12/2026): "O item 31303072 é incompatível com o tipo de guia solicitado."
                raise MaidaRefusedError(warning)
        raise MaidaNeedsPersonError("a guia não apareceu no histórico do GDF")

    async def authorize_with_order(
        self,
        request: SpSadtRequest,
        rules: dict[str, str],
        *,
        sent: Callable[[], None],
        pdf_dest: str | Path | None = None,
        guide_check: Any = None,
    ) -> dict[str, Any]:
        """Pede a guia com o pedido médico anexado. Envia uma vez só, e só se tudo bater com o pedido.

        `sent` é chamado logo antes do clique que envia. Se o programa parar depois disso, use `fetch_guide`: ele só procura.
        """
        result: dict[str, Any] = {
            "status": "FAILED", "portal_unstable": False, "guide_number": "", "auth_password": "", "validity_date": "",
            "pdf_path": "", "screenshot_path": "", "steps": [], "errors": [],
        }
        if len(request.codes) > MAX_ITENS_GUIA:  # última trava: nunca tenta pôr mais itens do que o portal aceita
            reason = (f"São {len(request.codes)} códigos ({', '.join(request.codes)}), e o GDF aceita até {MAX_ITENS_GUIA} por guia. "
                      "A equipe decide como dividir.")
            result.update(status="NEEDS_PERSON", denial_reason=reason, errors=[reason])
            return result
        if self.dry_run:
            result.update(status="DRY_RUN", message=f"[DRY RUN] Pediria a guia SP/SADT {', '.join(request.codes)}, CID {request.cid}.")
            return result
        clicked = False
        try:
            await self._login()
            result["steps"].append("Login no GDF")
            if request.package_month:
                request, month_guide = await self._package(request)
                if month_guide:  # a guia do mês já existe: só acompanha, nunca pede outra
                    result["steps"].append(f"A guia de {request.package_name} de {request.package_month} já existe no GDF: nada foi enviado")
                    await self._follow(month_guide, result, pdf_dest, card_number=request.card_number, patient_cpf=request.patient_cpf,
                                       since=str(month_guide.get("data") or "")[:10] or request.order_date)
                    return result
                result["steps"].append(f"Pacote de {request.package_month}: {request.sessions} sessões de {request.package_name} "
                                       f"({', '.join(request.codes)})")
            # Desde o pedido, ou dos últimos dias se o pedido é recente: a equipe pode ter pedido a mesma guia com outro pedido
            # (que não está no iGUT) antes do pedido do sistema.
            since = min(request.order_date[:10], (date.today() - timedelta(days=CONSULTA_RECENTE_DIAS)).isoformat())
            rules = sp_sadt_rules(rules, request.codes)  # depois do pacote do mês, que pode trocar os códigos
            same_patient = {"card_number": request.card_number, "patient_cpf": request.patient_cpf}
            if guide_check and not request.package_month:
                known, mine = await self._before_request(guide_check, **same_patient, codes=request.codes, consulta=False, steps=result["steps"])
                if mine:
                    await self._follow(mine, result, pdf_dest, **same_patient, since=str(mine["data"])[:10])
                    return result
                same = []
            else:
                known = await self.patient_guides(**same_patient, since=since)
                same = await self._same_guides(known, request.codes)
            if same:
                numbers = ", ".join(f"{g.get('numeroGuia') or 'sem número'} de {_br_date(g.get('data'))}" for g in same)
                raise MaidaNeedsPersonError(
                    f"O GDF já tem guia deste exame pedida recentemente (nº {numbers}). Confira se é desta consulta; o programa não pede outra."
                )
            await self._open_sp_sadt_form()
            await self._select_beneficiary(
                card_number=request.card_number, patient_cpf=request.patient_cpf, patient_name=request.patient_name
            )
            await self._fill_sp_sadt(request, rules)
            result["steps"].append(f"Guia preenchida e conferida com o pedido ({', '.join(request.codes)}, CID {request.cid})")
            button = await self._button("Enviar solicitação")
            await self._still_none(known, **same_patient, codes=request.codes, consulta=False)
            summary = await self._body_text()
            sent()
            clicked = True
            await button.click(timeout=15_000)
            guide = await self._new_guide(known, request, summary)
            result["steps"].append("Solicitação enviada uma vez")
            number = str(guide.get("numeroGuia") or guide.get("numeroGuiaPrestador") or "")
            if number and self.on_number:
                self.on_number(number)
            await self._follow(
                guide, result, pdf_dest, card_number=request.card_number, patient_cpf=request.patient_cpf, since=request.order_date
            )
        except Exception as exc:
            logger.exception("Guia com pedido no GDF não concluída")
            text = str(exc).splitlines()[0]
            result["errors"].append(text)
            if isinstance(exc, MaidaRefusedError):
                result.update(status="NEEDS_PERSON", refused=True, denial_reason=f"O GDF não aceitou a guia: \"{text}\" Nenhuma guia foi criada.")
            elif clicked and not result["guide_number"]:
                result["status"] = "NEEDS_PERSON"
                result["denial_reason"] = (
                    f"A solicitação chegou a ser enviada ao GDF, mas {text[:1].lower()}{text[1:].rstrip('.')}. "
                    "Confira no portal; o programa não envia de novo."
                )
            elif clicked:
                result["status"] = "IN_ANALYSIS"  # a guia existe: a próxima consulta continua daqui, sem enviar de novo
            elif isinstance(exc, MaidaPortalInstabilityError):
                result["portal_unstable"] = True
            elif isinstance(exc, (MaidaNeedsPersonError, MaidaLookupError)):
                result["status"], result["denial_reason"] = "NEEDS_PERSON", text
            result["screenshot_path"] = await self._screenshot("guia_com_pedido_gdf")
        return result

    _PAGES = {"SP_SADT": "sp-sadt", "GUIA_DE_CONSULTA": "consulta"}

    async def _follow(
        self, guide: dict[str, Any], result: dict[str, Any], pdf_dest: str | Path | None, *, card_number: str, patient_cpf: str, since: str
    ) -> None:
        """Lê a resposta do convênio no histórico. Autorizada, captura os itens e guarda o PDF. Nunca pede guia."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.in_analysis_wait_seconds

        async def again() -> dict[str, Any]:
            guides = await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=since)
            return next((g for g in guides if g["idGuia"] == guide["idGuia"]), guide)

        while True:
            number = str(guide.get("numeroGuia") or guide.get("numeroGuiaPrestador") or "")
            result.update(guide_number=number, auth_password=str(guide.get("senha") or ""))
            situation = str(guide.get("situacaoAtual") or "")
            status = gdf_guide_status(situation)
            # O número pode levar alguns segundos para aparecer, mesmo com a guia já autorizada.
            if (status != "IN_ANALYSIS" and number) or loop.time() >= deadline:
                break
            await asyncio.sleep(self.in_analysis_poll_interval_seconds)
            guide = await again()
        result["steps"].append(f"Resposta do GDF: guia {number or 'sem número'}, {situation.replace('_', ' ').lower()}")
        shown = situation.replace("_", " ").capitalize()
        if status != "AUTHORIZED":
            result["status"] = status
            await self._show_guide(guide, number)  # o print que vai para o iGUT é o desta guia, e não o da tela anterior
            if gdf_situation(situation) == PARCIAL:
                result["igut_print"] = "parcial"
                result["denial_reason"] = await self._partial_items(guide, number)
                result["screenshot_path"] = await self._screenshot("resposta_gdf")
                return
            result["denial_reason"] = {
                "DENIED": f"O GDF negou a guia {number}. " + await self._why_denied(guide),
                "NEEDS_PERSON": f"A guia {number} do GDF está como '{shown}'. Uma pessoa precisa ver no portal.",
            }.get(status, f"A guia {number} do GDF está em análise ('{shown}').")
            result["igut_print"] = "em_analise" if status == "IN_ANALYSIS" else ""
            result["screenshot_path"] = await self._screenshot("resposta_gdf")
            return

        # Autorizada. Se a captura ou o PDF falhar, a próxima consulta tenta de novo: a guia já existe.
        result["status"] = "IN_ANALYSIS"
        await self._p.goto(
            f"{self.history_url}/detalhes/{self._PAGES[guide['tipoGuia']]}/{guide['idGuia']}",
            wait_until="domcontentloaded", timeout=self.timeout_ms,
        )
        for _ in range(40):
            await asyncio.sleep(0.5)
            if number in await self._body_text():
                break
        else:
            raise MaidaGdfError(f"A página da guia {number} não abriu no GDF.")
        try:
            details = await self._read(f"{SP_SADT_API if guide['tipoGuia'] == 'SP_SADT' else CONSULTA_API}/{guide['idGuia']}")
        except (MaidaGdfError, PlaywrightError):
            if guide["tipoGuia"] == "SP_SADT":
                raise
            details = {}  # a validade da consulta é um dado a mais: sem ela, a guia segue
        expires = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(details.get("dataVencimento") or ""))
        result["validity_date"] = "/".join(reversed(expires.groups())) if expires else ""
        dest = Path(pdf_dest) if pdf_dest else self.downloads_dir / "guias" / f"guia_gdf_{number}.pdf"
        if _norm(situation) == "AUTORIZADA":
            result["pdf_path"] = await self._capture_and_print_guide(number, dest)
            if _norm((await again()).get("situacaoAtual")) == "AUTORIZADA":
                raise MaidaGdfError(f"A guia {number} está autorizada, mas a captura no GDF não terminou.")
            result["steps"].append("Itens capturados no GDF")
        else:
            result["pdf_path"] = await self._print_guide(dest)
        if not result["pdf_path"]:
            raise MaidaGdfError(f"A guia {number} está autorizada, mas o GDF não entregou o PDF.")
        result["steps"].append("PDF da guia baixado")
        result["status"] = "AUTHORIZED"

    async def fetch_guide(
        self, guide_number: str, *, card_number: str, patient_cpf: str, since: str, codes: tuple[str, ...] = (),
        pdf_dest: str | Path | None = None,
    ) -> dict[str, Any]:
        """Situação de uma guia que já foi pedida. Serve para as que ficaram em análise; não pede outra.

        Sem o número, a execução anterior parou logo depois do envio: procura a guia pedida desde `since`, com estes
        códigos ou, sem códigos, a de consulta.
        """
        result: dict[str, Any] = {
            "status": "FAILED", "portal_unstable": False, "guide_number": guide_number, "auth_password": "", "validity_date": "",
            "pdf_path": "", "screenshot_path": "", "steps": [], "errors": [],
        }
        try:
            await self._login()
            guides = await self.patient_guides(card_number=card_number, patient_cpf=patient_cpf, since=since)
            if guide_number:
                mine = [g for g in guides if _digits(guide_number) in (_digits(g.get("numeroGuia")), _digits(g.get("numeroGuiaPrestador")))]
                missing = f"A guia {guide_number} não está no histórico desta paciente no GDF"
                # A guia é desta paciente (o histórico já é só dela); tem de ser também deste procedimento.
                if len(mine) == 1 and codes and mine[0].get("tipoGuia") == "SP_SADT":
                    if not await self._same_guides(mine, codes, valid=False):
                        raise MaidaNeedsPersonError(
                            f"A guia {guide_number} do GDF é de outro procedimento (não tem {', '.join(codes)}). Confira; o programa não pede outra."
                        )
            else:
                consults = [g for g in guides if g.get("tipoGuia") == "GUIA_DE_CONSULTA" and _norm(g.get("situacaoAtual")) not in ("CANCELADA", "NEGADA")]
                mine = await self._same_guides(guides, codes) if codes else consults
                missing = f"O programa parou logo depois de pedir a guia, e o histórico do GDF mostra {len(mine)} desde então"
            if len(mine) != 1:
                raise MaidaNeedsPersonError(f"{missing}. Confira no portal; o programa não pede outra.")
            await self._follow(mine[0], result, pdf_dest, card_number=card_number, patient_cpf=patient_cpf, since=since)
        except Exception as exc:
            logger.exception("Consulta da guia %s no GDF não concluída", guide_number)
            result["errors"].append(str(exc).splitlines()[0])
            if isinstance(exc, MaidaPortalInstabilityError):
                result["portal_unstable"] = True
            elif isinstance(exc, MaidaNeedsPersonError):
                result["status"], result["denial_reason"] = "NEEDS_PERSON", str(exc)
            else:
                result["status"] = "IN_ANALYSIS"  # a guia existe: na próxima consulta tenta de novo
            result["screenshot_path"] = await self._screenshot("guia_gdf")
        return result
