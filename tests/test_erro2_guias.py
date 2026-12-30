"""Erro 2 do documento único (29/12/2026): antes de pedir uma guia, ver os três lugares e decidir por cada guia que já existe.

Pacientes, números e médicas são fictícios. As datas dos quatro casos são as do documento.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest
from test_benner_wes import _sem_portal
from test_gdf_com_pedido import CARTAO, CPF, HOJE, NOME, REGRAS, Portal, conector, pedido  # noqa: F401 - conector é fixture
from test_pedido_ate_autorizacao import drive, horario, igut, order_pdf, respostas, settings, tela  # noqa: F401 - fixtures

from core.connectors.benner_wes import benner_situation
from core.connectors.igut_api import IgutApiConnector
from core.connectors.igut_guides import IgutGuideCheck, _dia_no_nome, atendimento, tipo_do_arquivo
from core.connectors.igut_records import IgutRecords
from core.connectors.maida_gdf import gdf_situation
from core.domain.guide_decision import (
    ABERTO,
    ANALISE,
    ABERTO,
    AUTORIZADA,
    CANCELADA,
    COMECADA,
    DESMARCADO,
    DOCUMENTOS,
    ESPERAR,
    EXECUTADA,
    FALTOU,
    FUTURO,
    NEGADA,
    NOVA,
    PARCIAL,
    PESSOA,
    REALIZADO,
    RETORNO,
    SEM_RETORNO,
    USAR,
    Atendimento,
    Decisao,
    Guia,
    Situacao,
    decidir,
    retorno,
)

DRA, OUTRA = "Dra. Ana Exemplo Souza", "Dra. Bia Modelo Lima"
DIA = date(2027, 1, 14)
HOJE_ = date(2026, 12, 29)
CONV = pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])


def atend(dia: date = DIA, aid: str = "1", situacao: str = FUTURO, medico: str = DRA, consulta: bool = True, **mais) -> Atendimento:
    return Atendimento(aid, dia, "10:00", situacao, medico, consulta, **mais)


def guia(numero: str = "11111111", dia: date = date(2026, 12, 28), situacao: str = AUTORIZADA, consulta: bool = True, codigos: tuple = (), **mais) -> Guia:
    return Guia(numero, dia, situacao, frozenset(codigos), consulta, **mais)


def decide(guias: list[Guia], *, outros: list[Atendimento] = (), ligados: dict | None = None, este: Atendimento | None = None, codigos: set = frozenset(),
           com_numero: set = frozenset()) -> Decisao:
    return decidir(guias, Situacao(este or atend(), list(outros), ligados or {}, set(com_numero)), codigos, HOJE_)


# ---------------------------------------------------------------------- a tabela do documento


def test_livre_do_mesmo_procedimento_e_usada() -> None:
    d = decide([guia(situacao=EXECUTADA, validade=date(2027, 2, 26))])
    assert (d.fazer, d.numero) == (USAR, "11111111")  # "executada" sozinha não prova que foi usada


def test_ja_usada_em_atendimento_realizado_pede_nova() -> None:
    feito = atend(date(2026, 12, 28), "2", REALIZADO)
    assert decide([guia(situacao=EXECUTADA)], outros=[feito], ligados={"11111111": [feito]}).fazer == NOVA
    # Sem o número no iGUT: executada no portal E atendida depois da data dela, com a mesma médica.
    assert decide([guia(situacao=EXECUTADA)], outros=[feito]).fazer == NOVA


@pytest.mark.parametrize(("dia", "hora", "pedida", "numero"), [
    (date(2027, 1, 14), date(2027, 1, 5), date(2026, 12, 29), "90000001"),  # 14/01 10:15: a guia é do atendimento de 05/01
    (date(2027, 1, 15), date(2027, 1, 4), date(2026, 12, 28), "90000002"),  # 15/01 11:00: a guia é do atendimento de 04/01
])
def test_ligada_a_outro_atendimento_marcado_pede_nova_para_este(dia: date, hora: date, pedida: date, numero: str) -> None:
    dono = atend(hora, "2")
    d = decide([guia(numero, pedida)], este=atend(dia), outros=[dono], ligados={numero: [dono]})
    assert d.fazer == NOVA and f"{hora:%d/%m/%Y}" in d.motivo


@pytest.mark.parametrize(("dia", "pedida", "numero"), [
    (date(2027, 1, 13), date(2026, 12, 22), "10000003"), (date(2027, 1, 19), date(2026, 12, 21), "10000004"),
])
def test_executada_de_dezembro_so_e_antiga_se_houve_atendimento(dia: date, pedida: date, numero: str) -> None:
    """Casos de 13/01 e 19/01 do documento: guia de consulta executada em 21 e 22/12."""
    g = guia(numero, pedida, EXECUTADA, validade=pedida + timedelta(days=60))
    feito = atend(pedida, "2", REALIZADO)
    assert decide([g], este=atend(dia), outros=[feito], ligados={numero: [feito]}).fazer == NOVA  # foi a consulta daquele dia
    assert decide([g], este=atend(dia)).fazer == USAR  # ninguém foi atendido depois dela: é a guia deste atendimento
    assert decide([g], este=atend(dia), ligados={numero: [atend(dia)]}).fazer == USAR


@pytest.mark.parametrize(("situacao", "fazer"), [(ANALISE, ESPERAR), (NEGADA, PESSOA), (CANCELADA, NOVA), (PARCIAL, PESSOA), (COMECADA, PESSOA)])
def test_cada_situacao_do_portal(situacao: str, fazer: str) -> None:
    d = decide([guia(situacao=situacao)])
    assert d.fazer == fazer and "11111111" in d.motivo and "28/12/2026" in d.motivo  # sempre com número e data


def test_vencida_antes_do_atendimento_pede_nova() -> None:
    assert decide([guia(validade=date(2027, 1, 13))]).fazer == NOVA
    assert decide([guia(validade=DIA)]).fazer == USAR  # vale até o próprio dia


@pytest.mark.parametrize("situacao", [AUTORIZADA, EXECUTADA])
def test_guia_de_atendimento_que_ninguem_finalizou_nao_e_deste(situacao: str) -> None:
    parado = atend(date(2026, 12, 29), "2", ABERTO)
    d = decide([guia(situacao=situacao)], outros=[parado], ligados={"11111111": [parado]})
    assert d.fazer == NOVA and "29/12/2026" in d.motivo and "11111111" in d.motivo and "não foi finalizado" in d.motivo
    # Negada ou em análise, ligada a outro: não é o caso de pedir outra sem ver.
    assert decide([guia(situacao=ANALISE)], outros=[parado], ligados={"11111111": [parado]}).fazer == PESSOA


# ---------------------------------------------------------------------- sem como saber de quem é, vai guia nova (Lucas, 30/12/2026)

TRIAGEM, COLETA = "41401514", "41301099"


@pytest.mark.parametrize("situacao", [AUTORIZADA, EXECUTADA])
def test_paciente_ja_atendida_depois_da_guia_pede_nova(situacao: str) -> None:
    d = decide([guia(situacao=situacao)], outros=[atend(date(2026, 12, 28), "2", REALIZADO)])
    assert d.fazer == NOVA and "foi usada no atendimento de 28/12/2026" in d.motivo


@pytest.mark.parametrize("codigo", [TRIAGEM, COLETA])
def test_triagem_usada_com_outra_medica_nao_parece_livre(codigo: str) -> None:
    """Caso real (13/01/2027): pedidas em 15/12 em nome do Dr. Marcondes e usadas em 17/12 com outra médica; as de 22/12 são da falta de 23/12."""
    tipo = {TRIAGEM: "TRIAGEM", COLETA: "ROTINA PREVENTIVO"}[codigo]
    feita = atend(date(2026, 12, 17), "2", REALIZADO, OUTRA, consulta=False, tipo=tipo)
    laboratorio = atend(date(2026, 12, 17), "3", REALIZADO, "LABORATORIO", consulta=False, tipo="ROTINA PREVENTIVO")
    falta = atend(date(2026, 12, 23), "4", FALTOU, OUTRA, consulta=False, tipo=tipo)
    este = atend(date(2027, 1, 13), consulta=False, medico=OUTRA, tipo=tipo)
    velha, nova = [guia(n, dia, EXECUTADA, consulta=False, codigos=(codigo,), medico=DRA) for n, dia in (("10", date(2026, 12, 15)), ("20", date(2026, 12, 22)))]
    d = decide([velha], este=este, outros=[feita, laboratorio], codigos={codigo})
    assert d.fazer == NOVA and "17/12/2026" in d.motivo
    d = decide([velha, nova], este=este, outros=[feita, laboratorio, falta], ligados={"20": [falta]}, codigos={codigo})
    assert (d.fazer, d.numero) == (USAR, "20")  # a da falta continua valendo
    assert decide([velha], este=este, outros=[laboratorio], codigos={codigo}).fazer == USAR  # o laboratório não gasta a guia da clínica


def test_cada_atendimento_feito_gasta_uma_guia() -> None:
    """Caso real (05/01/2027): duas triagens pedidas, em 21 e 23/12, e uma feita, em 29/12. A outra é a de 05/01."""
    este = atend(date(2027, 1, 5), consulta=False, tipo="TRIAGEM")
    feita = atend(date(2026, 12, 29), "2", REALIZADO, consulta=False, tipo="TRIAGEM")
    guias = [guia(n, dia, EXECUTADA, consulta=False, codigos=(TRIAGEM,)) for n, dia in (("10", date(2026, 12, 21)), ("20", date(2026, 12, 23)))]
    d = decide(guias, este=este, outros=[feita], codigos={TRIAGEM})
    assert (d.fazer, d.numero) == (USAR, "20")
    # Sobraram duas para uma feita: a conta não fecha, e nenhuma é reaproveitada.
    assert decide([guia("05", date(2026, 12, 20), EXECUTADA, consulta=False, codigos=(TRIAGEM,)), *guias], este=este, outros=[feita], codigos={TRIAGEM}).fazer == NOVA


def test_guia_de_nutricao_com_oximetria_nao_e_a_da_triagem() -> None:
    """Caso real (06/01/2027): a guia de nutrição de 04/11 tinha a oximetria no meio, e a triagem parava por causa dela."""
    este = atend(date(2027, 1, 6), consulta=False, tipo="TRIAGEM")
    nutricao = guia("10", date(2026, 11, 4), consulta=False, codigos=("20101023", "20101090", "20101104", "41401026", TRIAGEM))
    assert decide([nutricao], este=este, codigos={TRIAGEM}).fazer == NOVA
    # Triagem e coleta juntas em uma guia só: continua com uma pessoa, para não pedir em dobro.
    juntas = guia("20", date(2026, 12, 28), consulta=False, codigos=(TRIAGEM, COLETA))
    assert decide([juntas], este=este, codigos={TRIAGEM}).fazer == PESSOA
    # Metade de um combo dividido em duas guias: também.
    assert decide([guia("30", date(2026, 12, 28), consulta=False, codigos=("40901122", "40901203"))], este=este, codigos={"40901122", "40901203", "40901300"}).fazer == PESSOA


@pytest.mark.parametrize("codigos,este", [((), None), ((TRIAGEM,), atend(DIA, consulta=False, tipo="TRIAGEM"))])
def test_guia_solta_ha_mais_de_30_dias_pede_nova(codigos: tuple, este) -> None:
    """Casos reais (20 e 21/01/2027, Saúde Caixa): guias de outubro, sem médico e sem atendimento. Lucas, 30/12/2026: sem como saber, cria uma nova."""
    mais = {"consulta": False, "codigos": codigos} if codigos else {}
    velha, nova = (guia("10", HOJE_ - timedelta(days=n), medico="", **mais) for n in (31, 30))
    d = decide([velha], este=este, codigos=set(codigos))
    assert d.fazer == NOVA and "não dá para saber" in d.motivo
    assert decide([nova], este=este, codigos=set(codigos)).fazer == USAR  # recente: a equipe pediu e ainda não lançou o número
    # A de um atendimento que não aconteceu tem dono conhecido: continua valendo.
    falta = atend(HOJE_ - timedelta(days=20), "2", FALTOU, consulta=not codigos, tipo="TRIAGEM" if codigos else "")
    assert decide([velha], este=este, outros=[falta], ligados={"10": [falta]}, codigos=set(codigos)).fazer == USAR


def test_retorno_com_guia_tambem_gasta() -> None:
    """Caso real (05/01/2027): a equipe pediu guia para os retornos de 17 e 24/12."""
    voltas = [atend(date(2026, 12, d), str(d), REALIZADO, consulta=False, tipo="RETORNO") for d in (17, 24)]
    guias = [guia(n, dia, EXECUTADA, medico=DRA) for n, dia in (("10", date(2026, 12, 16)), ("20", date(2026, 12, 23)))]
    assert decide(guias, este=atend(date(2027, 1, 5)), outros=voltas).fazer == NOVA


def test_guia_da_falta_com_outra_medica_pede_nova() -> None:
    """Casos reais (05/01 e 15/01/2027): a guia era da consulta com outra médica, a que a paciente faltou."""
    falta = atend(date(2026, 12, 21), "2", FALTOU, OUTRA)
    d = decide([guia("10", date(2026, 12, 18), EXECUTADA, medico=OUTRA)], outros=[falta], ligados={"10": [falta]})
    assert d.fazer == NOVA and OUTRA in d.motivo
    # O portal diz o nome de quem assina: quem manda é o médico da agenda.
    minha = atend(date(2026, 12, 21), "2", FALTOU)
    assert decide([guia("10", date(2026, 12, 18), EXECUTADA, medico=OUTRA)], outros=[minha], ligados={"10": [minha]}).fazer == USAR


def test_falta_marcada_em_um_horario_vale_para_a_triagem_do_mesmo_dia() -> None:
    """Caso real (17/11/2026): "Faltou" só no preventivo; a triagem ficou sem finalizar."""
    este = atend(date(2027, 1, 13), consulta=False, tipo="TRIAGEM")
    preventivo = atend(date(2026, 12, 23), "2", FALTOU, consulta=False, tipo="ROTINA PREVENTIVO")
    triagem = atend(date(2026, 12, 23), "3", ABERTO, consulta=False, tipo="TRIAGEM")
    g = guia("10", date(2026, 12, 22), EXECUTADA, consulta=False, codigos=(TRIAGEM,))
    d = decide([g], este=este, outros=[preventivo, triagem], ligados={"10": [triagem]}, codigos={TRIAGEM})
    assert d.fazer == USAR and "faltou" in d.motivo
    # Se ela veio para outra coisa no mesmo dia, não dá para saber: vai guia nova.
    veio = atend(date(2026, 12, 23), "4", REALIZADO, consulta=False, tipo="ECOGRAFIA")
    assert decide([g], este=este, outros=[preventivo, triagem, veio], ligados={"10": [triagem]}, codigos={TRIAGEM}).fazer == NOVA


@pytest.mark.parametrize("codigo,tipo", [(TRIAGEM, "TRIAGEM"), (COLETA, "ROTINA PREVENTIVO")])
def test_triagem_e_coleta_feitas_na_consulta_sem_horario_na_agenda(codigo: str, tipo: str) -> None:
    """Casos reais: a coleta pedida em 27/11 (GDF) e a triagem de 02/12 (Saúde Caixa), no mesmo dia da consulta. A agenda só tinha a consulta."""
    este = atend(date(2027, 1, 12), consulta=False, medico=OUTRA, tipo=tipo)
    consulta = atend(date(2026, 12, 2), "2", REALIZADO, OUTRA, tipo="CONSULTA 30 MIN")
    g = guia("10", date(2026, 12, 2), consulta=False, codigos=(codigo,))
    d = decide([g], este=este, outros=[consulta], codigos={codigo}, com_numero={"2"})  # o número da consulta é o da guia da consulta
    assert d.fazer == NOVA and "02/12/2026" in d.motivo
    # A triagem daquele dia tinha horário e guia próprios: esta sobrou.
    com_horario = atend(date(2026, 12, 2), "3", REALIZADO, OUTRA, consulta=False, tipo=tipo)
    assert decide([g], este=este, outros=[consulta, com_horario], codigos={codigo}, com_numero={"2", "3"}).fazer == USAR
    # Terapia semanal e nutrição não levam triagem nem coleta.
    psico = atend(date(2026, 12, 9), "4", REALIZADO, OUTRA, tipo="CONSULTA SEMANAL")
    assert decide([g], este=este, outros=[psico], codigos={codigo}).fazer == USAR


def test_vencida_de_quem_ja_veio_depois_pede_nova() -> None:
    """Casos reais (12/01 e 22/01/2027): guias de outubro, vencidas, de pacientes que já vieram às consultas de novembro e dezembro."""
    veio = atend(date(2026, 11, 23), "2", REALIZADO)
    velha = guia("10", date(2026, 10, 22), EXECUTADA, validade=date(2026, 12, 21))
    s = Situacao(atend(), [veio], com_numero={"2"})  # a consulta de novembro tem a guia dela
    assert decidir([velha], s, frozenset(), HOJE_).fazer == NOVA
    triagem = guia("10", date(2026, 10, 22), EXECUTADA, consulta=False, codigos=(TRIAGEM,), validade=date(2026, 12, 21))
    assert decidir([triagem], Situacao(atend(consulta=False), [veio], com_numero={"2"}), {TRIAGEM}, HOJE_).fazer == NOVA


@pytest.mark.parametrize("situacao", [AUTORIZADA, EXECUTADA])
def test_atendimento_com_outra_guia_lancada_nao_gastou_esta(situacao: str) -> None:
    """Casos reais (20/01/2027, Saúde Caixa): a consulta feita depois tinha outra guia lançada, e o aviso dizia "sem número de guia"."""
    feita = atend(date(2026, 12, 29), "2", REALIZADO)
    s = Situacao(atend(), [feita])
    assert decidir([guia(situacao=situacao)], s, frozenset(), HOJE_).fazer in (PESSOA, NOVA)  # sem número nenhum: pode ter sido com esta
    s.com_numero = {"2"}
    assert decidir([guia(situacao=situacao)], s, frozenset(), HOJE_).fazer == USAR


@pytest.mark.parametrize("nao_aconteceu", [FALTOU, DESMARCADO])
def test_guia_de_atendimento_que_nao_aconteceu(nao_aconteceu: str) -> None:
    """Casos reais: 95000120 (Saúde Caixa, consulta de 04/01 desmarcada, livre) e 13000562 (GDF, falta em 23/12, "executada")."""
    dono = atend(date(2026, 12, 29), "2", nao_aconteceu)
    preso = {"outros": [dono], "ligados": {"11111111": [dono]}}
    for situacao in (AUTORIZADA, EXECUTADA):  # no GDF, todas ficam "executadas" segundos depois do pedido
        d = decide([guia(situacao=situacao)], **preso)
        assert d.fazer == USAR and nao_aconteceu in d.motivo and "29/12/2026" in d.motivo and "11111111" in d.motivo
    assert decide([guia(validade=date(2027, 1, 13))], **preso).fazer == NOVA  # venceu antes deste
    assert "negou" in decide([guia(situacao=NEGADA)], **preso).motivo
    # Era consulta com outra médica: não passa sozinha para esta. Serve o nome que o portal diz ou, sem ele, o da agenda.
    dela = atend(date(2026, 12, 29), "2", nao_aconteceu, medico=OUTRA)
    assert decide([guia()], outros=[dela], ligados={"11111111": [dela]}).fazer == NOVA
    # Só uma parte dos exames: também não.
    exame, parte = atend(consulta=False), atend(date(2026, 12, 29), "2", nao_aconteceu, consulta=False)
    d = decide([guia(consulta=False, codigos=("40901300",))], este=exame, outros=[parte], ligados={"11111111": [parte]}, codigos={"40901300", "40901386"})
    assert d.fazer == PESSOA
    # A paciente já foi atendida depois, sem número no iGUT: pode ter sido com esta guia.
    feita = atend(date(2027, 1, 5), "3", REALIZADO)
    assert decide([guia()], outros=[dono, feita], ligados={"11111111": [dono]}).fazer == NOVA


def test_guia_da_equipe_que_venceu_antes_do_dia_nao_gera_outra_sozinha() -> None:
    """Caso real (28/12/2026): consulta, triagem e coleta pedidas pela equipe em 21/10, executadas, com data até 20/12. O sistema
    leu "vencida" e pediu as três de novo. Ligada ao próprio atendimento e executada, quem decide é uma pessoa."""
    este = atend(date(2026, 12, 28))
    velha = guia("10000005", date(2026, 10, 21), EXECUTADA, validade=date(2026, 12, 20))
    assert decide([velha], este=este, ligados={"10000005": [este]}).fazer == PESSOA
    assert decide([velha], este=este).fazer == PESSOA  # a equipe não lançou o número, e ninguém foi atendido com ela


def test_exame_compara_os_codigos() -> None:
    este, eco = atend(consulta=False), {"40901300", "40901386"}
    exame = lambda *c, **k: guia(consulta=False, codigos=c, **k)  # noqa: E731
    assert decide([exame("41401514")], este=este, codigos=eco).fazer == NOVA  # guia de triagem não tem nada com a ecografia
    assert decide([exame(*eco)], este=este, codigos=eco).fazer == USAR
    assert decide([exame("40901300")], este=este, codigos=eco).fazer == PESSOA  # só uma parte dos exames
    assert decide([guia()], este=este, codigos=eco).fazer == NOVA  # guia de consulta


def test_consulta_com_outra_medica_nao_impede() -> None:
    dela = atend(date(2027, 1, 8), "2", medico=OUTRA)
    assert decide([guia(medico=OUTRA)], outros=[dela]).fazer == NOVA
    d = decide([guia(medico=OUTRA)])
    assert d.fazer == PESSOA and OUTRA in d.motivo  # não achei a consulta dela


def test_duas_guias_livres_avisa_da_repetida() -> None:
    d = decide([guia("11111111", date(2026, 12, 20)), guia("22222222")])
    assert (d.fazer, d.numero) == (USAR, "22222222") and "11111111" in d.motivo and "ATENÇÃO" in d.motivo


def test_negada_antiga_com_outra_pedida_depois_ja_foi_resolvida() -> None:
    assert decide([guia("1", date(2026, 12, 1), NEGADA), guia("2", date(2026, 12, 5), ANALISE)]).fazer == ESPERAR


# ---------------------------------------------------------------------- retorno

PRAZO = {"retorno": 15}  # nos dois convênios; depois disso não é mais retorno, e ninguém precisa decidir (Lucas, 30/12/2026)


@pytest.mark.parametrize(("dias", "fazer"), [(1, RETORNO), (15, RETORNO), (16, SEM_RETORNO), (30, SEM_RETORNO), (31, SEM_RETORNO)])
def test_prazo_de_retorno(dias: int, fazer: str) -> None:
    antes = atend(DIA - timedelta(days=dias), "2", REALIZADO)
    assert retorno(atend(), [antes], PRAZO)[0] == fazer


@pytest.mark.parametrize(("dias", "situacao", "gestacao", "fazer"), [
    (15, FUTURO, False, RETORNO),  # caso real: 05/01 e 20/01/2027, as duas ainda por acontecer
    (15, REALIZADO, False, RETORNO),  # a primeira aconteceu: esta é retorno, sem guia
    (15, FALTOU, False, SEM_RETORNO),  # não aconteceu: precisa de guia
    (16, FUTURO, False, SEM_RETORNO),
    (7, FUTURO, True, SEM_RETORNO),  # pré-natal: consultas seguidas, cada uma com a guia dela
])
def test_consulta_marcada_antes_desta_pode_virar_retorno(dias: int, situacao: str, gestacao: bool, fazer: str) -> None:
    este = atend(gestacao=gestacao)
    assert retorno(este, [atend(este.dia - timedelta(days=dias), "2", situacao)], PRAZO)[0] == fazer


def test_depois_do_parto_a_consulta_segue_o_prazo_comum() -> None:
    """Caso real: parto em 14/10, consultas em 05/01 e 20/01. O exame da gestação não deixa a consulta de janeiro ser pré-natal."""
    antes, exame = atend(DIA - timedelta(days=15), "2", REALIZADO), atend(DIA - timedelta(days=100), "3", REALIZADO, consulta=False, gestacao=True)
    parto = {"consulta": False, "gestacao": True, "parto": True}
    assert retorno(atend(), [antes, exame], PRAZO)[0] == SEM_RETORNO  # ainda grávida
    assert retorno(atend(), [antes, exame, atend(DIA - timedelta(days=98), "4", ABERTO, **parto)], PRAZO)[0] == RETORNO
    assert retorno(atend(), [antes, exame, atend(DIA - timedelta(days=98), "4", FALTOU, **parto)], PRAZO)[0] == SEM_RETORNO
    assert atendimento({"date": "2026-10-14", "appointment_type": "Acompanhamento Obstetrico"}, DIA).parto


def test_o_que_nao_e_retorno() -> None:
    antes = DIA - timedelta(days=10)
    assert retorno(atend(), [atend(antes, "2", REALIZADO, OUTRA)], PRAZO)[0] == SEM_RETORNO  # outra médica
    assert retorno(atend(), [atend(antes, "2", FALTOU)], PRAZO)[0] == SEM_RETORNO  # não foi atendida
    assert retorno(atend(), [atend(antes, "2", REALIZADO, consulta=False)], PRAZO)[0] == SEM_RETORNO  # fez um exame
    assert retorno(atend(gestacao=True), [atend(antes, "2", REALIZADO)], PRAZO)[0] == SEM_RETORNO  # pré-natal: consultas seguidas
    assert retorno(atend(), [atend(antes, "2", REALIZADO), atend(antes, "3", REALIZADO, consulta=False, gestacao=True)], PRAZO)[0] == SEM_RETORNO


# ---------------------------------------------------------------------- os arquivos da paciente


def test_dia_escrito_no_nome_do_arquivo() -> None:
    guardado = date(2026, 12, 28)
    assert _dia_no_nome("AUT CONSULTA/TRIAGEM - DRA ANA (05/01)", guardado) == date(2027, 1, 5)
    assert _dia_no_nome("AUT COLETA - DRA ANA 29/12", guardado) == date(2026, 12, 29)
    assert _dia_no_nome("AUT CONSULTA - DRA ANA (22/10)", date(2026, 10, 21)) == date(2026, 10, 22)
    assert _dia_no_nome("AUT CONSULTA", guardado) is None and _dia_no_nome("AUT (45/13)", guardado) is None


@pytest.mark.parametrize(("nome", "tipo", "serve"), [
    ("AUT CONSULTA/COLETA/TRIAGEM - DRA ANA", "coleta", True), ("AUT CONSULTA - DRA ANA", "triagem", False), ("AUT FISIO", "fisio", True),
    ("AUT COMBO - DR X", "exame", True), ("AUT TRIAGEM", "consulta", False),
])
def test_tipo_no_nome_do_arquivo(nome: str, tipo: str, serve: bool) -> None:
    assert tipo_do_arquivo(nome, tipo) is serve


def _marcado(aid: str, dia: str, tipo: str = "Consulta - 20 min", status: str = "Agendado", medico: str = DRA) -> dict:
    return {"appointment_id": aid, "date": dia, "time": "10:30", "appointment_type": tipo, "status": status, "confirmed_status": "",
            "professional": {"name": medico, "specialty": "Ginecologista"}}


@pytest.mark.parametrize("situacao", ["Finalizado", "Fila de Espera", "Em Andamento"])
def test_a_paciente_que_veio_conta_como_atendida(situacao: str) -> None:
    ontem, amanha = date.today() - timedelta(days=1), date.today() + timedelta(days=1)
    assert atendimento(_marcado("1", ontem.isoformat(), status=situacao), date.today()).situacao == REALIZADO
    assert atendimento(_marcado("1", ontem.isoformat()), date.today()).situacao == "não finalizado"
    assert atendimento(_marcado("1", amanha.isoformat()), date.today()).situacao == FUTURO
    for dito, fica in (("Faltou", FALTOU), ("Desmarcado", DESMARCADO), ("Cancelado", DESMARCADO), ("Confirmado", FUTURO)):
        assert atendimento({**_marcado("1", amanha.isoformat()), "confirmed_status": dito}, date.today()).situacao == fica


@CONV
async def test_fila_de_espera_entra_no_que_a_paciente_ja_fez(convenio: str, settings, monkeypatch) -> None:
    """Caso real (13000389, 18/12/2026): a consulta feita ficou em Fila de Espera no iGUT, e a guia dela parecia sem dono."""
    onde = {1: ("10", "Fila de Espera"), 2: ("20", "Finalizado"), 3: ("30", "Agendado"), 5: ("50", "Em Andamento")}

    async def buscar(self, method, path, body=None):
        aid, nome = onde[body["Agendamento.status"]]
        return {"data": [{"Agendamento": {"id": aid, "data": "2026-12-18", "status": nome}, "Convenio": {"nome": convenio}, "Medico": {"id": "9", "nome": DRA}}]}

    monkeypatch.setattr(IgutApiConnector, "_request", buscar)
    api = IgutApiConnector(settings)
    assert {a["appointment_id"] for a in await api.list_appointments_by_patient(patient_id="2", status=2)} == {"10", "20", "50"}
    assert [a["appointment_id"] for a in await api.list_appointments_by_patient(patient_id="2")] == ["30"]


def test_muitas_guias_antigas_nao_viram_um_texto_enorme() -> None:
    feito = atend(date(2026, 12, 29), "2", REALIZADO)
    d = decide([guia(f"1111111{n}", date(2026, 12, n)) for n in range(1, 8)], outros=[feito])
    assert d.fazer == NOVA and "11111117" in d.motivo and "11111116" in d.motivo and "Há outras mais antigas: nº 11111115" in d.motivo
    assert all(f"1111111{n}" in d.motivo for n in range(1, 8)) and d.motivo.count("foi usada no atendimento") == 2


@CONV
async def test_confere_no_igut_de_quem_e_cada_guia(convenio: str, tela, settings, igut) -> None:  # noqa: F811
    """Códigos e Guia (pelo registro do iGUT) e Arquivos e Imagens dizem de qual atendimento é o número."""
    _, page = await tela()
    pedida = date.today() - timedelta(days=5)
    amanha, depois = (date.today() + timedelta(days=1)).isoformat(), date.today() + timedelta(days=9)
    este = {**horario("Consulta - 20 min", conv=convenio), "date": depois.isoformat(), "professional": {"name": DRA, "specialty": "Ginecologista"}}

    def check(**mais) -> IgutGuideCheck:
        return IgutGuideCheck(IgutRecords(page), IgutApiConnector(settings), este, consulta=True, codigos={"10101012"}, **mais)

    g = guia("90000001", pedida)
    assert (await check().decidir([g])).fazer == USAR  # não está em lugar nenhum: é livre
    # Em Códigos e Guia de outro atendimento marcado.
    igut.appointments[3] = [_marcado("888", amanha)]
    igut.guides["888"] = {"ConsultaGuiaOperadora": "090000001"}
    d = await check().decidir([g])
    assert d.fazer == NOVA and "é do atendimento de" in d.motivo
    assert await check().de_outro(["90000001"], pedida) is True and await check().de_outro(["90000009"], pedida) is False
    # Consulta feita depois da guia: com outro número lançado, não gastou esta; sem número, foi com esta.
    igut.appointments = {2: [_marcado("999", (date.today() - timedelta(days=2)).isoformat(), status="Finalizado")], 3: []}
    igut.guides = {"999": {"ConsultaGuiaOperadora": "90000077"}}
    assert (await check().decidir([g])).fazer == USAR
    igut.guides.clear()
    assert (await check().decidir([g])).fazer == NOVA
    igut.appointments = {2: [], 3: [_marcado("888", amanha)]}
    # Só no arquivo que a equipe guardou, com o dia no nome e o número no PDF.
    igut.guides.clear()
    igut.patient_files[f"{pedida:%d/%m/%Y} AUT CONSULTA - DRA ANA ({date.fromisoformat(amanha):%d/%m})"] = order_pdf(["GUIA 90000001"], signer="")
    d = await check().decidir([g])
    assert d.fazer == NOVA and f"{date.fromisoformat(amanha):%d/%m/%Y}" in d.motivo
    # O arquivo é deste atendimento: usa a guia, e o PDF não sobe de novo.
    igut.patient_files = {f"{pedida:%d/%m/%Y} AUT CONSULTA - DRA ANA ({depois:%d/%m})": order_pdf(["GUIA 90000001"], signer="")}
    c = check()
    assert (await c.deste_atendimento("consulta")).dia == depois and await c.deste_atendimento("triagem") is None
    assert (await c.decidir([g])).fazer == USAR and c.pdf_no_igut
    # A equipe repetiu o número da consulta na triagem do mesmo dia: a guia da triagem foi usada ali, e não está livre.
    igut.patient_files.clear()
    feita = (date.today() - timedelta(days=2)).isoformat()
    igut.appointments = {2: [_marcado("701", feita, status="Finalizado", medico=OUTRA), _marcado("702", feita, "Triagem", "Finalizado", OUTRA)], 3: []}
    triagem = guia("90000055", pedida, EXECUTADA, consulta=False, codigos=(TRIAGEM,))
    da_triagem = {**este, "appointment_type": "Triagem"}
    for numeros, fazer in ((("90000044", "90000044"), NOVA), (("90000044", "90000066"), USAR), (("90000044", "000000"), NOVA)):
        igut.guides = {aid: {"ConsultaGuiaOperadora": n} for aid, n in zip(("701", "702"), numeros)}
        c = IgutGuideCheck(IgutRecords(page), IgutApiConnector(settings), da_triagem, consulta=False, codigos={TRIAGEM})
        assert (await c.decidir([triagem, guia("90000044", pedida, EXECUTADA, medico=OUTRA)])).fazer == fazer, numeros
    igut.appointments, igut.guides = {2: [], 3: [_marcado("888", amanha)]}, {}
    # As que o próprio sistema pediu (outro atendimento) também contam.
    igut.patient_files.clear()
    assert (await check(locais=[("90000001", "888")]).decidir([g])).fazer == NOVA
    # "Autorizado" sem número: só usa a que achar; se não achar nenhuma, uma pessoa.
    d = await check(autorizado=True).decidir([])
    assert d.fazer == PESSOA and "Autorizado" in d.motivo


@CONV
@pytest.mark.parametrize("lugares", [{"arquivos"}, {"registro", "codigos_e_guia"}], ids=["arquivos", "numero"])
async def test_lugar_que_nao_abre_nao_pede(convenio: str, lugares: set[str], tela, settings, igut) -> None:  # noqa: F811
    """O número da guia vem da tela Códigos e Guia ou, se ela falhar, do registro. Só sem os dois é que não dá para saber."""
    _, page = await tela()
    igut.closed_places = lugares
    este = {**horario("Consulta - 20 min", conv=convenio), "date": (date.today() + timedelta(days=9)).isoformat()}
    check = IgutGuideCheck(IgutRecords(page), IgutApiConnector(settings), este, consulta=True, codigos={"10101012"})
    with pytest.raises(Exception, match="não mostrou"):
        await check.decidir([guia("90000001", date.today() - timedelta(days=5))])


# ---------------------------------------------------------------------- os dois portais


class Combinado:
    """No lugar da conferência do iGUT: devolve a decisão combinada e guarda o que recebeu."""

    def __init__(self, fazer: str, dos_outros: set[str] = frozenset()) -> None:
        self.fazer, self.dos_outros, self.viu = fazer, dos_outros, []

    async def de_outro(self, numeros: list[str], _desde: date) -> bool:
        return bool(self.dos_outros & set(numeros))

    async def decidir(self, guias: list[Guia]) -> Decisao:
        self.viu = guias
        return Decisao(self.fazer, "Motivo da conferência.", guias[0] if guias else None)


async def _pede_gdf(conector, portal: Portal, tmp_path, check, consulta: bool = False) -> tuple[dict, list[str]]:  # noqa: F811
    numeros: list[str] = []
    async with conector(portal) as gdf:
        gdf.on_number = numeros.append
        if consulta:
            async def abrir() -> None:
                raise RuntimeError("abriu o formulário")

            gdf._open_consultation_form = abrir
            r = await gdf.authorize_consultation(card_number=CARTAO, patient_cpf=CPF, patient_name=NOME, guide_check=check, pdf_dest=tmp_path / "guia.pdf")
        else:
            r = await gdf.authorize_with_order(pedido(tmp_path), REGRAS, sent=lambda: portal.linha.append("aviso"), pdf_dest=tmp_path / "guia.pdf", guide_check=check)
    return r, numeros


async def test_gdf_usa_a_guia_livre_e_nao_envia(conector, tmp_path) -> None:  # noqa: F811
    portal = Portal()
    portal.guia(situacao="AUTORIZADA", dia=(date.today() - timedelta(days=40)).isoformat())  # a trava antiga só olhava 10 dias
    check = Combinado(USAR)
    r, _ = await _pede_gdf(conector, portal, tmp_path, check)
    assert (r["status"], r["guide_number"]) == ("AUTHORIZED", "13200001") and portal.enviados == [], r
    assert check.viu[0].codigos == {"41401514"} and check.viu[0].validade == date(2027, 1, 26)


async def test_gdf_consulta_livre_e_usada_com_a_validade(conector, tmp_path) -> None:  # noqa: F811
    portal = Portal()
    portal.guia(situacao="EXECUTADA", tipo="GUIA_DE_CONSULTA", dia=(date.today() - timedelta(days=20)).isoformat())
    check = Combinado(USAR)
    r, _ = await _pede_gdf(conector, portal, tmp_path, check, consulta=True)
    assert (r["status"], r["guide_number"], r["validity_date"]) == ("AUTHORIZED", "13200001", "26/01/2027"), r
    assert check.viu[0].consulta and check.viu[0].situacao == EXECUTADA


async def test_gdf_pessoa_nao_envia_e_nova_envia_uma_vez(conector, tmp_path) -> None:  # noqa: F811
    portal = Portal()
    portal.guia(dia=(date.today() - timedelta(days=3)).isoformat())
    r, _ = await _pede_gdf(conector, portal, tmp_path, Combinado(PESSOA))
    assert (r["status"], r["denial_reason"]) == ("NEEDS_PERSON", "Motivo da conferência.") and portal.enviados == []
    r, numeros = await _pede_gdf(conector, portal, tmp_path, Combinado(NOVA))
    assert (r["status"], r["guide_number"]) == ("AUTHORIZED", "13200002") and len(portal.enviados) == 1, r
    assert numeros == ["13200002"]  # guardado assim que a guia apareceu


async def test_gdf_confere_de_novo_logo_antes_de_enviar(conector, tmp_path) -> None:  # noqa: F811
    """Outro computador pede a mesma guia enquanto a tela é preenchida: nada é enviado."""
    portal = Portal()

    class NoMeio(Combinado):
        async def decidir(self, guias: list[Guia]) -> Decisao:
            portal.guia()  # apareceu depois da primeira conferência
            return await super().decidir(guias)

    r, _ = await _pede_gdf(conector, portal, tmp_path, NoMeio(NOVA))
    assert r["status"] == "NEEDS_PERSON" and "apareceu no GDF" in r["denial_reason"] and portal.enviados == [] and portal.linha == [], r


@pytest.mark.parametrize(("texto", "certo"), [
    ("AUTORIZADA", AUTORIZADA), ("EXECUTADA", EXECUTADA), ("AUTORIZADA_PARCIALMENTE", PARCIAL), ("NEGADA", NEGADA), ("CANCELADA", CANCELADA),
    ("EM_REANALISE", ANALISE), ("AGUARDANDO_DOCUMENTACAO_PRESTADOR", ANALISE),
])
def test_situacoes_do_gdf(texto: str, certo: str) -> None:
    assert gdf_situation(texto) == certo


def _data(dias: int) -> str:
    return (datetime.now() - timedelta(days=dias)).strftime("%d/%m/%Y 10:00:00")


CORPO = "Autorização\n{n}\nSituação\n{s}\nData de validade\n01/04/2027\nEventos Solicitados\nConsulta 1 {e}\n"


def _caixa(guias: list[dict], check: Combinado, situacao: str = "Fechada", evento: str = "Autorizado"):
    b = _sem_portal(guias)
    aberta: list[str] = []
    codigos = b.guide_codes

    async def abre(numero: str, href: str = "") -> set[str]:
        aberta.append(numero)
        return await codigos(numero)

    async def corpo() -> str:
        return CORPO.format(n=aberta[-1], s=situacao, e=evento)

    async def busca(numero: str, _dest=None) -> dict:
        return {"status": "AUTHORIZED", "authorization": numero, "guide_number": numero, "steps": []}

    b.guide_codes, b._body_text, b.fetch_guide, b.vistas = abre, corpo, busca, aberta
    return b, lambda **k: asyncio.run(b.authorize_consultation(card_number="0045012345678901", patient_name="PACIENTE TESTE", guide_check=check, **k))


def test_caixa_usa_a_guia_livre_e_nao_abre_a_que_e_de_outro_atendimento() -> None:
    check = Combinado(USAR, {"90000001"})
    b, pede = _caixa([{"authorization": "1", "date": _data(200)}, {"authorization": "90000001", "date": _data(30)}, {"authorization": "90000002", "date": _data(20)}], check)
    r = pede()
    assert (r["status"], r["guide_number"]) == ("AUTHORIZED", "90000002") and b.abertas == [], r
    assert b.vistas == ["90000002"] and check.viu[0].situacao == AUTORIZADA and check.viu[0].validade == date(2027, 4, 1)


def test_caixa_sem_a_validade_na_tela_conta_120_dias() -> None:
    check = Combinado(USAR, {"90000001"})
    b, pede = _caixa([{"authorization": "90000002", "date": _data(20)}], check)
    corpo = b._body_text

    async def sem_validade() -> str:
        return (await corpo()).replace("Data de validade\n01/04/2027\n", "")

    b._body_text = sem_validade
    pede()
    assert check.viu[0].validade == check.viu[0].pedida_em + timedelta(days=120)


def test_caixa_pessoa_nao_abre_guia_nova() -> None:
    b, pede = _caixa([{"authorization": "90000002", "date": _data(2)}], Combinado(PESSOA))
    r = pede()
    assert (r["status"], r["denial_reason"]) == ("NEEDS_PERSON", "Motivo da conferência.") and b.abertas == []


def test_caixa_confere_de_novo_logo_antes() -> None:
    guias: list[dict] = []
    check = Combinado(NOVA)
    b, pede = _caixa(guias, check)
    primeira = b.find_guides_by_patient

    async def lista(nome: str) -> list[dict]:
        rows = list(await primeira(nome))
        guias[:] = [{"authorization": "90000003", "date": _data(0)}]  # outro computador pediu logo depois
        return rows

    b.find_guides_by_patient = lista
    r = pede()
    assert r["status"] == "NEEDS_PERSON" and "90000003" in r["denial_reason"] and b.abertas == []


def test_caixa_envio_que_falha_procura_a_guia_criada() -> None:
    guias: list[dict] = []
    b, pede = _caixa(guias, Combinado(NOVA))

    async def cai(**_) -> None:
        guias.append({"authorization": "90000004", "date": _data(0)})
        raise RuntimeError("a página caiu")

    b._fill_header = cai
    r = pede()
    assert b.abertas == ["nova"] and (r["status"], r["guide_number"]) == ("AUTHORIZED", "90000004"), r  # achou: não pede outra
    guias.clear()
    b, pede = _caixa(guias, Combinado(NOVA), situacao="Aberta", evento="")
    b._fill_header = cai
    r = pede()
    assert r["status"] == "NEEDS_PERSON" and "começada" in r["denial_reason"] and not r["guide_number"], r


@pytest.mark.parametrize(("dados", "certo"), [
    ({"status": "AUTHORIZED", "event_situation": "Autorizado"}, AUTORIZADA), ({"status": "DENIED", "event_situation": "Negado"}, NEGADA),
    ({"status": "DENIED", "event_situation": "Cancelado"}, CANCELADA), ({"status": "IN_ANALYSIS", "event_situation": "Em análise", "guide_situation": "Aberta"}, ANALISE),
    ({"status": "IN_ANALYSIS", "event_situation": "", "guide_situation": "Aberta"}, COMECADA),
])
def test_situacoes_do_saude_caixa(dados: dict, certo: str) -> None:
    assert benner_situation(dados) == certo

def test_convenio_esperando_documentos_nao_pede_outra() -> None:
    d = decide([guia("10000009", date(2026, 12, 28), DOCUMENTOS)])
    assert d.fazer == PESSOA and "pediu documentos" in d.motivo


@pytest.mark.parametrize("situacao", [AUTORIZADA, EXECUTADA])
@pytest.mark.parametrize("medico", [DRA, OUTRA])
def test_guia_de_consulta_desmarcada_so_segura_a_primeira_consulta(situacao: str, medico: str) -> None:
    """Caso real (Saúde Caixa, 08, 15, 22 e 29/01/2027): uma guia livre parava as quatro consultas seguintes. Ela só cobre uma."""
    dono = atend(date(2026, 12, 29), "9", DESMARCADO, medico=medico)
    consultas = [atend(DIA + timedelta(days=7 * n), str(n)) for n in range(4)]
    fez = [decide([guia(situacao=situacao, validade=date(2027, 4, 1))], este=c, outros=[dono, *(o for o in consultas if o is not c)], ligados={"11111111": [dono]}) for c in consultas]
    assert [d.fazer for d in fez] == [USAR if medico == DRA else NOVA, NOVA, NOVA, NOVA]
    assert ("fica para a consulta de" in fez[1].motivo and "que vem antes" in fez[1].motivo) == (medico == DRA)
    if medico == OUTRA:  # a guia era da consulta com outra médica: não serve para nenhuma destas
        return
    # A consulta de antes é com outra médica, ou já tem a guia dela: a guia é desta.
    com_outra = atend(DIA - timedelta(days=7), "0", medico=OUTRA)
    assert decide([guia(situacao=situacao)], outros=[dono, com_outra], ligados={"11111111": [dono]}).fazer != NOVA
    s = Situacao(atend(), [dono, atend(DIA - timedelta(days=7), "0")], {"11111111": [dono]}, com_numero={"0"})
    assert decidir([guia(situacao=situacao)], s, frozenset(), HOJE_).fazer != NOVA
