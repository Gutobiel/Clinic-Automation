"""Do pedido assinado até a autorização: PDF -> Drive (03_Pedidos_Medicos) -> auditor -> portal.

O Drive, o iGUT e o convênio são de mentira aqui; os dados são fictícios.
"""
from __future__ import annotations

import asyncio
import functools
import json
import re
import subprocess
import sys
import threading
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse, quote, unquote, urlsplit

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID
from playwright.async_api import Error as PlaywrightError
from test_medical_orders import CAT, EM_USO, MARCONDES, ROOT, appt

from core.agent.browser_ai_agent import BrowserAiAgent
from core.api.mock_portal import _build_minimal_pdf
from core.auditor.anti_glosa import AntiGlosaAuditor
from core.config import settings as configuracao
from core.config.settings import AppSettings, load_tenant_pack
from core.connectors import google_drive
from core.connectors.google_drive import GoogleDriveConnector
from core.connectors.igut_api import IgutApiConnector
from core.connectors.igut_order_pdf import check_order_pdf, newest_pdf
from core.connectors.igut_orders import IgutOrderAssistant, OrderPreparationError, OrderSavedError, same_doctor
from core.connectors.igut_records import IgutRecords
from core.connectors import igut_web
from core.connectors.igut_web import IgutWebScraper
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog, order_file_name, order_file_owner
from core.domain.guide_decision import ESPERAR, NEGADA, PESSOA, USAR, Guia
from core.domain.medical_order_policy import normalize_text
from core.domain.order_approval import DailyApproval
from core.domain.models import BrowserActionDecision, GuideJob, GuideJobStatus, PortalExecutionResult
from core.orchestrator import runner as maestro
from core.orchestrator.router import PortalRouter
from core.orchestrator.runner import GuideOrchestrator
from scripts import demo_interativa_convenio as atalho1
from scripts import preparar_pedidos_medicos as programa
from scripts.watcher_agendamento_cpf import normalize_cpf_digits

HOJE = date.today()
CPF = "52998224725"
ROUTER = PortalRouter(load_tenant_pack("nova-gesta"))
LINHAS = [
    "CLÍNICA NOVA GESTA - PEDIDO DE EXAME", "Paciente: Paciente Teste Silva   CPF: 529.982.247-25",
    "ECOGRAFIA TRANSVAGINAL", "Obs: CID: Z01.4", f"Brasília, {HOJE:%d/%m/%Y}",
]


def order_pdf(lines: list[str] | None = None, signer: str = MARCONDES) -> bytes:
    """PDF de pedido com assinatura digital de um certificado fictício, no formato do ICP-Brasil (NOME:CPF)."""
    data = _build_minimal_pdf(LINHAS if lines is None else lines)
    if not signer:
        return data
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{signer}:00000000191")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256())
    )
    signature = pkcs7.PKCS7SignatureBuilder().set_data(data).add_signer(cert, key, hashes.SHA256()).sign(
        serialization.Encoding.DER, [pkcs7.PKCS7Options.DetachedSignature]
    )
    field = b"\n9 0 obj << /Type /Sig /ByteRange [0 1 2 3] /Contents <" + signature.hex().encode() + b"0" * 400 + b"> >> endobj\n"
    return data + field + data[data.rindex(b"startxref"):]


# ---------------------------------------------------------------------- Drive de mentira

FOLDER = "application/vnd.google-apps.folder"


class FakeDrive:
    """Google Drive em memória: atende as mesmas chamadas HTTP do conector, com dois arquivos por página."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def add(self, name: str, parent: str = "raiz", data: bytes | None = None) -> str:
        item_id = f"id{len(self.items) + 1}"
        self.items[item_id] = {
            "id": item_id, "name": name, "parent": parent, "data": data,
            "mimeType": FOLDER if data is None else "application/octet-stream",
            "modifiedTime": f"2026-12-23T10:00:{len(self.items):02d}Z",
        }
        return item_id

    def inside(self, parent: str) -> dict[str, dict]:
        return {i["name"]: i for i in self.items.values() if i["parent"] == parent}

    def patient(self, name: str, ficha: dict | None = None, orders: dict[str, bytes] | None = None) -> str:
        folder = self.add(name)
        if ficha is not None:
            self.add("ficha_paciente.json", folder, json.dumps(ficha).encode())
        if orders:
            sub = self.add("03_Pedidos_Medicos", folder)
            for order, data in orders.items():
                self.add(order, sub, data)
        return folder

    def ficha(self, folder: str) -> dict:
        return json.loads(self.inside(folder)["ficha_paciente.json"]["data"])

    def orders(self, folder: str) -> dict[str, dict]:
        sub = self.inside(folder).get("03_Pedidos_Medicos")
        return self.inside(sub["id"]) if sub else {}

    def answer(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        if path == "/token":
            return httpx.Response(200, json={"access_token": "x", "expires_in": 3600})
        if request.method == "GET" and path == "/drive/v3/files":
            query = params["q"]
            hits = list(self.inside(re.search(r"'([^']+)' in parents", query).group(1)).values())
            name = re.search(r"name = '([^']+)'", query)
            hits = [i for i in hits if (not name or i["name"] == name.group(1)) and ("mimeType" not in query or i["data"] is None)]
            start = int(params.get("pageToken", 0))
            body: dict = {"files": [{k: i[k] for k in ("id", "name", "mimeType", "modifiedTime")} for i in hits[start:start + 2]]}
            if len(hits) > start + 2 and "nextPageToken" in params["fields"]:
                body["nextPageToken"] = str(start + 2)
            return httpx.Response(200, json=body)
        if request.method == "GET":
            return httpx.Response(200, content=self.items[path.split("/")[-1]]["data"])
        if request.method == "PATCH":
            self.items[path.split("/")[-1]]["data"] = request.content
            return httpx.Response(200, json={})
        if path.startswith("/upload"):
            _, meta, data, _ = request.content.split(b"--aegis_clinic_automation_boundary")
            info, content = json.loads(meta.split(b"\r\n\r\n", 1)[1]), data.split(b"\r\n\r\n", 1)[1][:-2]
        else:
            info, content = json.loads(request.content), None
        return httpx.Response(200, json={"id": self.add(info["name"], info["parents"][0], content), "name": info["name"]})


@pytest.fixture
def drive(monkeypatch) -> FakeDrive:
    fake = FakeDrive()
    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(fake.answer))
    monkeypatch.setattr(google_drive, "httpx", SimpleNamespace(AsyncClient=client))
    return fake


@pytest.fixture
def settings(tmp_path) -> AppSettings:
    return AppSettings(
        db_path=str(tmp_path / "jobs.db"), downloads_dir=str(tmp_path / "baixados"),
        igut_web_url=(ROOT / "tests/fixtures/igut_replica.html").as_uri(),
        google_drive_auth_mode="oauth2", google_drive_root_folder_id="raiz", google_drive_oauth_client_id="x",
        google_drive_oauth_client_secret="x", google_drive_oauth_refresh_token="x",
    )


@pytest.fixture
def respostas(monkeypatch, tmp_path) -> dict:
    """Respostas da pessoa, por trecho da pergunta. Pergunta sem resposta prevista derruba o teste."""
    answers: dict = {}
    asked: list[str] = []

    async def ask(question: str) -> str:
        asked.append(question)
        reply = next(reply for part, reply in answers.items() if part in question)
        return await reply() if callable(reply) else reply

    monkeypatch.setattr(programa, "ask", ask)
    monkeypatch.setattr(programa, "DONE_FILE", tmp_path / "assinados.json")
    answers["_perguntas"] = asked
    return answers


def test_os_testes_nunca_leem_o_env_verdadeiro(monkeypatch, tmp_path) -> None:
    (tmp_path / "tenants" / "nova-gesta").mkdir(parents=True)
    (tmp_path / "tenants" / "nova-gesta" / ".env").write_text("TELEGRAM_BOT_TOKEN=verdadeiro\nGOOGLE_DRIVE_ROOT_FOLDER_ID=verdadeiro\n")
    monkeypatch.setattr(configuracao, "BASE_DIR", tmp_path)
    loaded = AppSettings.load("nova-gesta")
    assert "verdadeiro" not in (loaded.telegram_bot_token, loaded.google_drive_root_folder_id)


# ---------------------------------------------------------------------- roteador e política


@pytest.mark.parametrize("convenio", ["Saúde Caixa", "Postal Saúde", "INAS - GDF Saúde", "Amil", "TST-Saúde", "SIS - Senado"])
def test_consulta_comum_continua_sem_pedido_e_com_o_codigo_de_consulta(convenio: str) -> None:
    for tipo in (
        "Consulta", "PRIMEIRA CONSULTA - 20 MIN", "Retorno", "Consulta Pré-natal", "Consulta Ginecologia",
        "Consulta em consultório", "Consulta cardiológica",
    ):
        route = ROUTER.resolve(convenio, "Ginecologia e Obstetrícia", tipo)
        assert route and not route.requires_medical_order_attachment and route.guide_type == "Consulta"
        assert len(route.procedure_codes) == 1 and set(route.procedure_codes) <= ROUTER.consult_codes


def test_tudo_que_o_catalogo_conhece_exige_pedido_e_nunca_vai_como_consulta() -> None:
    texts = ["US obstétrica", "USG mamas", "Eco transvaginal", "Consulta + Triagem", "Sessão de fisioterapia", "Exames cardiológicos"]
    for rule in CAT.data["exames"] + CAT.data["relatorios"] + CAT.data["conferir"]:
        first, *rest = [t if isinstance(t, list) else [t] for t in rule["termos"]]
        # Sozinhas, estas duas palavras são de consulta: "em consultório" e "cardiológica".
        texts += [" ".join([word, *(alt[0] for alt in rest)]) for word in first if word not in ("CONSULTORIO", "CARDIOLOGIC")]
    for text in texts:
        for insurer in ("Saúde Caixa", "Postal Saúde", "INAS - GDF Saúde"):
            route = ROUTER.resolve(insurer, "Ginecologia", text)
            assert route and route.requires_medical_order_attachment, text
            assert route.procedure_codes == [], text
            assert ROUTER.resolve(insurer, "Ginecologia", text, ["40901300"]).procedure_codes == ["40901300"]


# ---------------------------------------------------------------------- auditor


def job(**changes) -> GuideJob:
    data = {
        "id": "j1", "tenant_slug": "nova-gesta", "igut_appointment_id": "777", "patient_name": "Paciente Teste Silva",
        "patient_cpf": "529.982.247-25", "insurance_name": "Postal Saúde", "card_number": "0045012345678901",
        "specialty": "Ginecologia", "appointment_type": "US Transvaginal", "appointment_date": HOJE.isoformat(),
        "procedure_codes": ["40901300"],
    }
    return GuideJob(**{**data, **changes})


def audit(files: list[str], dossier: dict | None = None, **changes):
    j = job(**changes)
    route = ROUTER.resolve(j.insurance_name, j.specialty, j.appointment_type, j.procedure_codes or None)
    listed = [{"id": f"arq{n}", "name": name} for n, name in enumerate(files)]
    result = AntiGlosaAuditor().audit(j, route, dossier, medical_order_files=listed)
    return result, [i.code for i in result.issues]


MEU, DE_OUTRO = order_file_name(HOJE, "777"), order_file_name(HOJE, "888")
DO_CRM = f"{HOJE.isoformat()}_pedido_medico_ecografia_9d4e10.pdf"


def test_auditor_usa_so_o_pedido_do_proprio_atendimento() -> None:
    assert (order_file_owner(MEU), order_file_owner(DO_CRM), order_file_owner("pedido.pdf")) == ("777", "", "")
    assert audit([DE_OUTRO, DO_CRM, MEU])[0].medical_order_file_id == "arq2"
    assert audit([DE_OUTRO, DO_CRM])[0].medical_order_file_id == "arq1"  # como hoje: o mais novo enviado pelo CRM
    result, codes = audit([DE_OUTRO])
    assert codes == ["MISSING_MEDICAL_ORDER"] and "de outro atendimento" in result.alert_message
    assert audit([MEU], {"paciente": {"cpf": "11144477735"}})[1] == ["PATIENT_MISMATCH"]
    assert audit([MEU], {"paciente": {"cpf": CPF}})[1] == []
    assert audit([order_file_name(HOJE - timedelta(days=31), "777")])[1] == ["EXPIRED_MEDICAL_ORDER"]


def test_auditor_usa_so_o_pedido_da_propria_guia() -> None:
    """Triagem, coleta e exame de uma consulta: cada guia leva o seu pedido, e nenhum outro."""
    def of(guia: str) -> dict:
        return {"igut_appointment_id": f"777-{guia}", "metadata": {"guia": guia, "igut_parent_id": "777"}, "procedure_codes": ["41401514"]}

    triagem, coleta = (order_file_name(HOJE, f"777-{g}") for g in ("triagem", "coleta"))
    assert (order_file_owner(triagem), order_file_owner(coleta)) == ("777-triagem", "777-coleta")
    result, codes = audit([DO_CRM, MEU, coleta, triagem], **of("triagem"))
    assert (codes, result.medical_order_file_id) == ([], "arq3")
    # O pedido que a paciente mandou é de um exame: não serve para a triagem nem para a coleta.
    for guia in ("triagem", "coleta"):
        outra = coleta if guia == "triagem" else triagem
        result, codes = audit([DO_CRM, MEU, outra], **of(guia))
        assert codes == ["MISSING_MEDICAL_ORDER"] and "de outra guia" in result.alert_message
    assert audit([MEU, DO_CRM], **of("exame"))[0].medical_order_file_id == "arq1"
    assert audit([triagem, MEU])[0].medical_order_file_id == "arq1"


def test_auditor_le_a_lista_de_documentos_do_crm() -> None:
    def crm(**campos) -> dict:
        return {"documentos": [
            {"categoria": "carteirinha_convenio", "drive_file_id": "x", "ocr_alertas": ["Foto tremida"]},
            {"categoria": "pedido_medico", "drive_file_id": "arq0", "ocr_campos": campos},
        ]}

    assert audit([DO_CRM], crm(data_pedido=HOJE.isoformat(), possui_assinatura=True))[1] == []
    assert audit([DO_CRM], crm(possui_assinatura=False))[1] == ["INVALID_MEDICAL_ORDER"]
    assert audit([DO_CRM], crm(data_pedido="2026-01-10"))[1] == ["EXPIRED_MEDICAL_ORDER"]
    # O alerta de um pedido antigo não trava o pedido novo, feito para este atendimento.
    assert audit(["outro.pdf", MEU], crm(possui_assinatura=False))[1] == []
    antiga = {"documentos": {"pedido_medico": {"drive_file_id": "velho", "possui_assinatura": False}}}
    assert audit([MEU], antiga)[1] == []
    # Consulta comum com a mesma lista continua passando.
    assert audit([], crm(), appointment_type="Consulta", procedure_codes=["10101012"])[1] == []


def test_auditor_pede_o_codigo_do_exame_em_vez_de_usar_o_de_consulta() -> None:
    for codes in ([], ["10101012"]):
        route = ROUTER.resolve("Saúde Caixa", "Ginecologia", "US Transvaginal", codes or None)
        result = AntiGlosaAuditor().audit(job(procedure_codes=route.procedure_codes), route, medical_order_files=[{"id": "a", "name": MEU}])
        assert [i.code for i in result.issues] == ["MISSING_TUSS_CODES"] and "não serve" in result.alert_message


def test_auditor_usa_os_codigos_lidos_no_igut_so_do_pedido_deste_atendimento() -> None:
    def ficha(file_id: str) -> dict:
        campos = {"codigos_tuss": ["40901300"], "medico": MARCONDES}
        return {"documentos": [{"categoria": "pedido_medico", "drive_file_id": file_id, "ocr_campos": campos}]}

    result, codes = audit([MEU], ficha("arq0"), procedure_codes=[])
    assert (codes, result.procedure_codes, result.medical_order_doctor) == ([], ["40901300"], MARCONDES)
    assert audit([MEU], ficha("arq0"))[0].procedure_codes == ["40901300"]
    assert audit([MEU], ficha("outro"), procedure_codes=[])[1] == ["MISSING_TUSS_CODES"]
    assert audit([DO_CRM], ficha("arq0"), procedure_codes=[])[1] == ["MISSING_TUSS_CODES"]


# ---------------------------------------------------------------------- PDF


def test_confere_o_pdf_antes_de_enviar(tmp_path) -> None:
    plan = CAT.plan(appt("US Transvaginal"))
    pdf = tmp_path / "pedido.pdf"

    def check(lines: list[str] | None = None, signer: str = MARCONDES):
        pdf.write_bytes(order_pdf(lines, signer))
        return check_order_pdf(pdf, plan, HOJE)

    good = check()
    assert (good.recusado, good.duvidas, good.assinado_por) == ("", [], [MARCONDES])
    por_extenso = f"Brasília, {HOJE.day} de {'janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro'.split()[HOJE.month - 1]} de {HOJE.year}"
    assert check([*LINHAS[:4], por_extenso]).duvidas == []

    outra = [LINHAS[0], "Paciente: Outra Pessoa Qualquer   CPF: 111.444.777-35", *LINHAS[2:]]
    assert "nome nem o CPF" in check(outra).recusado
    assert "nome nem o CPF" in check([LINHAS[0], "Paciente: Impaciente Teste", *LINHAS[2:]]).recusado

    def doubt(lines: list[str] | None = None, signer: str = MARCONDES) -> str:
        result = check(lines, signer)
        assert not result.recusado
        return " ".join(result.duvidas)

    assert "não aparece igual" in doubt([LINHAS[0], "CPF: 529.982.247-25", *LINHAS[2:]])
    # Nome que começa igual, mas é outra pessoa; já o CPF do médico no carimbo da assinatura é normal.
    assert "CPF que não é o da paciente" in doubt([LINHAS[0], "Paciente: Paciente Teste Silva Souza CPF: 111.444.777-35", *LINHAS[2:]])
    assert check([LINHAS[0], "Paciente: Paciente Teste Silva", *LINHAS[2:], "Assinado por CPF 000.000.001-91"]).duvidas == []
    assert "data da assinatura" in doubt([*LINHAS[:4], "Brasília, 01/10/2026"])
    assert "CID Z01.4" in doubt([*LINHAS[:3], "Obs: CID: Z34", LINHAS[4]])
    assert "ECOGRAFIA TRANSVAGINAL" in doubt([*LINHAS[:2], "TRIAGEM", *LINHAS[3:]])
    assert "não tem assinatura digital" in doubt(signer="")
    assert "assinado por CAMILA LOPES" in doubt(signer="CAMILA LOPES GUERRA DE OLIVEIRA")
    assert "imagem" in doubt([""])
    # "Transvaginal com doppler" é outro exame, e a chave da assinatura não vale como CID.
    assert "ECOGRAFIA TRANSVAGINAL" in doubt([*LINHAS[:2], "ECOGRAFIA TRANSVAGINAL COM DOPPLER FLUXOMETRIA", *LINHAS[3:]])
    assert "CID Z01.4" in doubt([*LINHAS[:3], LINHAS[4], "Assinado digitalmente por X. Chave 9z014c"])
    assert check([*LINHAS[:2], "1) Ecografia transvaginal  (1)", *LINHAS[3:]]).duvidas == []
    # Pedido que já existia: também vale a assinatura do médico do atendimento.
    pdf.write_bytes(order_pdf(signer="CAMILA LOPES GUERRA DE OLIVEIRA"))
    assert check_order_pdf(pdf, plan, HOJE, other_doctor="Dra. Camila Lopes Guerra de Oliveira").duvidas == []
    assert check_order_pdf(pdf, plan, HOJE, other_doctor="Outra Pessoa").duvidas != []
    pdf.write_bytes(b"%PDF-1.4\nincompleto")
    assert "não abriu" in check_order_pdf(pdf, plan, HOJE).recusado


def test_pega_o_pdf_mais_novo_mesmo_sem_a_extensao(tmp_path) -> None:
    assert newest_pdf(tmp_path) is None
    (tmp_path / "pagina.html").write_text("<html>")
    (tmp_path / "metade.pdf.crdownload").write_bytes(b"%PDF-1.4")
    assert newest_pdf(tmp_path) is None
    (tmp_path / "imprimir").write_bytes(b"%PDF-1.4")
    assert newest_pdf(tmp_path).name == "imprimir"


def test_login_vale_com_ou_sem_o_titulo_de_doutor() -> None:
    assert same_doctor("MARCONDES.JUNIOR", f"DR {MARCONDES}") and same_doctor("ANA.EXEMPLO", "Dra. Ana Exemplo")
    assert not same_doctor("DRA.ANA", "Dra. Beatriz Ana")


# ---------------------------------------------------------------------- Drive


async def test_acha_a_pasta_da_paciente_em_qualquer_pagina(drive, settings) -> None:
    for n in range(5):
        drive.patient(f"OUTRA PESSOA {n} - 0000000000{n}")
    folder = drive.patient(f"PACIENTE TESTE SILVA - {CPF}")
    connector = GoogleDriveConnector(settings)
    assert await connector.ensure_patient_folder(cpf=CPF, name="Paciente Teste Silva") == folder
    assert len(drive.inside("raiz")) == 6  # não criou pasta repetida


async def test_pdf_vai_para_a_pasta_certa_e_a_ficha_do_crm_continua_inteira(drive, settings, respostas) -> None:
    plan = CAT.plan(appt("US Transvaginal", aid="777"))
    plan.appointment["patient"]["phone"] = "(61) 90000-1234"
    pdf = Path(settings.downloads_dir)
    pdf.mkdir()
    pdf = pdf / "x.pdf"
    pdf.write_bytes(order_pdf())

    card = {"categoria": "carteirinha_convenio", "nome_arquivo": "carteirinha.jpg"}
    mine = drive.patient(f"PACIENTE TESTE - {CPF}", {"paciente": {"nome": "Nome no CRM"}, "documentos": [card]})
    assert await programa.send_to_drive(settings, plan, pdf, HOJE) == MEU
    assert drive.orders(mine)[MEU]["data"] == pdf.read_bytes()
    first, second = drive.ficha(mine)["documentos"]
    assert first == card and second["drive_file_id"] == drive.orders(mine)[MEU]["id"]
    assert drive.ficha(mine)["paciente"] == {"nome": "Nome no CRM", "cpf": CPF}
    # E o auditor entende o que foi gravado.
    assert audit([DO_CRM, MEU], drive.ficha(mine))[1] == []

    # Pasta achada pelo telefone, com a ficha de outro CPF (mãe e bebê): não usa e cria a da paciente.
    drive.items.clear()
    mother = drive.patient("MAE TESTE - 5561900001234", {"paciente": {"cpf": "11144477735"}})
    await programa.send_to_drive(settings, plan, pdf, HOJE)
    created = drive.inside("raiz")[f"Paciente Teste Silva - {CPF}"]["id"]
    assert not drive.orders(mother) and MEU in drive.orders(created)
    assert respostas["_perguntas"] == []

    # Pasta sem CPF em lugar nenhum: só a pessoa sabe dizer.
    for reply, uses_it in (("s", True), ("", False)):
        drive.items.clear()
        unknown = drive.patient("PACIENTE TESTE SILVA - 5561900001234", {"documentos": {"rg": {"legivel": True}}})
        respostas["não tem CPF"] = reply
        await programa.send_to_drive(settings, plan, pdf, HOJE)
        assert (MEU in drive.orders(unknown)) is uses_it
        assert len(respostas["_perguntas"]) == 1  # não pergunta duas vezes da mesma pasta
        respostas["_perguntas"].clear()
        if uses_it:
            assert set(drive.ficha(unknown)["documentos"]) == {"rg", "pedido_medico"}
            assert audit([MEU], drive.ficha(unknown))[1] == []


# ---------------------------------------------------------------------- orquestrador


class FakePortal:
    """No lugar do agente que opera o portal do convênio: só guarda o que receberia."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute_guide_flow(self, **call) -> PortalExecutionResult:
        self.calls.append(call)
        return PortalExecutionResult(final_status="IN_ANALYSIS", guide_number="1")


