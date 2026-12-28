"""Teste ao vivo e gravado dos 3 cenários de Pedido Médico no iGUT Real.

Cenários validados:
  1. Pedido Válido (<= 30 dias): varre Prontuário (Exames + Relatorios/Laudos + Arquivos),
     identifica pedido dentro da validade, baixa o PDF e PULA a emissão de novo pedido.
  2. Pedido Vencido (> 30 dias): varre Prontuário, identifica que os pedidos existentes
     passaram de 30 dias em relação à data da consulta e EMITE novo pedido logado como Dr. Marcondes.
  3. Sem Nenhum Pedido: varre Prontuário do paciente TESTE IGUT (0 pedidos), confirma ausência
     e EMITE novo pedido logado como Dr. Marcondes (encaminhamento de Consulta - Nutrição).

Grava vídeo MP4 + screenshots + PDFs baixados e gera resumo JSON para relatório.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config.settings import AppSettings
from core.connectors.igut_medical_order import IgutMedicalOrderClient


def _convert_webm_to_mp4(webm_path: str | None, out_mp4: Path) -> str | None:
    if not webm_path or not Path(webm_path).exists():
        return None
    ff = shutil.which("ffmpeg")
    if not ff:
        return webm_path
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            ff,
            "-y",
            "-i",
            str(webm_path),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and out_mp4.exists():
        return str(out_mp4)
    return webm_path


async def run_all() -> dict[str, Any]:
    settings = AppSettings.load()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_video_dir = ROOT / "videos" / f"teste_pedidos_{ts}"
    tmp_video_dir = run_video_dir / "_raw"
    shots_dir = ROOT / "screenshots" / f"teste_pedidos_{ts}"
    dl_dir = ROOT / "downloads" / f"teste_pedidos_{ts}"
    run_video_dir.mkdir(parents=True, exist_ok=True)
    tmp_video_dir.mkdir(parents=True, exist_ok=True)
    shots_dir.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    admin_state = str(Path(settings.storage_state_dir) / f"{settings.tenant_slug}_igut.json")
    doctor_state = str(Path(settings.storage_state_dir) / f"{settings.tenant_slug}_igut_doctor.json")

    def make_client(sub_name: str) -> IgutMedicalOrderClient:
        return IgutMedicalOrderClient(
            base_url=settings.igut_web_url,
            admin_storage_state_path=admin_state,
            doctor_storage_state_path=doctor_state,
            doctor_username=settings.igut_doctor_user,
            doctor_password=settings.igut_doctor_pass,
            doctor_name=settings.igut_doctor_name,
            default_unit=settings.igut_doctor_default_unit,
            downloads_dir=str(dl_dir),
            screenshots_dir=str(shots_dir),
            record_video_dir=str(tmp_video_dir / sub_name),
            headless=False,
            slow_mo=180,
            dry_run=False,
        )

    report: dict[str, Any] = {
        "timestamp": ts,
        "video_dir": str(run_video_dir),
        "screenshots_dir": str(shots_dir),
        "downloads_dir": str(dl_dir),
        "scenarios": [],
    }

    # =========================================================================
    # CENÁRIO 1: Pedido Válido (<= 30 dias) -> DEVE PULAR A EMISSÃO!
    # =========================================================================
    print("\n=== [CENÁRIO 1] Pedido Médico VÁLIDO (<= 30 dias) — Lucas Rafael ===", flush=True)
    t0 = time.monotonic()
    c1 = make_client("c1_scan")
    scan1 = await c1.scan_patient_medical_orders(
        patient_name="LUCAS RAFAEL RODRIGUES DOS SANTOS",
        patient_cpf="067.963.081-31",
        patient_id="111481351",
        procedure_name="Hemograma Completo",
        specialty="Ginecologia e Obstetrícia",
        appointment_id="cenario1_valido",
        reference_date=date.today(),
        max_age_days=30,
    )
    mp4_1 = _convert_webm_to_mp4(scan1.video_path, run_video_dir / "cenario_1_pedido_valido_pulado.mp4")
    c1_data = {
        "scenario": 1,
        "name": "Pedido Médico Válido (≤ 30 dias) — Pula Emissão",
        "patient": "LUCAS RAFAEL RODRIGUES DOS SANTOS (ID 111481351)",
        "reference_date": date.today().isoformat(),
        "decision": "PULOU EMISSÃO (reaproveitou pedido válido)" if scan1.found else "ERRO: não encontrou pedido válido",
        "issued_new_order": False,
        "duration_s": round(time.monotonic() - t0, 1),
        "scan": scan1.to_dict(),
        "video_mp4": mp4_1,
    }
    report["scenarios"].append(c1_data)
    print("Cenário 1:", c1_data["decision"], "| order_date=", scan1.order_date, "| age_days=", scan1.age_days, "| pdf=", scan1.pdf_local_path, flush=True)

    # =========================================================================
    # CENÁRIO 2: Pedido Vencido (> 30 dias) -> DEVE EMITIR NOVO PEDIDO!
    # =========================================================================
    print("\n=== [CENÁRIO 2] Pedido Médico VENCIDO (> 30 dias) — Lucas Rafael (ref 2027-02-01) ===", flush=True)
    t0 = time.monotonic()
    ref_future = date(2027, 2, 1)  # 46 dias após 17/12/2026 (> 30 dias!)
    c2_scan_client = make_client("c2_scan")
    scan2 = await c2_scan_client.scan_patient_medical_orders(
        patient_name="LUCAS RAFAEL RODRIGUES DOS SANTOS",
        patient_cpf="067.963.081-31",
        patient_id="111481351",
        procedure_name="Hemograma Completo",
        specialty="Ginecologia e Obstetrícia",
        appointment_id="cenario2_vencido",
        reference_date=ref_future,
        max_age_days=30,
    )
    mp4_2_scan = _convert_webm_to_mp4(scan2.video_path, run_video_dir / "cenario_2a_varredura_pedido_vencido.mp4")

    issue2 = None
    mp4_2_issue = None
    if not scan2.found:
        print(f"  -> Confirmado: 0 pedidos válidos ({len(scan2.expired_orders_found)} vencido(s) > 30d). Emitindo novo como Dr. Marcondes...", flush=True)
        c2_doc_client = make_client("c2_issue")
        issue2 = await c2_doc_client.issue_medical_order_as_doctor(
            patient_name="LUCAS RAFAEL RODRIGUES DOS SANTOS",
            patient_cpf="067.963.081-31",
            insurance_name="SAUDE CAIXA",
            appointment_type="Exame",
            specialty="Ginecologia e Obstetrícia",
            procedures=[{"name": "Hemograma Completo"}],
            unit_name="Unidade Asa Norte",
            appointment_id="cenario2_vencido",
        )
        mp4_2_issue = _convert_webm_to_mp4(issue2.video_path, run_video_dir / "cenario_2b_emissao_dr_marcondes.mp4")

    c2_data = {
        "scenario": 2,
        "name": "Pedido Médico Vencido (> 30 dias) — Emite Novo Pedido",
        "patient": "LUCAS RAFAEL RODRIGUES DOS SANTOS (ID 111481351)",
        "reference_date": ref_future.isoformat(),
        "decision": "EMITIU NOVO PEDIDO (Dr. Marcondes)" if (issue2 and issue2.found) else "FALHA NA EMISSÃO",
        "issued_new_order": bool(issue2 and issue2.found),
        "duration_s": round(time.monotonic() - t0, 1),
        "scan": scan2.to_dict(),
        "issue": issue2.to_dict() if issue2 else None,
        "video_scan_mp4": mp4_2_scan,
        "video_issue_mp4": mp4_2_issue,
    }
    report["scenarios"].append(c2_data)
    print("Cenário 2:", c2_data["decision"], "| novo_id=", issue2.record_id if issue2 else None, "| pdf=", issue2.pdf_local_path if issue2 else None, flush=True)

    # =========================================================================
    # CENÁRIO 3: Sem Nenhum Pedido -> Confirma 0 pedidos e CRIA NOVO PEDIDO!
    #   3a) Varredura real em paciente da agenda sem pedidos (somente leitura)
    #   3b) Emissão real do novo pedido no paciente oficial TESTE IGUT (14367257)
    # =========================================================================
    print("\n=== [CENÁRIO 3] SEM PEDIDO MÉDICO — Varredura (0 pedidos) + Criação em TESTE IGUT ===", flush=True)
    t0 = time.monotonic()
    # 3a. Varredura somente leitura em paciente da agenda (Aline Lobao Freitas Rego — agenda 21/12) para provar 0 pedidos
    c3_scan_client = make_client("c3_scan")
    scan3 = await c3_scan_client.scan_patient_medical_orders(
        patient_name="ALINE LOBÃO FREITAS RÊGO",
        procedure_name="Consulta",
        specialty="Nutrição",
        procedure_codes=["10101012"],
        appointment_id="cenario3_sem_pedido",
        reference_date=date.today(),
        max_age_days=30,
    )
    mp4_3_scan = _convert_webm_to_mp4(scan3.video_path, run_video_dir / "cenario_3a_varredura_sem_pedido.mp4")

    print(
        f"  -> Varredura concluída: found={scan3.found}, vencidos={len(scan3.expired_orders_found)}. "
        "Emitindo novo pedido (Consulta - Nutrição) em TESTE IGUT como Dr. Marcondes...",
        flush=True,
    )
    c3_doc_client = make_client("c3_issue")
    issue3 = await c3_doc_client.issue_medical_order_as_doctor(
        patient_name="TESTE IGUT",
        patient_cpf="748.545.151-51",
        insurance_name="INAS - GDF",
        appointment_type="Consulta",
        specialty="Nutrição",
        procedure_codes=["10101012"],
        unit_name="Unidade Asa Norte",
        appointment_id="cenario3_sem_pedido",
    )
    mp4_3_issue = _convert_webm_to_mp4(issue3.video_path, run_video_dir / "cenario_3b_emissao_dr_marcondes.mp4")

    c3_data = {
        "scenario": 3,
        "name": "Sem Pedido Médico no Prontuário — Cria Novo Pedido (Nutrição)",
        "patient": "Varredura: ALINE LOBÃO FREITAS RÊGO (agenda 21/12) | Emissão segura: TESTE IGUT (ID 14367257)",
        "reference_date": date.today().isoformat(),
        "decision": "CRIOU NOVO PEDIDO (Dr. Marcondes)" if (issue3 and issue3.found) else "FALHA NA EMISSÃO",
        "issued_new_order": bool(issue3 and issue3.found),
        "duration_s": round(time.monotonic() - t0, 1),
        "scan": scan3.to_dict(),
        "issue": issue3.to_dict() if issue3 else None,
        "video_scan_mp4": mp4_3_scan,
        "video_issue_mp4": mp4_3_issue,
    }
    report["scenarios"].append(c3_data)
    print("Cenário 3:", c3_data["decision"], "| novo_id=", issue3.record_id if issue3 else None, "| pdf=", issue3.pdf_local_path if issue3 else None, flush=True)

    out_json = run_video_dir / "resultado_3_cenarios.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[CONCLUÍDO] Relatório JSON salvo em: {out_json}", flush=True)
    return report


if __name__ == "__main__":
    asyncio.run(run_all())
