r"""Gera e salva a sessão autenticada (storage_state) do médico emissor no iGUT Web.

Uso:
    scripts\renovar_sessao_medico_igut.bat
    .venv\Scripts\python.exe scripts\calibrar_sessao_medico_igut.py

Abre o Chrome/Edge real com perfil persistente dedicado do médico, preenche
automaticamente usuário e senha (IGUT_DOCTOR_USER / IGUT_DOCTOR_PASS do .env)
e aguarda você concluir a verificação humana (Cloudflare Turnstile) e clicar em
Entrar. Assim que o login concluir, salva `storage_state/nova-gesta_igut_doctor.json`
automaticamente.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.config.settings import AppSettings

DEBUG_PORT = 9224
CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


def _find_browser() -> str | None:
    for path in CHROME_PATHS:
        if Path(path).exists():
            return path
    return None


def _cdp_ready() -> bool:
    try:
        with urllib.request.urlopen(f"http://localhost:{DEBUG_PORT}/json/version", timeout=1) as resp:
            return resp.status == 200
    except Exception:
        return False


async def main() -> None:
    from playwright.async_api import async_playwright  # type: ignore[import-not-found]

    settings = AppSettings.load()
    if not settings.igut_doctor_user or not settings.igut_doctor_pass:
        print("[ERRO] IGUT_DOCTOR_USER ou IGUT_DOCTOR_PASS ausentes no .env.")
        return

    out_path = Path(settings.storage_state_dir) / f"{settings.tenant_slug}_igut_doctor.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    profile_dir = ROOT_DIR / "data" / "igut_doctor_chrome_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 72)
    print(f"  Renovacao de Sessao iGUT - Medico Emissor ({settings.igut_doctor_user})")
    print(f"  URL: {settings.igut_web_url}")
    print("=" * 72)

    browser_exe = _find_browser()
    proc: subprocess.Popen | None = None

    try:
        async with async_playwright() as pw:
            if browser_exe:
                if not _cdp_ready():
                    print(f"[1] Abrindo navegador real (perfil dedicado do medico, CDP {DEBUG_PORT})...")
                    proc = subprocess.Popen(
                        [
                            browser_exe,
                            f"--remote-debugging-port={DEBUG_PORT}",
                            f"--user-data-dir={profile_dir}",
                            "--no-first-run",
                            "--no-default-browser-check",
                            "--start-maximized",
                            settings.igut_web_url,
                        ]
                    )
                    for _ in range(60):
                        if _cdp_ready():
                            break
                        await asyncio.sleep(0.5)
                browser = await pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = next(
                    (p for p in context.pages if "igut" in p.url),
                    context.pages[0] if context.pages else await context.new_page(),
                )
                if "igut" not in page.url:
                    await page.goto(settings.igut_web_url, wait_until="domcontentloaded", timeout=60_000)
            else:
                browser = await pw.chromium.launch(headless=False)
                context = await browser.new_context(viewport={"width": 1366, "height": 900})
                page = await context.new_page()
                await page.goto(settings.igut_web_url, wait_until="domcontentloaded", timeout=60_000)

            await asyncio.sleep(1.5)

            if "/usuarios/login" in page.url:
                print("[2] Preenchendo usuario e senha do Dr. Marcondes automaticamente...")
                try:
                    user_input = page.locator("#username, input[name*='username'], input[name*='usuario'], input[type='text']").first
                    pass_input = page.locator("#password, input[type='password']").first
                    if await user_input.count():
                        await user_input.fill(settings.igut_doctor_user)
                    if await pass_input.count():
                        await pass_input.fill(settings.igut_doctor_pass)
                except Exception as exc:
                    print(f"[AVISO] Nao foi possivel preencher algum campo automaticamente: {exc}")

                print(
                    "\n[3] Login e senha ja preenchidos!\n"
                    "    Conclua a verificacao humana (Cloudflare) e clique em Entrar na janela do navegador.\n"
                    "    Assim que entrar no iGUT, a sessao sera salva automaticamente..."
                )
            else:
                print("[2] Sessao do medico ja estava ativa; atualizando storage_state...")

            for _ in range(240):
                await asyncio.sleep(1.0)
                if "/usuarios/login" not in page.url and "igutclinicas" in page.url:
                    await asyncio.sleep(2.0)
                    await context.storage_state(path=str(out_path))
                    ua = await page.evaluate("() => navigator.userAgent")
                    out_path.with_suffix(".ua.txt").write_text(str(ua or "").strip(), encoding="utf-8")
                    print(f"\n[OK] Sessao do medico salva com sucesso em: {out_path}")
                    break
            else:
                print("\n[AVISO] Tempo esgotado aguardando conclusao do login.")

            if not browser_exe:
                await context.close()
                await browser.close()
    finally:
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
