"""Grava no cadastro da paciente, no iGUT, a carteirinha que o convênio acabou de reconhecer.

É a tela "Editar" do cadastro, a mesma que a recepção usa. Ela regrava o cadastro inteiro, então o programa confere antes que a
tela carregou os dados desta paciente e, depois, que só a carteirinha mudou. Número que alguém digitou nunca é trocado.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from core.domain.medical_order_catalog import normalize_text

_PACIENTE = """async id => {
    const answer = await fetch('/pacientes/dados/' + id, {cache: 'no-store'});
    if (!answer.ok || answer.url.includes('/usuarios/login')) return null;
    try { return (await answer.json()).Paciente || null; } catch { return null; }
}"""
# O que a tela mostra, comparado com o cadastro: campos "<nome>EditProntuario".
_TELA = """([dados, ocupado]) => {
    const campo = id => document.getElementById(id + 'EditProntuario');
    const so = v => String(v ?? '').normalize('NFD').replace(/[^a-z0-9]/gi, '').toUpperCase();
    const convenio = campo('convenio');
    const diferentes = Object.keys(dados).filter(k => {
        const e = campo(k);
        return e && ['INPUT', 'TEXTAREA'].includes(e.tagName) && !['checkbox', 'radio', 'file'].includes(e.type) && so(dados[k]) && so(e.value) !== so(dados[k]);
    });
    return {id: (campo('id') || {}).value || '', diferentes, aberta: !!(campo('carteira') || {}).offsetParent, livre: !window.jQuery || window.jQuery.active <= ocupado,
            convenio: convenio && convenio.selectedOptions[0] ? convenio.selectedOptions[0].text.trim() : ''};
}"""
_VOLATEIS = {"modified", "modificado", "updated", "atualizado", "datamodificacao"}


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


async def save_card(page: Any, patient_id: str, insurance: str, number: str) -> tuple[bool, str]:
    """(gravou ou já estava, o que dizer). Na dúvida não grava e diz por quê."""
    not_saved = f"A guia saiu, mas não gravei no cadastro a carteirinha lida na foto (final {number[-4:]}): "
    before = await page.evaluate(_PACIENTE, patient_id) if str(patient_id).isdigit() else None
    if not before or str(before.get("id")) != str(patient_id):
        return False, not_saved + "o iGUT não mostrou o cadastro. Digite à mão."
    if _digits(before.get("numerocarteiraconvenio")):
        same = _digits(before["numerocarteiraconvenio"]) == number
        return same, "O cadastro já tem esta carteirinha." if same else not_saved + "o cadastro tem outro número. Confira qual vale."

    # No iGUT real o contador do jQuery nunca volta a zero (parado em 4 ou 5 com a tela quieta, 30/12/2026): vale o de antes de abrir a tela.
    busy = await page.evaluate("() => window.jQuery ? window.jQuery.active : 0")
    cookie = await page.evaluate("() => (document.cookie.match(/(?:^|; )paciente_id=([^;]*)/) || [])[1] ?? null")
    try:
        await page.evaluate(
            "id => { const e = document.getElementById('idEditProntuario'); if (e) e.value = ''; carregarDadosPaciente(id); }",  # ela mesma abre a tela
            patient_id,
        )
        shown: dict[str, Any] = {}
        for _ in range(40):
            await asyncio.sleep(0.25)
            shown = await page.evaluate(_TELA, [before, busy])
            if str(shown["id"]) == str(patient_id) and shown["livre"] and shown["aberta"] and not shown["diferentes"]:
                break
        else:
            return False, not_saved + "a tela do cadastro não carregou todos os dados. Digite à mão."
        if normalize_text(shown["convenio"]) != normalize_text(insurance):
            return False, not_saved + f"o cadastro está com o convênio {shown['convenio'] or 'em branco'}, e o atendimento é {insurance}. Confira."
        await page.locator("#carteiraEditProntuario").fill(number)
        async with page.expect_response(lambda r: "pacientes/editarprontuario" in r.url, timeout=15_000) as answer:
            await page.evaluate("() => { salvarEditProntuario(); }")
        reply = (await (await answer.value).text()).strip()
        if reply:
            why = "os primeiros dígitos não são os deste convênio no iGUT" if reply == "ERRONUMINICOCONV" else re.sub(r"<[^>]+>", " ", reply)[:120]
            return False, not_saved + f"o iGUT recusou ({why}). Confira."
    finally:
        # A tela troca a "paciente atual" do iGUT: volta para a que estava, para o próximo passo não abrir a pessoa errada.
        await page.evaluate(
            """old => { const m = $('#myModalEditProntuario'); if (m.hasClass('in') || m.hasClass('show')) m.modal('hide');
                document.cookie = old === null ? 'paciente_id=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT' : 'paciente_id=' + old + '; path=/'; }""",
            cookie,
        )
    after = await page.evaluate(_PACIENTE, patient_id) or {}
    changed = [k for k in before if k.lower() not in _VOLATEIS and k != "numerocarteiraconvenio" and (before.get(k) or "") != (after.get(k) or "")]
    if _digits(after.get("numerocarteiraconvenio")) != number:
        return False, not_saved + "o iGUT não guardou. Digite à mão."
    if changed:
        return False, f"Gravei a carteirinha (final {number[-4:]}), mas o cadastro mudou também em: {', '.join(changed)}. Confira."
    return True, f"Carteirinha lida na foto (final {number[-4:]}) gravada no cadastro."
