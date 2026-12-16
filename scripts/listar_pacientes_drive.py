r"""Lista os pacientes (pastas) no Drive da Nova Gesta e permite escolher um.

Uso:
    .venv\Scripts\python.exe scripts\listar_pacientes_drive.py
    .venv\Scripts\python.exe scripts\listar_pacientes_drive.py --all
    .venv\Scripts\python.exe scripts\listar_pacientes_drive.py --folder <ID>
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Console do Windows pode não ser UTF-8; evita UnicodeEncodeError ao imprimir acentos.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ENV_FILE = ROOT / "tenants" / "nova-gesta" / ".env"
load_dotenv(ENV_FILE, override=True)

from core.config.settings import AppSettings  # noqa: E402
from core.connectors.google_drive import GoogleDriveConnector  # noqa: E402

FOLDER_MIME = "application/vnd.google-apps.folder"


async def list_all_folders(conn: GoogleDriveConnector, parent_id: str) -> list[dict]:
    """Lista TODAS as subpastas de parent_id, paginando."""
    out: list[dict] = []
    page_token: str | None = None
    headers = await conn._auth_headers()
    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            params = {
                "q": f"'{parent_id}' in parents and mimeType='{FOLDER_MIME}' and trashed=false",
                "fields": "nextPageToken,files(id,name,modifiedTime)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = await client.get(
                "https://www.googleapis.com/drive/v3/files", headers=headers, params=params
            )
            resp.raise_for_status()
            data = resp.json()
            out.extend(data.get("files", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
    # dedup por id, ordena por nome
    seen = set()
    unique = []
    for f in out:
        if f["id"] in seen:
            continue
        seen.add(f["id"])
        unique.append(f)
    unique.sort(key=lambda x: x.get("name", "").lower())
    return unique


async def show_folder(conn: GoogleDriveConnector, folder: dict) -> None:
    fid = folder["id"]
    print("\n" + "=" * 70)
    print(f"  PACIENTE: {folder.get('name')}")
    print(f"  ID: {fid}")
    print(f"  https://drive.google.com/drive/folders/{fid}")
    print("=" * 70)

    print("\n  Ficha (ficha_paciente.json):")
    try:
        dossier = await conn.read_patient_dossier(fid)
        if dossier:
            import json
            print(json.dumps(dossier, ensure_ascii=False, indent=4))
        else:
            print("    (nao existe ficha_paciente.json nesta pasta)")
    except Exception as exc:
        print(f"    [erro ao ler ficha] {exc}")

    print("\n  Conteudo da pasta:")
    try:
        items = await conn._list_files(
            f"'{fid}' in parents and trashed=false",
            fields="files(id,name,mimeType,size,modifiedTime)",
        )
        if not items:
            print("    (pasta vazia)")
        for it in items:
            kind = "PASTA" if it.get("mimeType", "").endswith("folder") else "arq  "
            size = it.get("size")
            size_txt = f"{int(size)/1024:.0f} KB" if size else ""
            print(f"    [{kind}] {it.get('name')}   {size_txt}")
    except Exception as exc:
        print(f"    [erro ao listar] {exc}")

    print("\n  Subpastas:")
    try:
        subs = await conn._list_files(
            f"'{fid}' in parents and mimeType='{FOLDER_MIME}' and trashed=false",
            fields="files(id,name)",
        )
        if not subs:
            print("    (nenhuma)")
        for sub in subs:
            files = await conn._list_files(
                f"'{sub['id']}' in parents and trashed=false",
                fields="files(id,name,mimeType,size)",
            )
            print(f"    {sub.get('name')}: {len(files)} arquivo(s)")
            for f in files:
                print(f"        - {f.get('name')}")
    except Exception as exc:
        print(f"    [erro ao listar subpastas] {exc}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="Apenas lista, sem escolher.")
    parser.add_argument("--folder", default="", help="Mostra uma pasta pelo ID e sai.")
    args = parser.parse_args()

    settings = AppSettings.load("nova-gesta")
    conn = GoogleDriveConnector(settings)
    if not conn.is_configured():
        print("[ERRO] Google Drive nao configurado.")
        return 1

    if args.folder:
        await show_folder(conn, {"id": args.folder, "name": "(informado)"})
        return 0

    print("Listando pastas de pacientes no Drive...")
    folders = await list_all_folders(conn, settings.google_drive_root_folder_id)
    print(f"\n{len(folders)} pasta(s) encontrada(s):\n")
    for i, f in enumerate(folders, 1):
        mod = (f.get("modifiedTime") or "")[:10]
        print(f"  {i:3d}. {f.get('name')}   ({mod})")

    if args.all:
        return 0

    print("\nDigite o NUMERO do paciente para ver os detalhes (ou ENTER para sair):")
    try:
        raw = input("> ").strip()
    except EOFError:
        raw = ""
    if not raw:
        return 0
    try:
        idx = int(raw)
        folder = folders[idx - 1]
    except (ValueError, IndexError):
        print("Numero invalido.")
        return 1

    await show_folder(conn, folder)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
