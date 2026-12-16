r"""Executa um GuideJob no portal em modo assistido (navegador visível).

Uso:
    .venv\Scripts\python.exe scripts\executar_job_assistido.py --job-id <id>
    .venv\Scripts\python.exe scripts\executar_job_assistido.py --job-id <id> --fechar-igut

Por padrão:
- abre o Chrome visível, com slow motion;
- começa no Portal do Associado AMHP;
- NÃO fecha a guia no iGUT no final (deixa para conferência humana);
- grava vídeo da execução em downloads/assistido/.

Use --fechar-igut para permitir o fechamento automático no iGUT após autorização.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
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
from core.orchestrator.runner import GuideOrchestrator  # noqa: E402

CUSTOM_GOAL = r"""
Você está operando o Portal do Associado AMHP para emitir uma guia de autorização
no convênio SAÚDE CAIXA (Benner WES), a pedido da clínica dona do sistema.

DADOS DA TAREFA (use os placeholders; NÃO invente dados):
- Paciente: {{PATIENT_NAME}}
- CPF: {{PATIENT_CPF}}
- Carteirinha: {{PATIENT_CARD}}  (usar este número, já sem pontuação, quando o portal aceitar)
- Convênio: SAÚDE CAIXA
- Atendimento: consulta em 07/12/2026 às 09:00
- Médica: BARBARA APARECIDA LOPES CRISTO ALMEIDA
- CRM: 25372-DF | CBO: 225124 | Especialidade: Pediatra
- Procedimento/TUSS: 10101012 (Consulta em consultório)
- Tipo de guia: Consulta
- Unidade: Unidade Asa Norte (AMHPDF), endereço ASA SUL
- Pedido médico: NÃO anexar (consulta não exige pedido pela política da clínica)

CAMINHO ESPERADO:
1. Se aparecer a tela de login do Portal do Associado AMHP, autentique com as
   credenciais locais fornecidas pelo sistema.
2. Abra Faturamento > Convênios > SAÚDE CAIXA.
3. Clique no cartão AUTORIZAÇÕES e depois em "Entrar no portal".
4. No Benner WES (credenciadosaude.caixa.gov.br), abra o menu superior
   SP-SADT > SP/SADT Solicitado.
5. Na Guia de solicitação SADT, localize o Beneficiário pela carteirinha
   {{PATIENT_CARD}} ou pelo CPF sem pontuação; confirme que o nome completo
   exibido é {{PATIENT_NAME}} (evite homônimos).
6. Confira os prestadores: Solicitante, Local de execução e Executante = AMHPDF;
   endereço do executor = ASA SUL; CBO do solicitante = 225124.
7. Preencha os indicadores TISS: Tipo de consulta = Primeira Consulta (ou
   Seguimento, se for o caso), Tipo de atendimento = Consulta, Caráter do
   atendimento = Eletivo. Demais indicadores: usar o padrão da clínica.
8. Clique em Salvar para gravar o cabeçalho.
9. Abra a aba "Inserir eventos". Para o procedimento, informe:
   Data de Atendimento = 07/12/2026, Evento/Código = 10101012,
   Quantidade = 1, Código tabela = 22 (TUSS). Clique em Salvar.
10. Confira a lista "Eventos Solicitados" e clique em Validar.
11. Se o portal exibir Nº da Guia / Nº Guia Operadora, Senha e Validade,
    anote e, se houver botão de imprimir/baixar PDF, baixe a guia.
12. Se o portal pedir uma confirmação humana, CAPTCHA, 2FA, token, senha de
    autorização ou qualquer dado que você não tenha, PARE com
    action='needs_human' e explique o motivo no campo denial_reason.

