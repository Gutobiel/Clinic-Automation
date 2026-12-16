"""Executa o cancelamento da guia duplicada 94485190 no Benner WES."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")
from dotenv import load_dotenv

load_dotenv("tenants/nova-gesta/.env", override=True)

from diag_print import login_benner

OUT = Path("screenshots/diag_amhp")
OUT.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def benner_ctx():
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser, context, page = await login_benner(pw)
        try:
            yield context, page
        finally:
            await browser.close()


async def goto_cancel_list(benner):
    await benner.locator("a", has_text="SP-SADT").first.click()
    await benner.wait_for_timeout(1800)
    links = await benner.evaluate(
        """() => [...document.querySelectorAll('a')].map(a => ({
            text: (a.innerText||'').trim(), href: (a.getAttribute('href')||'')
        })).filter(x => x.text.trim() === 'Cancelamento')"""
    )
    await benner.goto(
        "https://credenciadosaude.caixa.gov.br/" + links[0]["href"],
        wait_until="commit",
        timeout=90000,
    )
    await benner.wait_for_timeout(8000)


async def main():
    auth = os.getenv("DIAG_AUTH", "94485190")
    async with benner_ctx() as (context, benner):
        dialogs: list[str] = []

        async def on_dialog(d):
            dialogs.append(d.message)
            print("DIALOG:", d.message)
            await d.accept()

        benner.on("dialog", lambda d: asyncio.ensure_future(on_dialog(d)))

        await goto_cancel_list(benner)
        inp = benner.locator("input[name=srch]")
        await inp.fill(auth)
        await inp.press("Enter")
        await benner.wait_for_timeout(8000)

        link = await benner.evaluate(
            """(auth) => {
                const tr = [...document.querySelectorAll('tr')].find(tr => {
                    const tds = [...tr.querySelectorAll(':scope > td')];
                    return tds.map(td => (td.innerText||'').trim()).includes(auth);
                });
                return tr ? tr.querySelector('a')?.getAttribute('href') : null;
            }""",
            auth,
        )
        if not link:
            print("Guia não encontrada na lista de cancelamento.")
            return
        await benner.goto(
            "https://credenciadosaude.caixa.gov.br/" + link,
            wait_until="commit",
            timeout=60000,
        )
        await benner.wait_for_timeout(5000)

        print("Clicando 'Cancelar Autorização'...")
        await benner.get_by_role("link", name="Cancelar Autorização", exact=True).first.click()
        await benner.wait_for_timeout(10000)
        body = await benner.locator("body").inner_text()
        print("URL:", benner.url[:150])
        print("BODY APOS CANCELAR:\n", body[:2500])
        await benner.screenshot(path=str(OUT / "47_cancelado.png"), full_page=True)
        print("DIALOGS:", dialogs)

        # verifica se sumiu da lista de cancelamento
        await goto_cancel_list(benner)
        inp = benner.locator("input[name=srch]")
        await inp.fill(auth)
        await inp.press("Enter")
        await benner.wait_for_timeout(8000)
        body = await benner.locator("body").inner_text()
        tail = body[-800:]
        print("\nVERIFICACAO (tail):\n", tail)
        print("\nAinda na lista?", f"Aberta-Autorizada" in body and auth in tail)


if __name__ == "__main__":
    asyncio.run(main())
