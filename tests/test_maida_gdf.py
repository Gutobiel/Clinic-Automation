from __future__ import annotations

import asyncio

import pytest

from core.config.settings import load_tenant_pack
from core.connectors.maida_gdf import (
    MaidaGdfConnector,
    MaidaLookupError,
    build_gdf_doctor_search_terms,
    can_capture_gdf_guide,
    detect_gdf_portal_instability,
    parse_gdf_guide_created,
    resolve_gdf_cid,
    resolve_gdf_consultation_type,
    resolve_gdf_specialty,
)
from core.orchestrator.router import PortalRouter


def test_resolve_gdf_cid_by_specialty_and_type() -> None:
    assert resolve_gdf_cid("Ginecologia e Obstetrícia", "Primeira Consulta") == "Z014"
    assert resolve_gdf_cid("Ginecologia", "PRÉ-NATAL - 30 MIN") == "Z34"
    assert resolve_gdf_cid("Obstetrícia", "Consulta") == "Z34"
    assert resolve_gdf_cid("Pediatria", "Consulta") == "Z001"
    assert resolve_gdf_cid("Clínica Médica", "Consulta") == "Z000"
    assert resolve_gdf_cid("Ginecologia", "Consulta", explicit_cid="z01.4") == "Z014"


def test_resolve_gdf_specialty_and_consultation_type() -> None:
    assert resolve_gdf_specialty("Ginecologia e Obstetrícia") == "GINECOLOGIA E OBSTETRICIA"
    assert resolve_gdf_specialty("Pediatria") == "PEDIATRIA"
    assert resolve_gdf_consultation_type("PRIMEIRA CONSULTA - 30 MIN") == "1 - Primeira Consulta"
    assert resolve_gdf_consultation_type("Retorno 15 dias") == "2 - Retorno"
    assert resolve_gdf_consultation_type("Pré-natal") == "3 - Pré-natal"


def test_parse_gdf_guide_created_and_instability() -> None:
    created = parse_gdf_guide_created(
        "Solicitação de Consulta\nGuia de Consulta Nº 13154716 gerada com sucesso.\nClique aqui para imprimir a Guia"
    )
    assert created["status"] == "AUTHORIZED"
    assert created["guide_number"] == "13154716"

    captured = parse_gdf_guide_created(
        "Itens executados\nNúmero da guia no prestador 13154716\nStatus da guia Capturada"
    )
    assert captured["status"] == "AUTHORIZED"
    assert captured["captured"] is True
    assert captured["guide_number"] == "13154716"

    assert detect_gdf_portal_instability("503 Service Unavailable") is not None
    assert detect_gdf_portal_instability("Bad Request\nEdge Location: FRC\nAzion") is not None
    assert detect_gdf_portal_instability("Guia de Consulta Nº 13154716 gerada com sucesso") is None


def test_router_gdf_consultation_without_order_vs_exam() -> None:
    router = PortalRouter(load_tenant_pack("nova-gesta"))

    consult = router.resolve(
        insurance_name="INAS - GDF",
        specialty="Ginecologia e Obstetrícia",
        appointment_type="PRIMEIRA CONSULTA - 30 MIN",
    )
    assert consult is not None
    assert consult.portal_key == "gdf_saude"
    assert consult.motor == "MaidaGdfWorker"
    assert consult.guide_type == "Consulta"
    assert consult.url == "https://gdf.maida.health/solicitacoes/consulta"
    assert consult.requires_medical_order_attachment is False
    assert consult.requires_capture_and_execute_step is True
    assert consult.procedure_codes == ["10101012"]

    exam = router.resolve(
        insurance_name="INAS - GDF Saúde",
        specialty="Obstetrícia",
        appointment_type="Ecografia Morfológica",
        explicit_tuss_codes=["40901238"],
    )
    assert exam is not None
    assert exam.guide_type == "SP/SADT"
    assert exam.url == "https://gdf.maida.health/solicitacoes/sp-sadt"
    assert exam.requires_medical_order_attachment is True


def test_parse_gdf_in_analysis_overrides_guide_number() -> None:
    in_analysis = parse_gdf_guide_created(
        "Guia de Consulta - 13210999\nStatus da guia\nEm análise"
    )
    assert in_analysis["status"] == "IN_ANALYSIS"
    assert in_analysis["guide_number"] == "13210999"


