"""Calibração do iGUT Web — captura DOM de todas as telas relevantes.

Fluxo:
1. Login
2. Agenda (tela inicial)
3. Primeiro agendamento encontrado -> abre detalhe
4. Tenta abrir aba Carteirinha
5. Tenta abrir modal "Códigos e Guia"
6. Tenta abrir modal "Enviar arquivo"
7. Captura screenshot + HTML de cada tela

Uso:
    .venv/Scripts/python.exe scripts/calibrar_igut.py
    .venv/Scripts/python.exe scripts/calibrar_igut.py --headless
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

OUT_DIR = Path(os.getenv("CALIBRACAO_DIR", str(ROOT / "data" / "calibracao" / "igut"))) / datetime.now().strftime("%Y%m%d_%H%M%S")
OUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL   = os.getenv("IGUT_WEB_URL",  "https://novagesta.igutclinicas.com.br")
USERNAME   = os.getenv("IGUT_WEB_USER", "")
PASSWORD   = os.getenv("IGUT_WEB_PASS", "")
HEADLESS   = "--headless" in sys.argv
STATE_FILE = ROOT / "storage_state" / "nova-gesta_igut.json"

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


async def try_click(page, selectors: list[str], label: str) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count():
                await loc.click(timeout=6_000)
                print(f"  -> clicou: {label} ({sel})")
                return True
        except Exception:
            pass
    print(f"  [não encontrado] {label}")
    return False


async def main() -> None:
    from playwright.async_api import async_playwright

    print("=" * 70)
    print(f"  CALIBRAÇÃO iGUT — {BASE_URL}")
    print(f"  Usuário: {USERNAME}")
    print(f"  Saída: {OUT_DIR}")
    print(f"  Headless: {HEADLESS}")
    print("=" * 70)

    async with async_playwright() as pw:
        browser = await pw.firefox.launch(headless=HEADLESS, slow_mo=400)
        ctx_kwargs: dict = {"viewport": {"width": 1366, "height": 900}}
        # storage_state só reutilizamos se for do mesmo browser; na calibração sempre começa limpo
        # if STATE_FILE.exists():
        #     ctx_kwargs["storage_state"] = str(STATE_FILE)
        context = await browser.new_context(**ctx_kwargs)
        await context.tracing.start(screenshots=True, snapshots=True)
        page = await context.new_page()

        # ── 1. Abre a URL base ────────────────────────────────────────────
        print("\n[1] Abrindo iGUT...")
        await page.goto(BASE_URL, wait_until="domcontentloaded", timeout=30_000)
        await snap(page, "home")

        # ── 2. Login se necessário ────────────────────────────────────────
        login_sel = "input[name='username'], input[id*='username'], input[placeholder*='suário'], input[placeholder*='login']"
        pass_sel  = "input[type='password']"
        btn_sel   = "button:has-text('Entrar no Sistema'), button[type='submit'], input[type='submit'], button:has-text('Entrar'), button:has-text('Login')"
        captcha_sel = "iframe[src*='turnstile'], iframe[src*='cloudflare'], .cf-turnstile, [id*='turnstile']"

        if await page.locator(login_sel).count():
            print("[2] Preenchendo usuário e senha...")
            await page.fill(login_sel, USERNAME, timeout=8_000)
            await page.fill(pass_sel, PASSWORD, timeout=8_000)
            await snap(page, "login_preenchido")

            # Detecta Cloudflare Turnstile
            has_captcha = await page.locator(captcha_sel).count() > 0
            if has_captcha and not HEADLESS:
                print()
                print("  +----------------------------------------------------+")
                print("  | CAPTCHA detectado (Cloudflare Turnstile)           |")
                print("  | 1. Clique em 'Confirme que e humano' no navegador  |")
                print("  | 2. Clique em 'Entrar no Sistema'                   |")
                print("  | 3. Volte aqui e pressione ENTER                    |")
                print("  +----------------------------------------------------+")
                await asyncio.to_thread(input, "  Pressione ENTER após resolver o captcha e clicar em 'Entrar no Sistema'... ")
                print()
            else:
                await page.click(btn_sel, timeout=8_000)

            try:
                # Aguarda sair da página de login (URL muda) — até 60s para o usuário resolver captcha
                await page.wait_for_url(lambda url: "/usuarios/login" not in url, timeout=60_000)
            except Exception:
                pass
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                try:
                    await page.wait_for_load_state("load", timeout=10_000)
                except Exception:
                    pass
            await snap(page, "pos_login")
        else:
            print("[2] Sessão já ativa, pulando login.")
            await snap(page, "sessao_ativa")

        # ── 3. Agenda / painel principal ──────────────────────────────────
        print("[3] Capturando agenda/painel principal...")
        for nav_sel in [
            "a:has-text('Agenda')", "a:has-text('Consultório')",
            "a[href*='agenda']", "a[href*='consultas']", "nav a",
        ]:
            if await page.locator(nav_sel).first.count():
                await page.locator(nav_sel).first.click(timeout=6_000)
                break
        await snap(page, "agenda")

        # ── 4. Primeiro agendamento da lista ──────────────────────────────
        print("[4] Tentando abrir um agendamento...")
        appt_selectors = [
            "table tbody tr:first-child td:first-child a",
            "table tbody tr:first-child a",
            ".agenda-item:first-child a",
            "a[href*='consulta']:first-of-type",
            "a[href*='/consultas/']:first-of-type",
            "tr[data-id]:first-child",
        ]
        opened = False
        for sel in appt_selectors:
            try:
                loc = page.locator(sel).first
                if await loc.count():
                    await loc.click(timeout=6_000)
                    await snap(page, "detalhe_agendamento")
                    opened = True
                    break
            except Exception:
                pass

        if not opened:
            print("  [warn] Nenhum agendamento encontrado na lista — capturando tela atual")
            await snap(page, "lista_sem_agendamentos")

        # ── 5. Aba Carteirinha ────────────────────────────────────────────
        print("[5] Tentando abrir aba Carteirinha...")
        ok = await try_click(page, [
            "a:has-text('Carteirinha')", "button:has-text('Carteirinha')",
            "li:has-text('Carteirinha') a", "[data-tab*='carteirinha']",
            ".nav-tabs a:has-text('Carteirinha')",
        ], "aba Carteirinha")
        if ok:
            await snap(page, "carteirinha")

        # ── 6. Botão Códigos e Guia ───────────────────────────────────────
        print("[6] Tentando abrir 'Códigos e Guia'...")
        # Volta à tela do agendamento se necessário
        if not await page.locator("button:has-text('Códigos'), a:has-text('Códigos')").count():
            await page.go_back()
            await page.wait_for_load_state("networkidle", timeout=8_000)

        ok = await try_click(page, [
            "button:has-text('Códigos e Guia')", "a:has-text('Códigos e Guia')",
            "button:has-text('Códigos')", "a:has-text('Códigos')",
            "[data-toggle*='guia']", "[href*='codigos']",
        ], "Códigos e Guia")
        if ok:
            await snap(page, "codigos_e_guia_modal")
            # Captura inputs do modal
            inputs = await page.locator("input:visible, select:visible").all()
            info_lines = []
            for inp in inputs:
                try:
                    tag   = await inp.evaluate("el => el.tagName")
                    id_   = await inp.get_attribute("id") or ""
                    name  = await inp.get_attribute("name") or ""
                    ph    = await inp.get_attribute("placeholder") or ""
                    type_ = await inp.get_attribute("type") or ""
                    info_lines.append(f"  {tag} id={id_!r} name={name!r} type={type_!r} placeholder={ph!r}")
                except Exception:
                    pass
            if info_lines:
                (OUT_DIR / "codigos_guia_inputs.txt").write_text("\n".join(info_lines), encoding="utf-8")
                print(f"  -> {len(info_lines)} campos encontrados em Códigos e Guia")

        # ── 7. Enviar arquivo ─────────────────────────────────────────────
        print("[7] Tentando abrir 'Enviar arquivo'...")
        # Fecha modal se aberto
        await try_click(page, ["button:has-text('Fechar')", "button:has-text('Cancelar')", ".modal .close", "[aria-label='Close']"], "fechar modal")

        ok = await try_click(page, [
            "button:has-text('Enviar arquivo')", "a:has-text('Enviar arquivo')",
            "button:has-text('Enviar Arquivo')", "a:has-text('Arquivo')",
            "[data-action*='upload']", "[href*='arquivo']",
        ], "Enviar arquivo")
        if ok:
            await snap(page, "enviar_arquivo_modal")
            inputs2 = await page.locator("input:visible, select:visible").all()
            info2 = []
            for inp in inputs2:
                try:
                    tag   = await inp.evaluate("el => el.tagName")
                    id_   = await inp.get_attribute("id") or ""
                    name  = await inp.get_attribute("name") or ""
                    type_ = await inp.get_attribute("type") or ""
                    ph    = await inp.get_attribute("placeholder") or ""
                    info2.append(f"  {tag} id={id_!r} name={name!r} type={type_!r} placeholder={ph!r}")
                except Exception:
                    pass
            if info2:
                (OUT_DIR / "enviar_arquivo_inputs.txt").write_text("\n".join(info2), encoding="utf-8")
                print(f"  -> {len(info2)} campos encontrados em Enviar arquivo")

        # ── 8. Salva estado e trace ───────────────────────────────────────
        print("\n[8] Salvando storage_state e trace...")
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(STATE_FILE))
        await context.tracing.stop(path=str(OUT_DIR / "trace.zip"))
        await browser.close()

    # Resume do que foi capturado
    arquivos = sorted(OUT_DIR.iterdir())
    print("\n" + "=" * 70)
    print(f"  CALIBRAÇÃO CONCLUÍDA — {len(arquivos)} arquivos em:")
    print(f"  {OUT_DIR}")
    print("=" * 70)
    for f in arquivos:
        print(f"    {f.name}  ({f.stat().st_size:,} bytes)")
    print(f"\n  Para ver o trace:")
    print(f"  .venv\\Scripts\\playwright.exe show-trace \"{OUT_DIR / 'trace.zip'}\"")


if __name__ == "__main__":
    asyncio.run(main())
