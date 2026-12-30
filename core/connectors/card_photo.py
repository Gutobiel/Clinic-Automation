"""O número da carteirinha do convênio, lido da foto que está nos arquivos da paciente no iGUT.

A leitura é feita pelo leitor de texto do próprio Windows (scripts/ler_foto_windows.ps1): a foto nunca sai do computador.
Nos arquivos há RG, CNH, OAB, guia e carteirinha de outro convênio ou do titular. Um número só vale quando:
- a foto traz a marca do convênio do atendimento;
- o número está sozinho numa linha, com o tamanho das carteirinhas daquele convênio;
- logo abaixo dele vem o nome DESTA paciente (e não o do titular, que também aparece na do Saúde Caixa);
- pelo menos três das cinco leituras da foto, em tamanhos diferentes, dão os mesmos dígitos, e nenhuma dá outros;
- no Saúde Caixa, os 12 primeiros dígitos são os do "Código beneficiário", impresso na mesma carteirinha.
Duas fotos com números diferentes: quem decide é uma pessoa.

Antes das fotos vêm as guias já autorizadas da paciente (`card_from_guides`): o convênio aceitou o número que está nelas.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import sys
import tempfile
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from core.domain.medical_order_catalog import normalize_text

LEITOR = Path(__file__).resolve().parents[2] / "scripts" / "ler_foto_windows.ps1"
IGUAIS = 3  # leituras da mesma foto, das cinco, que têm de dar o mesmo número
_ROTULO = re.compile(r"^(BENEFICIARI|DEPENDENTE|TITULAR|NOME|USUARI)")
_FIM = re.compile(r"\b(INICIO|VALID|NASC|SEGMENT|CONTRATO|EMISSAO|ADESAO)")


class CardPhotoError(RuntimeError):
    """Não deu para ler as fotos neste computador."""


@dataclass
class CardResult:
    numero: str = ""
    motivo: str = ""  # por que não há número, para uma pessoa
    achados: list[str] = field(default_factory=list)


def _number(line: str) -> str:
    """Os dígitos de uma linha que é só um número ("0123456789 0123-00"). O "O" no lugar do zero é erro comum da leitura."""
    text = normalize_text(line).strip(" .:-•*|")
    if not re.fullmatch(r"[\dO][\dO .\-/]*[\dO]", text) or re.fullmatch(r"\d{2}\s*/\s*\d{2}\s*/\s*\d{4}", text) or sum(c.isdigit() for c in text) < 8:
        return ""
    return re.sub(r"\D", "", text.replace("O", "0"))


def _same_name(text: str, patient: str) -> bool:
    """O mesmo nome, com no máximo uma palavra mal lida. O primeiro nome tem de estar certo: irmãs têm o resto igual."""
    def like(a: str, b: str) -> float:
        return SequenceMatcher(None, a, b).ratio()

    read, want = re.findall(r"[A-Z]{2,}", normalize_text(text)), re.findall(r"[A-Z]{2,}", normalize_text(patient))
    if len(want) < 2 or not read or like("".join(read), "".join(want)) < 0.85 or like(read[0], want[0]) < 0.85:
        return False
    worst = sorted(max(like(w, r) for r in read) for w in want)
    return worst[0] >= 0.6 and worst[1] >= 0.75


def _name_above(lines: list[str], at: int, patient: str) -> bool:
    """Na carteirinha antiga de plástico do Saúde Caixa, o nome vem na linha de cima do número."""
    above = [normalize_text(line).strip() for line in lines[max(0, at - 3):at]]
    return any(_same_name(" ".join(above[-n:]), patient) for n in range(1, len(above) + 1))


def _name_below(lines: list[str], at: int, patient: str) -> bool:
    """O nome da paciente vem logo depois do número (pode ocupar duas linhas), antes das datas e dos outros nomes."""
    below: list[str] = []
    for line in lines[at + 1:at + 5]:
        text = normalize_text(line).strip()
        if _FIM.search(text) and not _same_name(" ".join([*below, text]), patient):  # "Nascimento" também é sobrenome (caso real, 11/01/2027)
            break
        if _ROTULO.match(text) and not below:
            continue
        if _ROTULO.match(text) or re.search(r"\d", text):
            break
        below.append(text)
    return any(_same_name(" ".join(below[:n]), patient) for n in range(1, len(below) + 1))


def _short_name(lines: list[str], number: str, patient: str) -> bool:
    """O nome logo depois do número tem o primeiro nome e só sobrenomes da paciente, mas falta algum: quem confirma é uma pessoa."""
    want = re.findall(r"[A-Z]{2,}", normalize_text(patient))
    for i, line in enumerate(lines[:-1]):
        read = re.findall(r"[A-Z]{2,}", normalize_text(lines[i + 1])) if _number(line) == number else []
        if len(read) >= 2 and read[0] == want[0] and set(read) < set(want):
            return True
    return False


def card_in(lines: list[str], patient: str, rule: dict[str, Any]) -> tuple[set[str], str]:
    """Nesta leitura: os números com o tamanho de carteirinha do convênio e, deles, o que está acima do nome da paciente."""
    whole = normalize_text(" ".join(lines))
    if not all(any(mark in whole for mark in group) for group in rule["marcas"]):
        return set(), ""
    numbers = [(n, i) for i, line in enumerate(lines) if (n := _number(line))]
    cards = [(n, i) for n, i in numbers if len(n) in rule["tamanhos"]]
    prefix = int(rule.get("codigo_igual") or 0)
    if prefix:  # o cartão e o código do beneficiário, impressos na mesma carteirinha, têm de concordar
        codes = {n for n, _ in numbers if len(n) == prefix}
        cards = [(n, i) for n, i in cards if not codes or n[:prefix] in codes]
    above = any(mark in whole for mark in rule.get("nome_acima") or [])
    named = {n for n, i in cards if _name_below(lines, i, patient) or (above and _name_above(lines, i, patient))}
    return {n for n, _ in cards}, next(iter(named)) if len(named) == 1 else ""


def decide(readings: list[dict[str, Any]], patient: str, rule: dict[str, Any]) -> CardResult:
    """Junta as leituras de todas as fotos da paciente."""
    photos: dict[str, list[tuple[int, set[str], str]]] = {}
    for r in readings:
        cards, named = card_in([str(x) for x in r.get("linhas") or []], patient, rule)
        if cards:
            photos.setdefault(r["arquivo"], []).append((int(r["tamanho"]), cards, named))
    sure, doubt = set(), set()
    for reads in photos.values():
        named = {n for _, _, n in reads if n}
        if len(named) == 1 and len({size for size, cards, _ in reads if named & cards}) >= IGUAIS:
            sure |= named
        else:
            doubt |= named or {n for _, cards, _ in reads for n in cards}
    if len(sure) == 1:
        return CardResult(numero=next(iter(sure)), achados=sorted(sure))
    if len(sure) > 1:
        ends = ", ".join(f"final {n[-4:]}" for n in sorted(sure))
        return CardResult(motivo=f"Há fotos de carteirinhas diferentes nos arquivos da paciente ({ends}). Uma pessoa escolhe qual vale.", achados=sorted(sure))
    if len(doubt) == 1 and any(_short_name([str(x) for x in r.get("linhas") or []], next(iter(doubt)), patient) for r in readings):
        return CardResult(motivo=f"Achei a carteirinha (final {next(iter(doubt))[-4:]}), mas o nome impresso nela está mais curto que o do cadastro. "
                                 "Confira se é da paciente e digite o número no cadastro.", achados=sorted(doubt))
    if doubt:
        return CardResult(motivo="Achei a foto da carteirinha, mas não deu para confirmar o número ou o nome. Confira e digite no cadastro.", achados=sorted(doubt))
    return CardResult(motivo="Não achei nos arquivos uma foto legível da carteirinha deste convênio com o nome da paciente.")


async def read_photos(paths: list[Path], marks: str = ".", *, seconds: float = 90) -> list[dict[str, Any]]:
    """O texto das fotos que têm `marks` (regex), em qualquer posição, em cinco tamanhos. As outras fotos nem voltam."""
    if sys.platform != "win32":
        raise CardPhotoError("A leitura da foto usa o leitor do Windows.")
    if not paths:
        return []
    with tempfile.TemporaryDirectory(prefix="carteirinha-") as folder:
        listing = Path(folder) / "fotos.txt"
        listing.write_text("\n".join(str(p.resolve()) for p in paths), encoding="utf-8")
        process = await asyncio.create_subprocess_exec(
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(LEITOR), "-Lista", str(listing), "-Marcas", marks,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(), seconds)
        except TimeoutError as exc:
            process.kill()
            raise CardPhotoError("O leitor de fotos do Windows demorou demais.") from exc
    if process.returncode:
        why = "não tem o leitor de texto instalado (Configurações > Hora e idioma > Idioma)" if b"SEM_LEITOR" in err else "não conseguiu ler as fotos"
        raise CardPhotoError(f"O Windows deste computador {why}.")
    return [json.loads(line) for line in out.decode("utf-8", "replace").splitlines() if line.startswith("{")]


_MAX_FOTOS = 8
_MAX_BYTES = 12_000_000
_FOTO = {b"\xff\xd8\xff": ".jpg", b"\x89PNG": ".png", b"RIFF": ".webp", b"BM": ".bmp", b"%PDF": ".pdf"}
_CARTEIRINHA = re.compile(r"\bCART", re.I)
_NAO_E_CARTEIRINHA = re.compile(r"\bAUT|GUIA|REPORT|PEDIDO|LAUDO|EXAME|RESULT|RELAT|RECEITA|IDENTIDADE|\bRG\b|\bCNH\b|TERMO|CONTRATO", re.I)
_GUIA = re.compile(r"\bAUT|GUIA|report", re.I)  # a recepção também guarda a guia só com um número no nome
_MAX_GUIAS = 10


def _cnpj(n: str) -> bool:
    """CNPJ válido: na guia, o da operadora e o do contratado têm 14 dígitos, como a carteirinha do GDF."""
    def digit(base: str) -> str:
        weights = [*range(len(base) - 7, 1, -1), *range(9, 1, -1)]
        rest = sum(int(d) * w for d, w in zip(base, weights)) % 11
        return "0" if rest < 2 else str(11 - rest)

    return len(n) == 14 and len(set(n)) > 1 and n[12:] == (a := digit(n[:12])) + digit(n[:12] + a)


def card_in_guide(text: str, patient: str, rule: dict[str, Any]) -> str:
    """O número da carteirinha numa guia deste convênio, com o nome desta paciente. Dois candidatos na mesma guia: nenhum."""
    flat = normalize_text(text)
    words = [w for w in re.findall(r"[A-Z]+", normalize_text(patient)) if len(w) > 2]
    if not rule.get("guia") or "NUMERO DA CARTEIRA" not in flat or not re.search(rule["guia"], flat) or len(words) < 2:
        return ""
    present = [w for w in words if re.search(rf"\b{w}\b", flat)]
    if words[0] not in present or len(present) < max(2, len(words) - 1):
        return ""
    flat = re.sub(r"(\d{16})(?=\s?[NS]?\d\d/\d\d/)", r"\1 ", flat)  # no PDF do Saúde Caixa a validade vem colada no número
    found = {re.sub(r"\D", "", x) for x in re.findall(r"(?<![\d.,/\-])\d(?:[\d.\-]{6,20})\d(?![\d/,])", flat)}
    found = {n for n in found if len(n) in rule["tamanhos"] and not _cnpj(n)}
    return found.pop() if len(found) == 1 else ""


async def card_from_guides(records: Any, appointment_id: str, patient: str, rule: dict[str, Any]) -> CardResult:
    """O número da guia autorizada mais nova da paciente, neste convênio, guardada em Arquivos e Imagens."""
    from pypdf import PdfReader

    if not rule.get("guia"):
        return CardResult(motivo="O programa ainda não sabe ler a guia deste convênio.")
    files = [(n, u) for n, u in await records.files(appointment_id) if not _CARTEIRINHA.search(n) and re.search(r"\.pdf\b", f"{n} {u}", re.I)]
    files.sort(key=lambda f: not _GUIA.search(f[0]))  # quem decide se é guia é o texto do PDF
    for _, url in files[:_MAX_GUIAS]:  # da mais nova para a mais velha
        raw = base64.b64decode(await records.file(url))
        try:
            text = " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(raw)).pages[:2])
        except Exception:  # noqa: BLE001 - PDF estragado ou só imagem: a próxima guia
            continue
        if number := card_in_guide(text, patient, rule):
            return CardResult(numero=number, achados=[number])
    return CardResult(motivo="Não há guia anterior deste convênio com o número da carteirinha.")


async def card_from_files(records: Any, appointment_id: str, patient: str, rule: dict[str, Any]) -> CardResult:
    """Procura a carteirinha nas fotos dos arquivos da paciente: primeiro as que têm "carteirinha" no nome, depois as mais novas."""
    files = await records.files(appointment_id)
    files.sort(key=lambda f: not _CARTEIRINHA.search(f[0]))  # a ordem do iGUT, da mais nova para a mais velha, se mantém
    with tempfile.TemporaryDirectory(prefix="carteirinha-") as folder:
        paths: list[Path] = []
        for name, url in files[: 3 * _MAX_FOTOS]:
            if len(paths) == _MAX_FOTOS:
                break
            if re.search(r"\.pdf\b", f"{name} {url}", re.I) and not _CARTEIRINHA.search(name) and _NAO_E_CARTEIRINHA.search(name):
                continue  # guias, pedidos e laudos. PDF sem nome nenhum pode ser a carteirinha (caso real, 14/01/2027)
            raw = base64.b64decode(await records.file(url))
            ext = next((e for magic, e in _FOTO.items() if raw.startswith(magic)), "")
            if ext and len(raw) <= _MAX_BYTES:
                paths.append(Path(folder) / f"foto{len(paths)}{ext}")
                paths[-1].write_bytes(raw)
        readings = await read_photos(paths, "|".join(rule["marcas"][0]))
    return decide(readings, patient, rule)

