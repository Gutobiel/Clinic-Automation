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
from urllib.parse import parse_qs, quote, unquote, urlsplit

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
from core.connectors.igut_web import IgutWebScraper
from core.domain.medical_order_catalog import MedicalOrderCatalog, order_file_name, order_file_owner
from core.domain.medical_order_policy import normalize_text
from core.domain.order_approval import DailyApproval
from core.domain.models import BrowserActionDecision, GuideJob, GuideJobStatus, PortalExecutionResult
from core.orchestrator.router import PortalRouter
from core.orchestrator.runner import GuideOrchestrator
from scripts import demo_interativa_convenio as atalho1
from scripts import preparar_pedidos_medicos as programa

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


async def test_com_pedido_a_ia_opera_o_saude_caixa_e_o_gdf(drive, settings, monkeypatch) -> None:
    """A clínica respondeu que é a IA que envia o pedido no portal; antes, o sistema parava e pedia para fazer à mão."""
    for name in ("PORTAL_AMHP_URL", "PORTAL_SAUDE_CAIXA_USER", "SAUDE_CAIXA_USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")
    ficha = {"documentos": []}
    folder = drive.patient(f"PACIENTE - {CPF}", ficha, {MEU: order_pdf()})
    order = {"categoria": "pedido_medico", "drive_file_id": drive.orders(folder)[MEU]["id"], "ocr_campos": {"codigos_tuss": ["40901300"], "medico": MARCONDES}}
    drive.inside(folder)["ficha_paciente.json"]["data"] = json.dumps({"documentos": [order]}).encode()
    settings.openai_api_key = "x"
    orch, used = orchestrator(settings)
    caixa = await run(orch, id="a", insurance_name="Saúde Caixa", procedure_codes=[])
    gdf = await run(orch, id="b", batch_index=1, insurance_name="INAS - GDF Saúde", specialty="Fonoaudiologia", appointment_type="Consulta")
    assert [caixa["status"], gdf["status"]] == [GuideJobStatus.IN_ANALYSIS] * 2 and used == []
    first, second = orch.browser_agent.calls
    assert first["start_url"] == "https://portal.amhp.com.br/" and first["portal_credentials"]["username"] == "clinica"
    assert first["job"].procedure_codes == ["40901300"] and first["job"].metadata["medical_order_doctor"] == MARCONDES
    assert second["start_url"].endswith("/sp-sadt") and first["custom_goal"] is second["custom_goal"] is None
    for call in (first, second):
        assert Path(call["medical_order_local_path"]).read_bytes().startswith(b"%PDF")
        assert call["route"].requires_medical_order_attachment
    # Guia que alguém já autorizou à mão: o sistema só baixa, mesmo sem o código.
    await run(orch, id="c", batch_index=2, insurance_name="Saúde Caixa", procedure_codes=[], igut_appointment_id="778",
              metadata={"existing_authorization": "123", "medical_order_local_path": "x"})
    assert used == ["caixa []"]


async def test_sem_ia_ou_com_codigos_demais_nada_vai_ao_convenio(drive, settings) -> None:
    drive.patient(f"PACIENTE - {CPF}", {}, {MEU: order_pdf()})
    orch, used = orchestrator(settings)
    settings.openai_api_key = settings.gemini_api_key = ""
    sem_chave = await run(orch, id="a", insurance_name="Saúde Caixa")
    settings.openai_api_key = "x"
    muitos = await run(orch, id="b", batch_index=1, insurance_name="INAS - GDF Saúde", procedure_codes=[f"4090130{n}" for n in range(5)])
    for result, reason in ((sem_chave, "chave da IA"), (muitos, "aceita até 4")):
        assert result["status"] == GuideJobStatus.AWAITING_HUMAN_2FA
        assert reason in result["denial_reason"] and "Nada foi enviado" in result["denial_reason"]
    assert used == [] and orch.browser_agent.calls == []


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
        **appt(tipo, aid=aid, conv=conv, esp=esp), "card_number": "0045012345678901", "unit": {"name": "Asa Norte"},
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
    # A triagem só entra na consulta de gineco ou obstetrícia, e nunca em Postal, Amil, particular ou convênio sem portal.
    assert sorted(j["igut_appointment_id"] for j in separate) == sorted(f"{n}{m}-triagem" for n in (1, 2, 3, 5) for m in (0, 1, 2))