def orchestrator(settings: AppSettings) -> tuple[GuideOrchestrator, list[str]]:
    orch = GuideOrchestrator(settings, browser_agent=FakePortal())
    orch.order_catalog = CAT  # com a triagem automática ligada
    used: list[str] = []

    async def fixed(name: str, **call) -> PortalExecutionResult:
        used.append(f"{name} {call['job'].procedure_codes}")
        return PortalExecutionResult(final_status="IN_ANALYSIS", guide_number="1")

    orch._execute_benner_wes = functools.partial(fixed, "caixa")
    orch._execute_maida_gdf = functools.partial(fixed, "gdf")
    return orch, used


async def run(orch: GuideOrchestrator, **changes) -> dict:
    saved, _ = orch.store.upsert_job(job(**changes))
    return (await orch.process_job(saved.id))["job"]


async def test_portal_recebe_o_pdf_do_pedido_certo(drive, settings) -> None:
    right = order_pdf()
    drive.patient(f"PACIENTE - {CPF}", {"documentos": []}, {MEU: right, DE_OUTRO: b"%PDF-outro", DO_CRM: b"%PDF-crm"})
    orch, _ = orchestrator(settings)
    assert (await run(orch))["status"] == GuideJobStatus.IN_ANALYSIS
    [call] = orch.browser_agent.calls
    assert Path(call["medical_order_local_path"]).read_bytes() == right
    assert call["job"].procedure_codes == ["40901300"]


async def test_sem_pedido_ou_sem_codigo_nao_chega_ao_portal(drive, settings) -> None:
    drive.patient(f"PACIENTE - {CPF}", {}, {MEU: order_pdf()})
    orch, used = orchestrator(settings)
    blocked = await run(orch, id="a", insurance_name="Saúde Caixa", procedure_codes=[])
    assert blocked["status"] == GuideJobStatus.BLOCKED_MISSING_DOCS and "código (TUSS)" in blocked["denial_reason"]
    # Job gravado antes desta regra, com o código de consulta num exame.
    old = await run(orch, id="b", batch_index=1, insurance_name="Saúde Caixa", procedure_codes=["10101012"])
    assert old["status"] == GuideJobStatus.BLOCKED_MISSING_DOCS and old["procedure_codes"] == []
    missing = await run(orch, id="c", igut_appointment_id="999")
    assert missing["status"] == GuideJobStatus.BLOCKED_MISSING_DOCS and "não encontrado" in missing["denial_reason"]
    assert used == [] and orch.browser_agent.calls == []


async def test_atalhos_que_so_informam_a_carteirinha_tambem_conferem_a_pasta(drive, settings) -> None:
    """Os atalhos 1 e 4 passam a carteirinha pronta; o pedido continua conferido com a ficha do Drive."""
    card = {"convenio": {"validade": "Indeterminada", "numero_carteirinha": "0045012345678901"}}
    drive.patient(f"PACIENTE - {CPF}", {"paciente": {"cpf": "11144477735"}, "convenio_atual": {"validade": "01/01/2020"}}, {MEU: order_pdf()})
    orch, used = orchestrator(settings)
    for n, (changes, status) in enumerate((
        ({}, GuideJobStatus.BLOCKED_MISSING_DOCS),
        ({"insurance_name": "Saúde Caixa", "appointment_type": "Consulta", "procedure_codes": []}, GuideJobStatus.IN_ANALYSIS),
    )):
        saved, _ = orch.store.upsert_job(job(id=str(n), batch_index=n, **changes))
        result = (await orch.process_job(saved.id, dossier_override=card))["job"]
        assert result["status"] == status
        assert ("de outro CPF" in str(result["denial_reason"])) is (n == 0)
    assert used == ["caixa ['10101012']"] and orch.browser_agent.calls == []


async def test_modo_benner_do_atalho_1_nao_pede_exame_sem_conferir_o_pedido(settings, monkeypatch, capsys) -> None:
    class Api(IgutApiConnector):
        async def list_scheduled_appointments(self, start, end):
            return [appt("US Transvaginal")]

    def opened(**_):
        raise AssertionError("não pode abrir o portal")

    fake = settings.model_copy(update={"igut_api_user": "x", "igut_api_pass": "x"})
    monkeypatch.setattr(atalho1, "AppSettings", SimpleNamespace(load=lambda slug: fake))
    monkeypatch.setattr(atalho1, "IgutApiConnector", Api)
    monkeypatch.setattr(atalho1, "BennerWesConnector", opened)
    command = ["x", "--convenio", "SAUDE CAIXA", "--data", "24/12/2026", "--carteirinha", "0045012345678901", "--motor", "benner", "--auto"]
    monkeypatch.setattr(sys, "argv", [*command, "--incluir-com-pedido"])
    assert await atalho1.main() == 1 and "[PAREI]" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", command)  # sem a opção, o exame nem aparece na lista
    assert await atalho1.main() == 1 and "foram ocultados" in capsys.readouterr().out


