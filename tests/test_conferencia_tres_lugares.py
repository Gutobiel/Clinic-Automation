"""Conferir sem gravar olha os mesmos três lugares da execução: portal, "Códigos e Guia" e "Arquivos e Imagens" (documento único, erro 2).

Pacientes, números e portais são fictícios. Cada regra é testada no GDF e no Saúde Caixa.
"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from test_benner_wes import AUTHORIZED_BODY, _sem_portal
from test_erro2_guias import DRA, _marcado, guia
from test_gdf_com_pedido import CARTAO, CPF, Portal, conector  # noqa: F401 - conector é fixture
from test_medical_orders import EM_USO
from test_pedido_ate_autorizacao import horario, igut, order_pdf, programa, respostas, settings, tela  # noqa: F401 - fixtures

from core.connectors.benner_wes import benner_situation, parse_authorization_result
from core.connectors.portal_reader import LeitorDosPortais
from core.domain.guide_decision import ANALISE, AUTORIZADA, NEGADA, NOVA, PARCIAL, PESSOA, USAR

CONV = pytest.mark.parametrize("convenio", ["INAS - GDF", "SAUDE CAIXA"])
DIA = date.today() + timedelta(days=9)
PEDIDA = date.today() - timedelta(days=5)


class Leitor:
    """O portal, já lido: devolve as guias da paciente para a regra de verdade decidir."""

    def __init__(self, *guias) -> None:
        self.guias, self.pedidos, self.escolhidas = list(guias), [], []

    async def decidir(self, portal, check, **pedido):
        self.pedidos.append((portal, pedido))
        return await check.decidir(self.guias)


@pytest.fixture
def consulta(igut, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PORTAL_GDF_SAUDE_USER", "clinica")
    monkeypatch.setenv("PORTAL_AMHP_USER", "clinica")

    def nova(convenio: str, **mais):
        igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": "00450123456789" if "GDF" in convenio else "0045012345678901"}, "Paciente": {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}}
        slot = {**horario("Consulta - 20 min", conv=convenio, esp="Ginecologista"), "date": DIA.isoformat(), "professional": {"name": DRA, "specialty": "Ginecologista"}, **mais}
        [plan] = EM_USO.orders(slot)
        return plan

    return nova


async def confere(tela, settings, plan, leitor=None) -> tuple[str, str]:  # noqa: F811
    browser, _ = await tela()
    out: dict = {}
    await programa.simulate(browser, settings, "Asa Norte", [plan], out=out, leitor=leitor)
    return out[plan.chave]


@CONV
@pytest.mark.parametrize(("situacao", "grupo", "diz"), [
    (AUTORIZADA, "O PROGRAMA FARIA", "usa a guia que a paciente já tem, sem pedir outra"),
    (ANALISE, "EM ANÁLISE", "já foi pedida"),
    (NEGADA, "PARA UMA PESSOA", "negou a guia"),
    (PARCIAL, "PARA UMA PESSOA", "só uma parte"),
])
async def test_diz_o_que_faria_com_a_guia_que_esta_no_portal(convenio, situacao, grupo, diz, tela, settings, igut, consulta) -> None:  # noqa: F811
    leitor = Leitor(guia("90000001", PEDIDA, situacao))
    achado = await confere(tela, settings, consulta(convenio), leitor)
    assert achado[0] == grupo and diz in achado[1] and "90000001" in achado[1]
    assert leitor.pedidos[0][0] == ("gdf_saude" if "GDF" in convenio else "saude_caixa")


@CONV
@pytest.mark.parametrize(("extra", "motivo", "grupo"), [
    ("coleta", "O beneficiário atingiu a quantidade máxima de solicitações do item para o período.", "NÃO PEDE GUIA"),
    ("triagem", "O beneficiário atingiu a quantidade máxima de solicitações do item para o período.", "NÃO PEDE GUIA"),
    ("coleta", "Beneficiário sem cobertura.", "PARA UMA PESSOA"),
    ("", "O beneficiário atingiu a quantidade máxima de solicitações do item para o período.", "PARA UMA PESSOA"),  # a consulta não segue sem guia
])
async def test_coleta_negada_pelo_limite_do_periodo_nao_vai_para_uma_pessoa(convenio, extra, motivo, grupo, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Caso real (ensaio de 30/12/2026): coleta de 08/01, com uma negada em 24/11 por quantidade máxima."""
    plan = consulta(convenio)
    codigo = {"coleta": "41301099", "triagem": "41401514"}.get(extra)
    if extra:
        junto = {**plan.appointment, "tipos_secundarios": [{"triagem": "Triagem", "coleta": "Coleta de preventivo"}[extra]]}
        plan = next(p for p in EM_USO.orders(junto) if p.guia == extra)
    leitor = Leitor(guia("90000001", PEDIDA, NEGADA, consulta=not extra, codigos=(codigo,) if codigo else (), motivo=motivo))
    achado = await confere(tela, settings, plan, leitor)
    assert achado[0] == grupo and "90000001" in achado[1], achado
    assert ("a consulta segue com a guia dela" in achado[1]) == (grupo == "NÃO PEDE GUIA")


