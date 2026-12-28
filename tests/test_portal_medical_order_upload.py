"""Testes unitários do upload de pedido médico nos conectores Saúde Caixa e GDF Saúde."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.connectors.benner_wes import (
    MAX_ATTACHMENT_BYTES,
    BennerWesConnector,
    BennerWesError,
    validate_benner_attachment,
)
from core.connectors.maida_gdf import (
    MAX_GDF_ATTACHMENT_BYTES,
    MaidaGdfConnector,
    MaidaGdfError,
    resolve_gdf_service_type,
    validate_gdf_attachment,
)


def test_validate_benner_attachment_accepts_valid_pdf(tmp_path: Path) -> None:
    pdf = tmp_path / "pedido.pdf"
    pdf.write_bytes(b"%PDF-1.4\nconteudo valido\n")
    assert validate_benner_attachment(pdf) == pdf


def test_validate_benner_attachment_rejects_missing_ext_empty_and_oversize(tmp_path: Path) -> None:
    with pytest.raises(BennerWesError, match="não encontrado"):
        validate_benner_attachment(tmp_path / "nao_existe.pdf")

    bad_ext = tmp_path / "pedido.docx"
    bad_ext.write_bytes(b"abc")
    with pytest.raises(BennerWesError, match="não suportada"):
        validate_benner_attachment(bad_ext)

    empty = tmp_path / "vazio.pdf"
    empty.write_bytes(b"")
    with pytest.raises(BennerWesError, match="vazio"):
        validate_benner_attachment(empty)

    huge = tmp_path / "grande.pdf"
    huge.write_bytes(b"0" * (MAX_ATTACHMENT_BYTES + 1))
    with pytest.raises(BennerWesError, match="3 MB"):
        validate_benner_attachment(huge)


def test_validate_gdf_attachment_accepts_pdf_and_enforces_15mb(tmp_path: Path) -> None:
    pdf = tmp_path / "pedido_gdf.pdf"
    pdf.write_bytes(b"%PDF-1.4\nok\n")
    assert validate_gdf_attachment(pdf) == pdf

    # 4 MB passa no GDF (limite 15 MB), embora falhe no Saúde Caixa (3 MB)
    med = tmp_path / "medio.pdf"
    med.write_bytes(b"0" * (4 * 1024 * 1024))
    assert validate_gdf_attachment(med) == med

    huge = tmp_path / "enorme.pdf"
    huge.write_bytes(b"0" * (MAX_GDF_ATTACHMENT_BYTES + 1))
    with pytest.raises(MaidaGdfError, match="15 MB"):
        validate_gdf_attachment(huge)


def test_resolve_gdf_service_type_mapping() -> None:
    assert "05 - EXAME" in resolve_gdf_service_type("Ecografia Transvaginal", "Ginecologia")
    assert "03 - OUTRAS TERAPIAS" in resolve_gdf_service_type("Consulta", "Nutrição")
    assert "03 - OUTRAS TERAPIAS" in resolve_gdf_service_type("Sessão de Psicoterapia", "Psicologia")
    assert "04 - CONSULTA" in resolve_gdf_service_type("Consulta Especializada", "Cardiologia")


@pytest.mark.asyncio
async def test_benner_dry_run_includes_medical_order_attachment(tmp_path: Path) -> None:
    pdf = tmp_path / "pedido_dr_marcondes.pdf"
    pdf.write_bytes(b"%PDF-1.4\nteste\n")
    conn = BennerWesConnector(dry_run=True)
    res = await conn.authorize_consultation(
        card_number="0100123456",
        patient_name="PACIENTE TESTE",
        procedure_codes=["40901181"],
        appointment_date="2026-12-22",
        appointment_type="Ecografia",
        medical_order_pdf_path=pdf,
    )
    assert res["status"] == "DRY_RUN"
    assert "pedido_dr_marcondes.pdf" in res["message"]


@pytest.mark.asyncio
async def test_maida_gdf_dry_run_switches_to_sp_sadt_when_medical_order_provided(tmp_path: Path) -> None:
    pdf = tmp_path / "pedido_nutri.pdf"
    pdf.write_bytes(b"%PDF-1.4\nteste\n")
    conn = MaidaGdfConnector(dry_run=True)
    res = await conn.authorize_consultation(
        card_number="010057735",
        patient_name="PACIENTE TESTE",
        specialty="Nutrição",
        procedure_codes=["10101012"],
        appointment_type="Consulta",
        guide_type="Consulta",
        medical_order_pdf_path=pdf,
    )
    assert res["status"] == "DRY_RUN"
    assert res["guide_type"] == "SP/SADT"
    assert "SP/SADT" in res["message"]
    assert "pedido_nutri.pdf" in res["message"]
