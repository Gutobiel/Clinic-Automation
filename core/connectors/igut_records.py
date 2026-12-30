"""Lê do iGUT o que já está guardado: pedidos salvos, PDFs e códigos do atendimento.

Nada aqui grava. São as mesmas consultas que o iGUT faz ao abrir o Prontuário da
paciente e a tela "Códigos e Guia", feitas de dentro da página, com o login que já
está aberto. Nenhum atendimento é aberto por causa destas leituras.
"""
from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from core.connectors import igut_tables
from core.connectors.igut_orders import OrderPreparationError, _alnum, _digits
from core.domain.medical_order_catalog import OrderPlan

logger = logging.getLogger(__name__)

# exames_<n>_<AAAAMMDD>_<atendimento>_<prontuário>_<CPF>_<NOME>.pdf
_STORED_FILE = re.compile(r"^(?:exames|relatoriomedico)_\d+_(\d{4})(\d{2})(\d{2})_(\d+)_(\d+)_(\d{11})_", re.I)

_FETCH = """async ({path, method, kind}) => {
    const answer = await fetch(path, {method});
    if (!answer.ok) return {status: answer.status};
    if (kind !== 'bytes') return {status: 200, url: answer.url, body: await answer.text()};
    const bytes = new Uint8Array(await answer.arrayBuffer());
    let raw = '';
    for (let i = 0; i < bytes.length; i += 32768) raw += String.fromCharCode(...bytes.subarray(i, i + 32768));
    return {status: 200, url: answer.url, body: btoa(raw)};
}"""
_ORDER_ROWS = r"""html => {
    const page = new DOMParser().parseFromString(html, 'text/html');
    return [...page.querySelectorAll('a[href]')].map(a => {
        const link = a.getAttribute('href').match(/\/consultas\/arquivopdf\/(\d+)\/(EXAMES|RELATORIOS)$/);
        const row = a.closest('tr');
        const day = link && row && row.cells[1] && row.cells[1].textContent.match(/(\d{1,2})\/(\d{1,2})\/(\d{4})/);
        return day ? [link[2], link[1], +day[3], +day[2], +day[1]] : null;
    }).filter(Boolean);
}"""
# Dias das consultas já feitas, na aba Atendimentos. Os atendimentos abertos pela aba Emergência, só para fazer pedido, não contam.
_CONSULT_DAYS = r"""html => {
    const page = new DOMParser().parseFromString(html, 'text/html');
    const text = cell => (cell ? cell.textContent : '').replace(/\s+/g, ' ').trim().toUpperCase();
    for (const table of page.querySelectorAll('table')) {
        const head = table.rows[0] ? [...table.rows[0].cells].map(text) : [];
        const day = head.indexOf('DATA'), kind = head.indexOf('TIPO');
        if (day < 0 || kind < 0 || !head.includes('MEDICO')) continue;
        return [...table.rows].slice(1).filter(r => text(r.cells[kind]).includes('CONSULT'))
            .map(r => text(r.cells[day]).match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/)).filter(Boolean).map(m => [+m[3], +m[2], +m[1]]);
    }
    return null;
}"""
_CODE_ROWS = """html => {
    const page = new DOMParser().parseFromString(html, 'text/html');
    if (!page.querySelector('#ultimo_seq_pai')) return null;
    const value = name => ((page.querySelector(`[name="${name}"]`) || {}).value || '').trim();
    const codes = [...page.querySelectorAll('input[name]')].map(e => e.name.match(/^exame(\\d+)$/)).filter(Boolean)
        .map(([, n]) => [value(`exame${n}`), value(`exameDesc${n}`)]).filter(([code]) => code);
    const linked = [...page.querySelectorAll('a[data-toggle="tab"][href^="#guia"]')]
        .map(a => (a.getAttribute('onclick') || '').match(/calcularTotaisExames\\((\\d+)\\)/)).filter(Boolean).map(m => m[1]);
    return {codes, linked};
}"""

# Quantidade de cada código de "Códigos e Guia" (exameQtd1, exameQtd2...): axilas bilaterais vão com 2.
_CODE_QTY = """html => {
    const page = new DOMParser().parseFromString(html, 'text/html');
    if (!page.querySelector('#ultimo_seq_pai')) return null;
    const value = name => ((page.querySelector(`[name="${name}"]`) || {}).value || '').trim();
    return [...page.querySelectorAll('input[name]')].map(e => e.name.match(/^exame(\\d+)$/)).filter(Boolean)
        .map(([, n]) => [value(`exame${n}`), value(`exameQtd${n}`)]).filter(([code]) => code);
}"""

