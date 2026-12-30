"""Tabela código -> pedido (documento único de 29/12/2026, 3.2): vem dos casos autorizados e só vale com o ok do Lucas."""
import copy
import json
from pathlib import Path

import pytest

from core.domain.medical_order_catalog import CONFERIR, PREPARAR, MedicalOrderCatalog

REGRAS = json.loads((Path(__file__).parents[1] / "tenants/nova-gesta/medical_orders.json").read_text(encoding="utf-8"))
CONVENIOS = ["INAS - GDF", "SAUDE CAIXA"]
CAROTIDAS = "ECOGRAFIA DE ARTÉRIAS CARÓTIDAS E VERTEBRAIS COM DOPPLERFLUXOMETRIA"
CARDIO = "DOPPLER COLORIDO DAS ARETRIAS E CAROTIDAS"


def catalogo(liberado: bool) -> MedicalOrderCatalog:
    dados = copy.deepcopy(REGRAS)
    dados["aguarda_ok"]["liberado"] = liberado
    return MedicalOrderCatalog(dados)


def marcacao(convenio: str, codigos: list[str], tipo: str = "Procedimento - Ambulatorio", **mais) -> dict:
    return {
        "appointment_id": "1", "date": "2027-01-10", "appointment_type": tipo, "insurance": {"name": convenio},
        "patient": {"id": 1, "name": "Ana Exemplo", "cpf": "529.982.247-25"},
        "professional": {"id": 5, "name": "Marcos Exemplo", "specialty": "Ginecologista"}, "igut_codes": codigos, **mais,
    }


def test_no_arquivo_da_clinica_a_tabela_esta_liberada():
    """O Lucas liberou em 30/12/2026, com a condição de conferir nas guias antigas; `exemplos` diz quantas provam cada linha."""
    assert REGRAS["aguarda_ok"]["liberado"] is True
    assert set(REGRAS["aguarda_ok"]["codigos"]) <= set(REGRAS["aguarda_ok"]["exemplos"])


@pytest.mark.parametrize("convenio", CONVENIOS)
@pytest.mark.parametrize(("codigos", "exames", "cid"), [
    (["40901262"], [None], "Z34"),
    (["40901262", "40901300", "40901386"], [None], "Z34"),
    (["40901254", "40901300", "40901386"], [None], "Z34"),
    (["40901106", "40901360"], ["ECOCARDIOGRAMA", CARDIO], "I10"),
    (["40101010"], ["ECG CONVENCIONAL"], "I10"),
    (["40901106", "40101010", "40901360"], ["ECOCARDIOGRAMA", "ECG CONVENCIONAL", CARDIO], "I10"),
    (["40901300", "40901386", "40901114", "40901211"],
     ["ECOGRAFIA TRANSVAGINAL COM DOPPLER FLUXOMETRIA", "ECOGRAFIA MAMÁRIA BILATERAL", "ECOGRAFIA AXILAR BILATERAL"], "Z01.4"),
    (["40901211", "40901360"], ["ECOGRAFIA AXILAR BILATERAL", CAROTIDAS], "Z01.4"),
])
def test_codigo_vira_o_pedido_que_a_equipe_usa_so_depois_do_ok(convenio, codigos, exames, cid):
    antes, depois = (catalogo(ok).plan(marcacao(convenio, codigos)) for ok in (False, True))
    assert antes.decisao == CONFERIR and "depois do ok do Lucas" in antes.motivo and antes.proposta
    assert not antes.exames, "Sem o ok, nada pode ser preparado."
    assert depois.decisao == PREPARAR, depois.motivo
    assert [m for e in depois.exames for m in (e.marcar or [None])] == exames
    assert depois.cids == [cid]


@pytest.mark.parametrize(("convenio", "exame", "cid"), [("INAS - GDF", CAROTIDAS, "Z01.4"), ("SAUDE CAIXA", CARDIO, "I10")])
def test_carotida_sozinha_segue_o_costume_de_cada_convenio(convenio, exame, cid):
    plano = catalogo(True).plan(marcacao(convenio, ["40901360"]))
    assert (plano.exames[0].marcar, plano.cids) == ([exame], [cid])


