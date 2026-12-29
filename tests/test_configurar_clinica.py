"""Computador novo, só com o link do GitHub: a configuração guiada cria o .env sem perder nem mostrar senha."""
from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from dotenv import dotenv_values

from scripts import configurar_clinica as cfg

ROOT = Path(__file__).resolve().parents[1]


def fila(*itens: str):
    """Respostas digitadas, em ordem. Sobrar ou faltar resposta é erro do teste."""
    restantes = list(itens)

    def responder(_pergunta: str = "") -> str:
        assert restantes, f"pergunta a mais: {_pergunta!r}"
        return restantes.pop(0)

    responder.restantes = restantes  # type: ignore[attr-defined]
    return responder


def nao_autoriza() -> None:
    pytest.fail("não devia abrir a autorização do Google")


# "${NOME}" fica de fora: o leitor do .env (python-dotenv) troca ${NOME} pelo valor de NOME mesmo entre aspas,
# e não há como escapar. Cifrão solto ($x) não é trocado.
@pytest.mark.parametrize("senha", [
    "simples123", "com espaço e # cerquilha", "aspas'simples\"duplas", r"barra\invertida\\dupla",
    "custa $50 ou $x", "ç~´`=;", "termina com barra\\",
])
def test_a_senha_gravada_volta_igual(tmp_path: Path, senha: str) -> None:
    env = tmp_path / ".env"
    env.write_text(f"X={cfg.valor_env(senha)}\n", encoding="utf-8")
    assert dotenv_values(env)["X"] == senha


@pytest.mark.parametrize("texto", [
    "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQ?usp=sharing",
    "https://drive.google.com/drive/u/0/folders/1AbCdEfGhIjKlMnOpQ",
    "https://drive.google.com/open?id=1AbCdEfGhIjKlMnOpQ",
    "  1AbCdEfGhIjKlMnOpQ ",
])
def test_pasta_do_drive_aceita_o_link(texto: str) -> None:
    assert cfg.pasta_do_drive(texto) == "1AbCdEfGhIjKlMnOpQ"


