"""Preenche o pedido médico na tela do iGUT e, com a aprovação do dia, salva e finaliza.

"Salvar Exames" e "Salvar Relatorio Medico" assinam o pedido com o certificado
do médico logado. Por isso `prepare` só preenche. Quem salva é o médico, na mesma
janela, ou `sign`, e este só para um pedido da lista que o médico aprovou no dia.
Todo clique passa por `_click`, que recusa esses botões em qualquer outro caso.

Os elementos são achados pelo texto visto no vídeo de 23/12/2026. Se algo não
aparecer ou não bater, levanta `OrderPreparationError` em vez de chutar.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Any

from playwright.async_api import Error as PlaywrightError

from core.domain.medical_order_catalog import ExamItem, OrderPlan
from core.domain.medical_order_policy import normalize_text
from core.domain.order_approval import DailyApproval

SELECT_ALL = "Selecionar/Desmarcar Todos"
# Nenhum destes botões pode ser clicado por engano. Só `sign` e `finish` liberam um, pelo texto exato.
_FORBIDDEN = re.compile(
    r"\b(SALVAR|FINALIZAR|ASSINAR|INICIAR NOVO|NOVO ATENDIMENTO|ENVIAR ARQUIVOS|ATESTADO|LIBERACAO|EXCLUIR|CANCELAR)\b"
)
_CID = r"[A-Z]\s?\d{2}(?:\.?\d)?(?!\d)"
# "P925 , N 640", "N80.0 / R10.2" ou "N80.0 R10.2"; "A 10" solto depois do CID é texto comum, não código.
_CID_LIST = rf"{_CID}(?:\s*(?:[,;/]|\bE\b)\s*{_CID}|\s+[A-Z]\d{{2}}(?:\.?\d)?(?!\d))*"
_HEADER = re.compile(
    r"Prontu[aá]rio:\s*(\d+)\s*Atendimento:\s*(\d+)\s*Data:\s*(\d{1,2})/(\d{1,2})/(\d{4})", re.I
)

# Perguntas do iGUT ao finalizar, e a resposta que não emite nem encaminha nada.
_REMINDERS = {
    "Lembrete de atestado": "Finalizar",
    "Lembrete de solicitação de exames": "Finalizar",
    "Encaminhar paciente?": "Não encaminhar",
}
# Depois de salvar, o iGUT abre a janela de imprimir, que travaria a tela. Buscar o mesmo endereço já faz ele guardar o PDF.
_HOLD_PRINT = """() => {
    if (typeof window.printUrl !== 'function') return false;
    window.__printUrl = window.printUrl;
    window.__impresso = null;
    window.printUrl = url => { window.__impresso = fetch(url, {signal: AbortSignal.timeout(60000)}).then(r => r.ok, () => false); };
    return true;
}"""
_GIVE_PRINT = "() => { window.printUrl = window.__printUrl || window.printUrl; }"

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
    """O pedido não pôde ser preparado com segurança. Nada foi salvo."""


class OrderSavedError(OrderPreparationError):
    """O pedido foi salvo, ou pode ter sido, e algo não fechou: uma pessoa olha no iGUT."""


class PatientNotListed(OrderPreparationError):
    """A busca do iGUT não trouxe ninguém com o CPF da agenda."""


class OldConsultation(OrderPreparationError):
    """A paciente tem uma consulta aberta de outro dia, que está na tela."""

    def __init__(self, dia: date, atendimento: str) -> None:
        super().__init__(f"A consulta aberta é de {dia:%d/%m/%Y}, não de hoje. Finalize ou confira a consulta antiga antes.")
        self.dia, self.atendimento = dia, atendimento


_AUTOSAVE = re.compile(r"/consultas/edit/\d+")  # o iGUT guarda sozinho a consulta que está na tela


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


async def _refuse_request(route: Any) -> None:
    """Segura só o que grava (POST). O iGUT abre a consulta pelo mesmo endereço (GET): barrar tudo deixava a tela em "Carregando" (30/12/2026)."""
    if route.request.method == "GET":
        await route.fallback()
    else:
        await route.abort()


class IgutOrderAssistant:
    def __init__(self, page: Any, *, timeout_ms: int = 15_000, today: date | None = None) -> None:
        self.page = page
        self.timeout_ms = timeout_ms
        self.today = today or date.today()
        self.patient_notes: list[str] = []
        # Lista automática: consulta que ficou aberta de um dia anterior é finalizada, e começa uma nova; a de hoje não é tocada,
        # porque alguém pode estar atendendo (documento único de 29/12/2026, 3.4). Com uma pessoa na tela, nada disso acontece.
        self.finaliza_antiga = False
        self.finalizadas: list[str] = []  # as consultas antigas finalizadas, para o Histórico
        self._holding = False  # olhando uma consulta que pode ser de outra pessoa: a gravação automática fica parada
        self._mine: set[str] = set()  # atendimentos que este programa abriu; os outros ele não finaliza
        self._last = "iGUT"  # o último botão, para dizer onde parou
        self._ready: tuple[str, list[str], Any] | None = None  # o que `prepare` deixou na tela, para `sign` comparar
        self._signed: tuple[str, ...] | None = None  # atendimento em que `sign` salvou

    # ------------------------------------------------------------------ ferramentas de tela

    async def _click(self, target: Any, what: str, *, timeout_ms: int | None = None, released: str = "") -> None:
        """Único lugar que clica. Recusa qualquer botão que salve, assine, finalize ou abra outro atendimento.

        `released` é o texto exato do botão que `sign` ou `finish` pode apertar, e uma vez só: repetir o clique
        salvaria dois pedidos. Por isso ele primeiro ensaia, até nada cobrir o botão.

        Os avisos que cobrem a tela aparecem um depois do outro, às vezes atrasados. O tempo de fechar cada um
        não conta no limite do clique.
        """
        self._last = what
        shown, label = await target.evaluate("e => [e.innerText || '', [e.innerText, e.value, e.title].filter(Boolean).join(' ')]")
        if _FORBIDDEN.search(normalize_text(label)) and (not released or _alnum(shown) != _alnum(released)):
            raise OrderPreparationError(f"Parei antes de clicar em '{what}': este botão é só do médico.")
        limit, trial = (timeout_ms or self.timeout_ms) / 1000, bool(released)
        notices = 0 if await target.evaluate("e => !!e.closest('.jconfirm')") else 10  # o botão do próprio aviso
        end = time.monotonic() + limit
        while True:
            if notices and await self._close_notices(what):
                self._last, notices, end = what, notices - 1, time.monotonic() + limit
                continue
            left = max(200, (end - time.monotonic()) * 1000)
            try:
                await target.click(timeout=min(2000, left), trial=trial)
                if not trial:
                    return
                trial = False
            except PlaywrightError as exc:
                gone = "not attached" in str(exc)  # o iGUT redesenhou a tela: este botão não volta mais
                if time.monotonic() >= end or gone or (released and not trial):
                    raise

    async def _notice(self) -> tuple[Any, str]:
        """Aviso do iGUT que está na frente da tela, com o texto dele."""
        shown = await self.page.evaluate_handle(
            "() => {" + _JS + "return [...document.querySelectorAll('.jconfirm-open')].filter(seen).pop() || null; }"
        )
        notice = shown.as_element()
        return notice, " ".join((await notice.inner_text()).split()) if notice else ""

    async def _close_notices(self, what: str) -> bool:
        """O iGUT cobre a tela com avisos de estoque e com a observação da paciente. False se não há aviso.

        Fecha só esses dois, e guarda a observação para mostrar a quem confere. Qualquer outro é com a pessoa.
        """
        notice, text = await self._notice()
        if not notice:
            return False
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
        try:
            await self._click(close, f"fechar o aviso {'da paciente' if note else 'de estoque'}", timeout_ms=3000)
        except PlaywrightError:
            pass  # sumiu sozinho ou outro aviso entrou na frente: quem chamou olha de novo
        await asyncio.sleep(0.5)  # o aviso some aos poucos
        return True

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
        """Nome do login no topo da página, no formato NOME.SOBRENOME.

        O que está dentro de uma janela aberta não conta: a do agendamento mostra o login de quem marcou o horário, e o programa
        achava que o iGUT estava com outra pessoa (25 atendimentos parados em 29/12/2026).
        """
        names = await self.page.evaluate(
            "() => {" + _JS + r"""
                const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join('').trim();
                return [...document.querySelectorAll('body *')]
                    .filter(e => /^[A-ZÀ-Ü]+(\.[A-ZÀ-Ü]+)+$/i.test(own(e)) && !e.closest('.modal, .jconfirm, .ui-dialog') && seen(e)
                        && e.getBoundingClientRect().top < 60).map(own);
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

    async def open(self, plan: OrderPlan, *, unidade: str) -> str:
        """Abre o atendimento de hoje da paciente, ou continua o que está aberto. Devolve o login conferido."""
        self.patient_notes, self._ready = [], None
        await self._show_window()
        logged = await self._poll(self.logged_doctor)  # o topo da página pode demorar a aparecer
        if not same_doctor(logged, plan.medico):
            raise OrderPreparationError(
                f"O login é '{logged or 'não identificado'}', mas este pedido é de {plan.medico}. Entre com o login certo."
            )
        await self._open_consultation(plan, str((plan.appointment.get("unit") or {}).get("name") or unidade))
        return logged

    async def _show_window(self) -> None:
        """Traz o iGUT para a frente, do tamanho da tela, como no vídeo.

        Esquecida minimizada, a janela quase não se redesenha e os cliques não respondem; estreita, ela esconde o menu.
        """
        session = await self.page.context.new_cdp_session(self.page)
        try:
            # O Chrome não maximiza uma janela minimizada: ela volta ao normal primeiro.
            for state in ("normal", "maximized"):
                window = await session.send("Browser.getWindowForTarget")
                if window["bounds"].get("windowState") in ("minimized", "normal"):
                    await session.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": state}})
        finally:
            await session.detach()
        await self.page.bring_to_front()

    async def prepare(self, plan: OrderPlan, *, unidade: str) -> dict[str, Any]:
        """Deixa o pedido preenchido na tela, sem salvar. Retorna o que foi conferido."""
        if len(plan.guias) > 1 or (plan.exames and len(plan.cids) != 1):
            raise OrderPreparationError("Este atendimento precisa de mais de um pedido, um para cada guia. Prepare um de cada vez.")
        try:
            logged = await self.open(plan, unidade=unidade)
            filled = await (self._fill_report(plan) if plan.relatorio else self._fill_exams(plan))
            filled["avisos"] += filled["confirmar"] + [f"Observação da paciente no iGUT: {n}" for n in self.patient_notes]
            self._ready = (plan.chave, filled["confirmar"], await self._screen(plan))
            return {"medico_logado": logged, **filled}
        except PlaywrightError as exc:
            raise OrderPreparationError(
                f"A tela do iGUT não respondeu como no vídeo em '{self._last}' ({str(exc).splitlines()[0][:150]})."
            ) from exc

    async def _hold_autosave(self, hold: bool) -> None:
        if hold and not self._holding:
            await self.page.route(_AUTOSAVE, _refuse_request)
        elif not hold and self._holding:
            await self.page.unroute(_AUTOSAVE, _refuse_request)
        self._holding = hold

    async def leave(self, url: str) -> None:
        """Sai da consulta que só foi olhada e devolve a gravação automática do iGUT."""
        if self._holding:
            await self.page.goto(url)
            await self._hold_autosave(False)

    async def _open_consultation(self, plan: OrderPlan, unidade: str) -> None:
        """Abre a consulta de hoje. Na lista automática, finaliza antes a que ficou aberta de um dia anterior."""
        await self._hold_autosave(False)
        start = self.page.url
        try:
            await self._enter_consultation(plan, unidade)
        except OldConsultation as old:
            if not self.finaliza_antiga or old.dia >= self.today:
                raise
            await self._finish_old(plan, old)
            # Depois de finalizar, o iGUT fica na ficha da paciente, sem a busca (caso real, 30/12/2026): abre a página de novo.
            await self.page.goto(start)
            await self._enter_consultation(plan, unidade)  # agora sem consulta aberta; se ainda houver outra, para

    async def _finish_old(self, plan: OrderPlan, old: OldConsultation) -> None:
        """Finaliza a consulta antiga que está na tela, sem mudar o que está escrito nela, e deixa registrado."""
        shown = await self._consult()
        if not shown or shown[1] != old.atendimento:
            raise OrderPreparationError(f"A consulta antiga, de {old.dia:%d/%m/%Y}, saiu da tela antes de ser finalizada.")
        await self._hold_autosave(False)
        try:
            await self._finish_screen()
        except (OrderPreparationError, PlaywrightError) as exc:
            raise OrderPreparationError(f"Não consegui finalizar a consulta antiga, de {old.dia:%d/%m/%Y}: {str(exc).splitlines()[0]} Finalize no iGUT.") from exc
        name = " ".join(str((plan.appointment.get("patient") or {}).get("name") or "").split())
        done = (f"Consulta antiga finalizada: {name}, aberta desde {old.dia:%d/%m/%Y} (atendimento {old.atendimento}), "
                f"finalizada em {datetime.now():%d/%m/%Y às %H:%M}. O que estava escrito não foi mudado.")
        self.finalizadas.append(done)
        print(f"  {done}")

    async def _enter_consultation(self, plan: OrderPlan, unidade: str) -> None:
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
        try:
            numbers = await self._pick_patient(cpf, name, insurance)
        except PatientNotListed:  # alguns cadastros o iGUT só acha pelo CPF com pontos; o nome continua sendo conferido
            await search.fill("")
            await search.press_sequentially(f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}", delay=30)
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

        for tries_left in (2, 1, 0):
            if not await self._poll(look):
                raise PatientNotListed("Não encontrei na tela: paciente com o CPF da agenda.")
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
            try:
                await self._click(element, "paciente")
                break
            except PlaywrightError as exc:  # a lista se refez no meio do clique: procura e confere tudo de novo
                if not tries_left or "not attached" not in str(exc):
                    raise
                await asyncio.sleep(0.5)
                shown = re.search(r"CPF:\s*([\d.\- ]{11,})", await self._text())
                if shown and _digits(shown.group(1)) == cpf:
                    break  # o clique valeu e a ficha abriu; ela é conferida logo depois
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
        limit = 3 * self.timeout_ms / 1000  # abrir a consulta é o passo mais lento do iGUT: em 30/12/2026 passou de 17 segundos
        grace = min(2.0, self.timeout_ms / 2000)  # a pergunta "Atenção" demora um pouco para aparecer
        right_patient = False
        while time.monotonic() - start < limit + grace:
            text = await self._text()
            if not resumed and "CONTINUARCONSULTA" in _alnum(text):
                await self._hold_autosave(self.finaliza_antiga)  # o aviso não diz a data nem de quem é: olha sem gravar nada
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
        if not resumed:
            self._mine.add(header.group(2))
        if not right_patient:
            raise OrderPreparationError("A consulta aberta não é da paciente esperada.")

        day, month, year = (int(header.group(i)) for i in (3, 4, 5))
        opened = date(year, month, day)
        shown_cpf = re.search(r"CPF:\s*([\d.\- ]{11,})", text)
        if shown_cpf and _digits(shown_cpf.group(1)) != cpf:
            raise OrderPreparationError("O CPF da consulta aberta não é o da agenda.")
        if opened != self.today:
            raise OldConsultation(opened, header.group(2))
        if resumed and self.finaliza_antiga and header.group(2) not in self._mine:
            raise OrderPreparationError("Esta paciente tem uma consulta aberta hoje no iGUT, e alguém pode estar atendendo. Não mexi nela. "
                                        "Quando ela for finalizada, carregue a lista de novo.")
        await self._hold_autosave(False)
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
        avisos, confirmar = [], []  # `confirmar`: só uma pessoa resolve, e `sign` não salva
        if before:
            avisos.append("Já existe pedido salvo hoje para esta paciente, no histórico à esquerda. Confira se não é o mesmo.")
        if content.startswith("CID-10:"):
            confirmar.append("O iGUT não trouxe o CID e ele foi digitado no campo CID-10. Confira se ficou aceito.")
        return {
            "conteudo": content, "marcados": sorted(everything), "avisos": avisos, "confirmar": confirmar, "pedidos_hoje": before,
        }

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
        if any(await self._exam_form(panel, obs)):
            raise OrderPreparationError("Já existe um pedido começado nesta consulta. Confira antes.")

    async def _exam_form(self, panel: Any, obs: Any) -> list[Any]:
        """O que entra no pedido: exames marcados, mesmo os que não aparecem, e os textos de Obs, CID-10 e Outros Exames."""
        fields = [obs]
        for placeholder in (re.compile("^CID-10"), re.compile("^Outros Exames", re.I)):
            fields += await self.page.get_by_placeholder(placeholder).filter(visible=True).all()
        marked = sorted(r["name"] for r in await self._exam_list(panel, hidden=True) if r["checked"])
        return [marked, *[(await f.input_value()).strip() for f in fields]]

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

    def _editor(self) -> Any:
        return self.page.frame_locator("iframe.cke_wysiwyg_frame:visible").locator("body")

    async def _report(self) -> tuple[str, str]:
        """Texto do relatório e nome do modelo escolhido, como estão na tela."""
        chosen = re.search(r"Modelo Escolhido:[^\S\n]*(.*)", await self._text())
        return (await self._editor().inner_text()).replace("\u200b", "").strip(), chosen.group(1).strip() if chosen else ""

    async def _models_near(self, search: Any, name: str) -> Any:
        """O menor bloco em volta do filtro de modelos que já mostra o modelo `name`; None se ainda não mostra."""
        handle = await search.evaluate_handle(
            "(input, name) => {" + _JS + """
                for (let n = input.parentElement; n && n !== document.body; n = n.parentElement)
                    if ([...n.querySelectorAll('a, li, span, td, div')].some(e => norm(e.textContent) === name && seen(e))) return n;
                return null;
            }""",
            _alnum(name),
        )
        return handle.as_element()

    async def _fill_report(self, plan: OrderPlan) -> dict[str, Any]:
        page, item = self.page, plan.relatorio
        assert item is not None
        await self._click(await self._find_text("Relatorio", "aba Relatorio"), "aba Relatorio")
        try:
            await self._editor().wait_for(timeout=self.timeout_ms)
        except PlaywrightError as exc:
            raise OrderPreparationError("Não encontrei o editor do relatório.") from exc
        await self._loaded()

        async def written() -> str:
            return (await self._report())[0]

        if await written():
            raise OrderPreparationError("Já existe um relatório começado nesta consulta. Confira antes.")
        before = await self.orders_today()

        # No iGUT real há também "Filtre e escolha uma categoria" (uma lista), logo antes: o filtro é o do modelo.
        search = await self._visible(page.get_by_placeholder(re.compile(r"Filtre e escolha um modelo", re.I)), "filtro de modelos")
        await search.fill("")
        await search.press_sequentially(item.filtro, delay=30)
        await asyncio.sleep(0.6)  # a lista filtra enquanto digita
        # Só na lista de modelos, junto do filtro: o histórico à esquerda mostra o nome do relatório salvo antes
        # ("Pedido nutri"), e clicar nele não carrega modelo nenhum (caso real, 28/12/2026).
        models = await self._poll(lambda: self._models_near(search, item.modelo))
        if not models:
            raise OrderPreparationError(f"Não encontrei o modelo '{item.modelo}' na lista de modelos.")
        model = await self._find_text(item.modelo, f"modelo {item.modelo}", inside=models, first=item.repetido_igual)
        await self._click(model, f"modelo {item.modelo}")
        await self._poll(written)
        await self._loaded()
        text, chosen = await self._report()
        if _alnum(chosen) != _alnum(item.modelo):
            raise OrderPreparationError(f"O modelo escolhido na tela é '{chosen or 'não identificado'}', e não '{item.modelo}'.")
        found, wanted = find_cids(text), [_alnum(c) for c in item.cids]
        wrong = [c for c in found if c not in wanted]
        if wrong:
            raise OrderPreparationError(f"O modelo '{item.modelo}' traz um CID fora do documento: {', '.join(wrong)}.")
        missing = [c for c in item.cids if _alnum(c) not in found]
        if missing and (item.cids_modo != "qualquer" or len(missing) == len(item.cids)):
            raise OrderPreparationError(f"O modelo '{item.modelo}' não trouxe o CID esperado ({', '.join(item.cids)}).")
        if no_name := item.sem_procedimento(text):
            raise OrderPreparationError(f"Modelo '{item.modelo}': {no_name}. Só com isso o convênio aceita o relatório sozinho.")

        avisos, confirmar = [], []
        if before:
            avisos.append("Já existe relatório salvo hoje para esta paciente, no histórico à esquerda. Confira se não é o mesmo.")
        if re.search(r"_{3,}|\.{4,}|\[\s*\]", text):
            confirmar.append("O modelo tem espaço em branco. Complete antes de salvar.")
        return {
            "conteudo": text, "marcados": [item.modelo], "avisos": avisos, "confirmar": confirmar, "pedidos_hoje": before,
            "sessoes": find_sessions(text),
        }

    # ------------------------------------------------------------------ salvar e finalizar, só com a aprovação do dia

    async def _consult(self) -> tuple[str, ...] | None:
        """Prontuário, atendimento e data da consulta que está na tela."""
        header = _HEADER.search(await self._text())
        return header.groups() if header else None

    async def _screen(self, plan: OrderPlan) -> list[Any]:
        """A consulta aberta e tudo que está no pedido, para saber se algo mudou até a hora de salvar."""
        if plan.relatorio:
            return [await self._consult(), *await self._report()]
        obs = await self._visible(self.page.get_by_placeholder(re.compile(r"^Obs", re.I)), "campo Obs")
        return [await self._consult(), *await self._exam_form(await self._exam_panel(obs), obs)]

    async def sign(self, plan: OrderPlan, approval: DailyApproval) -> str:
        """Salva o pedido que `prepare` deixou na tela. Salvar assina com o certificado do médico.

        Devolve a chave do pedido no Prontuário, quando dá para saber. `OrderSavedError` quer dizer que o
        pedido foi salvo ou pode ter sido; qualquer outro erro, que nada foi salvo.
        """
        if not approval.covers(plan, self.today):
            raise OrderPreparationError("Este pedido não está na lista aprovada pelo médico.")
        (chave, confirmar, screen), self._ready = self._ready or ("", [], None), None  # cada preenchimento é salvo uma vez só
        if chave != plan.chave:
            raise OrderPreparationError("Este pedido não é o que está preenchido e conferido na tela.")
        if confirmar:
            raise OrderPreparationError(f"Falta uma pessoa conferir. {' '.join(confirmar)}")
        page, label = self.page, "Salvar Relatorio Medico" if plan.relatorio else "Salvar Exames"
        try:
            button = await self._find_text(label, f"botão {label}")
            if not screen[0] or await self._screen(plan) != screen:
                raise OrderPreparationError("A tela mudou depois da conferência.")
            if not await page.evaluate(_HOLD_PRINT):
                raise OrderPreparationError("A tela do iGUT mudou: não achei a parte que imprime o pedido.")
        except PlaywrightError as exc:
            raise OrderPreparationError("A tela do iGUT não respondeu na hora de salvar.") from exc

        sent: list[Any] = []

        def watch(request: Any) -> None:
            # O iGUT também guarda a consulta sozinho em consultas/edit; o relatório é o envio que leva o texto dele.
            report = re.search(r"/consultas/edit/\d+$", request.url) and "Relatoriosmedico" in (request.post_data or "")
            if request.method == "POST" and (report if plan.relatorio else re.search(r"/procedimentos/examesadd/\d+$", request.url)):
                sent.append(request)

        async def was_sent() -> bool:
            return bool(sent)

        async def printed() -> Any:
            return await page.evaluate("async () => window.__impresso && {ok: await window.__impresso}")

        page.on("request", watch)
        try:
            failed = None
            try:
                await self._click(button, label, released=label)
            except PlaywrightError as exc:
                failed = exc
            if not await self._poll(was_sent, 5):
                if failed:
                    raise OrderSavedError("Não deu para saber se o iGUT salvou o pedido. Veja no Prontuário.") from failed
                raise OrderPreparationError("O iGUT não aceitou salvar. Veja se há campo obrigatório em vermelho.")
            self._signed = tuple(screen[0])
            try:
                response = await asyncio.wait_for(sent[0].response(), 60)
                answer = json.loads(await response.text())
                signed, number = answer["assinado_digital"], str(answer["ultimo_id"])
            except (PlaywrightError, TimeoutError, AttributeError, ValueError, TypeError, KeyError) as exc:
                raise OrderSavedError("Mandei salvar, mas o iGUT não confirmou. Veja no Prontuário se o pedido está lá.") from exc
            await self._poll(printed, 5)
            if signed != "S":
                raise OrderSavedError("O iGUT salvou o pedido SEM a assinatura digital. Confira o certificado do médico.")
            return "" if plan.relatorio else f"EXAMES/{number}"
        finally:
            page.remove_listener("request", watch)
            try:
                await page.evaluate(_GIVE_PRINT)
            except PlaywrightError:
                pass  # a página já mudou, e com ela a função de imprimir voltou

    async def finish(self) -> None:
        """Finaliza o atendimento em que `sign` salvou."""
        try:
            if not self._signed or await self._consult() != self._signed:
                raise OrderPreparationError("a consulta na tela não é a do pedido salvo.")
            if self._signed[1] not in self._mine:
                raise OrderPreparationError("ele já estava aberto antes do programa. Confira e finalize.")
            await self._finish_screen()
        except (OrderPreparationError, PlaywrightError) as exc:
            raise OrderSavedError(f"O pedido foi salvo, mas o atendimento ficou aberto: {str(exc).splitlines()[0]}") from exc
        self._signed = None

    async def _finish_screen(self) -> None:
        """Finaliza a consulta que está na tela. Responde aos lembretes do iGUT sem emitir nem encaminhar nada."""
        answered: set[str] = set()

        async def closed() -> bool:
            notice, text = await self._notice()
            if not notice:
                return await self._consult() is None
            title = next((t for t in _REMINDERS if t not in answered and _alnum(text).startswith(_alnum(t))), "")
            if not title:
                await self._close_notices("Finalizar")
                return False
            answered.add(title)
            reply = _REMINDERS[title]
            await self._click(await self._find_text(reply, f"resposta '{reply}'", inside=notice), reply, released=reply)
            await notice.wait_for_element_state("hidden", timeout=5000)  # o aviso some aos poucos
            return False

        await self._click(await self._find_text("Finalizar", "botão Finalizar"), "Finalizar", released="Finalizar")
        if not await self._poll(closed, self.timeout_ms / 250, every=0.5):
            raise OrderPreparationError("o iGUT não confirmou que finalizou.")
