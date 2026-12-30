"""Recebe o PDF do pedido assinado e confere antes de ele ir para o Drive.

O PDF vem do Prontuário (core/connectors/igut_records.py). Se o sistema não o achar
lá, a pessoa baixa no iGUT e o sistema guarda o arquivo e confere do mesmo jeito.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID
from pypdf import PdfReader

from core.connectors.igut_orders import find_sessions, same_doctor
from core.domain.medical_order_catalog import OrderPlan
from core.domain.medical_order_policy import normalize_text

# O leitor de PDF avisa em inglês na tela; quem explica o problema à pessoa é o programa.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)
_MONTHS = "JANEIRO FEVEREIRO MARCO ABRIL MAIO JUNHO JULHO AGOSTO SETEMBRO OUTUBRO NOVEMBRO DEZEMBRO".split()


@dataclass
class PdfCheck:
    recusado: str = ""  # não pode ir para o Drive
    duvidas: list[str] = field(default_factory=list)  # a pessoa olha o PDF e responde
    assinado_por: list[str] = field(default_factory=list)
    assinado: bool = False
    parecido: bool = False  # traz pelo menos um exame do pedido ou, no relatório, um CID dele
    sessoes: str = ""
    cids: list[str] = field(default_factory=list)  # os CIDs do pedido que estão escritos no PDF, na ordem do catálogo
    codigos: list[str] = field(default_factory=list)  # pedido escrito pelo médico: os códigos da guia, que saem do próprio PDF


def written_by_doctor(text: str, own: dict[str, Any], note: str = "") -> tuple[list[str], list[str], str]:
    """Do pedido que o próprio médico escreveu (DIU, polipectomia): os códigos da guia, os CIDs e o que falta. Nada é completado por fora.

    `note`: a anotação da agenda, que também diz qual é o dispositivo ("Inserção de DIU Mirena").
    """
    plain = " ".join(normalize_text(text).split())
    numbers = {re.sub(r"\D", "", n) for n in re.findall(r"\d[\d.\-]{6,}\d", plain)}
    codes = [c for c in own["procurar"] if c in numbers][:1]
    if not codes:
        return [], [], f"não traz o código {' ou '.join(own['procurar'])}"
    # "CID Z30 / N80", "CID10: N84.0": os que vêm logo depois da palavra CID, na ordem em que o médico escreveu.
    found = re.search(r"\bCID(?:\s*-?\s*10)?\b[^A-Z0-9]{0,6}((?:[A-Z]\d{2}(?:\.?\d)?(?![A-Z0-9])[\s,;/|()E-]*)+)", plain)
    cids = [f"{c[:3]}.{c[3:].strip('.')}".rstrip(".") for c in re.findall(r"[A-Z]\d{2}(?:\.?\d)?", found[1])] if found else []
    if not cids:
        return codes, [], "não traz o CID"
    if own.get("sem_exemplo"):
        return codes, cids, "é de um convênio em que a equipe ainda não fez guia de DIU: não sei se o dispositivo vai junto"
    if devices := own.get("dispositivos"):
        which = [c for name, c in devices.items() if name in plain] or [c for name, c in devices.items() if name in normalize_text(note)]
        if len(which) != 1:
            return codes, cids, f"não diz qual é o dispositivo ({' ou '.join(n.title() for n in devices)})"
        codes = [*codes, *which]
    return codes, cids, ""


async def keep_downloads(browser: Any, folder: Path) -> None:
    """Faz o Chrome guardar em `folder` o que a pessoa baixar.

    Com o sistema ligado ao Chrome, os arquivos não chegam à pasta Downloads: vão
    para uma pasta temporária, com nome trocado, e somem no fim.
    """
    folder.mkdir(parents=True, exist_ok=True)
    session = await browser.new_browser_cdp_session()
    await session.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(folder)})


def is_pdf(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as file:
        return file.read(5) == b"%PDF-"


def newest_pdf(folder: Path) -> Path | None:
    """PDF mais novo da pasta, pelo conteúdo: o iGUT pode baixar com um nome sem '.pdf'."""
    found = [f for f in folder.glob("*") if f.suffix != ".crdownload" and is_pdf(f)]
    return max(found, key=lambda f: f.stat().st_mtime, default=None)


# Terapias pedidas pela aba Relatório. Um pedido da mesma terapia que já está no Prontuário, mesmo com outro CID
# ou de outro médico, conta como parecido: vai para uma pessoa em vez de virar um segundo pedido.
# Caso real (28/12/2026): pedido de nutrição de 22/12, de outra médica, com CID Z01.4 e bioimpedância.
_THERAPY_ROOTS = {"NUTRI": "NUTRI", "FONO": "FONO", "FISIO": "FISIOTERAP", "PSICO": "PSICOLOG"}
_ASKS_FOR = re.compile(r"SOLICIT|PEDIDO|ENCAMINH|INDICAC")


def _same_therapy(model: str, body: str) -> bool:
    roots = [root for key, root in _THERAPY_ROOTS.items() if key in _flat(model)]
    return bool(roots) and any(root in body for root in roots) and bool(_ASKS_FOR.search(body))


def _words(value: str) -> str:
    return " ".join(re.findall(r"[A-Z0-9]+", normalize_text(value)))


def _flat(value: str) -> str:
    return _words(value).replace(" ", "")


def _signers(data: bytes) -> dict[str, str]:
    """Nome e CPF nos certificados da assinatura (o ICP-Brasil escreve 'NOME:CPF')."""
    found: dict[str, str] = {}
    for blob in re.findall(rb"/Contents\s*<([0-9A-Fa-f\s]+)>", data):
        der = bytes.fromhex(blob.decode("ascii"))
        size = der[1] if len(der) > 2 else 0
        if size > 0x80:  # tira os zeros que completam o espaço reservado no PDF
            count = size & 0x7F
            der = der[: 2 + count + int.from_bytes(der[2 : 2 + count])]
        try:
            certs = pkcs7.load_der_pkcs7_certificates(der)
        except ValueError:
            continue
        issuers = {c.issuer for c in certs if c.issuer != c.subject}
        for cert in certs:
            if cert.subject not in issuers:  # os outros são as autoridades certificadoras
                for attribute in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
                    name, _, cpf = str(attribute.value).partition(":")
                    found[name.strip()] = cpf.strip()
    return found


def _exam_lines(text: str) -> set[str]:
    """Cada linha, sem número de item, quantidade nem CID, para 'transvaginal' não valer por 'transvaginal com doppler'."""
    lines = (re.sub(r"^\s*SOLICITO\b:?|\bCID\b.*$", "", line, flags=re.I) for line in text.splitlines())
    return {_flat(re.sub(r"^[\s\d.)–-]+|[\s\d()x–-]+$", "", line)) for line in lines}


def order_of_other_patient(path: Path, name: str, cpf: str) -> str:
    """Na hora de anexar ao convênio: o motivo para não enviar, ou "" se o PDF é desta paciente.

    O pedido pode ter caído na pasta errada (WhatsApp, CRM). PDF que é só imagem não dá para ler e segue.
    """
    try:
        text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    except Exception:  # o leitor levanta erros de vários tipos em arquivo incompleto
        return "O PDF do pedido não abriu."
    words, flat, cpf = _words(text), _flat(text), re.sub(r"\D", "", cpf or "")
    if not flat:
        return ""
    name = _words(name or "")
    own = (name and (f" {name} " in f" {words} " or name.replace(" ", "") in flat)) or (cpf and cpf in flat)
    if not own:
        return f"O pedido no Drive não traz o nome nem o CPF de {name.title() or 'paciente'}: pode ser de outra pessoa."
    others = {re.sub(r"\D", "", c) for c in re.findall(r"\d{3}\.\d{3}\.\d{3}-\d{2}", text)} - set(_signers(path.read_bytes()).values())
    if cpf and others and cpf not in others:
        return "O pedido no Drive traz o CPF de outra pessoa."
    return ""


def check_order_pdf(
    path: Path, plan: OrderPlan, signed_on: date, *, other_doctor: str = "", clinic_doctors: list[str] | None = None
) -> PdfCheck:
    """Confere se o PDF é o pedido desta paciente, assinado pelo médico certo no dia certo.

    `other_doctor`: num pedido que já existia, também vale a assinatura do médico do atendimento.
    `clinic_doctors`: num pedido que já existia, vale a assinatura de qualquer médico da clínica (quem pediu o exame).
    """
    result = PdfCheck()
    data = path.read_bytes()
    try:
        text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    except Exception:  # o leitor levanta erros de vários tipos em arquivo incompleto
        result.recusado = "O PDF não abriu. Baixe de novo."
        return result

    patient = plan.appointment.get("patient") or {}
    name = _words(str(patient.get("name") or ""))
    cpf = re.sub(r"\D", "", str(patient.get("cpf") or ""))
    words, flat = _words(text), _flat(text)
    if not flat:
        result.duvidas.append("O PDF é uma imagem e não deu para ler. Confira paciente, exame, CID e data.")
    elif f" {name} " not in f" {words} ":
        if name.replace(" ", "") not in flat and cpf not in flat:
            result.recusado = f"Este PDF não traz o nome nem o CPF de {patient.get('name')}."
            return result
        result.duvidas.append("O nome da paciente não aparece igual ao da agenda.")

    # "Maria Silva" também está em "Maria Silva Santos": outro CPF na folha denuncia a troca.
    signers = _signers(data)
    others = {re.sub(r"\D", "", c) for c in re.findall(r"\d{3}\.\d{3}\.\d{3}-\d{2}", text)} - set(signers.values())
    if others and cpf not in others:
        result.duvidas.append("O PDF traz um CPF que não é o da paciente. Confira se é o pedido dela.")

    if flat:
        month = rf"(?:0?{signed_on.month}|DE {_MONTHS[signed_on.month - 1]} DE)"
        if not re.search(rf"\b0?{signed_on.day} {month} (?:20)?{signed_on:%y}\b", words):
            result.duvidas.append(f"Não achei no PDF a data da assinatura ({signed_on:%d/%m/%Y}).")
        if own := plan.appointment.get("pedido_do_medico"):
            result.codigos, result.cids, wrong = written_by_doctor(text, own, str(plan.appointment.get("anotacao") or ""))
            result.parecido = bool(result.codigos)
            if wrong:
                result.duvidas.append(f"O pedido que o médico escreveu {wrong}.")
        exams = [e for item in plan.exames for e in item.no_pdf or item.marcar or [item.lista_tem]]
        lines = _exam_lines(text)
        # O nome comprido pode quebrar em duas linhas: aí o texto está lá, mas uma pessoa confirma.
        missing = [e for e in exams if _flat(e) not in lines]
        if missing and not own:
            result.duvidas.append(f"Não achei no PDF: {', '.join(missing)}.")
        # A chave da assinatura tem letras e números que podem parecer um CID.
        body = flat.split("ASSINADODIGITALMENTE")[0]
        cids = [_flat(c) in body for c in plan.cids]
        result.cids = result.cids if own else [c for c, ok in zip(plan.cids, cids) if ok]
        if not own and not (any(cids) if plan.relatorio and plan.relatorio.cids_modo == "qualquer" else all(cids)):
            result.duvidas.append(f"Não achei no PDF o CID {', '.join(plan.cids)}.")
        if plan.relatorio:
            if missing := plan.relatorio.sem_procedimento(text.split("PACIENTE", 1)[-1]):
                result.duvidas.append(missing[0].upper() + missing[1:] + ".")
            result.parecido = result.parecido if own else any(cids) or _same_therapy(f"{plan.relatorio.modelo} {plan.relatorio.filtro}", body)
        else:
            result.parecido = any(_flat(e) in flat for e in exams)
        result.sessoes = find_sessions(" ".join(text.split())) if plan.relatorio else ""

    if b"/ByteRange" not in data:
        result.duvidas.append("O PDF não tem assinatura digital. Confira se aparece a assinatura do médico.")
        return result
    result.assinado, result.assinado_por = True, list(signers)
    right = [d for d in (plan.medico, other_doctor, *(clinic_doctors or [])) if d]
    if not any(same_doctor(s, d) or same_doctor(d, s) for s in result.assinado_por for d in right):
        who = ", ".join(result.assinado_por) or "alguém que não consegui identificar"
        result.duvidas.append(f"O PDF foi assinado por {who}, e o pedido é de {plan.medico}.")
    return result