_GUIDE_FIELDS = {"numero": "ConsultaGuiaOperadora", "senha": "Consultasenha", "autorizada_em": "Consultadataautorizacao", "validade": "Consultavalidadedasenha"}
_GUIDE = """([html, fields]) => {
    const page = new DOMParser().parseFromString(html, 'text/html');
    if (!page.querySelector('#ultimo_seq_pai')) return null;
    const found = Object.fromEntries(Object.entries(fields).map(([k, name]) => [k, ((page.querySelector(`[name="${name}"]`) || {}).value || '').trim()]));
    // "8- Carteirinha": achada pelo rótulo (ou pelo nome do campo).
    const rotulo = [...page.querySelectorAll('label')].find(l => /carteirinha/i.test(l.textContent) && !/valid/i.test(l.textContent));
    const card = (rotulo && [...page.querySelectorAll('input')].find(i => rotulo.compareDocumentPosition(i) & Node.DOCUMENT_POSITION_FOLLOWING))
        || [...page.querySelectorAll('input')].find(e => /carteir/i.test(e.name || ''));
    found.carteirinha = card ? (card.value || '').trim() : null;
    return found;
}"""


@dataclass(frozen=True)
class SavedOrder:
    """Pedido (EXAMES) ou relatório (RELATORIOS) já salvo no Prontuário."""

    tipo: str
    numero: str
    data: date

    @property
    def key(self) -> str:
        return f"{self.tipo}/{self.numero}"


def igut_tab(pages: list[Any], base_url: str) -> Any | None:
    """A aba do iGUT. Não a "primeira com igut no endereço": a réplica dos testes ou um arquivo dele abertos ao lado enganam."""
    home = base_url.split("?")[0].rstrip("/")
    exact = [p for p in pages if p.url.split("#")[0].split("?")[0].rstrip("/") == home]
    others = [p for p in pages if p.url.startswith(home + "/") and not re.search(r"\.(txt|pdf|png|jpe?g)$", p.url.split("?")[0], re.I)]
    return next(iter(exact + others), None)


_FILES = """html => [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('tr')].map(r => {
    const link = r.querySelector('a[href*="/integracaos/s3/arquivo"]');
    return link && [r.textContent.replace(/\\s+/g, ' ').trim(), link.getAttribute('href')];
}).filter(Boolean)"""