@CONV
async def test_sem_carteirinha_em_lugar_nenhum_fica_com_uma_pessoa(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Aparecia como "o programa faria", e o painel fechava o problema ao conferir de novo sem a carteirinha ter aparecido."""
    plan = consulta(convenio)
    grupo, texto = await confere(tela, settings, plan)
    assert grupo == "O PROGRAMA FARIA" and "FALTA" not in texto
    igut.slots["777"] = {"Consulta": {"numerocarteiraconvenio": ""}, "Paciente": {"id": "2", "numerocarteiraconvenio": "", "datavalidade": ""}}
    grupo, texto = await confere(tela, settings, plan)
    assert grupo == "PARA UMA PESSOA" and "FALTA a carteirinha" in texto and ".." not in texto, texto


@CONV
async def test_guia_de_outro_atendimento_nao_trava_este(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    igut.appointments[3] = [_marcado("888", (date.today() + timedelta(days=1)).isoformat())]
    igut.guides["888"] = {"ConsultaGuiaOperadora": "90000001"}
    grupo, texto = await confere(tela, settings, consulta(convenio), Leitor(guia("90000001", PEDIDA)))
    assert grupo == "O PROGRAMA FARIA" and "pede a guia" in texto and "é do atendimento de" in texto


@CONV
async def test_a_mesma_guia_livre_nao_serve_para_dois_atendimentos(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Caso real (95000120): a consulta dela foi desmarcada, e a guia livre aparecia para as três consultas seguintes da paciente."""
    antes = (date.today() + timedelta(days=2)).isoformat()
    outra = {"appointment_id": "778", "date": (DIA + timedelta(days=7)).isoformat()}
    igut.slots["778"] = {}
    igut.appointments[3] = [{**_marcado("888", antes), "confirmed_status": "Desmarcado"}, {**_marcado("778", outra["date"])}, _marcado("777", DIA.isoformat())]
    igut.guides["888"] = {"ConsultaGuiaOperadora": "90000001"}
    leitor = Leitor(guia("90000001", PEDIDA))
    primeira, segunda = consulta(convenio), consulta(convenio, **outra)
    igut.slots["778"] = igut.slots["777"]
    grupo, texto = await confere(tela, settings, primeira, leitor)
    assert grupo == "O PROGRAMA FARIA" and "usa a guia" in texto and "desmarcado" in texto and "90000001" in texto, texto
    grupo, texto = await confere(tela, settings, segunda, leitor)
    assert grupo == "O PROGRAMA FARIA" and "pede a guia" in texto and "é do atendimento de" in texto, texto
    assert "usa a guia" in (await confere(tela, settings, primeira, leitor))[1]  # conferir de novo não tira a guia de quem já ficou com ela


@CONV
async def test_autorizado_sem_numero_procura_nos_arquivos_e_no_portal(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    marcado = {"status_avulso": "Autorizado"}
    # Nada em lugar nenhum: a marcação pode estar errada, e uma pessoa vê antes de pedir outra.
    for leitor in (None, Leitor()):
        grupo, texto = await confere(tela, settings, consulta(convenio, **marcado), leitor)
        assert grupo == "PARA UMA PESSOA" and "Autorizado" in texto
    # No portal há uma livre: usa essa.
    assert "usa a guia que a paciente já tem" in (await confere(tela, settings, consulta(convenio, **marcado), Leitor(guia("90000001", PEDIDA))))[1]
    # A equipe guardou o PDF e não lançou o número: mesmo sem abrir o portal, já dá para saber.
    igut.patient_files[f"{PEDIDA:%d/%m/%Y} AUT CONSULTA - DRA ANA ({DIA:%d/%m})"] = order_pdf(["GUIA 90000001"], signer="")
    grupo, texto = await confere(tela, settings, consulta(convenio, **marcado))
    assert grupo == "JÁ TEM GUIA" and "AUT CONSULTA" in texto and "lança o número" in texto


@CONV
async def test_dois_exames_no_mesmo_dia_o_arquivo_e_do_exame_que_tem_o_numero(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Caso real (05/01/2027): a guia da ecografia, guardada em Arquivos, foi lida como se fosse a da cardiotocografia do mesmo dia."""
    igut.appointments[3] = [_marcado("888", DIA.isoformat())]
    igut.patient_files[f"{PEDIDA:%d/%m/%Y} AUT CONSULTA - DRA ANA ({DIA:%d/%m})"] = order_pdf(["GUIA 90000001"], signer="")
    igut.guides["888"] = {"ConsultaGuiaOperadora": "90000001"}
    grupo, texto = await confere(tela, settings, consulta(convenio), Leitor(guia("90000001", PEDIDA)))
    assert grupo == "O PROGRAMA FARIA" and "pede a guia" in texto and "é do atendimento de" in texto, (grupo, texto)
    # O mesmo número também neste atendimento: aí o arquivo é dele.
    igut.guides["777"] = {"ConsultaGuiaOperadora": "90000001"}
    assert (await confere(tela, settings, consulta(convenio), Leitor(guia("90000001", PEDIDA))))[0] == "JÁ TEM GUIA"


@CONV
async def test_guia_ja_lancada_que_vence_antes_nao_passa_como_certa(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Caso real: a guia 13000052, de 01/12, no atendimento de 06/01."""
    igut.guides["777"] = {"ConsultaGuiaOperadora": "90000001", "ConsultaDataAutorizacao": f"{PEDIDA:%d/%m/%Y}"}
    vencida = guia("90000001", PEDIDA, validade=DIA - timedelta(days=1))
    grupo, texto = await confere(tela, settings, consulta(convenio), Leitor(vencida))
    assert grupo in ("GUIA VENCIDA", "O PROGRAMA FARIA") and "90000001" in texto and "venceu" in texto, (grupo, texto)
    boa = guia("90000001", PEDIDA, validade=DIA + timedelta(days=30))
    assert (await confere(tela, settings, consulta(convenio), Leitor(boa)))[0] == "JÁ TEM GUIA"


@CONV
async def test_guia_lancada_num_exame_que_o_sistema_nao_conhece_tambem_e_verificada(convenio, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Caso real: a guia 13000052, de 01/12, num "Procedimento" de 06/01 com código que o catálogo não lê."""
    plan = consulta(convenio, appointment_type="Procedimento", igut_codes=["31303072"])
    assert plan.decisao == "CONFERIR"
    igut.guides["777"] = {"ConsultaGuiaOperadora": "90000001", "Consultavalidadedasenha": f"{DIA + timedelta(days=5):%d/%m/%Y}"}
    boa = guia("90000001", PEDIDA, consulta=False, codigos=("31303072",), validade=DIA + timedelta(days=5))
    assert (await confere(tela, settings, plan, Leitor(boa)))[0] == "JÁ TEM GUIA"
    negada = guia("90000001", PEDIDA, NEGADA, consulta=False, codigos=("31303072",))
    grupo, texto = await confere(tela, settings, plan, Leitor(negada))
    assert grupo == "PARA UMA PESSOA" and "negou" in texto
    igut.guides["777"]["Consultavalidadedasenha"] = f"{DIA - timedelta(days=1):%d/%m/%Y}"
    grupo, texto = await confere(tela, settings, plan)  # sem abrir o portal, a data do iGUT já diz
    assert grupo == "GUIA VENCIDA" and "90000001" in texto


@CONV
@pytest.mark.parametrize(("situacao", "grupo", "diz"), [
    (AUTORIZADA, "JÁ TEM GUIA", "Não pede outra"), (ANALISE, "EM ANÁLISE", "não pede outra"),
    (NEGADA, "PARA UMA PESSOA", "negou"), (PARCIAL, "PARA UMA PESSOA", "só uma parte"),
])
async def test_guia_lancada_no_exame_e_vista_no_portal_pelo_codigo_que_a_equipe_lancou(convenio, situacao, grupo, diz, tela, settings, igut, consulta) -> None:  # noqa: F811
    """Caso real (05/01/2027, 10h, Saúde Caixa): com código e número lançados, aparecia "já tem guia" sem olhar o portal,
    onde a guia estava em análise e negada em parte."""
    plan = consulta(convenio, appointment_type="US Transvaginal")
    plan.codigos = []
    igut.codes["777"] = [("40901300", "US - Transvaginal")]
    igut.guides["777"] = {"ConsultaGuiaOperadora": "90000001"}
    leitor = Leitor(guia("90000001", PEDIDA, situacao, consulta=False, codigos=("40901300",), validade=DIA + timedelta(days=9)))
    achado = await confere(tela, settings, plan, leitor)
    assert achado[0] == grupo and diz in achado[1] and "90000001" in achado[1], achado
    assert leitor.pedidos[0][1]["codes"] == ["40901300"]


class Orch:
    def __init__(self, settings) -> None:  # noqa: F811
        self.settings = settings

    def _portal_credentials(self, _portal: str) -> dict:
        return {"username": "u", "password": "p"}


async def test_gdf_le_o_historico_uma_vez_para_todas_as_pacientes(conector, settings) -> None:  # noqa: F811
    portal = Portal()
    portal.guia(tipo="GUIA_DE_CONSULTA", codigo="10101012")
    portal.guia(tipo="GUIA_DE_CONSULTA", codigo="10101012", cartao="0000000000")
    leitor, vistas = LeitorDosPortais(Orch(settings)), []
    gdf = conector(portal)
    lidas = []
    original = portal.le
    portal.le = lambda url: (lidas.append(url), original(url))[1]
    leitor._novo = lambda _portal: gdf

    class Check:
        este = type("E", (), {"consulta": True})()

        async def decidir(self, guias):
            vistas.append([g.numero for g in guias])
            return "decidido"

    historico = []
    try:
        for _ in range(3):
            assert await leitor.decidir("gdf_saude", Check(), card_number=CARTAO, patient={"cpf": CPF, "name": "X"}, codes=["10101012"]) == "decidido"
            historico.append(sum("historico/prestador" in u for u in lidas))
    finally:
        await leitor.close()
    # A primeira abre a página e lê; as outras pacientes não leem o histórico de novo.
    assert vistas == [["13200001"]] * 3 and historico[0] == historico[2] and not portal.enviados


async def test_portal_que_nao_abre_nao_derruba_a_conferencia(settings) -> None:  # noqa: F811
    class Quebrado:
        fechou = 0

        async def start(self) -> None:
            raise RuntimeError("site fora do ar")

        async def stop(self) -> None:
            Quebrado.fechou += 1

    leitor = LeitorDosPortais(Orch(settings))
    leitor._novo = lambda _portal: Quebrado()
    for _ in range(2):
        assert await leitor.decidir("gdf_saude", None, card_number="", patient={}, codes=[]) is None
    assert Quebrado.fechou == 1 and leitor.falhou == {"gdf_saude": "site fora do ar"}
    assert await leitor.decidir("saude_caixa", None, card_number="", patient={}, codes=[]) is None  # só entra quando for pedido


async def test_saude_caixa_olha_as_guias_sem_abrir_guia_nova() -> None:
    b = _sem_portal([{"authorization": "90000001", "date": f"{PEDIDA:%d/%m/%Y}"}])

    async def corpo() -> str:
        return AUTHORIZED_BODY

    b._body_text = corpo

    class Check:
        async def de_outro(self, numeros, desde) -> bool:
            return False

        async def decidir(self, guias):
            return [(g.numero, g.situacao, g.consulta) for g in guias]

    assert await b.olhar(Check(), patient_name="ANA FICTICIA", codes=("10101012",)) == [("90000001", AUTORIZADA, True)] and b.abertas == []


async def test_saude_caixa_le_a_paciente_uma_vez_na_conferencia_e_sempre_de_novo_para_pedir() -> None:
    """Consulta, triagem e coleta da mesma paciente: três buscas iguais de 1 a 3 minutos cada (ensaio de 30/12/2026)."""
    class Check:
        async def de_outro(self, numeros, desde) -> bool:
            return False

        async def decidir(self, guias):
            return [g.numero for g in guias]

    for conferencia, buscas in ((True, {"ANA FICTICIA": 1, "BIA FICTICIA": 1}), (False, {"ANA FICTICIA": 2, "BIA FICTICIA": 1})):
        b, vistas = _sem_portal([]), []
        linhas = {"ANA FICTICIA": ["90000001", "90000002"], "BIA FICTICIA": ["90000003"]}

        async def procurar(nome: str) -> list[dict[str, str]]:
            vistas.append(nome)
            return [{"authorization": n, "date": f"{PEDIDA:%d/%m/%Y}"} for n in linhas[nome]]

        async def guia(row, day):
            vistas.append(row["authorization"])
            return SimpleNamespace(numero=row["authorization"], codigos={"10101012"})

        b.find_guides_by_patient, b._as_guide = procurar, guia
        if conferencia:
            await b.abrir_para_ler("")
        for nome in ("ANA FICTICIA", "BIA FICTICIA", "ANA FICTICIA"):
            assert await b.olhar(Check(), patient_name=nome, codes=("10101012",)) == linhas[nome][::-1]
        assert {n: vistas.count(n) for n in linhas} == buscas and vistas.count("90000001") == buscas["ANA FICTICIA"]


# ---------------------------------------------------------------- autorizada em parte

PARTE = """
Autorização
95000111
Situação
Fechada

Eventos Solicitados
Ações Evento Quantidade Situação
Ultrassonografia transvaginal 1 Autorizado
Doppler colorido 2 {}

Operação concluída: {}
"""


def test_saude_caixa_autorizada_em_parte_vai_para_uma_pessoa_e_diz_o_que_faltou() -> None:
    lida = parse_authorization_result(PARTE.format("Negado", "AUTORIZADA."))
    assert lida["status"] == "NEEDS_PERSON" and benner_situation(lida) == PARCIAL
    assert "Autorizado: Ultrassonografia transvaginal." in lida["denial_reason"] and "Negado: Doppler colorido." in lida["denial_reason"]


def test_saude_caixa_com_um_exame_em_analise_ainda_nao_esta_autorizada() -> None:
    lida = parse_authorization_result(PARTE.format("Em análise", "Verifique a situação do(s) evento(s)."))
    assert lida["status"] == "IN_ANALYSIS" and benner_situation(lida) == ANALISE
    assert parse_authorization_result(AUTHORIZED_BODY)["status"] == "AUTHORIZED"
