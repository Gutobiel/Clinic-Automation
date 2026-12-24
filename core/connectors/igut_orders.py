"""Preenche o pedido médico na tela do iGUT e para antes de salvar.

"Salvar Exames" e "Salvar Relatorio Medico" assinam o pedido com o certificado
do médico logado. Por isso este módulo NÃO clica em salvar nem em finalizar:
quem confere e assina é o médico, na mesma janela. Todo clique passa por
`_click`, que recusa esses botões.

Os elementos são achados pelo texto visto no vídeo de 23/12/2026. Se algo não
aparecer ou não bater, levanta `OrderPreparationError` em vez de chutar.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from playwright.async_api import Error as PlaywrightError

from core.domain.medical_order_catalog import ExamItem, OrderPlan
from core.domain.medical_order_policy import normalize_text

SELECT_ALL = "Selecionar/Desmarcar Todos"
# Nenhum destes botões pode ser clicado pelo sistema, mesmo por engano.
_FORBIDDEN = re.compile(
    r"\b(SALVAR|FINALIZAR|ASSINAR|INICIAR NOVO|NOVO ATENDIMENTO|ENVIAR ARQUIVOS|ATESTADO|LIBERACAO|EXCLUIR|CANCELAR)\b"
)
_CID = r"[A-Z]\s?\d{2}(?:\.?\d)?(?!\d)"
# "P925 , N 640", "N80.0 / R10.2" ou "N80.0 R10.2"; "A 10" solto depois do CID é texto comum, não código.
_CID_LIST = rf"{_CID}(?:\s*(?:[,;/]|\bE\b)\s*{_CID}|\s+[A-Z]\d{{2}}(?:\.?\d)?(?!\d))*"
_HEADER = re.compile(
    r"Prontu[aá]rio:\s*(\d+)\s*Atendimento:\s*(\d+)\s*Data:\s*(\d{1,2})/(\d{1,2})/(\d{4})", re.I
)

# Funções usadas em todas as buscas na tela.
_JS = r"""
const norm = s => (s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toUpperCase().replace(/[^A-Z0-9]/g, '');
const text = e => (e.textContent || '').replace(/\s+/g, ' ').trim();
const seen = e => [...e.getClientRects()].some(r => r.width > 0 && r.height > 0) && getComputedStyle(e).visibility !== 'hidden';
const deepest = list => list.filter(e => !list.some(o => o !== e && e.contains(o)));
const labelOf = c => {
  for (const l of c.labels || []) if (text(l)) return text(l);
  for (let n = c.parentElement; n && n !== document.body; n = n.parentElement) {
    if (n.querySelectorAll('input[type=checkbox]').length > 1) break;
    if (text(n)) return text(n);
  }
  return c.nextElementSibling ? text(c.nextElementSibling) : '';
};
const boxes = root => [...root.querySelectorAll('input[type=checkbox]')].map(c => ({
  c, name: labelOf(c), shown: seen(c) || [...(c.labels || [])].some(seen),
}));
"""


class OrderPreparationError(RuntimeError):
    """O pedido não pôde ser preparado com segurança."""


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _alnum(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", normalize_text(value))


def _unit(value: str | None) -> str:
    return re.sub(r"^UNIDADE", "", _alnum(value))


def find_cids(text: str) -> list[str]:
    """CIDs escritos depois da palavra CID, sem repetir: 'CID: P925 , N 640' -> ['P925', 'N640']."""
    found: list[str] = []
    for line in text.splitlines():
        for codes in re.findall(rf"\bCID(?:-?10)?\s*:?\s*({_CID_LIST})", normalize_text(line)):
            found += [_alnum(c) for c in re.findall(_CID, codes)]
    return list(dict.fromkeys(found))


def dedupe_cids(obs: str) -> str:
    """'CID: Z01.4 CID: Z01.4' -> 'CID: Z01.4' (mantém CIDs diferentes)."""
    seen: set[str] = set()

    def keep(match: re.Match[str]) -> str:
        cid = _alnum(match.group(1))
        if cid in seen:
            return ""
        seen.add(cid)
        return match.group(0)

    return re.sub(r"[ \t]{2,}", " ", re.sub(rf"\bCID:?\s*({_CID})", keep, obs, flags=re.I)).strip()


def find_sessions(text: str) -> str:
    """Número de sessões escrito no texto: '1- Sessão de terapia ——— 10 sessões' -> '10'. Vazio se não houver um só."""
    found = set(re.findall(r"\b(\d{1,3})\s*(?:\(\w+\)\s*)?SESSOES\b", normalize_text(text)))
    return found.pop() if len(found) == 1 else ""


def same_doctor(logged: str, expected: str) -> bool:
    """O topo do iGUT mostra 'MARCONDES.JUNIOR'; a agenda traz o nome completo, às vezes com 'DR' antes."""
    tokens, names = (
        [w for w in re.findall(r"[A-Z]+", normalize_text(text)) if w not in ("DR", "DRA")] for text in (logged, expected)
    )
    return len(tokens) >= 2 and all(t in names for t in tokens) and tokens[0] == names[0]


class IgutOrderAssistant:
    def __init__(self, page: Any, *, timeout_ms: int = 15_000, today: date | None = None) -> None:
        self.page = page
        self.timeout_ms = timeout_ms
        self.today = today or date.today()
        self.patient_notes: list[str] = []

    # ------------------------------------------------------------------ ferramentas de tela

    async def _click(self, target: Any, what: str, *, timeout_ms: int | None = None) -> None:
        """Único lugar que clica. Recusa qualquer botão que salve, assine, finalize ou abra outro atendimento."""
        label = await target.evaluate("e => [e.innerText, e.value, e.title].filter(Boolean).join(' ')")
        if _FORBIDDEN.search(normalize_text(label)):
            raise OrderPreparationError(f"Parei antes de clicar em '{what}': este botão é só do médico.")
        end = time.monotonic() + (timeout_ms or self.timeout_ms) / 1000
        while True:
            left = max(200, (end - time.monotonic()) * 1000)
            try:
                return await target.click(timeout=min(2000, left))
            except PlaywrightError as exc:
                if time.monotonic() >= end:
                    raise
                if "intercepts pointer events" in str(exc):
                    await self._close_notices(what)

    async def _close_notices(self, what: str) -> None:
        """O iGUT cobre a tela com avisos de estoque e com a observação da paciente.

        Fecha só esses dois, e guarda a observação para mostrar a quem confere. Qualquer outro é com a pessoa.
        """
        shown = await self.page.evaluate_handle(
            "() => {" + _JS + "return [...document.querySelectorAll('.jconfirm-open')].filter(seen).pop() || null; }"
        )
        notice = shown.as_element()
        if not notice:
            return
        text = " ".join((await notice.inner_text()).split())
        note = re.match(r"Informa[cç][oõ]es do Paciente\s*(.*?)(?:\s*OK)?$", text, re.I)
        if not note and "ESTOQUE" not in normalize_text(text):
            raise OrderPreparationError(f"Há um aviso do iGUT na frente de '{what}': \"{text[:150]}\". Responda ao aviso e tente de novo.")
        close = (await notice.evaluate_handle(
            "n => [...n.querySelectorAll('button')].find(b => b.textContent.trim().toUpperCase() === 'OK')"
            " || n.querySelector('.jconfirm-closeIcon')"
        )).as_element()
        if not close:
            raise OrderPreparationError("O aviso do iGUT não tem botão de fechar. Feche à mão e tente de novo.")
        if note and note[1] and note[1] not in self.patient_notes:
            self.patient_notes.append(note[1])
        await self._click(close, f"fechar o aviso {'da paciente' if note else 'de estoque'}", timeout_ms=3000)
        await asyncio.sleep(0.5)  # o aviso some aos poucos

    async def _poll(self, check: Callable[[], Awaitable[Any]], seconds: float | None = None, every: float = 0.2) -> Any:
        """Repete `check` até dar certo ou acabar o tempo; devolve o último resultado."""
        end = time.monotonic() + (self.timeout_ms / 1000 if seconds is None else seconds)
        while True:
            value = await check()
            if value or time.monotonic() >= end:
                return value
            await asyncio.sleep(every)

    async def _visible(self, locator: Any, what: str) -> Any:
        target = locator.filter(visible=True).first
        try:
            await target.wait_for(state="visible", timeout=self.timeout_ms)
        except PlaywrightError as exc:
            raise OrderPreparationError(f"Não encontrei na tela: {what}.") from exc
        return target

    async def _text(self) -> str:
        """Só o texto visível: telas escondidas do iGUT não entram."""
        return await self.page.locator("body").inner_text()

    async def _loaded(self) -> None:
        """Espera o 'Carregando...' sumir."""
        await asyncio.sleep(0.3)

        async def quiet() -> bool:
            return not await self.page.evaluate(
                "() => {" + _JS + "return deepest([...document.querySelectorAll('div, span, p, b')]"
                ".filter(e => seen(e) && e.childElementCount < 3 && /^carregando/i.test(text(e)))).length; }"
            )

        await self._poll(quiet)

    async def _find_text(self, name: str, what: str, *, inside: Any = None, first: bool = False) -> Any:
        """Elemento visível cujo texto é exatamente `name`, sem ligar para acento, caixa ou espaços.

        Caixinhas de exame ficam de fora: há subgrupo e exame com o mesmo nome. Se
        houver mais de um, só serve quando `first` diz que qualquer um vale.
        """
        found: int = 0

        async def look() -> Any:
            nonlocal found
            handle = await self.page.evaluate_handle(
                "({name, root, first}) => {" + _JS + """
                    const boxed = e => {
                        for (let n = e; n && norm(n.textContent) === name; n = n.parentElement)
                            if (n.querySelector('input[type=checkbox]')) return true;
                        return false;
                    };
                    const hits = deepest([...(root || document).querySelectorAll('a, button, li, label, span, div, td, p, b')]
                        .filter(e => e.childElementCount < 5 && norm(e.textContent) === name && seen(e) && !boxed(e)));
                    return hits.length === 1 || (first && hits.length) ? hits[0] : hits.length;
                }""",
                {"name": _alnum(name), "root": inside, "first": first},
            )
            element = handle.as_element()
            found = 1 if element else await handle.json_value()
            return element

        element = await self._poll(look)
        if element:
            return element
        if found:
            raise OrderPreparationError(f"Achei {found} vezes na tela: {what}. Não sei qual é o certo.")
        raise OrderPreparationError(f"Não encontrei na tela: {what}.")

    async def logged_doctor(self) -> str:
        """Nome do login no topo da página, no formato NOME.SOBRENOME."""
        names = await self.page.evaluate(
            "() => {" + _JS + r"""
                const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join('').trim();
                return [...document.querySelectorAll('body *')]
                    .filter(e => /^[A-ZÀ-Ü]+(\.[A-ZÀ-Ü]+)+$/i.test(own(e)) && seen(e) && e.getBoundingClientRect().top < 60).map(own);
            }"""
        )
        return names[0] if len(set(names)) == 1 else ""

    async def orders_today(self) -> int:
        """Quantos pedidos com a data de hoje há no histórico à esquerda da aba aberta."""
        return await self.page.evaluate(
            "(today) => {" + _JS + """
                const header = [...document.querySelectorAll('body *')].filter(e => /Atendimento:.*Data:/s.test(e.textContent) && seen(e));
                const top = Math.max(0, ...deepest(header).map(e => e.getBoundingClientRect().bottom));
                return deepest([...document.querySelectorAll('a, button, span, div, td')]
                    .filter(e => text(e) === today && seen(e) && e.getBoundingClientRect().top >= top)).length;
            }""",
            self.today.strftime("%d/%m/%Y"),
        )

    async def saved(self, before: int, seconds: float = 5) -> bool:
        """Depois que o médico salva, o pedido novo aparece no histórico com a data de hoje."""

        async def grew() -> bool:
            try:
                return await self.orders_today() > before
            except PlaywrightError:
                return False

        return await self._poll(grew, seconds, every=1)

    # ------------------------------------------------------------------ passo a passo

    async def prepare(self, plan: OrderPlan, *, unidade: str) -> dict[str, Any]:
        """Deixa o pedido preenchido na tela, sem salvar. Retorna o que foi conferido."""
        if len(plan.guias) > 1 or (plan.exames and len(plan.cids) != 1):
            raise OrderPreparationError("Este atendimento precisa de mais de um pedido, um para cada guia. Prepare um de cada vez.")
        self.patient_notes = []
        try:
            logged = await self._poll(self.logged_doctor)  # o topo da página pode demorar a aparecer
            if not same_doctor(logged, plan.medico):
                raise OrderPreparationError(
                    f"O login é '{logged or 'não identificado'}', mas este pedido é de {plan.medico}. Entre com o login certo."
                )
            unit = str((plan.appointment.get("unit") or {}).get("name") or unidade)
            await self._open_consultation(plan, unit)
            filled = await (self._fill_report(plan) if plan.relatorio else self._fill_exams(plan))
            filled["avisos"] += [f"Observação da paciente no iGUT: {n}" for n in self.patient_notes]
            return {"medico_logado": logged, **filled}
        except PlaywrightError as exc:
            raise OrderPreparationError(
                f"A tela do iGUT não respondeu como no vídeo ({str(exc).splitlines()[0][:150]})."
            ) from exc

    async def _open_consultation(self, plan: OrderPlan, unidade: str) -> None:
        patient = plan.appointment.get("patient") or {}
        insurance = str((plan.appointment.get("insurance") or {}).get("name") or "")
        cpf = _digits(patient.get("cpf"))
        name = " ".join(str(patient.get("name") or "").split())
        if len(cpf) != 11 or not name:
            raise OrderPreparationError("Paciente sem nome ou CPF na agenda; não dá para confirmar a pessoa certa.")
        if not insurance:
            raise OrderPreparationError("A agenda não traz o convênio da paciente.")

        page = self.page
        await self._click(await self._emergency_menu(), "menu Emergência")
        search = await self._visible(page.get_by_placeholder(re.compile("Buscar paciente", re.I)), "Buscar paciente")
        await search.fill("")
        await search.press_sequentially(name, delay=30)
        numbers = await self._pick_patient(cpf, name, insurance)

        # Ficha: o CPF e o convênio têm de ser os da agenda.
        consult = await self._find_text("Consulta", "botão Consulta na ficha")
        card = await self._text()
        shown_cpf = re.search(r"CPF:\s*([\d.\- ]{11,})", card)
        shown_plan = re.search(r"Conv\.?:[^\S\n]*(.*?)[^\S\n]*(?:Carteirinha:|SUS:|\n|$)", card)
        if not shown_cpf or _digits(shown_cpf.group(1)) != cpf:
            raise OrderPreparationError("O CPF da ficha não é o da agenda.")
        if not shown_plan or _alnum(shown_plan.group(1)) != _alnum(insurance):
            raise OrderPreparationError(f"O convênio da ficha não é o da agenda ({insurance}).")
        await self._click(consult, "Consulta")

        await self._choose_unit(unidade)
        await self._click(await self._find_text("Enviar", "botão Enviar"), "Enviar")
        await self._check_consultation(name, cpf, insurance, numbers)

    async def _emergency_menu(self) -> Any:
        """Com a janela estreita o menu mostra só o ícone; aí vale o nome que aparece ao passar o mouse."""

        async def look() -> Any:
            handle = await self.page.evaluate_handle(
                "() => {" + _JS + """
                    const names = e => [e.textContent, e.title, e.getAttribute('data-original-title'), e.getAttribute('aria-label')];
                    const hits = [...document.querySelectorAll('a, button')].filter(e => seen(e) && names(e).some(n => norm(n) === 'EMERGENCIA'));
                    return hits.length === 1 ? hits[0] : null;
                }"""
            )
            return handle.as_element()

        element = await self._poll(look)
        if not element:
            raise OrderPreparationError("Não encontrei na tela: menu Emergência.")
        return element

    async def _pick_patient(self, cpf: str, name: str, insurance: str) -> list[str]:
        """Escolhe a linha NOME|CPF|prontuário|número|CONVÊNIO||telefone e devolve os números dela."""
        rows: Any = None

        async def look() -> bool:
            nonlocal rows
            rows = await self.page.evaluate_handle(
                "(cpf) => {" + _JS + r"""
                    const fields = e => text(e).split('|').map(f => f.trim());
                    const line = e => e.closest('li, tr, [role=option]') || e;
                    return deepest([...document.querySelectorAll('li, a, div, span, td')].filter(e =>
                        e.textContent.length < 400 && e.textContent.includes('|') && seen(e)
                        && fields(e).some(f => /^[\d.\- ]+$/.test(f) && f.replace(/\D/g, '') === cpf)
                    )).map(e => ({element: e, fields: fields(line(e))}));
                }""",
                cpf,
            )
            return await rows.evaluate("r => r.length") > 0

        if not await self._poll(look):
            raise OrderPreparationError("Não encontrei na tela: paciente com o CPF da agenda.")
        await asyncio.sleep(0.4)  # a lista ainda pode mudar com a última letra digitada
        await look()
        lines = await rows.evaluate("r => r.map(x => x.fields)")
        if len(lines) != 1:
            raise OrderPreparationError(f"Há {len(lines)} cadastros com este CPF. Confira qual é o certo.")
        fields = lines[0]
        if _alnum(fields[0]) != _alnum(name):
            raise OrderPreparationError(f"O nome no iGUT ({fields[0]}) é diferente do nome na agenda ({name}).")
        if _alnum(insurance) not in [_alnum(f) for f in fields[2:]]:
            raise OrderPreparationError(f"O convênio do cadastro não é o da agenda ({insurance}).")
        element = (await rows.evaluate_handle("r => r[0].element")).as_element()
        await self._click(element, "paciente")
        await self._loaded()
        return [f for f in fields[2:] if f.isdigit()]

    async def _choose_unit(self, unidade: str) -> None:
        select = await self._visible(
            self.page.locator("select").filter(has=self.page.locator("option", has_text=re.compile("Unidade|Asa", re.I))),
            "lista de unidades",
        )
        options = await select.evaluate("s => [...s.options].map(o => [o.value, o.text.trim()])")
        match = [value for value, label in options if _unit(label) == _unit(unidade)]
        if len(match) != 1:
            raise OrderPreparationError(
                f"A unidade {unidade} não está na lista do iGUT ({', '.join(label for _, label in options)})."
            )
        await select.select_option(match[0])

    async def _check_consultation(self, name: str, cpf: str, insurance: str, numbers: list[str]) -> None:
        """Continua a consulta aberta, se o iGUT perguntar, e confere se é a paciente certa, hoje."""
        start, resumed, text, header = time.monotonic(), False, "", None
        limit = self.timeout_ms / 1000
        grace = min(2.0, limit / 2)  # a pergunta "Atenção" demora um pouco para aparecer
        right_patient = False
        while time.monotonic() - start < limit + grace:
            text = await self._text()
            if not resumed and "CONTINUARCONSULTA" in _alnum(text):
                await self._click(await self._find_text("Continuar Consulta", "Continuar Consulta"), "Continuar Consulta")
                resumed = True
                await self._loaded()
                continue
            header = _HEADER.search(text)
            right_patient = bool(header) and _alnum(name) in _alnum(text) and header.group(1) in numbers
            if right_patient and (resumed or time.monotonic() - start >= grace):
                break
            await asyncio.sleep(0.2)
        if not header:
            raise OrderPreparationError("Não encontrei na tela: consulta aberta.")
        if not right_patient:
            raise OrderPreparationError("A consulta aberta não é da paciente esperada.")

        day, month, year = (int(header.group(i)) for i in (3, 4, 5))
        if (year, month, day) != (self.today.year, self.today.month, self.today.day):
            raise OrderPreparationError(
                f"A consulta aberta é de {day:02d}/{month:02d}/{year}, não de hoje. "
                "Finalize ou confira a consulta antiga antes."
            )
        shown_cpf = re.search(r"CPF:\s*([\d.\- ]{11,})", text)
        if shown_cpf and _digits(shown_cpf.group(1)) != cpf:
            raise OrderPreparationError("O CPF da consulta aberta não é o da agenda.")
        shown_plan = re.search(r"^(.*?)\|\s*Tipo:", text, re.M)
        if not shown_plan or _alnum(shown_plan.group(1)) != _alnum(insurance):
            raise OrderPreparationError(f"O convênio da consulta aberta não é o da agenda ({insurance}).")

    # ------------------------------------------------------------------ aba Exames

    async def _fill_exams(self, plan: OrderPlan) -> dict[str, Any]:
        page = self.page
        await self._click(await self._find_text("Exames", "aba Exames"), "aba Exames")
        obs = await self._visible(page.get_by_placeholder(re.compile(r"^Obs", re.I)), "campo Obs")
        await self._loaded()
        await self._check_exam_header(str(plan.appointment["insurance"]["name"]))
        panel = await self._exam_panel(obs)
        await self._check_exam_form_is_empty(panel, obs)
        before = await self.orders_today()

        expected: dict[tuple[str, str], set[str]] = {}
        opened = None
        for item in plan.exames:
            if opened != (item.grupo, item.subgrupo):
                await self._open_subgroup(panel, item)
                opened = (item.grupo, item.subgrupo)
            expected.setdefault(opened, set()).update(await self._mark(panel, item))

        # Volta em cada subgrupo: a marcação tem de continuar lá, e nada além dela.
        for item in {(i.grupo, i.subgrupo): i for i in plan.exames}.values():
            if len(expected) > 1:
                await self._open_subgroup(panel, item)
            marked = {r["name"] for r in await self._exam_list(panel) if r["checked"]}
            if marked != expected[(item.grupo, item.subgrupo)]:
                raise OrderPreparationError(
                    f"As marcações de {item.subgrupo} não ficaram como deviam (na tela: {', '.join(sorted(marked)) or 'nenhuma'})."
                )
        everything = set().union(*expected.values())
        stray = {r["name"] for r in await self._exam_list(panel, hidden=True) if r["checked"]} - everything
        if stray:
            raise OrderPreparationError(f"Há exame marcado fora deste pedido: {', '.join(sorted(stray))}.")

        content = await self._settle_cid(plan, obs)
        avisos = []
        if before:
            avisos.append("Já existe pedido salvo hoje para esta paciente, no histórico à esquerda. Confira se não é o mesmo.")
        if content.startswith("CID-10:"):
            avisos.append("O iGUT não trouxe o CID e ele foi digitado no campo CID-10. Confira se ficou aceito.")
        return {"conteudo": content, "marcados": sorted(everything), "avisos": avisos, "pedidos_hoje": before}

    async def _check_exam_header(self, insurance: str) -> None:
        selects = await self.page.evaluate(
            "() => {" + _JS + "return [...document.querySelectorAll('select')].filter(seen)"
            ".map(s => s.selectedOptions[0] ? s.selectedOptions[0].text : ''); }"
        )
        chosen = [_alnum(s) for s in selects]
        if "ELETIVA" not in chosen:
            raise OrderPreparationError("O caráter do atendimento não está como ELETIVA.")
        if _alnum(insurance) not in chosen:
            raise OrderPreparationError(f"O convênio da aba Exames não é o da agenda ({insurance}).")

    async def _exam_panel(self, obs: Any) -> Any:
        """Parte da tela com o campo Obs e os grupos; nada é procurado fora dela."""

        async def look() -> Any:
            handle = await obs.evaluate_handle(
                "(obs) => {" + _JS + """
                    const groups = n => [...n.querySelectorAll('a, li, span, div')].some(e => norm(e.textContent) === 'TODOSEXAMES' && seen(e));
                    for (let n = obs.parentElement; n && n !== document.body; n = n.parentElement) if (groups(n)) return n;
                    return null;
                }"""
            )
            return handle.as_element()

        panel = await self._poll(look)
        if not panel:
            raise OrderPreparationError("Não encontrei na tela: grupos de exames.")
        return panel

    async def _check_exam_form_is_empty(self, panel: Any, obs: Any) -> None:
        page = self.page
        fields = [obs]
        for placeholder in (re.compile("^CID-10"), re.compile("^Outros Exames", re.I)):
            fields += await page.get_by_placeholder(placeholder).filter(visible=True).all()
        filled = [f for f in fields if (await f.input_value()).strip()]
        if filled or any(r["checked"] for r in await self._exam_list(panel, hidden=True)):
            raise OrderPreparationError("Já existe um pedido começado nesta consulta. Confira antes.")

    async def _exam_list(self, panel: Any, *, hidden: bool = False) -> list[dict[str, Any]]:
        """Exames com caixinha na tela (sem a linha 'Selecionar/Desmarcar Todos')."""
        rows = await panel.evaluate(
            "(root, hidden) => {" + _JS + "return boxes(root).filter(b => hidden || b.shown).map(b => ({name: b.name, checked: b.c.checked})); }",
            hidden,
        )
        return [r for r in rows if _alnum(r["name"]) != _alnum(SELECT_ALL)]

    async def _open_subgroup(self, panel: Any, item: ExamItem) -> None:
        await self._click(await self._find_text(item.grupo, f"grupo {item.grupo}", inside=panel), item.grupo)
        await self._loaded()
        old = [r["name"] for r in await self._exam_list(panel)]
        subgroup = await self._find_text(item.subgrupo, f"subgrupo {item.grupo} > {item.subgrupo}", inside=panel)
        await self._click(subgroup, item.subgrupo)

        async def changed() -> bool:
            new = [r["name"] for r in await self._exam_list(panel)]
            return bool(new) and new != old

        # A lista anterior continua na tela por um instante; se for o mesmo subgrupo, ela não muda.
        await self._poll(changed, min(1.5, self.timeout_ms / 1000))
        await self._loaded()

    async def _mark(self, panel: Any, item: ExamItem) -> set[str]:
        """Marca os exames do item no subgrupo aberto e devolve os nomes que ficaram marcados."""
        place = f"{item.grupo} > {item.subgrupo}"
        if item.marcar is None:
            await self._exam_box(panel, item.lista_tem, place)
            await self._check(await self._exam_box(panel, SELECT_ALL, place), SELECT_ALL)

            async def all_marked() -> bool:
                rows = await self._exam_list(panel)
                return bool(rows) and all(r["checked"] for r in rows)

            if not await self._poll(all_marked, 3):
                raise OrderPreparationError(f"'{SELECT_ALL}' não marcou todos os exames de {place}.")
            return {r["name"] for r in await self._exam_list(panel)}

        names = set()
        for exam in item.marcar:
            box = await self._exam_box(panel, exam, place)
            await self._check(box, exam)
            names.add(await box.evaluate("(c) => {" + _JS + "return labelOf(c); }"))
        return names

    async def _exam_box(self, panel: Any, name: str, place: str) -> Any:
        """Caixinha do exame no subgrupo aberto."""
        found = 0

        async def look() -> Any:
            nonlocal found
            handle = await panel.evaluate_handle(
                "(root, name) => {" + _JS + """
                    const hits = boxes(root).filter(b => b.shown && norm(b.name) === name);
                    return hits.length === 1 ? hits[0].c : hits.length;
                }""",
                _alnum(name),
            )
            element = handle.as_element()
            found = 1 if element else await handle.json_value()
            return element

        box = await self._poll(look)
        if box:
            return box
        shown = ", ".join(r["name"] for r in await self._exam_list(panel)) or "nenhum exame"
        problem = f"Achei {found} exames com o nome {name}" if found else f"Não encontrei o exame {name}"
        raise OrderPreparationError(f"{problem} em {place}. Na tela aparece: {shown}.")

    async def _check(self, box: Any, name: str) -> None:
        if not await box.is_checked():
            try:
                await self._click(box, name, timeout_ms=min(3000, self.timeout_ms))
            except PlaywrightError:
                # Caixinha desenhada por cima da original: o clique vale no rótulo.
                if not await box.is_checked():
                    label = (await box.evaluate_handle("c => (c.labels && c.labels[0]) || c.parentElement")).as_element()
                    await self._click(label, name)
        if not await box.is_checked():
            raise OrderPreparationError(f"O exame {name} não ficou marcado.")

    async def _settle_cid(self, plan: OrderPlan, obs: Any) -> str:
        """Deixa cada CID uma vez só na Obs e confere com o documento."""
        wanted = {_alnum(c): c for c in plan.cids}

        async def all_here() -> bool:
            return set(wanted) <= set(find_cids(await obs.input_value()))

        await self._poll(all_here, 2)
        text = dedupe_cids(await obs.input_value())
        await obs.fill(text)
        await asyncio.sleep(0.2)
        text = (await obs.input_value()).strip()
        found = find_cids(text)
        wrong = [c for c in found if c not in wanted]
        if wrong:
            raise OrderPreparationError(f"O iGUT trouxe um CID diferente do documento: {', '.join(wrong)} (o certo é {', '.join(plan.cids)}).")
        missing = [c for code, c in wanted.items() if code not in found]
        if not missing:
            return text
        field = await self._visible(self.page.get_by_placeholder("CID-10"), "campo CID-10")
        await field.fill(missing[0])
        return f"CID-10: {missing[0]}" + (f" | Obs: {text}" if text else "")

    # ------------------------------------------------------------------ aba Relatorio

    async def _fill_report(self, plan: OrderPlan) -> dict[str, Any]:
        page, item = self.page, plan.relatorio
        assert item is not None
        await self._click(await self._find_text("Relatorio", "aba Relatorio"), "aba Relatorio")
        editor = page.frame_locator("iframe.cke_wysiwyg_frame:visible").locator("body")
        try:
            await editor.wait_for(timeout=self.timeout_ms)
        except PlaywrightError as exc:
            raise OrderPreparationError("Não encontrei o editor do relatório.") from exc
        await self._loaded()

        async def written() -> str:
            return (await editor.inner_text()).replace("\u200b", "").strip()

        if await written():
            raise OrderPreparationError("Já existe um relatório começado nesta consulta. Confira antes.")
        before = await self.orders_today()

        search = await self._visible(page.get_by_placeholder(re.compile("Filtre e escolha", re.I)), "filtro de modelos")
        await search.fill("")
        await search.press_sequentially(item.filtro, delay=30)
        await asyncio.sleep(0.6)  # a lista filtra enquanto digita
        model = await self._find_text(item.modelo, f"modelo {item.modelo}", first=item.repetido_igual)
        await self._click(model, f"modelo {item.modelo}")
        text = await self._poll(written)
        await self._loaded()
        text = await written()

        chosen = re.search(r"Modelo Escolhido:[^\S\n]*(.*)", await self._text())
        if not chosen or _alnum(chosen.group(1)) != _alnum(item.modelo):
            raise OrderPreparationError(
                f"O modelo escolhido na tela é '{chosen.group(1).strip() if chosen else 'não identificado'}', e não '{item.modelo}'."
            )
        found, wanted = find_cids(text), [_alnum(c) for c in item.cids]
        wrong = [c for c in found if c not in wanted]
        if wrong:
            raise OrderPreparationError(f"O modelo '{item.modelo}' traz um CID fora do documento: {', '.join(wrong)}.")
        missing = [c for c in item.cids if _alnum(c) not in found]
        if missing and (item.cids_modo != "qualquer" or len(missing) == len(item.cids)):
            raise OrderPreparationError(f"O modelo '{item.modelo}' não trouxe o CID esperado ({', '.join(item.cids)}).")

        avisos = []
        if before:
            avisos.append("Já existe relatório salvo hoje para esta paciente, no histórico à esquerda. Confira se não é o mesmo.")
        if re.search(r"_{3,}|\.{4,}|\[\s*\]", text):
            avisos.append("O modelo tem espaço em branco. Complete antes de salvar.")
        return {
            "conteudo": text, "marcados": [item.modelo], "avisos": avisos, "pedidos_hoje": before,
            "sessoes": find_sessions(text),
        }
