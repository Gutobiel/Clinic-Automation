from __future__ import annotations

import logging
import os
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.agent.browser_ai_agent import BrowserAiAgent
from core.auditor.anti_glosa import AntiGlosaAuditor
from core.config.settings import AppSettings, TenantPack, load_tenant_pack
from core.connectors.benner_wes import BennerWesConnector
from core.connectors.google_drive import GoogleDriveConnector
from core.connectors.igut_api import IgutApiConnector
from core.connectors.igut_medical_order import IgutMedicalOrderClient, MedicalOrderLookupResult
from core.connectors.igut_web import IgutWebScraper, _build_doc_name
from core.connectors.maida_gdf import MaidaGdfConnector
from core.connectors.notifier import ClinicNotifier
from core.database.store import JobStore
from core.domain.models import GuideJob, GuideJobStatus, PortalExecutionResult, PortalRoute
from core.orchestrator.router import PortalRouter

logger = logging.getLogger(__name__)


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.upper().strip().split())


class GuideOrchestrator:
    """Orquestrador central da máquina de estados dos GuideJobs."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        tenant_pack: TenantPack | None = None,
        store: JobStore | None = None,
        igut: IgutApiConnector | None = None,
        drive: GoogleDriveConnector | None = None,
        notifier: ClinicNotifier | None = None,
        auditor: AntiGlosaAuditor | None = None,
        browser_agent: BrowserAiAgent | None = None,
        medical_order_client: IgutMedicalOrderClient | None = None,
    ) -> None:
        self.settings = settings
        self.pack = tenant_pack or load_tenant_pack(settings.tenant_slug)
        self.store = store or JobStore(settings.db_path)
        self.router = PortalRouter(self.pack)
        self.igut = igut or IgutApiConnector(settings)
        self.drive = drive or GoogleDriveConnector(settings)
        self.notifier = notifier or ClinicNotifier(settings)
        self.auditor = auditor or AntiGlosaAuditor()
        self.browser_agent = browser_agent or BrowserAiAgent(settings)
        self.medical_order_client = medical_order_client

    DEFAULT_CBO = "225250"

    def _enrich_doctor(self, doctor_name: str) -> tuple[str, str, str]:
        """Retorna (crm, cbo, specialty). CBO padrão = 225250 se não cadastrado."""
        target = _norm(doctor_name)
        for doc in self.pack.doctors:
            if target and (target in _norm(doc.get("name")) or _norm(doc.get("name")) in target):
                crm = str(doc.get("crm") or "")
                cbo = str(doc.get("cbo") or "") or self.DEFAULT_CBO
                specialty = str(doc.get("specialty") or "")
                return crm, cbo, specialty
        return ("", self.DEFAULT_CBO, "")

    def _portal_credentials(self, portal_key: str) -> dict[str, str]:
        key = portal_key.upper()
        return {
            "username": os.getenv(f"PORTAL_{key}_USER", "") or os.getenv(f"{key}_USER", ""),
            "password": os.getenv(f"PORTAL_{key}_PASS", "") or os.getenv(f"{key}_PASS", ""),
        }

    async def scan_igut_appointments(
        self,
        date_start: str,
        date_end: str | None = None,
        *,
        medico_id: int | str | None = None,
    ) -> dict[str, Any]:
        """Consulta agendamentos no iGUT e cria GuideJobs idempotentes (particionando lotes quando necessário).

        A API do iGUT só filtra agenda por data quando `medico_id` é informado.
        """
        appointments = await self.igut.list_scheduled_appointments(
            date_start, date_end, medico_id=medico_id
        )
        return await self._create_jobs_from_appointments(appointments)

    async def scan_patient_appointments(
        self,
        *,
        patient_name: str = "",
        patient_cpf: str = "",
        patient_id: str = "",
        date: str | None = None,
    ) -> dict[str, Any]:
        """Localiza o paciente no iGUT (nome/CPF/id) e cria GuideJobs dos agendamentos dele.

        É o caminho para pacientes que NÃO agendaram pela IA: a agenda vem do iGUT,
        não do Google Drive.
        """
        resolved_id = str(patient_id or "").strip()
        resolved_name = patient_name
        resolved_cpf = patient_cpf

        if not resolved_id:
            term = patient_name or patient_cpf
            patients = await self.igut.find_patients(term)
            cpf_digits = "".join(c for c in (patient_cpf or "") if c.isdigit())
            name_norm = _norm(patient_name)
            chosen: dict[str, Any] | None = None
            for p in patients:
                p_cpf = "".join(c for c in str(p.get("cpf") or "") if c.isdigit())
                p_name = _norm(p.get("nome") or "")
                if cpf_digits and p_cpf == cpf_digits:
                    chosen = p
                    break
                if name_norm and (name_norm in p_name or p_name in name_norm):
                    chosen = p
                    break
            if not chosen and patients:
                chosen = patients[0]
            if not chosen:
                return {
                    "total_appointments_found": 0,
                    "created": 0,
                    "already_existing": 0,
                    "skipped_particular": 0,
                    "skipped_unmapped": 0,
                    "jobs": [],
                    "patient_id": None,
                    "patient_name": patient_name,
                    "error": "Paciente não encontrado no iGUT.",
                }
            resolved_id = str(chosen.get("id") or "")
            resolved_name = resolved_name or str(chosen.get("nome") or "")
            resolved_cpf = resolved_cpf or str(chosen.get("cpf") or "")

        appointments = await self.igut.list_appointments_by_patient(patient_id=resolved_id)
        if date:
            appointments = [a for a in appointments if a.get("date") == date]

        result = await self._create_jobs_from_appointments(appointments)
        result["patient_id"] = resolved_id
        result["patient_name"] = resolved_name
        result["patient_cpf"] = resolved_cpf
        return result

    async def _create_jobs_from_appointments(
        self, appointments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        created_jobs: list[GuideJob] = []
        skipped_particular = 0
        skipped_unmapped = 0
        already_existing = 0

        for appt in appointments:
            insurance_name = appt["insurance"]["name"]
            specialty = appt["professional"]["specialty"]
            appt_type = appt["appointment_type"]

            route = self.router.resolve(
                insurance_name=insurance_name,
                specialty=specialty,
                appointment_type=appt_type,
                explicit_tuss_codes=appt.get("explicit_tuss_codes") or None,
            )
            if route is None:
                if "PARTICULAR" in _norm(insurance_name) or not insurance_name:
                    skipped_particular += 1
                else:
                    skipped_unmapped += 1
                continue

            crm, cbo, doc_spec = self._enrich_doctor(appt["professional"]["name"])
            # Completa com o que veio da API do iGUT quando o cadastro local não tiver
            crm = crm or str(appt["professional"].get("crm") or "")
            cbo = cbo or self.DEFAULT_CBO

            for batch_idx, batch_codes in enumerate(route.procedure_batches):
                candidate = GuideJob(
                    id=str(uuid.uuid4()),
                    tenant_slug=self.settings.tenant_slug,
                    igut_appointment_id=appt["appointment_id"],
                    batch_index=batch_idx,
                    status=GuideJobStatus.DISCOVERED,
                    patient_name=appt["patient"]["name"],
                    patient_cpf=appt["patient"]["cpf"],
                    patient_phone=appt["patient"]["phone"],
                    insurance_name=insurance_name,
                    card_number=str(appt.get("card_number") or ""),
                    doctor_name=appt["professional"]["name"],
                    doctor_crm=crm,
                    doctor_cbo=cbo,
                    specialty=specialty or doc_spec,
                    appointment_type=appt_type,
                    appointment_date=appt["date"],
                    appointment_time=appt["time"],
                    portal_key=route.portal_key,
                    procedure_codes=batch_codes,
                    metadata={
                        "unit": appt["unit"]["name"],
                        "operator_key": route.operator_key,
                        "patient_id": appt["patient"].get("id"),
                        "patient_birth_date": appt["patient"].get("birth_date"),
                        "patient_email": appt["patient"].get("email"),
                        "procedures": appt.get("procedures") or [],
                        "has_multiple_procedures": bool(appt.get("has_multiple_procedures")),
                    },
                )
                saved, was_created = self.store.upsert_job(candidate)
                if was_created:
                    self.store.record_event(
                        saved.id,
                        "JOB_DISCOVERED",
                        f"Job criado a partir do iGUT #{appt['appointment_id']} -> portal {route.display_name}.",
                        {"portal_key": route.portal_key, "batch_index": batch_idx, "procedure_codes": batch_codes},
                    )
                    created_jobs.append(saved)
                else:
                    already_existing += 1

        return {
            "date_start": appointments[0]["date"] if appointments else "",
            "date_end": appointments[-1]["date"] if appointments else "",
            "total_appointments_found": len(appointments),
            "created": len(created_jobs),
            "already_existing": already_existing,
            "skipped_particular": skipped_particular,
            "skipped_unmapped": skipped_unmapped,
            "jobs": [j.model_dump() for j in created_jobs],
        }

    async def handle_crm_document_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Recebe evento do AGS CRM (Sprint 0) quando um novo documento vai para o Google Drive."""
        patient = payload.get("patient") or {}
        drive_info = payload.get("drive") or {}
        cpf_digits = "".join(ch for ch in str(patient.get("cpf") or "") if ch.isdigit())
        phone_digits = "".join(ch for ch in str(patient.get("phone") or "") if ch.isdigit())
        folder_id = drive_info.get("patient_folder_id")

        candidate_jobs = self.store.list_jobs(tenant_slug=payload.get("tenant_slug") or self.settings.tenant_slug, limit=200)
        matched_ids: list[str] = []

        for job in candidate_jobs:
            if job.status not in (GuideJobStatus.DISCOVERED, GuideJobStatus.BLOCKED_MISSING_DOCS):
                continue
            j_cpf = "".join(ch for ch in job.patient_cpf if ch.isdigit())
            j_phone = "".join(ch for ch in job.patient_phone if ch.isdigit())
            is_match = (
                (cpf_digits and j_cpf and cpf_digits == j_cpf)
                or (phone_digits and j_phone and phone_digits[-8:] == j_phone[-8:])
                or (_norm(patient.get("name")) and _norm(patient.get("name")) == _norm(job.patient_name))
            )
            if not is_match:
                continue

            self.store.update_job(
                job.id,
                drive_patient_folder_id=folder_id or job.drive_patient_folder_id,
                metadata_patch={"last_crm_webhook_event": payload},
            )
            self.store.record_event(
                job.id,
                "CRM_DOC_SYNCED",
                f"Novo documento '{drive_info.get('file_name', 'arquivo')}' sincronizado no Drive ({drive_info.get('category', 'geral')}).",
                {"drive": drive_info},
            )
            matched_ids.append(job.id)

        return {"status": "accepted", "matched_job_ids": matched_ids}

    async def process_job(
        self,
        job_id: str,
        *,
        dossier_override: dict[str, Any] | None = None,
        target_url_override: str | None = None,
        portal_credentials_override: dict[str, str] | None = None,
        custom_goal: str | None = None,
        headless_override: bool | None = None,
        slow_mo_override: int | None = None,
        record_video_dir: str | None = None,
        poll_interval_seconds: float = 2.0,
        max_analysis_polls: int = 8,
        max_steps_override: int = 30,
        skip_igut_close: bool = False,
        bypass_circuit_breaker: bool = False,
    ) -> dict[str, Any]:
        """Executa o fluxo completo de um GuideJob: Drive -> Anti-Glosa -> Agente IA -> Pós-processamento."""
        job = self.store.get_job(job_id)
        if not job:
            raise ValueError(f"Job {job_id} não encontrado.")

        route = self.router.resolve(
            insurance_name=job.insurance_name,
            specialty=job.specialty,
            appointment_type=job.appointment_type,
            explicit_tuss_codes=job.procedure_codes or None,
        )
        if not route:
            raise ValueError(f"Não foi possível rotear o convênio '{job.insurance_name}'.")

        # 1. Coleta de Dossiê no Google Drive
        self.store.update_job(job.id, status=GuideJobStatus.DOCS_COLLECTING, portal_key=route.portal_key)
        dossier: dict[str, Any] = dict(dossier_override or {})
        medical_order_files: list[dict[str, Any]] = []
        medical_order_local_path: str | None = (job.metadata or {}).get("medical_order_local_path")

        if self.drive.is_configured():
            try:
                folder_id = job.drive_patient_folder_id
                if not folder_id:
                    folder = await self.drive.find_patient_folder(
                        cpf=job.patient_cpf,
                        phone=job.patient_phone,
                        name=job.patient_name,
                    )
                    if folder:
                        folder_id = folder["id"]
                        job = self.store.update_job(job.id, drive_patient_folder_id=folder_id) or job
                if folder_id:
                    if not dossier:
                        dossier = await self.drive.read_patient_dossier(folder_id)
                    medical_order_files = await self.drive.list_subfolder_files(folder_id, "03_Pedidos_Medicos")
                    self.store.record_event(
                        job.id,
                        "DRIVE_DOSSIER_LOADED",
                        f"Dossiê carregado do Google Drive (pasta {folder_id}).",
                        {"medical_orders_found": len(medical_order_files)},
                    )
            except Exception as drive_exc:
                logger.warning("Falha transitória ao consultar Google Drive para job %s (seguindo com dossiê disponível): %s", job.id, drive_exc)

        # 1b. Pré-requisito de Pedido Médico (varredura no Prontuário iGUT <= 30 dias + emissão 100% automática Dr. Marcondes)
        if route.requires_medical_order_attachment:
            job, medical_order_local_path = await self._ensure_medical_order_if_needed(
                job=job,
                route=route,
                dossier=dossier,
                medical_order_files=medical_order_files,
                medical_order_local_path=medical_order_local_path,
                headless_override=headless_override,
            )

        # 2. Auditoria Anti-Glosa
        self.store.update_job(job.id, status=GuideJobStatus.ANTI_GLOSA_AUDIT)
        audit = self.auditor.audit(
            job,
            route,
            dossier,
            medical_order_files=medical_order_files,
        )
        if audit.extracted_card_number and audit.extracted_card_number != job.card_number and audit.approved:
            job = self.store.update_job(job.id, card_number=audit.extracted_card_number) or job

        self.store.record_event(
            job.id,
            "ANTI_GLOSA_RESULT",
            f"Auditoria Anti-Glosa: {audit.status}",
            audit.model_dump(),
        )

        # Persiste resultado da auditoria no ficha_paciente.json do Drive se configurado
        if job.drive_patient_folder_id and self.drive.is_configured():
            try:
                await self.drive.update_patient_dossier(
                    job.drive_patient_folder_id,
                    {
                        "auditoria_anti_glosa": {
                            "ultimo_status": audit.status,
                            "ultima_checagem": datetime.now(timezone.utc).isoformat(),
                            "pendencias": [i.message for i in audit.issues],
                        }
                    },
                )
            except Exception as exc:
                logger.warning("Não foi possível atualizar auditoria no Drive: %s", exc)

        if not audit.approved:
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.BLOCKED_MISSING_DOCS,
                denial_reason=audit.alert_message,
            ) or job
            self._record_audit_dashboard_alert(job, route, audit)
            await self.notifier.notify_anti_glosa_block(job, audit)
            return {"job": job.model_dump(), "audit": audit.model_dump(), "execution": None}

        # 3. Modo SHADOW para após auditoria (não acessa portal)
        job = self.store.update_job(
            job.id,
            status=GuideJobStatus.READY_FOR_PORTAL,
            procedure_codes=job.procedure_codes or route.procedure_codes,
        ) or job

        if self.settings.automation_mode == "SHADOW" and not target_url_override:
            self.store.record_event(
                job.id,
                "SHADOW_MODE_STOP",
                "Modo SHADOW ativo: pronto para o portal, mas execução real pausada por configuração.",
            )
            return {"job": job.model_dump(), "audit": audit.model_dump(), "execution": None}

        # Baixa pedido médico do Drive se necessário para anexo
        if (
            route.requires_medical_order_attachment
            and not medical_order_local_path
            and audit.medical_order_file_id
            and self.drive.is_configured()
        ):
            dest = Path(self.settings.downloads_dir) / f"pedido_{job.id}.pdf"
            await self.drive.download_file(audit.medical_order_file_id, dest)
            medical_order_local_path = str(dest)

        # 4. Execução via Conector Determinístico ou Agente IA (com Circuit Breaker por portal)
        if not bypass_circuit_breaker:
            active_breaker = self.store.is_portal_open(job.tenant_slug, route.portal_key)
            if active_breaker:
                retry_after = str(active_breaker.get("cooldown_until") or "")
                defer_reason = (
                    f"Portal {route.display_name} pausado por instabilidade até {retry_after}. "
                    f"Motivo: {active_breaker.get('reason') or 'instabilidade detectada'}"
                )
                job = self.store.update_job(
                    job.id,
                    status=GuideJobStatus.PORTAL_UNSTABLE_DEFERRED,
                    denial_reason=defer_reason,
                    metadata_patch={
                        "deferred_by_circuit_breaker": True,
                        "retry_after": retry_after,
                        "circuit_breaker_screenshot": active_breaker.get("screenshot_path"),
                    },
                ) or job
                self.store.record_event(
                    job.id,
                    "PORTAL_CIRCUIT_BREAKER_DEFERRED",
                    defer_reason,
                    {"portal_key": route.portal_key, "breaker": active_breaker},
                )
                return {
                    "job": job.model_dump(),
                    "audit": audit.model_dump(),
                    "execution": None,
                    "circuit_breaker": active_breaker,
                }

        self.store.update_job(job.id, status=GuideJobStatus.PORTAL_RUNNING)
        start_url = target_url_override or route.url
        if not start_url:
            raise ValueError(f"URL de portal não configurada para {route.portal_key}.")

        exec_result: PortalExecutionResult
        if route.portal_key == "saude_caixa" and route.motor == "BennerWesWorker":
            exec_result = await self._execute_benner_wes(
                job=job,
                route=route,
                medical_order_local_path=medical_order_local_path,
                target_url_override=target_url_override,
                portal_credentials_override=portal_credentials_override,
                headless_override=headless_override,
                slow_mo_override=slow_mo_override,
                record_video_dir=record_video_dir,
            )
        elif (
            route.portal_key == "gdf_saude"
            and route.motor == "MaidaGdfWorker"
            and (
                not target_url_override
                or "maida.health" in target_url_override
                or "portal.amhp.com.br" in target_url_override
            )
        ):
            exec_result = await self._execute_maida_gdf(
                job=job,
                route=route,
                medical_order_local_path=medical_order_local_path,
                target_url_override=target_url_override,
                portal_credentials_override=portal_credentials_override,
                headless_override=headless_override,
                slow_mo_override=slow_mo_override,
                record_video_dir=record_video_dir,
            )
        else:
            exec_result = await self.browser_agent.execute_guide_flow(
                job=job,
                route=route,
                start_url=start_url,
                portal_credentials=portal_credentials_override or self._portal_credentials(route.portal_key),
                medical_order_local_path=medical_order_local_path,
                headless_override=headless_override,
                slow_mo_override=slow_mo_override,
                record_video_dir=record_video_dir,
                custom_goal=custom_goal,
                poll_interval_seconds=poll_interval_seconds,
                max_analysis_polls=max_analysis_polls,
                max_steps=max_steps_override,
            )

        self.store.record_event(
            job.id,
            "PORTAL_EXECUTION_FINISHED",
            f"Agente IA concluiu interação no portal com status {exec_result.final_status}.",
            {
                "final_status": exec_result.final_status,
                "guide_number": exec_result.guide_number,
                "auth_password": exec_result.auth_password,
                "validity_date": exec_result.validity_date,
                "steps_count": len(exec_result.steps_executed),
                "ai_provider": exec_result.ai_provider_used,
                "pdf_local_path": exec_result.pdf_local_path,
            },
        )

        # 5. Atualiza status e dispara ações pós-portal (Drive + iGUT + Notifier + Dashboard Alerts)
        breaker_payload: dict[str, Any] | None = None
        if exec_result.final_status == "AUTHORIZED":
            self.store.close_portal_breaker(job.tenant_slug, route.portal_key)
            self.store.auto_resolve_portal_alerts(job.tenant_slug, route.portal_key)
            self.store.auto_resolve_job_alerts(job.id)
            drive_pdf_id: str | None = None
            drive_pdf_link: str | None = None

            # 5a. Sobe o PDF para o Google Drive do paciente (cria a pasta se não existir)
            if exec_result.pdf_local_path and self.drive.is_configured():
                try:
                    folder_id = job.drive_patient_folder_id
                    if not folder_id:
                        folder_id = await self.drive.ensure_patient_folder(
                            cpf=job.patient_cpf,
                            phone=job.patient_phone,
                            name=job.patient_name,
                        )
                        if folder_id:
                            job = self.store.update_job(job.id, drive_patient_folder_id=folder_id) or job
                    if folder_id:
                        pdf_file = Path(exec_result.pdf_local_path)
                        uploaded = await self.drive.upload_guide_pdf(
                            folder_id,
                            pdf_file,
                            pdf_file.name,
                        )
                        drive_pdf_id = uploaded.get("id")
                        drive_pdf_link = uploaded.get("webViewLink")
                        await self.drive.update_patient_dossier(
                            folder_id,
                            {},
                            append_guide={
                                "job_id": job.id,
                                "igut_appointment_id": job.igut_appointment_id,
                                "portal": route.portal_key,
                                "numero_guia": exec_result.guide_number,
                                "senha": exec_result.auth_password,
                                "validade": exec_result.validity_date,
                                "drive_pdf_file_id": drive_pdf_id,
                                "drive_pdf_link": drive_pdf_link,
                                "emitida_em": datetime.now(timezone.utc).isoformat(),
                            },
                        )
                        logger.info("PDF da guia %s salvo no Google Drive (id=%s).", exec_result.guide_number, drive_pdf_id)
                except Exception as exc:
                    logger.warning("Falha ao subir PDF da guia para o Google Drive: %s", exc)

            # 5b. Fecha a guia no iGUT (Códigos e Guia + envio do PDF + status)
            if skip_igut_close:
                igut_close = {
                    "success": False,
                    "skipped": True,
                    "reason": "Fechamento no iGUT desativado nesta execução assistida.",
                }
                self.store.record_event(
                    job.id,
                    "IGUT_CLOSE_SKIPPED",
                    "Fechamento no iGUT ignorado nesta execução assistida (conferência humana).",
                )
            else:
                self.store.update_job(job.id, status=GuideJobStatus.IGUT_CLOSING)
                igut_close = await self.igut_close_guide(job, exec_result)
            igut_ok = igut_close.get("success", False)

            final_status = (
                GuideJobStatus.COMPLETED
                if (self.settings.automation_mode == "AUTONOMOUS" and igut_ok)
                else GuideJobStatus.AUTHORIZED
            )
            if not igut_ok and igut_close.get("errors"):
                # Erros no fechamento não bloqueiam: guia está autorizada, avisar
                logger.warning(
                    "Fechamento iGUT parcial para appt %s: %s",
                    job.igut_appointment_id,
                    igut_close["errors"],
                )
                self.store.create_alert(
                    job.tenant_slug,
                    category="EXECUTION_ERROR",
                    severity="WARNING",
                    title=f"Guia autorizada, mas fechamento no iGUT falhou — {job.patient_name}",
                    message="; ".join(str(e) for e in igut_close["errors"]),
                    recommended_action="Abrir a guia autorizada no PDF e finalizar o status/anexo manualmente no iGUT.",
                    job_id=job.id,
                    portal_key=route.portal_key,
                    patient_name=job.patient_name,
                    insurance_name=job.insurance_name,
                    screenshot_path=exec_result.screenshot_path,
                )

            job = self.store.update_job(
                job.id,
                status=final_status,
                guide_number=exec_result.guide_number,
                auth_password=exec_result.auth_password,
                validity_date=exec_result.validity_date,
                drive_pdf_file_id=drive_pdf_id,
                metadata_patch={
                    "pdf_local_path": exec_result.pdf_local_path,
                    "drive_pdf_link": drive_pdf_link,
                    "screenshot_path": exec_result.screenshot_path,
                    "igut_close": igut_close,
                },
            ) or job
            await self.notifier.notify_guide_authorized(job, exec_result)

        elif exec_result.final_status == "IN_ANALYSIS":
            self.store.close_portal_breaker(job.tenant_slug, route.portal_key)
            self.store.auto_resolve_portal_alerts(job.tenant_slug, route.portal_key)
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.IN_ANALYSIS,
                guide_number=exec_result.guide_number,
                metadata_patch={"screenshot_path": exec_result.screenshot_path},
            ) or job
            await self.notifier.notify_guide_in_analysis(job, exec_result)

        elif exec_result.final_status == "DENIED":
            from core.orchestrator.insights import diagnose_glosa_causes

            self.store.close_portal_breaker(job.tenant_slug, route.portal_key)
            self.store.auto_resolve_portal_alerts(job.tenant_slug, route.portal_key)
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.DENIED,
                denial_reason=exec_result.denial_reason,
                metadata_patch={"screenshot_path": exec_result.screenshot_path},
            ) or job
            diag = diagnose_glosa_causes(
                denial_reason=exec_result.denial_reason or "",
                appointment_type=job.appointment_type,
                procedure_codes=job.procedure_codes,
                metadata=job.metadata,
            )
            causes_text = "\n".join(f"• {c}" for c in diag["probable_causes"])
            self.store.create_alert(
                job.tenant_slug,
                category="GLOSA_DENIED",
                severity="CRITICAL",
                title=f"Guia negada / Glosa ({route.display_name}) — {job.patient_name}",
                message=(
                    f"Retorno do portal: {diag['original_reason']}\n\n"
                    f"Possíveis causas analisadas pela IA:\n{causes_text}"
                ),
                recommended_action=(
                    "Revisar as causas prováveis acima (validade do pedido ≤ 30d, cobertura parcial, "
                    "procedimento/TUSS faltante ou carência) e tratar manualmente ou reenviar a guia."
                ),
                job_id=job.id,
                portal_key=route.portal_key,
                patient_name=job.patient_name,
                insurance_name=job.insurance_name,
                screenshot_path=exec_result.screenshot_path,
                metadata={"glosa_diagnosis": diag},
            )
            await self.notifier.notify_guide_denied(job, exec_result)

        elif exec_result.final_status == "PORTAL_UNSTABLE" or exec_result.portal_unstable:
            opened = self.store.open_portal_breaker(
                job.tenant_slug,
                route.portal_key,
                reason=exec_result.denial_reason or f"Instabilidade detectada em {route.display_name}.",
                cooldown_hours=self.settings.circuit_breaker_cooldown_hours,
                pause_until_next_day=self.settings.circuit_breaker_pause_until_next_day,
                screenshot_path=exec_result.screenshot_path,
            )
            breaker_payload = opened["breaker"]
            retry_after = str(breaker_payload.get("cooldown_until") or "")
            defer_reason = (
                f"Portal {route.display_name} instável — tentativas pausadas até {retry_after}. "
                f"Detalhe: {breaker_payload.get('reason')}"
            )
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.PORTAL_UNSTABLE_DEFERRED,
                denial_reason=defer_reason,
                metadata_patch={
                    "screenshot_path": exec_result.screenshot_path,
                    "deferred_by_circuit_breaker": True,
                    "retry_after": retry_after,
                },
            ) or job
            deferred_ids = self.store.defer_pending_jobs_for_portal(
                job.tenant_slug,
                route.portal_key,
                reason=defer_reason,
                retry_after=retry_after,
                exclude_job_id=job.id,
            )
            self.store.record_event(
                job.id,
                "PORTAL_CIRCUIT_BREAKER_OPENED",
                defer_reason,
                {
                    "portal_key": route.portal_key,
                    "breaker": breaker_payload,
                    "deferred_job_ids": deferred_ids,
                },
            )
            self.store.create_alert(
                job.tenant_slug,
                category="PORTAL_DOWN",
                severity="CRITICAL",
                title=f"Portal fora do ar: {route.display_name} ({len(deferred_ids) + 1} guia(s) em pausa)",
                message=str(breaker_payload.get("reason") or defer_reason),
                recommended_action=(
                    f"A automação deste convênio foi pausada isoladamente e voltará a testar sozinha após {retry_after}. "
                    "Demais convênios seguem operando normalmente."
                ),
                job_id=None,
                portal_key=route.portal_key,
                insurance_name=route.display_name,
                screenshot_path=exec_result.screenshot_path,
                requires_human_action=False,
                metadata={
                    "retry_after": retry_after,
                    "deferred_count": len(deferred_ids) + 1,
                },
            )
            if not opened["already_open"]:
                await self.notifier.notify_portal_circuit_opened(
                    portal_key=route.portal_key,
                    display_name=route.display_name,
                    reason=str(breaker_payload.get("reason") or defer_reason),
                    cooldown_until=retry_after,
                    screenshot_path=exec_result.screenshot_path,
                    deferred_count=len(deferred_ids) + 1,
                )

        elif exec_result.final_status == "AWAITING_HUMAN_2FA":
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.AWAITING_HUMAN_2FA,
                denial_reason=exec_result.denial_reason,
                metadata_patch={"screenshot_path": exec_result.screenshot_path},
            ) or job
            self.store.create_alert(
                job.tenant_slug,
                category="HUMAN_2FA_REQUIRED",
                severity="CRITICAL",
                title=f"CAPTCHA / 2FA exigido ({route.display_name}) — {job.patient_name}",
                message=exec_result.denial_reason or "O portal exigiu verificação humana (CAPTCHA ou 2FA).",
                recommended_action="Validar o 2FA/CAPTCHA ou realizar a emissão manual deste atendimento.",
                job_id=job.id,
                portal_key=route.portal_key,
                patient_name=job.patient_name,
                insurance_name=job.insurance_name,
                screenshot_path=exec_result.screenshot_path,
            )
            await self.notifier.notify_needs_human_2fa(job, exec_result)

        elif exec_result.final_status == "CREDENTIAL_LOCKED":
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.CREDENTIAL_LOCKED,
                denial_reason=exec_result.denial_reason,
            ) or job
            self.store.create_alert(
                job.tenant_slug,
                category="EXECUTION_ERROR",
                severity="CRITICAL",
                title=f"Credencial bloqueada ou inválida ({route.display_name})",
                message=exec_result.denial_reason or "O portal recusou as credenciais (guardrail impediu reset automático).",
                recommended_action="Conferir usuário/senha do portal com a administração da clínica antes de tentar novamente.",
                job_id=job.id,
                portal_key=route.portal_key,
                patient_name=job.patient_name,
                insurance_name=job.insurance_name,
                screenshot_path=exec_result.screenshot_path,
            )

        else:
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.IGUT_CLOSE_FAILED,
                denial_reason=exec_result.denial_reason,
                metadata_patch=(
                    {"screenshot_path": exec_result.screenshot_path}
                    if exec_result.screenshot_path
                    else None
                ),
            ) or job
            self.store.create_alert(
                job.tenant_slug,
                category="EXECUTION_ERROR",
                severity="CRITICAL",
                title=f"Erro na automação ({route.display_name}) — {job.patient_name}",
                message=exec_result.denial_reason or "Falha inesperada durante a execução no portal.",
                recommended_action="Consultar o print/timeline do job e finalizar manualmente ou acionar 'Tentar novamente'.",
                job_id=job.id,
                portal_key=route.portal_key,
                patient_name=job.patient_name,
                insurance_name=job.insurance_name,
                screenshot_path=exec_result.screenshot_path,
            )

        return {
            "job": job.model_dump(),
            "audit": audit.model_dump(),
            "execution": exec_result.model_dump(),
            "circuit_breaker": breaker_payload,
        }

    async def _execute_benner_wes(
        self,
        *,
        job: GuideJob,
        route: PortalRoute,
        medical_order_local_path: str | None = None,
        target_url_override: str | None = None,
        portal_credentials_override: dict[str, str] | None = None,
        headless_override: bool | None = None,
        slow_mo_override: int | None = None,
        record_video_dir: str | None = None,
    ) -> PortalExecutionResult:
        """Executa o fluxo determinístico do Saúde Caixa/Benner WES.

        Substitui o agente LLM para este portal: os seletores e popups do Benner
        já foram mapeados e validados, então o caminho é reproduzido passo a
        passo, com menos variabilidade e sem custo de tokens.
        """
        credentials = portal_credentials_override or {}
        username = credentials.get("username") or os.getenv("PORTAL_AMHP_USER", "")
        password = credentials.get("password") or os.getenv("PORTAL_AMHP_PASS", "")

        headless = (
            self.settings.playwright_headless
            if headless_override is None
            else headless_override
        )
        slow_mo = (
            slow_mo_override
            if slow_mo_override is not None
            else (self.settings.browser_slow_mo_ms or 0)
        )

        amhp_url = ""
        if target_url_override and "portal.amhp.com.br" in target_url_override:
            amhp_url = target_url_override

        codes = job.procedure_codes or route.procedure_codes or ["10101012"]
        cid = str((job.metadata or {}).get("cid") or "")

        connector = BennerWesConnector(
            amhp_url=amhp_url or None,
            username=username or None,
            password=password or None,
            headless=headless,
            slow_mo=slow_mo,
            downloads_dir=self.settings.downloads_dir,
            screenshots_dir=self.settings.screenshots_dir,
            dry_run=self.settings.automation_mode == "SHADOW",
            record_video_dir=record_video_dir,
            in_analysis_wait_seconds=self.settings.in_analysis_wait_seconds,
            in_analysis_poll_interval_seconds=self.settings.in_analysis_poll_interval_seconds,
        )

        async with connector:
            existing_auth = str(
                (job.metadata or {}).get("existing_authorization") or job.guide_number or ""
            ).strip()
            if existing_auth:
                # Reaproveita uma guia já autorizada (ex.: emitida manualmente
                # ou em execução anterior) em vez de criar duplicidade.
                dest = (
                    Path(self.settings.downloads_dir)
                    / "guias"
                    / f"guia_{existing_auth}.pdf"
                )
                result = await connector.fetch_guide(existing_auth, dest)
                result.setdefault("steps", [])
                result["steps"] = list(result["steps"]) + [
                    f"Guia existente reaproveitada: {existing_auth}"
                ]
            else:
                result = await connector.authorize_consultation(
                    card_number=job.card_number,
                    patient_name=job.patient_name,
                    cbo=job.doctor_cbo or self.DEFAULT_CBO,
                    procedure_codes=list(codes),
                    appointment_date=job.appointment_date,
                    appointment_time=job.appointment_time or "09:00",
                    appointment_type=job.appointment_type or "Consulta",
                    cid=cid,
                    medical_order_pdf_path=medical_order_local_path,
                    reuse_existing=False,
                )

        status = str(result.get("status") or "FAILED").upper()
        is_unstable = bool(result.get("portal_unstable"))
        if is_unstable:
            final_status = "PORTAL_UNSTABLE"
        elif status == "AUTHORIZED":
            final_status = "AUTHORIZED"
        elif status == "DENIED":
            final_status = "DENIED"
        elif status == "DRY_RUN":
            final_status = "AWAITING_HUMAN_2FA"
        else:
            final_status = "IN_ANALYSIS" if status != "FAILED" else "FAILED"

        steps = [
            {"step": idx + 1, "action": "deterministic", "thought": text}
            for idx, text in enumerate(result.get("steps") or [])
        ]
        errors = result.get("errors") or []
        denial_reason = result.get("denial_reason") or ("; ".join(errors) if errors else None)

        return PortalExecutionResult(
            final_status=final_status,  # type: ignore[arg-type]
            portal_unstable=is_unstable,
            guide_number=result.get("guide_number") or None,
            auth_password=result.get("auth_password") or None,
            validity_date=result.get("validity_date") or None,
            authorization_date=(
                datetime.now().strftime("%d/%m/%Y")
                if final_status == "AUTHORIZED"
                else None
            ),
            denial_reason=denial_reason,
            pdf_local_path=result.get("pdf_path") or None,
            screenshot_path=result.get("screenshot_path") or None,
            steps_executed=steps,
            ai_provider_used="benner-wes-deterministic",
        )

    async def _execute_maida_gdf(
        self,
        *,
        job: GuideJob,
        route: PortalRoute,
        medical_order_local_path: str | None = None,
        target_url_override: str | None = None,
        portal_credentials_override: dict[str, str] | None = None,
        headless_override: bool | None = None,
        slow_mo_override: int | None = None,
        record_video_dir: str | None = None,
    ) -> PortalExecutionResult:
        """Executa o fluxo determinístico do portal INAS — GDF Saúde (Maida Health)."""
        credentials = portal_credentials_override or self._portal_credentials("gdf_saude")
        username = credentials.get("username") or ""
        password = credentials.get("password") or ""

        headless = (
            self.settings.playwright_headless
            if headless_override is None
            else headless_override
        )
        slow_mo = (
            slow_mo_override
            if slow_mo_override is not None
            else (self.settings.browser_slow_mo_ms or 0)
        )
        login_url = None
        if target_url_override and "maida.health" in target_url_override:
            login_url = target_url_override

        codes = job.procedure_codes or route.procedure_codes or ["10101012"]
        cid = str((job.metadata or {}).get("cid") or "")

        connector = MaidaGdfConnector(
            login_url=login_url,
            username=username or None,
            password=password or None,
            headless=headless,
            slow_mo=slow_mo,
            downloads_dir=self.settings.downloads_dir,
            screenshots_dir=self.settings.screenshots_dir,
            dry_run=self.settings.automation_mode == "SHADOW",
            record_video_dir=record_video_dir,
            in_analysis_wait_seconds=self.settings.in_analysis_wait_seconds,
            in_analysis_poll_interval_seconds=self.settings.in_analysis_poll_interval_seconds,
        )

        async with connector:
            result = await connector.authorize_consultation(
                card_number=job.card_number,
                patient_cpf=job.patient_cpf,
                patient_name=job.patient_name,
                doctor_name=job.doctor_name,
                doctor_crm=job.doctor_crm,
                cbo=job.doctor_cbo or self.DEFAULT_CBO,
                specialty=job.specialty or "Ginecologia e Obstetrícia",
                procedure_codes=list(codes),
                appointment_date=job.appointment_date,
                appointment_type=job.appointment_type or "Consulta",
                cid=cid,
                guide_type=route.guide_type,
                medical_order_pdf_path=medical_order_local_path,
            )

        status = str(result.get("status") or "FAILED").upper()
        is_unstable = bool(result.get("portal_unstable"))
        if is_unstable:
            final_status = "PORTAL_UNSTABLE"
        elif status == "AUTHORIZED":
            final_status = "AUTHORIZED"
        elif status == "DENIED":
            final_status = "DENIED"
        elif status == "DRY_RUN":
            final_status = "AWAITING_HUMAN_2FA"
        else:
            final_status = "IN_ANALYSIS" if status != "FAILED" else "FAILED"

        steps = [
            {"step": idx + 1, "action": "deterministic", "thought": text}
            for idx, text in enumerate(result.get("steps") or [])
        ]
        errors = result.get("errors") or []
        denial_reason = result.get("denial_reason") or ("; ".join(errors) if errors else None)

        return PortalExecutionResult(
            final_status=final_status,  # type: ignore[arg-type]
            portal_unstable=is_unstable,
            guide_number=result.get("guide_number") or None,
            auth_password=result.get("auth_password") or None,
            validity_date=result.get("validity_date") or None,
            authorization_date=(
                datetime.now().strftime("%d/%m/%Y")
                if final_status == "AUTHORIZED"
                else None
            ),
            denial_reason=denial_reason,
            pdf_local_path=result.get("pdf_path") or None,
            screenshot_path=result.get("screenshot_path") or None,
            steps_executed=steps,
            ai_provider_used="maida-gdf-deterministic",
        )

    def _igut_scraper(self, dry_run: bool = False) -> IgutWebScraper:
        """Cria um IgutWebScraper com as configurações do tenant.

        Estratégia de autenticação (em ordem de prioridade):
        1. CDP: se IGUT_CDP_URL estiver no env (Chrome real com --remote-debugging-port)
        2. storage_state: sessão salva de login manual anterior
        3. Falha com instrução para gerar a sessão
        """
        storage_path = Path(self.settings.storage_state_dir) / f"{self.settings.tenant_slug}_igut.json"
        cdp_url = os.getenv("IGUT_CDP_URL", "")
        return IgutWebScraper(
            base_url=self.settings.igut_web_url,
            username=self.settings.igut_web_user,
            password=self.settings.igut_web_pass,
            storage_state_path=str(storage_path),
            cdp_url=cdp_url or None,
            headless=self.settings.playwright_headless,
            slow_mo=self.settings.browser_slow_mo_ms or 300,
            dry_run=dry_run,
        )

    async def igut_close_guide(
        self,
        job: GuideJob,
        exec_result: PortalExecutionResult,
        *,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        """Executa o fechamento da guia no iGUT Web após autorização no portal.

        - Preenche 'Códigos e Guia' (Nº Guia, Senha, Validade, Data Autorização).
        - Envia o PDF autorizado como arquivo do paciente.
        - Altera o status da consulta para Autorizado.
        """
        # Em modo SHADOW nunca escreve; em AUTONOMOUS escreve de verdade
        effective_dry = dry_run
        if effective_dry is None:
            effective_dry = self.settings.automation_mode == "SHADOW"

        # Data de autorização: usa a do resultado ou hoje
        auth_date = (
            exec_result.authorization_date
            or exec_result.validity_date
            or datetime.now(timezone.utc).strftime("%d/%m/%Y")
        )

        # Data de agendamento DD/MM para o nome do arquivo
        appt_ddmm = ""
        if job.appointment_date:
            try:
                appt_ddmm = datetime.strptime(job.appointment_date[:10], "%Y-%m-%d").strftime("%d/%m")
            except ValueError:
                appt_ddmm = job.appointment_date[:5]

        scraper = self._igut_scraper(dry_run=effective_dry)
        try:
            async with scraper:
                close_result = await scraper.close_guide(
                    appointment_id=job.igut_appointment_id,
                    guide_number=exec_result.guide_number or "",
                    auth_password=exec_result.auth_password or "",
                    validity_date=exec_result.validity_date or "",
                    authorization_date=auth_date,
                    procedure_codes=job.procedure_codes or [],
                    appointment_type=job.appointment_type or "Consulta",
                    pdf_local_path=exec_result.pdf_local_path,
                    doctor_name=job.doctor_name,
                    appointment_date_ddmm=appt_ddmm,
                )
        except Exception as exc:
            logger.error("Erro no fechamento iGUT (appt %s): %s", job.igut_appointment_id, exc)
            close_result = {"success": False, "errors": [str(exc)]}

        self.store.record_event(
            job.id,
            "IGUT_CLOSE_RESULT",
            f"Fechamento iGUT: codigos_guia={close_result.get('codigos_guia_filled')}, "
            f"pdf={close_result.get('pdf_uploaded')}, status={close_result.get('status_changed')}",
            close_result,
        )
        return close_result

    async def recheck_in_analysis_jobs(
        self,
        *,
        target_url_override: str | None = None,
        headless_override: bool | None = None,
    ) -> dict[str, Any]:
        pending = self.store.list_jobs(tenant_slug=self.settings.tenant_slug, status=GuideJobStatus.IN_ANALYSIS)
        results = []
        for job in pending:
            res = await self.process_job(
                job.id,
                target_url_override=target_url_override,
                headless_override=headless_override,
            )
            results.append({"job_id": job.id, "new_status": res["job"]["status"]})
        return {"checked": len(results), "results": results}

    async def retry_deferred_portal_jobs(
        self,
        *,
        portal_key: str | None = None,
        force_reset_breaker: bool = False,
        target_url_override: str | None = None,
        headless_override: bool | None = None,
    ) -> dict[str, Any]:
        """Reprocessa guias adiadas pelo Circuit Breaker após a janela de pausa (ou reset manual)."""
        deferred = self.store.list_jobs(
            tenant_slug=self.settings.tenant_slug,
            status=GuideJobStatus.PORTAL_UNSTABLE_DEFERRED,
            limit=200,
        )
        if portal_key:
            deferred = [j for j in deferred if j.portal_key == portal_key]

        if force_reset_breaker:
            target_portals = {j.portal_key for j in deferred if j.portal_key}
            if portal_key:
                target_portals.add(portal_key)
            for pkey in target_portals:
                self.store.close_portal_breaker(self.settings.tenant_slug, pkey)

        results: list[dict[str, Any]] = []
        skipped_open_breaker = 0
        for job in deferred:
            if job.portal_key and self.store.is_portal_open(self.settings.tenant_slug, job.portal_key):
                skipped_open_breaker += 1
                results.append(
                    {
                        "job_id": job.id,
                        "portal_key": job.portal_key,
                        "new_status": job.status.value,
                        "skipped": True,
                    }
                )
                continue
            res = await self.process_job(
                job.id,
                target_url_override=target_url_override,
                headless_override=headless_override,
            )
            results.append(
                {
                    "job_id": job.id,
                    "portal_key": job.portal_key,
                    "new_status": res["job"]["status"],
                    "skipped": False,
                }
            )
        return {
            "total_deferred": len(deferred),
            "retried": sum(1 for r in results if not r["skipped"]),
            "skipped_open_breaker": skipped_open_breaker,
            "results": results,
        }

    # ------------------------------------------------------------------
    # Pedido Médico Automático (Varredura Prontuário iGUT <= 30d + Dr. Marcondes)
    # ------------------------------------------------------------------

    def _get_medical_order_client(
        self,
        *,
        headless_override: bool | None = None,
    ) -> IgutMedicalOrderClient | None:
        if self.medical_order_client is not None:
            return self.medical_order_client

        admin_storage = Path(self.settings.storage_state_dir) / f"{self.settings.tenant_slug}_igut.json"
        doctor_storage = Path(self.settings.storage_state_dir) / f"{self.settings.tenant_slug}_igut_doctor.json"
        cdp_url = os.getenv("IGUT_CDP_URL", "")
        doctor_cdp_url = os.getenv("IGUT_DOCTOR_CDP_URL", "")

        has_any_igut_web = bool(
            admin_storage.exists()
            or doctor_storage.exists()
            or cdp_url
            or doctor_cdp_url
            or (self.settings.igut_doctor_user and self.settings.igut_doctor_pass)
        )
        if not has_any_igut_web:
            return None

        issuer_cfg = (self.pack.config.get("medical_order_issuer") or {})
        return IgutMedicalOrderClient(
            base_url=self.settings.igut_web_url,
            admin_storage_state_path=str(admin_storage),
            doctor_storage_state_path=str(doctor_storage),
            doctor_username=self.settings.igut_doctor_user,
            doctor_password=self.settings.igut_doctor_pass,
            doctor_name=str(issuer_cfg.get("doctor_name") or self.settings.igut_doctor_name),
            default_unit=str(issuer_cfg.get("default_unit") or self.settings.igut_doctor_default_unit),
            cdp_url=cdp_url or None,
            doctor_cdp_url=doctor_cdp_url or None,
            downloads_dir=self.settings.downloads_dir,
            screenshots_dir=self.settings.screenshots_dir,
            headless=self.settings.playwright_headless if headless_override is None else headless_override,
            slow_mo=self.settings.browser_slow_mo_ms or 180,
            dry_run=self.settings.automation_mode == "SHADOW",
        )

    def _has_valid_drive_order(
        self,
        job: GuideJob,
        dossier: dict[str, Any],
        medical_order_files: list[dict[str, Any]],
        medical_order_local_path: str | None,
    ) -> bool:
        if medical_order_local_path:
            return True
        docs_info = dossier.get("documentos") or {}
        order_doc = docs_info.get("pedido_medico") or dossier.get("pedido_medico") or {}
        has_drive = bool(medical_order_files) or (
            isinstance(order_doc, dict) and bool(order_doc.get("drive_file_id"))
        )
        if not has_drive:
            return False
        # Se tem data no dossiê e já está > 30 dias, consideramos vencido para buscar/emitir novo no iGUT
        if isinstance(order_doc, dict):
            from core.auditor.anti_glosa import _parse_date

            raw_dt = order_doc.get("data_pedido") or order_doc.get("data_emissao")
            parsed = _parse_date(raw_dt)
            ref = _parse_date(job.appointment_date) or datetime.now(timezone.utc).date()
            if parsed and (ref - parsed).days > self.auditor.max_medical_order_age_days:
                return False
        return True

    async def _ensure_medical_order_if_needed(
        self,
        *,
        job: GuideJob,
        route: PortalRoute,
        dossier: dict[str, Any],
        medical_order_files: list[dict[str, Any]],
        medical_order_local_path: str | None,
        headless_override: bool | None = None,
    ) -> tuple[GuideJob, str | None]:
        """Garante pedido médico válido (<= 30 dias): checa Drive -> varre Prontuário iGUT -> emite via Dr. Marcondes."""
        if self._has_valid_drive_order(job, dossier, medical_order_files, medical_order_local_path):
            return job, medical_order_local_path

        client = self._get_medical_order_client(headless_override=headless_override)
        if client is None:
            return job, medical_order_local_path

        issuer_cfg = self.pack.config.get("medical_order_issuer") or {}
        max_days = int(
            issuer_cfg.get("validity_days")
            or (self.pack.config.get("clinical_rules") or {}).get("max_medical_order_age_days")
            or self.auditor.max_medical_order_age_days
        )
        search_tabs = list(issuer_cfg.get("search_tabs") or ["Exames", "Relatorios/Laudos", "Arquivos"])

        from core.auditor.anti_glosa import _parse_date, validate_card_number

        ref_date = _parse_date(job.appointment_date) or datetime.now(timezone.utc).date()

        # 1. Varredura nas abas Exames e Relatorios/Laudos do Prontuário no iGUT
        lookup: MedicalOrderLookupResult = await client.scan_patient_medical_orders(
            patient_name=job.patient_name,
            patient_cpf=job.patient_cpf,
            patient_id=str((job.metadata or {}).get("patient_id") or ""),
            procedure_name=job.appointment_type,
            specialty=job.specialty,
            procedure_codes=job.procedure_codes or route.procedure_codes,
            appointment_id=job.igut_appointment_id,
            reference_date=ref_date,
            max_age_days=max_days,
            search_tabs=search_tabs,
        )

        # Aproveita carteirinha do card do prontuário se a do job estiver vazia ou fake
        if lookup.extracted_card_number:
            cur_ok, _, _ = validate_card_number(job.card_number)
            new_ok, _, _ = validate_card_number(lookup.extracted_card_number)
            if not cur_ok and new_ok:
                job = self.store.update_job(job.id, card_number=lookup.extracted_card_number) or job

        if lookup.found:
            self.store.record_event(
                job.id,
                "MEDICAL_ORDER_FOUND_IGUT",
                f"Pedido médico válido encontrado no Prontuário iGUT (aba {lookup.tab}, data {lookup.order_date}, {lookup.age_days}d <= {max_days}d).",
                lookup.to_dict(),
            )
            patch: dict[str, Any] = {"medical_order_resolved": lookup.to_dict()}
            if lookup.pdf_local_path:
                patch["medical_order_local_path"] = lookup.pdf_local_path
                medical_order_local_path = lookup.pdf_local_path
            job = self.store.update_job(job.id, metadata_patch=patch) or job
            return job, medical_order_local_path

        if lookup.expired_orders_found:
            self.store.record_event(
                job.id,
                "MEDICAL_ORDER_EXPIRED_IN_IGUT",
                f"Encontrados {len(lookup.expired_orders_found)} pedido(s) vencido(s) (> {max_days} dias) no iGUT — emitindo novo pedido.",
                {"expired_orders": lookup.expired_orders_found},
            )

        # 2. Não existe pedido válido <= 30 dias -> Emissão 100% automática logado como Dr. Marcondes
        auto_issue = bool(self.settings.auto_issue_medical_order and issuer_cfg.get("auto_issue", True))
        if not auto_issue:
            return job, medical_order_local_path

        issued: MedicalOrderLookupResult = await client.issue_medical_order_as_doctor(
            patient_name=job.patient_name,
            patient_cpf=job.patient_cpf,
            insurance_name=job.insurance_name,
            appointment_type=job.appointment_type,
            specialty=job.specialty,
            procedure_codes=job.procedure_codes or route.procedure_codes,
            procedures=(job.metadata or {}).get("procedures") or [],
            unit_name=str((job.metadata or {}).get("unit") or ""),
            cid=str((job.metadata or {}).get("cid") or ""),
            appointment_id=job.igut_appointment_id,
        )

        if issued.found:
            self.store.record_event(
                job.id,
                "MEDICAL_ORDER_AUTO_ISSUED",
                f"Pedido médico emitido automaticamente no iGUT via {issued.doctor_name} ({issued.title}).",
                issued.to_dict(),
            )
            patch = {"medical_order_resolved": issued.to_dict()}
            if issued.pdf_local_path:
                patch["medical_order_local_path"] = issued.pdf_local_path
                medical_order_local_path = issued.pdf_local_path
            job = self.store.update_job(job.id, metadata_patch=patch) or job
            return job, medical_order_local_path

        # Falha na emissão ou sessão do médico expirada -> registra aviso no Dashboard
        alert_cat = "IGUT_SESSION_EXPIRED" if issued.session_expired else "MEDICAL_ORDER_ERROR"
        self.store.record_event(
            job.id,
            "MEDICAL_ORDER_ISSUE_FAILED",
            issued.error or "Falha ao emitir pedido médico automaticamente no iGUT.",
            issued.to_dict(),
        )
        self.store.create_alert(
            job.tenant_slug,
            category=alert_cat,
            severity="CRITICAL",
            title=(
                "Sessão do médico no iGUT expirada (Dr. Marcondes)"
                if issued.session_expired
                else f"Falha ao emitir pedido médico automático — {job.patient_name}"
            ),
            message=issued.error or "Não foi possível gerar o pedido médico no iGUT.",
            recommended_action=(
                "Renovar a sessão do login marcondes.junior no iGUT e reprocessar a fila."
                if issued.session_expired
                else "Emitir ou anexar o pedido médico manualmente no prontuário do paciente e clicar em 'Tentar novamente'."
            ),
            job_id=job.id,
            portal_key=route.portal_key,
            patient_name=job.patient_name,
            insurance_name=job.insurance_name,
            screenshot_path=issued.screenshot_path,
        )
        return job, medical_order_local_path

    def _record_audit_dashboard_alert(
        self,
        job: GuideJob,
        route: PortalRoute,
        audit: Any,
    ) -> None:
        codes = {i.code for i in (audit.issues or [])}
        if "FAKE_CARD_NUMBER" in codes or "MISSING_CARD_NUMBER" in codes:
            category = "FAKE_OR_MISSING_CARD"
            title = f"Carteirinha ausente/inválida — {job.patient_name} ({job.insurance_name})"
            action = (
                "Paciente pulado na fila do convênio sem travar os demais. "
                "Solicitar a carteirinha real, corrigir no iGUT e clicar em 'Tentar novamente'."
            )
            severity = "WARNING"
        elif codes.intersection({"MISSING_MEDICAL_ORDER", "EXPIRED_MEDICAL_ORDER", "INVALID_MEDICAL_ORDER"}):
            category = "MEDICAL_ORDER_ERROR"
            title = f"Pendência de pedido médico — {job.patient_name} ({job.insurance_name})"
            action = "Conferir pedido médico no prontuário do iGUT (validade ≤ 30 dias) ou emitir manualmente."
            severity = "WARNING"
        else:
            category = "ANTI_GLOSA_BLOCK"
            title = f"Bloqueio Anti-Glosa — {job.patient_name} ({job.insurance_name})"
            action = "Revisar a documentação pendente indicada abaixo e acionar 'Tentar novamente'."
            severity = "WARNING"

        self.store.create_alert(
            job.tenant_slug,
            category=category,
            severity=severity,
            title=title,
            message=audit.alert_message or "; ".join(i.message for i in (audit.issues or [])),
            recommended_action=action,
            job_id=job.id,
            portal_key=route.portal_key,
            patient_name=job.patient_name,
            insurance_name=job.insurance_name,
            metadata={"issue_codes": sorted(codes), "card_number_found": job.card_number},
        )

    async def process_queue(
        self,
        *,
        portal_key: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Processa a fila de guias pendentes por convênio.

        - Carteirinha ausente/fake: pula o paciente, cria aviso no Dashboard e continua a fila.
        - Portal fora do ar: pausa apenas aquele convênio e continua os demais convênios.
        """
        discovered = self.store.list_jobs(
            tenant_slug=self.settings.tenant_slug,
            status=GuideJobStatus.DISCOVERED,
            limit=limit,
        )
        ready = self.store.list_jobs(
            tenant_slug=self.settings.tenant_slug,
            status=GuideJobStatus.READY_FOR_PORTAL,
            limit=limit,
        )
        queue = discovered + ready
        if portal_key:
            queue = [j for j in queue if j.portal_key == portal_key]

        results: list[dict[str, Any]] = []
        skipped_fake_card = 0
        deferred_portal = 0
        processed = 0

        for job in queue[:limit]:
            # Se o portal daquele job abriu breaker durante este lote, adia sem travar outros convênios
            if job.portal_key and self.store.is_portal_open(job.tenant_slug, job.portal_key):
                res = await self.process_job(job.id)
                deferred_portal += 1
                results.append({"job_id": job.id, "portal_key": job.portal_key, "status": res["job"]["status"]})
                continue

            res = await self.process_job(job.id)
            processed += 1
            new_status = res["job"]["status"]
            if new_status == GuideJobStatus.BLOCKED_MISSING_DOCS.value:
                skipped_fake_card += 1
            elif new_status == GuideJobStatus.PORTAL_UNSTABLE_DEFERRED.value:
                deferred_portal += 1
            results.append({"job_id": job.id, "portal_key": job.portal_key, "status": new_status})

        return {
            "total_in_queue": len(queue[:limit]),
            "processed": processed,
            "skipped_blocked_docs": skipped_fake_card,
            "deferred_portal_unstable": deferred_portal,
            "results": results,
        }
