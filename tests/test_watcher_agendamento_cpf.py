"""Testes unitários do watcher de novo agendamento por CPF (demo controlada)."""

from __future__ import annotations

from core.config.settings import load_tenant_pack
from core.domain.medical_order_policy import MedicalOrderPolicy
from scripts.watcher_agendamento_cpf import (
    detect_new_appointments,
    format_cpf,
    normalize_cpf_digits,
)


def test_cpf_normalization_and_formatting() -> None:
    assert normalize_cpf_digits("058.686.511-03") == "05868651103"
    assert format_cpf("05868651103") == "058.686.511-03"
    assert format_cpf("058.686.511-03") == "058.686.511-03"


def test_detect_new_appointments_ignores_baseline_and_triagem() -> None:
    baseline = {"904095", "904107"}
    current = [
        {"appointment_id": "904095", "appointment_type": "PRIMEIRA CONSULTA - 20 MIN"},
        {"appointment_id": "904107", "appointment_type": "CONSULTA - 20 MIN"},
        {"appointment_id": "905000", "appointment_type": "TRIAGEM"},
    ]
    assert detect_new_appointments(baseline, current) == []


def test_detect_new_appointments_detects_new_and_prioritizes_no_order_consultation() -> None:
    pack = load_tenant_pack("nova-gesta")
    policy = MedicalOrderPolicy.from_tenant_config(pack.config)

    baseline = {"904095"}
    current = [
        {"appointment_id": "904095", "appointment_type": "CONSULTA - 20 MIN", "professional": {"specialty": "Ginecologia"}},
        {"appointment_id": "905010", "appointment_type": "ECOGRAFIA MORFOLOGICA", "professional": {"specialty": "Ultrassonografia"}},
        {"appointment_id": "905009", "appointment_type": "CONSULTA - 20 MIN", "professional": {"specialty": "Ginecologia"}},
    ]
    found = detect_new_appointments(baseline, current, policy=policy)
    assert len(found) == 2
    assert found[0]["appointment_id"] == "905009"
    assert found[1]["appointment_id"] == "905010"
