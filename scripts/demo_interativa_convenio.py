r"""DEMO INTERATIVA — Emissão de Guia por Convênio + Data + Especialidade (iGUT + Drive + Portal Real)

Fluxo interativo (chamado pelo .bat):
  1. Escolher o Convênio (Saúde Caixa, Postal Saúde, Plan-Assiste, Amil, INAS, AMHP, etc.)
  2. Informar a Data (DD/MM/AAAA ou AAAA-MM-DD; opcionalmente intervalo)
  3. Opcionalmente filtrar por Especialidade
  4. Listar as pacientes agendadas no iGUT (mostrando quem precisa ou não de pedido médico pela regra da Grazi)
  5. Escolher a paciente e o motor (Agente IA OpenAI ao vivo ou Conector Determinístico Benner WES)
  6. Abrir o Chromium VISÍVEL na tela acompanhando toda a execução ao vivo!

Também pode ser chamado direto por linha de comando para testes rápidos:
  .venv\Scripts\python.exe scripts\demo_interativa_convenio.py \
      --convenio "SAUDE CAIXA" --data 2026-12-16 --paciente "ANNA BEATRIZ PEREIRA GOMES" \
      --carteirinha "01013854330011-59" --motor openai --auto
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENV_FILE = ROOT / "tenants" / "nova-gesta" / ".env"
load_dotenv(ENV_FILE, override=True)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from core.config.settings import AppSettings, load_tenant_pack  # noqa: E402
from core.connectors.benner_wes import BennerWesConnector  # noqa: E402
from core.connectors.google_drive import GoogleDriveConnector  # noqa: E402
from core.connectors.igut_api import IgutApiConnector  # noqa: E402
from core.domain.medical_order_policy import MedicalOrderPolicy  # noqa: E402
from core.orchestrator.runner import GuideOrchestrator  # noqa: E402

CONVENIO_PRESETS = [
    ("SAUDE CAIXA", "Saúde Caixa (Benner WES via AMHP) [Validado]"),
    ("INAS - GDF", "INAS — GDF Saúde (Maida Health) [Consultas sem pedido]"),
]


def _norm(text: str | None) -> str:
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.upper().strip().split())


def _parse_date_br_or_iso(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return datetime.now().strftime("%Y-%m-%d")
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"Data inválida: '{raw}'. Use DD/MM/AAAA ou AAAA-MM-DD.")


def _format_br(date_iso: str) -> str:
    try:
        return datetime.strptime(date_iso[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        return date_iso


def _build_saude_caixa_goal(
    *,
    patient_name: str,
    doctor_name: str,
    doctor_crm: str,
    doctor_cbo: str,
    specialty: str,
    date_br: str,
    time_hhmm: str,
    tuss_codes: list[str],
    guide_type: str,
) -> str:
    tuss_str = ", ".join(tuss_codes or ["10101012"])
    cbo_val = doctor_cbo or "225250"
    return f"""
Você está operando o Portal do Associado AMHP para emitir uma guia de autorização
no convênio SAÚDE CAIXA (Benner WES), a pedido da Clínica Nova Gesta.

DADOS DA TAREFA (use os placeholders; NÃO invente dados):
- Paciente: {{{{PATIENT_NAME}}}}  ({patient_name})
- CPF: {{{{PATIENT_CPF}}}}
- Carteirinha: {{{{PATIENT_CARD}}}}  (use sem pontuação se o portal pedir só números)
- Convênio: SAÚDE CAIXA
- Atendimento: {guide_type} em {date_br} às {time_hhmm}
- Profissional: {doctor_name} | CRM: {doctor_crm or 'conforme cadastro'} | CBO: {cbo_val} | Especialidade: {specialty or 'Consulta'}
- Procedimento/TUSS: {tuss_str}
- Unidade: Unidade Asa Norte (AMHPDF), endereço ASA SUL
- Pedido médico: NÃO anexar se for consulta sem exigência de pedido pela política da clínica.

