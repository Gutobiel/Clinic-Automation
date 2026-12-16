r"""Valida a service account do Google Drive para o tenant Nova Gesta.

Uso:
    .venv\Scripts\python.exe scripts\validar_service_account.py
    .venv\Scripts\python.exe scripts\validar_service_account.py --write
    .venv\Scripts\python.exe scripts\validar_service_account.py caminho\da\chave.json

O caminho padrao e tenants/nova-gesta/service_account.json.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENV_FILE = ROOT / "tenants" / "nova-gesta" / ".env"
load_dotenv(ENV_FILE, override=True)

from core.config.settings import AppSettings  # noqa: E402
from core.connectors.google_drive import GoogleDriveConnector  # noqa: E402

import asyncio  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("json_path", nargs="?", default="")
    parser.add_argument("--write", action="store_true", help="Testa criacao e remocao de uma pasta temporaria.")
    args = parser.parse_args()

    settings = AppSettings.load("nova-gesta")
    sa_path = Path(args.json_path or settings.google_drive_service_account_path or (ROOT / "tenants" / "nova-gesta" / "service_account.json"))

    print("=" * 64)
    print("  Validacao da Service Account - Google Drive")
    print("=" * 64)

    if not sa_path.exists():
        print(f"\n[ERRO] Arquivo nao encontrado: {sa_path}")
        print("Baixe a chave JSON da service account e salve nesse caminho.")
        return 1

    try:
        sa = json.loads(sa_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"\n[ERRO] JSON invalido: {exc}")
        return 1

    required = ("type", "project_id", "private_key", "client_email")
    missing = [k for k in required if not sa.get(k)]
    if missing:
        print(f"\n[ERRO] Chave incompleta, faltam campos: {missing}")
        return 1
    if sa.get("type") != "service_account":
        print(f"\n[AVISO] type='{sa.get('type')}' (esperado 'service_account').")

    print(f"\nArquivo : {sa_path}")
    print(f"Projeto : {sa.get('project_id')}")
    print(f"E-mail  : {sa.get('client_email')}")
    print(f"Folder  : {settings.google_drive_root_folder_id}")

    # Usa o proprio conector forcando service_account + o arquivo informado
    settings.google_drive_auth_mode = "service_account"
    settings.google_drive_service_account_path = str(sa_path)
    settings.google_drive_service_account_json = ""

    conn = GoogleDriveConnector(settings)

    print("\n[1/3] Obtendo token da service account...")
    try:
        token = await conn.get_access_token()
        print(f"      OK ({token[:16]}...)")
    except Exception as exc:
        print(f"      [ERRO] {exc}")
        print("\n      Causas comuns:")
        print("      - Google Drive API nao habilitada no projeto da service account")
        print("        https://console.cloud.google.com/apis/library/drive.googleapis.com")
        print("      - Relogio do PC fora de sincronia")
        return 1

    print("\n[2/3] Listando a pasta raiz no Drive...")
    root = settings.google_drive_root_folder_id
    try:
        files = await conn._list_files(
            f"'{root}' in parents and trashed = false",
            fields="files(id,name,mimeType,modifiedTime)",
        )
        print(f"      OK - {len(files)} item(ns) encontrados:")
        for f in files[:25]:
            kind = "PASTA" if f.get("mimeType", "").endswith("folder") else "arq  "
            print(f"        [{kind}] {f.get('name')}  ({f.get('id')[:18]}...)")
        if len(files) > 25:
            print(f"        ... e mais {len(files) - 25}")
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        print(f"      [ERRO] HTTP {code}: {exc.response.text[:400]}")
        if code == 404:
            print("\n      A pasta raiz nao foi encontrada OU nao foi compartilhada")
            print("      com a service account. Compartilhe a pasta (Editor) com:")
            print(f"        {sa.get('client_email')}")
        elif code == 403:
            print("\n      Sem permissao. Compartilhe a pasta (Editor) com:")
            print(f"        {sa.get('client_email')}")
        return 1
    except Exception as exc:
        print(f"      [ERRO] {exc}")
        return 1

    if args.write:
        print("\n[3/3] Testando ESCRITA (criar e remover pasta temporaria)...")
        import time as _t
        name = f"_teste_automacao_{int(_t.time())}"
        try:
            headers = await conn._auth_headers()
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    "https://www.googleapis.com/drive/v3/files",
                    headers=headers,
                    json={
                        "name": name,
                        "mimeType": "application/vnd.google-apps.folder",
                        "parents": [root],
                    },
                )
                resp.raise_for_status()
                fid = resp.json()["id"]
                print(f"      Criou pasta {name} ({fid})")
                # remove (lixeira permanente)
                d = await client.delete(
                    f"https://www.googleapis.com/drive/v3/files/{fid}",
                    headers=headers,
                )
                d.raise_for_status()
                print("      Removeu a pasta de teste. Escrita OK.")
        except httpx.HTTPStatusError as exc:
            print(f"      [ERRO] HTTP {exc.response.status_code}: {exc.response.text[:400]}")
            print("      A service account precisa ser EDITOR (nao Leitor) na pasta.")
            return 1
        except Exception as exc:
            print(f"      [ERRO] {exc}")
            return 1
    else:
        print("\n[3/3] Teste de escrita ignorado (use --write para testar).")

    print("\n" + "=" * 64)
    print("  SERVICE ACCOUNT OK - Drive pronto para uso.")
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
