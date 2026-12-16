"""Cancela a guia de teste 94484940 no Saude Caixa (Benner WES), emite uma guia NOVA do zero
para o agendamento do IZAC (07/12/2026 09:00), baixa o PDF oficial, grava video MP4 completo
e atualiza o GuideJob no banco local.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / "tenants" / "nova-gesta" / ".env", override=True)

from core.config.settings import AppSettings
from core.connectors.benner_wes import BennerWesConnector
from core.database.store import JobStore
from core.domain.models import GuideJobStatus

JOB_ID = "bbaccb2f-4892-47d9-b3d2-49782679aea8"
OLD_AUTH = "94484940"


def _convert_webm_to_mp4(webm_path: Path, mp4_path: Path) -> Path | None:
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]
        ff = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ff = shutil.which("ffmpeg")
    if not ff or not webm_path.exists():
        return None
    proc = subprocess.run(
        [
            ff, "-y", "-i", str(webm_path),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-crf", "22",
            str(mp4_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return mp4_path if proc.returncode == 0 and mp4_path.exists() else None


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    settings = AppSettings.load("nova-gesta")
    store = JobStore(settings.db_path)
    job = store.get_job(JOB_ID)
    if not job:
        print(f"[ERRO] Job {JOB_ID} nao encontrado.")
        return 1

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_vid_dir = ROOT / "videos" / f"_tmp_saude_caixa_{stamp}"
    raw_vid_dir.mkdir(parents=True, exist_ok=True)

    connector = BennerWesConnector(
        headless=False,
        slow_mo=180,
        downloads_dir=settings.downloads_dir,
        screenshots_dir=settings.screenshots_dir,
        dry_run=False,
        record_video_dir=str(raw_vid_dir),
    )

    benner_video_path: Path | None = None
    cancel_res: dict = {}
    emit_res: dict = {}

    try:
        await connector.start()
        if connector._benner and connector._benner.video:
            benner_video_path = Path(await connector._benner.video.path())

        print(f"\n[1/2] Cancelando guia anterior {OLD_AUTH} no Saude Caixa...", flush=True)
        cancel_res = await connector.cancel_guide(OLD_AUTH)
        print("CANCEL_RESULT=" + json.dumps(cancel_res, ensure_ascii=False), flush=True)

        print(
            f"\n[2/2] Emitindo NOVA guia do zero para {job.patient_name} "
            f"(consulta {job.appointment_date} {job.appointment_time}, TUSS {job.procedure_codes})...",
            flush=True,
        )
        emit_res = await connector.authorize_consultation(
            card_number=job.card_number,
            patient_name=job.patient_name,
            cbo=job.doctor_cbo or "225124",
            procedure_codes=job.procedure_codes or ["10101012"],
            appointment_date=job.appointment_date,
            appointment_time=job.appointment_time or "09:00",
            appointment_type="Consulta",
            reuse_existing=False,
        )
        print("EMIT_RESULT=" + json.dumps(emit_res, ensure_ascii=False), flush=True)
    finally:
        await connector.stop()

    # Converte o maior arquivo .webm gravado (a aba do Benner WES) para MP4
    final_mp4: Path | None = None
    webm_candidates = sorted(raw_vid_dir.glob("*.webm"), key=lambda p: p.stat().st_size if p.exists() else 0, reverse=True)
    chosen_webm = benner_video_path if (benner_video_path and benner_video_path.exists() and benner_video_path.stat().st_size > 0) else (webm_candidates[0] if webm_candidates else None)
    if chosen_webm and chosen_webm.exists():
        dest_webm = ROOT / "videos" / f"emissao_saude_caixa_izac_{stamp}.webm"
        shutil.copy2(chosen_webm, dest_webm)
        mp4_target = ROOT / "videos" / f"emissao_saude_caixa_izac_{stamp}.mp4"
        final_mp4 = _convert_webm_to_mp4(dest_webm, mp4_target)
        print(f"VIDEO_WEBM={dest_webm}", flush=True)
        print(f"VIDEO_MP4={final_mp4}", flush=True)

    # Atualiza o GuideJob no SQLite com a nova guia emitida
    if emit_res.get("status") == "AUTHORIZED":
        new_auth = emit_res.get("authorization") or emit_res.get("guide_number") or ""
        store.update_job(
            job.id,
            status=GuideJobStatus.AUTHORIZED,
            guide_number=new_auth,
            auth_password=emit_res.get("auth_password") or "",
            validity_date=emit_res.get("validity_date") or "",
            denial_reason=None,
            metadata_patch={
                "cancelled_previous_authorization": OLD_AUTH,
                "cancel_result": cancel_res,
                "pdf_local_path": emit_res.get("pdf_path") or "",
                "video_mp4_path": str(final_mp4) if final_mp4 else "",
                "benner_steps": emit_res.get("steps") or [],
            },
        )
        store.record_event(
            job.id,
            "GUIDE_AUTHORIZED_BENNER",
            f"Guia antiga {OLD_AUTH} cancelada e NOVA guia {new_auth} autorizada via BennerWesConnector (senha {emit_res.get('auth_password')}, validade {emit_res.get('validity_date')}).",
            {"authorization": new_auth, "pdf_path": emit_res.get("pdf_path"), "video_mp4": str(final_mp4 or "")},
        )
        print("JOB_UPDATED=OK", flush=True)
        return 0

    print("JOB_NOT_AUTHORIZED", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
