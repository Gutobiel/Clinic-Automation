"""Watcher controlado por CPF para demonstração ao vivo de emissão automática de guias.

Fluxo de uso na demonstração:
1. Execute `4_AGUARDAR_AGENDAMENTO_CPF_AO_VIVO.bat`.
2. Informe o CPF da paciente de teste que será agendada pelo CRM/IA.
3. O script registra o baseline dos agendamentos já existentes dessa paciente no iGUT
   (para NUNCA disparar em consultas antigas) e fica monitorando o iGUT em tempo real.
4. No exato momento em que o novo agendamento for gravado no iGUT, o watcher detecta
   o evento e dispara automaticamente todo o fluxo completo:
   - Portal do convênio (GDF Saúde / Saúde Caixa / demais convênios) ao vivo na tela
   - Download do PDF autorizado (com captura no GDF Saúde quando aplicável)
   - Upload automático na pasta da paciente no Google Drive
   - Fechamento automático no iGUT (PDF em Arquivos e Imagens + Códigos e Guias + Status Autorizado)
   - Resumo completo no terminal (mantendo o terminal aberto ao final).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config.settings import AppSettings, load_tenant_pack
from core.connectors.google_drive import GoogleDriveConnector
from core.connectors.igut_api import IgutApiConnector
from core.domain.medical_order_policy import MedicalOrderPolicy
from core.orchestrator.runner import GuideOrchestrator
from scripts.demo_interativa_convenio import (
    _build_saude_caixa_goal,
    _format_br,
    _norm,
)


def normalize_cpf_digits(raw_cpf: str) -> str:
    """Extrai apenas os 11 dígitos de um CPF."""
    return re.sub(r"\D+", "", str(raw_cpf or ""))


def format_cpf(digits: str) -> str:
    """Formata 11 dígitos como XXX.XXX.XXX-XX."""
    d = normalize_cpf_digits(digits)
    if len(d) != 11:
        return d
    return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"


def detect_new_appointments(
    baseline_ids: set[str],
    current_appointments: list[dict[str, Any]],
    *,
    policy: MedicalOrderPolicy | None = None,
) -> list[dict[str, Any]]:
    """Retorna novos agendamentos válidos criados após o baseline.

    Ignora agendamentos já presentes no baseline e slots de TRIAGEM.
    Quando há mais de um novo agendamento simultâneo, prioriza consultas que não
    exigem pedido médico e o maior `appointment_id` (mais recente).
    """
    candidates: list[dict[str, Any]] = []
    for appt in current_appointments:
        aid = str(appt.get("appointment_id") or "").strip()
        if not aid or aid in baseline_ids:
            continue
        appt_type_norm = _norm(appt.get("appointment_type"))
        if "TRIAGEM" in appt_type_norm:
            continue
        candidates.append(appt)

    def _sort_key(a: dict[str, Any]) -> tuple[int, int]:
        requires_order = 0
        if policy is not None:
            prof = a.get("professional") or {}
            dec = policy.evaluate(
                specialty=str(prof.get("specialty") or ""),
                appointment_type=str(a.get("appointment_type") or "Consulta"),
                procedure_codes=a.get("explicit_tuss_codes") or [],
            )
            requires_order = 1 if dec.required else 0
        aid_raw = str(a.get("appointment_id") or "")
        aid_num = int(aid_raw) if aid_raw.isdigit() else 0
        return (requires_order, -aid_num)

    candidates.sort(key=_sort_key)
    return candidates


async def fetch_patient_appointments_by_cpf(
    api: IgutApiConnector,
    cpf_digits: str,
) -> list[dict[str, Any]]:
    """Consulta agendamentos ativos do paciente no iGUT tentando CPF sem e com pontuação."""
    appts = await api.list_appointments_by_patient(cpf=cpf_digits, include_cancelled=False)
    if not appts:
        formatted = format_cpf(cpf_digits)
        if formatted != cpf_digits:
            appts = await api.list_appointments_by_patient(cpf=formatted, include_cancelled=False)
    return appts


async def _lookup_card_in_drive(
    settings: AppSettings,
    *,
    patient_cpf: str,
    patient_name: str,
) -> str:
    """Tenta complementar o número da carteirinha na ficha da paciente no Google Drive."""
    try:
        drive = GoogleDriveConnector(settings)
        if not drive.is_configured():
            return ""
        cpf_digits = normalize_cpf_digits(patient_cpf)
        q = (
            f"'{settings.google_drive_root_folder_id}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        folders = await drive._list_files(q)
        for f in folders:
            fname = str(f.get("name") or "")
            fname_norm = _norm(fname)
            if (cpf_digits and cpf_digits in normalize_cpf_digits(fname)) or (
                _norm(patient_name) and _norm(patient_name) in fname_norm
            ):
                dossier = await drive.read_patient_dossier(f["id"])
                conv_d = dossier.get("convenio_atual") or {}
                card = str(
                    conv_d.get("numero_carteirinha")
                    or conv_d.get("numeroCarteirinha")
                    or ""
                ).strip()
                if card:
                    return card
    except Exception as exc:
        print(f"  [Aviso] Falha ao checar carteirinha no Drive: {exc}")
    return ""


async def _run_guide_emission_for_appointment(
    chosen: dict[str, Any],
    *,
    settings: AppSettings,
    card_override: str = "",
    validade: str = "Indeterminada",
    slow_mo: int = 260,
    max_steps: int = 65,
    skip_igut_close: bool = False,
) -> int:
    """Dispara o fluxo completo de emissão (Portal + Drive + iGUT) para o agendamento detectado."""
    pac = chosen.get("patient") or {}
    prof = chosen.get("professional") or {}
    ins = chosen.get("insurance") or {}
    patient_name = str(pac.get("name") or "")
    patient_cpf = str(pac.get("cpf") or "")
    card_number = card_override.strip() or str(chosen.get("card_number") or "").strip()

    if not card_number:
        drive_card = await _lookup_card_in_drive(
            settings,
            patient_cpf=patient_cpf,
            patient_name=patient_name,
        )
        if drive_card:
            card_number = drive_card
            print(f"  [Google Drive] Carteirinha recuperada automaticamente: {card_number}")

    is_gdf = "GDF" in _norm(ins.get("name")) or "INAS" in _norm(ins.get("name"))
    motor_label = (
        "MaidaGdfConnector (GDF Saúde)"
        if is_gdf
        else f"OpenAI ({settings.openai_model})"
    )

    print("\n" + "=" * 82)
    print("  DISPARO AUTOMÁTICO — INICIANDO EMISSÃO DE GUIA AO VIVO")
    print("=" * 82)
    print(f"  Paciente      : {patient_name} (CPF: {patient_cpf or '-'})")
    if not card_number:
        card_number = str(chosen.get("agenda_card_number") or "").strip()  # digitada no agendamento
    print(f"  Convênio      : {ins.get('name')} | Carteirinha: {card_number or '(fallback por nome)'}")
    print(
        f"  Consulta iGUT : #{chosen.get('appointment_id')} — "
        f"{_format_br(chosen.get('date') or '')} {(chosen.get('time') or '')[:5]}"
    )
    print(f"  Profissional  : {prof.get('name')} ({prof.get('specialty') or '-'})")
    print(f"  Tipo          : {chosen.get('appointment_type') or 'Consulta'}")
    print(f"  Motor         : {motor_label}")
    print("=" * 82 + "\n")

    settings.automation_mode = "ASSISTED"
    orch = GuideOrchestrator(settings)
    scan_res = await orch._create_jobs_from_appointments([chosen])
    # Só a guia do próprio atendimento: a triagem e a coleta de uma consulta são guias à parte.
    jobs_created = [j for j in scan_res.get("jobs") or [] if j["igut_appointment_id"] == str(chosen.get("appointment_id"))]
    if jobs_created:
        job_id = jobs_created[0]["id"]
    else:
        existing_jobs = orch.store.list_jobs(tenant_slug=settings.tenant_slug, limit=200)
        matched = [
            j
            for j in existing_jobs
            if str(j.igut_appointment_id) == str(chosen.get("appointment_id"))
        ]
        if not matched:
            print("[ERRO] Não foi possível localizar ou criar o GuideJob para este agendamento.")
            return 1
        job_id = matched[0].id

    job = orch.store.get_job(job_id)
    assert job is not None
    if card_number and job.card_number != card_number:
        orch.store.update_job(job.id, card_number=card_number)
        job = orch.store.get_job(job.id)
        assert job is not None

    if is_gdf:
        gdf_user = (
            os.getenv("PORTAL_GDF_SAUDE_USER", "").strip()
            or os.getenv("GDF_SAUDE_USER", "").strip()
            or os.getenv("MAIDA_GDF_USERNAME", "").strip()
        )
        gdf_pass = (
            os.getenv("PORTAL_GDF_SAUDE_PASS", "").strip()
            or os.getenv("GDF_SAUDE_PASS", "").strip()
            or os.getenv("MAIDA_GDF_PASSWORD", "").strip()
        )
        start_url = "https://gdf.maida.health/sso/login"
        portal_creds = {"username": gdf_user, "password": gdf_pass}
        custom_goal = None
    else:
        amhp_user = os.getenv("PORTAL_AMHP_USER", "")
        amhp_pass = os.getenv("PORTAL_AMHP_PASS", "")
        start_url = os.getenv("PORTAL_AMHP_URL", "https://portal.amhp.com.br/")
        portal_creds = {"username": amhp_user, "password": amhp_pass}
        custom_goal = _build_saude_caixa_goal(
            patient_name=job.patient_name,
            doctor_name=job.doctor_name or str(prof.get("name") or ""),
            doctor_crm=job.doctor_crm or str(prof.get("crm") or ""),
            doctor_cbo=job.doctor_cbo or "225250",
            specialty=job.specialty or str(prof.get("specialty") or ""),
            date_br=_format_br(job.appointment_date or str(chosen.get("date") or "")),
            time_hhmm=(job.appointment_time or str(chosen.get("time") or "09:00"))[:5],
            tuss_codes=job.procedure_codes or ["10101012"],
            guide_type="Consulta",
        )

    video_dir = str(Path(settings.downloads_dir) / "assistido")
    Path(video_dir).mkdir(parents=True, exist_ok=True)

    dossier_override = {
        "convenio": {
            "validade": validade or "Indeterminada",
            "numero_carteirinha": card_number or job.card_number,
            "nome": job.insurance_name,
        }
    }

    result = await orch.process_job(
        job.id,
        dossier_override=dossier_override,
        target_url_override=start_url,
        portal_credentials_override=portal_creds,
        custom_goal=custom_goal,
        headless_override=False,
        slow_mo_override=slow_mo,
        record_video_dir=video_dir,
        max_steps_override=max_steps,
        skip_igut_close=skip_igut_close,
    )

    job_out = result["job"]
    meta_out = job_out.get("metadata") or {}
    igut_close = meta_out.get("igut_close") or {}
    execution = result.get("execution") or {}

    print("\n" + "=" * 82)
    print("  PROCESSO FINALIZADO — RESUMO COMPLETO (PORTAL + GOOGLE DRIVE + iGUT)")
    print("=" * 82)
    print("Status job :", job_out["status"])
    print("Auditoria  :", result["audit"]["status"])
    if result.get("circuit_breaker"):
        cb = result["circuit_breaker"]
        print("Circuit Brk:", f"ABERTO até {cb.get('cooldown_until')} ({cb.get('reason')})")
    print("Portal     :", execution.get("final_status"))
    print("Nº guia    :", execution.get("guide_number"))
    print("Senha      :", execution.get("auth_password"))
    print("Validade   :", execution.get("validity_date"))
    print("Motivo     :", execution.get("denial_reason") or job_out.get("denial_reason"))
    print("PDF local  :", execution.get("pdf_local_path"))
    print("Drive ID   :", job_out.get("drive_pdf_file_id") or "(não enviado)")
    if meta_out.get("drive_pdf_link"):
        print("Drive link :", meta_out.get("drive_pdf_link"))
    if igut_close:
        print(
            "iGUT Web   :",
            f"sucesso={igut_close.get('success')} | codigos_guia={igut_close.get('codigos_guia_filled')} "
            f"| pdf_anexado={igut_close.get('pdf_uploaded')} | status_autorizado={igut_close.get('status_changed')}",
        )
        if igut_close.get("errors"):
            print("iGUT avisos:", "; ".join(str(e) for e in igut_close.get("errors") or []))
    print("Screenshot :", execution.get("screenshot_path"))
    print("Passos     :", len(execution.get("steps_executed") or []))
    if execution.get("video_path"):
        print("Vídeo      :", execution.get("video_path"))
    print("=" * 82)
    print("  [AVISO] Execução encerrada. O terminal permanecerá aberto para conferência.")
    print("=" * 82)
    return 0


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Aguarda novo agendamento no iGUT para um CPF específico e dispara a emissão automática da guia."
    )
    parser.add_argument("--cpf", default="", help="CPF da paciente de teste (com ou sem pontuação)")
    parser.add_argument("--intervalo", type=float, default=5.0, help="Intervalo de checagem no iGUT em segundos (padrão: 5s)")
    parser.add_argument("--carteirinha", default="", help="Carteirinha opcional (caso queira sobrescrever)")
    parser.add_argument("--validade", default="Indeterminada", help="Validade da carteirinha para auditoria")
    parser.add_argument("--slow-mo", type=int, default=260, help="Slow motion do navegador em ms")
    parser.add_argument("--max-steps", type=int, default=65, help="Máximo de passos da IA OpenAI")
    parser.add_argument("--sem-fechar-igut", action="store_true", help="Não fecha a guia no iGUT após autorização")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    settings = AppSettings.load("nova-gesta")
    settings.ai_provider = "openai"
    settings.playwright_headless = False
    settings.browser_slow_mo_ms = args.slow_mo

    pack = load_tenant_pack("nova-gesta")
    policy = MedicalOrderPolicy.from_tenant_config(pack.config)
    api = IgutApiConnector(settings)
    if not api.is_configured():
        print("[ERRO] API do iGUT não configurada em tenants/nova-gesta/.env")
        return 1

    print("\n" + "=" * 82)
    print("  AEGIS CLINIC AUTOMATION — MONITORAMENTO EM TEMPO REAL POR CPF (DEMO CONTROLADA)")
    print("=" * 82)

    raw_cpf = args.cpf.strip()
    while True:
        if not raw_cpf:
            raw_cpf = input("\nInforme o CPF da paciente de teste que será agendada: ").strip()
        cpf_digits = normalize_cpf_digits(raw_cpf)
        if len(cpf_digits) == 11:
            break
        print(f"  [!] CPF inválido ('{raw_cpf}'). Digite os 11 dígitos do CPF.")
        raw_cpf = ""

    cpf_fmt = format_cpf(cpf_digits)
    poll_sec = max(2.0, float(args.intervalo))

    print(f"\n[1/2] Capturando baseline atual no iGUT para CPF {cpf_fmt}...")
    initial_appts: list[dict[str, Any]] = []
    for attempt in range(1, 6):
        try:
            initial_appts = await fetch_patient_appointments_by_cpf(api, cpf_digits)
            break
        except Exception as exc:
            if attempt >= 5:
                print(f"  [ERRO] API do iGUT indisponível após {attempt} tentativas: {exc}")
                return 1
            print(f"  [Aviso] API do iGUT oscilou (tentativa {attempt}/5): {exc} — tentando novamente em 3s...")
            await asyncio.sleep(3.0)
    baseline_ids = {str(a.get("appointment_id") or "").strip() for a in initial_appts if a.get("appointment_id")}

    patient_label = ""
    if initial_appts:
        patient_label = str((initial_appts[0].get("patient") or {}).get("name") or "").strip()
        print(f"  Paciente localizada : {patient_label}")
        print(f"  Baseline registrado : {len(baseline_ids)} agendamento(s) anterior(es) serão ignorados.")
    else:
        print("  Nenhum agendamento anterior encontrado para este CPF (aguardando o 1º agendamento).")

    print("\n" + "-" * 82)
    print(f"[2/2] ESCUTANDO NOVOS AGENDAMENTOS NO iGUT PARA CPF {cpf_fmt}")
    print(f"      Verificação automática a cada {poll_sec:.0f}s.")
    print("      -> Pode iniciar o atendimento e agendar a consulta pelo CRM agora!")
    print("      -> Assim que a consulta cair no iGUT, a emissão da guia inicia sozinha.")
    print("      -> Pressione Ctrl+C a qualquer momento para cancelar.")
    print("-" * 82 + "\n")

    checks = 0
    detected: dict[str, Any] | None = None
    try:
        while detected is None:
            await asyncio.sleep(poll_sec)
            checks += 1
            now_str = datetime.now().strftime("%H:%M:%S")
            try:
                current_appts = await fetch_patient_appointments_by_cpf(api, cpf_digits)
            except Exception as exc:
                print(f"[{now_str}] Aviso ao consultar iGUT (tentativa {checks}): {exc}")
                continue

            new_appts = detect_new_appointments(baseline_ids, current_appts, policy=policy)
            if new_appts:
                detected = new_appts[0]
                pac = detected.get("patient") or {}
                ins = detected.get("insurance") or {}
                prof = detected.get("professional") or {}
                print("\a", end="", flush=True)
                print("\n" + "*" * 82)
                print(f"[{now_str}] NOVO AGENDAMENTO DETECTADO NO iGUT! (#{detected.get('appointment_id')})")
                print(f"  Paciente     : {pac.get('name')} (CPF: {pac.get('cpf') or cpf_fmt})")
                print(f"  Convênio     : {ins.get('name') or '-'}")
                print(f"  Data / Hora  : {_format_br(detected.get('date') or '')} {(detected.get('time') or '')[:5]}")
                print(f"  Profissional : {prof.get('name') or '-'} ({prof.get('specialty') or '-'})")
                print(f"  Tipo         : {detected.get('appointment_type') or 'Consulta'}")
                print("*" * 82)
                break

            print(
                f"[{now_str}] Checagem #{checks:03d} — aguardando novo agendamento no iGUT para {cpf_fmt}...",
                flush=True,
            )
    except KeyboardInterrupt:
        print("\n[Cancelado] Monitoramento interrompido pelo usuário.")
        return 0

    assert detected is not None
    return await _run_guide_emission_for_appointment(
        detected,
        settings=settings,
        card_override=args.carteirinha,
        validade=args.validade,
        slow_mo=args.slow_mo,
        max_steps=args.max_steps,
        skip_igut_close=bool(args.sem_fechar_igut),
    )


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
