"""De qual atendimento é cada guia da paciente: lê "Códigos e Guia" de todos os atendimentos dela e "Arquivos e Imagens".

Só lê. O número de cada atendimento vem do registro de alterações do iGUT (/logs), que não cria nem muda nada. Nos arquivos, a
equipe escreve o tipo, o médico e o dia ("AUT CONSULTA/TRIAGEM - DRA FULANA (05/01)"); o número está no PDF.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

from core.connectors.igut_orders import OrderPreparationError
from core.connectors.igut_records import IgutRecords
from core.domain.guide_decision import ABERTO, DESMARCADO, FALTOU, FUTURO, NAO_ACONTECEU, NOVA, PESSOA, REALIZADO, USAR, Atendimento, Decisao, Guia, Situacao, decidir
from core.domain.medical_order_policy import normalize_text

logger = logging.getLogger(__name__)

_GESTACAO = re.compile(r"\bOBST|PRE[\s-]*NATAL|MORFO|GESTA|CARDIOTOCO|TRIMESTRE|\b[123][Oº°]? ?TRI\b|\bPARTO\b")
# O tipo da guia no nome do arquivo, por tipo do pedido.
_TIPOS = {
    "consulta": r"CONSULT|RETORNO", "triagem": r"TRIAG|OXIMET", "coleta": r"COLET|PREVENTIV|CITOLOG", "fisio": r"FISIO", "fono": r"FONO",
    "psico": r"PSICO", "nutri": r"NUTRI|CONSULT", "exame": r"EXAME|\bECO|\bUS[G ]|ULTRA|TRANSV|MORFO|COMBO|DOPPLER|MAMA|HOLTER|MAPA|CARDIO|COLPO|DIU|IMPLANT|PROCED",
}
_LOG_ROWS = r"""html => [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('tr')]
    .filter(r => r.textContent.includes('ALTERACAO_GUIA'))
    .map(r => (r.innerHTML.match(/verLogDetalhado\(['"]?([^'")]+)/) || [])[1]).filter(Boolean)"""
_DIFF = r"""html => { const found = {};
    for (const r of new DOMParser().parseFromString(html, 'text/html').querySelectorAll('tr')) {
        const c = [...r.cells].map(x => x.textContent.replace(/\s+/g, ' ').trim());
        if (c.length >= 2 && c[0]) found[c[0]] = c[c.length - 1];
    } return found; }"""


@dataclass(frozen=True)
class ArquivoDeGuia:
    nome: str
    guardado_em: date
    dia: date | None  # o dia do atendimento escrito no nome
    numeros: frozenset[str] = frozenset()


def _dia_no_nome(nome: str, guardado: date) -> date | None:
    """"(05/01)" num arquivo guardado em 28/12/2026 é 05/01/2027: o dia mais perto, a partir de um mês antes de guardar."""
    found = re.findall(r"(?<!\d)(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?!\d)", nome)
    if not found:
        return None
    d, m, y = found[-1]
    try:
        if y:
            return date(int(y) + (2000 if len(y) == 2 else 0), int(m), int(d))
        options = [date(guardado.year + n, int(m), int(d)) for n in (-1, 0, 1)]
    except ValueError:
        return None
    near = [o for o in options if o >= guardado - timedelta(days=31)]
    return min(near, default=None)


def tipo_do_arquivo(nome: str, tipo: str) -> bool:
    return bool(re.search(_TIPOS.get(tipo, _TIPOS["exame"]), normalize_text(nome)))


def _doctor_ok(nome: str, medico: str) -> bool:
    """O nome do arquivo não cita médico, ou cita este."""
    text = normalize_text(nome)
    said = re.search(r"\bDRA?\b\.?\s*([A-Z]{3,})", text)
    return not said or not medico or said[1] in normalize_text(medico).split()


def atendimento(a: dict[str, Any], hoje: date) -> Atendimento:
    """O agendamento do iGUT na forma da regra de decisão."""
    dia = date.fromisoformat(str(a["date"])[:10])
    status = normalize_text(a.get("status"))
    done = status in ("FINALIZADO", "2") or (status in ("FILA DE ESPERA", "EM ANDAMENTO") and dia <= hoje)  # a paciente veio
    said = normalize_text(a.get("confirmed_status"))
    off = FALTOU if "FALTOU" in said else DESMARCADO if re.search(r"DESMARCAD|CANCELAD", said) else ""
    kind = normalize_text(f"{a.get('appointment_type') or ''} {a.get('anotacao') or ''} {' '.join(map(str, a.get('tipos_secundarios') or []))}")
    return Atendimento(
        str(a.get("appointment_id") or ""), dia, str(a.get("time") or "")[:5],
        REALIZADO if done else off or (FUTURO if dia >= hoje else ABERTO),
        str((a.get("professional") or {}).get("name") or ""), "CONSULTA" in kind, bool(_GESTACAO.search(kind)) and "GINECOLOGIA E OBST" not in kind,
        "ACOMPANHAMENTO OBST" in kind, kind,
    )


async def guias_nos_arquivos(records: IgutRecords, atendimento_id: str, tipo: str, desde: date, hoje: date) -> AsyncIterator[tuple[str, date, date | None, str]]:
    """As guias deste tipo guardadas em Arquivos e Imagens, da mais nova para a mais antiga: nome, dia guardado, dia no nome e texto do PDF."""
    found = []
    for nome, url in await records.files(atendimento_id):
        saved = re.match(r"\s*(\d{2})/(\d{2})/(\d{4})", nome)
        if saved and re.search(r"\bAUT|\bGUIA", normalize_text(nome)) and tipo_do_arquivo(nome, tipo) and re.search(r"\.pdf\b", url, re.I):
            found.append((date(int(saved[3]), int(saved[2]), int(saved[1])), " ".join(nome[saved.end():].split()), url))
    for saved_on, nome, url in sorted((f for f in found if desde <= f[0] <= hoje), key=lambda f: f[0], reverse=True)[:8]:
        try:
            text = _pdf_text(base64.b64decode(await records.file(url)))
        except OrderPreparationError:
            raise
        except Exception as exc:  # noqa: BLE001 - PDF estragado ou só imagem: a próxima
            logger.info("Arquivo de guia sem texto: %s", type(exc).__name__)
            continue
        yield nome, saved_on, _dia_no_nome(nome, saved_on), text


class IgutGuideCheck:
    """Decide o que fazer com as guias que o portal mostrou para esta paciente, olhando antes a que atendimento cada uma pertence."""

    def __init__(self, records: IgutRecords, api: Any, appt: dict[str, Any], *, consulta: bool, codigos: set[str],
                 locais: list[tuple[str, str]] | None = None, autorizado: bool | str = False, hoje: date | None = None) -> None:
        self.records, self.api, self.appt = records, api, appt
        self.hoje = hoje or date.today()
        self.codigos = frozenset(codigos)
        self.este = replace(atendimento(appt, self.hoje), consulta=consulta)
        self.locais = locais or []  # (número, atendimento) das guias que o próprio sistema pediu e guardou
        self.autorizado = autorizado  # há sinal de que a equipe já tem a guia (a agenda diz "Autorizado", ou um arquivo), mas sem número
        self.mesmo_procedimento: frozenset[str] = frozenset()  # DIU: qualquer um destes códigos é a mesma guia
        self.pedir_outra = False  # uma pessoa confirmou que a guia velha deste atendimento não serve
        self._outros: list[Atendimento] | None = None
        self._numeros: dict[str, str] = {}
        self._arquivos: list[ArquivoDeGuia] | None = None
        self.decisao: Decisao | None = None
        self.pdf_no_igut = False  # o PDF da guia escolhida já está em Arquivos e Imagens: não sobe de novo

    async def outros(self) -> list[Atendimento]:
        """Os outros atendimentos da paciente: feitos, marcados e os que não aconteceram (a guia deles pode estar livre)."""
        if self._outros is None:
            patient = str((self.appt.get("patient") or {}).get("id") or "")
            if not patient:
                raise OrderPreparationError("Não sei o cadastro da paciente no iGUT: sem ver os atendimentos dela, não peço guia.")
            rows = [a for part in await asyncio.gather(*(self.api.list_appointments_by_patient(patient_id=patient, status=s, include_cancelled=True) for s in (2, 3))) for a in part]
            self._outros = [x for x in {str(a["appointment_id"]): atendimento(a, self.hoje) for a in rows if a.get("date")}.values() if x.id != self.este.id]
        return self._outros

    async def numero(self, atendimento_id: str) -> str:
        """O número da guia em "Códigos e Guia" do atendimento, como está agora. Se a tela não vier, pelo registro de alterações.

        O registro pode estar atrasado. Caso real (04/01/2027): ele dizia 13000001, e a guia do atendimento já era a 13000002.
        """
        if atendimento_id not in self._numeros:
            try:
                shown = re.sub(r"\D", "", (await self.records.guide(atendimento_id))["numero"])
                self._numeros[atendimento_id] = shown if shown.strip("0") else ""
                return self._numeros[atendimento_id]
            except OrderPreparationError as exc:
                logger.info("Códigos e Guia não abriu; vale o registro: %s", exc)
            _, html = await self.records._get(f"/logs/logdetalhado/CONSULTA_AGENDADA/{atendimento_id}/undefined/undefined", "o registro do atendimento")
            found = ""
            for log in await self.records.page.evaluate(_LOG_ROWS, html):  # do mais novo para o mais antigo
                _, diff = await self.records._get(f"/logs/diff/{log}", "o registro do atendimento")
                fields = await self.records.page.evaluate(_DIFF, diff)
                if "ConsultaGuiaOperadora" in fields:
                    found = re.sub(r"\D", "", fields["ConsultaGuiaOperadora"])
                    found = found if found.strip("0") else ""  # "000000" não é guia (caso real, laboratório de 17/12/2026)
                    break
            self._numeros[atendimento_id] = found
        return self._numeros[atendimento_id]

    async def arquivos(self, desde: date) -> list[ArquivoDeGuia]:
        """Os arquivos de guia ("AUT ...") guardados desde `desde`, com os números que estão no texto do PDF."""
        if self._arquivos is None:
            found = []
            for nome, url in await self.records.files(self.este.id):
                saved = re.match(r"\s*(\d{2})/(\d{2})/(\d{4})", nome)
                if not saved or not re.search(r"\bAUT|\bGUIA", normalize_text(nome)):
                    continue
                found.append((date(int(saved[3]), int(saved[2]), int(saved[1])), nome[saved.end():], url))
            found.sort(key=lambda f: f[0], reverse=True)
            self._arquivos = []
            for saved_on, nome, url in [f for f in found if f[0] >= self.hoje - timedelta(days=120)][:16]:
                numbers = set(re.findall(r"(?<!\d)\d{8}(?!\d)", nome))
                if re.search(r"\.pdf\b", url, re.I):
                    try:
                        numbers |= set(re.findall(r"(?<!\d)\d{8,9}(?!\d)", _pdf_text(base64.b64decode(await self.records.file(url)))))
                    except Exception as exc:  # noqa: BLE001 - PDF escaneado ou estragado: vale o nome
                        logger.info("Arquivo de guia sem texto: %s", type(exc).__name__)
                self._arquivos.append(ArquivoDeGuia(" ".join(nome.split()), saved_on, _dia_no_nome(nome, saved_on), frozenset(n.lstrip("0") for n in numbers)))
        return [a for a in self._arquivos if a.guardado_em >= desde]

    async def deste_atendimento(self, tipo: str) -> ArquivoDeGuia | None:
        """A guia que a equipe já guardou para este atendimento: mesmo dia no nome, mesmo tipo e, se o nome diz, mesmo médico.

        Dois exames no mesmo dia (ecografia e cardiotocografia, 05/01/2027): o arquivo com o número que já está em Códigos e Guia
        do outro exame é daquele, não deste.
        """
        for a in await self.arquivos(self.hoje - timedelta(days=120)):
            if a.dia != self.este.dia or not tipo_do_arquivo(a.nome, tipo) or not _doctor_ok(a.nome, self.este.medico):
                continue
            if a.numeros and await self._numero_de_outro_no_dia(a.numeros):
                continue
            return a
        return None

    async def _numero_de_outro_no_dia(self, numeros: frozenset[str]) -> bool:
        """Algum destes números está em Códigos e Guia de outro atendimento do mesmo dia, e não no deste?"""
        try:
            same_day = [o for o in await self.outros() if o.dia == self.este.dia]
        except OrderPreparationError:
            return False  # sem ver os outros atendimentos, o arquivo continua valendo como sinal
        if not same_day or (await self.numero(self.este.id)).lstrip("0") in numeros:
            return False
        for o in same_day:
            if (await self.numero(o.id)).lstrip("0") in numeros:
                return True
        return False

    async def donos(self, numero: str, desde: date) -> list[Atendimento]:
        """Os atendimentos ligados a este número, em Códigos e Guia, nos arquivos ou nas guias do próprio sistema."""
        number = re.sub(r"\D", "", numero).lstrip("0")
        if not number:
            return []
        every = [self.este, *await self.outros()]
        near = [a for a in every if a.dia >= desde]
        for start in range(0, len(near), 4):  # poucas leituras por vez, para não pesar no iGUT
            await asyncio.gather(*(self.numero(a.id) for a in near[start:start + 4]))
        found = {a.id: a for a in near if self._numeros.get(a.id, "").lstrip("0") == number}
        for n, owner in self.locais:
            if n.lstrip("0") == number:
                found |= {a.id: a for a in every if a.id == owner}
        written = {a.dia for a in found.values()}  # o número em Códigos e Guia diz de quem é; o arquivo não acrescenta outro do mesmo dia
        for f in await self.arquivos(desde - timedelta(days=2)):
            if number in f.numeros and f.dia and f.dia not in written:
                same_day = [a for a in every if a.dia == f.dia and _doctor_ok(f.nome, a.medico)]
                same_day = [a for a in same_day if a.situacao not in NAO_ACONTECEU] or same_day
                same_kind = [a for a in same_day if a.consulta == self.este.consulta] or same_day
                found |= {a.id: a for a in same_kind}
        return list(found.values())

    async def de_outro(self, numeros: list[str], desde: date) -> bool:
        """Esta guia já é de outro atendimento, feito ou marcado: não precisa nem ser aberta no portal."""
        owners: dict[str, Atendimento] = {}
        for number in dict.fromkeys(filter(None, numeros)):
            owners |= {a.id: a for a in await self.donos(number, desde)}
        return bool(owners) and self.este.id not in owners and any(
            a.situacao == FUTURO or (a.situacao == REALIZADO and a.dia >= desde) for a in owners.values())

    def _numero_copiado(self, todos: list[Atendimento]) -> set[str]:
        """Triagem, coleta ou exame com o número da guia da consulta do mesmo dia: a equipe repete o número nos três horários, e a guia
        própria de cada um fica sem dono. Caso real: 17/12/2026, a triagem de 15/12 parecia livre."""
        da_consulta = {(a.dia, self._numeros.get(a.id, "").lstrip("0")) for a in todos if a.consulta or "RETORNO" in a.tipo}
        return {a.id for a in todos if not a.consulta and "RETORNO" not in a.tipo and self._numeros.get(a.id)
                and (a.dia, self._numeros[a.id].lstrip("0")) in da_consulta}

    async def decidir(self, guias: list[Guia]) -> Decisao:
        """A decisão para este atendimento. Se o iGUT não abrir, o erro sobe: sem ver os três lugares, nada é pedido."""
        s = Situacao(self.este, await self.outros() if guias else [], mesmo_procedimento=self.mesmo_procedimento)
        for g in guias:
            s.ligados[g.numero.lstrip("0")] = await self.donos(g.numero, g.pedida_em)
        if guias and self.este.id not in self._numeros:
            await self.numero(self.este.id)
        copiado = self._numero_copiado([self.este, *s.outros])
        s.com_numero = {aid for aid, number in self._numeros.items() if number and aid not in copiado}
        s.ligados = {n: [a for a in donos if a.id == self.este.id or a.id not in copiado] for n, donos in s.ligados.items()}
        self.decisao = decidir(guias, s, self.codigos, self.hoje)
        if self.autorizado and self.decisao.fazer == NOVA:
            # A equipe já tem a guia e não lançou o número: pedir de novo é o que duplicou as guias em 27/12/2026.
            sign = self.autorizado if isinstance(self.autorizado, str) else "A agenda está como Autorizado, sem o número em Códigos e Guia"
            self.decisao = Decisao(PESSOA, f"{sign}, e não achei essa guia no portal do convênio. {self.decisao.motivo} "
                                   "Confira se a guia existe e lance o número; o programa não pede outra.")
        elif self.pedir_outra and self.decisao.fazer in (PESSOA, USAR) and (old := self.decisao.guia) and (
                self.este.id in {a.id for a in s.donos(old.numero)} or (old.validade and old.validade < self.este.dia)):
            self.decisao = Decisao(NOVA, f"A guia {old} é velha, e uma pessoa confirmou que é preciso outra.", old)
        number = self.decisao.numero.lstrip("0")
        self.pdf_no_igut = self.decisao.fazer == USAR and any(number in f.numeros for f in self._arquivos or [])
        return self.decisao


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    return " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages[:3])