REGRAS:
- NUNCA clique em "Esqueci", "Esqueceu", "Recuperar senha/usuário" ou "Alterar senha".
- NÃO invente CPF, carteirinha, CRM, CBO, TUSS ou datas.
- Se um campo já estiver preenchido, não repreencha.
- Se a tela não for reconhecida, pare com needs_human em vez de clicar às cegas.
"""


def _find_job_id(orch: GuideOrchestrator, patient_hint: str) -> str:
    jobs = orch.store.list_jobs(tenant_slug=orch.settings.tenant_slug)
    matches = [j for j in jobs if patient_hint.upper() in (j.patient_name or "").upper()]
    if not matches:
        raise SystemExit(f"Nenhum job encontrado para '{patient_hint}'.")
    matches.sort(key=lambda j: (j.appointment_date or "", j.appointment_time or ""), reverse=True)
    return matches[0].id


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", default="", help="ID do GuideJob.")
    parser.add_argument("--paciente", default="", help="Busca o job mais recente pelo nome.")
    parser.add_argument("--fechar-igut", action="store_true", help="Permite fechar a guia no iGUT ao final.")
    parser.add_argument("--slow-mo", type=int, default=350, help="Milissegundos entre ações (padrão 350).")
    parser.add_argument("--max-steps", type=int, default=70, help="Máximo de passos do agente (padrão 70).")
    parser.add_argument("--sem-video", action="store_true", help="Não gravar vídeo da execução.")
    parser.add_argument("--url", default="", help="URL inicial (padrão: Portal do Associado AMHP).")
    parser.add_argument(
        "--validade-carteirinha",
        default="",
        help="Validade da carteirinha (DD/MM/AAAA). Se vazio, usa job.metadata.card_validity.",
    )
    args = parser.parse_args()

    settings = AppSettings.load("nova-gesta")
    settings.automation_mode = "ASSISTED"
    orch = GuideOrchestrator(settings)

    job_id = args.job_id or (_find_job_id(orch, args.paciente) if args.paciente else "")
    if not job_id:
        raise SystemExit("Informe --job-id ou --paciente.")

    job = orch.store.get_job(job_id)
    if not job:
        raise SystemExit(f"Job {job_id} não encontrado.")

    amhp_user = os.getenv("PORTAL_AMHP_USER", "")
    amhp_pass = os.getenv("PORTAL_AMHP_PASS", "")
    if not amhp_user or not amhp_pass:
        raise SystemExit("PORTAL_AMHP_USER/PASS ausentes no .env.")

    start_url = args.url or os.getenv("PORTAL_AMHP_URL", "https://portal.amhp.com.br/")
    video_dir = None if args.sem_video else str(Path(settings.downloads_dir) / "assistido")
    if video_dir:
        Path(video_dir).mkdir(parents=True, exist_ok=True)

    print("=" * 78)
    print("EXECUÇÃO ASSISTIDA")
    print("=" * 78)
    print(f"Job         : {job.id}")
    print(f"Paciente    : {job.patient_name}")
    print(f"Convênio    : {job.insurance_name}")
    print(f"Atendimento : {job.appointment_date} {job.appointment_time} | {job.appointment_type}")
    print(f"Médico      : {job.doctor_name} | CRM {job.doctor_crm} | CBO {job.doctor_cbo}")
    print(f"TUSS        : {', '.join(job.procedure_codes or [])}")
    print(f"Carteirinha : {job.card_number}")
    print(f"URL inicial : {start_url}")
    print(f"Fechar iGUT : {'SIM' if args.fechar_igut else 'NÃO (conferência humana)'}")
    print(f"Vídeo       : {video_dir or 'desativado'}")
    print("=" * 78)
    print("O navegador vai abrir agora. Acompanhe a execução na tela.")
    print()

    dossier_override = None
    validade = args.validade_carteirinha or str((job.metadata or {}).get("card_validity") or "")
    if validade and job.card_number:
        dossier_override = {
            "convenio": {
                "validade": validade,
                "numero_carteirinha": job.card_number,
                "nome": job.insurance_name,
            }
        }

    result = await orch.process_job(
        job.id,
        dossier_override=dossier_override,
        target_url_override=start_url,
        portal_credentials_override={"username": amhp_user, "password": amhp_pass},
        custom_goal=CUSTOM_GOAL,
        headless_override=False,
        slow_mo_override=args.slow_mo,
        record_video_dir=video_dir,
        max_steps_override=args.max_steps,
        skip_igut_close=not args.fechar_igut,
    )

    print()
    print("=" * 78)
    print("RESULTADO")
    print("=" * 78)
    print("Status job :", result["job"]["status"])
    print("Auditoria  :", result["audit"]["status"])
    execution = result.get("execution") or {}
    print("Portal     :", execution.get("final_status"))
    print("Nº guia    :", execution.get("guide_number"))
    print("Senha      :", execution.get("auth_password"))
    print("Validade   :", execution.get("validity_date"))
    print("Motivo     :", execution.get("denial_reason"))
    print("PDF        :", execution.get("pdf_local_path"))
    print("Screenshot :", execution.get("screenshot_path"))
    print("Passos     :", len(execution.get("steps_executed") or []))
    if video_dir and execution.get("video_path"):
        print("Vídeo      :", execution.get("video_path"))
    print()
    print("Últimos passos:")
    for step in (execution.get("steps_executed") or [])[-8:]:
        print(f"  {step.get('step'):>2}. [{step.get('action')}] {step.get('thought')}")
    print()
    if execution.get("final_status") == "AWAITING_HUMAN_2FA":
        print(">>> O agente pausou e precisa de você. Veja o screenshot acima.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
