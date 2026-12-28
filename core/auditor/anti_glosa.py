from __future__ import annotations

import calendar
import re
from datetime import date, datetime
from typing import Any

from core.domain.models import AntiGlosaIssue, AntiGlosaResult, GuideJob, PortalRoute


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    # YYYY-MM-DD
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", s):
        try:
            y, m, d = [int(p) for p in s.split("-")]
            return date(y, m, d)
        except ValueError:
            return None
    # DD/MM/YYYY ou D/M/YYYY (formato observado no prontuário iGUT)
    if re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", s):
        try:
            d, m, y = [int(p) for p in s.split("/")]
            return date(y, m, d)
        except ValueError:
            return None
    # MM/YYYY -> último dia do mês
    m = re.match(r"^(\d{1,2})/(\d{4})$", s)
    if m:
        month, year = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day)
    # MM/YY
    m2 = re.match(r"^(\d{1,2})/(\d{2})$", s)
    if m2:
        month, year = int(m2.group(1)), 2000 + int(m2.group(2))
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day)
    return None


_FAKE_CARD_EXACT_TOKENS = {
    "TESTE",
    "TEST",
    "PENDENTE",
    "SEM",
    "SEMCARTEIRINHA",
    "NAOINFORMADO",
    "NAO",
    "N/A",
    "NA",
    "NULL",
    "NONE",
    "PARTICULAR",
    "AGUARDANDO",
    "INFORMAR",
    "XXXXXX",
    "XXXXX",
    "12345",
    "123456",
    "1234567",
    "12345678",
    "123456789",
    "1234567890",
    "012345",
    "0123456",
    "01234567",
    "0123456789",
    "987654",
    "9876543",
    "98765432",
    "987654321",
    "111222",
    "111222333",
    "123123",
    "123123123",
    "000111",
    "00001",
    "000001",
    "0000001",
    "99999",
}


def validate_card_number(raw_card: str | None) -> tuple[bool, str | None, str | None]:
    """Valida carteirinha contra ausência e preenchimentos falsos/placeholder (ex.: 123456, 000000).

    Retorna `(is_valid, issue_code, message)`.
    """
    raw = (raw_card or "").strip()
    if not raw:
        return (
            False,
            "MISSING_CARD_NUMBER",
            "Número da carteirinha do convênio ausente (nem no iGUT nem no Drive) — paciente pulado na fila para conferência humana.",
        )

    compact_alnum = re.sub(r"[^A-Za-z0-9]+", "", raw).upper()
    digits = re.sub(r"\D+", "", raw)

    if len(compact_alnum) < 5:
        return (
            False,
            "MISSING_CARD_NUMBER",
            f"Número da carteirinha incompleto ('{raw}') — paciente pulado na fila para correção manual.",
        )

    # Palavras ou sequências clássicas de preenchimento falso por recepção
    if compact_alnum in _FAKE_CARD_EXACT_TOKENS or digits in _FAKE_CARD_EXACT_TOKENS:
        return (
            False,
            "FAKE_CARD_NUMBER",
            f"Carteirinha suspeita/placeholder detectada ('{raw}') — paciente pulado na fila para conferência e atualização manual.",
        )

    if not digits or len(digits) < 5:
        return (
            False,
            "FAKE_CARD_NUMBER",
            f"Carteirinha sem dígitos válidos ('{raw}') — paciente pulado na fila para conferência manual.",
        )

    # Todos os dígitos idênticos (ex.: 000000, 11111111, 999999)
    if len(set(digits)) == 1:
        return (
            False,
            "FAKE_CARD_NUMBER",
            f"Carteirinha falsa com dígitos repetidos ('{raw}') — paciente pulado na fila para correção manual.",
        )

    # Sequência estritamente crescente ou decrescente de 5+ dígitos (ex.: 234567, 654321)
    if len(digits) >= 5 and (
        digits in "01234567890123456789" or digits in "98765432109876543210"
    ):
        return (
            False,
            "FAKE_CARD_NUMBER",
            f"Carteirinha sequencial placeholder ('{raw}') — paciente pulado na fila para atualização manual.",
        )

    return True, None, None


