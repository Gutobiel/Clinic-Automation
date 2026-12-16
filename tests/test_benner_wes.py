"""Testes unitários do conector Benner WES (sem abrir navegador)."""
from __future__ import annotations

from core.connectors.benner_wes import (
    format_appointment,
    parse_authorization_result,
)


AUTHORIZED_BODY = """
Guia de solicitação SADT
Autorização
94484940
Nº Guia Solicitação
94484940
Senha da Solicitação
944849407
Data de validade
01/04/2027
Situação
Finalizada
Valor total
104,53

Eventos Solicitados
Ações Evento Quantidade Situação
Consulta em consultório (no horário normal ou preestabelecido) 1 Autorizado

Operação concluída: AUTORIZADA.
"""

IN_ANALYSIS_BODY = """
Autorização
94485190
Nº Guia Solicitação
94485190
Data de validade
01/04/2027
Situação
Aberta
Valor total
0,00

Eventos Solicitados
Ações Evento Quantidade Situação
Consulta em consultório (no horário normal ou preestabelecido) 1 Em análise

Operação concluída: Verifique a situação do(s) evento(s).
"""

DENIED_BODY = """
Autorização
94485999
Situação
Fechada
Valor total
0,00

Eventos Solicitados
Consulta em consultório 1 Negado

Operação concluída: NEGADA.
"""


DETAIL_AUTHORIZED_BODY = """
Autorização
94484940
Tipo da autorização
WEB - SP/SADT
Situação
Fechada
Situação da validação da autorização
Aberta
Data
02/12/2026 17:26:00
Data de validade
01/04/2027
Nº Guia Solicitação
94484940
Senha da Solicitação
944849407
"""


def test_parse_authorized_guide() -> None:
    parsed = parse_authorization_result(AUTHORIZED_BODY)
    assert parsed["status"] == "AUTHORIZED"
    assert parsed["authorization"] == "94484940"
    assert parsed["guide_number"] == "94484940"
    assert parsed["auth_password"] == "944849407"
    assert parsed["validity_date"] == "01/04/2027"
    assert parsed["value"] == "104,53"
    assert parsed["event_situation"] == "Autorizado"


def test_parse_detail_page_fechada_is_authorized() -> None:
    parsed = parse_authorization_result(DETAIL_AUTHORIZED_BODY)
    assert parsed["status"] == "AUTHORIZED"
    assert parsed["authorization"] == "94484940"
    assert parsed["auth_password"] == "944849407"
    assert parsed["validity_date"] == "01/04/2027"
    assert parsed["guide_situation"] == "Fechada"
    assert parsed["event_situation"] == ""


def test_parse_in_analysis_guide() -> None:
    parsed = parse_authorization_result(IN_ANALYSIS_BODY)
    assert parsed["status"] == "IN_ANALYSIS"
    assert parsed["authorization"] == "94485190"
    assert parsed["event_situation"] == "Em análise"
    assert "duplicidade" in parsed["denial_reason"]


def test_parse_denied_guide() -> None:
    parsed = parse_authorization_result(DENIED_BODY)
    assert parsed["status"] == "DENIED"
    assert parsed["event_situation"] == "Negado"


def test_parse_empty_body() -> None:
    parsed = parse_authorization_result("")
    assert parsed["status"] == "IN_ANALYSIS"
    assert parsed["authorization"] == ""


def test_format_appointment() -> None:
    date_out, time_out = format_appointment("2026-12-07", "09:00:00")
    assert date_out == "07/12/2026"
    assert time_out == "09:00"


def test_format_appointment_keeps_invalid_date() -> None:
    date_out, time_out = format_appointment("07/12/2026", "09:00")
    assert date_out == "07/12/2026"
    assert time_out == "09:00"
