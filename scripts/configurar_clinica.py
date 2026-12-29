r"""Acessos da clínica neste computador: cria ou atualiza tenants\nova-gesta\.env.

As senhas nunca vão para o GitHub (o .env está no .gitignore). Num computador novo, baixado só pelo link do
GitHub, o INICIAR_PAINEL.bat chama esta configuração na primeira vez. Há dois caminhos:

1. trazer o .env de um computador que já funciona (arrastando o arquivo para a janela);
2. digitar os acessos, um por um. O que ficar em branco fica desligado até alguém preencher.

Para trocar uma senha depois: CONFIGURAR_ACESSOS.bat (ENTER mantém o que já está).
"""
from __future__ import annotations

import getpass
import io
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Callable

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENV = ROOT / "tenants" / "nova-gesta" / ".env"
MODELO = ROOT / "tenants" / "nova-gesta" / ".env.example"
PORTA_DO_GOOGLE = 8765  # o endereço de retorno cadastrado no Google é http://localhost:8765/oauth/callback

Pergunta = Callable[[str], str]

# (nome curto, título do passo, [(chave no .env, pergunta, é senha?)])
PASSOS: list[tuple[str, str, list[tuple[str, str, bool]]]] = [
    ("a API do iGUT", "iGUT: acesso da API (lê a agenda)", [("IGUT_API_USER", "Usuário", False), ("IGUT_API_PASS", "Senha", True)]),
    ("o login do site do iGUT", "iGUT: login do site (registra as guias no prontuário)",
     [("IGUT_WEB_USER", "Usuário", False), ("IGUT_WEB_PASS", "Senha", True)]),
    ("o GDF Saúde", "GDF Saúde: login do portal", [("PORTAL_GDF_SAUDE_USER", "Usuário", False), ("PORTAL_GDF_SAUDE_PASS", "Senha", True)]),
    ("o Saúde Caixa", "Saúde Caixa: login do portal da AMHP", [("PORTAL_AMHP_USER", "Usuário", False), ("PORTAL_AMHP_PASS", "Senha", True)]),
    ("o Google Drive", "Google Drive: a pasta da clínica e o acesso do Google", [
        ("GOOGLE_DRIVE_ROOT_FOLDER_ID", "Endereço da pasta principal no Drive (pode colar o link)", False),
        ("GOOGLE_DRIVE_OAUTH_CLIENT_ID", "Client ID do Google", False),
        ("GOOGLE_DRIVE_OAUTH_CLIENT_SECRET", "Client Secret do Google", True),
    ]),
    ("a inteligência artificial", "Inteligência artificial (opcional: o GDF e o Saúde Caixa funcionam sem ela)",
     [("OPENAI_API_KEY", "Chave da OpenAI", True)]),
]
# Um .env de verdade tem pelo menos um destes preenchido (o modelo .env.example não tem nenhum).
ACESSOS = ("IGUT_API_USER", "IGUT_WEB_USER", "PORTAL_GDF_SAUDE_USER", "GDF_SAUDE_USER", "PORTAL_AMHP_USER", "GOOGLE_DRIVE_ROOT_FOLDER_ID")
MODOS = {"ASSISTED": "trabalha de verdade", "AUTONOMOUS": "trabalha de verdade", "SHADOW": "só demonstração"}
_SIMPLES = re.compile(r"[A-Za-z0-9_.,:/@+\-]*")


def valor_env(valor: str) -> str:
    """O valor escrito de um jeito que o .env devolve igualzinho (espaço, #, aspas, barra invertida e $ incluídos)."""
    if _SIMPLES.fullmatch(valor):
        return valor
    return "'" + valor.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ler_env(texto: str) -> dict[str, str]:
    return {k: v or "" for k, v in dotenv_values(stream=io.StringIO(texto)).items()}


def pasta_do_drive(texto: str) -> str:
    """Aceita o link da pasta (drive.google.com/drive/folders/CÓDIGO?usp=...) ou só o código."""
    texto = texto.strip()
    achou = re.search(r"/folders/([A-Za-z0-9_-]{10,})", texto) or re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", texto)
    return achou.group(1) if achou else texto


