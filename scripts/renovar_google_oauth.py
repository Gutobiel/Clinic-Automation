r"""Renova o refresh_token do Google OAuth2 para o Google Drive.

Abre o navegador para você autorizar, captura o code via servidor local
e salva o novo refresh_token no .env do tenant.

Uso:
    .venv\Scripts\python.exe scripts\renovar_google_oauth.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import httpx
from dotenv import load_dotenv, set_key

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENV_FILE = ROOT / "tenants" / "nova-gesta" / ".env"
load_dotenv(ENV_FILE, override=True)

CLIENT_ID     = os.getenv("GOOGLE_DRIVE_OAUTH_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("GOOGLE_DRIVE_OAUTH_CLIENT_SECRET", "")
REDIRECT_URI  = "http://localhost:8765/oauth/callback"
SCOPE         = "https://www.googleapis.com/auth/drive"

auth_code: str | None = None


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global auth_code
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        # Ignora pedidos que não são o callback (ex: /favicon.ico)
        if parsed.path != "/oauth/callback":
            self.send_response(404)
            self.end_headers()
            return

        if "error" in params:
            err = params["error"][0]
            print(f"\n[Google] Autorizacao negada/erro: {err}")
            body = f"<h1>Erro: {err}</h1>".encode()
            self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return

        if "code" in params:
            auth_code = params["code"][0]
            body = (
                "<h1>Autorizado!</h1>"
                "<p>Pode fechar esta aba e voltar ao terminal.</p>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return

        body = b"<h1>Erro</h1><p>Codigo nao encontrado na URL.</p>"
        self.send_response(400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # silencia logs do servidor


def _run_server(server: HTTPServer):
    """Serve requisições até que auth_code seja capturado ou o socket feche."""
    while auth_code is None:
        server.handle_request()


def main():
    if not CLIENT_ID or not CLIENT_SECRET:
        print("ERRO: GOOGLE_DRIVE_OAUTH_CLIENT_ID ou CLIENT_SECRET nao encontrados no .env")
        sys.exit(1)

    # Monta URL de autorização
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",   # força geração de novo refresh_token
    }
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)

    # Inicia servidor local para capturar o callback
    server = HTTPServer(("localhost", 8765), _Handler)
    server.timeout = 1.0  # faz handle_request() retornar periodicamente
    t = Thread(target=_run_server, args=(server,), daemon=True)
    t.start()

    # Salva a URL num arquivo para copiar/colar se o navegador nao abrir na conta certa
    url_file = ROOT / "oauth_url.txt"
    url_file.write_text(auth_url, encoding="utf-8")

    print("=" * 60)
    print("  Renovacao do Google OAuth2 - Nova Gesta Drive")
    print("=" * 60)
    print("\nAbrindo navegador para autorizacao...")
    print(f"\nSe nao abrir automaticamente, acesse (copie a linha inteira):\n{auth_url}\n")
    print(f"(Tambem salvei em: {url_file})")

    # Tenta abrir no Chrome explicitamente; senao usa o navegador padrao
    opened = False
    for exe in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(exe).exists():
            try:
                import subprocess
                subprocess.Popen([exe, auth_url])
                opened = True
                break
            except Exception:
                pass
    if not opened:
        webbrowser.open(auth_url)

    # Aguarda o callback — até 5 minutos
    print("\n>>> IMPORTANTE: entre com a conta Google que tem acesso a pasta do Drive.")
    print(">>> Depois de clicar em Permitir, aguarde aparecer 'Autorizado!'.")
    print("Aguardando voce autorizar no navegador (ate 5 minutos)...")
    t.join(timeout=300)

    if not auth_code:
        print("\nERRO: timeout aguardando autorizacao (5min).")
        print("Dicas: confira se a URL acima foi aberta na conta certa e se")
        print("o redirect http://localhost:8765/oauth/callback esta cadastrado")
        print("no Google Cloud Console para este client_id.")
        server.server_close()
        sys.exit(1)

    server.server_close()

    print("Codigo recebido! Trocando por tokens...")

    # Troca o code pelo refresh_token
    resp = httpx.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": auth_code,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        print(f"ERRO ao trocar code: {resp.status_code} {resp.text}")
        sys.exit(1)

    data = resp.json()
    new_refresh_token = data.get("refresh_token", "")
    access_token = data.get("access_token", "")

    if not new_refresh_token:
        print("ERRO: Google nao retornou refresh_token.")
        print("Resposta:", data)
        sys.exit(1)

    # Salva no .env
    set_key(str(ENV_FILE), "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN", new_refresh_token)
    print("\nrefresh_token salvo no .env com sucesso!")

    # Testa listando a raiz do Drive
    print("\nTestando acesso ao Drive...")
    folder_id = os.getenv("GOOGLE_DRIVE_ROOT_FOLDER_ID", "")
    test_resp = httpx.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": f"'{folder_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
            "fields": "files(id,name)",
            "pageSize": 10,
        },
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=20.0,
    )
    if test_resp.status_code == 200:
        files = test_resp.json().get("files", [])
        print(f"  OK! {len(files)} pastas encontradas na raiz:")
        for f in files:
            print(f"    - {f['name']}")
    else:
        print(f"  Aviso: teste de listagem retornou {test_resp.status_code}")

    print("\n" + "=" * 60)
    print("  Autorizacao concluida! Drive pronto para uso.")
    print("=" * 60)


if __name__ == "__main__":
    main()
