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
    try:
        input("Aperte ENTER para fechar...")
    except EOFError:  # sem teclado (rodando por outro programa): só fecha
        pass
    raise SystemExit(1)


def registrar(texto: str) -> None:
    """Quando o painel abriu e por que fechou, em data/painel_inicio.log (só neste computador). Falhar aqui não impede de abrir."""
    try:
        arquivo = ROOT / "data" / "painel_inicio.log"
        arquivo.parent.mkdir(exist_ok=True)
        with arquivo.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%d/%m/%Y %H:%M:%S')} {texto}\n")
    except OSError:
        pass


def responde(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as resposta:
            return resposta.status == 200
    except OSError:
        return False


def guardar_senhas(env: Path) -> None:
    """Na primeira vez, pede as duas senhas do painel e grava no .env (que nunca vai para o GitHub)."""
    from scripts.configurar_clinica import gravar, senha_nova

    print("\n  As senhas do painel ainda não existem. Crie agora (anote e guarde):")
    novas = {}
    for perfil, chave in (("do MÉDICO (aprova a lista)", "PAINEL_SENHA_MEDICO"), ("da EQUIPE", "PAINEL_SENHA_EQUIPE")):
        if not os.getenv(chave):
            novas[chave] = os.environ[chave] = senha_nova(getpass.getpass, perfil)
    gravar(env, novas)
    ok("Senhas guardadas no arquivo .env.")


def avisos(settings: object) -> None:
    """O que ficou sem preencher no .env: o painel abre, mas aquela parte não funciona."""
    faltam = []
    if not getattr(settings, "igut_api_user", ""):
        faltam.append("o acesso da API do iGUT: o painel abre, mas não carrega a agenda")
    if not (os.getenv("PORTAL_GDF_SAUDE_USER") or os.getenv("GDF_SAUDE_USER")):
        faltam.append("o login do GDF Saúde: as guias do GDF ficam para uma pessoa")
    if not (os.getenv("PORTAL_AMHP_USER") or os.getenv("PORTAL_SAUDE_CAIXA_USER")):
        faltam.append("o login da AMHP: as guias do Saúde Caixa ficam para uma pessoa")
    if getattr(settings, "google_drive_auth_mode", "") == "oauth2" and not getattr(settings, "google_drive_oauth_refresh_token", ""):
        faltam.append("a autorização do Google Drive: rode scripts\\renovar_google_oauth.bat com o painel fechado")
    for falta in faltam:
        print(f"  [ATENÇÃO] Falta {falta}.")
    if faltam:
        print("            Para completar: feche o painel e dê dois cliques em CONFIGURAR_ACESSOS.bat.")
    if getattr(settings, "automation_mode", "") == "SHADOW":
        print("  [DEMONSTRAÇÃO] Este computador está em modo demonstração: carrega e confere as listas, "
              "mas não faz pedidos nem envia guias.")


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
        from scripts.configurar_clinica import configurar

        try:
            configurar(env)
        except (EOFError, KeyboardInterrupt):
            pass
        if not env.exists():
            problema(f"A configuração não foi criada (tenants\\{slug}\\.env). Abra de novo e escolha 1 ou 2.")
    settings = AppSettings.load()
    ok("Configuração da clínica (.env) encontrada")
    avisos(settings)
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
            ok("O painel já está aberto em OUTRA janela: abrindo só o navegador.")
            print("\n  Esta janela fecha sozinha em 10 segundos. Não feche a outra: é ela que mantém o painel funcionando.\n")
            registrar("já estava aberto em outra janela: abri só o navegador")
            webbrowser.open(url)
            time.sleep(10)
            return
        problema(f"A porta {porta} está ocupada por outro programa. Feche-o ou defina PAINEL_PORTA no .env.")

    import uvicorn

    from core.api.app import app  # a mesma API de sempre, agora com o painel

    abrir_navegador = os.getenv("PAINEL_SEM_NAVEGADOR", "").strip().lower() not in ("1", "true", "sim")

    def abrir_quando_pronto() -> None:
        for _ in range(60):
            if responde(f"http://127.0.0.1:{porta}/health"):
                if abrir_navegador:
                    webbrowser.open(url)
                print(f"\n  Painel aberto em {url}")
                print("  Deixe esta janela aberta enquanto usa o painel. Para fechar o painel, feche esta janela.\n")
                return
            time.sleep(0.5)
        print("\n  [PROBLEMA] O painel não respondeu. Veja as mensagens acima.\n")

    threading.Thread(target=abrir_quando_pronto, daemon=True).start()
    print("\n  Iniciando o painel (só neste computador)...")
    registrar("painel aberto")
    try:
        uvicorn.run(app, host="127.0.0.1", port=porta, log_level="warning")
    except BaseException as exc:
        registrar(f"o painel parou: {type(exc).__name__}: {exc}")
        if not isinstance(exc, KeyboardInterrupt):
            problema(f"O painel parou ({type(exc).__name__}). Abra de novo pelo INICIAR_PAINEL.bat.")
        raise
    registrar("painel fechado")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
