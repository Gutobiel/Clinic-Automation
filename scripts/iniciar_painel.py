"""Abre o painel de guias: confere o que precisa, sobe o servidor só neste computador e abre o navegador.

Uso: dois cliques em INICIAR_PAINEL.bat (ou no atalho da área de trabalho). Para fechar o painel, feche esta janela.
"""
from __future__ import annotations

import getpass
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def ok(texto: str) -> None:
    print(f"  [OK] {texto}")


def problema(texto: str) -> None:
    print(f"\n  [PROBLEMA] {texto}\n")
    input("Aperte ENTER para fechar...")
    raise SystemExit(1)


def responde(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as resposta:
            return resposta.status == 200
    except OSError:
        return False


def guardar_senhas(env: Path) -> None:
    """Na primeira vez, pede as duas senhas do painel e grava no .env (que nunca vai para o GitHub)."""
    print("\n  As senhas do painel ainda não existem. Crie agora (anote e guarde):")
    linhas = []
    for perfil, chave in (("do MÉDICO (aprova a lista)", "PAINEL_SENHA_MEDICO"), ("da EQUIPE", "PAINEL_SENHA_EQUIPE")):
        if os.getenv(chave):
            continue
        while True:
            senha = getpass.getpass(f"  Senha {perfil}: ").strip()
            if len(senha) < 6:
                print("  Use pelo menos 6 caracteres.")
                continue
            if getpass.getpass("  Repita a senha: ").strip() != senha:
                print("  As duas não são iguais. De novo.")
                continue
            break
        os.environ[chave] = senha
        linhas.append(f"{chave}={senha}")
    with env.open("a", encoding="utf-8") as arquivo:
        arquivo.write("\n# --- Painel operacional (senhas de entrada) ---\n" + "\n".join(linhas) + "\n")
    ok("Senhas guardadas no arquivo .env.")


def main() -> None:
    print("=" * 64)
    print("  PAINEL DE GUIAS - NOVA GESTA")
    print("=" * 64)
    if sys.version_info < (3, 11):
        problema("O Python precisa ser 3.11 ou mais novo. Rode 0_INSTALAR_AMBIENTE.bat.")
    ok(f"Python {sys.version.split()[0]}")
    try:
        import fastapi  # noqa: F401
        import playwright  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError:
        problema("Faltam programas do sistema. Rode 0_INSTALAR_AMBIENTE.bat e tente de novo.")
    ok("Programas do sistema instalados")

    from core.config.settings import AppSettings

    slug = os.getenv("TENANT_SLUG", "nova-gesta")
    env = ROOT / "tenants" / slug / ".env"
    if not env.exists():
        problema(f"Falta o arquivo de configuração: tenants\\{slug}\\.env. Copie o .env da clínica para essa pasta (veja docs/09).")
    settings = AppSettings.load()
    ok("Configuração da clínica (.env) encontrada")
    if not settings.igut_api_user:
        print("  [ATENÇÃO] O .env não tem o acesso à API do iGUT: o painel abre, mas não carrega a agenda.")
    if not (os.getenv("PAINEL_SENHA_MEDICO") and os.getenv("PAINEL_SENHA_EQUIPE")):
        guardar_senhas(env)
    ok("Senhas do painel definidas")

    try:
        from scripts.renovar_sessao_igut import find_browser

        find_browser()
        ok("Google Chrome encontrado (o iGUT abre nele)")
    except SystemExit:
        print("  [ATENÇÃO] Google Chrome não encontrado: o painel abre, mas a automação precisa dele. Instale o Chrome.")

    porta = int(os.getenv("PAINEL_PORTA") or 8765)
    url = f"http://127.0.0.1:{porta}/painel"
    with socket.socket() as teste:
        ocupada = teste.connect_ex(("127.0.0.1", porta)) == 0
    if ocupada:
        if responde(f"http://127.0.0.1:{porta}/health"):
            ok("O painel já estava aberto: abrindo o navegador.")
            webbrowser.open(url)
            time.sleep(2)
            return
        problema(f"A porta {porta} está ocupada por outro programa. Feche-o ou defina PAINEL_PORTA no .env.")

    import uvicorn

    from core.api.app import app  # a mesma API de sempre, agora com o painel

    def abrir_quando_pronto() -> None:
        for _ in range(60):
            if responde(f"http://127.0.0.1:{porta}/health"):
                webbrowser.open(url)
                print(f"\n  Painel aberto em {url}")
                print("  Deixe esta janela aberta enquanto usa o painel. Para fechar o painel, feche esta janela.\n")
                return
            time.sleep(0.5)
        print("\n  [PROBLEMA] O painel não respondeu. Veja as mensagens acima.\n")

    threading.Thread(target=abrir_quando_pronto, daemon=True).start()
    print("\n  Iniciando o painel (só neste computador)...")
    uvicorn.run(app, host="127.0.0.1", port=porta, log_level="warning")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
