r"""Prepara no iGUT os pedidos médicos da agenda. O médico confere e assina.

  1) Só listar o que precisa de pedido (não abre o iGUT):
     .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --medico-id 123
  2) Preencher na tela, um por vez, parando antes de salvar:
     .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --medico-id 123 --preparar
  3) Testar com o paciente de teste (particular):
     ... --cpf 00000000000 --data 2026-12-24 --incluir-particular --preparar

Sem --medico-id, usa IGUT_MEDICO_IDS do .env (ids separados por vírgula).
A API do iGUT só filtra a agenda por data quando recebe o id do médico.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config.settings import AppSettings
from core.connectors.google_drive import GoogleDriveConnector
from core.connectors.igut_api import IgutApiConnector
from core.connectors.igut_orders import IgutOrderAssistant, OrderPreparationError
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog, OrderPlan
from scripts.renovar_sessao_igut import DEBUG_PORT, cdp_ready, find_browser
from scripts.watcher_agendamento_cpf import fetch_patient_appointments_by_cpf, normalize_cpf_digits

DONE_FILE = ROOT / "data" / "pedidos_assinados.json"


def load_done() -> dict[str, str]:
    return json.loads(DONE_FILE.read_text(encoding="utf-8")) if DONE_FILE.exists() else {}


def mark_done(appointment_id: str) -> None:
    done = load_done()
    done[appointment_id] = datetime.now().isoformat(timespec="seconds")
    DONE_FILE.parent.mkdir(parents=True, exist_ok=True)
    DONE_FILE.write_text(json.dumps(done, indent=2), encoding="utf-8")


def show(plans: list[OrderPlan]) -> None:
    for title, decision in (("PRECISA DE PEDIDO", PREPARAR), ("CONFERIR COM ALGUÉM", CONFERIR), ("NÃO PRECISA", PULAR)):
        group = [p for p in plans if p.decisao == decision]
        print(f"\n=== {title}: {len(group)} ===")
        for p in group:
            a = p.appointment
            print(f"- {a.get('time', '')} {a['patient']['name']} | {a['appointment_type']} | {a['insurance']['name']}")
            print(f"    Agenda de {a['professional']['name']} (id {a['professional']['id']})")
            if decision == PREPARAR:
                print(f"    Pedido: {p.resumo()} | CID {', '.join(p.cids)} | Assina: {p.medico}")
                for w in p.avisos:
                    print(f"    ATENÇÃO: {w}")
            else:
                print(f"    {p.motivo}")


async def load_agenda(api: IgutApiConnector, args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.cpf:
        appts = await fetch_patient_appointments_by_cpf(api, normalize_cpf_digits(args.cpf))
        return [a for a in appts if a["date"][:10] == args.data]
    ids = args.medico_id or [i.strip() for i in os.getenv("IGUT_MEDICO_IDS", "").split(",") if i.strip()]
    if not ids:
        raise SystemExit("Informe --medico-id, --cpf ou preencha IGUT_MEDICO_IDS no .env.")
    appts: list[dict[str, Any]] = []
    for medico_id in ids:
        appts += await api.list_scheduled_appointments(args.data, args.data, medico_id=medico_id)
    return sorted({a["appointment_id"]: a for a in appts}.values(), key=lambda a: a["time"])


async def ask(question: str) -> str:
    return (await asyncio.to_thread(input, question)).strip()


async def send_to_drive(settings: AppSettings, plan: OrderPlan, pdf: Path) -> None:
    drive = GoogleDriveConnector(settings)
    if not drive.is_configured():
        print("  Google Drive não configurado; coloque o PDF em 03_Pedidos_Medicos manualmente.")
        return
    patient = plan.appointment["patient"]
    folder = await drive.ensure_patient_folder(cpf=patient["cpf"], phone=patient["phone"], name=patient["name"])
    if not folder:
        print("  Não encontrei a pasta da paciente no Drive.")
        return
    today = date.today().isoformat()
    name = f"{today}_pedido_medico_{plan.appointment['appointment_id']}.pdf"
    uploaded = await drive.upload_guide_pdf(folder, pdf, name, subfolder_name="03_Pedidos_Medicos")
    await drive.update_patient_dossier(
        folder,
        {"documentos": {"pedido_medico": {"file_name": name, "drive_file_id": uploaded.get("id"), "data_pedido": today}}},
    )
    print("  PDF enviado para 03_Pedidos_Medicos.")


async def prepare_all(settings: AppSettings, catalog: MedicalOrderCatalog, plans: list[OrderPlan]) -> None:
    from playwright.async_api import async_playwright

    if not cdp_ready():
        profile = ROOT / "data" / "igut_chrome_profile"
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([
            find_browser(), f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--start-maximized", settings.igut_web_url,
        ])
        for _ in range(60):
            if cdp_ready():
                break
            await asyncio.sleep(0.5)
        else:
            raise SystemExit("O Chrome não abriu.")

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        context = browser.contexts[0]
        page = next((p for p in context.pages if "igut" in p.url), None) or await context.new_page()
        if "igut" not in page.url:
            await page.goto(settings.igut_web_url)

        for doctor in dict.fromkeys(p.medico for p in plans):
            await ask(f"\nEntre no iGUT com o login de {doctor} e aperte ENTER... ")
            for plan in [p for p in plans if p.medico == doctor]:
                a = plan.appointment
                print(f"\n>>> {a['patient']['name']} | {a['appointment_type']}")
                await page.goto(settings.igut_web_url)
                try:
                    result = await IgutOrderAssistant(page).prepare(plan, unidade=catalog.data["unidade_padrao"])
                except OrderPreparationError as exc:
                    print(f"  PAREI: {exc}")
                    await ask("  Resolva na tela, se quiser, e aperte ENTER para ir ao próximo... ")
                    continue
                print(f"  Preenchido: {plan.resumo()}\n  {result['conteudo']}")
                for w in plan.avisos:
                    print(f"  ATENÇÃO: {w}")
                print("  O MÉDICO confere e clica em Salvar (isso assina) e depois em Finalizar.")
                if (await ask("  O médico salvou o pedido? [s/N] ")).lower() != "s":
                    print("  Não marcado como feito.")
                    continue
                mark_done(a["appointment_id"])
                raw = (await ask("  Arraste aqui o PDF do pedido para enviar ao Drive (ENTER pula): ")).strip("\"' ")
                if raw:
                    pdf = Path(raw)
                    if pdf.is_file() and pdf.read_bytes()[:4] == b"%PDF":
                        try:
                            await send_to_drive(settings, plan, pdf)
                        except Exception as exc:
                            print(f"  Falha ao enviar ao Drive ({exc}). Envie o PDF manualmente.")
                    else:
                        print("  Arquivo inválido; envie o PDF manualmente.")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Prepara pedidos médicos no iGUT (o médico assina).")
    parser.add_argument("--data", default=(date.today() + timedelta(days=1)).isoformat(), help="AAAA-MM-DD (padrão: amanhã)")
    parser.add_argument("--medico-id", action="append")
    parser.add_argument("--cpf", default="")
    parser.add_argument("--incluir-particular", action="store_true", help="Para o paciente de teste.")
    parser.add_argument("--preparar", action="store_true", help="Preenche no iGUT (sem isso, só lista).")
    args = parser.parse_args()

    settings = AppSettings.load()
    catalog = MedicalOrderCatalog.load(ROOT / "tenants" / settings.tenant_slug / "medical_orders.json")
    appts = await load_agenda(IgutApiConnector(settings), args)
    plans = catalog.plan_agenda(appts, incluir_particular=args.incluir_particular)
    print(f"Agenda de {args.data}: {len(appts)} atendimento(s).")
    show(plans)

    done = load_done()
    todo = [p for p in plans if p.decisao == PREPARAR and p.appointment["appointment_id"] not in done]
    if args.preparar and todo:
        await prepare_all(settings, catalog, todo)
    elif args.preparar:
        print("\nNada novo para preparar.")


if __name__ == "__main__":
    asyncio.run(main())