async def test_com_pedido_o_conector_opera_o_saude_caixa(drive, settings, monkeypatch) -> None:
    """Saúde Caixa com pedido: desde 28/12/2026 quem envia é o conector (cabeçalho, eventos, anexo e validação), sem IA,
    como no GDF. Antes era a IA. Sem o CID do pedido, nada é enviado."""
    for name in ("PORTAL_AMHP_URL", "PORTAL_SAUDE_CAIXA_USER", "SAUDE_CAIXA_USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    ficha = {"documentos": []}
    folder = drive.patient(f"PACIENTE - {CPF}", ficha, {MEU: order_pdf()})
    order = {"categoria": "pedido_medico", "drive_file_id": drive.orders(folder)[MEU]["id"], "ocr_campos": {"codigos_tuss": ["40901300"], "medico": MARCONDES}}
    drive.inside(folder)["ficha_paciente.json"]["data"] = json.dumps({"documentos": [order]}).encode()
    settings.openai_api_key = "x"
    orch, used = orchestrator(settings)
    sem_cid = await run(orch, id="a", insurance_name="Saúde Caixa", procedure_codes=[])
    assert sem_cid["status"] == GuideJobStatus.AWAITING_HUMAN_2FA and "CID" in sem_cid["denial_reason"] and used == []
    write_ficha(drive, folder, codigos_tuss=["40901300"], cids=["Z01.4"])
    caixa = await run(orch, id="b", batch_index=1, insurance_name="Saúde Caixa", procedure_codes=[])
    assert caixa["status"] == GuideJobStatus.IN_ANALYSIS and used == ["caixa ['40901300']"]
    assert orch.browser_agent.calls == []  # nada de IA
    # Guia que alguém já autorizou à mão: o sistema só baixa, mesmo sem o código.
    await run(orch, id="c", batch_index=2, insurance_name="Saúde Caixa", procedure_codes=[], igut_appointment_id="778",
              metadata={"existing_authorization": "123", "medical_order_local_path": "x"})
    assert used[-1] == "caixa []"


async def test_sem_ia_ou_com_codigos_demais_nada_vai_ao_convenio(drive, settings) -> None:
    """Códigos demais: nada vai ao convênio. Sem a chave da IA, o Saúde Caixa com pedido segue pelo conector (não usa IA)."""
    folder = drive.patient(f"PACIENTE - {CPF}", {}, {MEU: order_pdf()})
    write_ficha(drive, folder, codigos_tuss=["40901300"], cids=["Z01.4"])
    orch, used = orchestrator(settings)
    settings.openai_api_key = settings.gemini_api_key = ""
    sem_chave = await run(orch, id="a", insurance_name="Saúde Caixa")
    assert sem_chave["status"] == GuideJobStatus.IN_ANALYSIS and used == ["caixa ['40901300']"]
    settings.openai_api_key = "x"
    muitos = await run(orch, id="b", batch_index=1, insurance_name="INAS - GDF Saúde", procedure_codes=[f"4090130{n}" for n in range(5)])
    assert muitos["status"] == GuideJobStatus.AWAITING_HUMAN_2FA
    assert "aceita até 4" in muitos["denial_reason"] and "Nada foi enviado" in muitos["denial_reason"]
    assert used == ["caixa ['40901300']"] and orch.browser_agent.calls == []


class FakeGdf:
    """No lugar do conector do GDF: guarda cada chamada e devolve a resposta combinada."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object, dict]] = []
        self.answer: dict = {"status": "IN_ANALYSIS", "guide_number": "13200001"}
        self.falls_after_sending = False
        self.guides: list[Guia] = []  # as guias que a paciente já tem no portal
        self.choice = None  # o que a conferência dos três lugares decidiu

    def __call__(self, **_) -> FakeGdf:
        return self

    async def __aenter__(self) -> FakeGdf:
        return self

    async def __aexit__(self, *_) -> None:
        return None

    async def _asked(self, name: str, what, sent, call: dict, guide_check=None) -> dict:
        self.choice = await guide_check.decidir(self.guides) if guide_check else None
        if self.choice and self.choice.fazer == PESSOA:
            return {"status": "NEEDS_PERSON", "guide_number": "", "denial_reason": self.choice.motivo}
        if self.choice and self.choice.fazer in (USAR, ESPERAR):
            return {**self.answer, "guide_number": self.choice.numero}
        self.calls.append((name, what, call))
        sent()
        if self.falls_after_sending:
            raise KeyboardInterrupt("fecharam o programa logo depois do envio")
        return dict(self.answer)

    async def authorize_with_order(self, request, rules, *, sent, guide_check=None) -> dict:
        return await self._asked("com pedido", request, sent, rules, guide_check)

    async def authorize_consultation(self, *, sent, guide_check=None, **call) -> dict:
        return await self._asked("consulta", call["procedure_codes"], sent, call, guide_check)

    async def fetch_guide(self, number, _dest=None, **call) -> dict:
        self.calls.append(("acompanha", number, call))
        return dict(self.answer)


ANA = {"doctor_name": "Dra. Ana Exemplo", "doctor_crm": "12345"}


@pytest.fixture
def gdf(monkeypatch, drive, settings) -> tuple[GuideOrchestrator, FakeGdf, str]:
    """O maestro com o conector do GDF de mentira, e a pasta da paciente com o pedido deste atendimento."""
    fake = FakeGdf()
    monkeypatch.setattr(maestro, "MaidaGdfConnector", fake)
    folder = drive.patient(f"PACIENTE - {CPF}", {"documentos": []}, {MEU: order_pdf(), DE_OUTRO: b"%PDF-outro"})
    write_ficha(drive, folder)
    settings.openai_api_key = settings.gemini_api_key = ""  # este caminho não usa IA
    return GuideOrchestrator(settings, browser_agent=FakePortal()), fake, folder


def write_ficha(drive: FakeDrive, folder: str, **campos) -> None:
    fields = {"codigos_tuss": ["41401514"], "medico": MARCONDES, "cids": ["R06.0"], "data_pedido": HOJE.isoformat(), **campos}
    document = {"categoria": "pedido_medico", "drive_file_id": drive.orders(folder)[MEU]["id"], "ocr_campos": fields}
    drive.inside(folder)["ficha_paciente.json"]["data"] = json.dumps({"documentos": [document]}).encode()


def triagem_gdf(**changes) -> dict:
    return {"insurance_name": "INAS - GDF", "specialty": "Ginecologista", "appointment_type": "TRIAGEM", "procedure_codes": [], **ANA, **changes}


async def test_no_gdf_o_pedido_assinado_vai_na_guia_sem_ia(drive, gdf) -> None:
    orch, fake, folder = gdf
    result = await run(orch, **triagem_gdf())
    assert (result["status"], result["guide_number"]) == (GuideJobStatus.IN_ANALYSIS, "13200001"), result["denial_reason"]
    [(name, request, rules)] = fake.calls
    assert name == "com pedido" and rules["anexo"] == "03 – Pedido do profissional de saúde" and orch.browser_agent.calls == []
    assert (request.requester_name, request.requester_crm) == (MARCONDES, "17641")  # quem assinou
    assert (request.executor_name, request.executor_crm) == ("Dra. Ana Exemplo", "12345")  # quem atende
    assert (request.codes, request.cid, request.order_date) == (("41401514",), "R06.0", HOJE.isoformat())
    assert (request.patient_name, request.patient_cpf, request.card_number) == ("Paciente Teste Silva", "529.982.247-25", "0045012345678901")
    assert request.order_pdf.read_bytes() == drive.orders(folder)[MEU]["data"]  # exatamente o arquivo do Drive


@pytest.mark.parametrize(("campos", "muda", "motivo"), [
    ({"cids": []}, {}, "CID"), ({"medico": "Médico de Fora"}, {}, "quem assinou"), ({"medico": ""}, {}, "quem assinou"),
    ({}, {"doctor_crm": ""}, "CRM do profissional"),
])
async def test_no_gdf_sem_um_dado_do_pedido_nada_e_enviado(drive, gdf, campos: dict, muda: dict, motivo: str) -> None:
    orch, fake, folder = gdf
    write_ficha(drive, folder, **campos)
    result = await run(orch, **triagem_gdf(**muda))
    assert result["status"] == GuideJobStatus.AWAITING_HUMAN_2FA and fake.calls == []
    assert motivo in result["denial_reason"] and "Nada foi enviado" in result["denial_reason"]


async def test_no_gdf_guia_em_analise_e_so_acompanhada(drive, gdf) -> None:
    """Antes, conferir uma guia em análise pedia outra igual."""
    orch, fake, folder = gdf
    exam = await run(orch, **triagem_gdf())
    consult = await run(orch, id="j2", igut_appointment_id="778", insurance_name="INAS - GDF", appointment_type="Consulta", procedure_codes=[], **ANA)
    assert [c[0] for c in fake.calls] == ["com pedido", "consulta"]
    fake.calls.clear()
    drive.items[folder]["name"] = "PASTA DE OUTRA PESSOA"  # nem documento que sumiu segura a resposta do convênio
    assert (await orch.recheck_in_analysis_jobs())["checked"] == 2
    assert sorted(c[:2] for c in fake.calls) == [("acompanha", "13200001")] * 2
    fake.answer = {"status": "DENIED", "guide_number": "13200001", "denial_reason": "O GDF negou a guia 13200001."}
    for made in (exam, consult):
        assert (await orch.process_job(made["id"]))["job"]["status"] == GuideJobStatus.DENIED


async def test_no_gdf_programa_fechado_no_envio_nao_repete_o_pedido(gdf) -> None:
    orch, fake, _ = gdf
    fake.falls_after_sending = True
    for changes in (triagem_gdf(), {"id": "j2", "igut_appointment_id": "778", "insurance_name": "INAS - GDF", "appointment_type": "Consulta", "procedure_codes": [], **ANA}):
        saved, _ = orch.store.upsert_job(job(**changes))
        with pytest.raises(KeyboardInterrupt):
            await orch.process_job(saved.id)
        assert orch.store.get_job(saved.id).status == GuideJobStatus.PORTAL_RUNNING
    fake.calls.clear()
    fake.answer = {"status": "NEEDS_PERSON", "guide_number": "", "denial_reason": "Confira no portal."}
    for job_id, codes in (("j1", ("41401514",)), ("j2", ())):
        again = (await orch.process_job(job_id))["job"]
        assert again["status"] == GuideJobStatus.AWAITING_HUMAN_2FA and again["denial_reason"] == "Confira no portal."
        [(name, number, call)] = fake.calls
        assert (name, number, call["codes"], call["since"]) == ("acompanha", "", codes, HOJE.isoformat())
        fake.calls.clear()


async def test_nos_outros_portais_uma_parada_no_meio_chama_uma_pessoa(drive, settings) -> None:
    drive.patient(f"PACIENTE - {CPF}", {})
    orch, used = orchestrator(settings)
    saved, _ = orch.store.upsert_job(job(insurance_name="Saúde Caixa", appointment_type="Consulta", procedure_codes=["10101012"]))
    orch.store.update_job(saved.id, status=GuideJobStatus.PORTAL_RUNNING)
    stopped = (await orch.process_job(saved.id))["job"]
    assert stopped["status"] == GuideJobStatus.AWAITING_HUMAN_2FA and "Confira no portal" in stopped["denial_reason"] and used == []
    # A pessoa conferiu e mandou processar de novo.
    assert (await orch.process_job(saved.id))["job"]["status"] == GuideJobStatus.IN_ANALYSIS and used == ["caixa ['10101012']"]


async def test_guia_autorizada_que_nao_chega_ao_drive_fica_pendente_a_vista(drive, gdf, tmp_path, monkeypatch) -> None:
    orch, fake, folder = gdf
    pdf = tmp_path / "guia_gdf_13200001.pdf"
    pdf.write_bytes(b"%PDF-guia")
    fake.answer = {"status": "AUTHORIZED", "guide_number": "13200001", "auth_password": "901", "validity_date": "26/01/2027", "pdf_path": str(pdf)}

    async def closed(*_, **__) -> dict:
        return {"success": True, "errors": []}

    orch.igut_close_guide = closed
    good = await run(orch, **triagem_gdf())
    assert good["status"] == GuideJobStatus.AUTHORIZED and good["metadata"]["pendencias"] == []
    [guide] = drive.inside(drive.inside(folder)["06_Guias_Autorizadas"]["id"]).values()
    assert guide["data"] == b"%PDF-guia"
    # Rodar de novo atualiza o mesmo arquivo e a mesma linha da ficha: nada fica em dobro.
    await orch.process_job(good["id"])
    assert len(drive.inside(drive.inside(folder)["06_Guias_Autorizadas"]["id"])) == 1 and len(drive.ficha(folder)["guias_emitidas"]) == 1

    async def offline(*_, **__) -> dict:
        raise httpx.ConnectError("sem internet")

    monkeypatch.setattr(orch.drive, "upload_guide_pdf", offline)
    orch.store.update_job(good["id"], status=GuideJobStatus.IN_ANALYSIS)
    [pending] = (await orch.process_job(good["id"]))["job"]["metadata"]["pendencias"]
    assert "não foi para o Drive" in pending and str(pdf) in pending


async def test_pasta_sem_cpf_so_serve_com_o_mesmo_nome_e_telefone(drive, settings) -> None:
    orch, _ = orchestrator(settings)
    me = job(patient_phone="(61) 90000-1234")
    saved, _ = orch.store.upsert_job(me)
    drive.patient("OUTRA_PESSOA - 5561900001234", {"paciente": {"nome": "Outra Pessoa"}})
    assert await orch._own_folder(saved) is None  # o telefone é o mesmo, a pessoa não
    drive.items.clear()
    drive.patient("PACIENTE TESTE SILVA - 5561988887777", {})
    assert await orch._own_folder(saved) is None  # homônima, ou trocou de telefone: só uma pessoa sabe
    drive.items.clear()
    mine = drive.patient("PACIENTE_TESTE_SILVA - 5561900001234", {})
    assert await orch._own_folder(saved) == mine
    drive.items.clear()
    drive.patient("PACIENTE TESTE SILVA - 5561900001234", {"paciente": {"cpf": "11144477735"}})
    assert await orch._own_folder(saved) is None


PORTAL = """<!doctype html><meta charset="utf-8"><a href="#x" onclick="window.menu=1">SP/SADT Solicitado</a>
<input type="file" id="anexo"><button onclick="document.title='enviou '+(anexo.files.length ? anexo.files[0].name : 'SEM PEDIDO');
fim.textContent='Em análise'">Validar</button><p id="fim"></p>"""


async def test_ia_nunca_envia_ao_convenio_sem_o_pedido_anexado(settings, tmp_path) -> None:
    order, page = tmp_path / "pedido.pdf", tmp_path / "portal.html"
    order.write_bytes(order_pdf())
    page.write_text(PORTAL, encoding="utf-8")
    settings.ai_provider, settings.openai_api_key, settings.playwright_headless = "openai", "x", True
    settings.storage_state_dir, settings.screenshots_dir = str(tmp_path / "s"), str(tmp_path / "p")

    async def play(*script: dict, steps: int = 6) -> tuple[PortalExecutionResult, list[str]]:
        moves, titles = list(script), []

        class Agent(BrowserAiAgent):
            async def _decide_with_openai(self, *, obs, **_):
                titles.append(obs["title"])
                move = moves.pop(0) if len(moves) > 1 else moves[0]
                if isinstance(move, Exception):
                    raise move
                target = next((e["id"] for e in obs["elements"] if move.get("em") in (e["text"], e["dom_id"])), None)
                return BrowserActionDecision(thought="x", element_id=target, **{k: v for k, v in move.items() if k != "em"})

        j = job(insurance_name="Saúde Caixa")
        route = ROUTER.resolve(j.insurance_name, j.specialty, j.appointment_type, j.procedure_codes)
        result = await Agent(settings).execute_guide_flow(
            job=j, route=route, start_url=page.as_uri(), medical_order_local_path=str(order), max_steps=steps,
        )
        return result, titles

    send, attach = {"action": "click", "em": "Validar"}, {"action": "upload", "em": "anexo", "value": "C:/outro/arquivo.pdf"}
    done = {"action": "done", "portal_status": "IN_ANALYSIS", "guide_number": "55"}
    outcomes = await asyncio.gather(
        play(send), play(send, attach, send, done), play(done), play(attach, {**done, "portal_status": "RUNNING"}), play(RuntimeError("fora do ar")),
    )
    blocked, good, unproved, unfinished, silent = outcomes
    assert blocked[0].final_status == "AWAITING_HUMAN_2FA" and "não foi enviada" in blocked[0].denial_reason
    assert not any("enviou" in t for t in blocked[1])
    assert (good[0].final_status, good[0].guide_number) == ("IN_ANALYSIS", "55")
    assert good[1][-1] == "enviou pedido.pdf"  # e nunca o arquivo que a IA inventou
    for result in (unproved[0], unfinished[0], silent[0]):
        assert result.final_status == "AWAITING_HUMAN_2FA" and "Confira no portal" in result.denial_reason


async def test_consulta_sem_pedido_segue_pelo_mesmo_caminho_de_antes(drive, settings) -> None:
    drive.patient(f"PACIENTE - {CPF}", {})
    orch, used = orchestrator(settings)
    for n, insurer in enumerate(("Saúde Caixa", "INAS - GDF Saúde")):
        result = await run(orch, id=str(n), batch_index=n, insurance_name=insurer, appointment_type="Consulta", procedure_codes=[])
        assert result["status"] == GuideJobStatus.IN_ANALYSIS
    assert used == ["caixa ['10101012']", "gdf ['10101012']"]


def horario(tipo: str, aid: str = "777", conv: str = "Saúde Caixa", esp: str = "Ginecologia", **changes) -> dict:
    return {
        **appt(tipo, aid=aid, conv=conv, esp=esp), "card_number": "00450123456789" if "GDF" in conv else "0045012345678901", "unit": {"name": "Asa Norte"},
        "explicit_tuss_codes": [], **changes,
    }


async def jobs_of(settings: AppSettings, slots: list[dict], *, catalog: MedicalOrderCatalog | None = CAT) -> list[dict]:
    """Os pedidos de guia que a agenda gera, na ordem, sem o que muda a cada vez (id e horário). Num banco novo."""
    settings.db_path = str(Path(settings.db_path).with_name(f"jobs{len(list(Path(settings.db_path).parent.glob('*.db')))}.db"))
    orch, _ = orchestrator(settings)
    orch.order_catalog = catalog
    created = (await orch._create_jobs_from_appointments(slots))["jobs"]
    return [{k: v for k, v in j.items() if k not in ("id", "created_at", "updated_at")} for j in created]


async def test_a_guia_da_consulta_continua_igual(settings) -> None:
    """Regra 8: com ou sem as guias separadas, a guia da consulta sem pedido é a mesma de antes."""
    slots = [
        horario(tipo, f"{n}{m}", conv, esp)
        for n, (tipo, esp) in enumerate((
            ("Consulta", "Ginecologia e Obstetrícia"), ("CONSULTA GINECOLOGIA", "Ginecologia"), ("PRIMEIRA CONSULTA - 20 MIN", "Obstetrícia"),
            ("Retorno", "Ginecologia"), ("Consulta Pré-natal", "Obstetrícia"), ("Consulta", "Pediatria"), ("Consulta cardiológica", "Ginecologia"),
            ("Consulta", "Nutrição"), ("US Transvaginal", "Ginecologia"), ("Colposcopia por vídeo", "Ginecologia"),
        ), 1)
        for m, conv in enumerate(("Saúde Caixa", "INAS - GDF", "TJDF", "Postal Saúde", "Amil", "PARTICULAR", "Convênio Sem Portal"))
    ]
    before, now = await jobs_of(settings, slots, catalog=None), await jobs_of(settings, slots)
    # Como a clínica usa hoje, sem acrescentar a triagem: tudo igual a antes, e nenhuma guia a mais.
    assert GuideOrchestrator(settings).order_catalog.data == EM_USO.data
    assert await jobs_of(settings, slots, catalog=EM_USO) == before
    separate = [j for j in now if j["metadata"].get("guia")]
    assert before and [j for j in now if j not in separate] == before
    assert {j["metadata"]["guia"] for j in separate} == {"triagem"}
    # A triagem só entra na consulta de gineco ou obstetrícia, e nunca em TJDFT (dá glosa), Postal, Amil, particular ou convênio sem portal.
    assert sorted(j["igut_appointment_id"] for j in separate) == sorted(f"{n}{m}-triagem" for n in (1, 2, 3, 5) for m in (0, 1))


@pytest.mark.parametrize(("conv", "consulta", "leva_triagem"), [("TJDF", "90050390", False), ("INAS - GDF", "10101012", True), ("SAUDE CAIXA", "10101012", True)])
async def test_consulta_com_coleta_e_exame_vira_uma_guia_para_cada_um(settings, conv: str, consulta: str, leva_triagem: bool) -> None:
    """O TJDFT glosa a triagem: ela some mesmo quando está lançada no iGUT, e as outras guias continuam."""
    names = ["CONSULTA GINECOLOGIA", "Coleta de material cérvico-vaginal", "Oximetria Não Invasiva", "US - Transvaginal (útero, ovário, anexos e vagina)"]
    codes = [consulta, "41301099", "41401514", "40901300"]
    slot = horario(" ".join(names), conv=conv, explicit_tuss_codes=codes, procedures=[{"name": n, "tuss_code": c} for n, c in zip(names, codes, strict=True)])
    other = {"patient": {"id": "3", "name": "Outra Pessoa", "cpf": "111.444.777-35", "phone": ""}}
    exam = horario("US Mamária + Triagem", "778", explicit_tuss_codes=["40901114", "41401514"], **other)
    made = await jobs_of(settings, [slot, exam])
    seen = [(j["igut_appointment_id"], j["appointment_type"].split(":")[0], j["procedure_codes"], j["metadata"].get("igut_parent_id")) for j in made]
    assert seen == [
        ("777", "Consulta", [consulta], None), *([("777-triagem", "Triagem", ["41401514"], "777")] if leva_triagem else []),
        ("777-coleta", "Coleta de preventivo", ["41301099"], "777"),
        ("777-exame", "Exame", [], "777"),  # o código vem de "Códigos", no iGUT, junto com o pedido
        ("778", "US Mamária + Triagem", ["40901114"], None), ("778-triagem", "Triagem", ["41401514"], "778"),
    ]
    needs = {j["igut_appointment_id"]: ROUTER.resolve(j["insurance_name"], j["specialty"], j["appointment_type"], j["procedure_codes"] or None) for j in made}
    assert [k for k, route in needs.items() if not route.requires_medical_order_attachment] == ["777"]


async def test_confere_todas_as_guias_em_analise_e_nao_so_as_mais_novas(settings) -> None:
    orch, _ = orchestrator(settings)
    for n in range(130):
        saved, _ = orch.store.upsert_job(job(id=f"j{n}", igut_appointment_id=str(n)))
        orch.store.update_job(saved.id, status=GuideJobStatus.IN_ANALYSIS)

    async def process(job_id: str, **_) -> dict:
        return {"job": {"status": "IN_ANALYSIS"}}

    orch.process_job = process
    assert (await orch.recheck_in_analysis_jobs())["checked"] == 130


async def test_cada_guia_leva_o_seu_pedido_ao_portal(drive, settings) -> None:
    """Saúde Caixa: a consulta vai sem pedido; a triagem e a coleta, cada uma com o seu pedido (pelo conector, sem IA)."""
    orders = {order_file_name(HOJE, f"777-{g}"): order_pdf([*LINHAS[:2], g]) for g in ("triagem", "coleta")}
    folder = drive.patient(f"PACIENTE - {CPF}", {"documentos": []}, {DO_CRM: b"%PDF-crm", **orders})
    files = drive.orders(folder)
    docs = [
        {"categoria": "pedido_medico", "drive_file_id": files[order_file_name(HOJE, f"777-{g}")]["id"],
         "ocr_campos": {"codigos_tuss": [code], "medico": MARCONDES, "cids": [cid], "data_pedido": HOJE.isoformat()}}
        for g, code, cid in (("triagem", "41401514", "R06.0"), ("coleta", "41301099", "Z01.4"))
    ]
    drive.inside(folder)["ficha_paciente.json"]["data"] = json.dumps({"documentos": docs}).encode()
    settings.openai_api_key = "x"
    orch, _ = orchestrator(settings)
    sent: dict[str, tuple] = {}

    async def caixa(**call) -> PortalExecutionResult:
        order = call.get("order")
        sent[call["job"].igut_appointment_id] = (call["job"].procedure_codes, Path(order["pdf"]).read_bytes() if order else None,
                                                 order and order["cid"])
        return PortalExecutionResult(final_status="IN_ANALYSIS", guide_number="1")

    orch._execute_benner_wes = caixa
    slot = horario("Consulta com coleta de preventivo", date=HOJE.isoformat())
    for created in (await orch._create_jobs_from_appointments([slot]))["jobs"]:
        assert (await orch.process_job(created["id"]))["job"]["status"] == GuideJobStatus.IN_ANALYSIS
    triagem, coleta = orders.values()
    assert sent == {
        "777": (["10101012"], None, None),  # a consulta, pelo mesmo caminho de antes e sem pedido
        "777-triagem": (["41401514"], triagem, "R06.0"), "777-coleta": (["41301099"], coleta, "Z01.4"),
    }
    assert orch.browser_agent.calls == []


async def test_fechar_a_guia_separada_nao_mexe_na_da_consulta(settings, tmp_path) -> None:
    pdf, scripts, sent = tmp_path / "guia.pdf", [], []
    pdf.write_bytes(order_pdf())

    files: list[str] = []  # "Arquivos e Imagens" do atendimento

    class Page:
        url = "https://igut.exemplo/"

        async def evaluate(self, script, *_):
            if script is igut_web._PDF_ROWS:
                return list(files)
            if script is igut_web._CLOSE_WINDOWS:  # deixar a tela limpa no fim não grava nada
                return None
            scripts.append(script)
            return {"ok": True, "pid": "2"}

    class Request:
        async def post(self, url, *, multipart, timeout):
            async def text() -> str:
                return "1"

            sent.append((url.rsplit("/", 1)[1], multipart["prontuariopdfNome"].split(" DR")[0][:11], multipart["prontuariopdfConsultaid"]))
            files.append(f"{multipart['prontuariopdfNome']} DOCUMENTOS {multipart['prontuariopdfObs']}")
            return SimpleNamespace(ok=True, status=200, text=text)

    class Scraper(IgutWebScraper):
        async def __aenter__(self):
            self._page, self._context = Page(), SimpleNamespace(request=Request())
            return self

        async def __aexit__(self, *_):
            return None

    orch, _ = orchestrator(settings)
    orch._igut_scraper = lambda **_: Scraper(base_url="https://igut.exemplo", dry_run=False)
    guide, _ = orch.store.upsert_job(
        job(igut_appointment_id="777-triagem", appointment_type="Triagem", metadata={"guia": "triagem", "igut_parent_id": "777"})
    )
    authorized = PortalExecutionResult(final_status="AUTHORIZED", guide_number="55", pdf_local_path=str(pdf))
    result = await orch.igut_close_guide(guide, authorized, dry_run=False)
    assert sent == [("2", "AUT TRIAGEM", "777")] and result["pdf_uploaded"] and result["pdf_conferido"]
    # Só abriu o agendamento para achar a paciente: nem o status nem os códigos da consulta mudaram.
    assert len(scripts) == 2 and not result["status_changed"] and not result["codigos_guia_filled"] and result["success"] is False
    assert "na aba da guia de triagem, o número 55" in result["errors"][0]
    said = await orch.notifier.notify_guide_authorized(guide, authorized)
    assert "na aba da guia de triagem, o número 55" in said["text"]
    assert "Falta lançar" not in (await orch.notifier.notify_guide_authorized(job(), authorized))["text"]


async def test_codigo_informado_depois_na_agenda_chega_ao_job_parado(settings) -> None:
    orch, _ = orchestrator(settings)
    slot = {
        **appt("US Transvaginal", aid="777"), "card_number": "0045012345678901", "unit": {"name": "Asa Norte"}, "explicit_tuss_codes": [],
    }
    await orch._create_jobs_from_appointments([slot])
    [created] = orch.store.list_jobs()
    assert created.procedure_codes == []
    await orch._create_jobs_from_appointments([{**slot, "explicit_tuss_codes": ["40901300"]}])
    [updated] = orch.store.list_jobs()
    assert updated.id == created.id and updated.procedure_codes == ["40901300"]


def test_carteirinha_do_agendamento_so_entra_quando_falta_outra() -> None:
    def cards(dossier: dict | None = None, **changes):
        agenda = {"agenda_card_number": "0099 8877-6655", "agenda_card_validity": changes.pop("validade", "")}
        result, codes = audit([MEU], dossier, metadata=agenda, **changes)
        return result.extracted_card_number, codes

    assert cards(card_number="") == ("0099 8877-6655", [])
    # Sem outra carteirinha, a validade do agendamento vale; com outra, não bloqueia o que antes passava.
    assert cards(card_number="", validade="01/01/2020") == ("0099 8877-6655", ["EXPIRED_CARD"])
    assert cards(validade="01/01/2020") == ("0045012345678901", ["CARD_NUMBER_MISMATCH"])
    assert cards({"convenio_atual": {"numero_carteirinha": "009988776655"}}, card_number="") == ("009988776655", [])
    result, _ = audit([MEU], metadata={"agenda_card_number": "111111111"})
    assert result.approved  # só avisa


async def test_carteirinha_do_agendamento_vai_da_agenda_ao_job(settings) -> None:
    from core.connectors.igut_api import IgutApiConnector

    raw = {
        "Agendamento": {"id": "777", "data": f"{HOJE:%Y-%m-%d}", "numerocarteiraconvenio": "009988776655", "datavalidade": "31/12/2030"},
        "Paciente": {"id": "2", "nome": "Paciente Teste Silva", "cpf": "529.982.247-25"},
        "Profissional": {"id": "1", "nome": MARCONDES}, "Convenio": {"nome": "Postal Saúde"},
    }
    [slot] = IgutApiConnector(settings)._normalize_many([raw])
    assert (slot["card_number"], slot["agenda_card_number"], slot["agenda_card_validity"]) == ("", "009988776655", "31/12/2030")
    orch, _ = orchestrator(settings)
    # A recepção digitou a carteirinha depois que o job já existia.
    await orch._create_jobs_from_appointments([{**slot, "agenda_card_number": "", "agenda_card_validity": ""}])
    await orch._create_jobs_from_appointments([slot])
    [created] = orch.store.list_jobs()
    assert created.metadata["agenda_card_number"] == "009988776655" and created.metadata["patient_id"] == "2"


async def test_carteirinha_do_igut_completa_a_ficha_sem_trocar_a_que_existe(drive, settings, respostas, igut, capsys) -> None:
    from playwright.async_api import async_playwright

    plan = CAT.plan(appt("US Transvaginal", aid="777"))
    igut.slots = {
        "777": {"Consulta": {"numerocarteiraconvenio": "009988776655", "datavalidade": "31/12/2030"}, "Paciente": {"id": "2", "numerocarteiraconvenio": "1"}},
    }
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await page.goto(settings.igut_web_url)
        card = await programa.insurance_card(page, plan)
        assert card == ("009988776655", "31/12/2030")
        # Sem nada no agendamento, vale o cadastro. De outra pessoa, não usa.
        igut.slots["777"] = {"Consulta": {}, "Paciente": {"id": 2, "numerocarteiraconvenio": "123456789"}}
        assert await programa.insurance_card(page, plan) == ("123456789", "")
        igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": "5"}, "Paciente": {"id": "1"}}
        assert await programa.insurance_card(page, plan) == ("", "") and "outra pessoa" in capsys.readouterr().out
        await browser.close()

    pdf = Path(settings.downloads_dir)
    pdf.mkdir(exist_ok=True)
    pdf = pdf / "x.pdf"
    pdf.write_bytes(order_pdf())
    empty = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    await programa.send_to_drive(settings, plan, pdf, HOJE, card=card)
    saved = drive.ficha(empty)["convenio_atual"]
    assert (saved["numero_carteirinha"], saved["validade"], saved["origem"]) == ("009988776655", "31/12/2030", "igut_agendamento")

    drive.items.clear()
    kept = {"numero_carteirinha": "0045012345678901", "operadora": "POSTAL"}
    full = drive.patient(f"PACIENTE TESTE - {CPF}", {"convenio_atual": kept, "documentos": []})
    await programa.send_to_drive(settings, plan, pdf, HOJE, card=card)
    assert drive.ficha(full)["convenio_atual"] == kept and "Não troquei" in capsys.readouterr().out


# ---------------------------------------------------------------------- caminho inteiro


TELA_DA_AGENDA = """<!doctype html><title>agenda</title>
<form id=formPacienteAgendado><input id=consultaIdPacienteAgendado><input id=idPacienteAgendado>
<select id=consultaestadoavulsoPacienteAgendado><option value=1>Agendado</option><option value=5>Em Análise</option><option value=7>Autorizado</option></select></form>
<div id=myModalExamesNovo style="display:none"><form id=formSelecionarExames><input name=ConsultaGuiaOperadora><input name=Consultasenha>
<input name=Consultadataautorizacao><input name=Consultavalidadedasenha><div><label>8- Carteirinha</label><input name=Consultacarteira></div></form><button onclick="salvarExamesPai()">Salvar</button><button>Fechar</button></div>
<script>
const el = id => document.getElementById(id); let guia = '';
const manda = (url, dados) => fetch(url, {method: 'POST', body: new URLSearchParams(dados)});
async function consultasAgendadas(id) {  // como no iGUT: o reset do formulário não limpa os campos escondidos, e a resposta chega depois
 const s = el('consultaestadoavulsoPacienteAgendado'); s.innerHTML = '<option value=" ">STATUS</option>'; s.value = ' ';
 await new Promise(r => setTimeout(r, 300));
 const dono = await (await fetch('/dono/' + id)).text(), j = await (await fetch('/consultas/agendada/' + id)).json();
 s.innerHTML = '<option value=" ">STATUS</option><option value=1>Agendado</option><option value=5>Em Análise</option><option value=7>Autorizado</option>';
 s.value = ((j.Consulta || {}).consultaestadoavulso_id) || ' '; el('idPacienteAgendado').value = dono; el('consultaIdPacienteAgendado').value = id; }
async function salvarPacienteAgendado() { const id = el('consultaIdPacienteAgendado').value;
 const r = await (await manda('/consultas/editagendada/' + id, {estado: el('consultaestadoavulsoPacienteAgendado').value})).text();
 if (r === 'OUTROSAGENDAMENTOS') {  // como no iGUT: a pergunta aparece depois de salvar
  const d = document.createElement('div'); d.className = 'jconfirm jconfirm-open'; d.innerHTML = '<div>Status do Agendamento Esse paciente tem outros agendamentos nesse mesmo dia, você deseja replicar o status desse agendamento para os demais?</div><div class="jconfirm-buttons"><button>OK</button><button>cancelar</button></div>';
  window.perguntou = 1; const [ok, no] = d.querySelectorAll('button'); ok.onclick = () => { fetch('/consultas/replicarstatus/' + id); d.remove(); }; no.onclick = () => d.remove(); document.body.append(d); } }
function abrirCodigoeGuia(id) { guia = id; el('myModalExamesNovo').style.display = ''; }
function salvarExamesPai() { if (!window.vencida) manda('/consultas/salvarexames/' + guia, new FormData(el('formSelecionarExames'))); }
</script>"""


class FakeIgut:
    """Réplica das telas mais as consultas de leitura do iGUT, com os formatos vistos no iGUT real em 23/12/2026."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.only_by_cpf = False
        self.off: dict[str, dict] = {}
        self.codes: dict[str, list[tuple[str, str]]] = {}
        # "Códigos para Atendimento" do convênio, como no GDF real (28/12/2026): código, nome, valor e tabela
        self.table_codes: set[str] = set()  # tabela completa do convênio no iGUT
        self.insurance_codes = [("50000560", "CONSULTA AMBULATORIAL POR NUTRICIONISTA"), ("20101090", "Avaliaçao da Composiçao Corporal Por Antropometria"),
                                ("20101104", "Avaliaçao da Composiçao Corporal Por Bioimpedanciometria"), ("41301048", "Bioimpedanciometria (ambulatorial) Exame"),
                                ("40901300", "US - Transvaginal")]
        self.linked: dict[str, list[str]] = {}  # guias vinculadas a cada atendimento
        self.guides: dict[str, dict[str, str]] = {}  # "Códigos e Guia" de cada atendimento
        self.owner = {"777": "2"}  # de quem é cada horário
        self.status: dict[str, str] = {}
        self.uploads: list[str] = []  # PDFs em "Arquivos e Imagens"
        self.patient_files: dict[str, bytes] = {}  # o que já está em "Arquivos e Imagens": "28/12/2026 AUT CONSULTA - DRA X (05/01)"
        self.appointments: dict[int, list[dict]] = {2: [], 3: []}  # os outros atendimentos da paciente: 2 = feitos, 3 = marcados
        self.closed_places: set[str] = set()  # lugares do iGUT que não abrem: "arquivos", "registro", "codigos_e_guia"
        self.forgets_guide = False  # a tela diz que salvou, mas o iGUT não guardou
        self.required = False  # falta um campo obrigatório no agendamento
        self.same_day = False  # a paciente tem outros horários no mesmo dia: o iGUT pergunta se replica o status
        self.forgets_dates = False  # o iGUT guarda o número, mas fica com as datas antigas
        self.replicated = 0
        self.visits: list[tuple[date, str]] | None = []  # aba Atendimentos: dia e tipo; None = a lista não veio
        self.slots: dict[str, dict] = {}
        self.when_saved: bytes | None = None  # PDF que o iGUT gera ao salvar; sem ele, sai com o que foi mandado da tela
        self.prints = False  # True: gera o PDF com o que foi mandado da tela
        self.signed = "S"
        self.save_answer: tuple[int, bytes] | None = None  # resposta errada no lugar da normal
        self.closes = True
        self.sent: list[dict[str, str]] = []  # o que a tela mandou salvar
        self.finished = 0
        self.autosaves = 0
        self.printing: dict[str, bytes | None] = {}
        self.files: dict[str, bytes] = {}
        self.address = ""

    def save(self, number: str, pdf: bytes | None, day: date = HOJE, *, kind: str = "EXAMES", cpf: str = CPF) -> None:
        self.orders[f"{kind}/{number}"] = {"pdf": pdf, "day": day, "cpf": cpf}

    def receive(self, kind: str, sent: dict[str, str]) -> tuple[int, str, bytes, dict]:
        """Salvar: o pedido entra no Prontuário na hora, mas o PDF só nasce quando a página pede para imprimir."""
        number = str(900 + len(self.sent))
        self.sent.append(sent)
        if self.save_answer:
            return self.save_answer[0], "text/html", self.save_answer[1], {}
        body = [*sent.get("itens", "").split("|"), f"Obs: {sent.get('obs', '')}", *sent.get("Relatoriosmedico", "").splitlines()]
        made = order_pdf([*LINHAS[:2], *(normalize_text(x) for x in body), LINHAS[4]], signer=MARCONDES if self.signed == "S" else "")
        self.save(number, None, kind=kind)
        self.printing[f"{kind}/{number}"] = made if self.prints else self.when_saved
        place = "procedimentos/exames" if kind == "EXAMES" else "consultas/relatoriomedico"
        answer = {"ultimo_id": number, "assinado_digital": self.signed, "url_file_get": f"/{place}/{number}?salvar=SIM"}
        return 200, "text/html; charset=utf-8", json.dumps(answer).encode(), {}

    def answer(self, method: str, target: str, body: str = "") -> tuple[int, str, bytes, dict]:
        path = unquote(urlsplit(target).path)
        html = "text/html; charset=utf-8"
        if method == "POST" and path in ("/procedimentos/examesadd/9", "/consultas/edit/9"):
            sent = {k: v[0] for k, v in parse_qs(body).items()}
            if "sozinho" in sent:  # a gravação automática da consulta que está na tela
                self.autosaves += 1
                return 200, html, b"", {}
            return self.receive("EXAMES" if "examesadd" in path else "RELATORIOS", sent)
        if match := re.fullmatch(r"/(procedimentos/exames|consultas/relatoriomedico)/(\d+)", path):
            key = f"{'EXAMES' if 'exames' in match[1] else 'RELATORIOS'}/{match[2]}"
            self.orders[key]["pdf"] = self.printing.pop(key, None)
            return 200, "application/pdf", b"%PDF-", {}
        if method == "POST" and path == "/consultas/finalizaratendimento/9":
            self.finished += self.closes
            return 200 if self.closes else 500, html, b"", {}
        if path == "/igut_replica.html":
            return 200, html, (ROOT / "tests/fixtures/igut_replica.html").read_bytes(), {}
        if path == "/":
            return 200, html, TELA_DA_AGENDA.encode(), {}
        if path.startswith("/dono/"):
            return 200, html, self.owner.get(path[6:], "").encode(), {}
        if method == "POST" and (match := re.fullmatch(r"/consultas/editagendada/(\d+)", path)):
            if self.required:
                return 200, html, b"ERRO_estadocivil", {}  # o servidor recusa, mas a tela diz que salvou
            self.status[match[1]] = body
            self.slots[match[1]] = {"Consulta": {"consultaestadoavulso_id": parse_qs(body)["estado"][0]}}
            return 200, html, b"OUTROSAGENDAMENTOS" if self.same_day else b"1", {}
        if path.startswith("/convenios/calculartabelacompleta/"):  # a tabela completa do convênio (botão Buscar)
            wanted = parse_qs(urlparse(path).query).get("p", [""])[0] if "?" in path else ""
            rows = "".join(f'<tr><td></td><td>{c} </td><td>x</td><td>1</td><td>22</td><td><input type="hidden" id="todos_codigo_{n}"  value="{c}"></td></tr>'
                           for n, c in enumerate(sorted(self.table_codes), 1) if not wanted or c == wanted)
            return 200, html, (rows or '<tr><td colspan="6">Nenhum resultado encontrado</td></tr>').encode(), {}
        if path.startswith("/convenios/codigosatendimento/"):
            rows = "".join(f"<tr><td>{code}</td><td>{name}</td><td>10,00</td><td>22</td></tr>" for code, name in self.insurance_codes)
            return 200, html, f"<table><tr><th>Código</th><th>Nome</th></tr>{rows}</table>".encode(), {}
        if path.startswith("/consultas/replicarstatus/"):
            self.replicated += 1
            return 200, html, b"{}", {}
        if method == "POST" and (match := re.fullmatch(r"/consultas/salvarexames/(\d+)", path)):
            if self.forgets_guide:
                return 200, html, json.dumps({"status": "ERRO", "erro": "Senha obrigatória"}).encode(), {}
            self.guides[match[1]] = {k: v[0] for k, v in parse_qs(body).items() if not (self.forgets_dates and "data" in k)}
            return 200, html, b'{"status": "OK"}', {}
        if method == "POST" and path == "/unidades/salvarprontuariospdf/2":
            self.uploads.append(path)
            sent = dict(re.findall(r'name="(prontuariopdf\w+)"\r\n\r\n(.*?)\r\n', body))
            self.patient_files[f"{HOJE:%d/%m/%Y} {sent.get('prontuariopdfNome', '')} {sent.get('prontuariopdfObs', '')}"] = b"%PDF-guia"
            return 200, html, b"1", {}
        if path == "/pacientes/lista":
            rows = ["PACIENTE TESTE SILVA|111.111.111-11|1|77|PARTICULAR||x", "PACIENTE TESTE SILVA|529.982.247-25|2|77|PARTICULAR||x"]
            if self.only_by_cpf:  # há cadastros que o iGUT só acha pelo CPF com pontos
                rows = [r for r in rows if r.split("|")[1] == parse_qs(urlsplit(target).query).get("query", [""])[0]] or ["|||"]
            return 200, html, json.dumps({"query": "x", "suggestions": rows}).encode(), {}
        if match := re.fullmatch(r"/pacientes/prontuario/([12])", path):
            rows = "".join(
                f"<tr><td><input type=checkbox value={k.split('/')[1]}></td><td title='A, , +-1'><center><a href='#'>{o['day']:%d/%m/%Y} <br></a></center></td>"
                f"<td>MEDICO</td><td><a href='/consultas/arquivopdf/{k.split('/')[1]}/{k.split('/')[0]}' target=_blank>PDF</a></td></tr>"
                for k, o in (self.orders if match[1] == "2" else {}).items()
            )
            head = "".join(f"<th>{h}</th>" for h in ("", "#", "Nº Guia", "Data", "Baixa", "Nt. Fiscal", "Lote", "Medico", "Convenio", "Unidade", "Tipo", ""))
            seen = "".join(
                f"<tr><td></td><td>1</td><td></td><td> {day:%d/%m/%Y} </td><td></td><td></td><td></td><td>MEDICO</td><td>X</td><td>Asa Norte</td><td>{kind}</td><td></td></tr>"
                for day, kind in self.visits or []
            )
            visits = "" if self.visits is None else f"<table><tr>{head}</tr>{seen}</table>"
            return 200, html, f"{visits}<table>{rows}</table>".encode(), {}
        if path.startswith("/consultas/dadosconsulta/") and "arquivos" not in self.closed_places:
            rows = "".join(f"<tr><td>{name}</td><td><a href='/integracaos/s3/arquivo{n}.pdf'>ver</a></td></tr>" for n, name in enumerate(self.patient_files))
            return 200, html, f"<table>{rows}</table>".encode(), {}
        if match := re.fullmatch(r"/integracaos/s3/arquivo(\d+)\.pdf", path):
            return 200, "application/pdf", list(self.patient_files.values())[int(match[1])], {}
        if (match := re.fullmatch(r"/logs/logdetalhado/CONSULTA_AGENDADA/(\d+)/undefined/undefined", path)) and "registro" not in self.closed_places:
            made = self.guides.get(match[1])
            row = f"<tr><td>ALTERACAO_GUIA</td><td><a onclick=\"verLogDetalhado('{match[1]}')\">ver</a></td></tr>" if made else ""
            return 200, html, f"<table><tr><td>INCLUSAO</td></tr>{row}</table>".encode(), {}
        if match := re.fullmatch(r"/logs/diff/(\d+)", path):
            rows = "".join(f"<tr><td>{k}</td><td></td><td>{v}</td></tr>" for k, v in self.guides[match[1]].items())
            return 200, html, f"<table>{rows}</table>".encode(), {}
        if path.startswith("/consultas/agendada/"):
            return 200, html, json.dumps(self.slots.get(path.rsplit("/", 1)[1], {})).encode(), {}
        if path in ("/consultas/inativacoesdopaciente/1", "/consultas/inativacoesdopaciente/2"):
            return 200, "application/json", json.dumps({"ok": True, "inativados": self.off or []}).encode(), {}
        if match := re.fullmatch(r"/consultas/arquivopdf/(\d+)/(\w+)", path):
            order = self.orders[f"{match[2]}/{match[1]}"]
            if order["pdf"] is None:
                return 200, html, b"<html>sem arquivo</html>", {}
            kind = "exames" if match[2] == "EXAMES" else "relatoriomedico"
            name = f"{kind}_{match[1]}_{order['day']:%Y%m%d}_777_2_{order['cpf']}_PACIENTE TESTE SILVA.pdf"
            self.files["/guardado/" + name] = order["pdf"]
            return 302, html, b"", {"Location": "/guardado/" + quote(name)}
        if method == "POST" and (match := re.fullmatch(r"/consultas/examesnovo/(\d+)/CONSULTA", path)) and "codigos_e_guia" not in self.closed_places:
            rows = self.codes.get(match[1], [])
            fields = "".join(
                f"<article><input name=exameTabela{n} value=22><input name=exame{n} value='{code}'><input name=exameDesc{n} value='{name}'>"
                + "".join(f"<input name=exameQtd{n} value='{q}'>" for q in qty) + "</article>"  # a quantidade, quando o teste diz
                for n, (code, name, *qty) in enumerate(rows, 1)
            )
            tabs = "".join(
                f"<li><a data-toggle='tab' href='#guia{n}' onclick='calcularTotaisExames({child});'>GUIA</a></li>"
                for n, child in enumerate([match[1], *self.linked.get(match[1], [])])
            )
            top = "".join(f"<input name={k} value='{v}'>" for k, v in self.guides.get(match[1], {}).items())
            return 200, html, f"<ul>{tabs}</ul>{top}<input id=ultimo_seq_pai value={len(rows)}><div id=linhaExame0>{fields}</div>".encode(), {}
        if path in self.files:
            return 200, "application/pdf", self.files[path], {"Content-Disposition": 'attachment; filename="pedido.pdf"'}
        return 404, html, b"", {}


@pytest.fixture
def igut(settings, monkeypatch):
    fake = FakeIgut()

    async def of_patient(self, *, patient_id: str, status: int = 3, **_) -> list[dict]:
        return list(fake.appointments[status])

    monkeypatch.setattr(IgutApiConnector, "list_appointments_by_patient", of_patient)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(errors="replace")  # a imagem do print não é texto
            status, kind, data, extra = fake.answer(self.command, self.path, body)
            self.send_response(status)
            for name, value in {"Content-Type": kind, "Content-Length": str(len(data)), **extra}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fake.address = f"http://127.0.0.1:{server.server_port}"
    settings.igut_web_url = f"{fake.address}/igut_replica.html"
    yield fake
    server.shutdown()


async def test_usa_o_pedido_que_o_medico_ja_fez(settings, respostas, igut, capsys) -> None:
    from playwright.async_api import async_playwright

    plan = CAT.plan(appt("US Transvaginal", aid="777", conv="PARTICULAR"), incluir_particular=True)
    triage = CAT.plan({**appt("Consulta", aid="778", conv="PARTICULAR"), "date": HOJE.isoformat()}, incluir_particular=True)
    ontem = HOJE - timedelta(days=1)

    def dated(day: date, exam: str = "ECOGRAFIA TRANSVAGINAL", cid: str = "Obs: CID: Z01.4") -> list[str]:
        return [*LINHAS[:2], exam, cid, f"Brasília, {day:%d/%m/%Y}"]

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await page.goto(settings.igut_web_url)

        async def offered(which=plan) -> tuple[bool, str]:
            programa.DONE_FILE.unlink(missing_ok=True)
            respostas["_perguntas"].clear()
            used = await programa.use_existing(page, settings, which)
            return used, " ".join(respostas["_perguntas"])

        # Nada disto serve, e a pessoa nem é perguntada: outro exame, sem assinatura, antigo, inativado, sem arquivo.
        igut.save("1", order_pdf(dated(ontem, "MAMOGRAFIA")), ontem)
        igut.save("2", order_pdf(dated(ontem), signer=""), ontem)
        igut.save("3", order_pdf(dated(HOJE - timedelta(days=31))), HOJE - timedelta(days=31))
        igut.save("4", order_pdf(dated(ontem)), ontem)
        igut.off = {"EXAMES:4": {"usuario": "x"}}
        igut.save("5", None, ontem)
        igut.save("6", order_pdf(dated(ontem, "ENCAMINHO PARA AVALIAÇÃO")), ontem, kind="RELATORIOS")
        assert await offered() == (False, "") and "sem assinatura digital: não serve" in capsys.readouterr().out

        # Um pedido que bate em tudo: ENTER usa, "n" faz outro.
        igut.save("7", order_pdf(dated(ontem)), ontem)
        respostas["sem fazer outro"] = "n"
        assert (await offered())[0] is False
        respostas["sem fazer outro"] = ""
        assert (await offered())[0] is True
        done = programa.load_done()["777"]
        assert (done["assinado_em"], done["igut"], done["ja_existia"]) == (ontem.isoformat(), "EXAMES/7", True)
        # O mesmo pedido não serve para outro atendimento.
        programa.DONE_FILE.unlink()
        programa.mark("555", assinado_em=ontem.isoformat(), pdf="x.pdf", igut="EXAMES/7")
        respostas["_perguntas"].clear()
        assert await programa.use_existing(page, settings, plan) is False and respostas["_perguntas"] == []

        # O médico também pede por escrito, na aba Relatorio. Depois de salvar, porém, só vale o que saiu da aba Exames.
        del igut.orders["EXAMES/7"]
        igut.save("17", order_pdf(dated(ontem, "SOLICITO: ECOGRAFIA TRANSVAGINAL. CID Z01.4", "-")), ontem, kind="RELATORIOS")
        assert (await offered())[0] is True and programa.load_done()["777"]["igut"] == "RELATORIOS/17"
        found = [o.key for o in await IgutRecords(page).orders(plan, ontem, made_here=True)]
        assert "RELATORIOS/17" not in found and "EXAMES/1" in found

        # Bate só em parte (sem CID): mostra a dúvida, e ENTER sozinho não usa.
        del igut.orders["RELATORIOS/17"]
        igut.save("8", order_pdf(dated(ontem, cid="Obs:")), ontem)
        respostas["Usar este pedido? [s/N]"] = ""
        used, asked = await offered()
        assert not used and "[s/N]" in asked and "CID Z01.4" in capsys.readouterr().out

        # A triagem é de cada consulta: vale a que foi pedida depois da consulta anterior.
        # (o PDF de mentira estraga o til; nos de verdade, "NÃO" foi lido certo)
        igut.save("9", order_pdf([*LINHAS[:2], "- OXIMETRIA NAO INVASIVA", "CID: R06.0", f"{ontem:%d/%m/%Y}"]), ontem, kind="RELATORIOS")
        igut.visits = [(ontem, "Consulta Ginecologia"), (HOJE - timedelta(days=60), "Consulta")]
        assert await offered(triage) == (False, "")  # já foi usada na consulta de ontem
        igut.visits = None
        assert await offered(triage) == (False, "")  # sem a lista de consultas, só vale um pedido de hoje
        igut.visits = [(HOJE - timedelta(days=2), "CONSULTA"), (ontem, "Emergência")]  # ontem, só abriram para fazer o pedido
        assert (await offered(triage))[0] is True and programa.load_done()["778-triagem"]["igut"] == "RELATORIOS/9"
        # A ficha da enfermagem também fala em triagem e oximetria, mas não é pedido.
        del igut.orders["RELATORIOS/9"]
        igut.save("18", order_pdf([*LINHAS[:2], "TRIAGEM IDADE GESTACIONAL: 20 SEMANAS", "OXIMETRIA: 97", f"{ontem:%d/%m/%Y}"]), ontem, kind="RELATORIOS")
        assert await offered(triage) == (False, "")

        # PDF de outra pessoa no lugar do dela: para.
        igut.orders = {}
        igut.save("10", order_pdf(dated(ontem)), ontem, cpf="11144477735")
        with pytest.raises(OrderPreparationError, match="outro CPF"):
            await offered()
        stranger = CAT.plan({**appt("Triagem"), "patient": {"name": "Paciente Teste Silva", "cpf": "111.444.777-35"}})
        with pytest.raises(OrderPreparationError, match="Não achei no iGUT um cadastro"):
            await IgutRecords(page).orders(stranger, HOJE)

        # Códigos: o de consulta não vale para o exame.
        igut.codes["777"] = [("90050390", "CONSULTA GINECOLOGIA"), ("4.09.01.300", "US - Transvaginal (útero, ovário)"), ("10101012", "Consulta")]
        assert await programa.order_codes(page, ROUTER, plan) == ["40901300"]
        # O código da triagem já está na regra. O do exame de uma consulta está na guia vinculada a ela.
        assert await programa.order_codes(page, ROUTER, triage) == ["41401514"]
        _, exam = CAT.orders(appt("Consulta + US Transvaginal", aid="779"))
        igut.codes["779"] = [("10101012", "Consulta")]
        assert await programa.order_codes(page, ROUTER, exam) == [] and "Coloque lá" in capsys.readouterr().out
        igut.linked["779"] = ["5001", "5002"]
        igut.codes |= {"5001": [("41401514", "OXIMETRIA NÃO INVASIVA")], "5002": [("40901300", "US - Transvaginal")]}
        assert await programa.order_codes(page, ROUTER, exam) == ["40901300"]
        await browser.close()


@pytest.mark.parametrize("guardado", [True, False], ids=["pdf_no_prontuario", "pessoa_baixa"])
async def test_do_preenchimento_ate_o_portal(guardado, drive, settings, respostas, igut, tmp_path, capsys) -> None:
    from playwright.async_api import async_playwright

    address, files = igut.address, igut.files
    igut.codes["777"] = [("40901300", "US - Transvaginal")]
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    files["/errado"] = order_pdf([LINHAS[0], "Paciente: Outra Pessoa Qualquer", *LINHAS[2:]])
    files["/certo"] = order_pdf()
    igut.when_saved = files["/certo"] if guardado else None
    plan = CAT.plan(appt("US Transvaginal", aid="777", conv="PARTICULAR"), incluir_particular=True)
    baixados = Path(settings.downloads_dir) / "pedidos_medicos" / "777"

    async with async_playwright() as pw:
        # Como no uso real: um Chrome à parte, e o sistema se liga a ele.
        chrome = subprocess.Popen([
            pw.chromium.executable_path, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={tmp_path / 'perfil'}",
            "--no-first-run", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            port_file = tmp_path / "perfil" / "DevToolsActivePort"
            for _ in range(100):
                if port_file.exists() and port_file.read_text().count("\n"):
                    break
                await asyncio.sleep(0.1)
            browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port_file.read_text().splitlines()[0]}")

            def page():
                return next(p for p in browser.contexts[0].pages if "igut" in p.url)

            async def doctor_saves() -> str:
                """O médico clica em salvar e responde 'OK' à pergunta do navegador."""
                assert await page().evaluate("[window.salvou, window.finalizou].every(x => x === undefined)")
                human = await browser.contexts[0].new_cdp_session(page())
                await human.send("Page.enable")
                loop = asyncio.get_running_loop()
                human.on("Page.javascriptDialogOpening", lambda _: loop.call_later(
                    0.5, lambda: loop.create_task(human.send("Page.handleJavaScriptDialog", {"accept": True}))
                ))
                await page().evaluate("setTimeout(() => { if (confirm('Salvar?')) document.querySelector('#salvar').click(); })")
                await asyncio.sleep(1.5)
                return ""

            downloads = ["/errado", "/certo"]

            async def person_downloads() -> str:
                before = newest_pdf(baixados)
                await page().evaluate("u => { const a = document.createElement('a'); a.href = u; document.body.append(a); a.click(); }", address + downloads.pop(0))
                for _ in range(50):
                    await asyncio.sleep(0.1)
                    if newest_pdf(baixados) != before:
                        break
                return ""

            respostas.update({"Entre no iGUT": "", "Só depois que ele salvar": doctor_saves, "Depois de baixar": "p"})
            await programa.run_orders(browser, settings, "Asa Norte", [plan])
            assert await page().evaluate("window.salvou === 1 && window.finalizou === undefined")

            if not guardado:
                # O PDF ficou para depois: o pedido volta do registro, sem ser preenchido de novo e sem depender da agenda.
                waiting = programa.waiting_pdf(programa.load_done())
                assert waiting == [plan] and drive.orders(folder) == {}
                respostas["Depois de baixar"] = person_downloads
                del respostas["Só depois que ele salvar"]
                await programa.run_orders(browser, settings, "Asa Norte", waiting)
        finally:
            chrome.kill()
            chrome.wait()

    said = capsys.readouterr().out
    assert ("NÃO ENVIEI: Este PDF não traz o nome nem o CPF" in said) is not guardado and MEU in said
    assert any("Depois de baixar" in q for q in respostas["_perguntas"]) is not guardado
    assert "Códigos no iGUT: 40901300 US - Transvaginal" in said
    assert drive.ficha(folder)["documentos"][-1]["ocr_campos"]["codigos_tuss"] == ["40901300"]
    done = programa.load_done()["777"]
    # Os dados da paciente saem do registro; o número do pedido fica, para não ser usado em outro atendimento.
    assert done == {"assinado_em": done["assinado_em"], "pdf": MEU, **({"igut": "EXAMES/900"} if guardado else {})}

    # A autorização acha esse mesmo PDF e o entrega ao portal.
    orch, _ = orchestrator(settings)
    assert (await run(orch, procedure_codes=[]))["status"] == GuideJobStatus.IN_ANALYSIS
    assert orch.browser_agent.calls[0]["job"].procedure_codes == ["40901300"]  # o código veio do iGUT
    assert Path(orch.browser_agent.calls[0]["medical_order_local_path"]).read_bytes() == files["/certo"]


# ---------------------------------------------------------------------- uma aprovação para a lista do dia


def pedido(tipo: str, aid: str = "777", **changes):
    [plan] = CAT.orders({**appt(tipo, aid=aid, conv="PARTICULAR"), **changes}, incluir_particular=True)
    return plan


def test_a_aprovacao_vale_30_dias_e_so_para_o_que_foi_aprovado() -> None:
    plan, now = pedido("US Transvaginal"), datetime.now()
    approval = DailyApproval.of("  Dr.  Marcondes ", [plan])
    assert approval.por == "Dr. Marcondes" and approval.covers(plan, now.date())
    assert approval.covers(plan, now.date() + timedelta(days=30)) and not approval.covers(plan, now.date() + timedelta(days=31))
    assert not DailyApproval.of("x", [plan], em=now - timedelta(days=31)).covers(plan, now.date())
    assert not approval.covers(plan, now.date() - timedelta(days=1))
    other = {"name": "Paciente Teste Silva", "cpf": "111.444.777-35"}
    for changed in (pedido("US Transvaginal", "778"), pedido("Holter 24h"), pedido("US Transvaginal", patient=other), pedido("US Transvaginal", date="2026-12-25")):
        assert not approval.covers(changed, now.date())
    plan.exames[0].cid = "Z34"
    assert not approval.covers(plan, now.date())
    assert CPF not in repr(approval) and "Paciente" not in repr(approval)
    with pytest.raises(ValueError):
        DailyApproval.of(" ", [plan])


@pytest.fixture
async def tela(settings, igut, respostas, monkeypatch):
    """Navegador com a réplica aberta. `tela(endereço)` devolve o navegador e a página."""
    from playwright.async_api import async_playwright

    monkeypatch.setattr(programa, "IgutOrderAssistant", functools.partial(IgutOrderAssistant, timeout_ms=3000))
    respostas.update({"NÃO devem ser feitos": "", "escreva o nome": "Marcondes Junior"})
    igut.prints = True
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context()

        async def opened(query: str = ""):
            settings.igut_web_url = f"{igut.address}/igut_replica.html{query}"
            page = await context.new_page()
            await page.goto(settings.igut_web_url)
            return browser, page

        yield opened
        await browser.close()


async def test_uma_aprovacao_para_a_lista_inteira(tela, drive, settings, respostas, igut, capsys) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    igut.codes["777"] = [("40901300", "US - Transvaginal")]
    ontem = HOJE - timedelta(days=1)
    igut.save("7", order_pdf([*LINHAS[:2], "HOLTER 24H", "Obs: CID: I10", f"{ontem:%d/%m/%Y}"]), ontem)
    igut.save("8", order_pdf([*LINHAS[:2], "MAMOGRAFIA DIGITAL BILATERAL", f"{ontem:%d/%m/%Y}"]), ontem)
    broken = pedido("Cardiotocografia", "783")
    broken.exames[0].marcar = ["EXAME QUE NÃO EXISTE"]
    plans = [
        pedido("Holter 24h", "779"), pedido("US Transvaginal", "777"), pedido("Mamografia digital bilateral", "780"),
        pedido("Ecocardiograma fetal", "781"), pedido("Consulta", "778"), broken,
    ]
    respostas["NÃO devem ser feitos"] = lambda replies=iter(["abc", "9", "3"]): asyncio.sleep(0, next(replies))
    browser, page = await tela("?lembretes&observacao")
    problems = await programa.run_list(browser, settings, "Asa Norte", plans)
    said = capsys.readouterr().out

    # Só a pergunta da lista (repetida até a resposta fazer sentido) e o nome de quem aprova.
    assert [q[:8] for q in respostas["_perguntas"]] == ["Números "] * 3 + ["Para apr"]
    # A mamografia já tem um pedido, mas sem o CID: não serve. Vai um novo, na aprovação do médico (documento único, erro 4).
    assert "PARA APROVAR: 5 pedido(s)" in said and "Para aprovar 4 pedido(s)" in respostas["_perguntas"][-1]
    assert f"Vai um pedido novo: o de {ontem:%d/%m/%Y} não bate com este atendimento" in said
    # Salvou só os três aprovados que existem na tela, no mesmo atendimento, finalizado uma vez.
    assert [(s["itens"], s["obs"]) for s in igut.sent] == [
        ("ECOGRAFIA TRANSVAGINAL", "CID: Z01.4"), ("MAMOGRAFIA DIGITAL BILATERAL", "CID: Z01.4"), ("TRIAGEM|OXIMETRIA NÃO INVASIVA", "CID: R06.0")]
    assert igut.finished == 1 and "FINALIZADOS: 3" in said and "PACIENTE COM ALERGIA A LÁTEX" in said
    assert await page.evaluate("[window.emitiu, window.imprimiu, window.novo].every(x => x === undefined)")
    # O Holter já feito por um médico foi usado sem aprovação; só o que não existe foi para alguém.
    assert set(drive.orders(folder)) == {order_file_name(ontem, "779"), *(order_file_name(HOJE, k) for k in ("777", "780", "778-triagem"))}
    assert [p.chave for p, _ in problems] == ["783"]
    assert "EXAME QUE NÃO EXISTE" in problems[0][1] and "não foi salvo" in problems[0][1]
    done = programa.load_done()
    assert set(done) == {"779", "777", "780", "778-triagem"} and not any("pedido" in d for d in done.values())
    assert (done["777"]["aprovado_por"], done["777"]["igut"], "aprovado_por" in done["779"]) == ("Marcondes Junior", "EXAMES/900", False)


def consulta(aid: str = "778", *, tipo: str = "Consulta - 20 min", conv: str = "GDF Saúde", esp: str = "Ginecologia", medico: str = "ANA EXEMPLO") -> dict:
    return {**appt(tipo, aid=aid, conv=conv), "professional": {"name": medico, "specialty": esp}}


@pytest.mark.parametrize(("mudou", "coletas"), [
    ({}, 1), ({"tipo": "Primeira consulta"}, 1), ({"esp": "Ginecologia e Obstetrícia"}, 1),
    ({"conv": "Postal Saúde"}, 1),  # sem triagem neste convênio, mas com coleta
    ({"conv": "Amil"}, 0), ({"medico": MARCONDES}, 0),  # em três meses, nenhuma coleta
    ({"conv": "PARTICULAR"}, 0), ({"esp": "Obstetrícia"}, 0), ({"esp": "Pediatria"}, 0), ({"esp": "Nutrição"}, 0), ({"esp": ""}, 0),
    ({"tipo": "Consulta com coleta de preventivo"}, 0),  # a agenda já diz: o pedido vem pelo caminho normal
    ({"tipo": "Triagem"}, 0), ({"tipo": "US Transvaginal"}, 0), ({"tipo": "Consulta com algo estranho"}, 0),
])
def test_consulta_que_pode_ter_coleta(mudou, coletas) -> None:
    slot = consulta(**mudou)
    found = CAT.possible_coletas([slot])
    assert [(p.chave, p.cids, p.codigos, p.talvez_apos) for p in found] == [("778-coleta", ["Z01.4"], ["41301099"], 180)] * coletas
    assert all(p.appointment is slot for p in found)  # guarda a agenda como ela está
    # Nada muda para quem não passou pela aprovação: a coleta não entra sozinha.
    assert ("coleta" in [p.guia for p in CAT.orders(slot)]) == (mudou.get("tipo") == "Consulta com coleta de preventivo")


@pytest.mark.parametrize(("visitas", "resposta", "salvos"), [
    ([], "2", ["TRIAGEM|OXIMETRIA NÃO INVASIVA", "COLETA DE MATERIAL CÉRVICO-VAGINAL"]),  # paciente nova, e o médico confirma
    ([], "", ["TRIAGEM|OXIMETRIA NÃO INVASIVA"]),  # sem confirmar, não entra
    ([200], "2", ["TRIAGEM|OXIMETRIA NÃO INVASIVA", "COLETA DE MATERIAL CÉRVICO-VAGINAL"]),
    ([200, 60], None, ["TRIAGEM|OXIMETRIA NÃO INVASIVA"]),  # veio há dois meses: nem pergunta
])
async def test_medico_diz_na_lista_quem_vai_ter_coleta(visitas, resposta, salvos, tela, drive, settings, respostas, igut, capsys) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    igut.visits = [(HOJE - timedelta(days=d), "Consulta Ginecologia") for d in visitas]
    slot = {**consulta(conv="PARTICULAR"), "date": HOJE.isoformat()}
    if resposta is not None:
        respostas["VAI ter coleta"] = lambda replies=iter(["1", resposta]): asyncio.sleep(0, next(replies))  # "1" é a triagem: não vale
    browser, _ = await tela()
    plans = CAT.orders(slot, incluir_particular=True) + CAT.possible_coletas([slot], incluir_particular=True)
    assert await programa.run_list(browser, settings, "Asa Norte", plans) == []
    assert [s["itens"] for s in igut.sent] == salvos and igut.finished == 1
    assert ("PODE TER COLETA DE PREVENTIVO: 1" in capsys.readouterr().out) == (resposta is not None)
    assert f"Para aprovar {len(salvos)} pedido(s)" in respostas["_perguntas"][-1]
    assert set(drive.orders(folder)) == {order_file_name(HOJE, f"778-{g}") for g in ["triagem", "coleta"][:len(salvos)]}


async def test_sem_ver_as_consultas_anteriores_a_coleta_vai_para_alguem(tela, drive, settings, igut) -> None:
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    igut.visits = None
    slot = {**consulta(conv="PARTICULAR"), "date": HOJE.isoformat()}
    browser, _ = await tela()
    plans = CAT.orders(slot, incluir_particular=True) + CAT.possible_coletas([slot], incluir_particular=True)
    problems = await programa.run_list(browser, settings, "Asa Norte", plans)
    assert [(p.chave, "consultas anteriores" in reason) for p, reason in problems] == [("778-coleta", True)]
    assert [s["itens"] for s in igut.sent] == ["TRIAGEM|OXIMETRIA NÃO INVASIVA"]


@pytest.mark.parametrize(("query", "igut_faz", "salvos", "motivos"), [
    ("", {"signed": "N"}, 1, ["SEM a assinatura digital", "Não comecei este"]),
    ("", {"save_answer": (500, b"")}, 1, ["não confirmou", "Não comecei este"]),
    ("", {"save_answer": (200, b"<html>login</html>")}, 1, ["não confirmou", "Não comecei este"]),
    ("?obrigatorio", {}, 0, ["não aceitou salvar", "não aceitou salvar"]),
    ("?semcid", {}, 0, ["Falta uma pessoa conferir", "Falta uma pessoa conferir"]),
    ("?aberta", {}, 2, ["já estava aberto antes do programa"]),
    ("?avisofinal", {}, 2, ["pendência no caixa"]),
    ("", {"closes": False}, 2, ["não confirmou que finalizou"]),
], ids=["sem_assinatura", "erro_ao_salvar", "resposta_estranha", "campo_obrigatorio", "cid_digitado", "ja_aberto", "aviso_novo", "nao_finaliza"])
async def test_lista_para_e_avisa_quando_algo_nao_fecha(query, igut_faz, salvos, motivos, tela, drive, settings, igut) -> None:
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    for name, value in igut_faz.items():
        setattr(igut, name, value)
    browser, page = await tela(query)
    problems = await programa.run_list(browser, settings, "Asa Norte", [pedido("US Transvaginal"), pedido("Consulta", "778")])
    assert (len(igut.sent), igut.finished) == (salvos, 0)
    assert len(problems) == len(motivos) and all(m in r for m, (_, r) in zip(motivos, problems, strict=True)), problems
    assert await page.evaluate("[window.emitiu, window.novo].every(x => x === undefined)")
    # Só conta como feito o que o iGUT confirmou, assinado.
    assert len(programa.load_done()) == (2 if salvos == 2 else 0)


async def test_lista_para_tudo_se_o_pdf_salvo_nao_bate(tela, drive, settings, igut) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    igut.prints, igut.when_saved = False, order_pdf([*LINHAS[:2], "ECOGRAFIA TRANSVAGINAL", "Obs: CID: Z34", LINHAS[4]])
    other = pedido("Holter 24h", "778", patient={"name": "Paciente Teste Silva", "cpf": "111.111.111-11"})
    browser, _ = await tela()
    problems = await programa.run_list(browser, settings, "Asa Norte", [pedido("US Transvaginal"), other])
    assert len(igut.sent) == 1 and drive.orders(folder) == {}
    assert "não bateu com o pedido" in problems[-2][1] and "CID Z01.4" in problems[-2][1]
    assert problems[-1][0] is other and "Não comecei este" in problems[-1][1]


async def test_sem_o_nome_de_quem_aprova_nada_e_salvo(tela, settings, respostas, igut) -> None:
    browser, page = await tela()
    respostas["escreva o nome"] = ""
    assert await programa.run_list(browser, settings, "Asa Norte", [pedido("US Transvaginal")]) == []
    respostas["NÃO devem ser feitos"] = "1"
    assert await programa.run_list(browser, settings, "Asa Norte", [pedido("US Transvaginal")]) == []
    assert igut.sent == [] and programa.load_done() == {} and await page.locator("#cons").is_hidden()


async def test_salvar_so_o_que_foi_conferido_e_uma_vez_so(tela, settings, igut) -> None:
    source = (ROOT / "core/connectors/igut_orders.py").read_text(encoding="utf-8")
    assert re.findall(r"released=(\w+|\"\w+\")\)", source) == ["label", "reply", '"Finalizar"']
    _, page = await tela()
    plan = pedido("US Transvaginal")
    assistant, yes = IgutOrderAssistant(page, timeout_ms=3000), DailyApproval.of("Dr", [plan])

    async def refused(reason: str, approval=yes, which=plan) -> None:
        with pytest.raises(OrderPreparationError, match=reason) as caught:
            await assistant.sign(which, approval)
        assert not isinstance(caught.value, OrderSavedError) and igut.sent == [] and not await page.evaluate("window.salvou")

    async def prepared() -> None:
        await page.goto(settings.igut_web_url)
        await assistant.prepare(plan, unidade="Asa Norte")

    await refused("não é o que está preenchido")  # nada foi preenchido ainda
    await prepared()
    await refused("não está na lista aprovada", DailyApproval.of("Dr", [pedido("Holter 24h")]))
    await refused("não está na lista aprovada", DailyApproval.of("Dr", [plan], em=datetime.now() - timedelta(days=31)))
    other = pedido("Holter 24h", "778")
    await refused("não é o que está preenchido", DailyApproval.of("Dr", [other]), other)
    for change in ("obs.value += ' CID: Z34'", "cid1.value = 'F41'", "document.querySelector('#e input:checked').checked = false", "dt.textContent = '1/1/2020'"):
        await prepared()
        await page.evaluate(change)
        await refused("mudou depois da conferência")
    await prepared()
    await page.evaluate("window.printUrl = undefined")
    await refused("parte que imprime")
    with pytest.raises(OrderSavedError, match="ficou aberto"):
        await assistant.finish()  # nada foi salvo neste atendimento

    # Um aviso de estoque cobre o botão: o programa o fecha e clica uma vez só. O PDF é gerado sem abrir a janela de imprimir.
    await prepared()
    await page.evaluate("avisar('Controle de Estoque: 3 itens', true)")
    assert await assistant.sign(plan, yes) == "EXAMES/900"
    assert await page.evaluate("[window.salvou, window.imprimiu, /imprimiu/.test(printUrl)]") == [1, None, True]
    assert igut.orders["EXAMES/900"]["pdf"] and len(igut.sent) == 1
    with pytest.raises(OrderPreparationError, match="não é o que está preenchido"):
        await assistant.sign(plan, yes)  # o mesmo preenchimento não é salvo de novo
    await assistant.finish()
    assert (len(igut.sent), igut.finished) == (1, 1) and await page.locator("#cons").is_hidden()


async def test_carteirinha_sozinha_em_codigos_e_guia_nao_e_guia(tela, settings, monkeypatch, igut, tmp_path, capsys) -> None:
    """Caso real (04/01/2027): o formulário da guia no iGUT tinha só a carteirinha. Isso não é guia: a consulta é pedida."""
    fake, pdf = FakeGdf(), tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-guia")
    fake.answer = {"status": "AUTHORIZED", "guide_number": "13200002", "auth_password": "902", "validity_date": "26/01/2027", "pdf_path": str(pdf)}
    monkeypatch.setattr(maestro, "MaidaGdfConnector", fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")

    async def close(self, job, result, **_) -> dict:
        return {"success": True, "errors": [], "pdf_uploaded": True}

    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", close)
    [plan] = EM_USO.orders(horario("Consulta - 20 min", conv="GDF Saúde", esp="Ginecologista"))
    assert plan.decisao == PULAR
    igut.guides["777"] = {"Consultacarteira": "0045012345678901"}
    browser, _ = await tela("?convenio=GDF SAUDE")
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    said = capsys.readouterr().out
    assert "Não pedi outra" not in said, said
    assert [c[0] for c in fake.calls] == ["consulta"]
    # "Autorizado" na agenda sem nada em Códigos e Guia (caso real da auditoria): não pede, para em uma pessoa.
    fake.calls.clear()
    [marcado] = EM_USO.orders(horario("Consulta - 20 min", aid="779", conv="GDF Saúde", esp="Ginecologista", status_avulso="Autorizado"))
    igut.slots["779"] = igut.slots.get("777", {})
    await programa.authorize(browser, settings, "Asa Norte", [marcado])
    said = capsys.readouterr().out
    assert "A agenda está como Autorizado, sem o número" in said and "não achei essa guia no portal" in said and fake.calls == []
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [marcado], out=out)
    assert out[marcado.chave][0] == "PARA UMA PESSOA" and "Autorizado" in out[marcado.chave][1]
    # Com qualquer dado de guia de verdade (aqui, só a senha), continua não pedindo outra.
    fake.calls.clear()
    [outro] = EM_USO.orders(horario("Consulta - 20 min", aid="778", conv="GDF Saúde", esp="Ginecologista"))
    igut.slots["778"] = igut.slots.get("777", {})
    igut.guides["778"] = {"Consultacarteira": "0045012345678901", "Consultasenha": "123"}
    await programa.authorize(browser, settings, "Asa Norte", [outro])
    said = capsys.readouterr().out
    assert "O iGUT já tem uma guia sem número neste atendimento" in said and "não pede outra" in said and fake.calls == []


async def test_lista_salva_relatorio_pela_aba_relatorio(tela, drive, settings, igut) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    browser, _ = await tela()
    plan = pedido("Consulta", professional={"name": MARCONDES, "specialty": "Nutrição"})
    assert await programa.run_list(browser, settings, "Asa Norte", [plan]) == []
    assert "Acompanhamento Nutricional" in igut.sent[0]["Relatoriosmedico"] and igut.finished == 1
    assert set(drive.orders(folder)) == {MEU} and programa.load_done()["777"]["igut"] == "RELATORIOS/900"


async def test_do_pedido_aprovado_ate_a_guia_num_comando_so(tela, drive, settings, monkeypatch, igut, tmp_path, capsys) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    fake, closed, pdf = FakeGdf(), [], tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-guia")
    fake.answer = {"status": "AUTHORIZED", "guide_number": "13200001", "auth_password": "901", "validity_date": "26/01/2027", "pdf_path": str(pdf)}
    monkeypatch.setattr(maestro, "MaidaGdfConnector", fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")

    async def close(self, job, result, **_) -> dict:
        closed.append((job.igut_appointment_id, job.metadata["patient_id"], result.guide_number))
        return {"success": True, "errors": [], "pdf_uploaded": True}

    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", close)
    [plan] = EM_USO.orders(horario("Triagem", conv="GDF Saúde", esp="Ginecologista"))
    browser, _ = await tela("?convenio=GDF SAUDE")

    # Sem o pedido no Drive, nem começa.
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert "o pedido médico ainda não está no Drive" in capsys.readouterr().out and fake.calls == []

    assert await programa.run_list(browser, settings, "Asa Norte", [plan]) == []
    # Outra pessoa já lançou uma guia neste atendimento: só confere no portal, nunca pede outra.
    igut.guides["777"] = {"ConsultaGuiaOperadora": "555"}
    asked = dict(fake.answer)
    fake.answer = {"status": "NEEDS_PERSON", "guide_number": "", "denial_reason": "A guia 555 não está no histórico desta paciente no GDF."}
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert "não está no histórico desta paciente" in capsys.readouterr().out
    assert [name for name, _, _ in fake.calls] == ["acompanha"]
    fake.calls.clear()
    fake.answer = asked
    # Só as datas, sem o número: foi assim que a equipe deixou uma guia de outubro numa paciente remarcada.
    igut.guides["777"] = {"ConsultaGuiaOperadora": "", "Consultadataautorizacao": "21/10/2026", "Consultavalidadedasenha": "20/12/2026"}
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    said = capsys.readouterr().out
    assert "uma guia sem número neste atendimento (autorizada em 21/10/2026, validade 20/12/2026)" in said and "não pede outra" in said
    assert fake.calls == []
    # Confirmar que precisa de outra não serve para guia que ainda vale.
    igut.guides["777"]["Consultavalidadedasenha"] = "20/12/2099"
    await programa.authorize(browser, settings, "Asa Norte", [plan], renew=True)
    assert "não pede outra" in capsys.readouterr().out and fake.calls == []
    # Guia sem validade, como a de consulta: só a de mais de 60 dias conta como velha. A mais nova é da equipe: só confere.
    igut.guides["777"] = {"ConsultaGuiaOperadora": "777777", "Consultadataautorizacao": f"{date(2026, 12, 1):%d/%m/%Y}"}
    fake.answer = {"status": "NEEDS_PERSON", "guide_number": "", "denial_reason": "A guia 777777 é de outro procedimento."}
    result = await programa.authorize(browser, settings, "Asa Norte", [plan], renew=True)
    assert result["777"]["situacao"] == "pessoa" and [name for name, _, _ in fake.calls] == ["acompanha"]
    capsys.readouterr()
    fake.calls.clear()
    fake.answer = asked
    igut.guides["777"] = {"ConsultaGuiaOperadora": "", "Consultadataautorizacao": "21/10/2026", "Consultavalidadedasenha": "20/12/2026"}
    renewed = True

    await programa.authorize(browser, settings, "Asa Norte", [plan], renew=renewed)
    said = capsys.readouterr().out
    assert "é velha (autorizada em 21/10/2026, validade 20/12/2026). Como foi confirmado, peço uma nova" in said
    igut.guides.clear()
    [(name, request, _)] = fake.calls
    [order] = drive.orders(folder).values()
    assert name == "com pedido" and (request.codes, request.cid) == (("41401514",), "R06.0")
    assert request.order_pdf.read_bytes() == order["data"]  # o mesmo arquivo que foi assinado no iGUT
    assert closed == [("777", "2", "13200001")] and "GUIA AUTORIZADA: nº 13200001 | senha 901 | validade 26/01/2027" in said
    assert "Tudo guardado" in said and len(igut.sent) == 1

    # Rodar o comando inteiro de novo não faz outro pedido nem outra guia.
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert "já está pronta" in capsys.readouterr().out and len(fake.calls) == len(closed) == 1


NOS_DOIS = pytest.mark.parametrize(("convenio", "conector", "portal"), [
    ("GDF Saúde", "MaidaGdfConnector", "GDF"), ("SAUDE CAIXA", "BennerWesConnector", "Saúde Caixa")])


@NOS_DOIS
async def test_guia_que_a_equipe_ja_pediu_e_conferida_e_guardada_sem_pedir_outra(
    tela, drive, settings, monkeypatch, igut, tmp_path, capsys, convenio, conector, portal,
) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    fake, closed, pdf = FakeGdf(), [], tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-guia da equipe")
    fake.answer = {"status": "AUTHORIZED", "guide_number": "555", "auth_password": "555", "validity_date": "26/02/2027", "pdf_path": str(pdf)}
    monkeypatch.setattr(maestro, conector, fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")

    async def close(self, job, result, **_) -> dict:
        closed.append(job.igut_appointment_id)
        return {"success": True, "errors": []}

    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", close)
    [plan] = EM_USO.orders(horario("Consulta - 20 min", conv=convenio, esp="Ginecologista"))
    browser, _ = await tela(f"?convenio={convenio}")
    valid = f"{HOJE + timedelta(days=50):%d/%m/%Y}"
    igut.guides["777"] = {"ConsultaGuiaOperadora": "555", "Consultasenha": "555", "Consultadataautorizacao": f"{HOJE:%d/%m/%Y}", "Consultavalidadedasenha": valid}
    results = await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert results["777"]["situacao"] == "ja_tem_guia" and f"conferida no {portal} e guardada no Drive" in results["777"]["mensagem"]
    assert [(name, number) for name, number, _ in fake.calls] == [("acompanha", "555")]  # só confere; nunca pede outra
    assert closed == []  # o iGUT já tem a guia: nada é lançado de novo
    [guide] = drive.inside(drive.inside(folder)["06_Guias_Autorizadas"]["id"]).values()
    assert guide["data"] == b"%PDF-guia da equipe"
    # Rodar de novo: já está registrada; nem confere de novo no portal.
    fake.calls.clear()
    assert (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"]["situacao"] == "ja_tem_guia" and fake.calls == []


async def test_exame_que_a_equipe_ja_autorizou_nao_precisa_de_pedido(tela, drive, settings, monkeypatch, igut, tmp_path) -> None:
    """Triagem sem pedido no Drive, mas com a guia da equipe no iGUT: confere a guia, sem cobrar o pedido."""
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    fake, pdf = FakeGdf(), tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-guia da equipe")
    fake.answer = {"status": "AUTHORIZED", "guide_number": "555", "auth_password": "555", "validity_date": "26/02/2027", "pdf_path": str(pdf)}
    monkeypatch.setattr(maestro, "MaidaGdfConnector", fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")

    async def close(self, job, result, **_) -> dict:
        raise AssertionError("não lança de novo no iGUT")

    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", close)
    [plan] = EM_USO.orders(horario("Triagem", conv="GDF Saúde", esp="Ginecologista"))
    browser, _ = await tela("?convenio=GDF SAUDE")
    assert (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"]["situacao"] == "sem_pedido"  # sem guia: falta o pedido
    igut.guides["777"] = {"ConsultaGuiaOperadora": "555", "Consultadataautorizacao": f"{HOJE:%d/%m/%Y}", "Consultavalidadedasenha": f"{HOJE + timedelta(days=50):%d/%m/%Y}"}
    result = (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"]
    assert result["situacao"] == "ja_tem_guia" and [name for name, _, _ in fake.calls] == ["acompanha"]


@NOS_DOIS
async def test_guia_da_equipe_de_outra_paciente_ou_procedimento_vira_problema(
    tela, drive, settings, monkeypatch, igut, convenio, conector, portal,
) -> None:
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    fake = FakeGdf()
    fake.answer = {"status": "NEEDS_PERSON", "guide_number": "555", "denial_reason": "A guia 555 não está no histórico desta paciente no GDF."}
    monkeypatch.setattr(maestro, conector, fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    [plan] = EM_USO.orders(horario("Consulta - 20 min", conv=convenio, esp="Ginecologista"))
    browser, _ = await tela(f"?convenio={convenio}")
    igut.guides["777"] = {"ConsultaGuiaOperadora": "555", "Consultadataautorizacao": f"{HOJE:%d/%m/%Y}"}
    result = (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"]
    assert result["situacao"] == "pessoa" and "não está no histórico desta paciente" in result["mensagem"]
    assert [name for name, _, _ in fake.calls] == ["acompanha"]


async def test_guia_so_e_lancada_no_horario_da_mesma_paciente(tela, settings, igut, tmp_path) -> None:
    pdf = tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-guia")
    browser, page = await tela()
    await page.goto(f"{igut.address}/")
    scraper = IgutWebScraper(base_url=igut.address, dry_run=False)
    scraper._page, scraper._context = page, browser.contexts[0]

    async def close(patient: str) -> dict:
        return await scraper.close_guide(
            appointment_id="777", guide_number="13200001", auth_password="901", validity_date="26/01/2027", authorization_date="27/12/2026",
            procedure_codes=["41401514"], pdf_local_path=str(pdf), expected_patient_id=patient, card_number="0045012345678901",
        )

    other = await close("9")
    assert not other["success"] and "é de outra paciente" in other["errors"][0]
    assert (igut.status, igut.uploads, igut.guides) == ({}, [], {})  # nada foi gravado
    igut.forgets_guide = igut.required = True
    lost = await close("2")
    assert not lost["codigos_guia_filled"] and not lost["status_changed"] and not lost["success"]
    assert "campo obrigatório" in lost["errors"][0] and "não guardou a guia 13200001" in lost["errors"][1] and "Senha obrigatória" in lost["errors"][1]
    igut.forgets_guide = igut.required = False
    await page.evaluate("window.vencida = 1")  # com a carteirinha vencida, a tela não salva e não diz nada
    silent = await close("2")
    assert not silent["codigos_guia_filled"] and "validade da carteirinha" in silent["errors"][0]
    await page.evaluate("window.vencida = 0")
    igut.forgets_dates = True
    dates = await close("2")
    assert not dates["codigos_guia_filled"] and "não a data da autorização" in dates["errors"][0], dates
    igut.forgets_dates = False
    igut.same_day = True  # a paciente tem outros horários no mesmo dia
    igut.slots.pop("777", None)  # volta a "Agendado"
    igut.status.clear()
    good = await close("2")
    assert good["success"] and good["codigos_guia_filled"] and good["pdf_uploaded"] and good["status_changed"], good
    assert await page.evaluate("window.perguntou") == 1  # o iGUT perguntou
    assert igut.replicated == 0 and not await page.locator(".jconfirm-open").count()  # recusou replicar o status
    assert igut.status == {"777": "estado=7"} and igut.guides["777"] == {
        "ConsultaGuiaOperadora": "13200001", "Consultasenha": "901", "Consultadataautorizacao": "27/12/2026", "Consultavalidadedasenha": "26/01/2027",
        "Consultacarteira": "0045012345678901",  # a carteirinha, como a equipe faz
    }
    # De novo, com o status já "Autorizado": não grava o status outra vez.
    igut.status.clear()
    again = await close("2")
    assert again["success"] and again["status_changed"] and igut.status == {}, again


async def test_repetir_o_fechamento_nao_manda_o_pdf_em_dobro_nem_troca_as_datas(settings, monkeypatch) -> None:
    orch, _ = orchestrator(settings)
    calls: list[dict] = []

    class Scraper:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_) -> None:
            return None

        async def close_guide(self, **call) -> dict:
            calls.append(call)
            return {"success": False, "errors": ["caiu"], "pdf_uploaded": bool(call["pdf_local_path"])}

    monkeypatch.setattr(orch, "_igut_scraper", lambda **_: Scraper())
    result = PortalExecutionResult(final_status="AUTHORIZED", guide_number="1", validity_date="26/01/2027", pdf_local_path="guia.pdf")
    saved, _ = orch.store.upsert_job(job())
    first = await orch.igut_close_guide(saved, result)
    saved = orch.store.update_job(saved.id, metadata_patch={"igut_close": first})
    second = await orch.igut_close_guide(saved, result)
    assert [c["pdf_local_path"] for c in calls] == ["guia.pdf", None] and second["pdf_uploaded"]
    assert calls[0]["authorization_date"] == f"{datetime.now():%d/%m/%Y}"  # sem a data do convênio, vale hoje; nunca a validade


async def test_guia_negada_guarda_o_numero(gdf) -> None:
    orch, fake, _ = gdf
    fake.answer = {"status": "DENIED", "guide_number": "13200009", "denial_reason": "O GDF negou a guia 13200009."}
    result = await run(orch, **triagem_gdf())
    assert (result["status"], result["guide_number"]) == (GuideJobStatus.DENIED, "13200009")
    await orch.process_job(result["id"])
    assert [c[0] for c in fake.calls] == ["com pedido", "acompanha"]  # negada: não pede de novo sozinho


async def test_simulacao_do_dia_so_le_e_diz_o_que_faria(tela, settings, igut, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.delenv("PORTAL_SAUDE_CAIXA_USER", raising=False)
    monkeypatch.delenv("SAUDE_CAIXA_USER", raising=False)
    monkeypatch.delenv("PORTAL_AMHP_USER", raising=False)
    monkeypatch.delenv("AMHP_USER", raising=False)
    person = {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}
    plans = []
    for aid, tipo, conv in (("777", "Triagem", "GDF Saúde"), ("778", "Triagem", "GDF Saúde"), ("779", "US Transvaginal", "GDF Saúde"),
                            ("780", "US Transvaginal", "Saúde Caixa"), ("781", "Consulta - 20 min", "GDF Saúde"), ("782", "Holter 24h", "GDF Saúde")):
        [plan] = EM_USO.orders(horario(tipo, aid=aid, conv=conv, esp="Ginecologista"))
        plans.append(plan)
        igut.slots[aid] = {"Consulta": {"numerocarteiraconvenio": ("00450123456789" if "GDF" in conv else "0045012345678901") if aid != "778" else ""}, "Paciente": person}
    igut.guides["777"] = {"ConsultaGuiaOperadora": "555", "Consultadataautorizacao": "20/12/2026", "Consultavalidadedasenha": "18/02/2027"}
    igut.guides["781"] = {"ConsultaGuiaOperadora": "", "Consultadataautorizacao": "21/10/2026", "Consultavalidadedasenha": "20/12/2026"}
    igut.codes["780"] = [("40901300", "US - Transvaginal")]
    plans.append(CAT.plan({**horario("Exame qualquer", aid="783", conv="GDF Saúde")}))
    [combo] = EM_USO.orders(horario("COMBO", aid="784", conv="GDF Saúde"))
    igut.slots["784"] = igut.slots["777"]
    # Um código que não está na divisão conhecida do COMBO: a equipe é que divide (o COMBO de sempre vai em duas guias: abaixo).
    igut.codes["784"] = [(c, "x") for c in ("40901122", "40901203", "40901114", "40901211", "40901289")]
    plans.append(combo)
    browser, _ = await tela("?convenio=GDF SAUDE")
    counts = await programa.simulate(browser, settings, "Asa Norte", plans)
    said = capsys.readouterr().out
    # A triagem 778 não tem carteirinha em lugar nenhum: a guia não sairia, então ela conta como "para uma pessoa" (29/12/2026).
    assert counts == {"JÁ TEM GUIA": 1, "PARA UMA PESSOA": 5, "SEM LOGIN DO PORTAL": 1, "GUIA VENCIDA": 1}, (counts, said)
    assert "Guia 555 de 20/12/2026, válida até 18/02/2027. Não pede outra." in said
    assert "faz o pedido (Ecografia > SEM CATEGORIA > TRIAGEM, OXIMETRIA NÃO INVASIVA, CID R06.0); pede a guia com o código 41401514; FALTA a carteirinha" in said
    assert "sem o código do exame em Códigos" in said and "Saúde Caixa (CEF): falta o login" in said
    assert "SIMULAÇÃO: nada foi salvo nem enviado." in said and "São 5 códigos, e INAS — GDF Saúde aceita até 4 por guia." in said
    # O Saúde Caixa entra com o login da AMHP.
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    assert await programa.simulate(browser, settings, "Asa Norte", [plans[3]]) == {"O PROGRAMA FARIA": 1}
    assert igut.sent == [] and igut.finished == 0 and igut.status == {} and igut.uploads == []  # nada foi gravado


async def test_simulacao_nao_anuncia_o_codigo_da_consulta_para_terapia(tela, settings, igut, monkeypatch, capsys) -> None:
    """Caso real (04/01/2027): consulta de nutrição com só 10101012 em Códigos. A autorização não usa o código da consulta,
    e a conferência tem de dizer o mesmo: para em uma pessoa, em vez de anunciar a guia com 10101012."""
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    person = {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}
    [nutri] = EM_USO.orders(horario("Consulta 30 MIN", aid="790", conv="GDF Saúde", esp="Nutricionista"))
    [certa] = EM_USO.orders(horario("PRIMEIRA CONSULTA - 30 MIN", aid="791", conv="GDF Saúde", esp="Nutricionista"))
    assert nutri.decisao == certa.decisao == PREPARAR and nutri.relatorio
    for aid in ("790", "791"):
        igut.slots[aid] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": person}
    igut.codes["790"] = [("10101012", "Consulta")]
    igut.codes["791"] = [("50000560", "CONSULTA AMBULATORIAL POR NUTRICIONISTA")]
    browser, _ = await tela("?convenio=GDF SAUDE")
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [nutri, certa], out=out)
    grupo, texto = out[nutri.chave]
    assert grupo == "PARA UMA PESSOA" and "10101012 (Consulta)" in texto and "não serve para esta guia" in texto, texto
    assert out[certa.chave][0] == "O PROGRAMA FARIA" and "50000560" in out[certa.chave][1]
    assert igut.sent == [] and igut.finished == 0 and igut.uploads == []


async def test_simulacao_so_diz_que_usa_pedido_que_serve(tela, settings, igut, monkeypatch) -> None:
    """Caso real (04/01/2027): o prontuário tinha relatórios de outros profissionais e um de pré-natal, nenhum de nutrição.
    A conferência dizia "usa o pedido que já existe" e o médico nem seria chamado a aprovar. Tem de dizer "faz o pedido"."""
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    person = {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}
    [plan] = EM_USO.orders(horario("US Transvaginal", aid="795", conv="GDF Saúde", esp="Ginecologista"))
    igut.slots["795"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": person}
    igut.codes["795"] = [("40901300", "US - Transvaginal")]
    ontem = HOJE - timedelta(days=1)
    igut.save("31", order_pdf([*LINHAS[:2], "MAMOGRAFIA", "Obs: CID: Z12.3", f"Brasília, {ontem:%d/%m/%Y}"]), ontem)
    igut.save("32", order_pdf([*LINHAS[:2], "ACOMPANHAMENTO DE PRE NATAL", "CID 10: Z34", f"Brasília, {ontem:%d/%m/%Y}"]), ontem, kind="RELATORIOS")
    browser, _ = await tela("?convenio=GDF SAUDE")
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert out[plan.chave][0] == "O PROGRAMA FARIA" and "faz o pedido (" in out[plan.chave][1], out
    # Com um pedido que serve (transvaginal, CID certo, assinado), aí sim usa o que já existe.
    igut.save("33", order_pdf([*LINHAS[:4], f"Brasília, {ontem:%d/%m/%Y}"]), ontem)
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert "usa o pedido que já existe" in out[plan.chave][1], out
    assert igut.sent == [] and igut.finished == 0 and igut.uploads == []


async def test_sem_internet_avisa_e_segue(settings, respostas, capsys) -> None:
    async def offline(url: str) -> None:
        raise PlaywrightError("net::ERR_INTERNET_DISCONNECTED")

    context = SimpleNamespace(pages=[SimpleNamespace(url=settings.igut_web_url, goto=offline)], on=lambda *_: None)
    respostas.update({"Entre no iGUT": "", "Digite T": ""})
    await programa.run_orders(SimpleNamespace(contexts=[context]), settings, "Asa Norte", [CAT.plan(appt("Triagem"))])
    assert "PAREI: o iGUT não respondeu" in capsys.readouterr().out and programa.load_done() == {}


async def test_programa_le_a_agenda_de_todos_e_junta_os_pdfs_pendentes(settings, monkeypatch, respostas, capsys) -> None:
    def slot(tipo: str, aid: str, cpf: str = "529.982.247-25") -> dict:
        made = appt(tipo, aid=aid)
        made["professional"]["id"], made["patient"]["id"], made["patient"]["cpf"] = "10", aid, cpf
        return made

    agenda = {
        "10": [slot("US Transvaginal", "1"), slot("Triagem", "2")],
        "20": [slot("MAPA", "3"), slot("Triagem", "4"), slot("Consulta", "5")],
    }
    prepared: list[str] = []
    modes: list = []
    monkeypatch.setattr(programa.MedicalOrderCatalog, "load", lambda path: CAT)  # com a triagem automática ligada

    class Api(IgutApiConnector):
        async def _request(self, method, path, body=None):
            return {"data": [{"Profissional": {"id": "10"}}, {"id": 20}, {"Profissional": {"id": "10"}}, {"Profissional": {}}]}

        async def list_scheduled_appointments(self, start, end, *, medico_id):
            assert (start, end) == ("2026-12-24", "2026-12-24")
            return agenda[medico_id]

        async def list_appointments_by_patient(self, **_):
            return [*agenda["10"], {**agenda["10"][0], "date": "2026-12-31"}]

    async def prepare_all(settings, unidade, plans, run) -> None:
        prepared.extend(p.chave for p in plans)
        modes.append(run)

    async def run_program(*args: str) -> str:
        prepared.clear()
        monkeypatch.setattr(sys, "argv", ["programa", "--data", "24/12/2026", *args])
        await programa.main()
        return capsys.readouterr().out

    fake = settings.model_copy(update={"igut_api_user": "x", "igut_api_pass": "x"})
    monkeypatch.setattr(programa, "AppSettings", SimpleNamespace(load=lambda: fake))  # nunca lê o .env verdadeiro
    monkeypatch.setattr(programa, "cdp_ready", lambda: False)  # com o iGUT aberto no computador, o teste lia o iGUT de verdade
    monkeypatch.delenv("IGUT_MEDICO_IDS", raising=False)
    monkeypatch.setattr(programa, "IgutApiConnector", Api)
    monkeypatch.setattr(programa, "prepare_all", prepare_all)
    programa.DONE_FILE.write_text('{"1": "2026-12-23T10:00:00"}')  # formato da primeira versão
    programa.mark("2", assinado_em="2026-12-23T11:00:00", pdf="x.pdf")
    other_day = CAT.plan({**slot("US Transvaginal", "9", "111.444.777-35"), "date": "2026-12-22"})
    programa.mark("9", assinado_em="2026-12-22T11:00:00", pedido=asdict(other_day))

    said = await run_program()
    assert "agenda de 2 profissionais" in said and "5 atendimento(s)" in said
    assert "1 pedido(s) sem o código" in said and "1 pedido(s) são de guias separadas" in said and "Pedido (guia da triagem)" in said
    assert "FALTA o PDF no Drive." in said and "PDF no Drive.\n" in said and "não existe na lista do iGUT" in said
    assert "FALTA O PDF NO DRIVE: 1" in said and "- 22/12/2026 Paciente Teste Silva" in said
    assert prepared == []  # sem --preparar, só lista
    await run_program("--preparar")
    assert prepared == ["9", "1", "4", "5-triagem"]
    # No teste com um CPF, o pedido pendente de outra pessoa não aparece.
    said = await run_program("--preparar", "--cpf", CPF)
    assert "FALTA O PDF" not in said and "2 atendimento(s)" in said and prepared == ["1"]
    assert modes == [programa.run_orders] * 2
    # Uma aprovação para a lista inteira: por enquanto, só com o cadastro de teste.
    await run_program("--aprovar-lista", "--cpf", CPF)
    assert modes[2:] == [programa.run_list] and prepared == ["1"]
    # A coleta que a agenda não diz só vai para a lista que o médico aprova.
    agenda["10"].append({**slot("Consulta", "6"), "professional": {"id": "10", "name": "ANA EXEMPLO", "specialty": "Ginecologia"}})
    await run_program("--aprovar-lista", "--cpf", CPF)
    assert prepared == ["1", "6-triagem", "6-coleta"]
    await run_program("--preparar", "--cpf", CPF)
    assert prepared == ["1", "6-triagem"]
    # Como a clínica usa hoje: nem a triagem nem a coleta entram sem a agenda pedir.
    monkeypatch.setattr(programa.MedicalOrderCatalog, "load", lambda path: EM_USO)
    await run_program("--aprovar-lista", "--cpf", CPF)
    assert prepared == ["1"]
    agenda["10"].pop()
    monkeypatch.setattr(programa.MedicalOrderCatalog, "load", lambda path: CAT)
    with pytest.raises(SystemExit):
        await run_program("--aprovar-lista")
    assert "ainda está em teste" in capsys.readouterr().err
    # Um atendimento só: o pedido e, com --autorizar, a guia dele.
    modes.clear()
    said = await run_program("--atendimento", "4", "--aprovar-lista", "--autorizar")
    assert "1 atendimento(s)" in said and prepared == ["4", "4"]
    assert modes[0] is programa.run_list and modes[1].func is programa.authorize
    monkeypatch.setattr(programa.MedicalOrderCatalog, "load", lambda path: EM_USO)
    await run_program("--atendimento", "5", "--autorizar")  # consulta sem pedido: vai direto para a guia
    assert prepared == ["5"]
    with pytest.raises(SystemExit, match="não está na agenda"):
        await run_program("--atendimento", "999")
    with pytest.raises(SystemExit):
        await run_program("--autorizar")
    assert "um --atendimento por vez" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        await run_program("--atendimento", "4", "--pedir-nova-guia")
    assert "com --autorizar" in capsys.readouterr().err
    await run_program("--atendimento", "4", "--autorizar", "--pedir-nova-guia")
    assert modes[-1].keywords == {"visible": False, "renew": True}

    async def no_internet(*_):
        raise httpx.ConnectError("")

    monkeypatch.setattr(Api, "_request", no_internet)
    with pytest.raises(SystemExit, match="Não consegui ler a agenda"):
        await run_program()
    fake.igut_api_pass = ""
    with pytest.raises(SystemExit, match="copie o arquivo .env"):
        await run_program()


# ---------------------------------------------------------------------- bateria: muitos atendimentos seguidos


def valid_cpf(n: int) -> str:
    base = [int(c) for c in f"{n:09d}"]
    for size in (9, 10):
        total = sum(d * w for d, w in zip(base, range(size + 1, 1, -1)))
        base.append(0 if total % 11 < 2 else 11 - total % 11)
    s = "".join(map(str, base))
    return f"{s[:3]}.{s[3:6]}.{s[6:9]}-{s[9:]}"


NOMES = ("ALFA", "BRAVO", "CHARLIE", "DELTA", "ECHO", "FOXTROT", "GOLF", "HOTEL", "INDIA", "JULIETT", "KILO", "LIMA", "MIKE",
         "NOVEMBER", "OSCAR", "PAPA", "QUEBEC", "ROMEO", "SIERRA", "TANGO", "UNIFORM", "VICTOR", "WHISKEY", "XRAY")


async def test_bateria_de_24_atendimentos_seguidos_sem_misturar(drive, settings, monkeypatch, tmp_path) -> None:
    """24 pacientes fictícias, em sequência: cada guia leva só o pedido, a carteirinha e o nome da própria paciente;
    um erro no meio não para as outras; rodar tudo de novo não pede nenhuma guia a mais."""
    people = [
        {"i": i, "name": f"PACIENTE BATERIA {NOMES[i]}", "cpf": valid_cpf(123456000 + i), "card": f"00450123456790{i:02d}", "aid": str(5000 + i)}
        for i in range(24)
    ]
    kind = {i: "ok" for i in range(10)} | {i: "consulta" for i in range(10, 14)} | {14: "sem_pedido", 15: "sem_pedido"}
    kind |= {16: "pedido_de_outra", 17: "pedido_de_outra", 18: "sem_portal", 19: "ok", 20: "analise", 21: "analise", 22: "ok", 23: "cai"}
    by_cpf = {normalize_cpf_digits(p["cpf"]): p for p in people}
    asked: list[tuple[str, dict]] = []
    closed: list[tuple[str, str]] = []

    class Gdf:
        def __call__(self, **_):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        def answer(self, cpf: str, sent) -> dict:
            p = by_cpf[normalize_cpf_digits(cpf)]
            if kind[p["i"]] == "cai":
                return {"status": "FAILED", "portal_unstable": True, "errors": ["O portal caiu."]}
            sent()
            number = f"1330{p['i']:04d}"
            pdf = tmp_path / f"guia_{number}.pdf"
            pdf.write_bytes(f"%PDF-guia {number} {p['card']}".encode())
            status = "IN_ANALYSIS" if kind[p["i"]] == "analise" else "AUTHORIZED"
            return {"status": status, "guide_number": number, "auth_password": number, "validity_date": "25/02/2027", "pdf_path": str(pdf)}

        async def authorize_with_order(self, request, rules, *, sent, guide_check=None) -> dict:
            asked.append(("com pedido", {"cpf": request.patient_cpf, "card": request.card_number, "name": request.patient_name,
                                         "pdf": request.order_pdf.read_bytes(), "codes": request.codes}))
            return self.answer(request.patient_cpf, sent)

        async def authorize_consultation(self, *, sent, guide_check=None, **call) -> dict:
            asked.append(("consulta", {"cpf": call["patient_cpf"], "card": call["card_number"], "name": call["patient_name"]}))
            return self.answer(call["patient_cpf"], sent)

        async def fetch_guide(self, number, **call) -> dict:
            asked.append(("acompanha", {"number": number, "card": call["card_number"]}))
            return {"status": "IN_ANALYSIS", "guide_number": number}

    async def close(self, job, result, **_) -> dict:
        closed.append((job.igut_appointment_id, result.guide_number))
        return {"success": True, "errors": [], "pdf_uploaded": True}

    monkeypatch.setattr(maestro, "MaidaGdfConnector", Gdf())
    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", close)
    settings.openai_api_key = settings.gemini_api_key = ""
    orch = GuideOrchestrator(settings, browser_agent=FakePortal())

    pdfs: dict[str, bytes] = {}
    for p in people:
        folder = drive.patient(f"{p['name']} - {normalize_cpf_digits(p['cpf'])}", {"documentos": []})
        if kind[p["i"]] in ("ok", "pedido_de_outra", "cai", "analise"):
            owner = people[0] if kind[p["i"]] == "pedido_de_outra" else p
            lines = ["CLÍNICA NOVA GESTA - PEDIDO DE EXAME", f"Paciente: {owner['name']}   CPF: {owner['cpf']}", "TRIAGEM",
                     "OXIMETRIA NÃO INVASIVA", "Obs: CID: R06.0", f"Brasília, {HOJE:%d/%m/%Y}"]
            data = order_pdf(lines)
            pdfs[p["aid"]] = data
            sub = drive.add("03_Pedidos_Medicos", folder)
            file_id = drive.add(order_file_name(HOJE, p["aid"]), sub, data)
            fields = {"codigos_tuss": ["41401514"], "medico": MARCONDES, "cids": ["R06.0"], "data_pedido": HOJE.isoformat()}
            document = {"categoria": "pedido_medico", "drive_file_id": file_id, "ocr_campos": fields}
            drive.inside(folder)["ficha_paciente.json"]["data"] = json.dumps({"documentos": [document]}).encode()
        consult = kind[p["i"]] == "consulta"
        changes = {
            "id": f"b{p['i']}", "igut_appointment_id": p["aid"], "patient_name": p["name"], "patient_cpf": p["cpf"], "card_number": p["card"],
            "insurance_name": "STJ" if kind[p["i"]] == "sem_portal" else "INAS - GDF", "specialty": "Ginecologista",
            "appointment_type": "Consulta" if consult else "TRIAGEM", "procedure_codes": [], **ANA,
        }
        orch.store.upsert_job(job(**changes))
    await orch.process_jobs([f"b{p['i']}" for p in people])  # um de cada vez, como o programa faz

    results = {p["aid"]: orch.store.get_job(f"b{p['i']}") for p in people}
    # Cada pedido enviado é o da própria paciente: mesmo PDF, carteirinha, CPF e nome.
    sent = [call for name, call in asked if name in ("com pedido", "consulta")]
    assert len(sent) == 12 + 4 + 2 + 1, {p["i"]: (kind[p["i"]], results[p["aid"]].status.value) for p in people}  # ok, consultas, análise, cai; nunca sem pedido, pedido trocado ou sem portal
    for call in sent:
        p = by_cpf[normalize_cpf_digits(call["cpf"])]
        assert (call["card"], call["name"]) == (p["card"], p["name"])
        if "pdf" in call:
            assert call["pdf"] == pdfs[p["aid"]] and kind[p["i"]] != "pedido_de_outra"
    statuses = {aid: (r.status, r.guide_number) for aid, r in results.items()}
    for p in people:
        k, (status, number) = kind[p["i"]], statuses[p["aid"]]
        if k in ("ok", "consulta"):
            assert (status, number) == (GuideJobStatus.AUTHORIZED, f"1330{p['i']:04d}"), (p["i"], status, results[p["aid"]].denial_reason)
        elif k == "analise":
            assert status == GuideJobStatus.IN_ANALYSIS
        elif k == "sem_pedido":
            assert status == GuideJobStatus.BLOCKED_MISSING_DOCS, (p["i"], status)
        elif k == "pedido_de_outra":
            reason = results[p["aid"]].denial_reason or ""
            assert status == GuideJobStatus.AWAITING_HUMAN_2FA and "não traz o nome nem o CPF" in reason and "Nada foi enviado" in reason, (p["i"], status, reason)
        else:
            assert status not in (GuideJobStatus.AUTHORIZED, GuideJobStatus.IN_ANALYSIS), (p["i"], status)
    # A guia de cada uma foi para o iGUT no atendimento dela e para a pasta dela no Drive.
    assert sorted(closed) == sorted((p["aid"], f"1330{p['i']:04d}") for p in people if kind[p["i"]] in ("ok", "consulta"))
    for p in people:
        folder = next(i["id"] for i in drive.items.values() if i["name"].endswith(normalize_cpf_digits(p["cpf"])) and i["data"] is None)
        guides = drive.inside(folder).get("06_Guias_Autorizadas")
        kept = [g["data"] for g in drive.inside(guides["id"]).values()] if guides else []
        assert kept == ([f"%PDF-guia 1330{p['i']:04d} {p['card']}".encode()] if kind[p["i"]] in ("ok", "consulta") else []), p["i"]

    # O portal que caiu fica pausado e o resto espera; depois da pausa, tudo de novo: nenhuma guia a mais.
    assert results[people[23]["aid"]].status == GuideJobStatus.PORTAL_UNSTABLE_DEFERRED
    orch.store.close_portal_breaker("nova-gesta", "gdf_saude")
    asked.clear()
    await orch.process_jobs([f"b{p['i']}" for p in people])
    again = [call["cpf"] for name, call in asked if name in ("com pedido", "consulta")]
    assert again == [people[23]["cpf"]]  # só a que nunca chegou ao convênio
    assert {"13300020", "13300021"} <= {call["number"] for name, call in asked if name == "acompanha"}


def test_pedido_da_mesma_terapia_com_outro_cid_nao_vira_um_segundo_pedido(tmp_path) -> None:
    """Caso real (28/12/2026): a paciente da nutrição de 05/01 já tinha um pedido de 22/12, de outra médica, com
    CID Z01.4, bioimpedância e antropometria. Antes, por não ter o CID E63.9, o programa o ignorava sem avisar
    e fazia outro pedido por cima. Agora ele é "parecido", com dúvida: o programa diz por que ele não serve e faz um novo, que
    entra na aprovação do médico (documento único de 29/12/2026, erro 4 e 3.7: PDF sem o CID)."""
    plan = pedido("Consulta", professional={"name": MARCONDES, "specialty": "Nutrição"})
    assert plan.relatorio and plan.cids == ["E63.9"]
    pdf = tmp_path / "pedido.pdf"
    linhas = [
        "Pedido Médico", "PACIENTE: Paciente Teste Silva", "CPF: 529.982.247-25", "SOLICITO:",
        "- Acompanhamento Nutricional", "- Avaliação da Composição Corporal por Bioimpedância", "CID: 10-Z014",
        f"Brasília, {HOJE:%d/%m/%Y}",
    ]
    pdf.write_bytes(order_pdf(linhas, signer="MANUELLA ARAUJO COUTO"))
    check = check_order_pdf(pdf, plan, HOJE, other_doctor="OUTRA PROFISSIONAL")
    assert not check.recusado and check.parecido and check.assinado
    assert any("E63.9" in d for d in check.duvidas) and any("MANUELLA" in d for d in check.duvidas)
    # Outra terapia (fono) ou um relatório que só cita nutrição, sem pedir nada, não contam.
    for outras in (["Pedido Médico", *linhas[1:4], "- Sessão de fonoaudiologia", *linhas[6:]],
                   ["Relatório Médico", *linhas[1:3], "Orientação nutricional dada na consulta.", *linhas[6:]]):
        pdf.write_bytes(order_pdf(outras, signer="MANUELLA ARAUJO COUTO"))
        assert not check_order_pdf(pdf, plan, HOJE).parecido, outras


async def test_simulacao_diz_por_que_o_pedido_que_ja_existe_nao_serve(tela, settings, igut, monkeypatch) -> None:
    """Caso real (28/12/2026): nutrição de 05/01 com pedido de 22/12 de outra médica e outro CID. Regra de 29/12/2026
    (documento único, erro 4): o que não serve não vira problema; vai um pedido novo, com o motivo, na aprovação do médico."""
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    person = {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}
    [plan] = EM_USO.orders(horario("Consulta 30 MIN", aid="796", conv="GDF Saúde", esp="Nutricionista"))
    assert plan.relatorio
    igut.slots["796"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": person}
    igut.codes["796"] = [("50000560", "CONSULTA AMBULATORIAL POR NUTRICIONISTA")]
    antes = HOJE - timedelta(days=6)
    linhas = [LINHAS[0], LINHAS[1], "SOLICITO:", "- Acompanhamento Nutricional", "CID: 10-Z014", f"Brasília, {antes:%d/%m/%Y}"]
    igut.save("41", order_pdf(linhas, signer="CAMILA LOPES GUERRA DE OLIVEIRA"), antes, kind="RELATORIOS")
    browser, _ = await tela("?convenio=GDF SAUDE")
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert out[plan.chave][0] == "O PROGRAMA FARIA", out
    assert "faz o pedido (Relatório > Pedido nutri, CID E63.9), porque" in out[plan.chave][1] and "não bate com este atendimento: Não achei no PDF o CID E63.9;" in out[plan.chave][1], out
    assert igut.sent == [] and igut.finished == 0 and igut.uploads == []


async def test_nutricao_leva_antropometria_e_bioimpedancia_que_o_convenio_aceita(tela, settings, igut, monkeypatch) -> None:
    """Lucas, 28/12/2026: na guia de nutrição vão a antropometria (20101090) e a bioimpedância (20101104 e 41301048),
    como a equipe fez no GDF em 06/11. Desde o documento único (29/12/2026, 4.3), vão sempre; sem o código da consulta em "Códigos", nada."""
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    person = {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}
    [plan] = EM_USO.orders(horario("Consulta 30 MIN", aid="797", conv="GDF Saúde", esp="Nutricionista"))
    assert plan.relatorio and plan.relatorio.codigos_junto == ["20101090", "20101104", "41301048"]
    igut.slots["797"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": person}
    igut.codes["797"] = [("50000560", "CONSULTA AMBULATORIAL POR NUTRICIONISTA")]
    browser, _ = await tela("?convenio=GDF SAUDE")
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert "pede a guia com o código 50000560, 20101090, 20101104, 41301048" in out[plan.chave][1], out
    # Mesmo que a tabela do convênio no iGUT não mostre o 41301048: a clínica manda os três sempre.
    igut.insurance_codes = [c for c in igut.insurance_codes if c[0] != "41301048"]
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert "pede a guia com o código 50000560, 20101090, 20101104, 41301048." in out[plan.chave][1], out
    # Sem o código da consulta em "Códigos": não inventa a guia com os outros; vai para uma pessoa.
    igut.codes["797"] = []
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert out[plan.chave][0] == "PARA UMA PESSOA", out
    assert igut.sent == [] and igut.finished == 0 and igut.uploads == []


async def test_no_gdf_a_quantidade_do_igut_vai_na_guia(drive, gdf) -> None:
    orch, fake, _ = gdf
    result = await run(orch, **triagem_gdf(procedure_codes=["41401514"]), metadata={"quantidades": {"41401514": 2, "40901999": 3}})
    assert result["status"] == GuideJobStatus.IN_ANALYSIS, result["denial_reason"]
    [(_, request, _)] = fake.calls
    assert request.quantities == (("41401514", 2),)  # só o que vai nesta guia


COMBO = [("40901203", "US - Tireoide", "1"), ("40901114", "US - Mamas", "1"), ("40901211", "US - Estruturas superficiais", "2"),
         ("40901122", "US - Abdome total", "1"), ("40901300", "US - Transvaginal", "1"), ("40901386", "Doppler colorido", "2"),
         ("40901360", "Doppler vasos cervicais", "1")]


@pytest.fixture
async def combo(tela, drive, settings, monkeypatch, igut, tmp_path):
    """COMBO com carótidas no GDF, com o pedido assinado já no Drive. Devolve o plano, o GDF de mentira e os fechamentos."""
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []}, {MEU: order_pdf()})
    write_ficha(drive, folder, codigos_tuss=[c for c, *_ in COMBO], cids=["Z01.4"])
    fake, closed, pdf = FakeGdf(), [], tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-guia")
    fake.answer = {"status": "AUTHORIZED", "guide_number": "13200001", "auth_password": "901", "validity_date": "26/01/2027", "pdf_path": str(pdf)}
    monkeypatch.setattr(maestro, "MaidaGdfConnector", fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")

    async def close(self, job, result, **_) -> dict:
        closed.append((job.batch_index, result.guide_number))
        return {"success": True, "errors": [], "pdf_uploaded": True}

    monkeypatch.setattr(GuideOrchestrator, "igut_close_guide", close)
    [plan] = EM_USO.orders(horario("COMBO COM CARÓTIDAS", conv="GDF Saúde", esp="Ultrassonografia"))
    igut.codes["777"] = COMBO
    igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}}
    programa.mark(plan.chave, pdf=MEU)
    browser, _ = await tela("?convenio=GDF SAUDE")
    return browser, plan, fake, closed


async def test_combo_do_gdf_pede_duas_guias_com_as_quantidades_do_igut(combo, settings, capsys) -> None:
    browser, plan, fake, closed = combo
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert out[plan.chave][0] == "O PROGRAMA FARIA" and fake.calls == [], out
    assert "pede 2 guias, divididas como a equipe faz: 40901114, 40901300, 40901386 x2, 40901360; 40901203, 40901211 x2, 40901122" in out[plan.chave][1]
    capsys.readouterr()
    result = await programa.authorize(browser, settings, "Asa Norte", [plan])
    said = capsys.readouterr().out
    asked = [{c: r.quantity(c) for c in r.codes} for name, r, _ in fake.calls if name == "com pedido"]
    assert asked == [
        {"40901114": 1, "40901300": 1, "40901386": 2, "40901360": 1},  # na ordem e com a quantidade do iGUT
        {"40901203": 1, "40901211": 2, "40901122": 1},
    ], said
    assert [r.codes for _, r, _ in fake.calls] == [("40901114", "40901300", "40901386", "40901360"), ("40901203", "40901211", "40901122")]
    assert closed == [(0, "13200001"), (1, "13200001")]
    assert result[plan.chave]["situacao"] == "autorizada" and "Segunda guia: GUIA AUTORIZADA" in result[plan.chave]["mensagem"]
    # Rodar de novo não pede nenhuma das duas outra vez.
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert len(fake.calls) == 2 and capsys.readouterr().out.count("já está pronta") == 2


async def test_combo_so_pede_a_segunda_guia_depois_da_primeira(combo, settings, capsys) -> None:
    browser, plan, fake, closed = combo
    fake.answer = {"status": "NEEDS_PERSON", "guide_number": "", "denial_reason": "O GDF não mostrou a paciente."}
    result = await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert [r.codes for _, r, _ in fake.calls] == [("40901114", "40901300", "40901386", "40901360")] and closed == []
    assert result[plan.chave]["situacao"] == "pessoa"
    assert "Segunda guia: Não pedi a segunda guia: ela só vai depois que a primeira sair." in result[plan.chave]["mensagem"]


async def test_combo_com_codigo_fora_da_divisao_continua_com_a_equipe(combo, settings, igut, capsys) -> None:
    browser, plan, fake, _ = combo
    igut.codes["777"] = [*COMBO, ("40901289", "US - outro")]
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out)
    assert out[plan.chave][0] == "PARA UMA PESSOA" and "São 8 códigos" in out[plan.chave][1]
    result = await programa.authorize(browser, settings, "Asa Norte", [plan])
    assert fake.calls == [] and result[plan.chave]["situacao"] == "pessoa", result


async def test_fechar_a_segunda_guia_nao_mexe_na_primeira(settings, tmp_path) -> None:
    """A segunda guia do COMBO: o PDF vai para o paciente, e o número fica para a equipe. "Códigos e Guia" tem a primeira."""
    pdf, scripts, sent, files = tmp_path / "guia.pdf", [], [], []
    pdf.write_bytes(order_pdf())

    class Page:
        url = "https://igut.exemplo/"

        async def evaluate(self, script, *_):
            if script is igut_web._PDF_ROWS:
                return list(files)
            if script is igut_web._CLOSE_WINDOWS:  # deixar a tela limpa no fim não grava nada
                return None
            scripts.append(script)
            return {"ok": True, "pid": "2"}

    class Request:
        async def post(self, url, *, multipart, timeout):
            async def text() -> str:
                return "1"

            sent.append(multipart["prontuariopdfConsultaid"])
            files.append(f"{multipart['prontuariopdfNome']} DOCUMENTOS {multipart['prontuariopdfObs']}")
            return SimpleNamespace(ok=True, status=200, text=text)

    class Scraper(IgutWebScraper):
        async def __aenter__(self):
            self._page, self._context = Page(), SimpleNamespace(request=Request())
            return self

        async def __aexit__(self, *_):
            return None

    orch, _ = orchestrator(settings)
    orch._igut_scraper = lambda **_: Scraper(base_url="https://igut.exemplo", dry_run=False)
    second, _ = orch.store.upsert_job(job(batch_index=1, appointment_type="COMBO", procedure_codes=["40901203", "40901211", "40901122"]))
    authorized = PortalExecutionResult(final_status="AUTHORIZED", guide_number="56", pdf_local_path=str(pdf))
    result = await orch.igut_close_guide(second, authorized, dry_run=False)
    assert sent == ["777"] and result["pdf_uploaded"] and len(scripts) == 2
    assert not result["status_changed"] and not result["codigos_guia_filled"] and result["success"] is False
    assert "segunda guia deste atendimento, nº 56 (40901203, 40901211, 40901122)" in result["errors"][0]


async def test_para_uma_pessoa_com_guia_ja_lancada_no_igut_fica_como_ja_tem_guia(tela, settings, igut) -> None:
    """Caso real (06/01/2027): "Procedimento" com um código que o sistema não sabe pedir (era a colposcopia; hoje, um código que o catálogo não lê), já
    autorizado pela equipe. O sistema não sabe fazer o pedido, mas a guia já está lá: não é caso para uma pessoa."""
    person = {"id": "2", "numerocarteiraconvenio": "0045012345678901", "datavalidade": ""}
    plans = []
    for aid in ("790", "791"):
        plan = CAT.plan({**horario("Procedimento", aid=aid, conv="GDF Saúde", esp="Ginecologista"),
                         "igut_codes": ["31303170"], "igut_nomes": {"31303170": "Procedimento desconhecido"}})
        assert plan.decisao == CONFERIR and "Procedimento desconhecido (31303170)" in plan.motivo, plan.motivo
        plans.append(plan)
        igut.slots[aid] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": person}
    igut.guides["790"] = {"ConsultaGuiaOperadora": "777001", "Consultadataautorizacao": "22/12/2026"}
    browser, _ = await tela("?convenio=GDF SAUDE")
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", plans, out=out)
    assert out[plans[0].chave] == ("JÁ TEM GUIA", "Guia 777001 de 22/12/2026 em Códigos e Guia, no iGUT. Não pede outra.")
    assert out[plans[1].chave][0] == "PARA UMA PESSOA" and "Procedimento desconhecido" in out[plans[1].chave][1]
    assert igut.sent == [] and igut.finished == 0 and igut.status == {} and igut.uploads == []  # nada foi gravado


async def test_saude_caixa_com_pedido_vai_pelo_conector_com_o_anexo_e_sem_ia(drive, settings) -> None:
    """Saúde Caixa com pedido: o mesmo conector da consulta (sem IA), com o PDF do pedido, o CID e a data dele."""
    right = order_pdf()
    folder = drive.patient(f"PACIENTE - {CPF}", {"documentos": []}, {MEU: right, DE_OUTRO: b"%PDF-outro"})
    write_ficha(drive, folder, codigos_tuss=["40901300"], cids=["Z01.4"])
    orch = GuideOrchestrator(settings, browser_agent=FakePortal())
    orch.order_catalog = CAT
    seen: list[dict] = []

    async def caixa(**call) -> PortalExecutionResult:
        seen.append(call)
        return PortalExecutionResult(final_status="AUTHORIZED", guide_number="94200520")

    orch._execute_benner_wes = caixa
    saved, _ = orch.store.upsert_job(job(insurance_name="Saúde Caixa", metadata={"quantidades": {"40901300": 1}}))
    result = (await orch.process_job(saved.id))["job"]
    assert result["status"] == GuideJobStatus.AUTHORIZED, result["denial_reason"]
    [call] = seen
    assert Path(call["order"]["pdf"]).read_bytes() == right  # o pedido deste atendimento, não o de outro
    assert (call["order"]["cid"], call["order"]["date"]) == ("Z01.4", HOJE.isoformat())
    assert orch.browser_agent.calls == []  # nada de IA


async def test_saude_caixa_com_pedido_sem_tipo_de_atendimento_configurado_nao_envia(drive, settings) -> None:
    folder = drive.patient(f"PACIENTE - {CPF}", {"documentos": []}, {MEU: order_pdf()})
    write_ficha(drive, folder, codigos_tuss=["40901300"], cids=["Z01.4"])
    orch = GuideOrchestrator(settings, browser_agent=FakePortal())
    orch.order_catalog = CAT
    orch.pack.portals["saude_caixa"] = {**orch.pack.portals["saude_caixa"], "tipo_atendimento_com_pedido": {"4130": "Exames"}}
    called: list = []

    async def caixa(**call) -> PortalExecutionResult:
        called.append(call)
        return PortalExecutionResult(final_status="AUTHORIZED", guide_number="1")

    orch._execute_benner_wes = caixa
    saved, _ = orch.store.upsert_job(job(insurance_name="Saúde Caixa"))
    result = (await orch.process_job(saved.id))["job"]
    # 40901300 (ecografia) não está na tabela deste teste: não chuta o tipo de atendimento
    assert called == [] and "tipo de atendimento" in str(result["denial_reason"]) and "Nada foi enviado" in str(result["denial_reason"])


def test_o_cid_que_vai_para_a_guia_e_o_que_esta_no_pdf(tmp_path) -> None:
    """Relatório com "qualquer um" dos CIDs: a ficha guarda só os que o PDF assinado traz (a guia leva o primeiro)."""
    plan = CAT.plan(appt("Consulta Semanal", esp="Fisioterapeuta geral", conv="INAS - GDF"))
    assert plan.relatorio and plan.relatorio.cids_modo == "qualquer" and plan.cids[0] == "R10.2"
    pdf = tmp_path / "relatorio.pdf"
    base = ["RELATÓRIO CLÍNICO FISIOTERAPÊUTICO", "Paciente: Paciente Teste Silva   CPF: 529.982.247-25", "Assoalho pélvico, 4 sessões"]
    for cid_no_pdf, esperado in (("CID: N80.0", ["N80.0"]), ("CID: R10.2", ["R10.2"]), ("CID: R10.2 e N80.0", ["R10.2", "N80.0"])):
        pdf.write_bytes(order_pdf([*base, cid_no_pdf, f"Brasília, {HOJE:%d/%m/%Y}"]))
        assert check_order_pdf(pdf, plan, HOJE).cids == esperado


def test_pedido_que_ja_existia_assinado_por_medico_da_clinica_serve(tmp_path) -> None:
    """Caso real (14/01/2027): pedido já feito e assinado pela Dra. Larissa. É um pedido válido; fazer outro duplicaria."""
    plan = CAT.plan(appt("US Transvaginal"))
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(order_pdf(signer="LARISSA ABU KAMEL LASMAR"))
    sem_lista = check_order_pdf(pdf, plan, HOJE, other_doctor="ANDREA MARTINS DE OLIVEIRA FURTADO")
    assert any("assinado por LARISSA" in d for d in sem_lista.duvidas)
    com_lista = check_order_pdf(pdf, plan, HOJE, other_doctor="ANDREA MARTINS DE OLIVEIRA FURTADO",
                                clinic_doctors=["LARISSA ABU KAMEL LASMAR", MARCONDES])
    assert com_lista.duvidas == [] and com_lista.assinado_por == ["LARISSA ABU KAMEL LASMAR"]
    # Quem não é médico da clínica continua em dúvida.
    pdf.write_bytes(order_pdf(signer="MEDICO DE FORA DA CLINICA"))
    assert check_order_pdf(pdf, plan, HOJE, clinic_doctors=["LARISSA ABU KAMEL LASMAR"]).duvidas


def test_lista_de_medicos_da_clinica_nao_tem_quem_nao_e_medico(settings) -> None:
    medicos = programa.clinic_doctors(settings)
    assert "LARISSA ABU KAMEL LASMAR" in medicos and MARCONDES in medicos
    assert "REGINA SABOIA PINHEIRO LIMA" not in medicos  # fisioterapeuta não assina pedido médico


class Registros:
    """No lugar do iGUT: "Códigos e Guia" do atendimento e a lista de códigos que o convênio aceita."""

    def __init__(self, linhas: list[tuple[str, str]], aceitos: set[str]) -> None:
        self.linhas, self.aceitos = linhas, aceitos

    async def codes(self, appointment_id: str, *, linked: bool = False) -> list[tuple[str, str]]:
        return self.linhas

    async def insurance_codes(self, appointment_id: str) -> set[str]:
        return self.aceitos

    async def accepted(self, appointment_id: str, codes: list[str], table: str = "") -> set[str]:
        return {c for c in codes if c in self.aceitos}


NUTRI = ["50000560", "20101090", "20101104", "41301048"]


@pytest.mark.parametrize(("convenio", "linhas", "aceitos", "esperado"), [
    ("INAS - GDF", [], set(NUTRI), NUTRI),
    # Documento único de 29/12/2026, 4.3: os três códigos vão sempre junto, nos dois convênios, mesmo sem estar na tabela do iGUT.
    ("INAS - GDF", [], {"50000560", "20101090"}, NUTRI),
    ("INAS - GDF", [], {"20101090"}, []),  # o convênio não aceita o código principal: não chuta, fica para uma pessoa
    ("INAS - GDF", [("10101012", "CONSULTA EM CONSULTORIO")], {"50000560"}, NUTRI),  # o código da consulta não conta
    ("INAS - GDF", [("50000470", "SESSAO NUTRICAO")], {"50000560"}, []),  # a equipe lançou o dela: vale o dela (fica como está)
    ("SAUDE CAIXA", [], {"20101090"}, NUTRI),  # a tabela da Caixa no iGUT não tem o 50000560; as guias autorizadas têm
    ("SAUDE CAIXA", [("10101012", "CONSULTA EM CONSULTORIO")], set(), NUTRI),
    ("SAUDE CAIXA", [("50000470", "SESSAO NUTRICAO")], set(NUTRI), []),
])
async def test_codigo_pela_regra_so_se_a_equipe_nao_lancou_e_o_convenio_aceita(convenio, linhas, aceitos, esperado) -> None:
    plan = CAT.plan(appt("Consulta 30 MIN", esp="Nutricionista", conv=convenio))
    assert plan.decisao == PREPARAR and plan.codigos == []
    await programa.fill_codes(Registros(linhas, aceitos), CAT, {}, ROUTER, plan)
    assert plan.codigos == esperado


@pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
@pytest.mark.parametrize(("linhas", "aceitos", "esperado"), [
    ([], {"40901246"}, ["40901246"]),
    ([("10101012", "CONSULTA EM CONSULTORIO")], {"40901246"}, ["40901246"]),  # o código da consulta não é o do exame
    ([], set(), []),  # o convênio não aceita: fica para uma pessoa
    ([("10101012", "CONSULTA EM CONSULTORIO"), ("40901238", "US OBSTETRICA")], {"40901246"}, []),  # a equipe lançou outro: vale o dela
])
async def test_exame_junto_da_consulta_tambem_recebe_o_codigo(convenio, linhas, aceitos, esperado) -> None:
    """Caso real de 05/01/2027: a consulta com "ecografia obstétrica com Doppler" no mesmo horário parava "sem o código do exame"."""
    slot = {**appt("CONSULTA - 20 MIN", conv=convenio), "tipos_secundarios": ["Ecografia Obstétrica com Doppler"]}
    planos = {p.guia: p for p in EM_USO.plan_agenda([slot]) if programa.falta_codigo(p)}
    assert set(planos) == {"exame"}
    await programa.fill_codes(Registros(linhas, aceitos), CAT, {}, ROUTER, planos["exame"])
    assert planos["exame"].codigos == esperado


@pytest.mark.parametrize(("tipo", "especialidade", "codigos"), [
    ("TRIAGEM", "Ginecologista", ("41401514",)),  # a guia da triagem é conferida pelo código da triagem
    ("Consulta 30 MIN", "Nutricionista", ()),  # sem saber o código, confere só a paciente: nunca o 10101012
])
@NOS_DOIS
async def test_guia_da_equipe_e_conferida_pelo_codigo_do_atendimento(
    tela, drive, settings, monkeypatch, igut, tipo, especialidade, codigos, convenio, conector, portal,
) -> None:
    """Caso real (29/12/2026): guias de triagem da equipe viravam "é de outro procedimento (não tem 10101012)"."""
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    fake = FakeGdf()
    fake.answer = {"status": "NEEDS_PERSON", "guide_number": "555", "denial_reason": "?"}
    monkeypatch.setattr(maestro, conector, fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    [plan] = EM_USO.orders(horario(tipo, conv=convenio, esp=especialidade))
    browser, _ = await tela(f"?convenio={convenio}")
    igut.guides["777"] = {"ConsultaGuiaOperadora": "555", "Consultadataautorizacao": f"{HOJE:%d/%m/%Y}"}
    await programa.authorize(browser, settings, "Asa Norte", [plan])
    [(nome, numero, chamada)] = fake.calls
    assert (nome, numero, tuple(chamada["codes"])) == ("acompanha", "555", codigos)


@pytest.mark.parametrize(("confirmada", "ligada", "gravou"), [("12345678901234", True, True), ("", True, False), ("12345678901234", False, False)])
async def test_carteirinha_da_foto_vai_na_guia_e_so_depois_no_cadastro(tela, drive, settings, monkeypatch, igut, capsys, confirmada, ligada, gravou) -> None:
    """Sem número digitado, usa o da foto. No cadastro, só entra o que o portal reconheceu (e não a paciente achada pelo CPF)."""
    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    fake = FakeGdf()
    fake.card_confirmed = confirmada
    fake.answer = {"status": "AUTHORIZED", "guide_number": "13200001", "auth_password": "901"}
    monkeypatch.setattr(maestro, "MaidaGdfConnector", fake)
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    cadastro: list[tuple] = []

    async def foto(_registros, atendimento, paciente, regra):
        assert atendimento == "777" and regra["tamanhos"] == [9, 14]
        return programa.CardResult(numero="12345678901234")

    async def grava(_page, paciente, convenio, numero):
        cadastro.append((convenio, numero))
        return True, "Carteirinha gravada no cadastro."

    monkeypatch.setattr(programa, "_fotos_lidas", {})
    criar = maestro.MedicalOrderCatalog.__init__
    monkeypatch.setattr(maestro.MedicalOrderCatalog, "__init__", lambda eu, dados, **k: criar(
        eu, {**dados, "carteirinhas": {**dados.get("carteirinhas", {}), "gravar_no_cadastro": ligada}}, **k))
    monkeypatch.setattr(programa, "card_from_files", foto)
    monkeypatch.setattr(programa, "save_card", grava)
    [plan] = EM_USO.orders(horario("Consulta - 20 min", conv="GDF Saúde", esp="Ginecologista"))
    plan.appointment.update(card_number="", agenda_card_number="")
    igut.slots["777"] = {"Consulta": {}, "Paciente": {"id": 2, "numerocarteiraconvenio": ""}}  # é dela, e sem número digitado
    browser, _ = await tela("?convenio=GDF SAUDE")
    result = (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"]
    assert result["guia"] == "13200001", result
    [(nome, _, chamada)] = fake.calls
    assert (nome, chamada["card_number"]) == ("consulta", "12345678901234")
    assert cadastro == ([("GDF Saúde", "12345678901234")] if gravou else [])
    assert "lida nos arquivos da paciente: final 1234" in capsys.readouterr().out
    assert ("Digite o número no cadastro" in result.get("pendencias", "")) is bool(confirmada and not ligada)


@pytest.mark.parametrize(("conv", "digitada"), [("GDF Saúde", "0045012345"), ("SAUDE CAIXA", "00450123456")])
async def test_carteirinha_com_digitos_faltando_nao_vai_para_o_portal(tela, drive, settings, monkeypatch, igut, conv, digitada) -> None:
    """Digitada pela metade e sem outra nos arquivos: não pede a guia, e uma pessoa confere (orientação do Lucas, 29/12/2026)."""
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")

    async def nunca(*_, **__):
        raise AssertionError("abriu o portal com a carteirinha incompleta")

    monkeypatch.setattr(GuideOrchestrator, "process_jobs", nunca)
    monkeypatch.setattr(programa, "_fotos_lidas", {})
    [plan] = EM_USO.orders(horario("Consulta - 20 min", conv=conv, esp="Ginecologista"))
    plan.appointment.update(card_number=digitada, agenda_card_number="")
    igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": digitada}, "Paciente": {"id": "2", "numerocarteiraconvenio": digitada}}
    browser, _ = await tela()
    result = (await programa.authorize(browser, settings, "Asa Norte", [plan]))["777"]
    assert result["situacao"] == "pessoa" and result["guia"] == "", result
    assert f"tem {len(digitada)}" in result["mensagem"] and "digite no cadastro" in result["mensagem"], result


@pytest.mark.parametrize("conv", ["GDF Saúde", "SAUDE CAIXA"])
async def test_cadastro_que_o_igut_so_acha_pelo_cpf(tela, settings, igut, conv) -> None:
    """Dois casos de janeiro/2027 (06/01 no Saúde Caixa e 08/01 no GDF) paravam em "achei 0 cadastros": pelo CPF com pontos, acha."""
    _, page = await tela()
    [plan] = EM_USO.orders(horario("Consulta - 20 min", conv=conv, esp="Ginecologista"))
    igut.only_by_cpf = True
    assert await IgutRecords(page).patient_id(plan) == "2"
    plan.appointment["patient"] = {**plan.appointment["patient"], "name": "Outra Pessoa Souza"}  # achou pelo CPF, e o nome não bate: para
    with pytest.raises(OrderPreparationError, match="diferente do nome na agenda"):
        await IgutRecords(page).patient_id(plan)
    plan.appointment["patient"] = {**plan.appointment["patient"], "cpf": "987.654.321-00"}
    with pytest.raises(OrderPreparationError, match="Não achei no iGUT"):
        await IgutRecords(page).patient_id(plan)


@pytest.mark.parametrize(("motivo", "situacao"), [
    ("O beneficiário atingiu a quantidade máxima de solicitações do item para o período.", "sem_guia"), ("Beneficiário sem cobertura.", "pessoa")])
async def test_triagem_ja_negada_pelo_limite_do_periodo_nao_chama_ninguem(motivo, situacao, tela, drive, settings, monkeypatch, igut, tmp_path) -> None:
    """Caso real (30/12/2026): a coleta já tinha sido negada em novembro. A consulta tem a guia dela e segue; não pede outra."""
    pedidos: list = []

    class Convenio(FakeGdf):
        async def authorize_with_order(self, *_, guide_check=None, **__) -> dict:
            choice = await guide_check.decidir([Guia("13300077", date.today() - timedelta(days=9), NEGADA, frozenset({"41401514"}), False, motivo=motivo)])
            assert choice.fazer == PESSOA
            pedidos.append(choice.numero)
            return {"status": "NEEDS_PERSON", "guide_number": "", "denial_reason": choice.motivo}

    drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    monkeypatch.setattr(maestro, "MaidaGdfConnector", Convenio())
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    plan = next(p for p in EM_USO.orders(horario("Consulta - 20 min", conv="GDF Saúde", esp="Ginecologista", tipos_secundarios=["Triagem"])) if p.guia == "triagem")
    igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789"}, "Paciente": {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}}
    browser, _ = await tela("?convenio=GDF SAUDE")
    assert await programa.run_list(browser, settings, "Asa Norte", [plan]) == []
    result = (await programa.authorize(browser, settings, "Asa Norte", [plan]))[plan.chave]
    assert (result["situacao"], pedidos) == (situacao, ["13300077"]), result


@pytest.mark.parametrize(("codigos", "tipo"), [
    (["50000560", "20101090", "20101104", "41301048"], "Consulta"),  # nutrição completa: campo 32 = 4 nas guias da equipe
    (["50000560", "20101090", "20101104"], "Consulta"),
    (["41301048"], "Exames"),  # a bioimpedância sozinha continua como exame
    (["50000616", "31602215"], "Outras Terapias"),
    (["50000560", "41301099"], ""),  # mistura que a equipe nunca fez: não chuta
])
def test_tipo_de_atendimento_do_saude_caixa(settings, codigos, tipo) -> None:
    assert GuideOrchestrator(settings, browser_agent=FakePortal())._attendance_with_order("saude_caixa", codigos) == tipo
