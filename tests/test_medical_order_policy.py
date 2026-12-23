from __future__ import annotations

from core.config.settings import load_tenant_pack
from core.domain.medical_order_policy import MedicalOrderPolicy
from core.orchestrator.router import PortalRouter


def _router() -> PortalRouter:
    return PortalRouter(load_tenant_pack("nova-gesta"))


def test_consulta_simples_nao_exige_pedido() -> None:
    route = _router().resolve("Saúde Caixa", "Ginecologia e Obstetrícia", "Consulta 30 MIN")
    assert route is not None
    assert route.requires_medical_order_attachment is False
    assert route.guide_type == "Consulta"
    assert route.medical_order_reason


def test_consulta_gdf_nao_exige_pedido_mesmo_com_config_do_portal() -> None:
    # O portal GDF tem requires_medical_order_attachment=true no catálogo,
    # mas a regra do tenant é soberana para consultas simples.
    route = _router().resolve("INAS - GDF Saúde", "Ginecologia e Obstetrícia", "Consulta")
    assert route is not None
    assert route.requires_medical_order_attachment is False
    assert route.guide_type == "Consulta"


def test_exame_sempre_exige_pedido() -> None:
    route = _router().resolve("INAS - GDF Saúde", "Obstetrícia", "Ecografia Morfológica")
    assert route is not None
    assert route.requires_medical_order_attachment is True
    assert route.guide_type == "SP/SADT"


def test_nutricao_exige_pedido_em_consulta_e_avaliacoes() -> None:
    router = _router()
    consulta = router.resolve("Saúde Caixa", "Nutrição", "Consulta Nutricional")
    assert consulta is not None
    assert consulta.requires_medical_order_attachment is True

    avaliacoes = router.resolve(
        "Saúde Caixa",
        "Nutrição",
        "Consulta Nutrição | Avaliação da Composição Corporal",
        explicit_tuss_codes=["50000560", "20101090", "20101104"],
    )
    assert avaliacoes is not None
    assert avaliacoes.requires_medical_order_attachment is True
    assert avaliacoes.guide_type == "SP/SADT"


# Regra nova do documento de 23/12/2026: "Consulta ou terapia de fisio, fono, psico ou nutri"
# pede o relatório da área. Antes, só a sessão exigia pedido.
def test_fono_exige_pedido_na_consulta_na_sessao_e_no_laser() -> None:
    router = _router()
    sessao = router.resolve("Postal Saúde", "Fonoaudiologia", "Sessão de Fonoaudiologia")
    laser = router.resolve("Postal Saúde", "Fonoaudiologia", "Laser")
    consulta = router.resolve("Postal Saúde", "Fonoaudiologia", "Avaliação Fonoaudiológica")

    assert sessao is not None and sessao.requires_medical_order_attachment is True
    assert laser is not None and laser.requires_medical_order_attachment is True
    assert consulta is not None and consulta.requires_medical_order_attachment is True


def test_fisio_e_psico_exigem_pedido_na_consulta_e_na_sessao() -> None:
    router = _router()
    fisio_sessao = router.resolve("Postal Saúde", "Fisioterapia", "Sessão de Fisioterapia")
    fisio_consulta = router.resolve("Postal Saúde", "Fisioterapia", "Avaliação Fisioterapêutica")
    psico_sessao = router.resolve("Postal Saúde", "Psicologia", "Sessão de Psicoterapia")
    psico_consulta = router.resolve("Postal Saúde", "Psicologia", "Consulta Psicologia")

    assert fisio_sessao is not None and fisio_sessao.requires_medical_order_attachment is True
    assert fisio_consulta is not None and fisio_consulta.requires_medical_order_attachment is True
    assert psico_sessao is not None and psico_sessao.requires_medical_order_attachment is True
    assert psico_consulta is not None and psico_consulta.requires_medical_order_attachment is True


def test_fluxo_do_portal_e_injetado_no_roteamento() -> None:
    route = _router().resolve("Saúde Caixa", "Ginecologia e Obstetrícia", "Consulta")
    assert route is not None
    assert route.flow_hint is not None
    assert route.flow_hint.get("passos")
    assert "BennerWesWorker" == route.flow_hint.get("motor")


def test_politica_customizada_default_requires() -> None:
    policy = MedicalOrderPolicy({"default_requires": True, "rules": []})
    decision = policy.evaluate(specialty="Ginecologia", appointment_type="Consulta")
    assert decision.required is True
    assert decision.rule_id == "default"