class IgutRecords:
    def __init__(self, page: Any) -> None:
        self.page = page

    async def _get(self, path: str, what: str, *, method: str = "GET", kind: str = "text") -> tuple[str, str]:
        answer = await self.page.evaluate(_FETCH, {"path": path, "method": method, "kind": kind})
        if answer["status"] != 200 or "/usuarios/login" in answer["url"]:
            raise OrderPreparationError(f"O iGUT não mostrou {what}. Confira se o login ainda está aberto.")
        return answer["url"], answer["body"]

    async def _json(self, path: str, what: str) -> dict[str, Any]:
        _, body = await self._get(path, what)
        found = await self.page.evaluate("text => { try { return JSON.parse(text); } catch { return null; } }", body)
        if not isinstance(found, dict):
            raise OrderPreparationError(f"O iGUT não mostrou {what}. Confira se o login ainda está aberto.")
        return found

    async def patient_id(self, plan: OrderPlan) -> str:
        """Número do cadastro, pela mesma busca da aba Emergência: NOME|CPF|número|..."""
        patient = plan.appointment["patient"]
        name = " ".join(str(patient["name"]).split())
        cpf = _digits(patient["cpf"])
        rows: list[list[str]] = []
        # Alguns cadastros o iGUT não acha pelo nome, só pelo CPF com pontos (dois casos de janeiro/2027, um em cada convênio).
        for term in (name, f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}" if len(cpf) == 11 else ""):
            if not term or rows:
                continue
            found = await self._json(f"/pacientes/lista?query={quote(term)}", "a busca de pacientes")
            listed = [str(s.get("value") if isinstance(s, dict) else s).split("|") for s in found.get("suggestions") or []]
            rows = [r for r in listed if len(r) > 2 and _digits(r[1]) == cpf]
        if len(rows) != 1:
            raise OrderPreparationError(
                f"Achei {len(rows)} cadastros no iGUT com o CPF da agenda. Confira qual é o certo." if rows
                else "Não achei no iGUT um cadastro com o nome e o CPF que estão na agenda. Confira o CPF no cadastro da paciente."
            )
        if _alnum(rows[0][0]) != _alnum(name) or not rows[0][2].isdigit():
            raise OrderPreparationError(f"O nome no iGUT ({rows[0][0]}) é diferente do nome na agenda ({name}).")
        return rows[0][2]

    async def orders(self, plan: OrderPlan, since: date, *, made_here: bool = False) -> list[SavedOrder]:
        """Pedidos salvos desde `since`, do mais novo para o mais antigo. Os inativados ficam de fora.

        O exame pode ter sido pedido na aba Exames ou por escrito, na aba Relatorio. Com
        `made_here`, procura só o pedido que o sistema acabou de preencher.
        """
        patient = await self.patient_id(plan)
        _, html = await self._get(f"/pacientes/prontuario/{patient}", "o Prontuário")
        off = (await self._json(f"/consultas/inativacoesdopaciente/{patient}", "os documentos inativados")).get("inativados") or {}
        tabs = {"RELATORIOS"} if plan.relatorio else {"EXAMES"} if made_here else {"EXAMES", "RELATORIOS"}
        if not made_here and (plan.guia in ("triagem", "coleta") or "triagem" in plan.regras):
            # São de cada consulta: o que foi pedido até o dia da consulta anterior já foi usado nela.
            before = await self._consults_before(plan, html)
            since = max([since, *(d + timedelta(days=1) for d in before)]) if before is not None else date.today()
        found = {SavedOrder(kind, number, date(y, m, d)) for kind, number, y, m, d in await self.page.evaluate(_ORDER_ROWS, html)}
        keep = [o for o in found if o.tipo in tabs and o.data >= since and f"{o.tipo}:{o.numero}" not in off]
        return sorted(keep, key=lambda o: (o.data, int(o.numero)), reverse=True)

    async def _consults_before(self, plan: OrderPlan, html: str) -> list[date] | None:
        """Dias das consultas anteriores a este atendimento. None se o Prontuário não mostrar a tabela."""
        days = await self.page.evaluate(_CONSULT_DAYS, html)
        this = date.fromisoformat(str(plan.appointment["date"])[:10])
        return None if days is None else [d for d in (date(*day) for day in days) if d < this]

    async def last_consult(self, plan: OrderPlan) -> date | None:
        """Consulta anterior da paciente. None se esta for a primeira."""
        _, html = await self._get(f"/pacientes/prontuario/{await self.patient_id(plan)}", "o Prontuário")
        before = await self._consults_before(plan, html)
        if before is None:
            raise OrderPreparationError("O iGUT não mostrou as consultas anteriores da paciente.")
        return max(before, default=None)

    async def download(self, order: SavedOrder, plan: OrderPlan, folder: Path) -> Path | None:
        """Baixa o PDF. None quando o iGUT não guardou o arquivo; para se o arquivo for de outra pessoa ou outro dia."""
        url, body = await self._get(f"/consultas/arquivopdf/{order.numero}/{order.tipo}", "o PDF do pedido", kind="bytes")
        data, name = base64.b64decode(body), _STORED_FILE.match(unquote(urlsplit(url).path.rsplit("/", 1)[-1]))
        if not data.startswith(b"%PDF-") or not name:
            return None
        year, month, day, _, _, cpf = name.groups()
        if cpf != _digits(plan.appointment["patient"]["cpf"]):
            raise OrderPreparationError("O PDF guardado no iGUT é de outro CPF. Não usei.")
        if date(int(year), int(month), int(day)) != order.data:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"igut_{order.tipo.lower()}_{order.numero}.pdf"
        path.write_bytes(data)
        return path

    async def card(self, plan: OrderPlan) -> tuple[str, str]:
        """Carteirinha e validade digitadas no agendamento ou, na falta, no cadastro. Vazio se não houver."""
        appointment_id = str(plan.appointment["appointment_id"])
        if not appointment_id.isdigit():
            return "", ""
        found = await self._json(f"/consultas/agendada/{appointment_id}", "o agendamento")
        slot, person = found.get("Consulta") or {}, found.get("Paciente") or {}
        if str(person.get("id") or "") != await self.patient_id(plan):
            raise OrderPreparationError("O agendamento no iGUT é de outra pessoa. Não usei a carteirinha.")
        source = slot if slot.get("numerocarteiraconvenio") else person
        return tuple(str(source.get(k) or "").strip() for k in ("numerocarteiraconvenio", "datavalidade"))

    async def files(self, appointment_id: str) -> list[tuple[str, str]]:
        """Nome e endereço de cada arquivo da paciente ("Arquivos e Imagens"), na ordem do iGUT."""
        _, html = await self._get(f"/consultas/dadosconsulta/{appointment_id}/PRONTUARIOPDF", "os arquivos da paciente")
        return [tuple(f) for f in await self.page.evaluate(_FILES, html)]

    async def file(self, url: str) -> str:
        """O conteúdo de um arquivo da paciente, em base64."""
        if not url.startswith("/integracaos/s3/arquivo"):
            raise OrderPreparationError("Endereço de arquivo estranho no iGUT.")
        return (await self._get(url, "o arquivo da paciente", kind="bytes"))[1]

    async def guide(self, appointment_id: str) -> dict[str, str]:
        """O que já está em "Códigos e Guia" do atendimento: numero, senha, autorizada_em e validade. O que falta vem vazio."""
        _, html = await self._get(f"/consultas/examesnovo/{appointment_id}/CONSULTA", "a guia do atendimento", method="POST")
        found = await self.page.evaluate(_GUIDE, [html, _GUIDE_FIELDS])
        if found is None:
            raise OrderPreparationError("O iGUT não mostrou a guia do atendimento.")
        return found

    async def insurance_codes(self, appointment_id: str) -> set[str]:
        """Os códigos que o convênio do atendimento aceita ("Códigos para Atendimento", a tabela do convênio no iGUT)."""
        _, html = await self._get(f"/convenios/codigosatendimento/{appointment_id}/1/", "os códigos do convênio")
        firsts = await self.page.evaluate(
            """html => [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('tr')]
                .map(r => [...r.cells].map(c => c.textContent.trim()).find(Boolean) || '')""",
            html,
        )
        return {cell for cell in firsts if re.fullmatch(r"\d{8}", cell)}

    async def accepted(self, appointment_id: str, codes: list[str], table: str = "") -> set[str]:
        """Dos `codes`, os que o convênio do atendimento aceita. Primeiro a tabela do convênio (`table`: Config > Tabelas, no iGUT),
        que é a lista certa da clínica; só o que não está nela é procurado nas listas do atendimento: as da clínica ("Códigos para Atendimento" e "-TIPO-")
        ou os da tabela completa do convênio no iGUT (o botão Buscar da janela Códigos). Caso real (29/12/2026): no Saúde Caixa,
        as ecografias só estão na tabela completa, e as terapias só nas listas da clínica."""
        wanted = list(dict.fromkeys(c for c in codes if re.fullmatch(r"\d{8}", str(c))))
        found: set[str] = set()
        if wanted and table:
            try:
                official = await igut_tables.table(self.page, table)
                found = {c for c in wanted if c in official}
            except igut_tables.TableError as exc:
                logger.warning("Tabela %s: %s Vou conferir pelas listas do atendimento.", table, exc)
        if found == set(wanted):
            return found
        quick = await self.insurance_codes(appointment_id)
        found |= {c for c in wanted if c in quick}
        for code in wanted:
            if code in found:
                continue
            _, html = await self._get(
                f"/convenios/calculartabelacompleta/{appointment_id}/1?p={code}&interno=&desc=&local=agendado", "a tabela do convênio"
            )
            if code in re.findall(r'todos_codigo_\d+"\s+value="(\d+)', html):
                found.add(code)
        return found

    async def quantities(self, appointment_id: str) -> dict[str, int]:
        """Quantidade de cada código em "Códigos e Guia" do atendimento. Campo vazio, zero ou estranho fica de fora (vale 1)."""
        if not str(appointment_id).isdigit():
            return {}
        _, html = await self._get(f"/consultas/examesnovo/{appointment_id}/CONSULTA", "os códigos do atendimento", method="POST")
        rows = await self.page.evaluate(_CODE_QTY, html)
        if rows is None:
            raise OrderPreparationError("O iGUT não mostrou os códigos do atendimento.")
        found: dict[str, int] = {}
        for code, qty in rows:
            if _digits(code) and re.fullmatch(r"[1-9]\d?", qty.strip()):
                found[_digits(code)] = int(qty)
        return found

    async def codes(self, appointment_id: str, *, linked: bool = False) -> list[tuple[str, str]]:
        """Código e nome de cada linha de "Códigos e Guia" do atendimento e, com `linked`, das guias vinculadas a ele."""
        if not str(appointment_id).isdigit():
            return []

        async def guide(number: str) -> dict[str, Any]:
            _, html = await self._get(f"/consultas/examesnovo/{number}/CONSULTA", "os códigos do atendimento", method="POST")
            found = await self.page.evaluate(_CODE_ROWS, html)
            if found is None:
                raise OrderPreparationError("O iGUT não mostrou os códigos do atendimento.")
            return found

        main = await guide(str(appointment_id))
        others = [n for n in dict.fromkeys(main["linked"]) if n != str(appointment_id)] if linked else []
        rows = main["codes"] + [row for number in others for row in (await guide(number))["codes"]]
        return [(_digits(code), " ".join(name.split())) for code, name in rows if _digits(code)]
