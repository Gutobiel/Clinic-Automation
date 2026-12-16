"""Calibração do iGUT conectando ao Chrome real já aberto pelo usuário.

Como funciona:
1. Este script abre o Chrome com --remote-debugging-port=9222
2. VOCE faz o login normalmente (incluindo o Cloudflare)
3. Pressiona ENTER aqui
4. O script se conecta via CDP e captura todas as telas automaticamente

Uso:
    .venv\Scripts\python.exe scripts\calibrar_igut_cdp.py
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / "tenants" / "nova-gesta" / ".env", override=True)

OUT_DIR    = ROOT / "data" / "calibracao" / "igut" / datetime.now().strftime("%Y%m%d_%H%M%S")
OUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL   = os.getenv("IGUT_WEB_URL",  "https://novagesta.igutclinicas.com.br")
USERNAME   = os.getenv("IGUT_WEB_USER", "")
PASSWORD   = os.getenv("IGUT_WEB_PASS", "")
STATE_FILE = ROOT / "storage_state" / "nova-gesta_igut.json"

CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
DEBUG_PORT = 9222

step = 0


async def snap(page, name: str) -> None:
    global step
    step += 1
    slug = f"{step:02d}_{name}"
    try:
        await page.wait_for_load_state("networkidle", timeout=5_000)
    except Exception:
        try:
            await page.wait_for_load_state("load", timeout=5_000)
        except Exception:
            pass
    try:
        await page.screenshot(path=str(OUT_DIR / f"{slug}.png"), full_page=True)
    except Exception as e:
        print(f"  [warn] screenshot {slug}: {e}")
    try:
        html = await page.content()
        (OUT_DIR / f"{slug}.html").write_text(html, encoding="utf-8")
    except Exception as e:
        print(f"  [warn] html {slug}: {e}")
    print(f"  [{slug}] {page.url}")


async def capture_inputs(page, filename: str) -> int:
    """Captura todos os inputs visíveis com seus ids, names, labels e placeholders."""
    inputs = await page.locator("input:visible, select:visible, textarea:visible").all()
    lines = []
    for inp in inputs:
        try:
            tag   = await inp.evaluate("el => el.tagName")
            id_   = await inp.get_attribute("id") or ""
            name  = await inp.get_attribute("name") or ""
            type_ = await inp.get_attribute("type") or ""
            ph    = await inp.get_attribute("placeholder") or ""
            val   = await inp.input_value() if type_ not in ("file", "password") else "***"
            label = await inp.evaluate(
                "el => { const lbl = document.querySelector(`label[for='${el.id}']`); "
                "return lbl ? lbl.innerText.trim() : ''; }"
            )
            lines.append(
                f"  {tag:10} id={id_!r:35} name={name!r:35} "
                f"type={type_!r:12} placeholder={ph!r:30} label={label!r:30} value={val!r}"
            )
        except Exception:
            pass
    if lines:
        (OUT_DIR / filename).write_text("\n".join(lines), encoding="utf-8")
    return len(lines)


async def try_click(page, selectors: list[str], label: str) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count():
                await loc.click(timeout=6_000)
                print(f"  -> clicou: {label}")
                return True
        except Exception:
            pass
    return False


async def main() -> None:
    from playwright.async_api import async_playwright

    # Pasta de perfil temporária para não sujar o perfil do usuário
    profile_dir = Path(tempfile.mkdtemp(prefix="igut_calib_"))

    print("=" * 65)
    print("  CALIBRACAO iGUT via CDP (Chrome real)")
    print(f"  URL: {BASE_URL}")
    print(f"  Saida: {OUT_DIR}")
    print("=" * 65)

    # Abre o Chrome real com remote debugging
    chrome_args = [
        CHROME_EXE,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        BASE_URL,
    ]
    print(f"\n[1] Abrindo Chrome real na porta {DEBUG_PORT}...")
    proc = subprocess.Popen(chrome_args)

    print()
    print("  +----------------------------------------------------------+")
    print("  | Chrome abriu com o iGUT.                                 |")
    print("  | 1. Preencha usuario e senha (ja estao preenchidos?)      |")
    print("  | 2. Clique no captcha se aparecer                         |")
    print("  | 3. Clique em 'Entrar no Sistema'                         |")
    print("  | 4. Quando a agenda carregar, volte AQUI e pressione ENTER|")
    print("  +----------------------------------------------------------+")
    input("\n  ENTER apos fazer login e ver a agenda... ")
    print()

    async with async_playwright() as pw:
        # Conecta ao Chrome já aberto via CDP
        browser = await pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        context = browser.contexts[0]
        pages = context.pages
        # Pega a aba que está no iGUT
        page = next(
            (p for p in pages if "igutclinicas" in p.url),
            pages[0] if pages else await context.new_page()
        )

        print(f"  Conectado! Pagina atual: {page.url}")
        await snap(page, "pos_login")

        if "/usuarios/login" in page.url:
            print("[ERRO] Ainda na pagina de login. Nao foi possivel conectar apos o login.")
            proc.terminate()
            return

        # 3. Agenda
        print("[2] Capturando agenda/painel...")
        await snap(page, "agenda")

        # 4. Primeiro agendamento
        print("[3] Tentando abrir um agendamento automaticamente...")
        appt_selectors = [
            "table tbody tr td a",
            "a[href*='/consultas/']",
            "a[href*='consulta']",
            ".agenda-item a",
        ]
        opened = False
        for sel in appt_selectors:
            try:
                loc = page.locator(sel).first
                if await loc.count():
                    href = await loc.get_attribute("href") or ""
                    print(f"  -> abrindo: {href}")
                    await loc.click(timeout=6_000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=8_000)
                    except Exception:
                        pass
                    await snap(page, "detalhe_agendamento")
                    opened = True
                    break
            except Exception:
                pass

        if not opened:
            print("  Clique em qualquer consulta na agenda e pressione ENTER.")
            input("  ENTER apos abrir um agendamento... ")
            await snap(page, "detalhe_agendamento_manual")

        # 5. Carteirinha
        print("[4] Tentando aba Carteirinha...")
        ok = await try_click(page, [
            "a:has-text('Carteirinha')", "button:has-text('Carteirinha')",
            ".nav-tabs a:has-text('Carteirinha')", "li:has-text('Carteirinha') a",
        ], "Carteirinha")
        if ok:
            await snap(page, "carteirinha")

        # 6. Codigos e Guia
        print("[5] Tentando 'Codigos e Guia'...")
        ok = await try_click(page, [
            "button:has-text('Codigos e Guia')", "a:has-text('Codigos e Guia')",
            "button:has-text('digos')", "a:has-text('digos')",
            "[href*='codigos']", "[data-toggle*='guia']",
        ], "Codigos e Guia")
        if ok:
            await snap(page, "codigos_e_guia")
            n = await capture_inputs(page, "codigos_guia_inputs.txt")
            print(f"  -> {n} campos capturados em codigos_guia_inputs.txt")
        else:
            print("  Clique em 'Codigos e Guia' no Chrome e pressione ENTER.")
            input("  ENTER apos abrir o modal... ")
            await snap(page, "codigos_e_guia_manual")
            n = await capture_inputs(page, "codigos_guia_inputs.txt")
            print(f"  -> {n} campos capturados")

        # 7. Fecha modal e abre Enviar Arquivo
        print("[6] Tentando 'Enviar arquivo'...")
        await try_click(page, [
            "button:has-text('Fechar')", "button:has-text('Cancelar')",
            ".modal .close", "[aria-label='Close']", ".btn-close",
        ], "fechar modal")
        await asyncio.sleep(0.5)

        ok = await try_click(page, [
            "button:has-text('Enviar arquivo')", "a:has-text('Enviar arquivo')",
            "button:has-text('Enviar Arquivo')", "[href*='arquivo']",
        ], "Enviar arquivo")
        if ok:
            await snap(page, "enviar_arquivo")
            n = await capture_inputs(page, "enviar_arquivo_inputs.txt")
            print(f"  -> {n} campos capturados em enviar_arquivo_inputs.txt")
        else:
            print("  Clique em 'Enviar arquivo' no Chrome e pressione ENTER.")
            input("  ENTER apos abrir o modal... ")
            await snap(page, "enviar_arquivo_manual")
            n = await capture_inputs(page, "enviar_arquivo_inputs.txt")
            print(f"  -> {n} campos capturados")

        # 8. Salva storage_state e encerra
        print("\n[7] Salvando sessao...")
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            await context.storage_state(path=str(STATE_FILE))
            print(f"  -> storage_state salvo em {STATE_FILE}")
        except Exception as e:
            print(f"  [warn] storage_state: {e}")

        await browser.close()

    proc.terminate()

    arquivos = sorted(OUT_DIR.iterdir())
    print("\n" + "=" * 65)
    print(f"  CONCLUIDO — {len(arquivos)} arquivos em:")
    print(f"  {OUT_DIR}")
    print("=" * 65)
    for f in arquivos:
        print(f"    {f.name}  ({f.stat().st_size:,} bytes)")


if __name__ == "__main__":
    asyncio.run(main())
