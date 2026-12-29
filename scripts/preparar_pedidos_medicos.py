r"""Prepara no iGUT os pedidos médicos da agenda. O médico confere e assina, um por um ou a lista do dia de uma vez.

  1) Só listar o que precisa de pedido (não abre o iGUT):
     .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py
  2) Procurar pedido já feito; se não houver, preencher na tela, um por vez, parando antes
     de salvar; depois, levar o PDF assinado e os códigos ao Drive:
     .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --preparar
  3) Testar com o paciente de teste (particular):
     ... --cpf 00000000000 --data 24/12/2026 --incluir-particular --preparar
  4) Uma aprovação do médico para a lista do dia. Daí em diante o programa salva (isso assina), finaliza e
     guarda os PDFs sem perguntar. Em teste: só com --cpf.
     ... --cpf 00000000000 --data 24/12/2026 --incluir-particular --aprovar-lista
  5) Um atendimento do começo ao fim: o médico aprova, o programa salva e assina o pedido, guarda o PDF no Drive,
     pede a guia ao convênio com esse mesmo PDF, guarda a guia e lança o número no iGUT.
     ... --data 28/12/2026 --atendimento 000000 --aprovar-lista --autorizar

A API do iGUT só dá a agenda do dia de um profissional por vez: usa --medico-id, senão
IGUT_MEDICO_IDS do .env (ids separados por vírgula), senão todos os profissionais da clínica.
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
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
from core.connectors.igut_order_pdf import PdfCheck, check_order_pdf, is_pdf, keep_downloads, newest_pdf
from core.connectors.igut_orders import IgutOrderAssistant, OrderPreparationError, OrderSavedError, same_doctor
from core.connectors.card_photo import CardPhotoError, CardResult, card_from_files
from core.connectors.igut_patient import save_card
from core.connectors.igut_records import IgutRecords, SavedOrder, igut_tab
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
from core.domain.models import GuideJobStatus
from core.domain.medical_order_policy import normalize_text
from core.domain.order_approval import DailyApproval
from core.orchestrator.router import PortalRouter
from core.orchestrator.runner import GuideOrchestrator
from scripts.renovar_sessao_igut import DEBUG_PORT, cdp_ready, find_browser
from scripts.watcher_agendamento_cpf import fetch_patient_appointments_by_cpf, normalize_cpf_digits

DONE_FILE = ROOT / "data" / "pedidos_assinados.json"
GUIAS = {"": "", "triagem": " (guia da triagem)", "coleta": " (guia da coleta)", "exame": " (guia do exame)"}
ORDERS_SUBFOLDER = "03_Pedidos_Medicos"
ORDER_MAX_AGE_DAYS = 30  # o mesmo limite do Auditor Anti-Glosa


def load_done() -> dict[str, dict[str, Any]]:
    """Pedidos assinados, pela chave (OrderPlan.chave): quando e o nome do PDF no Drive ou, enquanto ele falta, o pedido inteiro."""
    raw = json.loads(DONE_FILE.read_text(encoding="utf-8")) if DONE_FILE.exists() else {}
    # A primeira versão guardava só a data da assinatura.
    return {k: v if isinstance(v, dict) else {"assinado_em": v} for k, v in raw.items()}


def mark(chave: str, **info: Any) -> None:
    done = load_done()
    entry = {**done.get(chave, {}), **info}
    done[chave] = {k: v for k, v in entry.items() if v is not None}
    DONE_FILE.parent.mkdir(parents=True, exist_ok=True)
    DONE_FILE.write_text(json.dumps(done, indent=2, ensure_ascii=False), encoding="utf-8")


def plan_from_dict(raw: dict[str, Any]) -> OrderPlan:
    """O pedido guardado (asdict) de volta."""
    raw = dict(raw)
    raw["exames"] = [ExamItem(**e) for e in raw.get("exames") or []]
    raw["relatorio"] = raw.get("relatorio") and ReportItem(**raw["relatorio"])
    return OrderPlan(**raw)


def waiting_pdf(done: dict[str, dict[str, Any]]) -> list[OrderPlan]:
    """Pedidos assinados sem PDF no Drive. Vêm do registro: o atendimento pode já ter saído da agenda."""
    return [plan_from_dict(info["pedido"]) for info in done.values() if "pedido" in info]


async def plans_of_day(settings: AppSettings, day: str, *, incluir_particular: bool = False) -> list[OrderPlan]:
    """A agenda do dia, de todos os profissionais, com o que cada atendimento pede. Particular fica de fora."""
    catalog = MedicalOrderCatalog.load(ROOT / "tenants" / settings.tenant_slug / "medical_orders.json")
    api = IgutApiConnector(settings)
    if not api.is_configured():
        raise RuntimeError(f"Falta o acesso ao iGUT: copie o arquivo .env para a pasta tenants\\{settings.tenant_slug}.")
    appts = await load_agenda(api, argparse.Namespace(data=day, medico_id=None, cpf=""))
    await read_codes(catalog, appts)
    plans = catalog.plan_agenda(appts, incluir_particular=incluir_particular)
    await learned_codes(settings, plans)
    await monthly_packages(api, catalog, plans)
    # Consulta com triagem ou coleta nos tipos secundários: as guias separadas entram, e a da consulta também.
    keys = {p.chave for p in plans}
    for appt in appts:
        main = str(appt.get("appointment_id") or "")
        if appt.get("tipos_secundarios") and main not in keys and any(k.startswith(f"{main}-") for k in keys):
            own = catalog.plan({**appt, "tipos_secundarios": []}, incluir_particular=incluir_particular)
            if own.decisao == PULAR and own.chave == main:
                plans.append(own)
    return [p for p in plans if incluir_particular or "PARTICULAR" not in normalize_text(p.appointment["insurance"]["name"])]


def show(plans: list[OrderPlan], done: dict[str, dict[str, Any]], router: PortalRouter) -> None:
    for title, decision in (("PRECISA DE PEDIDO", PREPARAR), ("CONFERIR COM ALGUÉM", CONFERIR), ("NÃO PRECISA", PULAR)):
        group = [p for p in plans if p.decisao == decision]
        print(f"\n=== {title}: {len(group)} ===")
        for p in group:
            a = p.appointment
            print(f"- {a.get('time', '')} {a['patient']['name']} | {a['appointment_type']} | {a['insurance']['name']}")
            print(f"    Agenda de {a['professional']['name']} (id {a['professional']['id']})")
            if decision == PREPARAR:
                print(f"    Pedido{GUIAS[p.guia]}: {p.resumo()} | CID {', '.join(p.cids)} | Assina: {p.medico}")
                signed = done.get(p.chave)
                if signed:
                    print("    JÁ ASSINADO" + ("; PDF no Drive." if "pdf" in signed else "; FALTA o PDF no Drive."))
            else:
                print(f"    {p.motivo}")
            for w in p.avisos:
                print(f"    ATENÇÃO: {w}")
    # O que a autorização vai fazer com cada um destes pedidos. O código da triagem e o da coleta já são conhecidos.
    routes = [
        router.resolve(a["insurance"]["name"], a["professional"]["specialty"], a["appointment_type"], a.get("explicit_tuss_codes"))
        for a in (p.appointment for p in plans if p.decisao == PREPARAR and not p.codigos)
    ]
    without_code = sum(bool(r and not r.procedure_codes) for r in routes)
    if without_code:
        print(f"\n{without_code} pedido(s) sem o código do exame na agenda: o programa vai procurar em 'Códigos', no iGUT.")
    separate = sum(bool(p.guia) for p in plans if p.decisao == PREPARAR)
    if separate:
        print(f"\n{separate} pedido(s) são de guias separadas: a consulta vai sozinha na guia dela, sem pedido.")


async def load_agenda(api: IgutApiConnector, args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.cpf:
        appts = await fetch_patient_appointments_by_cpf(api, normalize_cpf_digits(args.cpf))
        return [a for a in appts if a["date"][:10] == args.data]
    ids = args.medico_id or [i.strip() for i in os.getenv("IGUT_MEDICO_IDS", "").split(",") if i.strip()]
    if not ids:
        ids = await api.list_professional_ids()
        print(f"Lendo a agenda de {len(ids)} profissionais...")
    at_once = asyncio.Semaphore(6)  # mais que isso pesaria no iGUT da clínica

    async def day_of(medico_id: str) -> list[dict[str, Any]]:
        async with at_once:
            return await api.list_scheduled_appointments(args.data, args.data, medico_id=medico_id)

    appts = [a for day in await asyncio.gather(*map(day_of, ids)) for a in day]
    return sorted({a["appointment_id"]: a for a in appts}.values(), key=lambda a: a["time"])


async def ask(question: str) -> str:
    return (await asyncio.to_thread(input, question)).strip()


def why(exc: Exception) -> str:
    text = str(exc).splitlines()[0]
    return f"o iGUT não respondeu como o esperado ({text})." if isinstance(exc, PlaywrightError) else text


# ---------------------------------------------------------------------- PDF assinado -> Drive


class DoubtfulPdf(OrderPreparationError):
    """O PDF não bate com o pedido: uma pessoa precisa olhar."""


async def patient_folder(drive: GoogleDriveConnector, patient: dict[str, Any], *, sozinho: bool = False) -> str:
    """Pasta da paciente. Achada só pelo telefone ou pelo nome, pode ser da mãe, do bebê ou de um homônimo."""
    cpf = normalize_cpf_digits(patient["cpf"])
    found, unsure = await drive.find_own_folder(cpf=cpf, phone=patient["phone"], name=patient["name"])
    if found:
        return found["id"]
    for folder in unsure:
        if sozinho:
            raise RuntimeError(f"a pasta '{folder['name']}' não tem CPF: confirme se é de {patient['name']}")
        if (await ask(f"  A pasta '{folder['name']}' do Drive não tem CPF. É mesmo de {patient['name']}? [s/N] ")).lower() == "s":
            return folder["id"]
    folder = await drive.create_patient_folder(cpf=cpf, name=patient["name"])
    if not folder:
        raise RuntimeError("a pasta principal do Drive não está configurada")
    return folder


async def send_to_drive(
    settings: AppSettings, plan: OrderPlan, pdf: Path, signed_on: date, *,
    check: PdfCheck | None = None, codes: list[str] | None = None, card: tuple[str, str] = ("", ""), sozinho: bool = False,
) -> str:
    """Guarda o PDF em 03_Pedidos_Medicos e anota na ficha. O nome do arquivo liga o pedido ao atendimento."""
    drive = GoogleDriveConnector(settings)
    if not drive.is_configured():
        raise RuntimeError("o Google Drive não está configurado no arquivo .env")
    patient = plan.appointment["patient"]
    folder = await patient_folder(drive, patient, sozinho=sozinho)
    name = order_file_name(signed_on, plan.chave)
    uploaded = await drive.upload_guide_pdf(folder, pdf, name, subfolder_name=ORDERS_SUBFOLDER)
    document = {
        "drive_file_id": uploaded.get("id"),
        "subpasta": ORDERS_SUBFOLDER,
        "nome_arquivo": name,
        "mime_type": "application/pdf",
        "categoria": "pedido_medico",
        "recebido_em": datetime.now().astimezone().isoformat(timespec="seconds"),
        "origem": "clinic-automation",
        "igut_appointment_id": plan.appointment["appointment_id"],
        "guia": plan.guia or "principal",
        "ocr_resumo": f"Pedido médico: {plan.resumo()}",
        "ocr_campos": {
            "data_pedido": signed_on.isoformat(), "medico": check.assinado_por[0] if check and check.assinado_por else plan.medico,
            # Só os CIDs escritos no PDF: com "qualquer um", o modelo pode trazer só um deles, e a guia leva o primeiro.
            "cids": (check.cids if check and check.cids else plan.cids), "possui_assinatura": True, "codigos_tuss": codes or [], "sessoes": check.sessoes if check else "",
        },
        "ocr_alertas": [],
    }
    try:
        ficha = await drive.read_patient_dossier(folder)
        known = ficha.get("paciente") or {}
        identity = {"nome": patient["name"], "cpf": normalize_cpf_digits(patient["cpf"])}
        patch: dict[str, Any] = {"paciente": {k: v for k, v in identity.items() if not known.get(k)}}
        # Só completa a carteirinha que falta. A que já está na ficha veio da foto e não é trocada.
        place = "convenio" if ficha.get("convenio") else "convenio_atual"
        current = str((ficha.get(place) or {}).get("numero_carteirinha") or "").strip()
        number, validity = card
        if number and not current:
            patch[place] = {"numero_carteirinha": number, **({"validade": validity} if validity else {}), "origem": "igut_agendamento"}
            if not (ficha.get(place) or {}).get("operadora"):
                patch[place]["operadora"] = plan.appointment["insurance"]["name"]
            print("  Carteirinha do iGUT anotada na ficha do Drive.")
        elif number and re.sub(r"\W", "", number) != re.sub(r"\W", "", current):
            print("  ATENÇÃO: a carteirinha do iGUT é diferente da que está na ficha do Drive. Não troquei; confira qual vale.")
        await drive.update_patient_dossier(folder, patch, append_document=document)
    except Exception as exc:
        print(f"  O PDF está no Drive, mas não consegui anotar na ficha ({exc}). A autorização acha pelo nome do arquivo.")
    return name


async def saved_pdf(page: Any, plan: OrderPlan, signed_on: date, folder: Path) -> tuple[str, Path] | None:
    """PDF que o iGUT guardou quando o médico salvou. None se não achar um que combine com o pedido."""
    records, done = IgutRecords(page), load_done()
    mine = done[plan.chave].get("igut")
    taken = {info.get("igut") for info in done.values()}
    for order in await records.orders(plan, signed_on, made_here=not mine):
        if order.data != signed_on or (order.key != mine if mine else order.key in taken):
            continue
        pdf = await records.download(order, plan, folder)
        if pdf and (mine or check_order_pdf(pdf, plan, signed_on).parecido):
            return order.key, pdf
    return None


# Portais em que a quantidade de cada código (a de "Códigos e Guia", no iGUT) vai na guia com pedido.
COM_QUANTIDADE = ("gdf_saude", "saude_caixa")

SEM_GUIA_NO_IGUT = ("A agenda diz Autorizado, mas não há guia em Códigos e Guia no iGUT. Não pedi outra nem fiz pedido: "
                    "a equipe confere se já autorizou por outro caminho.")


def autorizado_na_agenda(appt: dict[str, Any]) -> bool:
    """A equipe marcou o atendimento como Autorizado na agenda (status avulso do iGUT)."""
    return " ".join(normalize_text(appt.get("status_avulso")).split()) == "AUTORIZADO"


def tem_guia(known: dict[str, Any]) -> bool:
    """Há guia em Códigos e Guia: número, senha ou datas. A carteirinha sozinha não é guia."""
    return any(known.get(k) for k in ("numero", "senha", "autorizada_em", "validade"))


def useful_codes(rows: list[tuple[str, str]], router: PortalRouter, plan: OrderPlan) -> list[tuple[str, str]]:
    """Os códigos de "Códigos e Guia" que servem ao pedido: o da consulta não serve para exame nem para terapia."""
    return [
        (code, name) for code, name in rows
        if code not in router.consult_codes | router.separate_codes and (plan.relatorio or not name.upper().startswith("CONSULTA"))
    ]


async def with_extra_codes(records: IgutRecords, plan: OrderPlan, codes: list[str]) -> list[str]:
    """Junta os códigos que a regra manda ir com a terapia (nutrição: antropometria e bioimpedância), só os que o
    convênio aceita. Sem o código da terapia em "Códigos", não junta nada: aí a guia já vai para uma pessoa."""
    extra = plan.relatorio.codigos_junto if plan.relatorio else []
    if plan.relatorio and plan.regras:  # cada convênio com os seus (nutrição no Saúde Caixa: sem o 41301048, como no vídeo da equipe)
        catalog = MedicalOrderCatalog.load(ROOT / "tenants" / AppSettings().tenant_slug / "medical_orders.json")
        rule = next((r for r in catalog.data["relatorios"] if r["id"] == plan.regras[0]), None)
        extra = catalog.junto(rule, plan.appointment["insurance"]["name"]) if rule else extra
    if not codes or not extra:
        return codes
    try:
        accepted = await records.accepted(str(plan.appointment["appointment_id"]), list(extra), catalog.table(plan.appointment["insurance"]["name"]))
    except (OrderPreparationError, PlaywrightError) as exc:
        print(f"  Não consegui ler os códigos do convênio no iGUT ({str(exc).splitlines()[0]}): a guia vai sem {', '.join(extra)}.")
        return codes
    return list(dict.fromkeys([*codes, *(c for c in extra if c in accepted)]))


async def order_codes(page: Any, router: PortalRouter, plan: OrderPlan) -> list[str]:
    """Códigos do pedido: o que a regra já traz ou os de "Códigos e Guia". O da consulta não serve para exame nem para terapia."""
    if plan.codigos:
        return plan.codigos
    try:
        rows = await IgutRecords(page).codes(plan.appointment["appointment_id"], linked=plan.guia == "exame")
    except (OrderPreparationError, PlaywrightError) as exc:
        print(f"  Não consegui ler os códigos no iGUT ({str(exc).splitlines()[0]}).")
        return []
    useful = useful_codes(rows, router, plan)
    if useful:
        print("  Códigos no iGUT: " + "; ".join(f"{code} {name}" for code, name in useful))
    else:
        print("  ATENÇÃO: em 'Códigos' deste atendimento não há o código do exame ou da terapia. Coloque lá antes de autorizar.")
    base = list(dict.fromkeys(code for code, _ in useful))
    codes = await with_extra_codes(IgutRecords(page), plan, base)
    if codes != base:
        print(f"  Junto, como a equipe faz: {', '.join(codes[len(base):])}")
    return codes


async def insurance_card(page: Any, plan: OrderPlan) -> tuple[str, str]:
    """Carteirinha e validade que a recepção digitou no iGUT. Sem elas o pedido segue; a autorização é que cobra."""
    a = plan.appointment
    if "PARTICULAR" in a["insurance"]["name"].upper():
        return "", ""
    try:
        card = await IgutRecords(page).card(plan)
    except (OrderPreparationError, PlaywrightError) as exc:
        print(f"  Não consegui ler a carteirinha no iGUT ({str(exc).splitlines()[0]}).")
        return "", ""
    if card[0]:
        return card
    photo = await photo_card(page, plan)
    return photo.numero, ""


_fotos_lidas: dict[tuple[str, str], CardResult] = {}


async def photo_card(page: Any, plan: OrderPlan) -> CardResult:
    """A carteirinha pela foto dos arquivos da paciente, quando não há número digitado. Lida no próprio computador, uma vez por paciente."""
    a = plan.appointment
    rule = MedicalOrderCatalog.load(ROOT / "tenants" / AppSettings().tenant_slug / "medical_orders.json").card_rule(a["insurance"]["name"])
    if not rule:
        return CardResult(motivo="O programa ainda não sabe ler a carteirinha deste convênio pela foto.")
    key = (str((a.get("patient") or {}).get("id") or a["appointment_id"]), a["insurance"]["name"])
    if key not in _fotos_lidas:
        try:
            result = await card_from_files(IgutRecords(page), str(a["appointment_id"]), a["patient"]["name"], rule)
        except (OrderPreparationError, PlaywrightError, CardPhotoError) as exc:
            return CardResult(motivo=str(exc).splitlines()[0])  # sem guardar: na próxima vez tenta de novo
        _fotos_lidas[key] = result
    return _fotos_lidas[key]


async def deliver_pdf(
    browser: Any, page: Any, settings: AppSettings, router: PortalRouter, plan: OrderPlan, *, sozinho: bool = False
) -> str:
    """Pega o PDF assinado no Prontuário, confere e guarda no Drive. Devolve o que faltou, ou vazio se deu certo.

    Se não achar o PDF ou houver dúvida, pergunta à pessoa. `sozinho` não pergunta: deixa pendente e diz por quê.
    """
    info = load_done()[plan.chave]
    signed_on = date.fromisoformat(info["assinado_em"][:10])
    other_doctor = plan.appointment["professional"]["name"] if info.get("ja_existia") else ""
    doctors = clinic_doctors(settings) if info.get("ja_existia") else []
    folder = Path(settings.downloads_dir).resolve() / "pedidos_medicos" / plan.chave
    found: tuple[str, Path] | None = None
    for attempt in range(4):  # o iGUT leva uns segundos para guardar o PDF
        try:
            found = await saved_pdf(page, plan, signed_on, folder)
        except (OrderPreparationError, PlaywrightError) as exc:
            print(f"  Não consegui pegar o PDF sozinho ({str(exc).splitlines()[0]}).")
            break
        if found or attempt == 3:
            break
        await asyncio.sleep(2)
    explained = False
    while True:
        if found:
            key, pdf = found
        elif sozinho:
            return "O pedido está salvo, mas o PDF não apareceu no Prontuário. Na próxima vez, o programa procura de novo."
        else:
            if not explained:
                await keep_downloads(browser, folder)
                print("  Falta o PDF: no iGUT, abra o Prontuário da paciente, aba Exames (ou Relatórios), e clique em PDF no pedido certo.")
                explained = True
            raw = (await ask("  Depois de baixar, aperte ENTER (ou arraste o PDF aqui; P deixa para depois): ")).strip("\"' ")
            if raw.lower() == "p":
                print("  Ficou pendente: na próxima vez, o programa procura este PDF de novo.")
                return "Falta o PDF."
            key, chosen = "", Path(raw) if raw else newest_pdf(folder)
            if not chosen or not is_pdf(chosen):
                print("  Não achei o PDF. Espere o iGUT terminar de baixar e tente de novo.")
                continue
            pdf = chosen
        found = None
        check = check_order_pdf(pdf, plan, signed_on, other_doctor=other_doctor, clinic_doctors=doctors)
        if sozinho and (check.recusado or check.duvidas):
            raise DoubtfulPdf(f"O PDF não bateu com o pedido: {check.recusado or ' '.join(check.duvidas)} Confira em {pdf}")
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
        if plan.relatorio:
            print(f"  Sessões escritas no pedido: {check.sessoes or 'o texto não diz um número. Confira com o convênio.'}")
        codes = await order_codes(page, router, plan)
        card = await insurance_card(page, plan)
        try:
            name = await send_to_drive(settings, plan, pdf, signed_on, check=check, codes=codes, card=card, sozinho=sozinho)
        except Exception as exc:
            print(f"  Não consegui enviar ao Drive ({exc}). O PDF está em {pdf}. Ficou pendente.")
            return f"O pedido está salvo, mas o PDF não foi para o Drive ({exc})."
        mark(plan.chave, pdf=name, pedido=None, igut=key or None)
        print(f"  PDF no Drive, em {ORDERS_SUBFOLDER}: {name}")
        return ""


# ---------------------------------------------------------------------- iGUT


def clinic_doctors(settings: AppSettings) -> list[str]:
    """Médicos da clínica com CRM (doctors.json). Um pedido que já existia, assinado por um deles, é um pedido válido:
    é quem pediu o exame, e vira o solicitante da guia. Fisioterapeuta, nutricionista etc. ficam de fora."""
    return [str(d["name"]) for d in load_tenant_pack(settings.tenant_slug).doctors if d.get("crm") and d.get("medico", True)]


async def signed_orders(page: Any, settings: AppSettings, plan: OrderPlan) -> AsyncIterator[tuple[SavedOrder, PdfCheck, Path]]:
    """Pedidos assinados do Prontuário que podem servir para este atendimento, do mais novo para o mais antigo."""
    records, taken = IgutRecords(page), {info.get("igut") for info in load_done().values()}
    folder = Path(settings.downloads_dir).resolve() / "pedidos_medicos" / plan.chave
    for order in await records.orders(plan, date.today() - timedelta(days=ORDER_MAX_AGE_DAYS)):
        if order.key in taken:
            continue  # já foi usado em outro atendimento
        pdf = await records.download(order, plan, folder)
        check = pdf and check_order_pdf(pdf, plan, order.data, other_doctor=plan.appointment["professional"]["name"],
                                        clinic_doctors=clinic_doctors(settings))
        if not check or check.recusado or not check.parecido:
            continue
        if not check.assinado:
            print(f"  Há um pedido de {order.data:%d/%m/%Y} no iGUT, mas sem assinatura digital: não serve.")
            continue
        yield order, check, pdf


async def use_existing(page: Any, settings: AppSettings, plan: OrderPlan, *, sozinho: bool = False) -> bool:
    """Antes de fazer um pedido, vê no Prontuário se um médico já fez um que sirva. Quem decide usar é a pessoa.

    `sozinho` usa o que bate em tudo. Se só houver um com dúvida, para: nem usa nem faz outro por cima.
    """
    unsure = ""
    async for order, check, pdf in signed_orders(page, settings, plan):
        if sozinho and check.duvidas:
            unsure = unsure or f"Já há um pedido de {order.data:%d/%m/%Y} parecido, mas com dúvida: {' '.join(check.duvidas)}"
            continue
        print(f"  JÁ EXISTE um pedido de {order.data:%d/%m/%Y}, assinado por {', '.join(check.assinado_por)}.")
        print(f"    Confira se quiser: {pdf}")
        for doubt in check.duvidas:
            print(f"    - {doubt}")
        # Se tudo bate, ENTER usa; se há dúvida, só com um "s".
        question = "  Usar este pedido? [s/N] " if check.duvidas else "  Usar este pedido, sem fazer outro? [S/n] "
        answer = "s" if sozinho else (await ask(question)).lower()
        if answer == "s" or (not answer and not check.duvidas):
            mark(plan.chave, assinado_em=order.data.isoformat(), pedido=asdict(plan), igut=order.key, ja_existia=True)
            return True
    if unsure:
        raise OrderPreparationError(unsure)
    return False


async def fill_and_sign(page: Any, settings: AppSettings, unidade: str, plan: OrderPlan) -> bool:
    """Usa o pedido que já existe ou preenche um novo e espera o médico salvar. Quem salva é ele, na mesma janela."""
    assistant = IgutOrderAssistant(page)
    while True:
        try:
            await page.goto(settings.igut_web_url)
            if await use_existing(page, settings, plan):
                return True
            result = await assistant.prepare(plan, unidade=unidade)
            break
        except (OrderPreparationError, PlaywrightError) as exc:
            print(f"  PAREI: {why(exc)}\n  Nada foi salvo.")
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
    mark(plan.chave, assinado_em=datetime.now().isoformat(timespec="seconds"), pedido=asdict(plan))
    return True


async def igut_page(browser: Any, settings: AppSettings, on_dialog: Callable[[Any], Any]) -> Any:
    context = browser.contexts[0]
    context.on("dialog", on_dialog)
    page = igut_tab(context.pages, settings.igut_web_url)
    if page is None:
        page = await context.new_page()
        try:
            await page.goto(settings.igut_web_url)
        except PlaywrightError:
            print("O iGUT não abriu. Confira a internet e abra o iGUT nessa janela do Chrome.")
    return page


async def run_orders(browser: Any, settings: AppSettings, unidade: str, plans: list[OrderPlan]) -> None:
    """Um por um: o programa preenche e o médico confere e salva."""
    router = PortalRouter(load_tenant_pack(settings.tenant_slug))
    # Sem isto, o Playwright responde "Cancelar" sozinho às perguntas do iGUT, no lugar do médico.
    page = await igut_page(browser, settings, lambda dialog: None)

    for doctor in dict.fromkeys(p.medico for p in plans):
        await ask(f"\nEntre no iGUT com o login de {doctor} e aperte ENTER... ")
        for plan in [p for p in plans if p.medico == doctor]:
            a = plan.appointment
            print(f"\n>>> {a['patient']['name']} | {a['appointment_type']}{GUIAS[plan.guia]}")
            if plan.chave in load_done() or await fill_and_sign(page, settings, unidade, plan):
                await deliver_pdf(browser, page, settings, router, plan)


async def ask_numbers(question: str, valid: Iterable[int]) -> set[int]:
    while True:
        answer = await ask(question)
        numbers = {int(n) for n in re.findall(r"\d+", answer)}
        if re.fullmatch(r"[\d\s,;e]*", answer) and numbers <= set(valid):
            return numbers
        print("  Não entendi. Escreva só os números da lista, separados por vírgula.")


async def approve(plans: list[OrderPlan], maybe: list[OrderPlan]) -> tuple[list[OrderPlan], DailyApproval | None]:
    """Mostra a lista do dia e recebe uma aprovação só. Quem o médico tirar da lista não é feito.

    `maybe` são as coletas que a agenda não diz: só entram as que o médico escolher.
    """
    if not plans and not maybe:
        return [], None
    listed = dict(enumerate([*plans, *maybe], 1))
    sure, unsure = range(1, len(plans) + 1), range(len(plans) + 1, len(listed) + 1)

    def lines(numbers: Iterable[int]) -> None:
        for number in numbers:
            p = listed[number]
            a = p.appointment
            print(f"{number:3}. {a.get('time', '')} {a['patient']['name']} | {a['appointment_type']}{GUIAS[p.guia]} | {a['insurance']['name']}")
            print(f"       {p.resumo()} | CID {', '.join(p.cids)}")
            for w in p.avisos:
                print(f"       ATENÇÃO: {w}")

    print(f"\n=== PARA APROVAR: {len(plans)} pedido(s) ===")
    lines(sure)
    if maybe:
        print(f"\n=== PODE TER COLETA DE PREVENTIVO: {len(maybe)} consulta(s) ===")
        print("A agenda diz só consulta. São pacientes novas ou que não vêm há mais de 6 meses.")
        lines(unsure)
    print(f"\nO programa vai salvar cada um no iGUT, com a assinatura de {listed[1].medico}, e finalizar.")
    out = await ask_numbers("Números que NÃO devem ser feitos (ex.: 3, 7), ou ENTER se todos estão certos: ", sure) if plans else set()
    more = await ask_numbers("Números em que VAI ter coleta (ex.: 8, 9), ou ENTER se nenhuma: ", unsure) if maybe else set()
    chosen = [p for number, p in listed.items() if (number in more if p.talvez_apos else number not in out)]
    who = await ask(f"Para aprovar {len(chosen)} pedido(s), escreva o nome do médico que aprova (ENTER cancela): ") if chosen else ""
    return (chosen, DailyApproval.of(who, chosen)) if who else ([], None)


async def refuse(dialog: Any) -> None:
    """Na lista aprovada não há quem responda ao navegador: "Cancelar" para o passo. Só deixa trocar de página."""
    await (dialog.accept() if dialog.type == "beforeunload" else dialog.dismiss())


async def run_list(
    browser: Any, settings: AppSettings, unidade: str, plans: list[OrderPlan], *, approval: DailyApproval | None = None
) -> list[tuple[OrderPlan, str]]:
    """Uma aprovação por dia: o médico libera a lista e o programa salva, finaliza e guarda os PDFs sem perguntar.

    O que não bate fica de fora sem travar os outros. Devolve esses casos, com o motivo.
    `approval`: a aprovação feita no painel. Com ela, nada é perguntado: só entra o que ela cobre.
    """
    router = PortalRouter(load_tenant_pack(settings.tenant_slug))
    page = await igut_page(browser, settings, refuse)
    assistant = IgutOrderAssistant(page)
    problems: list[tuple[OrderPlan, str]] = []
    halt = ""  # motivo para não começar mais nenhum

    async def logged() -> bool:
        try:
            return same_doctor(await assistant.logged_doctor(), plans[0].medico)
        except PlaywrightError:
            return False

    def problem(plan: OrderPlan, reason: str) -> None:
        print(f"  PRECISA DE ALGUÉM: {reason}")
        problems.append((plan, reason))

    async def deliver(plan: OrderPlan) -> str:
        """Guarda o PDF. Devolve o motivo quando ele não bate com o pedido."""
        try:
            missing = await deliver_pdf(browser, page, settings, router, plan, sozinho=True)
        except DoubtfulPdf as exc:
            problem(plan, str(exc))
            return str(exc)
        if missing:
            problem(plan, missing)
        return ""

    while not await logged():
        if approval:
            raise RuntimeError(f"O iGUT não está aberto com o login de {plans[0].medico}. Entre no iGUT e tente de novo.")
        await ask(f"\nEntre no iGUT com o login de {plans[0].medico} e aperte ENTER... ")

    print("\nVendo no Prontuário se algum médico já fez o pedido...")
    todo, maybe = [], []
    for plan in plans:
        try:
            if plan.chave in load_done() or await use_existing(page, settings, plan, sozinho=True):
                continue
            if not plan.talvez_apos:
                todo.append(plan)
                continue
            last = await IgutRecords(page).last_consult(plan)
            if last is None or (date.fromisoformat(plan.appointment["date"][:10]) - last).days > plan.talvez_apos:
                maybe.append(plan)
        except (OrderPreparationError, PlaywrightError) as exc:
            if any(p.appointment is plan.appointment and reason == why(exc) for p, reason in problems):
                continue  # o mesmo motivo já foi dito no outro pedido desta consulta
            print(f">>> {plan.appointment['patient']['name']} | {plan.appointment['appointment_type']}{GUIAS[plan.guia]}")
            problem(plan, why(exc))
    if approval:
        left = [p for p in todo if not approval.covers(p, date.today())]
        for plan in left:
            problem(plan, "Este pedido não está na lista que o médico aprovou hoje (ou mudou depois). Não foi salvo.")
        todo = [p for p in todo if approval.covers(p, date.today())]
    else:
        todo, approval = await approve(todo, maybe)
    for plan in plans:
        if plan.chave in load_done():
            await deliver(plan)

    # Os pedidos da mesma paciente vão no mesmo atendimento, finalizado uma vez só.
    patients: dict[str, list[OrderPlan]] = {}
    for plan in todo:
        patients.setdefault(normalize_cpf_digits(plan.appointment["patient"]["cpf"]), []).append(plan)
    finished = 0
    for orders in patients.values():
        saved: list[OrderPlan] = []
        for plan in orders:
            print(f"\n>>> {plan.appointment['patient']['name']} | {plan.appointment['appointment_type']}{GUIAS[plan.guia]}")
            if halt:
                problem(plan, f"Não comecei este. {halt}")
                continue
            try:
                await page.goto(settings.igut_web_url)
                if await use_existing(page, settings, plan, sozinho=True):
                    await deliver(plan)  # alguém fez o pedido depois que a lista foi montada
                    continue
                filled = await assistant.prepare(plan, unidade=unidade)
                for note in filled["avisos"]:
                    print(f"  ATENÇÃO: {note}")
                key = await assistant.sign(plan, approval)
                mark(
                    plan.chave, assinado_em=datetime.now().isoformat(timespec="seconds"), pedido=asdict(plan),
                    igut=key or None, aprovado_por=approval.por,
                )
                saved.append(plan)
                print(f"  Salvo e assinado: {plan.resumo()}")
            except OrderSavedError as exc:
                problem(plan, why(exc))
                halt = "O pedido anterior não fechou como devia no iGUT."
            except (OrderPreparationError, PlaywrightError) as exc:
                problem(plan, f"{why(exc)} Este pedido não foi salvo; veja se o atendimento ficou aberto no iGUT.")
                if not await logged():
                    halt = "O login do iGUT caiu."
        if not saved:
            continue
        try:
            if saved[-1] is not orders[-1]:  # a tela saiu da consulta ou ficou com outro pedido pela metade
                await page.goto(settings.igut_web_url)
                await assistant.open(saved[-1], unidade=unidade)
            await assistant.finish()
            finished += len(saved)
        except OrderSavedError as exc:
            problem(saved[-1], why(exc))
        except (OrderPreparationError, PlaywrightError) as exc:
            problem(saved[-1], f"O pedido foi salvo, mas o atendimento ficou aberto: {why(exc)}")
        for plan in saved:
            if await deliver(plan):
                halt = "O PDF de um pedido que acabei de salvar não bateu com o aprovado."

    print(f"\n=== SALVOS, ASSINADOS E FINALIZADOS: {finished} ===\n=== PRECISAM DE ALGUÉM: {len(problems)} ===")
    for plan, reason in problems:
        a = plan.appointment
        print(f"- {a.get('time', '')} {a['patient']['name']} | {a['appointment_type']}{GUIAS[plan.guia]}: {reason}")
    return problems


# ---------------------------------------------------------------------- guia no convênio


async def authorize(
    browser: Any, settings: AppSettings, unidade: str, plans: list[OrderPlan], *, visible: bool = False, renew: bool | set[str] = False
) -> dict[str, dict[str, str]]:
    """Pede a guia de cada atendimento com o pedido que está no Drive. Uma por vez, e só se o iGUT ainda não tiver guia.

    `renew`: uma pessoa confirmou que a guia do iGUT venceu e é preciso outra (True para todos, ou as chaves). Só vale se venceu mesmo.
    Devolve, para cada pedido, a situação ("autorizada", "em_analise", "negada", "ja_tem_guia", "guia_velha", "sem_portal",
    "sem_login", "sem_pedido", "pessoa") com a mensagem e o número da guia.
    """
    page = await igut_page(browser, settings, refuse)
    orch = GuideOrchestrator(settings)
    finished = (GuideJobStatus.AUTHORIZED, GuideJobStatus.COMPLETED)
    results: dict[str, dict[str, str]] = {}

    second: set[str] = set()  # atendimentos que já estão na segunda guia (COMBO dividido)
    good = ("autorizada", "ja_tem_guia", "em_analise")

    def note(plan: OrderPlan, situacao: str, mensagem: str, guia: str = "") -> None:
        print(f"  {mensagem}")
        before = results.get(plan.chave) if plan.chave in second else None
        if before:  # a segunda guia junta com a primeira: fica a situação pior, as duas mensagens e os dois números
            worse = max((before["situacao"], situacao), key=lambda s: good.index(s) if s in good else len(good))
            mensagem = f"{before['mensagem']} | Segunda guia: {mensagem.strip()}"
            situacao, guia = worse, " / ".join(g for g in (before["guia"], guia) if g)
        results[plan.chave] = {"situacao": situacao, "mensagem": mensagem.strip(), "guia": guia}

    for plan in plans:
        a = plan.appointment
        print(f"\n>>> GUIA: {a['patient']['name']} | {a['appointment_type']}{GUIAS[plan.guia]} | {a['insurance']['name']}")
        if a.get("coberto_por"):
            note(plan, "no_pacote", a["coberto_por"])
            continue
        if orch.order_catalog and (why_not := orch.order_catalog.no_guide(a)):
            note(plan, "sem_guia", why_not)
            continue
        if plan.decisao == PREPARAR and "pdf" not in load_done().get(plan.chave, {}):
            team = {}
            if not plan.guia:  # guia que a equipe já pediu não precisa de pedido novo: só conferir
                try:
                    team = await IgutRecords(page).guide(a["appointment_id"])
                except (OrderPreparationError, PlaywrightError):
                    team = {}
            if not team.get("numero"):
                note(plan, "sem_pedido", "Não pedi a guia: o pedido médico ainda não está no Drive.")
                continue
        # A lista pode ser de antes de a recepção digitar a carteirinha: lê de novo; sem número, procura a foto.
        from_photo = ""
        if not str(a.get("card_number") or a.get("agenda_card_number") or "").strip():
            typed = await insurance_card(page, plan)
            if typed[0]:
                a["agenda_card_number"], a["agenda_card_validity"] = typed
                photo = _fotos_lidas.get((str((a.get("patient") or {}).get("id") or a["appointment_id"]), a["insurance"]["name"]))
                from_photo = typed[0] if photo and photo.numero == typed[0] else ""
                print(f"  Carteirinha {'lida na foto dos arquivos' if from_photo else 'digitada no iGUT'}: final {typed[0][-4:]}.")
        appt, qty = a, {}
        route = orch._route(a) if plan.decisao == PREPARAR and not plan.guia else None
        if route and a.get("pacote_mensal"):  # terapia do mês: os códigos do pacote; a quantidade, o conector acerta pelas sessões
            appt = {**a, "explicit_tuss_codes": list(plan.codigos)}
        elif route and route.portal_key in COM_QUANTIDADE and route.requires_medical_order_attachment:
            # Do iGUT: a quantidade de cada código e, no COMBO, os códigos, que vão em duas guias como a equipe faz.
            try:
                qty = await IgutRecords(page).quantities(a["appointment_id"])
                codes = await order_codes(page, orch.router, plan)
            except (OrderPreparationError, PlaywrightError):
                codes = []
            if orch.router.split_guides(route.portal_key, codes):
                appt = {**a, "explicit_tuss_codes": codes}
        await orch._create_jobs_from_appointments([appt])
        jobs = orch.store.jobs_of_appointment(settings.tenant_slug, plan.chave)
        if not jobs:
            note(plan, "sem_portal", "Não pedi a guia: este convênio não tem portal configurado.")
        for job in jobs:
            if qty and job.portal_key in COM_QUANTIDADE and (job.metadata or {}).get("quantidades") != qty and not job.guide_number:
                job = orch.store.update_job(job.id, metadata_patch={"quantidades": qty}) or job
            if a.get("pacote_mensal") and (job.metadata or {}).get("pacote_mensal") != a["pacote_mensal"] and not job.guide_number:
                job = orch.store.update_job(job.id, metadata_patch={"pacote_mensal": a["pacote_mensal"]}) or job
            if job.batch_index:
                second.add(plan.chave)
                first = orch.store.get_job(jobs[0].id)
                if first and (first.metadata or {}).get("guia_da_equipe"):
                    note(plan, "ja_tem_guia", "A equipe já cuidou da primeira guia deste atendimento; a segunda também fica com ela.")
                    continue
                if not first or not (first.status in finished or first.status == GuideJobStatus.IN_ANALYSIS):
                    note(plan, "pessoa", "Não pedi a segunda guia: ela só vai depois que a primeira sair.")
                    continue
            if job.status in finished and not job.metadata.get("pendencias"):
                team = "ja_tem_guia" if job.metadata.get("guia_da_equipe") else "autorizada"
                note(plan, team, f"A guia já está pronta: nº {job.guide_number}. Não pedi outra.", job.guide_number or "")
                continue
            login = orch._portal_credentials(job.portal_key)["username"] or (
                job.portal_key in ("saude_caixa", "benner_conecta_amhp") and orch._portal_credentials("amhp")["username"]
            )
            if not login:
                note(plan, "sem_login", "Não pedi a guia: falta o login do portal deste convênio no arquivo .env.")
                continue
            # A segunda guia não olha "Códigos e Guia": lá está a primeira. O histórico do GDF é que evita pedir de novo.
            if not plan.guia and not job.batch_index and not job.guide_number and not job.metadata.get("portal_sent_at"):
                try:
                    known = await IgutRecords(page).guide(a["appointment_id"])
                except (OrderPreparationError, PlaywrightError) as exc:
                    note(plan, "pessoa", f"Não pedi a guia: {why(exc)}")
                    continue
                # A equipe às vezes lança só as datas: também é guia que já existe. A carteirinha sozinha não é guia.
                if tem_guia(known):
                    what = f"a guia nº {known['numero']}" if known["numero"] else "uma guia sem número"
                    dates = ", ".join(f"{label} {known[k]}" for k, label in (("autorizada_em", "autorizada em"), ("validade", "validade")) if known[k])
                    late = ""
                    day = date.fromisoformat(a["date"][:10])
                    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", known["validade"]):
                        if datetime.strptime(known["validade"], "%d/%m/%Y").date() < day:
                            late = " Ela vence antes do atendimento: a equipe decide se pede outra."
                    elif re.fullmatch(r"\d{2}/\d{2}/\d{4}", known["autorizada_em"]):
                        # Guia sem validade (a de consulta): a de exame do GDF vale 60 dias; mais velha que isso é de outra marcação.
                        if (day - datetime.strptime(known["autorizada_em"], "%d/%m/%Y").date()).days > 60:
                            late = " Ela foi autorizada há mais de 60 dias do atendimento: a equipe decide se pede outra."
                    confirmed = renew is True or (isinstance(renew, set) and plan.chave in renew)
                    if known["numero"] and not late and job.portal_key == "gdf_saude":
                        # Guia que a equipe já pediu: confere no portal se é desta paciente e deste procedimento e guarda no Drive.
                        # Não pede outra e não lança de novo no iGUT, que já tem a guia.
                        orch.store.update_job(job.id, metadata_patch={"existing_authorization": known["numero"], "guia_da_equipe": True},
                                              procedure_codes=plan.codigos if plan.codigos and not job.procedure_codes else None)
                        [made] = await orch.process_jobs([job.id], headless_override=not visible, skip_igut_close=True)
                        if made["status"] in finished:
                            note(plan, "ja_tem_guia", f"Guia da equipe nº {known['numero']} conferida no GDF e guardada no Drive. Não pedi outra.", known["numero"])
                        elif made["status"] == GuideJobStatus.IN_ANALYSIS:
                            note(plan, "em_analise", f"A guia da equipe nº {known['numero']} está em análise no GDF. O programa só acompanha.", known["numero"])
                        elif made["status"] == GuideJobStatus.DENIED:
                            note(plan, "negada", f"NEGADA: a guia da equipe nº {known['numero']} foi negada no GDF.", known["numero"])
                        else:
                            # Divergência: o número não fica no atendimento; quando a equipe corrigir o iGUT, lê de novo.
                            orch.store.update_job(job.id, metadata_patch={"existing_authorization": "", "guia_da_equipe": False})
                            note(plan, "pessoa", f"PRECISA DE ALGUÉM: {made['denial_reason'] or 'não deu para conferir a guia da equipe.'}", known["numero"])
                        continue
                    if not (confirmed and late):
                        situacao = "guia_velha" if late else "ja_tem_guia"
                        note(plan, situacao, f"O iGUT já tem {what} neste atendimento{f' ({dates})' if dates else ''}. Não pedi outra.{late}", known["numero"])
                        continue
                    print(f"  A guia que estava no iGUT é velha ({dates}). Como foi confirmado, peço uma nova.")
                elif autorizado_na_agenda(a):
                    # Caso real (auditoria de 28/12/2026): "Autorizado" na agenda sem número no iGUT. Pedir de novo duplicaria.
                    note(plan, "pessoa", SEM_GUIA_NO_IGUT)
                    continue
            [made] = await orch.process_jobs([job.id], headless_override=not visible)  # um erro aqui não para a lista
            number = f"nº {made['guide_number']}" if made["guide_number"] else "ainda sem número"
            guide = str(made.get("guide_number") or "")
            if made["status"] in finished:
                pending = (made.get("metadata") or {}).get("pendencias") or []
                note(plan, "autorizada", f"GUIA AUTORIZADA: {number} | senha {made['auth_password'] or '-'} | validade {made['validity_date'] or '-'}", guide)
                for item in pending or ["Tudo guardado: PDF no Drive e guia lançada no iGUT."]:
                    print(f"    {item}")
                if from_photo and (made.get("metadata") or {}).get("carteirinha_confirmada") == from_photo:
                    if orch.order_catalog and (orch.order_catalog.data.get("carteirinhas") or {}).get("gravar_no_cadastro"):
                        saved, why_card = await save_card(page, str(a["patient"].get("id") or ""), a["insurance"]["name"], from_photo)
                    else:
                        saved, why_card = False, f"O convênio reconheceu a carteirinha da foto (final {from_photo[-4:]}). Digite o número no cadastro da paciente."
                    print(f"    {why_card}")
                    if not saved:
                        pending = [*pending, why_card]
                if pending:
                    results[plan.chave]["pendencias"] = " ".join(pending)
            elif made["status"] == GuideJobStatus.IN_ANALYSIS:
                note(plan, "em_analise", f"EM ANÁLISE no convênio: {number}. O programa só acompanha; não pede outra.", guide)
            elif made["status"] == GuideJobStatus.DENIED:
                note(plan, "negada", f"NEGADA: {made['denial_reason']}", guide)
            else:
                note(plan, "pessoa", f"PRECISA DE ALGUÉM: {made['denial_reason'] or 'a guia não foi concluída.'}", guide)
    return results


# ---------------------------------------------------------------------- simulação do dia


async def simulate(
    browser: Any, settings: AppSettings, unidade: str, plans: list[OrderPlan], *, out: dict[str, tuple[str, str]] | None = None
) -> dict[str, int]:
    """O que o programa faria com cada atendimento do dia. Só lê: nada é salvo no iGUT nem enviado ao convênio.

    `out` recebe, por pedido, o grupo e a explicação.
    """
    page = await igut_page(browser, settings, refuse)
    records = IgutRecords(page)
    router = PortalRouter(load_tenant_pack(settings.tenant_slug))
    orch = GuideOrchestrator(settings)
    groups: dict[str, list[str]] = {}
    for plan in plans:
        a = plan.appointment
        head = f"{a.get('time', '')} {a['patient']['name']} | {a['appointment_type']}{GUIAS[plan.guia]} | {a['insurance']['name']}"

        def put(group: str, why_: str, chave: str = plan.chave) -> None:
            groups.setdefault(group, []).append(f"{head}\n    {why_}")
            if out is not None:
                out[chave] = (group, why_)

        if a.get("coberto_por"):
            put("NA GUIA DO MÊS", a["coberto_por"])
            continue
        if orch.order_catalog and (why_not := orch.order_catalog.no_guide(a)):
            put("NÃO PEDE GUIA", why_not)
            continue
        if plan.decisao == CONFERIR:
            # Mesmo sem saber qual pedido fazer: se a equipe já lançou a guia no iGUT, não há nada para uma pessoa fazer.
            try:
                known = await records.guide(str(a["appointment_id"]))
            except (OrderPreparationError, PlaywrightError):
                known = {}
            if tem_guia(known):
                put("JÁ TEM GUIA", f"Guia {known['numero'] or 'sem número'} de {known['autorizada_em'] or '?'} em Códigos e Guia, no iGUT. Não pede outra.")
            elif autorizado_na_agenda(a):
                put("PARA UMA PESSOA", SEM_GUIA_NO_IGUT)
            else:
                put("PARA UMA PESSOA", plan.motivo)
            continue
        route = router.resolve(a["insurance"]["name"], a["professional"].get("specialty") or "", a["appointment_type"], a.get("explicit_tuss_codes"))
        if route is None:
            put("SEM AUTORIZAÇÃO", "O convênio não tem portal no sistema.")
            continue
        try:
            if not plan.guia:
                known = await records.guide(str(a["appointment_id"]))
                if not tem_guia(known) and autorizado_na_agenda(a):
                    put("PARA UMA PESSOA", SEM_GUIA_NO_IGUT)
                    continue
                if tem_guia(known):
                    day = date.fromisoformat(a["date"][:10])
                    valid = known["validade"]
                    old = bool(re.fullmatch(r"\d{2}/\d{2}/\d{4}", valid) and datetime.strptime(valid, "%d/%m/%Y").date() < day)
                    put("GUIA VENCIDA" if old else "JÁ TEM GUIA", f"Guia {known['numero'] or 'sem número'} de {known['autorizada_em'] or '?'}"
                        + (f", válida até {valid}" if valid else "") + (". A equipe confirma se pede outra." if old else ". Não pede outra."))
                    continue
            todo: list[str] = []
            if plan.decisao == PREPARAR:
                # A mesma escolha da autorização (order_codes): o código da consulta não serve para exame nem terapia.
                rows = [] if plan.codigos else await records.codes(str(a["appointment_id"]), linked=plan.guia == "exame")
                codes = plan.codigos or await with_extra_codes(records, plan, list(dict.fromkeys(code for code, _ in useful_codes(rows, router, plan))))
                if not codes:
                    so_consulta = [f"{code} ({name})" for code, name in rows]
                    put("PARA UMA PESSOA", f"{plan.resumo()}: sem o código do exame em Códigos, no iGUT."
                        + (f" Lá só está {', '.join(so_consulta)}, que é de consulta e não serve para esta guia." if so_consulta else ""))
                    continue
                parts = router.split_guides(route.portal_key, codes)
                if len(codes) > route.max_items_per_guide and not parts:
                    put("PARA UMA PESSOA", f"São {len(codes)} códigos, e {route.display_name} aceita até {route.max_items_per_guide} por guia.")
                    continue
                qty = await records.quantities(str(a["appointment_id"])) if route.portal_key in COM_QUANTIDADE else {}
                shown = lambda part: ", ".join(f"{c} x{qty[c]}" if qty.get(c, 1) > 1 else c for c in part)  # noqa: E731
                # A mesma checagem da lista aprovada (use_existing, sozinho): o PDF assinado tem de ser deste pedido,
                # sem dúvida. Ter um relatório qualquer no prontuário não basta (caso real: 04/01/2027, nutrição).
                made = {"pdf", "pedido"} & load_done().get(plan.chave, {}).keys()
                unsure = ""
                if not made:
                    async for order, check, _pdf in signed_orders(page, settings, plan):
                        if not check.duvidas:
                            made = True
                            break
                        unsure = unsure or f"Já há um pedido de {order.data:%d/%m/%Y} parecido, mas com dúvida: {' '.join(check.duvidas)}"
                if not made and unsure:  # a lista aprovada também para aqui: nem usa nem faz outro por cima
                    put("PARA UMA PESSOA", unsure)
                    continue
                todo.append("usa o pedido que já existe" if made else f"faz o pedido ({plan.resumo()}, CID {', '.join(plan.cids)})")
                if parts:
                    todo.append(f"pede {len(parts)} guias, divididas como a equipe faz: " + "; ".join(shown(p) for p in parts))
                else:
                    pacote = a.get("pacote_mensal")
                    todo.append(f"pede a guia do mês com {pacote['sessoes']} sessões ({pacote['dias']}), "
                                + (f"com os códigos da última guia de {pacote.get('nome', 'terapia').lower()} da paciente no portal" if pacote.get("copiar_da_ultima", True)
                                   else f"com o código {', '.join(codes)}") + " (se o portal já tiver a guia do mês, só a acompanha)" if pacote
                                else f"pede a guia com o código {shown(codes)}")
            else:
                todo.append(f"pede a guia {', '.join(route.procedure_codes) or 'da consulta'}, sem pedido médico")
            card = await records.card(plan)
            if not card[0]:
                photo = await photo_card(page, plan)
                todo.append(f"usa a carteirinha lida na foto dos arquivos (final {photo.numero[-4:]}) e, com a guia autorizada, grava no cadastro"
                            if photo.numero else f"FALTA a carteirinha no agendamento e no cadastro. {photo.motivo}")
            # O Saúde Caixa e o Benner Conecta abrem pelo portal da AMHP, com o login dela.
            login = orch._portal_credentials(route.portal_key)["username"] or (
                route.portal_key in ("saude_caixa", "benner_conecta_amhp") and orch._portal_credentials("amhp")["username"]
            )
            if not login:
                put("SEM LOGIN DO PORTAL", f"{route.display_name}: falta o login no arquivo .env. Faria: {'; '.join(todo)}.")
                continue
            put("O PROGRAMA FARIA", "; ".join(todo) + ".")
        except (OrderPreparationError, PlaywrightError) as exc:
            put("PARA UMA PESSOA", why(exc))
    for title in ("O PROGRAMA FARIA", "GUIA VENCIDA", "JÁ TEM GUIA", "SEM LOGIN DO PORTAL", "PARA UMA PESSOA", "SEM AUTORIZAÇÃO", "NÃO PEDE GUIA"):
        if groups.get(title):
            print(f"\n=== {title}: {len(groups[title])} ===")
            for line in groups[title]:
                print(f"- {line}")
    counts = {k: len(v) for k, v in groups.items()}
    print("\nSIMULAÇÃO: nada foi salvo nem enviado. " + " | ".join(f"{k}: {v}" for k, v in counts.items()))
    return counts


async def prepare_all(settings: AppSettings, unidade: str, plans: list[OrderPlan], run: Callable[..., Awaitable[Any]]) -> None:
    if not cdp_ready():
        profile = ROOT / "data" / "igut_chrome_profile"
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([
            find_browser(), f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--start-maximized",
            # Sem isto, o Chrome economiza quando outra janela fica por cima, e o programa perde cliques.
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
            settings.igut_web_url,
        ])
        for _ in range(60):
            if cdp_ready():
                break
            await asyncio.sleep(0.5)
        else:
            raise SystemExit("O Chrome não abriu.")

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        await run(browser, settings, unidade, plans)


def parse_day(text: str) -> str:
    for pattern in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), pattern).date().isoformat()
        except ValueError:
            continue
    raise argparse.ArgumentTypeError("escreva a data como DD/MM/AAAA")


async def learned_codes(settings: AppSettings, plans: list[OrderPlan]) -> None:
    """Exame sem código em "Códigos": usa o código que a equipe sempre lançou nas guias anteriores do mesmo exame e convênio
    (data/codigos_aprendidos.json, feito por scripts/aprender_codigos.py) ou o da regra (fill_codes). Sem nenhum, para."""
    from scripts.aprender_codigos import carregar

    tabela = carregar()
    catalog = MedicalOrderCatalog.load(ROOT / "tenants" / settings.tenant_slug / "medical_orders.json")
    todo = [p for p in plans if p.decisao == PREPARAR and not p.guia and not p.codigos]
    if not todo or not cdp_ready():
        return
    router = PortalRouter(load_tenant_pack(settings.tenant_slug))
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        page = igut_tab([p for p in browser.contexts[0].pages if "login" not in p.url], AppSettings.load().igut_web_url)
        if page is None:
            return
        for plan in todo:
            await fill_codes(IgutRecords(page), catalog, tabela, router, plan)


async def fill_codes(records: Any, catalog: MedicalOrderCatalog, tabela: dict[str, Any], router: PortalRouter, plan: OrderPlan) -> None:
    """Pedido sem código em "Códigos e Guia": o código aprendido com as guias da equipe ou, sem ele, o da regra (campo tuss),
    se o convênio aceita. Se a equipe já lançou um código, nada muda: vale o dela."""
    from scripts.aprender_codigos import codigo_aprendido

    try:
        rows = await records.codes(str(plan.appointment["appointment_id"]))
    except (OrderPreparationError, PlaywrightError):
        return
    if any(c not in router.consult_codes | router.separate_codes and not n.upper().startswith("CONSULTA") for c, n in rows):
        return  # a equipe já lançou o código: vale o dela
    codes, why_ = codigo_aprendido(tabela, plan.appointment["insurance"]["name"], plan.resumo()) if tabela.get("exames") else ([], "")
    if codes:
        plan.codigos = codes
        plan.avisos.append(why_)
        return
    main, extra = catalog.default_codes(plan)
    if not main:
        return
    try:
        accepted = await records.accepted(
            str(plan.appointment["appointment_id"]), [*main, *extra], catalog.table(plan.appointment["insurance"]["name"]))
    except (OrderPreparationError, PlaywrightError):
        return
    if all(c in accepted for c in main):
        plan.codigos = [*main, *(c for c in extra if c in accepted)]
        plan.avisos.append(f"Sem código em Códigos e Guia: vai {', '.join(plan.codigos)}, o que a equipe usa para este exame "
                           "(histórico do GDF) e que o convênio aceita. Se a equipe lançar outro código, vale o dela.")


async def monthly_packages(api: IgutApiConnector, catalog: MedicalOrderCatalog, plans: list[OrderPlan]) -> None:
    """Fisioterapia no GDF: uma guia por mês, com todas as sessões da paciente no mês (como a equipe faz).

    A guia vai com a primeira sessão do mês; as outras sessões só mostram que estão nela. Sem a agenda da paciente,
    a sessão fica para uma pessoa: nunca pede uma guia por sessão.
    """
    packs = catalog.data.get("pacotes_mensais") or ([catalog.data["pacote_mensal"]] if catalog.data.get("pacote_mensal") else [])
    for plan in plans:
        a = plan.appointment
        pack = next((p for p in packs if plan.decisao == PREPARAR and set(plan.regras) & set(p.get("regras", []))
                     and any(c in normalize_text(a["insurance"]["name"]) for c in p.get("convenios", []))), None)
        if pack is None:
            continue
        nome = pack.get("nome", "Terapia")
        month = str(a.get("date") or "")[:7]
        try:
            mine = await api.list_appointments_by_patient(patient_id=a["patient"]["id"])
        except Exception as exc:  # noqa: BLE001 - sem a agenda da paciente não dá para contar as sessões
            plan.decisao, plan.motivo = CONFERIR, f"{nome}: não consegui ler as sessões da paciente no mês ({why(exc)})."
            continue
        same = {str(o["appointment_id"]): o for o in mine if str(o.get("date") or "")[:7] == month
                and any(set(p.regras) & set(pack["regras"]) for p in catalog.orders(o) if p.decisao == PREPARAR)}
        same.setdefault(str(a["appointment_id"]), a)
        sessions = sorted(same.values(), key=lambda o: (str(o.get("date")), str(o.get("time"))))
        dias = ", ".join(f"{date.fromisoformat(str(o['date'])[:10]):%d/%m}" for o in sessions)
        # A guia vai com a primeira sessão de hoje em diante: a de uma sessão que já passou ninguém pediria mais.
        # Se a equipe já pediu a guia do mês, o GDF mostra, e o programa só a acompanha (não envia outra).
        coming = [o for o in sessions if str(o.get("date") or "")[:10] >= date.today().isoformat()] or sessions[-1:]
        first = coming[0]
        if str(first["appointment_id"]) != str(a["appointment_id"]):
            plan.decisao = PULAR
            a["coberto_por"] = (f"{nome}: uma guia por mês. Esta sessão vai na guia de {month[5:]}/{month[:4]}, "
                                f"pedida com a sessão de {date.fromisoformat(str(first['date'])[:10]):%d/%m}. Sessões do mês: {dias}.")
            plan.motivo = a["coberto_por"]
            continue
        a["pacote_mensal"] = {"mes": month, "sessoes": len(sessions), "codigo_da_sessao": pack["codigo_da_sessao"], "dias": dias,
                              "nome": nome, "copiar_da_ultima": bool(pack.get("copiar_da_ultima"))}
        plan.codigos = list(pack["codigos"])
        origem = (f"os códigos vêm da última guia de {nome.lower()} da paciente no portal" if pack.get("copiar_da_ultima")
                  else f"código {', '.join(pack['codigos'])}, como a equipe pede")
        plan.avisos.append(f"Guia do mês ({month[5:]}/{month[:4]}): {len(sessions)} sessões ({dias}); {origem}. Se o portal já tiver a "
                           "guia do mês, nada é enviado.")


async def read_codes(catalog: MedicalOrderCatalog, appts: list[dict[str, Any]]) -> None:
    """Marcações de nome genérico ("Procedimento - Ambulatório"): o código em Códigos, no iGUT, diz o que é.

    Só lê, e só com o iGUT aberto no Chrome deste programa. Sem ele, essas marcações ficam em CONFERIR.
    """
    if not appts or not cdp_ready():
        return
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        page = igut_tab([p for p in browser.contexts[0].pages if "login" not in p.url], AppSettings.load().igut_web_url)
        if page is None:
            return
        for appt in appts:
            appointment_id = str(appt.get("appointment_id") or "")
            if not appointment_id.isdigit():
                continue
            try:
                # Tipos secundários e anotação do agendamento: completam o que o tipo não diz.
                extra = await page.evaluate(
                    """async id => { const r = await fetch('/consultas/agendada/' + id); if (r.url.includes('login')) return null;
                        const c = ((await r.json()).Consulta) || {}; return [c.TIPOsecundarios || '', c.confirmadopor || '']; }""",
                    appointment_id,
                )
                if extra:
                    appt["tipos_secundarios"] = [t.strip() for t in extra[0].split("|") if t.strip()]
                    appt["anotacao"] = " ".join(extra[1].split())
                # Tipo genérico, ou tipo que o catálogo não reconhece: os códigos em Códigos e Guia dizem o exame.
                if (catalog.generic(appt) and not catalog._extras(appt)) or catalog.plan(appt).decisao == CONFERIR:
                    rows = await IgutRecords(page).codes(appointment_id)
                    appt["igut_codes"] = [code for code, _ in rows]
                    appt["igut_nomes"] = {code: name for code, name in rows}
                    if rows:
                        appt["igut_qtd"] = await IgutRecords(page).quantities(appointment_id)
            except (OrderPreparationError, PlaywrightError, ValueError):
                continue


async def main() -> None:
    parser = argparse.ArgumentParser(description="Prepara pedidos médicos no iGUT (o médico assina ou aprova a lista do dia).")
    parser.add_argument(
        "--data", type=parse_day, default=(date.today() + timedelta(days=1)).isoformat(), help="DD/MM/AAAA (padrão: amanhã)"
    )
    parser.add_argument("--medico-id", action="append")
    parser.add_argument("--cpf", default="")
    parser.add_argument("--incluir-particular", action="store_true", help="Para o paciente de teste; exige --cpf.")
    parser.add_argument("--preparar", action="store_true", help="Preenche no iGUT (sem isso, só lista).")
    parser.add_argument(
        "--aprovar-lista", action="store_true", help="O médico aprova a lista do dia e o programa salva e finaliza sozinho."
    )
    parser.add_argument("--atendimento", default="", help="Só este atendimento (número do agendamento no iGUT).")
    parser.add_argument("--autorizar", action="store_true", help="Depois do pedido no Drive, pede a guia ao convênio.")
    parser.add_argument("--mostrar-portal", action="store_true", help="Mostra a janela do portal do convênio enquanto trabalha.")
    parser.add_argument("--simular", action="store_true", help="Mostra o que faria com cada atendimento do dia, só lendo. Nada é gravado.")
    parser.add_argument(
        "--pedir-nova-guia", action="store_true", help="Com --atendimento: a guia do iGUT venceu antes do atendimento e a equipe confirmou que precisa de outra."
    )
    args = parser.parse_args()
    if args.aprovar_lista and not (args.cpf or args.atendimento):
        parser.error("--aprovar-lista ainda está em teste: por enquanto, só com o --cpf do cadastro de teste ou com um --atendimento por vez.")
    if args.autorizar and not (args.cpf or args.atendimento):
        parser.error("--autorizar ainda está em teste: por enquanto, só com um --atendimento por vez.")
    if args.pedir_nova_guia and not (args.atendimento and args.autorizar):
        parser.error("--pedir-nova-guia vale só para um --atendimento, com --autorizar.")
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
    if args.atendimento:
        appts = [a for a in appts if str(a["appointment_id"]) == args.atendimento]
        if not appts:
            raise SystemExit(f"O atendimento {args.atendimento} não está na agenda de {date.fromisoformat(args.data):%d/%m/%Y}.")
    await read_codes(catalog, appts)
    plans = catalog.plan_agenda(appts, incluir_particular=args.incluir_particular)
    print(f"Agenda de {date.fromisoformat(args.data):%d/%m/%Y}: {len(appts)} atendimento(s).")
    done = load_done()
    if args.simular:
        wanted = [p for p in plans if "PARTICULAR" not in normalize_text(p.appointment["insurance"]["name"]) or args.incluir_particular]
        print(f"Particulares, sem autorização: {len(plans) - len(wanted)}.")
        await prepare_all(settings, catalog.data["unidade_padrao"], wanted, simulate)
        return
    show(plans, done, PortalRouter(load_tenant_pack(settings.tenant_slug)))
    waiting = [
        p for p in waiting_pdf(done)
        if (not args.cpf or normalize_cpf_digits(p.appointment["patient"]["cpf"]) == normalize_cpf_digits(args.cpf))
        and args.atendimento in ("", str(p.appointment["appointment_id"]))
    ]
    if waiting:
        print(f"\n=== ASSINADO, MAS FALTA O PDF NO DRIVE: {len(waiting)} ===")
    for p in waiting:
        print(f"- {date.fromisoformat(p.appointment['date'][:10]):%d/%m/%Y} {p.appointment['patient']['name']} | {p.resumo()}")

    # A coleta que a agenda não diz só existe na lista aprovada: é lá que o médico diz quem vai ter.
    maybe = catalog.possible_coletas(appts, incluir_particular=args.incluir_particular) if args.aprovar_lista else []
    todo = waiting + [
        p for p in plans + maybe
        if p.decisao == PREPARAR and not {"pdf", "pedido"} & done.get(p.chave, {}).keys() and not autorizado_na_agenda(p.appointment)
    ]
    start = args.preparar or args.aprovar_lista
    if start and todo:
        await prepare_all(settings, catalog.data["unidade_padrao"], todo, run_list if args.aprovar_lista else run_orders)
    elif start:
        print("\nNada novo para preparar.")
    if args.autorizar:
        # O registro da guia no iGUT usa esta mesma janela do Chrome.
        os.environ.setdefault("IGUT_CDP_URL", f"http://127.0.0.1:{DEBUG_PORT}")
        chosen = [p for p in plans if p.decisao == PREPARAR or (args.atendimento and p.decisao == PULAR)]
        await prepare_all(settings, catalog.data["unidade_padrao"], chosen, functools.partial(authorize, visible=args.mostrar_portal, renew=args.pedir_nova_guia))


if __name__ == "__main__":
    asyncio.run(main())