@pytest.mark.asyncio
async def test_maida_wait_for_authorization_polls_until_authorized_or_timeout() -> None:
    class _FakePage:
        url = "https://gdf.maida.health/solicitacoes/historico/solicitacao/detalhes/consulta/abc"

        def __init__(self, responses: list[str]) -> None:
            self.responses = list(responses)
            self.reloads = 0

        async def reload(self, **_: object) -> None:
            self.reloads += 1

        async def title(self) -> str:
            return "GDF Saúde"

        async def evaluate(self, _script: str) -> str:
            idx = min(self.reloads, len(self.responses) - 1)
            return self.responses[idx]

    # Caso 1: vira Autorizada na 2ª atualização
    c1 = MaidaGdfConnector(in_analysis_wait_seconds=2, in_analysis_poll_interval_seconds=1)
    c1._page = _FakePage(  # type: ignore[assignment]
        [
            "Guia de Consulta - 13210799\nStatus da guia\nEm análise",
            "Guia de Consulta - 13210799\nStatus da guia\nEm análise",
            "Guia de Consulta - 13210799\nStatus da guia\nAutorizada",
        ]
    )
    res1 = await c1._wait_for_authorization("13210799", max_wait_seconds=1.5, poll_interval_seconds=0.05)
    assert res1["status"] == "AUTHORIZED"
    assert res1["guide_number"] == "13210799"

    # Caso 2: continua Em Análise até estourar o timeout
    c2 = MaidaGdfConnector(in_analysis_wait_seconds=1, in_analysis_poll_interval_seconds=1)
    c2._page = _FakePage(["Guia de Consulta - 13210800\nStatus da guia\nEm análise"])  # type: ignore[assignment]
    res2 = await c2._wait_for_authorization("13210800", max_wait_seconds=0.15, poll_interval_seconds=0.05)
    assert res2["status"] == "IN_ANALYSIS"
    assert res2["guide_number"] == "13210800"


def test_can_capture_gdf_guide_only_when_explicitly_authorized() -> None:
    ok_qty, _ = can_capture_gdf_guide(
        "Capturar guia\n10101012: Consulta\nQuantidade solicitada\n1\nQuantidade autorizada\n1\nQuantidade executada\n0"
    )
    assert ok_qty is True

    no_zero, _ = can_capture_gdf_guide(
        "Capturar guia\nQuantidade solicitada\n1\nQuantidade autorizada\n0\nQuantidade executada\n0"
    )
    assert no_zero is False

    no_analysis, _ = can_capture_gdf_guide("Guia de Consulta - 13210799\nStatus da guia\nEm análise")
    assert no_analysis is False

    no_denied, _ = can_capture_gdf_guide("Guia de Consulta - 13210799\nStatus da guia\nNegada")
    assert no_denied is False


def test_build_gdf_doctor_search_terms_handles_40_char_truncation_and_no_bare_surname() -> None:
    terms = build_gdf_doctor_search_terms("MARCIA MARIA HOLANDA RODRIGUES VASCONCELOS", "17506")
    assert terms[0] == "MARCIA MARIA HOLANDA RODRIGUES VASCONCELOS"
    assert terms[1] == "MARCIA MARIA HOLANDA RODRIGUES VASCONCEL"
    assert "MARCIA MARIA HOLANDA" in terms
    assert terms[-1] == "17506"
    assert "VASCONCELOS" not in terms

    terms_no_crm = build_gdf_doctor_search_terms("MARCIA MARIA HOLANDA RODRIGUES VASCONCELOS", "")
    assert terms_no_crm[0] == "MARCIA MARIA HOLANDA RODRIGUES VASCONCELOS"
    assert terms_no_crm[1] == "MARCIA MARIA HOLANDA RODRIGUES VASCONCEL"
    assert "MARCIA MARIA HOLANDA" in terms_no_crm
    assert "VASCONCELOS" not in terms_no_crm


@pytest.mark.asyncio
async def test_consulta_so_aceita_o_cbo_do_cadastro_no_executante() -> None:
    """Caso real (28/12/2026): a Thauana é mastologista e não está no cadastro. Antes, sem o CBO certo na lista,
    o programa pegava "ginecologista", "pediatra" ou o primeiro da lista, e a guia sairia com o CBO errado."""
    pedidos: list[tuple] = []

    class Parou(Exception):
        pass

    c = MaidaGdfConnector()

    async def choose(label, wanted, accept, *, occurrence=0, **kw):
        if label == "Código CBO" and occurrence == 1:  # o do executante
            pedidos.append((wanted, accept))
            raise Parou
        return wanted

    async def dropdown(label, **kw):
        assert label != "Código CBO", "este jeito olha a lista uma vez só, e com o portal lento ela ainda não chegou"
        return "ok"

    c._choose = choose
    c._select_maida_dropdown = dropdown
    with pytest.raises(Parou):
        await c._fill_consultation_form(
            doctor_name="THAUANA DIAS DOS SANTOS", doctor_crm="", cbo="225250", specialty="Mastologista",
            appointment_date="04/01/2027", appointment_type="Consulta", tuss_code="10101012", cid="Z000",
        )
    [(wanted, accept)] = pedidos
    assert wanted == "225250" and accept("225250 - Médico ginecologista e obstetra")
    assert not any(accept(o) for o in ("225124 - Médico pediatra", "999999 - CBO do prestador", "225255 - Médico mastologista", "Ginecologista", ""))