class AntiGlosaAuditor:
    """Audita carteirinha, validade, pedido médico (assinatura/carimbo/prazo) e códigos TUSS antes do portal."""

    def __init__(self, *, max_medical_order_age_days: int = 30) -> None:
        self.max_medical_order_age_days = max_medical_order_age_days

    def audit(
        self,
        job: GuideJob,
        route: PortalRoute,
        dossier: dict[str, Any] | None = None,
        *,
        medical_order_files: list[dict[str, Any]] | None = None,
        reference_date: date | None = None,
    ) -> AntiGlosaResult:
        dossier = dossier or {}
        ref_date = reference_date or _parse_date(job.appointment_date) or date.today()
        issues: list[AntiGlosaIssue] = []

        # 1. Carteirinha do convênio (tenta Drive + iGUT; rejeita placeholders como 123456 / 000000)
        pac_info = dossier.get("paciente") or {}
        # A ficha do Drive grava "convenio_atual"; aceitamos as duas chaves.
        conv_info = dossier.get("convenio") or dossier.get("convenio_atual") or {}
        docs_info = dossier.get("documentos") or {}
        card_doc = docs_info.get("carteirinha_convenio") or {}

        candidate_cards = [
            str(conv_info.get("numero_carteirinha") or "").strip(),
            str(card_doc.get("numero_carteirinha") or "").strip(),
            str(pac_info.get("carteirinha") or "").strip(),
            (job.card_number or "").strip(),
        ]
        # Escolhe primeiro uma carteirinha válida (assim, se o iGUT tiver "123456" mas o Drive tiver a real, usamos a real!)
        card_number = ""
        first_non_empty = ""
        for cand in candidate_cards:
            if not cand:
                continue
            if not first_non_empty:
                first_non_empty = cand
            ok_cand, _, _ = validate_card_number(cand)
            if ok_cand:
                card_number = cand
                break
        if not card_number:
            card_number = first_non_empty

        card_ok, card_code, card_msg = validate_card_number(card_number)
        if not card_ok:
            issues.append(
                AntiGlosaIssue(
                    code=card_code or "MISSING_CARD_NUMBER",
                    severity="BLOCKER",
                    message=card_msg or "Número da carteirinha do convênio ausente ou inválido.",
                )
            )

        # 2. Validade da carteirinha
        raw_expiry = (
            conv_info.get("validade")
            or conv_info.get("validade_carteirinha")
            or card_doc.get("validade")
            or dossier.get("validade_carteirinha")
            or (job.card_validity or "")
        )
        expiry_date = _parse_date(raw_expiry)
        if expiry_date and expiry_date < ref_date:
            issues.append(
                AntiGlosaIssue(
                    code="EXPIRED_CARD",
                    severity="BLOCKER",
                    message=f"Carteirinha do convênio vencida em {expiry_date.strftime('%d/%m/%Y')} (atendimento em {ref_date.strftime('%d/%m/%Y')}).",
                )
            )

        # 3. Pedido médico obrigatório (exames / SP-SADT / GDF Saúde)
        order_doc = docs_info.get("pedido_medico") or dossier.get("pedido_medico") or {}
        order_files = list(medical_order_files or [])
        if isinstance(order_doc, dict) and order_doc.get("drive_file_id"):
            order_files.append({"id": order_doc["drive_file_id"], "name": order_doc.get("file_name", "pedido_medico")})
        elif isinstance(order_doc, list):
            order_files.extend(order_doc)

        medical_order_file_id: str | None = None
        if order_files:
            first = order_files[0]
            medical_order_file_id = str(first.get("id") or first.get("drive_file_id") or "") or None

        if route.requires_medical_order_attachment:
            job_meta = job.metadata or {}
            has_local_order = bool(job_meta.get("medical_order_local_path")) or bool(
                (job_meta.get("medical_order_resolved") or {}).get("found")
            )
            if not medical_order_file_id and not has_local_order:
                issues.append(
                    AntiGlosaIssue(
                        code="MISSING_MEDICAL_ORDER",
                        severity="BLOCKER",
                        message="Pedido médico obrigatório não encontrado (nem no Drive, nem no iGUT <= 30 dias, nem emitido automaticamente).",
                    )
                )
            else:
                # Verifica alertas de OCR/qualidade (assinatura, carimbo, CRM, legibilidade)
                order_meta = order_doc if isinstance(order_doc, dict) else {}
                resolved_meta = job_meta.get("medical_order_resolved") or {}
                ocr_alerts = list(order_meta.get("ocr_alertas") or [])
                if order_meta.get("possui_assinatura") is False:
                    ocr_alerts.append("Pedido médico sem assinatura do médico solicitante.")
                if order_meta.get("possui_carimbo_crm") is False:
                    ocr_alerts.append("Pedido médico sem carimbo ou CRM legível.")
                if order_meta.get("legivel") is False:
                    ocr_alerts.append("Imagem do pedido médico ilegível/cortada.")

                for alert in ocr_alerts:
                    issues.append(
                        AntiGlosaIssue(
                            code="INVALID_MEDICAL_ORDER",
                            severity="BLOCKER",
                            message=f"Risco de glosa no pedido médico: {alert}",
                        )
                    )

                raw_order_date = (
                    resolved_meta.get("order_date")
                    or order_meta.get("data_pedido")
                    or order_meta.get("data_emissao")
                )
                order_date = _parse_date(raw_order_date)
                if order_date:
                    age_days = (ref_date - order_date).days
                    if age_days > self.max_medical_order_age_days:
                        issues.append(
                            AntiGlosaIssue(
                                code="EXPIRED_MEDICAL_ORDER",
                                severity="BLOCKER",
                                message=(
                                    f"Pedido médico vencido ({age_days} dias desde {order_date.strftime('%d/%m/%Y')}; "
                                    f"limite {self.max_medical_order_age_days} dias)."
                                ),
                            )
                        )

        # 4. Códigos TUSS resolvidos
        tuss_codes = (
            list(job.procedure_codes)
            or list(route.procedure_codes)
            or list((order_doc.get("codigos_tuss") if isinstance(order_doc, dict) else []) or [])
        )
        if not tuss_codes:
            issues.append(
                AntiGlosaIssue(
                    code="MISSING_TUSS_CODES",
                    severity="BLOCKER",
                    message="Nenhum código TUSS/procedimento identificado para solicitar a guia.",
                )
            )

        blockers = [i for i in issues if i.severity == "BLOCKER"]
        approved = len(blockers) == 0
        alert_message = None
        if not approved:
            bullet_lines = "\n".join(f"- [{b.code}] {b.message}" for b in blockers)
            alert_message = (
                f"Auditoria Anti-Glosa bloqueou a guia de {job.patient_name} ({job.insurance_name}):\n{bullet_lines}"
            )

        return AntiGlosaResult(
            approved=approved,
            status="APROVADO" if approved else "BLOQUEADO_RISCO_GLOSA",
            issues=issues,
            extracted_card_number=card_number or None,
            extracted_card_expiry=expiry_date.isoformat() if expiry_date else (str(raw_expiry) if raw_expiry else None),
            medical_order_file_id=medical_order_file_id,
            alert_message=alert_message,
        )
