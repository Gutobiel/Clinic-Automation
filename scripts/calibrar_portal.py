r"""Calibra um portal de convênio: abre o navegador, permite login manual e
salva screenshot, HTML, storage_state e trace do Playwright.

Uso típico (headed, para o operador fazer login e navegar até o formulário):

    .\.venv\Scripts\python.exe scripts\calibrar_portal.py ^
        --portal saude_caixa ^
        --url "https://credenciadosaude.caixa.gov.br/pagemain.aspx" ^
        --browser firefox

Ao terminar a navegação, pressione ENTER no terminal. Os artefatos ficam em
`data/calibracao/<portal>/<timestamp>/`.

O script NÃO usa credenciais e NÃO clica em nada por conta própria: ele apenas
observa. É a etapa necessária para trocar o fluxo semântico por seletores
determinísticos no Playwright.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]


async def _capture(context, out_dir: Path) -> None:
    for index, page in enumerate(context.pages, start=1):
        suffix = "" if index == 1 else f"_{index}"
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except Exception:
            pass
        try:
            await page.screenshot(path=str(out_dir / f"screenshot{suffix}.png"), full_page=True)
        except Exception as exc:
            print(f"  [aviso] screenshot da aba {index} falhou: {exc}")
        try:
            html = await page.content()
            (out_dir / f"page{suffix}.html").write_text(html, encoding="utf-8")
        except Exception as exc:
            print(f"  [aviso] HTML da aba {index} falhou: {exc}")
        try:
            (out_dir / f"url{suffix}.txt").write_text(page.url, encoding="utf-8")
            print(f"  aba {index}: {page.url}")
        except Exception:
            pass


async def main() -> None:
    parser = argparse.ArgumentParser(description="Captura DOM/trace de um portal para calibrar seletores.")
    parser.add_argument("--portal", required=True, help="Chave do portal (ex.: saude_caixa, plan_assiste, amil).")
    parser.add_argument("--url", required=True, help="URL inicial do portal.")
    parser.add_argument("--browser", choices=["chromium", "firefox", "webkit"], default="chromium")
    parser.add_argument("--state", default="", help="Caminho opcional de storage_state.json para reutilizar sessão.")
    parser.add_argument("--wait-seconds", type=int, default=30, help="Espera em modo headless antes de capturar.")
    parser.add_argument("--headless", action="store_true", help="Executa sem interface (padrão: headed).")
    parser.add_argument("--out-dir", default="", help="Diretório de saída (padrão: data/calibracao/<portal>/<timestamp>).")
    args = parser.parse_args()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) if args.out_dir else ROOT / "data" / "calibracao" / args.portal / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 78)
    print(f"  CALIBRAÇÃO DE PORTAL: {args.portal}")
    print(f"  URL: {args.url}")
    print(f"  Saída: {out_dir}")
    print("=" * 78)

    async with async_playwright() as pw:
        browser_type = getattr(pw, args.browser)
        browser = await browser_type.launch(headless=args.headless)
        context_kwargs = {"viewport": {"width": 1366, "height": 900}, "accept_downloads": True}
        if args.state:
            context_kwargs["storage_state"] = args.state
        context = await browser.new_context(**context_kwargs)

        await context.tracing.start(screenshots=True, snapshots=True, sources=True)
        page = await context.new_page()
        await page.goto(args.url, wait_until="domcontentloaded", timeout=45_000)

        if args.headless:
            print(f"Aguardando {args.wait_seconds}s para a página carregar...")
            await asyncio.sleep(args.wait_seconds)
        else:
            print("Faça o login e navegue até o formulário que deseja calibrar.")
            print("Quando terminar, volte ao terminal e pressione ENTER para capturar...")
            await asyncio.to_thread(input)

        await _capture(context, out_dir)
        await context.tracing.stop(path=str(out_dir / "trace.zip"))
        try:
            await context.storage_state(path=str(out_dir / "storage_state.json"))
        except Exception as exc:
            print(f"  [aviso] storage_state não salvo: {exc}")
        await browser.close()

    print("-" * 78)
    print(f"  Captura concluída em: {out_dir}")
    print("  Arquivos: screenshot*.png, page*.html, url*.txt, trace.zip, storage_state.json")
    print("  Abra o trace com: .\\.venv\\Scripts\\playwright.exe show-trace <trace.zip>")
    print("=" * 78)


if __name__ == "__main__":
    asyncio.run(main())