async def test_consulta_nao_pede_guia_se_o_gdf_ja_tem_uma_recente() -> None:
    """Dois computadores (ou a equipe e o sistema) na mesma consulta: a guia pedida pelo outro ainda não está no iGUT,
    mas está no histórico do GDF, que é o mesmo para todos. O programa olha ali antes e não pede outra."""
    from datetime import date, timedelta

    from core.connectors import maida_gdf

    hoje = date.today()
    historico: list[dict] = []
    vistos: dict = {}

    async def nada(*a, **k):
        return None

    async def guias(*, card_number, patient_cpf, since):
        vistos["since"] = since
        return [g for g in historico if g["data"][:10] >= since]

    def conector():
        c = MaidaGdfConnector()
        c._login, c._screenshot, c.patient_guides = nada, nada, guias
        vistos["formulario"] = False

        async def abrir():
            vistos["formulario"] = True
            raise RuntimeError("parou aqui no teste")

        c._open_consultation_form = abrir
        return c

    async def pedir():
        return await conector().authorize_consultation(card_number="123", patient_cpf="52998224725", patient_name="ANA FICTICIA")

    # Guia de consulta de 3 dias atrás, em análise: para e chama uma pessoa, sem abrir o formulário.
    historico[:] = [{"tipoGuia": "GUIA_DE_CONSULTA", "situacaoAtual": "EM_ANALISE", "numeroGuia": "13300099",
                     "data": f"{(hoje - timedelta(days=3)).isoformat()}T09:00:00"}]
    r = await pedir()
    assert r["status"] == "NEEDS_PERSON" and not vistos["formulario"]
    assert "13300099" in r["denial_reason"] and "não pede outra" in r["denial_reason"] and "em analise" in r["denial_reason"]
    assert vistos["since"] == (hoje - timedelta(days=maida_gdf.CONSULTA_RECENTE_DIAS)).isoformat()

    # Cancelada, negada, guia de exame (SP/SADT) ou consulta do mês passado (pré-natal): segue e abre o formulário.
    historico[:] = [
        {"tipoGuia": "GUIA_DE_CONSULTA", "situacaoAtual": "CANCELADA", "numeroGuia": "1", "data": hoje.isoformat()},
        {"tipoGuia": "GUIA_DE_CONSULTA", "situacaoAtual": "NEGADA", "numeroGuia": "2", "data": hoje.isoformat()},
        {"tipoGuia": "SP_SADT", "situacaoAtual": "AUTORIZADA", "numeroGuia": "3", "data": hoje.isoformat()},
        {"tipoGuia": "GUIA_DE_CONSULTA", "situacaoAtual": "AUTORIZADA", "numeroGuia": "4", "data": (hoje - timedelta(days=30)).isoformat()},
    ]
    r = await pedir()
    assert vistos["formulario"] and r["status"] != "NEEDS_PERSON"


async def test_guia_de_exame_com_mais_de_4_codigos_nunca_vai_ao_portal() -> None:
    from core.connectors.maida_gdf import SpSadtRequest

    c = MaidaGdfConnector()

    async def nao_pode(*a, **k):
        raise AssertionError("não devia abrir o portal")

    c._login = nao_pode
    campos = {f: "" for f in SpSadtRequest.__dataclass_fields__}
    pedido = SpSadtRequest(**{**campos, "codes": ("40901122", "40901173", "40901300", "40901386", "40901483"), "cid": "Z014"})
    r = await c.authorize_with_order(pedido, {}, sent=lambda: None)
    assert r["status"] == "NEEDS_PERSON" and "aceita até 4" in r["denial_reason"]


@pytest.mark.parametrize(("nome", "crm", "escolhido"), [
    ("Dra. Marcia Maria Holanda Rodrigues Vasconcelos", "17506", "17506 - MARCIA MARIA HOLANDA RODRIGUES VASCONCEL"),
    ("MARCONDES CARNEIRO LEITE JUNIOR", "17641", "17641 - MARCONDES CARNEIRO LEITE JUNIOR"),
    ("MEDICA QUE O GDF NAO TEM", "99999", "17641 - MARCONDES CARNEIRO LEITE JUNIOR"),  # fora da lista: o solicitante de sempre
    ("LARISSA ABU KAMEL LASMAR", "33717", "17641 - MARCONDES CARNEIRO LEITE JUNIOR"),  # o mesmo CRM é de outra pessoa na lista
    ("NUTRICIONISTA SEM CRM", "", "17641 - MARCONDES CARNEIRO LEITE JUNIOR"),
])
def test_consulta_sai_no_nome_de_quem_atende_como_a_equipe_faz(nome: str, crm: str, escolhido: str) -> None:
    lista = ["17641 - MARCONDES CARNEIRO LEITE JUNIOR", "17641 - OUTRA PESSOA DE OUTRO ESTADO", "17506 - MARCIA MARIA HOLANDA RODRIGUES VASCONCEL",
             "33717 - ADRIEL FELIPE DE REZENDE"]
    gdf = MaidaGdfConnector(username="u", password="s", headless=True)

    async def choose(label, wanted, accept, *, searches=None, **_):
        assert label == "Profissional solicitante" and all(searches)
        servem = [o for o in lista if accept(o)]
        if len(servem) != 1:
            raise MaidaLookupError(f"No campo '{label}' do GDF não há a opção {wanted}.")
        return servem[0]

    gdf._choose = choose
    assert asyncio.run(gdf._choose_requester(nome, crm)) == escolhido
