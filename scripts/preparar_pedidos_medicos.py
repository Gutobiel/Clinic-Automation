r"""Prepara no iGUT os pedidos médicos da agenda. O médico confere e assina.

  1) Só listar o que precisa de pedido (não abre o iGUT):
     .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py
  2) Preencher na tela, um por vez, parando antes de salvar, e levar o PDF assinado ao Drive:
     .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --preparar
  3) Testar com o paciente de teste (particular):
     ... --cpf 00000000000 --data 24/12/2026 --incluir-particular --preparar

A API do iGUT só dá a agenda do dia de um profissional por vez: usa --medico-id, senão
IGUT_MEDICO_IDS do .env (ids separados por vírgula), senão todos os profissionais da clínica.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from core.config.settings import AppSettings, load_tenant_pack
from core.connectors.google_drive import GoogleDriveConnector
from core.connectors.igut_api import IgutApiConnector
from core.connectors.igut_order_pdf import check_order_pdf, is_pdf, keep_downloads, newest_pdf
from core.connectors.igut_orders import IgutOrderAssistant, OrderPreparationError
from core.domain.medical_order_catalog import (
    CONFERIR,
    PREPARAR,
    PULAR,
    ExamItem,
    MedicalOrderCatalog,
    OrderPlan,
    ReportItem,
    order_file_name,
)
from core.orchestrator.router import PortalRouter
from scripts.renovar_sessao_igut import DEBUG_PORT, cdp_ready, find_browser
from scripts.watcher_agendamento_cpf import fetch_patient_appointments_by_cpf, normalize_cpf_digits

DONE_FILE = ROOT / "data" / "pedidos_assinados.json"
ORDERS_SUBFOLDER = "03_Pedidos_Medicos"


def load_done() -> dict[str, dict[str, Any]]:
    """Pedidos assinados, por atendimento: quando e o nome do PDF no Drive ou, enquanto ele falta, o pedido inteiro."""
    raw = json.loads(DONE_FILE.read_text(encoding="utf-8")) if DONE_FILE.exists() else {}
    # A primeira versão guardava só a data da assinatura.
    return {k: v if isinstance(v, dict) else {"assinado_em": v} for k, v in raw.items()}


def mark(appointment_id: str, **info: Any) -> None:
    done = load_done()
    entry = {**done.get(appointment_id, {}), **info}
    done[appointment_id] = {k: v for k, v in entry.items() if v is not None}
    DONE_FILE.parent.mkdir(parents=True, exist_ok=True)
    DONE_FILE.write_text(json.dumps(done, indent=2, ensure_ascii=False), encoding="utf-8")


def waiting_pdf(done: dict[str, dict[str, Any]]) -> list[OrderPlan]:
    """Pedidos assinados sem PDF no Drive. Vêm do registro: o atendimento pode já ter saído da agenda."""
    plans = []
    for raw in (dict(info["pedido"]) for info in done.values() if "pedido" in info):
        raw["exames"] = [ExamItem(**e) for e in raw["exames"]]
        raw["relatorio"] = raw["relatorio"] and ReportItem(**raw["relatorio"])
        plans.append(OrderPlan(**raw))
    return plans


def show(plans: list[OrderPlan], done: dict[str, dict[str, Any]], router: PortalRouter) -> None:
    for title, decision in (("PRECISA DE PEDIDO", PREPARAR), ("CONFERIR COM ALGUÉM", CONFERIR), ("NÃO PRECISA", PULAR)):
        group = [p for p in plans if p.decisao == decision]
        print(f"\n=== {title}: {len(group)} ===")
        for p in group:
            a = p.appointment
            print(f"- {a.get('time', '')} {a['patient']['name']} | {a['appointment_type']} | {a['insurance']['name']}")
            print(f"    Agenda de {a['professional']['name']} (id {a['professional']['id']})")
            if decision == PREPARAR:
                print(f"    Pedido: {p.resumo()} | CID {', '.join(p.cids)} | Assina: {p.medico}")
                signed = done.get(a["appointment_id"])
                if signed:
                    print("    JÁ ASSINADO" + ("; PDF no Drive." if "pdf" in signed else "; FALTA o PDF no Drive."))
            else:
                print(f"    {p.motivo}")
            for w in p.avisos:
                print(f"    ATENÇÃO: {w}")
    # O que a autorização vai fazer com cada um destes atendimentos.
    routes = [
        router.resolve(a["insurance"]["name"], a["professional"]["specialty"], a["appointment_type"], a.get("explicit_tuss_codes"))
        for a in (p.appointment for p in plans if p.decisao == PREPARAR)
    ]
    without_code = sum(bool(r and r.requires_medical_order_attachment and not r.procedure_codes) for r in routes)
    if without_code:
        print(f"\n{without_code} pedido(s) sem o código do exame na agenda: a autorização vai parar e pedir o código.")
    consults = sum(bool(r and not r.requires_medical_order_attachment) for r in routes)
    if consults:
        print(f"\n{consults} consulta(s) com pedido de triagem: o sistema autoriza só a consulta. Peça a triagem à parte no convênio.")


async def load_agenda(api: IgutApiConnector, args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.cpf:
        appts = await fetch_patient_appointments_by_cpf(api, normalize_cpf_digits(args.cpf))
        return [a for a in appts if a["date"][:10] == args.data]
    ids = args.medico_id or [i.strip() for i in os.getenv("IGUT_MEDICO_IDS", "").split(",") if i.strip()]
    if not ids:
        ids = await api.list_professional_ids()
        print(f"Lendo a agenda de {len(ids)} profissionais...")
    appts: list[dict[str, Any]] = []
    for medico_id in ids:
        appts += await api.list_scheduled_appointments(args.data, args.data, medico_id=medico_id)
    return sorted({a["appointment_id"]: a for a in appts}.values(), key=lambda a: a["time"])


async def ask(question: str) -> str:
    return (await asyncio.to_thread(input, question)).strip()


# ---------------------------------------------------------------------- PDF assinado -> Drive


async def patient_folder(drive: GoogleDriveConnector, patient: dict[str, Any]) -> str:
    """Pasta da paciente. Achada só pelo telefone ou pelo nome, pode ser da mãe, do bebê ou de um homônimo."""
    cpf = normalize_cpf_digits(patient["cpf"])
    found = await drive.find_patient_folder(cpf=cpf)
    if found:
        return found["id"]
    refused = set()
    for key in ({"phone": patient["phone"]}, {"name": patient["name"]}):
        found = await drive.find_patient_folder(**key)
        if not found or found["id"] in refused:
            continue
        known = normalize_cpf_digits(((await drive.read_patient_dossier(found["id"])).get("paciente") or {}).get("cpf"))
        if known == cpf:
            return found["id"]
        question = f"  A pasta '{found['name']}' do Drive não tem CPF. É mesmo de {patient['name']}? [s/N] "
        if not known and (await ask(question)).lower() == "s":
            return found["id"]
        refused.add(found["id"])
    folder = await drive.create_patient_folder(cpf=cpf, name=patient["name"])
    if not folder:
        raise RuntimeError("a pasta principal do Drive não está configurada")
    return folder


async def send_to_drive(settings: AppSettings, plan: OrderPlan, pdf: Path, signed_on: date) -> str:
    """Guarda o PDF em 03_Pedidos_Medicos e anota na ficha. O nome do arquivo liga o pedido ao atendimento."""
    drive = GoogleDriveConnector(settings)
    if not drive.is_configured():
        raise RuntimeError("o Google Drive não está configurado no arquivo .env")
    patient, appointment_id = plan.appointment["patient"], plan.appointment["appointment_id"]
    folder = await patient_folder(drive, patient)
    name = order_file_name(signed_on, appointment_id)
    uploaded = await drive.upload_guide_pdf(folder, pdf, name, subfolder_name=ORDERS_SUBFOLDER)
    document = {
        "drive_file_id": uploaded.get("id"),
        "subpasta": ORDERS_SUBFOLDER,
        "nome_arquivo": name,
        "mime_type": "application/pdf",
        "categoria": "pedido_medico",
        "recebido_em": datetime.now().astimezone().isoformat(timespec="seconds"),
        "origem": "clinic-automation",
        "igut_appointment_id": appointment_id,
        "ocr_resumo": f"Pedido médico: {plan.resumo()}",
        "ocr_campos": {
            "data_pedido": signed_on.isoformat(), "medico": plan.medico, "cids": plan.cids, "possui_assinatura": True,
        },
        "ocr_alertas": [],
    }
    try:
        known = (await drive.read_patient_dossier(folder)).get("paciente") or {}
        identity = {"nome": patient["name"], "cpf": normalize_cpf_digits(patient["cpf"])}
        await drive.update_patient_dossier(
            folder, {"paciente": {k: v for k, v in identity.items() if not known.get(k)}}, append_document=document
        )
    except Exception as exc:
        print(f"  O PDF está no Drive, mas não consegui anotar na ficha ({exc}). A autorização acha pelo nome do arquivo.")
    return name


async def deliver_pdf(browser: Any, settings: AppSettings, plan: OrderPlan) -> None:
    """A pessoa baixa o PDF assinado no iGUT; o sistema confere e guarda no Drive."""
    appointment_id = plan.appointment["appointment_id"]
    signed_on = date.fromisoformat(load_done()[appointment_id]["assinado_em"][:10])
    folder = Path(settings.downloads_dir).resolve() / "pedidos_medicos" / appointment_id
    await keep_downloads(browser, folder)
    print("  Falta o PDF: no iGUT, abra o pedido salvo e baixe (a setinha de baixar).")
    while True:
        raw = (await ask("  Depois de baixar, aperte ENTER (ou arraste o PDF aqui; P deixa para depois): ")).strip("\"' ")
        if raw.lower() == "p":
            print("  Ficou pendente: na próxima vez, o programa pede este PDF de novo.")
            return
        pdf = Path(raw) if raw else newest_pdf(folder)
        if not pdf or not is_pdf(pdf):
            print("  Não achei o PDF. Espere o iGUT terminar de baixar e tente de novo.")
            continue
        check = check_order_pdf(pdf, plan, signed_on)
        if check.recusado:
            print(f"  NÃO ENVIEI: {check.recusado}")
            continue
        if check.duvidas:
            print(f"  Abra o PDF e confira ({pdf}):")
            for doubt in check.duvidas:
                print(f"    - {doubt}")
            if (await ask("  O PDF é o pedido certo, assinado pelo médico? [s/N] ")).lower() != "s":
                print("  Não enviei. Baixe o PDF certo.")
                continue
        try:
            name = await send_to_drive(settings, plan, pdf, signed_on)
        except Exception as exc:
            print(f"  Não consegui enviar ao Drive ({exc}). O PDF está em {pdf}. Ficou pendente.")
            return
        mark(appointment_id, pdf=name, pedido=None)
        print(f"  PDF no Drive, em {ORDERS_SUBFOLDER}: {name}")
        return


# ---------------------------------------------------------------------- iGUT


async def fill_and_sign(page: Any, settings: AppSettings, unidade: str, plan: OrderPlan) -> bool:
    """Preenche o pedido e espera o médico salvar. Quem salva é ele, na mesma janela."""
    assistant = IgutOrderAssistant(page)
    while True:
        try:
            await page.goto(settings.igut_web_url)
            result = await assistant.prepare(plan, unidade=unidade)
            break
        except (OrderPreparationError, PlaywrightError) as exc:
            reason = str(exc).splitlines()[0]
            if isinstance(exc, PlaywrightError):
                reason = f"o iGUT não respondeu como o esperado ({reason})."
            print(f"  PAREI: {reason}\n  Nada foi salvo.")
            if (await ask("  Digite T para tentar de novo, ou aperte ENTER para ir ao próximo: ")).lower() != "t":
                return False

    print(f"  Preenchido: {plan.resumo()}\n  Marcado na tela: {', '.join(result['marcados'])}\n  {result['conteudo']}")
    for w in plan.avisos + result["avisos"]:
        print(f"  ATENÇÃO: {w}")
    print("  O MÉDICO confere, clica em Salvar (isso assina) e depois em Finalizar.")
    watch = asyncio.create_task(assistant.saved(result["pedidos_hoje"], seconds=3600))
    answer = await ask("  Só depois que ele salvar, aperte ENTER (N se ele não salvou): ")
    seen = watch.done() and not watch.exception() and watch.result()
    watch.cancel()
    if answer.lower().startswith("n"):
        print("  Não marcado como feito.")
        return False
    if not seen and not await assistant.saved(result["pedidos_hoje"]):
        if (await ask("  Não vi o pedido novo no histórico do iGUT. O médico salvou mesmo? [s/N] ")).lower() != "s":
            print("  Não marcado como feito.")
            return False
    mark(plan.appointment["appointment_id"], assinado_em=datetime.now().isoformat(timespec="seconds"), pedido=asdict(plan))
    return True


async def run_orders(browser: Any, settings: AppSettings, unidade: str, plans: list[OrderPlan]) -> None:
    context = browser.contexts[0]
    # Sem isto, o Playwright responde "Cancelar" sozinho às perguntas do iGUT, no lugar do médico.
    context.on("dialog", lambda dialog: None)
    page = next((p for p in context.pages if "igut" in p.url), None) or await context.new_page()
    if "igut" not in page.url:
        try:
            await page.goto(settings.igut_web_url)
        except PlaywrightError:
            print("O iGUT não abriu. Confira a internet e abra o iGUT nessa janela do Chrome.")

    for doctor in dict.fromkeys(p.medico for p in plans):
        await ask(f"\nEntre no iGUT com o login de {doctor} e aperte ENTER... ")
        for plan in [p for p in plans if p.medico == doctor]:
            a = plan.appointment
            print(f"\n>>> {a['patient']['name']} | {a['appointment_type']}")
            if a["appointment_id"] in load_done() or await fill_and_sign(page, settings, unidade, plan):
                await deliver_pdf(browser, settings, plan)


async def prepare_all(settings: AppSettings, unidade: str, plans: list[OrderPlan]) -> None:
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
        await run_orders(browser, settings, unidade, plans)


def parse_day(text: str) -> str:
    for pattern in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), pattern).date().isoformat()
        except ValueError:
            continue
    raise argparse.ArgumentTypeError("escreva a data como DD/MM/AAAA")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Prepara pedidos médicos no iGUT (o médico assina).")
    parser.add_argument(
        "--data", type=parse_day, default=(date.today() + timedelta(days=1)).isoformat(), help="DD/MM/AAAA (padrão: amanhã)"
    )
    parser.add_argument("--medico-id", action="append")
    parser.add_argument("--cpf", default="")
    parser.add_argument("--incluir-particular", action="store_true", help="Para o paciente de teste; exige --cpf.")
    parser.add_argument("--preparar", action="store_true", help="Preenche no iGUT (sem isso, só lista).")
    args = parser.parse_args()
    if args.incluir_particular and not args.cpf:
        parser.error("--incluir-particular é só para o paciente de teste: informe também --cpf.")

    settings = AppSettings.load()
    catalog = MedicalOrderCatalog.load(ROOT / "tenants" / settings.tenant_slug / "medical_orders.json")
    api = IgutApiConnector(settings)
    if not api.is_configured():
        raise SystemExit(f"Falta o acesso ao iGUT: copie o arquivo .env para a pasta tenants\\{settings.tenant_slug} deste computador.")
    try:
        appts = await load_agenda(api, args)
    except (httpx.HTTPError, RuntimeError) as exc:
        raise SystemExit(f"Não consegui ler a agenda do iGUT ({exc or type(exc).__name__}). Confira a internet e tente de novo.")
    plans = catalog.plan_agenda(appts, incluir_particular=args.incluir_particular)
    print(f"Agenda de {date.fromisoformat(args.data):%d/%m/%Y}: {len(appts)} atendimento(s).")
    done = load_done()
    show(plans, done, PortalRouter(load_tenant_pack(settings.tenant_slug)))
    waiting = [
        p for p in waiting_pdf(done)
        if not args.cpf or normalize_cpf_digits(p.appointment["patient"]["cpf"]) == normalize_cpf_digits(args.cpf)
    ]
    if waiting:
        print(f"\n=== ASSINADO, MAS FALTA O PDF NO DRIVE: {len(waiting)} ===")
    for p in waiting:
        print(f"- {date.fromisoformat(p.appointment['date'][:10]):%d/%m/%Y} {p.appointment['patient']['name']} | {p.resumo()}")

    todo = waiting + [
        p for p in plans
        if p.decisao == PREPARAR and not {"pdf", "pedido"} & done.get(p.appointment["appointment_id"], {}).keys()
    ]
    if args.preparar and todo:
        await prepare_all(settings, catalog.data["unidade_padrao"], todo)
    elif args.preparar:
        print("\nNada novo para preparar.")


if __name__ == "__main__":
    asyncio.run(main())