CAMINHO ESPERADO:
1. Se aparecer a tela de login do Portal do Associado AMHP, autentique com as credenciais locais fornecidas pelo sistema.
2. Abra Faturamento > Convênios > SAÚDE CAIXA.
3. Clique no cartão AUTORIZAÇÕES e depois em "Entrar no portal".
4. No Benner WES (credenciadosaude.caixa.gov.br), abra o menu superior SP-SADT > Solicitação.
5. Na Guia de solicitação SADT, abra a lupa de Beneficiário e pesquise pela carteirinha {{{{PATIENT_CARD}}}} (só dígitos).
   - REGRA IMPORTANTE DE FALLBACK: Se o portal Saúde Caixa NÃO encontrar nenhum beneficiário pelo código da carteirinha, pesquise pelo NOME COMPLETO {{{{PATIENT_NAME}}}} no campo de busca do popup e selecione o beneficiário correspondente (evite homônimos).
6. Confira os prestadores: Solicitante, Local de execução e Executante = AMHPDF; endereço do executor = ASA SUL; CBO do solicitante = {cbo_val}; Tipo de atendimento = Consulta; CID = Z00.0 (se obrigatório).
7. Clique em Salvar para gravar o cabeçalho.
8. Clique em "Inserir eventos". Informe: Data de Atendimento = {date_br}, Hora = {time_hhmm}, Evento/Código = {tuss_codes[0] if tuss_codes else '10101012'}, Quantidade = 1, Código tabela = 22 (TUSS). Clique em Salvar.
9. Confira a lista "Eventos Solicitados" e clique em Validar.
10. Se o portal exibir Nº da Guia / Autorização, Senha e Validade, anote e clique em Imprimir para baixar o PDF.
11. Se o portal pedir CAPTCHA, 2FA, token ou dado indisponível, PARE com action='needs_human' explicando o motivo em denial_reason.

