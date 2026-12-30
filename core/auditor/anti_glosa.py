from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from typing import Any

from core.domain.medical_order_catalog import order_file_owner
from core.domain.order_validity import pedido_vale
from core.domain.models import AntiGlosaIssue, AntiGlosaResult, GuideJob, PortalRoute


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    # YYYY-MM-DD
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        try:
            return datetime.strptime(s, "%Y-%m-%d").date()
        except ValueError:
            return None
    # DD/MM/YYYY
    if re.match(r"^\d{2}/\d{2}/\d{4}$", s):
        try:
            return datetime.strptime(s, "%d/%m/%Y").date()
        except ValueError:
            return None
    # MM/YYYY -> último dia do mês
    m = re.match(r"^(\d{2})/(\d{4})$", s)
    if m:
        month, year = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day)
    # MM/YY
    m2 = re.match(r"^(\d{2})/(\d{2})$", s)
    if m2:
        month, year = int(m2.group(1)), 2000 + int(m2.group(2))
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day)
    return None


def _cpf(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits if len(digits) == 11 else ""


def _file_name(doc: dict[str, Any]) -> str:
    return str(doc.get("name") or doc.get("nome_arquivo") or doc.get("file_name") or "")


def _with_ocr(doc: dict[str, Any]) -> dict[str, Any]:
    """O CRM guarda os dados lidos do documento em `ocr_campos`."""
    return {**doc, **(doc.get("ocr_campos") or {})}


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
        guide_exists: bool = False,
        order_days: int | None = None,
    ) -> AntiGlosaResult:
        """`order_days`: quantos dias o pedido médico vale neste convênio (sem isso, o limite geral)."""
        dossier = dossier or {}
        limit = order_days or self.max_medical_order_age_days
        ref_date = reference_date or _parse_date(job.appointment_date) or date.today()
        issues: list[AntiGlosaIssue] = []

        # 1. Carteirinha do convênio
        pac_info = dossier.get("paciente") or {}
        # A ficha do Drive grava "convenio_atual"; aceitamos as duas chaves.
        conv_info = dossier.get("convenio") or dossier.get("convenio_atual") or {}
        # O CRM grava uma lista de documentos (docs/03); fichas antigas usam {"pedido_medico": {...}}.
        documents = dossier.get("documentos") or {}
        docs_info = documents if isinstance(documents, dict) else {}
        card_doc = docs_info.get("carteirinha_convenio") or {}

        card_number = (
            (job.card_number or "").strip()
            or str(conv_info.get("numero_carteirinha") or "").strip()
            or str(pac_info.get("carteirinha") or "").strip()
            or str(card_doc.get("numero_carteirinha") or "").strip()
        )
        # A carteirinha digitada no agendamento só entra quando não há outra. Se houver e for diferente, avisa.
        agenda = job.metadata or {}
        agenda_card = str(agenda.get("agenda_card_number") or "").strip()
        only_in_agenda = bool(agenda_card) and not card_number
        if only_in_agenda:
            card_number = agenda_card
        elif agenda_card and re.sub(r"\W+", "", agenda_card) != re.sub(r"\W+", "", card_number):
            issues.append(
                AntiGlosaIssue(
                    code="CARD_NUMBER_MISMATCH",
                    severity="WARNING",
                    message="A carteirinha do agendamento no iGUT é diferente da que está no cadastro ou no Drive. Confira qual vale.",
                )
            )
        if not card_number or len(re.sub(r"\W+", "", card_number)) < 5:
            issues.append(
                AntiGlosaIssue(
                    code="MISSING_CARD_NUMBER",
                    severity="BLOCKER",
                    message="Número da carteirinha do convênio ausente ou incompleto (solicitar foto da carteirinha).",
                )
            )

        # 2. Validade da carteirinha
        raw_expiry = (
            conv_info.get("validade")
            or conv_info.get("validade_carteirinha")
            or card_doc.get("validade")
            or dossier.get("validade_carteirinha")
            or (job.card_validity or "")
            or (str(agenda.get("agenda_card_validity") or "") if only_in_agenda else "")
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
            order_files.append({"id": order_doc["drive_file_id"], "name": _file_name(order_doc)})
        elif isinstance(order_doc, list):
            order_files.extend(order_doc)

        # O pedido feito para esta guia vem primeiro; depois, o mais recente enviado pelo CRM.
        # O pedido de outra guia nunca serve. Na triagem e na coleta de uma consulta, o do CRM
        # também não: o que a paciente manda é de outro exame.
        # Se foi preciso fazer outro (o primeiro venceu), vale o mais novo: o nome começa com a data.
        own = sorted((f for f in order_files if order_file_owner(_file_name(f)) == job.igut_appointment_id), key=_file_name, reverse=True)
        only_own = (job.metadata or {}).get("guia") in ("triagem", "coleta")
        received = [] if only_own else [f for f in order_files if not order_file_owner(_file_name(f))]
        chosen = (own or received or [{}])[0]
        medical_order_file_id = str(chosen.get("id") or chosen.get("drive_file_id") or "") or None

        order_meta: dict[str, Any] = {}
        order_date: date | None = None
        if route.requires_medical_order_attachment:
            has_local_order = bool((job.metadata or {}).get("medical_order_local_path"))
            folder_cpf, job_cpf = _cpf(pac_info.get("cpf")), _cpf(job.patient_cpf)
            if not medical_order_file_id and not has_local_order:
                from_other = " O pedido que está lá é de outra guia ou de outro atendimento." if order_files else ""
                issues.append(
                    AntiGlosaIssue(
                        code="MISSING_MEDICAL_ORDER",
                        severity="BLOCKER",
                        message="Pedido médico obrigatório não encontrado na pasta do paciente (03_Pedidos_Medicos)." + from_other,
                    )
                )
            elif not has_local_order and folder_cpf and job_cpf and folder_cpf != job_cpf:
                issues.append(
                    AntiGlosaIssue(
                        code="PATIENT_MISMATCH",
                        severity="BLOCKER",
                        message="A pasta encontrada no Drive é de outro CPF; o pedido médico dela não foi usado.",
                    )
                )
            else:
                # Verifica alertas de OCR/qualidade (assinatura, carimbo, CRM, legibilidade)
                order_meta = _with_ocr(order_doc) if isinstance(order_doc, dict) else {}
                if isinstance(documents, list):
                    order_meta = next(
                        (_with_ocr(d) for d in reversed(documents)
                         if medical_order_file_id and d.get("drive_file_id") == medical_order_file_id), {},
                    )
                elif own and order_meta.get("drive_file_id") not in (None, medical_order_file_id):
                    order_meta = {}  # a ficha antiga fala de outro arquivo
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

                # Sem a data do pedido vale a do nome do arquivo: o pedido é desse dia ou mais antigo.
                raw_order_date = (
                    order_meta.get("data_pedido") or order_meta.get("data_emissao") or _file_name(chosen)[:10]
                )
                order_date = _parse_date(raw_order_date)
                if order_date:
                    asked_on = min(date.today(), ref_date)  # o pedido tem de valer no dia em que a guia é pedida
                    if not pedido_vale(order_date, asked_on, ref_date, limit):
                        end = order_date + timedelta(days=limit)
                        issues.append(
                            AntiGlosaIssue(
                                code="EXPIRED_MEDICAL_ORDER",
                                severity="BLOCKER",
                                message=(
                                    f"Pedido médico vencido: é de {order_date.strftime('%d/%m/%Y')} e vale {limit} dias neste convênio, "
                                    f"até {end.strftime('%d/%m/%Y')}. O sistema faz um novo, com a aprovação do médico."
                                ),
                            )
                        )

        # 4. Códigos TUSS resolvidos
        tuss_codes = (
            list(job.procedure_codes)
            or list(route.procedure_codes)
            or (list(order_meta.get("codigos_tuss") or []) if own else [])  # lidos em "Códigos", no iGUT
            or list((order_doc.get("codigos_tuss") if isinstance(order_doc, dict) else []) or [])
        )
        if not tuss_codes and not guide_exists:
            issues.append(
                AntiGlosaIssue(
                    code="MISSING_TUSS_CODES",
                    severity="BLOCKER",
                    message=(
                        "Falta o código (TUSS) deste exame ou terapia na agenda. O código de consulta não serve."
                        if route.requires_medical_order_attachment
                        else "Nenhum código TUSS/procedimento identificado para solicitar a guia."
                    ),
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
            medical_order_doctor=str(order_meta.get("medico") or "") or None,
            medical_order_cids=[str(c) for c in order_meta.get("cids") or []],
            medical_order_date=order_date.isoformat() if order_date else None,
            procedure_codes=[str(c) for c in tuss_codes],
            alert_message=alert_message,
        )
