from __future__ import annotations

import pytest

from core.config.settings import load_tenant_pack
from core.connectors.maida_gdf import (
    MaidaGdfConnector,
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
    pedidos: list[tuple[str, dict]] = []

    class Parou(Exception):
        pass

    c = MaidaGdfConnector()

    async def choose(label, wanted, accept, **kw):
        return wanted

    async def dropdown(label, **kw):
        pedidos.append((label, kw))
        if label == "Código CBO":
            raise Parou
        return "ok"

    c._choose = choose
    c._select_maida_dropdown = dropdown
    with pytest.raises(Parou):
        await c._fill_consultation_form(
            doctor_name="THAUANA DIAS DOS SANTOS", doctor_crm="", cbo="225250", specialty="Mastologista",
            appointment_date="04/01/2027", appointment_type="Consulta", tuss_code="10101012", cid="Z000",
        )
    label, kw = pedidos[-1]
    assert kw["occurrence"] == 1 and kw["fallback_first"] is False and kw["required"] is True
    assert kw["required_any_tokens"] == ["225250"], kw
    assert not {"GINECOLOGISTA", "PEDIATRA", "999999"} & set(kw["preferred_tokens"]), kw
