"""Smoke test do conector Benner WES contra uma guia já existente.

Não cria nem cancela nada: apenas lista guias do paciente e/ou baixa o PDF.

Uso:
    .venv\\Scripts\\python.exe scripts\\testar_conector_benner.py --auth 94484940 --print
    .venv\\Scripts\\python.exe scripts\\testar_conector_benner.py --paciente "IZAC HARI"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / "tenants" / "nova-gesta" / ".env", override=True)

from core.config.settings import AppSettings  # noqa: E402
from core.connectors.benner_wes import BennerWesConnector  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--auth", default="", help="Autorização para abrir/imprimir.")
    parser.add_argument("--paciente", default="", help="Nome para listar guias.")
    parser.add_argument("--print", action="store_true", help="Baixa o PDF da guia --auth.")
    parser.add_argument("--headless", action="store_true", help="Executa sem janela visível.")
    args = parser.parse_args()

    settings = AppSettings.load("nova-gesta")
    connector = BennerWesConnector(
        headless=args.headless,
        slow_mo=0,
        downloads_dir=settings.downloads_dir,
        screenshots_dir=settings.screenshots_dir,
        dry_run=True,  # só leitura/impressão neste smoke test
    )

    async with connector:
        if args.paciente:
            guides = await connector.find_guides_by_patient(args.paciente)
            print(json.dumps(guides, ensure_ascii=False, indent=2))

        if args.auth:
            await connector.open_guide(args.auth)
            body = await connector._body_text()
            from core.connectors.benner_wes import parse_authorization_result

            parsed = parse_authorization_result(body)
            print(json.dumps(parsed, ensure_ascii=False, indent=2))

            if args.print:
                dest = Path(settings.downloads_dir) / "guias" / f"smoke_{args.auth}.pdf"
                # print_guide não respeita dry_run: é apenas leitura/download.
                saved = await connector.print_guide(args.auth, dest)
                print("PDF:", saved, saved.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
