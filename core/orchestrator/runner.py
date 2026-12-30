from __future__ import annotations

import logging
import os
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.agent.browser_ai_agent import BrowserAiAgent
from core.auditor.anti_glosa import AntiGlosaAuditor
from core.config.settings import AppSettings, TenantPack, load_tenant_pack
from core.connectors.benner_wes import DEFAULT_AMHP_URL, BennerWesConnector
from core.connectors.google_drive import GoogleDriveConnector
from core.connectors.igut_api import IgutApiConnector
from core.connectors.igut_order_pdf import order_of_other_patient
from core.connectors.igut_web import IgutWebScraper, _build_doc_name
from core.connectors.maida_gdf import MaidaGdfConnector, SpSadtRequest
from core.connectors.notifier import ClinicNotifier
from core.database.store import JobStore
from core.domain.medical_order_catalog import MedicalOrderCatalog, OrderPlan
from core.domain.models import AntiGlosaResult, GuideJob, GuideJobStatus, PortalExecutionResult, PortalRoute
from core.orchestrator.router import PortalRouter

logger = logging.getLogger(__name__)
MAX_OPEN_JOBS = 2000  # cada consulta pode ter até quatro guias; as mais antigas também têm de ser conferidas


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.upper().strip().split())


def missing_cbo(doctor: str) -> str:
    """Um aviso só por profissional: a mensagem é igual em todos os atendimentos dele, e o painel junta as iguais."""
    return f"Falta o CBO (código da especialidade) de {doctor} no cadastro. Informe uma vez: vale para todos os atendimentos deste profissional."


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
    ) -> None:
        self.settings = settings
        self.pack = tenant_pack or load_tenant_pack(settings.tenant_slug)
        self.store = store or JobStore(settings.db_path)
        self.router = PortalRouter(self.pack)
        self.order_catalog = MedicalOrderCatalog(self.pack.medical_orders) if self.pack.medical_orders else None
        self.igut = igut or IgutApiConnector(settings)
        self.drive = drive or GoogleDriveConnector(settings)
        self.notifier = notifier or ClinicNotifier(settings)
        self.auditor = auditor or AntiGlosaAuditor()
        self.browser_agent = browser_agent or BrowserAiAgent(settings)

    DEFAULT_CBO = "225250"

    def _enrich_doctor(self, doctor_name: str, agenda_specialty: str = "") -> tuple[str, str, str]:
        """Retorna (crm, cbo, specialty). A especialidade é a do profissional do agendamento; o CBO, o do cadastro dele
        (doctors.json) ou o da especialidade (cbo_por_especialidade). Sem nenhum dos dois, vazio: nunca o de outra especialidade."""
        target = _norm(doctor_name)
        for doc in self.pack.doctors:
            if target and (target in _norm(doc.get("name")) or _norm(doc.get("name")) in target):
                crm = str(doc.get("crm") or "")
                specialty = str(doc.get("specialty") or "")
                return crm, str(doc.get("cbo") or "") or self._cbo_of(agenda_specialty or specialty), specialty
        return ("", self._cbo_of(agenda_specialty), "")

    def _cbo_of(self, specialty: str) -> str:
        words, rules = _norm(specialty), (self.pack.medical_orders or {}).get("cbo_por_especialidade") or {}
        return next((str(cbo) for key, cbo in rules.items() if not key.startswith("_") and key in words), "")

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

    def _guides(self, appointments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Uma entrada por guia a pedir: a do atendimento e, logo depois, as separadas dele.

        Numa consulta, a triagem, a coleta e o exame têm guia própria (é assim nas guias que a
        equipe já autorizou). Na separada, o número do atendimento ganha o nome da guia
        ("123-triagem"), que é também o nome do pedido no Drive.
        """
        orders: dict[str, list[OrderPlan]] = {}
        for plan in self.order_catalog.plan_agenda(appointments) if self.order_catalog else []:
            orders.setdefault(plan.appointment["appointment_id"], []).append(plan)

        guides: list[dict[str, Any]] = []
        for appt in appointments:
            plans = orders.get(appt["appointment_id"], [])
            separate = [p for p in plans if p.guia]
            if not separate or self._route(appt) is None:
                guides.append(appt)
                continue
            taken = self.router.separate_codes | {code for p in separate for code in p.codigos}
            main = {**appt, "explicit_tuss_codes": [c for c in appt.get("explicit_tuss_codes") or [] if c not in taken]}
            if len(separate) == len(plans) and self._route(main).requires_medical_order_attachment:
                # "Consulta + coleta": o pedido é da coleta; a guia do atendimento é a da consulta.
                consults = {p.get("tuss_code") for p in appt.get("procedures") or [] if "CONSULT" in _norm(p.get("name"))}
                main["explicit_tuss_codes"] = [c for c in main["explicit_tuss_codes"] if c in self.router.consult_codes | consults]
                main["appointment_type"] = "Consulta"
            guides.append(main)
            guides += [
                {
                    **appt, "appointment_id": p.chave, "appointment_type": self.order_catalog.guide_type(p),
                    "explicit_tuss_codes": p.codigos, "procedures": [], "has_multiple_procedures": False,
                    "guia": p.guia, "igut_parent_id": appt["appointment_id"],
                }
                for p in separate
            ]
        return guides

    def _route(self, appt: dict[str, Any]) -> PortalRoute | None:
        return self.router.resolve(
            insurance_name=appt["insurance"]["name"],
            specialty=appt["professional"]["specialty"],
            appointment_type=appt["appointment_type"],
            explicit_tuss_codes=appt.get("explicit_tuss_codes") or None,
        )

    async def _create_jobs_from_appointments(
        self, appointments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        created_jobs: list[GuideJob] = []
        skipped_particular = 0
        skipped_unmapped = 0
        already_existing = 0

        for appt in self._guides(appointments):
            insurance_name = appt["insurance"]["name"]
            specialty = appt["professional"]["specialty"]
            appt_type = appt["appointment_type"]

            # Laboratório e o que a clínica não autoriza: sem esta trava, o código padrão seria o de consulta.
            why = self.order_catalog.no_guide(appt) if self.order_catalog else ""
            if why:
                logger.info("Atendimento %s sem guia: %s", appt["appointment_id"], why)
                skipped_unmapped += 1
                continue

            route = self._route(appt)
            if route is None:
                if "PARTICULAR" in _norm(insurance_name) or not insurance_name:
                    skipped_particular += 1
                else:
                    skipped_unmapped += 1
                continue

            crm, cbo, doc_spec = self._enrich_doctor(appt["professional"]["name"], specialty)
            # Completa com o que veio da API do iGUT quando o cadastro local não tiver
            crm = crm or str(appt["professional"].get("crm") or "")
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
                        "agenda_card_number": str(appt.get("agenda_card_number") or ""),
                        "agenda_card_validity": str(appt.get("agenda_card_validity") or ""),
                        **({"guia": appt["guia"], "igut_parent_id": appt["igut_parent_id"]} if appt.get("guia") else {}),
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
                    # A equipe pode informar o código do exame na agenda depois que o job já existe.
                    waiting = saved.status in (GuideJobStatus.DISCOVERED, GuideJobStatus.BLOCKED_MISSING_DOCS)
                    card = {k: str(appt.get(k) or "") for k in ("agenda_card_number", "agenda_card_validity")}
                    if waiting and card["agenda_card_number"] and any((saved.metadata or {}).get(k) != v for k, v in card.items()):
                        wrong = saved.card_number and not appt.get("card_number")  # o do cadastro estava incompleto e foi trocado
                        self.store.update_job(saved.id, metadata_patch=card, **({"card_number": ""} if wrong else {}))
                    # Parada antes de ir ao portal (códigos demais para uma guia, por exemplo) também recebe os códigos novos.
                    meta = saved.metadata or {}
                    never_sent = saved.status == GuideJobStatus.AWAITING_HUMAN_2FA and not (
                        saved.guide_number or meta.get("portal_sent_at") or meta.get("existing_authorization")
                    )
                    if route.requires_medical_order_attachment and (waiting or never_sent) and batch_codes not in ([], saved.procedure_codes):
                        self.store.update_job(saved.id, procedure_codes=batch_codes)
                        self.store.record_event(
                            saved.id,
                            "PROCEDURE_CODES_UPDATED",
                            "Código do exame atualizado a partir da agenda do iGUT.",
                            {"procedure_codes": batch_codes},
                        )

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

        candidate_jobs = self.store.list_jobs(tenant_slug=payload.get("tenant_slug") or self.settings.tenant_slug, limit=MAX_OPEN_JOBS)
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
        guide_check: Any = None,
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

        use_benner = route.portal_key == "saude_caixa" and route.motor == "BennerWesWorker"
        gdf = route.portal_key == "gdf_saude" and route.motor == "MaidaGdfWorker" and (
            not target_url_override or "maida.health" in target_url_override or "portal.amhp.com.br" in target_url_override
        )
        # Guia já autorizada à mão (scripts/vincular_guia_ao_job.py) ou em análise: estes conectores só acompanham e baixam o PDF.
        guide_exists = (use_benner or gdf) and bool((job.metadata or {}).get("existing_authorization") or job.guide_number)
        # Guia que já existe (nos dois convênios) ou já enviada (o histórico do GDF diz): nada mais é pedido, e documento não segura a resposta.
        following = guide_exists or (gdf and bool((job.metadata or {}).get("portal_sent_at")))
        if job.status == GuideJobStatus.PORTAL_RUNNING and not gdf and not guide_exists and not target_url_override:
            stopped = (
                f"A última tentativa parou no meio do portal {route.display_name}, e não dá para saber se a guia foi pedida. "
                "Confira no portal. Se não foi, mande processar de novo."
            )
            job = self.store.update_job(job.id, status=GuideJobStatus.AWAITING_HUMAN_2FA, denial_reason=stopped) or job
            self.store.record_event(job.id, "PORTAL_INTERRUPTED", stopped)
            return {"job": job.model_dump(), "audit": None, "execution": None}

        # 1. Coleta de Dossiê no Google Drive
        self.store.update_job(job.id, status=GuideJobStatus.DOCS_COLLECTING, portal_key=route.portal_key)
        if route.requires_medical_order_attachment and job.procedure_codes != route.procedure_codes:
            job = self.store.update_job(job.id, procedure_codes=route.procedure_codes) or job
        dossier: dict[str, Any] = dict(dossier_override or {})
        medical_order_files: list[dict[str, Any]] = []
        medical_order_local_path: str | None = (job.metadata or {}).get("medical_order_local_path")

        if self.drive.is_configured():
            try:
                folder_id = job.drive_patient_folder_id
                if not folder_id:
                    folder_id = await self._own_folder(job)
                    if folder_id:
                        job = self.store.update_job(job.id, drive_patient_folder_id=folder_id) or job
                if folder_id:
                    if not dossier:
                        dossier = await self.drive.read_patient_dossier(folder_id)
                    elif route.requires_medical_order_attachment:
                        # Quem chamou só informou a carteirinha: o CPF da pasta e os alertas do pedido estão na ficha.
                        ficha = await self.drive.read_patient_dossier(folder_id)
                        dossier = {**{k: ficha[k] for k in ("paciente", "documentos") if k in ficha}, **dossier}
                    medical_order_files = await self.drive.list_subfolder_files(folder_id, "03_Pedidos_Medicos")
                    self.store.record_event(
                        job.id,
                        "DRIVE_DOSSIER_LOADED",
                        f"Dossiê carregado do Google Drive (pasta {folder_id}).",
                        {"medical_orders_found": len(medical_order_files)},
                    )
            except Exception as drive_exc:
                logger.warning("Falha transitória ao consultar Google Drive para job %s (seguindo com dossiê disponível): %s", job.id, drive_exc)

        # 2. Auditoria Anti-Glosa
        self.store.update_job(job.id, status=GuideJobStatus.ANTI_GLOSA_AUDIT)
        audit = self.auditor.audit(
            job,
            route,
            dossier,
            medical_order_files=medical_order_files,
            guide_exists=guide_exists,
            order_days=self.order_catalog.order_days(job.insurance_name) if self.order_catalog else None,
        )
        if audit.extracted_card_number and not job.card_number:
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

        if not audit.approved and not following:
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.BLOCKED_MISSING_DOCS,
                denial_reason="Não pedi a guia. " + " ".join(i.message for i in audit.issues if i.severity == "BLOCKER"),
            ) or job
            await self.notifier.notify_anti_glosa_block(job, audit)
            return {"job": job.model_dump(), "audit": audit.model_dump(), "execution": None}

        # 3. Modo SHADOW para após auditoria (não acessa portal)
        job = self.store.update_job(
            job.id,
            status=GuideJobStatus.READY_FOR_PORTAL,
            procedure_codes=job.procedure_codes or route.procedure_codes or audit.procedure_codes,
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
            and not following
            and audit.medical_order_file_id
            and self.drive.is_configured()
        ):
            dest = Path(self.settings.downloads_dir) / f"pedido_{job.id}.pdf"
            await self.drive.download_file(audit.medical_order_file_id, dest)
            medical_order_local_path = str(dest)
        # O pedido pode ter caído na pasta errada: o PDF anexado tem de ser desta paciente.
        wrong_order = ""
        if route.requires_medical_order_attachment and not following and medical_order_local_path and Path(medical_order_local_path).is_file():
            wrong_order = order_of_other_patient(Path(medical_order_local_path), job.patient_name, job.patient_cpf)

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

        # Os conectores do GDF e do Saúde Caixa pedem consulta e guia com pedido, sem IA: o caminho é sempre o mesmo.
        use_maida = gdf and (route.guide_type == "Consulta" or route.requires_medical_order_attachment or following)
        credentials = portal_credentials_override or self._portal_credentials(route.portal_key)
        cannot_send = ""
        order: SpSadtRequest | None = None
        benner_order: dict[str, Any] | None = None
        if route.requires_medical_order_attachment and not guide_exists and not following:
            if wrong_order:
                cannot_send = wrong_order
            elif len(job.procedure_codes) > route.max_items_per_guide:
                cannot_send = (
                    f"São {len(job.procedure_codes)} códigos, e {route.display_name} aceita até "
                    f"{route.max_items_per_guide} por guia. Divida os códigos em dois atendimentos."
                )
            elif use_maida:
                order, cannot_send = self._gdf_order(job, audit, medical_order_local_path)
            elif use_benner:
                # Saúde Caixa com pedido: o mesmo conector da consulta, com eventos, anexo (SOLICITAÇÃO MÉDICA) e validação.
                for ok, missing in (
                    (medical_order_local_path and Path(medical_order_local_path).is_file(), "O PDF do pedido médico não chegou a este computador."),
                    (audit.medical_order_cids, "Não sei o CID do pedido médico."),
                    (audit.medical_order_date, "Não sei a data do pedido médico."),
                    (job.procedure_codes, "Falta o código do exame."),
                    (self._attendance_with_order(route.portal_key, job.procedure_codes),
                     f"Não sei qual tipo de atendimento o Saúde Caixa usa para {', '.join(job.procedure_codes)} (portals.json)."),
                ):
                    if not ok:
                        cannot_send = missing
                        break
                else:
                    benner_order = {"pdf": str(medical_order_local_path), "cid": audit.medical_order_cids[0], "date": str(audit.medical_order_date)}
            if audit.medical_order_doctor:
                job = self.store.update_job(job.id, metadata_patch={"medical_order_doctor": audit.medical_order_doctor}) or job

        exec_result: PortalExecutionResult
        if cannot_send:
            exec_result = PortalExecutionResult(
                final_status="AWAITING_HUMAN_2FA", denial_reason=f"{cannot_send} Nada foi enviado ao convênio."
            )
        elif use_benner:
            exec_result = await self._execute_benner_wes(
                job=job,
                route=route,
                order=benner_order,
                guide_check=guide_check,
                target_url_override=target_url_override,
                portal_credentials_override=portal_credentials_override,
                headless_override=headless_override,
                slow_mo_override=slow_mo_override,
                record_video_dir=record_video_dir,
            )
        elif use_maida:
            exec_result = await self._execute_maida_gdf(
                job=job,
                route=route,
                order=order,
                guide_check=guide_check,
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
                portal_credentials=credentials,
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

        # 5. Atualiza status e dispara ações pós-portal (Drive + iGUT + Notifier)
        breaker_payload: dict[str, Any] | None = None
        if exec_result.final_status == "AUTHORIZED":
            self.store.close_portal_breaker(job.tenant_slug, route.portal_key)
            drive_pdf_id: str | None = None
            drive_pdf_link: str | None = None
            pending: list[str] = []  # o que ainda falta com a guia já autorizada
            if getattr(guide_check, "pdf_no_igut", False):  # guia que a equipe já tinha guardado nos arquivos da paciente
                job = self.store.update_job(job.id, metadata_patch={"igut_close": {"pdf_uploaded": True}}) or job

            # 5a. Sobe o PDF para o Google Drive do paciente (cria a pasta se não existir)
            if exec_result.pdf_local_path and self.drive.is_configured():
                try:
                    folder_id = job.drive_patient_folder_id
                    if not folder_id:
                        folder_id = await self._own_folder(job) or await self.drive.create_patient_folder(
                            cpf=job.patient_cpf, name=job.patient_name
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
            if self.drive.is_configured() and not drive_pdf_id:
                pending.append(
                    f"O PDF da guia não foi para o Drive. Ele está em {exec_result.pdf_local_path}."
                    if exec_result.pdf_local_path else "A guia está autorizada, mas o PDF dela não foi baixado."
                )
                self.store.record_event(job.id, "DRIVE_UPLOAD_MISSING", pending[-1])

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
                    "pendencias": pending + [str(e) for e in igut_close.get("errors") or []],
                },
            ) or job
            await self.notifier.notify_guide_authorized(job, exec_result)

        elif exec_result.final_status == "IN_ANALYSIS":
            self.store.close_portal_breaker(job.tenant_slug, route.portal_key)
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.IN_ANALYSIS,
                guide_number=exec_result.guide_number,
                metadata_patch={"screenshot_path": exec_result.screenshot_path},
            ) or job
            if exec_result.igut_print and not skip_igut_close:
                job = await self.igut_attach_print(job, exec_result)
            await self.notifier.notify_guide_in_analysis(job, exec_result)

        elif exec_result.final_status == "DENIED":
            self.store.close_portal_breaker(job.tenant_slug, route.portal_key)
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.DENIED,
                guide_number=exec_result.guide_number,
                denial_reason=exec_result.denial_reason,
                metadata_patch={"screenshot_path": exec_result.screenshot_path},
            ) or job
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
            if exec_result.igut_print and exec_result.guide_number:  # autorizada em parte: a guia existe, e ninguém pede outra
                job = self.store.update_job(job.id, guide_number=exec_result.guide_number) or job
                if not skip_igut_close:
                    job = await self.igut_attach_print(job, exec_result)
            await self.notifier.notify_needs_human_2fa(job, exec_result)

        elif exec_result.final_status == "CREDENTIAL_LOCKED":
            job = self.store.update_job(
                job.id,
                status=GuideJobStatus.CREDENTIAL_LOCKED,
                denial_reason=exec_result.denial_reason,
            ) or job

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

        return {
            "job": job.model_dump(),
            "audit": audit.model_dump(),
            "execution": exec_result.model_dump(),
            "circuit_breaker": breaker_payload,
        }

    async def _own_folder(self, job: GuideJob) -> str | None:
        """Pasta desta paciente no Drive. A que não tem CPF só serve com o mesmo telefone e o mesmo nome."""
        found, unsure = await self.drive.find_own_folder(cpf=job.patient_cpf, phone=job.patient_phone, name=job.patient_name)
        if found:
            return str(found["id"])
        phone = "".join(c for c in job.patient_phone if c.isdigit())[-8:]
        for folder in unsure:
            shown = "".join(c for c in folder["name"] if c.isdigit())
            if len(phone) == 8 and phone in shown and _norm(job.patient_name) in _norm(folder["name"].replace("_", " ")):
                return str(folder["id"])
            self.store.record_event(job.id, "DRIVE_FOLDER_UNCONFIRMED", "Há uma pasta parecida no Drive, mas sem CPF para confirmar. Não usei.")
        return None

    def _gdf_order(self, job: GuideJob, audit: AntiGlosaResult, pdf: str | None) -> tuple[SpSadtRequest | None, str]:
        """O que vai na guia do GDF, ou o que falta para pedir. Solicitante é quem assinou; executante é o da agenda."""
        requester = audit.medical_order_doctor or ""
        requester_crm = self._enrich_doctor(requester)[0] if requester else ""
        for ok, missing in (
            (pdf and Path(pdf).is_file(), "O PDF do pedido médico não chegou a este computador."),
            (requester_crm, "Não sei o nome e o CRM de quem assinou o pedido."),
            (job.doctor_name and job.doctor_crm, "Falta o CRM do profissional do atendimento."),
            (audit.medical_order_cids, "Não sei o CID do pedido médico."),
            (audit.medical_order_date, "Não sei a data do pedido médico."),
            (audit.procedure_codes, "Falta o código do exame."),
        ):
            if not ok:
                return None, missing
        # Quantidade de cada código, a de "Códigos e Guia" no iGUT. Fora do que vai nesta guia, não conta.
        quantities = {str(c): int(n) for c, n in ((job.metadata or {}).get("quantidades") or {}).items() if str(n).isdigit() and int(n) > 0}
        return SpSadtRequest(
            card_number=job.card_number, patient_cpf=job.patient_cpf, patient_name=job.patient_name,
            requester_name=requester, requester_crm=requester_crm, executor_name=job.doctor_name, executor_crm=job.doctor_crm,
            specialty=job.specialty, codes=tuple(job.procedure_codes), cid=audit.medical_order_cids[0],
            order_pdf=Path(str(pdf)), order_date=str(audit.medical_order_date),
            quantities=tuple((c, quantities[c]) for c in job.procedure_codes if c in quantities),
            **self._package_fields(job),
        ), ""

    def _attendance_with_order(self, portal_key: str, codes: list[str]) -> str:
        """Tipo de atendimento da guia com pedido, pelo começo dos códigos (portals.json). Códigos de tipos diferentes: nenhum."""
        table = {k: v for k, v in (self.pack.portals.get(portal_key, {}).get("tipo_atendimento_com_pedido") or {}).items() if not k.startswith("_")}
        together = self.pack.portals.get(portal_key, {}).get("tipo_atendimento_codigos_juntos") or []
        for group in together:  # guia que a equipe faz com códigos de tipos diferentes: vale o tipo visto nela
            if set(group["com"]) <= {str(c) for c in codes} <= {*group["com"], *group["e"]}:
                return str(group["tipo"])
        found = set()
        for code in codes:
            match = max((k for k in table if str(code).startswith(k)), key=len, default="")
            if not match:
                return ""
            found.add(table[match])
        return found.pop() if len(found) == 1 else ""

    @staticmethod
    def _benner_package(job: GuideJob) -> dict[str, Any]:
        """Terapia do mês no Saúde Caixa (ex.: psicologia): o mês, as sessões e o código da sessão vêm da lista do dia."""
        pack = (job.metadata or {}).get("pacote_mensal") or {}
        if not pack.get("mes"):
            return {}
        return {"package_month": str(pack["mes"]), "sessions": int(pack.get("sessoes") or 0), "session_code": str(pack.get("codigo_da_sessao") or "")}

    @staticmethod
    def _package_fields(job: GuideJob) -> dict[str, Any]:
        """Fisioterapia no GDF: uma guia por mês. O mês, as sessões e o código da sessão vêm da lista do dia."""
        pack = (job.metadata or {}).get("pacote_mensal") or {}
        if not pack.get("mes"):
            return {}
        return {"package_month": str(pack["mes"]), "sessions": int(pack.get("sessoes") or 0), "session_code": str(pack.get("codigo_da_sessao") or ""),
                "package_name": str(pack.get("nome") or "terapia").lower(), "consult_codes": tuple(pack.get("codigos_de_consulta") or ())}

    def _keep_number(self, job_id: str, number: str) -> None:
        """Guarda o número assim que a guia sai no portal. Se o programa parar em seguida, a próxima vez só acompanha essa guia."""
        self.store.update_job(job_id, guide_number=number)
        self.store.record_event(job_id, "GUIDE_NUMBER", f"Guia nº {number} criada no convênio.")

    async def _execute_benner_wes(
        self,
        *,
        job: GuideJob,
        route: PortalRoute,
        target_url_override: str | None = None,
        portal_credentials_override: dict[str, str] | None = None,
        headless_override: bool | None = None,
        slow_mo_override: int | None = None,
        record_video_dir: str | None = None,
        order: dict[str, Any] | None = None,
        guide_check: Any = None,
    ) -> PortalExecutionResult:
        """Executa o fluxo determinístico do Saúde Caixa/Benner WES.

        Substitui o agente LLM para este portal: os seletores e popups do Benner
        já foram mapeados e validados, então o caminho é reproduzido passo a
        passo, com menos variabilidade e sem custo de tokens.
        """
        if not job.doctor_cbo and not order and not job.guide_number and not route.requires_medical_order_attachment:
            return PortalExecutionResult(final_status="AWAITING_HUMAN_2FA", denial_reason=missing_cbo(job.doctor_name), ai_provider_used="benner-wes-deterministic")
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
        cid = str((order or {}).get("cid") or (job.metadata or {}).get("cid") or "")
        # Com pedido: o tipo de atendimento das guias de exame (portals.json) e a quantidade de cada código, a do iGUT.
        attendance = self._attendance_with_order(route.portal_key, list(codes))
        quantities = {str(c): int(n) for c, n in ((job.metadata or {}).get("quantidades") or {}).items() if str(n).isdigit() and int(n) > 0}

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

        connector.on_number = lambda number: self._keep_number(job.id, number)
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
                # O número que a equipe digitou no iGUT: a guia tem de ser desta paciente e deste exame, como no GDF.
                team = {
                    "patient_name": job.patient_name,
                    "codes": tuple(job.procedure_codes or route.procedure_codes) if route.requires_medical_order_attachment else (),
                } if (job.metadata or {}).get("guia_da_equipe") else {}
                result = await connector.fetch_guide(existing_auth, dest, **team)
                result.setdefault("steps", [])
                result["steps"] = list(result["steps"]) + [
                    f"Guia existente reaproveitada: {existing_auth}"
                ]
            else:
                result = await connector.authorize_consultation(
                    card_number=job.card_number,
                    patient_name=job.patient_name,
                    cbo=job.doctor_cbo or self.DEFAULT_CBO,  # com pedido, o solicitante é o médico que assina (ginecologista)
                    procedure_codes=list(codes),
                    appointment_date=job.appointment_date,
                    appointment_time=job.appointment_time or "09:00",
                    appointment_type=attendance if order else (job.appointment_type or "Consulta"),
                    cid=cid,
                    reuse_existing=False,
                    order_pdf=(order or {}).get("pdf"),
                    order_date=(order or {}).get("date", ""),
                    quantities=quantities if order else None,
                    guide_check=guide_check,
                    **self._benner_package(job),
                )

        if getattr(connector, "card_confirmed", ""):
            self.store.update_job(job.id, metadata_patch={"carteirinha_confirmada": connector.card_confirmed})
        status = str(result.get("status") or "FAILED").upper()
        is_unstable = bool(result.get("portal_unstable"))
        if is_unstable:
            final_status = "PORTAL_UNSTABLE"
        elif status == "AUTHORIZED":
            final_status = "AUTHORIZED"
        elif status == "DENIED":
            final_status = "DENIED"
        elif status in ("DRY_RUN", "NEEDS_PERSON"):
            final_status = "AWAITING_HUMAN_2FA"  # nada foi validado no portal: uma pessoa olha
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
            igut_print=str(result.get("igut_print") or ""),
        )

    async def _execute_maida_gdf(
        self,
        *,
        job: GuideJob,
        route: PortalRoute,
        target_url_override: str | None = None,
        portal_credentials_override: dict[str, str] | None = None,
        headless_override: bool | None = None,
        slow_mo_override: int | None = None,
        record_video_dir: str | None = None,
        order: SpSadtRequest | None = None,
        guide_check: Any = None,
    ) -> PortalExecutionResult:
        """Executa o fluxo determinístico do portal INAS — GDF Saúde (Maida Health).

        Pede uma guia só uma vez. Com número, só acompanha; se parou depois do envio, procura a guia no histórico.
        """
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

        meta = job.metadata or {}
        number = str(meta.get("existing_authorization") or job.guide_number or "").strip()
        sent_at = str(meta.get("portal_sent_at") or "")

        def sent() -> None:
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            self.store.update_job(job.id, metadata_patch={"portal_sent_at": now})
            self.store.record_event(job.id, "PORTAL_REQUEST_SENT", "Solicitação enviada ao GDF. Daqui em diante, só se acompanha.")

        connector.on_number = lambda number: self._keep_number(job.id, number)
        async with connector:
            if number or sent_at:
                result = await connector.fetch_guide(
                    number, card_number=job.card_number, patient_cpf=job.patient_cpf,
                    since=sent_at[:10] or (datetime.now() - timedelta(days=90)).date().isoformat(),
                    # Só os códigos que se sabe. O padrão de consulta não serve para conferir uma guia de triagem ou de exame.
                    codes=tuple(job.procedure_codes or route.procedure_codes) if route.requires_medical_order_attachment else (),
                )
            elif order:
                result = await connector.authorize_with_order(order, self.pack.portals["gdf_saude"]["sp_sadt"], sent=sent, guide_check=guide_check)
            else:
                result = await connector.authorize_consultation(
                    card_number=job.card_number,
                    patient_cpf=job.patient_cpf,
                    patient_name=job.patient_name,
                    doctor_name=job.doctor_name,
                    doctor_crm=job.doctor_crm,
                    cbo=job.doctor_cbo,
                    specialty=job.specialty or "Ginecologia e Obstetrícia",
                    procedure_codes=list(codes),
                    appointment_date=job.appointment_date,
                    appointment_type=job.appointment_type or "Consulta",
                    cid=cid,
                    sent=sent,
                    guide_check=guide_check,
                )

        if getattr(connector, "card_confirmed", ""):
            self.store.update_job(job.id, metadata_patch={"carteirinha_confirmada": connector.card_confirmed})
        if result.get("refused"):  # o portal recusou e nada foi criado: depois da correção, pode pedir (e procura repetida antes)
            self.store.update_job(job.id, metadata_patch={"portal_sent_at": ""})
            self.store.record_event(job.id, "PORTAL_REQUEST_REFUSED", str(result.get("denial_reason") or ""))
        status = str(result.get("status") or "FAILED").upper()
        is_unstable = bool(result.get("portal_unstable"))
        if is_unstable:
            final_status = "PORTAL_UNSTABLE"
        elif status == "AUTHORIZED":
            final_status = "AUTHORIZED"
        elif status == "DENIED":
            final_status = "DENIED"
        elif status in ("DRY_RUN", "NEEDS_PERSON"):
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
            igut_print=str(result.get("igut_print") or ""),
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

        # Data de autorização: a do resultado ou hoje. Nunca a validade, que é outra data.
        auth_date = exec_result.authorization_date or datetime.now().strftime("%d/%m/%Y")
        # Numa segunda tentativa, o PDF que já está no iGUT não vai de novo.
        pdf_there = bool((job.metadata.get("igut_close") or {}).get("pdf_uploaded"))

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
                    appointment_id=job.metadata.get("igut_parent_id") or job.igut_appointment_id,
                    separate_guide=job.metadata.get("guia") or ("segunda" if job.batch_index else ""),
                    guide_number=exec_result.guide_number or "",
                    auth_password=exec_result.auth_password or "",
                    validity_date=exec_result.validity_date or "",
                    authorization_date=auth_date,
                    procedure_codes=job.procedure_codes or [],
                    appointment_type=job.appointment_type or "Consulta",
                    pdf_local_path=None if pdf_there else exec_result.pdf_local_path,
                    doctor_name=job.doctor_name,
                    appointment_date_ddmm=appt_ddmm,
                    expected_patient_id=str(job.metadata.get("patient_id") or ""),
                    card_number=job.card_number or "",
                )
        except Exception as exc:
            logger.error("Erro no fechamento iGUT (appt %s): %s", job.igut_appointment_id, exc)
            close_result = {"success": False, "errors": [str(exc)]}
        if pdf_there:
            close_result["pdf_uploaded"] = True

        self.store.record_event(
            job.id,
            "IGUT_CLOSE_RESULT",
            f"Fechamento iGUT: codigos_guia={close_result.get('codigos_guia_filled')}, "
            f"pdf={close_result.get('pdf_uploaded')}, status={close_result.get('status_changed')}",
            close_result,
        )
        return close_result

    async def igut_attach_print(self, job: GuideJob, exec_result: PortalExecutionResult) -> GuideJob:
        """Guia em análise ou autorizada em parte: o print do convênio vai para os arquivos da paciente e, em análise, a agenda fica "Em Análise".

        Uma vez só por guia e situação: acompanhar de novo não enche o prontuário de prints. O que falhou é tentado na próxima vez.
        """
        kind, number = exec_result.igut_print, exec_result.guide_number or ""
        separate = str(job.metadata.get("guia") or ("segunda" if job.batch_index else ""))
        saved = dict(job.metadata.get("igut_print") or {})
        same = saved.get("tipo") == kind and saved.get("numero") == number
        print_there = same and bool(saved.get("print"))
        status_there = kind != "em_analise" or bool(separate) or (same and bool(saved.get("status")))
        pela_equipe = kind == "em_analise" and job.metadata.get("agenda_em_analise")  # a agenda já estava assim, com o print de quem pediu
        if (print_there and status_there) or pela_equipe or self.settings.automation_mode == "SHADOW":
            return job
        day = str(job.appointment_date or "")[:10]
        try:
            async with self._igut_scraper(dry_run=False) as scraper:
                done = await scraper.attach_print(
                    appointment_id=str(job.metadata.get("igut_parent_id") or job.igut_appointment_id), image_path=exec_result.screenshot_path or "",
                    guide_number=number, em_analise=kind == "em_analise", expected_patient_id=str(job.metadata.get("patient_id") or ""),
                    doctor_name=job.doctor_name, appointment_type=job.appointment_type or "Consulta", procedure_codes=job.procedure_codes or [],
                    appointment_date_ddmm=f"{day[8:10]}/{day[5:7]}" if len(day) == 10 else "", separate_guide=separate, print_there=print_there,
                )
        except Exception as exc:  # noqa: BLE001 - a guia já foi pedida: o iGUT fica para a próxima vez
            logger.warning("iGUT: o print da guia do atendimento %s não foi guardado: %s", job.igut_appointment_id, exc)
            done = {"errors": ["Não consegui guardar o print da guia no iGUT. O sistema tenta de novo na próxima vez."]}
        now = {"tipo": kind, "numero": number, "print": bool(done.get("print_uploaded")), "status": bool(done.get("status_changed")), "erros": done.get("errors") or []}
        self.store.record_event(job.id, "IGUT_PRINT", f"Print da guia no iGUT: {now['print']}; status Em Análise: {now['status']}", now)
        return self.store.update_job(job.id, metadata_patch={"igut_print": now}) or job

    async def process_jobs(self, job_ids: list[str], **options: Any) -> list[dict[str, Any]]:
        """Um atendimento depois do outro. Um erro inesperado vira pendência daquele atendimento, e os outros seguem."""
        done: list[dict[str, Any]] = []
        for job_id in job_ids:
            try:
                done.append((await self.process_job(job_id, **options))["job"])
            except Exception as exc:  # KeyboardInterrupt não entra aqui: fechar o programa para tudo
                logger.exception("Atendimento %s parou com erro", job_id)
                text = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                reason = f"O programa parou neste atendimento ({text}). Nada mais foi feito nele; os outros seguiram."
                job = self.store.update_job(job_id, status=GuideJobStatus.AWAITING_HUMAN_2FA, denial_reason=reason)
                self.store.record_event(job_id, "JOB_ERROR", reason)
                done.append(job.model_dump() if job else {"id": job_id, "status": GuideJobStatus.AWAITING_HUMAN_2FA, "denial_reason": reason})
        return done

    async def recheck_in_analysis_jobs(
        self,
        *,
        target_url_override: str | None = None,
        headless_override: bool | None = None,
    ) -> dict[str, Any]:
        pending = self.store.list_jobs(tenant_slug=self.settings.tenant_slug, status=GuideJobStatus.IN_ANALYSIS, limit=MAX_OPEN_JOBS)
        made = await self.process_jobs([job.id for job in pending], target_url_override=target_url_override, headless_override=headless_override)
        results = [{"job_id": job.id, "new_status": res["status"]} for job, res in zip(pending, made)]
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
            limit=MAX_OPEN_JOBS,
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