REGRAS:
- NUNCA clique em "Esqueci", "Recuperar senha/usuário" ou "Alterar senha".
- NÃO invente CPF, carteirinha, CRM, CBO, TUSS ou datas.
- Se um campo já estiver preenchido, não repreencha.
""".strip()


def _convenio_matches(convenio_filter: str, ins_name: str) -> bool:
    conv_norm = _norm(convenio_filter)
    ins_norm = _norm(ins_name)
    if not ins_norm or "PARTICULAR" in ins_norm:
        return False
    if not conv_norm or conv_norm == "TODOS":
        return True
    if "GDF" in conv_norm or "INAS" in conv_norm:
        return "GDF" in ins_norm or "INAS" in ins_norm
    return conv_norm in ins_norm


async def _fetch_appointments_for_demo(
    api: IgutApiConnector,
    date_start: str,
    date_end: str,
    convenio_filter: str,
    especialidade_hint: str = "",
) -> list[dict[str, Any]]:
    """Busca agendamentos no iGUT na janela informada e filtra por convênio.

    Se o usuário de API não tiver permissão global sem medico_id, consulta
    automaticamente GET /v2/callcenters/profissionais e agrega em paralelo.
    """
    raw = await api.list_scheduled_appointments(date_start, date_end)

    if not raw:
        try:
            prof_resp = await api._request("GET", "/v2/callcenters/profissionais")
            prof_list = prof_resp.get("data") if isinstance(prof_resp, dict) else []
            if not isinstance(prof_list, list):
                prof_list = []

            esp_norm = _norm(especialidade_hint)
            medico_ids: list[str] = []
            for p in prof_list:
                prof_obj = p.get("Profissional") if isinstance(p, dict) and "Profissional" in p else p
                if not isinstance(prof_obj, dict):
                    continue
                pid = str(prof_obj.get("id") or "").strip()
                pname = str(prof_obj.get("nome") or "")
                pspec = str(prof_obj.get("especialidade") or "")
                if not pid or pid == "36564" or "TESTE" in _norm(pname) or "FICTICIO" in _norm(pname):
                    continue
                if esp_norm and esp_norm not in _norm(pspec):
                    continue
                if pid not in medico_ids:
                    medico_ids.append(pid)

            sem = asyncio.Semaphore(8)

            async def _fetch_one(mid: str) -> list[dict[str, Any]]:
                async with sem:
                    try:
                        return await api.list_scheduled_appointments(date_start, date_end, medico_id=mid)
                    except Exception:
                        return []

            batches = await asyncio.gather(*(_fetch_one(mid) for mid in medico_ids))
            seen_ids: set[str] = set()
            for batch in batches:
                for item in batch:
                    aid = str(item.get("appointment_id") or "")
                    if aid and aid not in seen_ids:
                        seen_ids.add(aid)
                        raw.append(item)
        except Exception as exc:
            logging.getLogger(__name__).warning("Falha ao agregar agenda por profissional: %s", exc)

    conv_norm = _norm(convenio_filter)
    out: list[dict[str, Any]] = []
    for a in raw:
        a_date = str(a.get("date") or "")
        if a_date and (a_date < date_start or a_date > date_end):
            continue
        ins_name = str((a.get("insurance") or {}).get("name") or "")
        appt_type_norm = _norm(a.get("appointment_type"))
        if "TRIAGEM" in appt_type_norm:
            continue
        if not _convenio_matches(convenio_filter, ins_name):
            continue
        out.append(a)
    out.sort(key=lambda x: (x.get("date") or "", x.get("time") or "", (x.get("patient") or {}).get("name") or ""))
    return out


async def main() -> int:
    parser = argparse.ArgumentParser(description="Demo interativa de emissão de guias por convênio, data e especialidade")
    parser.add_argument("--convenio", default="", help="Filtro de convênio (ex: SAUDE CAIXA)")
    parser.add_argument("--data", default="", help="Data inicial (DD/MM/AAAA ou AAAA-MM-DD)")
    parser.add_argument("--data-fim", default="", help="Data final opcional (DD/MM/AAAA ou AAAA-MM-DD)")
    parser.add_argument("--especialidade", default="", help="Filtro opcional de especialidade")
    parser.add_argument("--paciente", default="", help="Nome ou CPF do paciente para seleção direta")
    parser.add_argument("--carteirinha", default="", help="Sobrescreve/informa o número da carteirinha")
    parser.add_argument("--validade", default="Indeterminada", help="Validade da carteirinha para o Auditor Anti-Glosa")
    parser.add_argument("--motor", choices=["openai", "benner"], default="openai", help="openai = Agente IA OpenAI ao vivo; benner = Conector determinístico Benner WES")
    parser.add_argument("--slow-mo", type=int, default=260, help="Slow motion do Chromium em ms")
    parser.add_argument("--max-steps", type=int, default=65, help="Máximo de passos da IA OpenAI")
    parser.add_argument("--incluir-com-pedido", action="store_true", help="Inclui agendamentos que exigem pedido médico (por padrão lista apenas consultas sem pedido)")
    parser.add_argument("--sem-fechar-igut", action="store_true", help="Não abre o iGUT para anexar o PDF/fechar a guia após autorização")
    parser.add_argument("--auto", action="store_true", help="Não faz perguntas interativas (usa os parâmetros CLI)")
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
    print("  AEGIS CLINIC AUTOMATION — DEMO INTERATIVA DE EMISSÃO DE GUIAS (AO VIVO)")
    print("=" * 82)

    # 1. Escolha do convênio
    convenio = args.convenio.strip()
    if not convenio and not args.auto:
        print("\n[1/4] Escolha o convênio:")
        for idx, (_, label) in enumerate(CONVENIO_PRESETS, start=1):
            print(f"  [{idx}] {label}")
        print("  [0] Digitar outro nome de convênio")
        c_raw = input("\nEscolha o convênio [1]: ").strip() or "1"
        if c_raw == "0":
            convenio = input("  Digite o nome do convênio (ex: CASSI, BRB, AMIL): ").strip() or "SAUDE CAIXA"
        elif c_raw.isdigit() and 1 <= int(c_raw) <= len(CONVENIO_PRESETS):
            convenio = CONVENIO_PRESETS[int(c_raw) - 1][0]
        else:
            convenio = c_raw
    convenio = convenio or "SAUDE CAIXA"

    # 2. Escolha da data
    if args.data:
        date_start = _parse_date_br_or_iso(args.data)
        date_end = _parse_date_br_or_iso(args.data_fim) if args.data_fim else date_start
    elif not args.auto:
        today_br = datetime.now().strftime("%d/%m/%Y")
        print(f"\n[2/4] Informe a data da agenda no iGUT (DD/MM/AAAA ou AAAA-MM-DD):")
        print(f"      Dica: aperte ENTER para buscar hoje + próximos 7 dias (a partir de {today_br})")
        d_raw = input("Data [próximos 7 dias]: ").strip()
        if not d_raw:
            date_start = datetime.now().strftime("%Y-%m-%d")
            date_end = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
        elif " a " in d_raw.lower():
            p1, p2 = d_raw.lower().split(" a ", 1)
            date_start = _parse_date_br_or_iso(p1)
            date_end = _parse_date_br_or_iso(p2)
        else:
            date_start = _parse_date_br_or_iso(d_raw)
            date_end = date_start
    else:
        date_start = datetime.now().strftime("%Y-%m-%d")
        date_end = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")

    print(f"\nConsultando agenda no iGUT ({_format_br(date_start)} até {_format_br(date_end)} | Convênio: {convenio})...")
    appointments = await _fetch_appointments_for_demo(api, date_start, date_end, convenio)

    # Fallback: se o paciente foi passado via CLI e não veio na busca por data, tenta busca direta por paciente
    if not appointments and args.paciente:
        print(f"Nenhum agendamento no filtro de data; tentando busca direta por paciente '{args.paciente}'...")
        found_p = await api.find_patients(args.paciente)
        if found_p:
            pid = str(found_p[0].get("id") or "")
            p_appts = await api.list_appointments_by_patient(patient_id=pid)
            appointments = [
                a for a in p_appts
                if (not args.data or a.get("date") == date_start)
                and _convenio_matches(convenio, str((a.get("insurance") or {}).get("name") or ""))
            ]

    if not args.incluir_com_pedido and appointments:
        no_order = [
            a for a in appointments
            if not policy.evaluate(
                specialty=(a.get("professional") or {}).get("specialty") or "",
                appointment_type=a.get("appointment_type") or "Consulta",
                procedure_codes=a.get("explicit_tuss_codes") or [],
            ).required
        ]
        hidden_count = len(appointments) - len(no_order)
        if hidden_count > 0:
            print(f"  [Filtro clínico] {hidden_count} agendamento(s) que exigem pedido médico foram ocultados (mantendo apenas consultas sem pedido).")
        appointments = no_order

    if not appointments:
        print(f"\n[Aviso] Nenhuma consulta sem pedido médico encontrada no iGUT para {convenio} em {_format_br(date_start)}..{_format_br(date_end)}.")
        return 1

    # 3. Filtro opcional de especialidade
    especialidade = args.especialidade.strip()
    if not especialidade and not args.auto:
        specs = sorted({
            str((a.get("professional") or {}).get("specialty") or "").strip()
            for a in appointments
            if str((a.get("professional") or {}).get("specialty") or "").strip()
        })
        if specs:
            print(f"\n[3/4] Filtrar por especialidade? (OPCIONAL — aperte ENTER para listar todas)")
            for idx, sp in enumerate(specs, start=1):
                print(f"  [{idx}] {sp}")
            sp_raw = input("Especialidade [Todas]: ").strip()
            if sp_raw.isdigit() and 1 <= int(sp_raw) <= len(specs):
                especialidade = specs[int(sp_raw) - 1]
            elif sp_raw:
                especialidade = sp_raw

    if especialidade:
        sp_norm = _norm(especialidade)
        filtered = [
            a for a in appointments
            if sp_norm in _norm((a.get("professional") or {}).get("specialty"))
            or sp_norm in _norm(a.get("appointment_type"))
        ]
        if filtered:
            appointments = filtered
        else:
            print(f"[Aviso] Nenhuma paciente na especialidade '{especialidade}'; mantendo lista completa ({len(appointments)}).")

    # 4. Listar pacientes encontradas
    print(f"\n[4/4] Pacientes encontradas no iGUT ({len(appointments)}):")
    print("-" * 164)
    print(
        f"  {'#':>4} {'Data / Hora':<16} | {'Paciente':<26} | {'Carteirinha iGUT':<18} | "
        f"{'Especialidade':<14} | {'Tipo':<20} | {'Status iGUT':<18} | Pedido"
    )
    print("-" * 164)
    for idx, a in enumerate(appointments, start=1):
        pac = a.get("patient") or {}
        prof = a.get("professional") or {}
        ins = a.get("insurance") or {}
        dec = policy.evaluate(
            specialty=prof.get("specialty") or "",
            appointment_type=a.get("appointment_type") or "Consulta",
            procedure_codes=a.get("explicit_tuss_codes") or [],
        )
        tag = "[REQUER PEDIDO]" if dec.required else "[OK - Sem pedido]"
        spec_col = (prof.get("specialty") or "-")[:14]
        type_col = (a.get("appointment_type") or "Consulta")[:20]
        status_col = (a.get("status_avulso") or "(Em branco)")[:18]
        card_col = (str(a.get("card_number") or "").strip() or "(Sem cart.)")[:18]
        print(
            f"  [{idx:>2}] {_format_br(a.get('date') or '')} {(a.get('time') or '')[:5]} | "
            f"{(pac.get('name') or '')[:26]:<26} | {card_col:<18} | {spec_col:<14} | {type_col:<20} | "
            f"{status_col:<18} | {tag}"
        )
    print("-" * 164)

    chosen: dict[str, Any] | None = None
    if args.paciente:
        p_norm = _norm(args.paciente)
        p_digits = re.sub(r"\D+", "", args.paciente)
        # Prioriza consulta médica sem pedido quando o paciente tem vários slots no mesmo dia
        matches = []
        for a in appointments:
            pac = a.get("patient") or {}
            if (p_norm and p_norm in _norm(pac.get("name"))) or (p_digits and p_digits == re.sub(r"\D+", "", str(pac.get("cpf") or ""))):
                matches.append(a)
        if matches:
            non_exam = [
                m for m in matches
                if not policy.evaluate(
                    specialty=(m.get("professional") or {}).get("specialty") or "",
                    appointment_type=m.get("appointment_type") or "Consulta",
                ).required
            ]
            chosen = non_exam[0] if non_exam else matches[0]

    while True:
        if not chosen:
            if args.auto:
                chosen = appointments[0]
            else:
                sel_raw = input("\nDigite o número da paciente para rodar a demonstração [1] (ou 'S' para sair): ").strip() or "1"
                if sel_raw.upper() in ("S", "SAIR", "Q", "QUIT"):
                    print("Execução cancelada pelo usuário.")
                    return 0
                if not sel_raw.isdigit():
                    print(f"  [!] Valor inválido '{sel_raw}'. Digite um número entre 1 e {len(appointments)}.")
                    continue
                sel_idx = max(1, min(int(sel_raw), len(appointments)))
                chosen = appointments[sel_idx - 1]

        pac = chosen.get("patient") or {}
        prof = chosen.get("professional") or {}
        ins = chosen.get("insurance") or {}
        patient_name = str(pac.get("name") or "")
        patient_cpf = str(pac.get("cpf") or "")
        card_number = args.carteirinha.strip() or str(chosen.get("card_number") or "").strip()

        if card_number:
            print(f"  [iGUT] Carteirinha encontrada no cadastro do iGUT: {card_number}")

        # Tenta complementar carteirinha no Google Drive se estiver vazia no iGUT
        if not card_number:
            try:
                drive = GoogleDriveConnector(settings)
                if drive.is_configured():
                    cpf_digits = re.sub(r"\D+", "", patient_cpf)
                    q = f"'{settings.google_drive_root_folder_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
                    folders = await drive._list_files(q)
                    for f in folders:
                        fname_norm = _norm(f.get("name"))
                        if (cpf_digits and cpf_digits in re.sub(r"\D+", "", f.get("name") or "")) or (_norm(patient_name) and _norm(patient_name) in fname_norm):
                            dossier = await drive.read_patient_dossier(f["id"])
                            conv_d = dossier.get("convenio_atual") or {}
                            card_number = str(conv_d.get("numero_carteirinha") or conv_d.get("numeroCarteirinha") or "").strip()
                            if card_number:
                                print(f"  [Google Drive] Carteirinha recuperada automaticamente: {card_number}")
                                break
            except Exception as exc:
                print(f"  [Aviso] Falha ao checar carteirinha no Drive: {exc}")
                if "oauth2.googleapis.com/token" in str(exc):
                    print("  [Dica] O token OAuth do Google Drive expirou (modo Teste = 7 dias). Rode scripts\\renovar_google_oauth.bat para renovar.")

        if not card_number and not args.auto:
            print(f"  [!] Carteirinha de {patient_name} não encontrada nem no iGUT nem no Google Drive.")
            resp_card = input(
                "  Digite a carteirinha manualmente, 'V' para VOLTAR e escolher outra paciente, ou ENTER para fallback por nome: "
            ).strip()
            if resp_card.upper() in ("V", "VOLTAR"):
                chosen = None
                continue
            card_number = resp_card
        break

    motor = args.motor

    is_gdf = "GDF" in _norm(ins.get("name")) or "INAS" in _norm(ins.get("name"))
    motor_label = (
        "MaidaGdfConnector (GDF Saúde)"
        if is_gdf
        else ("OpenAI (" + settings.openai_model + ")" if motor == "openai" else "BennerWesConnector")
    )

    print("\n" + "=" * 82)
    print("  INICIANDO DEMONSTRAÇÃO AO VIVO")
    print("=" * 82)
    print(f"  Paciente      : {patient_name} (CPF: {patient_cpf or '-'})")
    print(f"  Convênio      : {ins.get('name')} | Carteirinha: {card_number or '(fallback por nome)'}")
    print(f"  Consulta iGUT : #{chosen.get('appointment_id')} — {_format_br(chosen.get('date') or '')} {(chosen.get('time') or '')[:5]}")
    print(f"  Profissional  : {prof.get('name')} ({prof.get('specialty') or '-'})")
    print(f"  Motor         : {motor_label}")
    print("=" * 82 + "\n")

    if motor == "benner" and "CAIXA" in _norm(ins.get("name")):
        if policy.evaluate(
            specialty=prof.get("specialty") or "",
            appointment_type=chosen.get("appointment_type") or "Consulta",
            procedure_codes=chosen.get("explicit_tuss_codes") or [],
        ).required:
            print("[PAREI] Este atendimento exige pedido médico, e o modo benner não confere nem anexa o pedido.")
            return 1
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        vid_dir = ROOT / "videos" / f"_tmp_demo_benner_{stamp}"
        connector = BennerWesConnector(
            headless=False,
            slow_mo=args.slow_mo,
            downloads_dir=settings.downloads_dir,
            screenshots_dir=settings.screenshots_dir,
            dry_run=False,
            record_video_dir=str(vid_dir),
        )
        try:
            await connector.start()
            res = await connector.authorize_consultation(
                card_number=card_number,
                patient_name=patient_name,
                cbo=str(prof.get("cbo") or "225250"),
                procedure_codes=chosen.get("explicit_tuss_codes") or ["10101012"],
                appointment_date=str(chosen.get("date") or ""),
                appointment_time=str(chosen.get("time") or "09:00"),
                appointment_type="Consulta",
                reuse_existing=False,
            )
            print("RESULTADO_BENNER=" + json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            await connector.stop()
        return 0

    # Modo OpenAI (Agente IA operando o navegador ao vivo via GuideOrchestrator)
    settings.automation_mode = "ASSISTED"
    orch = GuideOrchestrator(settings)
    scan_res = await orch._create_jobs_from_appointments([chosen])
    # Só a guia do próprio atendimento: a triagem e a coleta de uma consulta são guias à parte.
    jobs_created = [j for j in scan_res.get("jobs") or [] if j["igut_appointment_id"] == str(chosen.get("appointment_id"))]
    if jobs_created:
        job_id = jobs_created[0]["id"]
    else:
        existing_jobs = orch.store.list_jobs(tenant_slug=settings.tenant_slug, limit=200)
        matched = [j for j in existing_jobs if str(j.igut_appointment_id) == str(chosen.get("appointment_id"))]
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
        )
        gdf_pass = (
            os.getenv("PORTAL_GDF_SAUDE_PASS", "").strip()
            or os.getenv("GDF_SAUDE_PASS", "").strip()
        )
        if not gdf_user and not args.auto:
            gdf_user = input("  Login GDF Saúde (CNPJ/CPF): ").strip()
        if not gdf_pass and not args.auto:
            gdf_pass = input("  Senha GDF Saúde (Maida): ").strip()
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
            "validade": args.validade or "Indeterminada",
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
        slow_mo_override=args.slow_mo,
        record_video_dir=video_dir,
        max_steps_override=args.max_steps,
        skip_igut_close=bool(args.sem_fechar_igut),
    )

    job_out = result["job"]
    meta_out = job_out.get("metadata") or {}
    igut_close = meta_out.get("igut_close") or {}

    print("\n" + "=" * 82)
    print("  PROCESSO FINALIZADO — RESUMO COMPLETO (PORTAL + GOOGLE DRIVE + iGUT)")
    print("=" * 82)
    print("Status job :", job_out["status"])
    print("Auditoria  :", result["audit"]["status"])
    if result.get("circuit_breaker"):
        cb = result["circuit_breaker"]
        print("Circuit Brk:", f"ABERTO até {cb.get('cooldown_until')} ({cb.get('reason')})")
    execution = result.get("execution") or {}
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


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
