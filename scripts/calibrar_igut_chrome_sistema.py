"""Calibração do iGUT usando o Chrome/Edge instalado no sistema.

Usa o executável real do Chrome ou Edge (não o Playwright bundled),
o que costuma passar pelo Cloudflare Turnstile sem mostrar captcha.

Uso:
    .venv\Scripts\python.exe scripts\calibrar_igut_chrome_sistema.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / "tenants" / "nova-gesta" / ".env", override=True)

OUT_DIR = ROOT / "data" / "calibracao" / "igut" / datetime.now().strftime("%Y%m%d_%H%M%S")
OUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL  = os.getenv("IGUT_WEB_URL",  "https://novagesta.igutclinicas.com.br")
USERNAME  = os.getenv("IGUT_WEB_USER", "")
PASSWORD  = os.getenv("IGUT_WEB_PASS", "")
STATE_FILE = ROOT / "storage_state" / "nova-gesta_igut.json"

# Caminhos comuns do Chrome/Edge no Windows
CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]

step = 0

def find_browser() -> str | None:
    for p in CHROME_PATHS:
        if Path(p).exists():
            return p
    return None


async def snap(page, name: str) -> None:
    global step
    step += 1
    slug = f"{step:02d}_{name}"
    for attempt in range(2):
        try:
            await page.wait_for_load_state("networkidle", timeout=5_000)
            break
        except Exception:
            try:
                await page.wait_for_load_state("load", timeout=5_000)
                break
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
    print(f"  [nao encontrado] {label}")
    return False


async def capture_inputs(page, filename: str) -> int:
    inputs = await page.locator("input:visible, select:visible, textarea:visible").all()
    lines = []
    for inp in inputs:
        try:
            tag   = await inp.evaluate("el => el.tagName")
            id_   = await inp.get_attribute("id") or ""
            name  = await inp.get_attribute("name") or ""
            type_ = await inp.get_attribute("type") or ""
            ph    = await inp.get_attribute("placeholder") or ""
            label = await inp.evaluate(
                "el => { const lbl = document.querySelector(`label[for='${el.id}']`); return lbl ? lbl.innerText.trim() : ''; }"
            )
            lines.append(f"  {tag} id={id_!r} name={name!r} type={type_!r} placeholder={ph!r} label={label!r}")
        except Exception:
            pass
    if lines:
        (OUT_DIR / filename).write_text("\n".join(lines), encoding="utf-8")
    return len(lines)


async def main() -> None:
    from playwright.async_api import async_playwright

    browser_exe = find_browser()

    print("=" * 65)
    print(f"  CALIBRACAO iGUT (Chrome/Edge do sistema)")
    print(f"  URL: {BASE_URL}")
    print(f"  Usuario: {USERNAME}")
    print(f"  Browser: {browser_exe or 'Playwright Chromium (fallback)'}")
    print(f"  Saida: {OUT_DIR}")
    print("=" * 65)

    async with async_playwright() as pw:
        launch_kwargs: dict = {"headless": False, "slow_mo": 350}
        if browser_exe:
            launch_kwargs["executable_path"] = browser_exe
            # Passa args para evitar deteccao de automacao
            launch_kwargs["args"] = [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ]
        browser = await pw.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        await context.tracing.start(screenshots=True, snapshots=True)
        page = await context.new_page()

        # Remove o webdriver flag que o Cloudflare detecta
        await page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        # 1. Abre iGUT
        print("\n[1] Abrindo iGUT...")
        await page.goto(BASE_URL, wait_until="domcontentloaded", timeout=30_000)
        await snap(page, "home")

        # 2. Preenche login
        login_sel = "input[placeholder='usuario'], input[name='username'], input[id*='username']"
        pass_sel  = "input[type='password']"
        btn_sel   = "button:has-text('Entrar no Sistema'), button[type='submit']"

        if await page.locator(login_sel).count():
            print("[2] Preenchendo login...")
            await page.fill(login_sel, USERNAME, timeout=8_000)
            await page.fill(pass_sel, PASSWORD, timeout=8_000)
            await snap(page, "login_preenchido")

            print()
            print("  +----------------------------------------------------+")
            print("  | AGUARDANDO VOCE:                                   |")
            print("  | 1. Clique em 'Confirme que e humano' (se aparecer) |")
            print("  | 2. Clique em 'Entrar no Sistema'                   |")
            print("  | 3. Volte AQUI e pressione ENTER                    |")
            print("  +----------------------------------------------------+")
            input("  ENTER para continuar depois do login... ")
            print()

            try:
                await page.wait_for_url(
                    lambda url: "/usuarios/login" not in url, timeout=30_000
                )
            except Exception:
                pass
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
            await snap(page, "pos_login")
        else:
            print("[2] Sessao ja ativa.")
            await snap(page, "sessao_ativa")

        # Verifica se login funcionou
        if "/usuarios/login" in page.url:
            print("[ERRO] Ainda na pagina de login. Encerrando.")
            await context.tracing.stop(path=str(OUT_DIR / "trace.zip"))
            await browser.close()
            return

        # 3. Agenda
        print("[3] Capturando agenda...")
        await snap(page, "agenda")

        # 4. Primeiro agendamento
        print("[4] Tentando abrir um agendamento...")
        appt_selectors = [
            "table tbody tr:first-child a",
            "a[href*='/consultas/']",
            "a[href*='consulta']",
            ".agenda-item a",
            "tr[data-id] td a",
        ]
        opened = False
        for sel in appt_selectors:
            try:
                loc = page.locator(sel).first
                if await loc.count():
                    href = await loc.get_attribute("href") or ""
                    print(f"  -> abrindo agendamento: {href}")
                    await loc.click(timeout=6_000)
                    await snap(page, "detalhe_agendamento")
                    opened = True
                    break
            except Exception:
                pass

        if not opened:
            print("  [warn] Nenhum agendamento automatico. Aguardando voce clicar em um...")
            print("  Clique em qualquer consulta na agenda e pressione ENTER aqui.")
            input("  ENTER apos abrir um agendamento... ")
            await snap(page, "detalhe_agendamento_manual")

        # 5. Carteirinha
        print("[5] Tentando aba Carteirinha...")
        ok = await try_click(page, [
            "a:has-text('Carteirinha')", "button:has-text('Carteirinha')",
            ".nav-tabs a:has-text('Carteirinha')", "li:has-text('Carteirinha') a",
        ], "aba Carteirinha")
        if ok:
            await snap(page, "carteirinha")

        # 6. Codigos e Guia
        print("[6] Tentando 'Codigos e Guia'...")
        ok = await try_click(page, [
            "button:has-text('Codigos e Guia')", "a:has-text('Codigos e Guia')",
            "button:has-text('Codes')", "[href*='codigos']",
            "button:has-text('digos')",   # pega "Códigos" sem acento
        ], "Codigos e Guia")
        if ok:
            await snap(page, "codigos_e_guia")
            n = await capture_inputs(page, "codigos_guia_inputs.txt")
            print(f"  -> {n} campos capturados")
        else:
            print("  Clique em 'Codigos e Guia' no navegador e pressione ENTER.")
            input("  ENTER apos abrir o modal... ")
            await snap(page, "codigos_e_guia_manual")
            n = await capture_inputs(page, "codigos_guia_inputs.txt")
            print(f"  -> {n} campos capturados")

        # 7. Fecha modal e abre Enviar Arquivo
        print("[7] Tentando 'Enviar arquivo'...")
        await try_click(page, [
            "button:has-text('Fechar')", "button:has-text('Cancelar')",
            ".modal .close", "[aria-label='Close']", ".btn-close",
        ], "fechar modal")

        ok = await try_click(page, [
            "button:has-text('Enviar arquivo')", "a:has-text('Enviar arquivo')",
            "button:has-text('Enviar Arquivo')", "[href*='arquivo']",
        ], "Enviar arquivo")
        if ok:
            await snap(page, "enviar_arquivo")
            n = await capture_inputs(page, "enviar_arquivo_inputs.txt")
            print(f"  -> {n} campos capturados")
        else:
            print("  Clique em 'Enviar arquivo' no navegador e pressione ENTER.")
            input("  ENTER apos abrir o modal... ")
            await snap(page, "enviar_arquivo_manual")
            n = await capture_inputs(page, "enviar_arquivo_inputs.txt")
            print(f"  -> {n} campos capturados")

        # 8. Salva
        print("\n[8] Salvando storage_state e trace...")
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(STATE_FILE))
        await context.tracing.stop(path=str(OUT_DIR / "trace.zip"))
        await browser.close()

    arquivos = sorted(OUT_DIR.iterdir())
    print("\n" + "=" * 65)
    print(f"  CONCLUIDO — {len(arquivos)} arquivos em:")
    print(f"  {OUT_DIR}")
    print("=" * 65)
    for f in arquivos:
        print(f"    {f.name}  ({f.stat().st_size:,} bytes)")


if __name__ == "__main__":
    asyncio.run(main())