def montar_env(respostas: dict[str, str], base: str) -> str:
    """O texto do .env: a base (o .env atual ou o modelo) com os valores novos no lugar. Chave nova vai no fim."""
    linhas, usadas = [], set()
    for linha in base.splitlines():
        chave = linha.split("=", 1)[0].strip() if "=" in linha and not linha.lstrip().startswith("#") else ""
        if chave.startswith("export "):
            chave = chave[len("export "):].strip()
        if chave in respostas:
            if chave not in usadas:  # chave repetida: fica só a primeira, já com o valor novo
                linhas.append(f"{chave}={valor_env(respostas[chave])}")
                usadas.add(chave)
            continue
        linhas.append(linha)
    novas = [f"{k}={valor_env(v)}" for k, v in respostas.items() if k not in usadas]
    if novas:
        linhas += ["", "# --- Preenchido na configuração deste computador ---", *novas]
    return "\n".join(linhas).rstrip("\n") + "\n"


def gravar(env: Path, respostas: dict[str, str]) -> None:
    """Grava as respostas no .env, mantendo o resto. Se o .env não existe, parte do modelo."""
    base = env.read_text(encoding="utf-8-sig") if env.exists() else MODELO.read_text(encoding="utf-8")
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(montar_env(respostas, base), encoding="utf-8")


def arquivo_arrastado(texto: str) -> Path:
    """O caminho que aparece quando alguém arrasta o arquivo para a janela, conferido."""
    caminho = Path(texto.strip().strip('"').strip("'").strip())
    if not texto.strip() or not caminho.is_file():
        raise ValueError("Não achei esse arquivo. Arraste o arquivo .env (não a pasta) para esta janela.")
    if caminho.stat().st_size > 200_000:
        raise ValueError("Esse arquivo é grande demais para ser o .env da clínica.")
    valores = ler_env(caminho.read_text(encoding="utf-8-sig", errors="replace"))
    if not any(valores.get(k) for k in ACESSOS):
        raise ValueError("Esse arquivo não tem os acessos da clínica (iGUT, convênios ou Drive). "
                         "Se for o .env.example, ele é só o modelo: escolha a opção 2 e digite os acessos.")
    return caminho


def senha_nova(segredo: Pergunta, rotulo: str) -> str:
    while True:
        senha = segredo(f"      Senha {rotulo}: ").strip()
        if len(senha) < 6:
            print("      Use pelo menos 6 caracteres.")
            continue
        if segredo("      Repita a senha: ").strip() != senha:
            print("      As duas não são iguais. De novo.")
            continue
        return senha


def digitar(atuais: dict[str, str], perguntar: Pergunta, segredo: Pergunta) -> dict[str, str]:
    """Pergunta cada acesso. ENTER pula (ou mantém o que já está). Nunca mostra o que já está gravado."""
    respostas: dict[str, str] = {}
    total = len(PASSOS) + 1
    for n, (_, titulo, campos) in enumerate(PASSOS, 1):
        print(f"\n  [{n}/{total}] {titulo}")
        for chave, rotulo, secreta in campos:
            dica = " (já preenchido: ENTER mantém)" if atuais.get(chave) else ""
            valor = (segredo if secreta else perguntar)(f"      {rotulo}{dica}: ").strip()
            if valor:
                respostas[chave] = pasta_do_drive(valor) if chave == "GOOGLE_DRIVE_ROOT_FOLDER_ID" else valor

    atual = (atuais.get("AUTOMATION_MODE") or "").upper()
    print(f"\n  [{total}/{total}] Este computador vai trabalhar de verdade?")
    print("      S = sim: faz os pedidos e envia as guias quando o médico aprova a lista e alguém clica em Iniciar.")
    print("      N = não: só demonstração. Carrega e confere as listas, mas não grava nem envia nada.")
    while True:
        dica = f" (ENTER mantém: {MODOS[atual]})" if atual in MODOS else ""
        r = perguntar(f"      Digite S ou N{dica}: ").strip().upper()
        if r in ("S", "SIM"):
            respostas["AUTOMATION_MODE"] = "ASSISTED"
        elif r in ("N", "NAO", "NÃO"):
            respostas["AUTOMATION_MODE"] = "SHADOW"
        elif not (r == "" and atual in MODOS):
            continue
        break

    if "OPENAI_API_KEY" in respostas:
        respostas["AI_PROVIDER"] = "openai"
    elif not atuais.get("OPENAI_API_KEY") and not atuais.get("GEMINI_API_KEY"):
        respostas["AI_PROVIDER"] = "auto"  # sem chave, segue sem IA em vez de tentar a OpenAI e falhar
    if any(k.startswith("GOOGLE_DRIVE_") for k in respostas):
        respostas["GOOGLE_DRIVE_AUTH_MODE"] = "oauth2"
    return respostas


def onde(env: Path) -> str:
    try:
        return str(env.relative_to(ROOT))
    except ValueError:
        return str(env)


