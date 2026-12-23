"""Preenche o pedido médico na tela do iGUT e para antes de salvar.

"Salvar Exames" e "Salvar Relatorio Medico" assinam o pedido com o certificado
do médico logado. Por isso este módulo NÃO clica em salvar nem em finalizar:
quem confere e assina é o médico, na mesma janela.

Os elementos são achados pelo texto visto no vídeo de 23/12/2026. Se algo não
aparecer ou não bater, levanta `OrderPreparationError` em vez de chutar.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date
from typing import Any

from core.domain.medical_order_catalog import OrderPlan
from core.domain.medical_order_policy import normalize_text


class OrderPreparationError(RuntimeError):
    """O pedido não pôde ser preparado com segurança."""


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _alnum(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", normalize_text(value))


def dedupe_cids(obs: str) -> str:
    """'CID: Z01.4 CID: Z01.4' -> 'CID: Z01.4' (mantém CIDs diferentes)."""
    seen: set[str] = set()

    def keep(match: re.Match[str]) -> str:
        cid = match.group(1).upper()
        if cid in seen:
            return ""
        seen.add(cid)
        return match.group(0)

    return re.sub(r"[ \t]{2,}", " ", re.sub(r"CID:?\s*([A-Z]\d{2}(?:\.\d)?)", keep, obs, flags=re.I)).strip()


def same_doctor(logged: str, expected: str) -> bool:
    """O topo do iGUT mostra 'MARCONDES.JUNIOR'; a agenda traz o nome completo."""
    tokens = re.findall(r"[A-Z]+", normalize_text(logged))
    names = re.findall(r"[A-Z]+", normalize_text(expected))
    return len(tokens) >= 2 and all(t in names for t in tokens) and tokens[0] == names[0]


class IgutOrderAssistant:
    def __init__(self, page: Any, *, timeout_ms: int = 15_000, today: date | None = None) -> None:
        self.page = page
        self.timeout_ms = timeout_ms
        self.today = today or date.today()

    async def _visible(self, locator: Any, what: str) -> Any:
        target = locator.filter(visible=True).first
        try:
            await target.wait_for(state="visible", timeout=self.timeout_ms)
        except Exception as exc:
            raise OrderPreparationError(f"Não encontrei na tela: {what}.") from exc
        return target

    async def _find_text(self, name: str, what: str) -> Any:
        """Elemento cujo texto é exatamente `name`, sem ligar para acento, caixa ou espaços."""
        wanted = _alnum(name)
        for _ in range(max(1, self.timeout_ms // 250)):
            handle = await self.page.evaluate_handle(
                """(wanted) => {
                    const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '')
                        .toUpperCase().replace(/[^A-Z0-9]/g, '');
                    const all = [...document.querySelectorAll('a, li, label, button, span, div, td')];
                    return all.filter(e => e.offsetParent && norm(e.textContent) === wanted).pop() || null;
                }""",
                wanted,
            )
            element = handle.as_element()
            if element:
                return element
            await asyncio.sleep(0.25)
        raise OrderPreparationError(f"Não encontrei na tela: {what}.")

    async def _find_checkbox(self, name: str) -> Any:
        """Caixinha cujo rótulo é exatamente `name` (há abas e subgrupos com o mesmo nome)."""
        for _ in range(max(1, self.timeout_ms // 250)):
            handle = await self.page.evaluate_handle(
                """(wanted) => {
                    const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '')
                        .toUpperCase().replace(/[^A-Z0-9]/g, '');
                    const hits = [...document.querySelectorAll('input[type=checkbox]')].filter(c => {
                        for (let n = c.parentElement; n && n !== document.body; n = n.parentElement) {
                            if (n.querySelectorAll('input[type=checkbox]').length > 1) return false;
                            if (n.offsetParent && norm(n.textContent) === wanted) return true;
                        }
                        return false;
                    });
                    return hits.length === 1 ? hits[0] : null;
                }""",
                _alnum(name),
            )
            element = handle.as_element()
            if element:
                return element
            await asyncio.sleep(0.25)
        raise OrderPreparationError(f"Não encontrei (ou achei repetido) o exame {name}.")

    async def logged_doctor(self) -> str:
        """Nome do login no topo da página, no formato NOME.SOBRENOME."""
        return await self.page.evaluate(
            """() => {
                for (const e of document.querySelectorAll('body *')) {
                    const t = (e.children.length ? '' : e.textContent || '').trim();
                    if (e.offsetParent && e.getBoundingClientRect().top < 60 && /^[A-ZÀ-Ü]+(\\.[A-ZÀ-Ü]+)+$/i.test(t)) return t;
                }
                return '';
            }"""
        )

    async def prepare(self, plan: OrderPlan, *, unidade: str) -> dict[str, Any]:
        """Deixa o pedido preenchido na tela, sem salvar. Retorna o que foi conferido."""
        patient = plan.appointment.get("patient") or {}
        logged = await self.logged_doctor()
        if not same_doctor(logged, plan.medico):
            raise OrderPreparationError(
                f"O login é '{logged or 'não identificado'}', mas este pedido é de {plan.medico}. Entre com o login certo."
            )
        await self._open_consultation(patient, unidade)
        if plan.relatorio:
            preview = await self._fill_report(plan)
        else:
            preview = await self._fill_exams(plan)
        return {"medico_logado": logged, "conteudo": preview}

    async def _open_consultation(self, patient: dict[str, Any], unidade: str) -> None:
        cpf = _digits(patient.get("cpf"))
        name = str(patient.get("name") or "").strip()
        if len(cpf) != 11:
            raise OrderPreparationError("Paciente sem CPF na agenda; não dá para confirmar a pessoa certa.")

        page = self.page
        await (await self._find_text("Emergência", "menu Emergência")).click()
        search = await self._visible(page.get_by_placeholder(re.compile("Buscar paciente", re.I)), "Buscar paciente")
        await search.click()
        await search.press_sequentially(name, delay=30)

        # O CPF aparece na sugestão; sem CPF igual, não abre.
        cpf_re = re.compile(rf"{cpf[:3]}\.?{cpf[3:6]}\.?{cpf[6:9]}-?{cpf[9:]}")
        option = page.locator("li, a").filter(has_text=cpf_re)
        await (await self._visible(option, "paciente com o CPF da agenda")).click()

        consult = page.locator("a, button").filter(has_text=re.compile(r"^\s*Consulta\s*$"))
        await (await self._visible(consult, "botão Consulta na ficha")).click()

        unit = await self._visible(
            page.locator("select").filter(has=page.locator("option", has_text=unidade)), f"unidade {unidade}"
        )
        value = await unit.evaluate(
            "(s, u) => [...s.options].find(o => o.text.toUpperCase().includes(u.toUpperCase()))?.value", unidade
        )
        await unit.select_option(value)
        await (await self._visible(page.get_by_role("button", name=re.compile(r"^\s*Enviar\s*$", re.I)), "botão Enviar")).click()

        exams_tab = page.locator("a, button").filter(has_text=re.compile(r"^\s*Exames\s*$"))
        resume = page.locator("a, button").filter(has_text=re.compile(r"^\s*Continuar Consulta\s*$", re.I))
        for _ in range(self.timeout_ms // 250):
            if await resume.filter(visible=True).count():
                await resume.filter(visible=True).first.click()
                break
            if await exams_tab.filter(visible=True).count():
                break
            await asyncio.sleep(0.25)
        await self._visible(exams_tab, "consulta aberta")

        header = await page.locator("body").inner_text()
        if _alnum(name) not in _alnum(header):
            raise OrderPreparationError("A consulta aberta não é da paciente esperada.")
        opened = re.search(r"Atendimento:\s*\d+\s*Data:\s*(\d{2}/\d{2}/\d{4})", header)
        if not opened or opened.group(1) != self.today.strftime("%d/%m/%Y"):
            raise OrderPreparationError(
                f"A consulta aberta é de {opened.group(1) if opened else 'data desconhecida'}, não de hoje. "
                "Finalize ou confira a consulta antiga antes."
            )

    async def _fill_exams(self, plan: OrderPlan) -> str:
        page = self.page
        await (await self._visible(
            page.locator("a, button").filter(has_text=re.compile(r"^\s*Exames\s*$")), "aba Exames"
        )).click()
        obs = await self._visible(page.get_by_placeholder(re.compile(r"^Obs", re.I)), "campo Obs")

        insurance = str((plan.appointment.get("insurance") or {}).get("name") or "")
        selects = await page.evaluate(
            "() => [...document.querySelectorAll('select')].filter(s => s.offsetParent)"
            ".map(s => s.selectedOptions[0]?.text.trim() || '')"
        )
        chosen = [_alnum(s) for s in selects if s]
        if "ELETIVA" not in chosen:
            raise OrderPreparationError("O caráter do atendimento não está como ELETIVA.")
        if insurance and _alnum(insurance) not in chosen:
            raise OrderPreparationError(f"O convênio da tela não é o da agenda ({insurance}).")

        if (await obs.input_value()).strip() or await page.locator("input[type=checkbox]:checked").filter(visible=True).count():
            raise OrderPreparationError("Já existe um pedido começado nesta consulta. Confira antes.")

        for item in plan.exames:
            await (await self._find_text(item.grupo, f"grupo {item.grupo}")).click()
            await (await self._find_text(item.subgrupo, f"subgrupo {item.subgrupo}")).click()
            for exam in item.marcar or ["Selecionar/Desmarcar Todos"]:
                box = await self._find_checkbox(exam)
                if not await box.is_checked():
                    await box.click()
                if not await box.is_checked():
                    raise OrderPreparationError(f"O exame {exam} não ficou marcado.")

        await asyncio.sleep(0.4)
        text = dedupe_cids(await obs.input_value())
        await obs.fill(text)
        extra = [c for c in plan.cids if _alnum(c) not in _alnum(text)]
        if extra:
            fields = page.get_by_placeholder("CID-10").filter(visible=True)
            if await fields.count() < len(extra):
                raise OrderPreparationError(f"Faltou CID no pedido: {', '.join(extra)}.")
            for index, cid in enumerate(extra):
                await fields.nth(index).fill(cid)
        found = {_alnum(c) for c in re.findall(r"[A-Z]\d{2}(?:\.\d)?", text, flags=re.I)}
        wrong = found - {_alnum(c) for c in plan.cids}
        if wrong:
            raise OrderPreparationError(f"Apareceu um CID diferente do documento: {', '.join(sorted(wrong))}.")
        return text or f"CID-10: {', '.join(extra)}"

    async def _fill_report(self, plan: OrderPlan) -> str:
        page, item = self.page, plan.relatorio
        assert item is not None
        await (await self._visible(
            page.locator("a, button").filter(has_text=re.compile(r"^\s*Relat[oó]rio\s*$", re.I)), "aba Relatorio"
        )).click()
        editor = page.frame_locator("iframe.cke_wysiwyg_frame:visible").locator("body")
        try:
            await editor.wait_for(timeout=self.timeout_ms)
        except Exception as exc:
            raise OrderPreparationError("Não encontrei o editor do relatório.") from exc
        if (await editor.inner_text()).strip():
            raise OrderPreparationError("Já existe um relatório começado nesta consulta. Confira antes.")

        search = await self._visible(page.get_by_placeholder(re.compile("Filtre e escolha", re.I)), "filtro de modelos")
        await search.click()
        await search.press_sequentially(item.filtro, delay=30)
        await (await self._find_text(item.modelo, f"modelo {item.modelo}")).click()

        text = ""
        for _ in range(self.timeout_ms // 250):
            text = (await editor.inner_text()).strip()
            if text:
                break
            await asyncio.sleep(0.25)
        present = [c for c in item.cids if _alnum(c) in _alnum(text)]
        ok = bool(present) if item.cids_modo == "qualquer" else len(present) == len(item.cids)
        if not ok:
            raise OrderPreparationError(f"O modelo '{item.modelo}' não trouxe o CID esperado ({', '.join(item.cids)}).")
        return text
