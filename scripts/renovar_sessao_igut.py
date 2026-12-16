r"""Renova a sessão do iGUT Web usada pelo fechamento automático de guias.

Abre o Chrome real como processo normal (sem os flags de automação do
Playwright, que fazem o Cloudflare Turnstile falhar com erro 600010) e só
depois se conecta via CDP para preencher login e salvar a sessão.

- Se o Turnstile liberar sozinho, o script segue.
- Se aparecer o checkbox "sou humano", ele tenta clicar.
- Se ainda precisar de você, a janela fica aberta e o script continua assim
  que o token aparecer.

Uso:
    scripts\renovar_sessao_igut.bat
    .venv\Scripts\python.exe scripts\renovar_sessao_igut.py
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / "tenants" / "nova-gesta" / ".env", override=True)

BASE_URL = os.getenv("IGUT_WEB_URL", "https://novagesta.igutclinicas.com.br")
STATE_FILE = ROOT / "storage_state" / "nova-gesta_igut.json"
SHOTS = ROOT / "screenshots" / "igut"
USERNAME = os.getenv("IGUT_WEB_USER", "")
PASSWORD = os.getenv("IGUT_WEB_PASS", "")
DEBUG_PORT = 9223

CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


def find_browser() -> str:
    for path in CHROME_PATHS:
        if Path(path).exists():
            return path
    raise SystemExit("Chrome/Edge não encontrado no sistema.")


def cdp_ready() -> bool:
    try:
        with urllib.request.urlopen(
            f"http://localhost:{DEBUG_PORT}/json/version", timeout=1
        ) as resp:
            return resp.status == 200
    except Exception:
        return False


async def turnstile_token(page) -> str:
    try:
        value = await page.eval_on_selector(
            "input[name=cf-turnstile-response]", "el => el.value || ''"
        )
        return (value or "").strip()
    except Exception:
        return ""


async def click_turnstile(page) -> bool:
    try:
        frame = page.frame_locator("#captchaigut iframe")
        for sel in ("input[type=checkbox]", "label", "#checkbox", "div#checkbox"):
            loc = frame.locator(sel).first
            try:
                if await loc.count():
                    await loc.click(timeout=2500)
                    print("  -> cliquei no checkbox do Turnstile")
                    return True
            except Exception:
                pass
        iframe = page.locator("#captchaigut iframe").first
        if await iframe.count():
            box = await iframe.bounding_box()
            if box:
                await page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
                print("  -> cliquei na área do Turnstile")
                return True
    except Exception:
        pass
    return False


async def wait_turnstile(page, timeout_seconds: int = 150) -> bool:
    deadline = time.monotonic() + timeout_seconds
    clicked = False
    while time.monotonic() < deadline:
        if await turnstile_token(page):
            print("  [OK] Turnstile liberado.")
            return True
        if not clicked:
            clicked = await click_turnstile(page)
        await asyncio.sleep(1.5)
    return False


async def main() -> int:
    from playwright.async_api import async_playwright

    if not USERNAME or not PASSWORD:
        print("[ERRO] IGUT_WEB_USER/IGUT_WEB_PASS ausentes no .env.")
        return 1

    SHOTS.mkdir(parents=True, exist_ok=True)
    browser_exe = find_browser()

    # Perfil dedicado e persistente: depois do primeiro login o Cloudflare
    # passa a confiar mais no navegador e o checkbox deixa de aparecer.
    profile_dir = ROOT / "data" / "igut_chrome_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 68)
    print("  RENOVAÇÃO AUTOMÁTICA DA SESSÃO DO iGUT WEB")
    print(f"  URL: {BASE_URL}")
    print(f"  Usuário: {USERNAME}")
    print(f"  Navegador: {browser_exe}")
    print("=" * 68)

    proc: subprocess.Popen | None = None
    if not cdp_ready():
        print(f"\n[1] Abrindo o Chrome real (porta CDP {DEBUG_PORT})...")
        proc = subprocess.Popen(
            [
                browser_exe,
                f"--remote-debugging-port={DEBUG_PORT}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-popup-blocking",
                "--start-maximized",
                BASE_URL,
            ]
        )
        for _ in range(60):
            if cdp_ready():
                break
            await asyncio.sleep(0.5)
        else:
            print("[ERRO] O Chrome não abriu a porta de depuração.")
            return 1
    else:
        print(f"\n[1] Reutilizando o Chrome já aberto na porta {DEBUG_PORT}.")

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(
                f"http://localhost:{DEBUG_PORT}"
            )
            context = browser.contexts[0]
            page = next(
                (p for p in context.pages if "igut" in p.url),
                context.pages[0] if context.pages else await context.new_page(),
            )
            if "igut" not in page.url:
                await page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(1500)

            if "/usuarios/login" not in page.url:
                print("[2] Sessão já ativa; salvando...")
            else:
                print("[2] Preenchendo usuário e senha...")
                await page.fill("#username", USERNAME, timeout=20_000)
                await page.fill("#password", PASSWORD, timeout=20_000)

                print("[3] Aguardando o Cloudflare Turnstile ('sou humano')...")
                if not await wait_turnstile(page):
                    print(
                        "\n  [ATENÇÃO] O Turnstile não liberou sozinho.\n"
                        "  Clique em 'sou humano' na janela do Chrome; eu sigo em seguida."
                    )
                    if not await wait_turnstile(page, timeout_seconds=180):
                        await page.screenshot(path=str(SHOTS / "falha_turnstile.png"))
                        print("[ERRO] Turnstile não liberou. Veja screenshots/igut/falha_turnstile.png")
                        return 1

                print("[4] Entrando no sistema...")
                await page.click("#loginButton", timeout=20_000)
                try:
                    await page.wait_for_url(
                        lambda url: "/usuarios/login" not in url, timeout=60_000
                    )
                except Exception:
                    pass
                await page.wait_for_timeout(2500)

                if "/usuarios/login" in page.url:
                    body = ""
                    try:
                        body = await page.locator("body").inner_text(timeout=5_000)
                    except Exception:
                        pass
                    await page.screenshot(path=str(SHOTS / "falha_login.png"))
                    print("[ERRO] Login não avançou. Trecho da tela:")
                    print(body[:800])
                    return 1

            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
            await page.wait_for_timeout(1500)

            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(STATE_FILE))
            try:
                ua = await page.evaluate("() => navigator.userAgent")
                STATE_FILE.with_suffix(".ua.txt").write_text(str(ua or "").strip(), encoding="utf-8")
            except Exception:
                pass
            print(f"\n[OK] Sessão salva em {STATE_FILE}")
            print(f"     Página: {page.url}")
        return 0
    finally:
        # Deixa o Chrome fechar junto (perfil dedicado); se ele já existia,
        # não mexemos.
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
