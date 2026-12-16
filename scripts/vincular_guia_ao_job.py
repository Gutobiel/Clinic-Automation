r"""Vincula uma guia já autorizada a um GuideJob (sem criar nova guia).

Útil quando a guia foi emitida manualmente ou em execução anterior e falta
fechar o iGUT / registrar os dados no job.

Uso:
    .venv\Scripts\python.exe scripts\vincular_guia_ao_job.py --job-id <id> --auth 94484940
    .venv\Scripts\python.exe scripts\vincular_guia_ao_job.py --job-id <id> --auth 94484940 --senha 944849407 --validade 01/04/2027
"""
from __future__ import annotations

import argparse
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--auth", required=True, help="Número de autorização/guia.")
    parser.add_argument("--senha", default="", help="Senha da solicitação.")
    parser.add_argument("--validade", default="", help="Data de validade DD/MM/AAAA.")
    parser.add_argument("--pdf", default="", help="Caminho do PDF já baixado.")
    args = parser.parse_args()

    settings = AppSettings.load("nova-gesta")
    orch = GuideOrchestrator(settings)
    job = orch.store.get_job(args.job_id)
    if not job:
        raise SystemExit(f"Job {args.job_id} não encontrado.")

    metadata = dict(job.metadata or {})
    metadata["existing_authorization"] = args.auth
    if args.pdf:
        metadata["pdf_local_path"] = args.pdf

    updated = orch.store.update_job(
        args.job_id,
        guide_number=args.auth,
        auth_password=args.senha or job.auth_password,
        validity_date=args.validade or job.validity_date,
        metadata_patch=metadata,
    )
    print(json.dumps(updated.model_dump() if updated else {}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
