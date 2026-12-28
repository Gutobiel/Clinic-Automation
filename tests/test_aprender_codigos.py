"""Código do exame aprendido com as guias que a equipe já autorizou: só vale quando é sempre o mesmo e está na lista do convênio."""
from scripts.aprender_codigos import codigo_aprendido

TABELA = {
    "exames": {
        "INAS - GDF | Ecografia > OBSTÉTRICA > ECOGRAFIA OBSTÉTRICA": {"codigos": ["40901238"], "vezes": 3, "de": 3, "certo": True},
        "INAS - GDF | Ecografia > COMBO": {"codigos": ["40901122"], "vezes": 2, "de": 3, "certo": False},
    },
    "convenios": {"INAS - GDF": ["40901238", "40901122"]},
}


def test_codigo_sempre_igual_e_na_lista_do_convenio_vale() -> None:
    codes, why = codigo_aprendido(TABELA, "INAS - GDF", "Ecografia > OBSTÉTRICA > ECOGRAFIA OBSTÉTRICA")
    assert codes == ["40901238"] and "3 de 3" in why


def test_codigo_dividido_ou_fora_da_lista_ou_outro_convenio_nao_vale() -> None:
    assert codigo_aprendido(TABELA, "INAS - GDF", "Ecografia > COMBO") == ([], "")  # a equipe usou códigos diferentes
    fora = {**TABELA, "convenios": {"INAS - GDF": ["99999999"]}}
    assert codigo_aprendido(fora, "INAS - GDF", "Ecografia > OBSTÉTRICA > ECOGRAFIA OBSTÉTRICA") == ([], "")
    assert codigo_aprendido(TABELA, "SAUDE CAIXA", "Ecografia > OBSTÉTRICA > ECOGRAFIA OBSTÉTRICA") == ([], "")
