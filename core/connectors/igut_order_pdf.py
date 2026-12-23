"""Recebe o PDF do pedido assinado e confere antes de ele ir para o Drive.

A tela que abre o pedido salvo não aparece no vídeo. Por isso nada é clicado aqui:
a pessoa abre e baixa o PDF no iGUT, e o sistema guarda o arquivo e confere.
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

from core.connectors.igut_orders import same_doctor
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


def check_order_pdf(path: Path, plan: OrderPlan, signed_on: date) -> PdfCheck:
    """Confere se o PDF é o pedido desta paciente, assinado pelo médico certo no dia certo."""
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
        exams = [e for item in plan.exames for e in item.marcar or [item.lista_tem]]
        missing = [e for e in exams if _flat(e) not in flat]
        if missing:
            result.duvidas.append(f"Não achei no PDF: {', '.join(missing)}.")
        enough = any if plan.relatorio and plan.relatorio.cids_modo == "qualquer" else all
        if not enough(_flat(c) in flat for c in plan.cids):
            result.duvidas.append(f"Não achei no PDF o CID {', '.join(plan.cids)}.")

    if b"/ByteRange" not in data:
        result.duvidas.append("O PDF não tem assinatura digital. Confira se aparece a assinatura do médico.")
        return result
    result.assinado_por = list(signers)
    if not any(same_doctor(s, plan.medico) or same_doctor(plan.medico, s) for s in result.assinado_por):
        who = ", ".join(result.assinado_por) or "alguém que não consegui identificar"
        result.duvidas.append(f"O PDF foi assinado por {who}, e o pedido é de {plan.medico}.")
    return result