@pytest.mark.parametrize("convenio", CONVENIOS)
def test_colposcopia_e_o_modelo_do_relatorio(convenio):
    """GDF: 3 casos. Saúde Caixa: 1 caso, de 29/12/2026, com o mesmo relatório e o mesmo CID."""
    for codigos in (["41301544"], ["41301544", "41301552", "40201023"]):
        antes, plano = (catalogo(ok).plan(marcacao(convenio, codigos)) for ok in (False, True))
        assert antes.decisao == CONFERIR and antes.proposta
        assert plano.decisao == PREPARAR and plano.relatorio.modelo == "COLPO/VULVO/ANUS" and plano.cids == ["Z01.4"]


@pytest.mark.parametrize(("com_caso", "sem_caso"), [CONVENIOS, CONVENIOS[::-1]])
def test_sem_caso_anterior_no_convenio_fica_com_uma_pessoa(com_caso, sem_caso):
    for ok in (False, True):
        dados = copy.deepcopy(REGRAS)
        dados["aguarda_ok"]["liberado"] = ok
        dados["aguarda_ok"]["exemplos"]["41301544"] = {com_caso.removeprefix("INAS - "): 3}
        plano = MedicalOrderCatalog(dados).plan(marcacao(sem_caso, ["41301544"]))
        assert plano.decisao == CONFERIR and "Não há caso anterior autorizado neste convênio" in plano.motivo and not plano.proposta


@pytest.mark.parametrize("convenio", CONVENIOS)
@pytest.mark.parametrize("codigo", ["31303293", "31303269", "31303072"])
def test_diu_implante_e_polipo_usam_so_o_pedido_que_o_medico_escreveu(convenio, codigo):
    """Mudou em 30/12/2026 (Lucas): antes ia sempre para uma pessoa. O sistema continua sem escrever este pedido (test_pedido_do_medico.py)."""
    for ok in (False, True):
        plano = catalogo(ok).plan(marcacao(convenio, [codigo]))
        assert plano.decisao == PREPARAR and not plano.proposta and plano.appointment["pedido_do_medico"] and "médico já escreveu" in plano.resumo()
        assert plano.cids == [] and not plano.exames  # o CID só vem do que o médico assinou


@pytest.mark.parametrize("convenio", CONVENIOS)
def test_codigo_desconhecido_junto_nao_vira_pedido_pela_metade(convenio):
    plano = catalogo(True).plan(marcacao(convenio, ["40901262", "99999999"]))
    assert plano.decisao == CONFERIR and "99999999" in plano.motivo


@pytest.mark.parametrize("convenio", CONVENIOS)
def test_o_que_ja_funcionava_nao_muda_com_o_ok(convenio):
    for codigos in (["40901300"], ["41301099"], ["40901300", "40901386"], ["40901246"], ["40901254"],
                    ["40901114", "40901122", "40901203", "40901211", "40901300", "40901386"]):
        antes, depois = (catalogo(ok).plan(marcacao(convenio, codigos)) for ok in (False, True))
        assert antes.decisao == depois.decisao == PREPARAR and antes.resumo() == depois.resumo() and antes.cids == depois.cids


@pytest.mark.parametrize("convenio", CONVENIOS)
@pytest.mark.parametrize("trimestre", ["I", "II"])
def test_morfologica_escrita_na_agenda_leva_os_tres_exames_e_os_tres_codigos(convenio, trimestre):
    cat = catalogo(True)
    plano = cat.plan(marcacao(convenio, [], f"Ecografia morfológica do {trimestre} trimestre"))
    assert plano.decisao == PREPARAR and plano.exames[0].marcar is None
    primeiro = "40901254" if trimestre == "I" else "40901262"
    assert cat.default_codes(plano)[0] == [primeiro, "40901300", "40901386"]


def test_estado_da_agenda_vale_mais_que_a_tabela():
    plano = catalogo(True).plan(marcacao("INAS - GDF", ["40901262"], status_avulso="Autorização Negada"))
    assert plano.decisao == CONFERIR and "negada" in plano.motivo