def test_computador_novo_digitando_os_acessos(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = tmp_path / "tenants" / "nova-gesta" / ".env"
    perguntar = fila(
        "2",                                    # vou digitar os acessos
        "api.usuario",                          # iGUT: API
        "usuario.site",                         # iGUT: site
        "",                                     # GDF: pulei
        "amhp.usuario",                         # AMHP (Saúde Caixa)
        "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQ?usp=sharing",
        "cliente.apps.googleusercontent.com",   # Client ID
        "N",                                    # só demonstração
        "N",                                    # autorizar o Drive depois
    )
    segredo = fila("senha api #1", "senha do site", "", "senha 'amhp'", "segredo-google", "")
    assert cfg.configurar(env, perguntar=perguntar, segredo=segredo, drive=nao_autoriza)
    assert not perguntar.restantes and not segredo.restantes

    v = dotenv_values(env)
    assert v["IGUT_API_USER"] == "api.usuario" and v["IGUT_API_PASS"] == "senha api #1"
    assert v["IGUT_WEB_USER"] == "usuario.site" and v["IGUT_WEB_PASS"] == "senha do site"
    assert v["PORTAL_GDF_SAUDE_USER"] == "" and v["PORTAL_GDF_SAUDE_PASS"] == ""
    assert v["PORTAL_AMHP_USER"] == "amhp.usuario" and v["PORTAL_AMHP_PASS"] == "senha 'amhp'"
    assert v["GOOGLE_DRIVE_ROOT_FOLDER_ID"] == "1AbCdEfGhIjKlMnOpQ"
    assert v["GOOGLE_DRIVE_OAUTH_CLIENT_SECRET"] == "segredo-google" and v["GOOGLE_DRIVE_AUTH_MODE"] == "oauth2"
    assert v["AUTOMATION_MODE"] == "SHADOW"  # respondeu N: demonstração
    assert v["AI_PROVIDER"] == "auto"  # sem chave da OpenAI, segue sem IA
    assert v["TENANT_SLUG"] == "nova-gesta" and v["IGUT_WEB_URL"].startswith("https://")

    chaves = re.findall(r"^([A-Z0-9_]+)=", env.read_text(encoding="utf-8"), flags=re.M)
    assert len(chaves) == len(set(chaves)), "chave repetida no .env"
    saida = capsys.readouterr().out
    for senha in ("senha api #1", "senha do site", "senha 'amhp'", "segredo-google"):
        assert senha not in saida
    assert "Ficou faltando: o GDF Saúde." in saida  # o GDF ficou em branco; o resto foi preenchido


def test_computador_que_trabalha_de_verdade_autoriza_o_drive(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    perguntar = fila("2", "u", "u", "u", "u", "1AbCdEfGhIjKlMnOpQ", "cliente", "S", "S")
    segredo = fila("p1", "p2", "p3", "p4", "segredo", "sk-chave")
    chamou = []
    assert cfg.configurar(env, perguntar=perguntar, segredo=segredo, drive=lambda: chamou.append(1))
    v = dotenv_values(env)
    assert v["AUTOMATION_MODE"] == "ASSISTED" and v["AI_PROVIDER"] == "openai" and v["OPENAI_API_KEY"] == "sk-chave"
    assert chamou == [1]


def test_computador_novo_com_o_arquivo_arrastado(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    modelo = tmp_path / ".env.example"
    modelo.write_text("IGUT_API_USER=\nIGUT_API_PASS=\n", encoding="utf-8")
    origem = tmp_path / "pen drive" / ".env"
    origem.parent.mkdir()
    origem.write_text("IGUT_API_USER=api\nIGUT_API_PASS='s3gredo #'\n", encoding="utf-8")
    env = tmp_path / "sistema" / ".env"
    perguntar = fila("1", str(tmp_path / "nao-existe.env"), str(origem.parent), f'"{modelo}"', f'"{origem}"')
    assert cfg.configurar(env, perguntar=perguntar, segredo=fila(), drive=nao_autoriza)
    assert env.read_bytes() == origem.read_bytes()
    saida = capsys.readouterr().out
    assert saida.count("[PROBLEMA]") == 3  # arquivo que não existe, a pasta e o modelo sem senhas
    assert "s3gredo" not in saida


def test_trocar_uma_senha_mantem_todo_o_resto(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    antes = ("# anotação da clínica\nIGUT_API_USER=antigo\nIGUT_API_PASS=velha\nAUTOMATION_MODE=ASSISTED\n"
             "PAINEL_SENHA_MEDICO=medico123\nPAINEL_SENHA_EQUIPE=equipe123\nOUTRA_COISA=fica\n")
    env.write_text(antes, encoding="utf-8")
    perguntar = fila("", "", "", "", "", "", "", "")  # ENTER em tudo: mantém (e não troca as senhas do painel)
    segredo = fila("senha nova", "", "", "", "", "")
    assert cfg.configurar(env, perguntar=perguntar, segredo=segredo, drive=nao_autoriza)
    v = dotenv_values(env)
    assert v["IGUT_API_PASS"] == "senha nova" and v["IGUT_API_USER"] == "antigo"
    assert v["AUTOMATION_MODE"] == "ASSISTED" and v["PAINEL_SENHA_MEDICO"] == "medico123" and v["OUTRA_COISA"] == "fica"
    assert env.read_text(encoding="utf-8").startswith("# anotação da clínica\n")


def test_senhas_do_painel_pedem_confirmacao() -> None:
    segredo = fila("curta", "boa-senha", "outra", "boa-senha", "boa-senha")
    assert cfg.senha_nova(segredo, "do MÉDICO") == "boa-senha"


def test_modelo_do_env_nao_tem_senha_e_tem_o_que_o_programa_le() -> None:
    texto = (ROOT / "tenants" / "nova-gesta" / ".env.example").read_text(encoding="utf-8")
    v = dotenv_values(stream=io.StringIO(texto))
    segredos = [k for k in v if re.search(r"(_USER|_PASS|_KEY|_SECRET|_TOKEN|SENHA_\w+|_FOLDER_ID|_CLIENT_ID)$", k)]
    assert segredos and all(v[k] in ("", None) for k in segredos if k != "CRM_WEBHOOK_API_KEY")
    for _, _, campos in cfg.PASSOS:
        for chave, _, _ in campos:
            assert chave in v, f"{chave} falta no .env.example"
    assert v["AUTOMATION_MODE"] in cfg.MODOS and v["GOOGLE_DRIVE_AUTH_MODE"] == "oauth2"


def test_atalhos_do_windows_vao_para_o_github_com_crlf() -> None:
    regras = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.bat text eol=crlf" in regras