async def test_consulta_com_coleta_e_exame_vira_uma_guia_para_cada_um(settings) -> None:
    names = ["CONSULTA GINECOLOGIA", "Coleta de material cérvico-vaginal", "Oximetria Não Invasiva", "US - Transvaginal (útero, ovário, anexos e vagina)"]
    codes = ["90050390", "41301099", "41401514", "40901300"]
    slot = horario(" ".join(names), conv="TJDF", explicit_tuss_codes=codes, procedures=[{"name": n, "tuss_code": c} for n, c in zip(names, codes, strict=True)])
    other = {"patient": {"id": "3", "name": "Outra Pessoa", "cpf": "111.444.777-35", "phone": ""}}
    exam = horario("US Mamária + Triagem", "778", explicit_tuss_codes=["40901114", "41401514"], **other)
    made = await jobs_of(settings, [slot, exam])
    seen = [(j["igut_appointment_id"], j["appointment_type"].split(":")[0], j["procedure_codes"], j["metadata"].get("igut_parent_id")) for j in made]
    assert seen == [
        ("777", "Consulta", ["90050390"], None), ("777-triagem", "Triagem", ["41401514"], "777"),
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
    orders = {order_file_name(HOJE, f"777-{g}"): order_pdf([*LINHAS[:2], g]) for g in ("triagem", "coleta")}
    drive.patient(f"PACIENTE - {CPF}", {"documentos": []}, {DO_CRM: b"%PDF-crm", **orders})
    settings.openai_api_key = "x"
    orch, used = orchestrator(settings)
    slot = horario("Consulta com coleta de preventivo", date=HOJE.isoformat())
    for created in (await orch._create_jobs_from_appointments([slot]))["jobs"]:
        assert (await orch.process_job(created["id"]))["job"]["status"] == GuideJobStatus.IN_ANALYSIS
    assert used == ["caixa ['10101012']"]  # a consulta, pelo mesmo caminho de antes e sem pedido
    sent = {c["job"].igut_appointment_id: (c["job"].procedure_codes, Path(c["medical_order_local_path"]).read_bytes()) for c in orch.browser_agent.calls}
    triagem, coleta = orders.values()
    assert sent == {"777-triagem": (["41401514"], triagem), "777-coleta": (["41301099"], coleta)}


async def test_fechar_a_guia_separada_nao_mexe_na_da_consulta(settings, tmp_path) -> None:
    pdf, scripts, sent = tmp_path / "guia.pdf", [], []
    pdf.write_bytes(order_pdf())

    class Page:
        url = "https://igut.exemplo/"

        async def evaluate(self, script, *_):
            scripts.append(script)
            return {"ok": True, "pid": "2"}

    class Request:
        async def post(self, url, *, multipart, timeout):
            async def text() -> str:
                return "1"

            sent.append((url.rsplit("/", 1)[1], multipart["prontuariopdfNome"].split(" DR")[0][:11], multipart["prontuariopdfConsultaid"]))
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
    assert sent == [("2", "AUT TRIAGEM", "777")] and result["pdf_uploaded"]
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


class FakeIgut:
    """Réplica das telas mais as consultas de leitura do iGUT, com os formatos vistos no iGUT real em 23/12/2026."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.off: dict[str, dict] = {}
        self.codes: dict[str, list[tuple[str, str]]] = {}
        self.linked: dict[str, list[str]] = {}  # guias vinculadas a cada atendimento
        self.visits: list[tuple[date, str]] | None = []  # aba Atendimentos: dia e tipo; None = a lista não veio
        self.slots: dict[str, dict] = {}
        self.when_saved: bytes | None = None  # PDF que o iGUT gera ao salvar; sem ele, sai com o que foi mandado da tela
        self.prints = False  # True: gera o PDF com o que foi mandado da tela
        self.signed = "S"
        self.save_answer: tuple[int, bytes] | None = None  # resposta errada no lugar da normal
        self.closes = True
        self.sent: list[dict[str, str]] = []  # o que a tela mandou salvar
        self.finished = 0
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
        if path == "/pacientes/lista":
            rows = ["PACIENTE TESTE SILVA|111.111.111-11|1|77|PARTICULAR||x", "PACIENTE TESTE SILVA|529.982.247-25|2|77|PARTICULAR||x"]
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
        if method == "POST" and (match := re.fullmatch(r"/consultas/examesnovo/(\d+)/CONSULTA", path)):
            rows = self.codes.get(match[1], [])
            fields = "".join(
                f"<article><input name=exameTabela{n} value=22><input name=exame{n} value='{code}'><input name=exameDesc{n} value='{name}'></article>"
                for n, (code, name) in enumerate(rows, 1)
            )
            tabs = "".join(
                f"<li><a data-toggle='tab' href='#guia{n}' onclick='calcularTotaisExames({child});'>GUIA</a></li>"
                for n, child in enumerate([match[1], *self.linked.get(match[1], [])])
            )
            return 200, html, f"<ul>{tabs}</ul><input id=ultimo_seq_pai value={len(rows)}><div id=linhaExame0>{fields}</div>".encode(), {}
        if path in self.files:
            return 200, "application/pdf", self.files[path], {"Content-Disposition": 'attachment; filename="pedido.pdf"'}
        return 404, html, b"", {}


@pytest.fixture
def igut(settings):
    fake = FakeIgut()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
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
        with pytest.raises(OrderPreparationError, match="0 cadastros"):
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


def test_a_aprovacao_vale_so_para_hoje_e_para_o_que_foi_aprovado() -> None:
    plan, now = pedido("US Transvaginal"), datetime.now()
    approval = DailyApproval.of("  Dr.  Marcondes ", [plan])
    assert approval.por == "Dr. Marcondes" and approval.covers(plan, now.date())
    assert not approval.covers(plan, now.date() + timedelta(days=1))
    assert not DailyApproval.of("x", [plan], em=now - timedelta(days=1)).covers(plan, now.date())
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
    respostas["NÃO devem ser feitos"] = lambda replies=iter(["abc", "9", "2"]): asyncio.sleep(0, next(replies))
    browser, page = await tela("?lembretes&observacao")
    problems = await programa.run_list(browser, settings, "Asa Norte", plans)
    said = capsys.readouterr().out

    # Só a pergunta da lista (repetida até a resposta fazer sentido) e o nome de quem aprova.
    assert [q[:8] for q in respostas["_perguntas"]] == ["Números "] * 3 + ["Para apr"]
    assert "PARA APROVAR: 4 pedido(s)" in said and "Para aprovar 3 pedido(s)" in respostas["_perguntas"][-1]
    # Salvou só os dois aprovados que existem na tela, no mesmo atendimento, finalizado uma vez.
    assert [(s["itens"], s["obs"]) for s in igut.sent] == [("ECOGRAFIA TRANSVAGINAL", "CID: Z01.4"), ("TRIAGEM|OXIMETRIA NÃO INVASIVA", "CID: R06.0")]
    assert igut.finished == 1 and "FINALIZADOS: 2" in said and "PACIENTE COM ALERGIA A LÁTEX" in said
    assert await page.evaluate("[window.emitiu, window.imprimiu, window.novo].every(x => x === undefined)")
    # O Holter já feito por um médico foi usado sem aprovação; o pedido com dúvida e o que não existe foram para alguém.
    assert set(drive.orders(folder)) == {order_file_name(ontem, "779"), order_file_name(HOJE, "777"), order_file_name(HOJE, "778-triagem")}
    assert [(p.chave, r.split(":")[0]) for p, r in problems] == [
        ("780", f"Já há um pedido de {ontem:%d/%m/%Y} parecido, mas com dúvida"), ("783", problems[1][1].split(":")[0]),
    ]
    assert "EXAME QUE NÃO EXISTE" in problems[1][1] and "não foi salvo" in problems[1][1]
    done = programa.load_done()
    assert set(done) == {"779", "777", "778-triagem"} and not any("pedido" in d for d in done.values())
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
    await refused("não está na lista aprovada", DailyApproval.of("Dr", [plan], em=datetime.now() - timedelta(days=1)))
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


async def test_lista_salva_relatorio_pela_aba_relatorio(tela, drive, settings, igut) -> None:
    folder = drive.patient(f"PACIENTE TESTE - {CPF}", {"documentos": []})
    browser, _ = await tela()
    plan = pedido("Consulta", professional={"name": MARCONDES, "specialty": "Nutrição"})
    assert await programa.run_list(browser, settings, "Asa Norte", [plan]) == []
    assert "Acompanhamento Nutricional" in igut.sent[0]["Relatoriosmedico"] and igut.finished == 1
    assert set(drive.orders(folder)) == {MEU} and programa.load_done()["777"]["igut"] == "RELATORIOS/900"


async def test_sem_internet_avisa_e_segue(settings, respostas, capsys) -> None:
    async def offline(url: str) -> None:
        raise PlaywrightError("net::ERR_INTERNET_DISCONNECTED")

    context = SimpleNamespace(pages=[SimpleNamespace(url="https://igut", goto=offline)], on=lambda *_: None)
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

    async def no_internet(*_):
        raise httpx.ConnectError("")

    monkeypatch.setattr(Api, "_request", no_internet)
    with pytest.raises(SystemExit, match="Não consegui ler a agenda"):
        await run_program()
    fake.igut_api_pass = ""
    with pytest.raises(SystemExit, match="copie o arquivo .env"):
        await run_program()
