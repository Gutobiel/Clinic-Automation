"""A janela do painel nunca some sem explicar (o Lucas viu o INICIAR_PAINEL.bat "fechar sozinho", 29/12/2026)."""
from __future__ import annotations

import socket

import pytest

from scripts import iniciar_painel


@pytest.fixture
def pronto(monkeypatch, tmp_path):
    """Um computador já configurado: não abre navegador, não espera e escreve o registro numa pasta de teste."""
    monkeypatch.setattr(iniciar_painel, "ROOT", tmp_path)
    (tmp_path / "tenants" / "nova-gesta").mkdir(parents=True)
    (tmp_path / "tenants" / "nova-gesta" / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("TENANT_SLUG", "nova-gesta")
    for chave in ("PAINEL_SENHA_MEDICO", "PAINEL_SENHA_EQUIPE"):
        monkeypatch.setenv(chave, "teste")
    monkeypatch.setenv("PAINEL_SEM_NAVEGADOR", "1")
    monkeypatch.setattr(iniciar_painel.time, "sleep", lambda s: None)
    monkeypatch.setattr("builtins.input", lambda *_: "")
    abertos: list[str] = []
    monkeypatch.setattr(iniciar_painel.webbrowser, "open", abertos.append)
    with socket.socket() as livre:
        livre.bind(("127.0.0.1", 0))
        porta = livre.getsockname()[1]
    monkeypatch.setenv("PAINEL_PORTA", str(porta))
    return porta, abertos, lambda: (tmp_path / "data" / "painel_inicio.log").read_text(encoding="utf-8")


def test_segundo_clique_explica_que_o_painel_ja_esta_aberto(pronto, monkeypatch, capsys) -> None:
    porta, abertos, registro = pronto
    monkeypatch.setattr(iniciar_painel, "responde", lambda url: True)
    with socket.socket() as outro:
        outro.bind(("127.0.0.1", porta))
        outro.listen()
        iniciar_painel.main()
    assert "já está aberto em OUTRA janela" in capsys.readouterr().out and len(abertos) == 1
    assert "já estava aberto" in registro()


@pytest.mark.parametrize("erro", [SystemExit(1), RuntimeError("falhou")])
def test_se_o_painel_parar_a_janela_espera_e_o_motivo_fica_guardado(pronto, monkeypatch, capsys, erro) -> None:
    _, _, registro = pronto

    def para(*_, **__):
        raise erro

    monkeypatch.setattr("uvicorn.run", para)
    with pytest.raises(SystemExit) as fim:
        iniciar_painel.main()
    assert fim.value.code == 1 and "O painel parou" in capsys.readouterr().out
    assert "painel aberto" in registro() and f"o painel parou: {type(erro).__name__}" in registro()
