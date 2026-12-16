r"""Executa um paciente informado manualmente (sem depender de pasta no Drive).

Serve para pacientes que nao agendaram pela IA e ainda nao tem carteirinha no Drive.
A carteirinha/validade sao digitadas e o fluxo roda mesmo assim.

Uso interativo:
    .venv\Scripts\python.exe scripts\demo_paciente_manual.py

Uso direto:
    .venv\Scripts\python.exe scripts\demo_paciente_manual.py ^
        --nome "MARIA SILVA" --cpf 12345678900 ^
        --convenio "Saude Caixa" --carteirinha 01009633360501-80 ^
        --validade 03/11/2047 --especialidade "Nutricao" ^
        --tipo "Consulta" --tuss 50000000 --criar-pasta

Por padrao roda em modo SHADOW (para apos a auditoria, sem abrir o portal).
Use --executar para ir ao portal de verdade.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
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
from core.domain.models import GuideJob  # noqa: E402
from core.orchestrator.runner import GuideOrchestrator  # noqa: E402


def _ask(label: str, default: str = "") -> str:
    # Em execucao nao interativa (pipeline/CI) usa o default em vez de travar.
    if not sys.stdin.isatty():
        return default
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"{label}{suffix}: ").strip()
    except EOFError:
        val = ""
    return val or default


def _norm_key(text: str) -> str:
    import unicodedata

    nfd = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn").upper().strip()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nome", default="")
    parser.add_argument("--cpf", default="")
    parser.add_argument("--telefone", default="")
    parser.add_argument("--convenio", default="")
    parser.add_argument("--carteirinha", default="")
    parser.add_argument("--validade", default="")
    parser.add_argument("--especialidade", default="")
    parser.add_argument("--tipo", default="Consulta")
    parser.add_argument("--medico", default="")
    parser.add_argument("--crm", default="")
    parser.add_argument("--cbo", default="225250")
    parser.add_argument("--data", default=time.strftime("%Y-%m-%d"))
    parser.add_argument("--hora", default="09:00")
    parser.add_argument("--tuss", default="")
    parser.add_argument("--igut-id", default="")
    parser.add_argument("--pedido", default="", help="Caminho local do PDF do pedido medico (se exigido).")
    parser.add_argument("--criar-pasta", action="store_true", help="Cria pasta + ficha no Drive se nao existir.")
    parser.add_argument("--executar", action="store_true", help="Vai ao portal de verdade (senao para na auditoria).")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()

    settings = AppSettings.load("nova-gesta")
    orchestrator = GuideOrchestrator(settings)

    print("=" * 70)
    print("  PACIENTE MANUAL - sem depender de pasta no Drive")
    print("=" * 70)

    nome = args.nome or _ask("Nome do paciente")
    if not nome:
        print("Nome obrigatorio.")
        return 1
    cpf = args.cpf or _ask("CPF (so numeros)", "")
    telefone = args.telefone or _ask("Telefone", "")
    convenio = args.convenio or _ask("Convenio (ex: Saude Caixa)")
    carteirinha = args.carteirinha or _ask("Numero da carteirinha")
    validade = args.validade or _ask("Validade da carteirinha (DD/MM/AAAA)")
    especialidade = args.especialidade or _ask("Especialidade", "Consulta")
    tipo = args.tipo or _ask("Tipo de atendimento", "Consulta")
    tuss_raw = args.tuss or _ask("Codigos TUSS (separados por virgula)", "")
    tuss = [c.strip() for c in tuss_raw.replace(";", ",").split(",") if c.strip()]

    if not convenio or not carteirinha or not validade:
        print("Convenio, carteirinha e validade sao obrigatorios.")
        return 1

    route = orchestrator.router.resolve(
        insurance_name=convenio,
        specialty=especialidade,
        appointment_type=tipo,
        explicit_tuss_codes=tuss or None,
    )
    if route is None:
        print(f"\n[ERRO] Convenio '{convenio}' nao mapeado em portals.json.")
        print("Convenios conhecidos:")
        for pkey, cfg in orchestrator.router.pack.portals.items():
            names = [cfg.get("display_name", pkey)] + list((cfg.get("aliases") or [])[:3])
            print(f"  - {pkey}: {', '.join(str(n) for n in names if n)}")
        return 1

    print(f"\nPortal resolvido : {route.display_name} ({route.portal_key})")
    print(f"Pedido medico    : {'EXIGIDO' if route.requires_medical_order_attachment else 'nao exigido'}")
    if route.requires_medical_order_attachment and not args.pedido:
        print("\n[AVISO] Este fluxo exige pedido medico. Passe --pedido caminho\\pedido.pdf")
        print("        (ou a auditoria vai bloquear por falta de pedido).")

    # Cria/atualiza a pasta no Drive se pedido
    folder_id: str | None = None
    if args.criar_pasta and orchestrator.drive.is_configured():
        folder = await orchestrator.drive.find_patient_folder(cpf=cpf, phone=telefone, name=nome)
        if folder:
            folder_id = folder["id"]
            print(f"\nPasta do Drive existente: {folder_id}")
        else:
            folder_name = f"{_norm_key(nome).replace(' ', '_')} - {''.join(c for c in cpf if c.isdigit())}"
            folder_id = await orchestrator.drive.ensure_subfolder(
                settings.google_drive_root_folder_id, folder_name
            )
            print(f"\nPasta criada no Drive: {folder_name} ({folder_id})")

        await orchestrator.drive.update_patient_dossier(
            folder_id,
            {
                "schema_version": "1.0",
                "tenant_slug": "nova-gesta",
                "paciente": {
                    "nome": nome,
                    "cpf": "".join(c for c in cpf if c.isdigit()),
                    "telefone": telefone,
                },
                "convenio_atual": {
                    "operadora": convenio,
                    "numero_carteirinha": carteirinha,
                    "validade": validade,
                    "origem": "manual",
                },
            },
        )
        print("Ficha atualizada no Drive.")

    job = GuideJob(
        id=str(uuid.uuid4()),
        tenant_slug="nova-gesta",
        igut_appointment_id=args.igut_id or f"MANUAL-{int(time.time())}",
        patient_name=nome,
        patient_cpf=cpf,
        patient_phone=telefone,
        insurance_name=convenio,
        card_number=carteirinha,
        card_validity=validade,
        doctor_name=args.medico,
        doctor_crm=args.crm,
        doctor_cbo=args.cbo,
        specialty=especialidade,
        appointment_type=tipo,
        appointment_date=args.data,
        appointment_time=args.hora,
        portal_key=route.portal_key,
        procedure_codes=tuss or route.procedure_codes,
        drive_patient_folder_id=folder_id,
        metadata={"medical_order_local_path": args.pedido} if args.pedido else {},
    )
    saved, _ = orchestrator.store.upsert_job(job)

    dossier_override = {
        "paciente": {"nome": nome, "cpf": cpf, "telefone": telefone},
        "convenio": {
            "numero_carteirinha": carteirinha,
            "validade": validade,
            "operadora": convenio,
        },
        "documentos": {},
    }
    if args.pedido:
        dossier_override["documentos"]["pedido_medico"] = {
            "file_name": Path(args.pedido).name,
            "possui_assinatura": True,
            "possui_carimbo_crm": True,
            "legivel": True,
            "data_pedido": args.data,
        }

    settings.automation_mode = "ASSISTED" if args.executar else "SHADOW"
    print(f"\nModo: {settings.automation_mode} (SHADOW para antes do portal)")
    print("Rodando pipeline...\n")

    result = await orchestrator.process_job(
        saved.id,
        dossier_override=dossier_override,
        headless_override=args.headless,
    )

    job_out = result["job"]
    audit = result["audit"]
    print("\n" + "=" * 70)
    print(f"  RESULTADO: {job_out['status']}")
    print(f"  Auditoria: {audit['status']}")
    for issue in audit.get("issues") or []:
        print(f"    [{issue['severity']}] {issue['code']}: {issue['message']}")
    if audit.get("alert_message"):
        print("\n" + audit["alert_message"])
    if result.get("execution"):
        ex = result["execution"]
        print(f"\n  Guia: {ex.get('guide_number')} | Senha: {ex.get('auth_password')} | Validade: {ex.get('validity_date')}")
        print(f"  PDF: {ex.get('pdf_local_path')}")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