def porta_livre(porta: int) -> bool:
    with socket.socket() as teste:
        return teste.connect_ex(("127.0.0.1", porta)) != 0


def autorizar_drive() -> None:
    """A autorização do Google abre o navegador e volta para http://localhost:8765, por isso o painel precisa estar fechado."""
    if not porta_livre(PORTA_DO_GOOGLE):
        print(f"\n  [ATENÇÃO] A porta {PORTA_DO_GOOGLE} está ocupada (o painel está aberto?). Feche o painel e rode "
              "scripts\\renovar_google_oauth.bat para autorizar o Drive.")
        return
    subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "renovar_google_oauth.py")], cwd=str(ROOT))


def configurar(env: Path = ENV, *, perguntar: Pergunta = input, segredo: Pergunta = getpass.getpass,
               drive: Callable[[], None] | None = autorizar_drive) -> bool:
    """Cria o .env (computador novo) ou atualiza (já existe). Devolve True se gravou alguma coisa."""
    novo = not env.exists()
    atuais = {} if novo else ler_env(env.read_text(encoding="utf-8-sig"))
    if novo:
        print("\n  Primeira vez neste computador: falta a configuração da clínica (os acessos e as senhas).")
        print("  Ela fica só neste computador e nunca vai para o GitHub.\n")
        print("    1 - Tenho o arquivo .env da clínica (de outro computador ou de um pen drive)")
        print("    2 - Vou digitar os acessos agora")
        while True:
            escolha = perguntar("\n  Digite 1 ou 2 e aperte ENTER: ").strip()
            if escolha in ("1", "2"):
                break
        if escolha == "1":
            while True:
                texto = perguntar("\n  Arraste o arquivo .env para esta janela e aperte ENTER (ENTER vazio = digitar os acessos): ")
                if not texto.strip():
                    break
                try:
                    origem = arquivo_arrastado(texto)
                except ValueError as erro:
                    print(f"  [PROBLEMA] {erro}")
                    continue
                env.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origem, env)
                print(f"  [OK] Configuração copiada para {onde(env)}.")
                return True
    else:
        print(f"\n  Acessos da clínica neste computador ({onde(env)}).")
        print("  Digite só o que quiser trocar: ENTER mantém o que já está.")

    print("  As senhas não aparecem enquanto você digita (é normal). ENTER pula o item: aquela parte fica desligada.")
    respostas = digitar(atuais, perguntar, segredo)
    if not novo and atuais.get("PAINEL_SENHA_MEDICO"):
        if perguntar("\n  Trocar as senhas do painel? (S/N, ENTER = não): ").strip().upper() in ("S", "SIM"):
            respostas["PAINEL_SENHA_MEDICO"] = senha_nova(segredo, "do MÉDICO (aprova a lista)")
            respostas["PAINEL_SENHA_EQUIPE"] = senha_nova(segredo, "da EQUIPE")
    gravar(env, respostas)
    print(f"\n  [OK] Acessos gravados em {onde(env)} (só neste computador).")

    final = {**atuais, **respostas}
    faltam = [curto for curto, _, campos in PASSOS[:5] if not all(final.get(c) for c, _, _ in campos)]
    if faltam:
        print(f"  Ficou faltando: {', '.join(faltam)}. Essas partes ficam desligadas até alguém completar "
              "(CONFIGURAR_ACESSOS.bat).")
    novo_google = any(k.startswith("GOOGLE_DRIVE_OAUTH_CLIENT") for k in respostas)
    pode_google = final.get("GOOGLE_DRIVE_OAUTH_CLIENT_ID") and final.get("GOOGLE_DRIVE_OAUTH_CLIENT_SECRET")
    if drive and pode_google and (novo_google or not final.get("GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN")):
        print("\n  Falta autorizar o Google Drive: o navegador abre e alguém entra com a conta Google da clínica.")
        if perguntar("  Autorizar agora? (S/N): ").strip().upper() in ("S", "SIM"):
            drive()
        else:
            print("  Depois, rode scripts\\renovar_google_oauth.bat com o painel fechado.")
    return True


def main() -> None:
    print("=" * 64)
    print("  ACESSOS DA CLÍNICA - NOVA GESTA")
    print("=" * 64)
    try:
        configurar()
    except (EOFError, KeyboardInterrupt):
        print("\n  Nada foi gravado.")
        return
    print("\n  Pronto. Se o painel estiver aberto, feche a janela dele e abra de novo para usar os acessos novos.")


if __name__ == "__main__":
    main()
