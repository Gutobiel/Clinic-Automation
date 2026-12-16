"""Mostra o estado atual de um GuideJob."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / "tenants" / "nova-gesta" / ".env", override=True)

from core.config.settings import AppSettings  # noqa: E402
from core.orchestrator.runner import GuideOrchestrator  # noqa: E402


def main() -> int:
    settings = AppSettings.load("nova-gesta")
    orch = GuideOrchestrator(settings)
    job_id = sys.argv[1] if len(sys.argv) > 1 else ""
    if job_id:
        job = orch.store.get_job(job_id)
        if not job:
            print("Job não encontrado:", job_id)
            return 1
        print(json.dumps(job.model_dump(), ensure_ascii=False, indent=2, default=str))
        return 0
    for job in orch.store.list_jobs(tenant_slug=settings.tenant_slug):
        print(job.id, "|", job.status, "|", job.patient_name, "|", job.appointment_date, job.appointment_time,
              "| guia:", job.guide_number or "-", "|", job.insurance_name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
