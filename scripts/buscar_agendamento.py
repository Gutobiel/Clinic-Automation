r"""Localiza um paciente e o agendamento no iGUT pela API oficial.

Uso:
    .venv\Scripts\python.exe scripts\buscar_agendamento.py --nome "IZAC"
    .venv\Scripts\python.exe scripts\buscar_agendamento.py --cpf 129.494.091-05
    .venv\Scripts\python.exe scripts\buscar_agendamento.py --nome "IZAC" --data 2026-12-07
    .venv\Scripts\python.exe scripts\buscar_agendamento.py --nome "IZAC" --criar-job

Com --criar-job, cria o GuideJob (idempotente) a partir do agendamento do iGUT.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENV_FILE = ROOT / "tenants" / "nova-gesta" / ".env"
load_dotenv(ENV_FILE, override=True)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from core.config.settings import AppSettings  # noqa: E402
from core.connectors.igut_api import IgutApiConnector  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nome", default="")
    parser.add_argument("--cpf", default="")
    parser.add_argument("--paciente-id", default="")
    parser.add_argument("--data", default="", help="Filtra por AAAA-MM-DD.")
    parser.add_argument("--criar-job", action="store_true")
    parser.add_argument("--json", action="store_true", help="Imprime JSON cru.")
    args = parser.parse_args()

    if not (args.nome or args.cpf or args.paciente_id):
        print("Informe --nome, --cpf ou --paciente-id.")
        return 1

    settings = AppSettings.load("nova-gesta")
    api = IgutApiConnector(settings)
    if not api.is_configured():
        print("[ERRO] API do iGUT nao configurada (IGUT_API_USER/PASS no .env).")
        return 1

    patient_id = args.paciente_id
    if not patient_id:
        term = args.nome or args.cpf
        patients = await api.find_patients(term)
        if not patients:
            print(f"Nenhum paciente encontrado para '{term}'.")
            return 1
        cpf_digits = "".join(c for c in args.cpf if c.isdigit())
        chosen = None
        for p in patients:
            p_cpf = "".join(c for c in str(p.get("cpf") or "") if c.isdigit())
            if cpf_digits and p_cpf == cpf_digits:
                chosen = p
                break
        if not chosen:
            chosen = patients[0]
        patient_id = str(chosen.get("id") or "")
        if len(patients) > 1 and not args.json:
            print(f"[aviso] {len(patients)} pacientes encontrados; usando o primeiro:")
            for p in patients[:5]:
                print(f"   id={p.get('id')} | {p.get('nome')} | CPF {p.get('cpf')}")

    appointments = await api.list_appointments_by_patient(patient_id=patient_id)
    if args.data:
        appointments = [a for a in appointments if a.get("date") == args.data]

    if args.json:
        print(json.dumps(appointments, ensure_ascii=False, indent=2))
        return 0

    if not appointments:
        print("Nenhum agendamento encontrado.")
        return 1

    for a in appointments:
        print("=" * 72)
        print(f"AGENDAMENTO #{a['appointment_id']}  {a['date']} {a['time']}")
        print("=" * 72)
        print(f"Paciente     : {a['patient']['name']}")
        print(f"CPF          : {a['patient']['cpf']}")
        print(f"Nascimento   : {a['patient']['birth_date']}")
        print(f"Telefone     : {a['patient']['phone']}")
        print(f"Email        : {a['patient']['email']}")
        print(f"Carteirinha  : {a['card_number'] or '(vazia no iGUT)'}")
        print(f"Convenio     : {a['insurance']['name']} (id {a['insurance']['id']})")
        print(f"Profissional : {a['professional']['name']}")
        print(f"CRM / CBO    : {a['professional']['crm']} / {a['professional']['cbo']}")
        print(f"Especialidade: {a['professional']['specialty']}")
        print(f"Tipo         : {a['appointment_type']}")
        print(f"Unidade      : {a['unit']['name']}")
        print(f"Status       : {a['status']} / {a['confirmed_status']}")

    if args.criar_job:
        from core.orchestrator.runner import GuideOrchestrator

        orch = GuideOrchestrator(settings)
        result = await orch.scan_patient_appointments(patient_id=patient_id, date=args.data or None)
        print("\n" + "=" * 72)
        print(f"Jobs criados: {result.get('created')} | ja existiam: {result.get('already_existing')}")
        for j in result.get("jobs") or []:
            print(f"  job {j['id']} | portal {j['portal_key']} | {j['patient_name']} | {j['appointment_date']} {j['appointment_time']}")
            print(f"       TUSS {j['procedure_codes']} | CRM {j['doctor_crm']} | CBO {j['doctor_cbo']} | carteirinha {j['card_number']}")
        if result.get("error"):
            print("  erro:", result["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
