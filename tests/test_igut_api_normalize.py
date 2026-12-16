from __future__ import annotations

from core.connectors.igut_api import IgutApiConnector


class _Settings:
    igut_client_name = "novagesta"
    igut_api_user = "u"
    igut_api_pass = "p"


def test_normalize_appointment_keeps_card_crm_cbo() -> None:
    conn = IgutApiConnector(_Settings())  # type: ignore[arg-type]
    raw = {
        "status": "success",
        "data": [
            {
                "Paciente": {
                    "id": "104578641",
                    "nome": "IZAC HARI LOPES DA LUZ POSSA",
                    "datadenascimento": "04/02/2026",
                    "cpf": "129.494.091-05",
                    "celular": "(61)9.8351-9072",
                    "email": "luciana.petri@gmail.com",
                    "numerocarteiraconvenio": "0101509964030146",
                },
                "Agendamento": {
                    "id": "894771",
                    "data": "2026-12-07",
                    "horario": "09:00:00",
                    "tipodeatendimento": "Consulta 30 MIN ",
                    "confirmado": "Nao Confirmado",
                    "status": "Agendado",
                    "profissional_solicitante": "BARBARA APARECIDA LOPES CRISTO ALMEIDA",
                    "profissional_solicitante_crm": "25372",
                    "profissional_solicitante_cbo": "251605",
                },
                "Convenio": {"id": "7834", "nome": "SAUDE CAIXA"},
                "Profissional": {
                    "id": "65075",
                    "nome": "BARBARA APARECIDA LOPES CRISTO ALMEIDA",
                    "especialidade": "Pediatra",
                },
                "Local": {"id": "1", "nome": "Unidade Asa Norte"},
                "TipoAtendimento": {"id": "106", "nome": "Consulta 30 MIN "},
            }
        ],
    }

    out = conn._normalize_many(raw)

    assert len(out) == 1
    appt = out[0]
    assert appt["appointment_id"] == "894771"
    assert appt["card_number"] == "0101509964030146"
    assert appt["appointment_type"] == "Consulta 30 MIN"
    assert appt["patient"]["cpf"] == "129.494.091-05"
    assert appt["professional"]["crm"] == "25372"
    assert appt["professional"]["cbo"] == "251605"
    assert appt["insurance"]["name"] == "SAUDE CAIXA"
    assert appt["unit"]["name"] == "Unidade Asa Norte"


def test_normalize_skips_cancelled_and_empty() -> None:
    conn = IgutApiConnector(_Settings())  # type: ignore[arg-type]
    raw = {
        "data": [
            {"Paciente": {"nome": "X"}, "Agendamento": {"id": "1", "data": "2026-12-07", "confirmado": "Desmarcado"}},
            {"Paciente": {"nome": "Y"}, "Agendamento": {}},
        ]
    }
    assert conn._normalize_many(raw) == []


def test_normalize_extracts_multiple_procedures_and_tuss_codes() -> None:
    conn = IgutApiConnector(_Settings())  # type: ignore[arg-type]
    raw = {
        "data": [
            {
                "Paciente": {"id": "10", "nome": "PACIENTE MULTI"},
                "Agendamento": {
                    "id": "999",
                    "data": "2026-12-08",
                    "horario": "14:20:00",
                    "tipodeatendimento": "CONSULTA - 20 MIN + ECOGRAFIA AMBULATORIAL - 15 MIN",
                    "procedimentos": [
                        {"nome": "Consulta em consultorio", "codigo_tuss": "10101012"},
                        {"nome": "US Obstetrica", "codigo_tuss": "40901300"},
                    ],
                },
                "Convenio": {"id": "1", "nome": "GDF SAUDE"},
                "Profissional": {"id": "2", "nome": "DR MARCONDES", "especialidade": "Ginecologia"},
                "Local": {"id": "1", "nome": "Asa Norte"},
            }
        ]
    }
    out = conn._normalize_many(raw)
    assert len(out) == 1
    appt = out[0]
    assert appt["has_multiple_procedures"] is True
    assert appt["explicit_tuss_codes"] == ["10101012", "40901300"]
    assert len(appt["procedures"]) >= 2
