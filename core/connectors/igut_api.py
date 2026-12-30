from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any
from urllib.parse import quote

import httpx

from core.config.settings import AppSettings

logger = logging.getLogger(__name__)

IGUT_BASE_URL = "https://api.igut.med.br"
JA_VEIO = (2, 1, 5)  # Finalizado, Fila de Espera, Em Andamento
_RETRYABLE_STATUSES = {502, 503, 504}


def encode_igut_client_token(client_name: str) -> str:
    raw = (client_name or "").strip()
    try:
        decoded = base64.b64decode(raw).decode("utf-8")
        if len(decoded) >= 3 and re.match(r"^[a-z0-9_-]+$", decoded, re.I):
            if base64.b64encode(decoded.encode("utf-8")).decode("ascii") == raw:
                return raw
    except Exception:
        pass
    normalized = re.sub(r"\s+", "", raw.lower())
    return base64.b64encode(normalized.encode("utf-8")).decode("ascii")


class IgutApiConnector:
    """Conector assíncrono oficial para a API REST v2 do iGUT."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.base_url = IGUT_BASE_URL
        self._access_token: str | None = None

    def is_configured(self) -> bool:
        return bool(
            self.settings.igut_client_name
            and self.settings.igut_api_user
            and self.settings.igut_api_pass
        )

    @property
    def client_token(self) -> str:
        return encode_igut_client_token(self.settings.igut_client_name)

    async def login(self) -> str:
        if not self.is_configured():
            raise RuntimeError("Credenciais da API iGUT não configuradas.")

        headers = {
            "client_token": self.client_token,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {
            "username": self.settings.igut_api_user,
            "password": self.settings.igut_api_pass,
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            last_exc: Exception | None = None
            resp: httpx.Response | None = None
            for attempt in range(1, 4):
                try:
                    resp = await client.post(f"{self.base_url}/v2/usuarios/login", headers=headers, json=payload)
                    if resp.status_code in _RETRYABLE_STATUSES and attempt < 3:
                        logger.warning("iGUT login retornou %s (tentativa %d/3) — tentando novamente...", resp.status_code, attempt)
                        await asyncio.sleep(2.0 * attempt)
                        continue
                    break
                except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                    last_exc = exc
                    if attempt < 3:
                        logger.warning("iGUT login oscilou (%s, tentativa %d/3) — tentando novamente...", type(exc).__name__, attempt)
                        await asyncio.sleep(2.0 * attempt)
                        continue
                    raise
            if resp is None and last_exc:
                raise last_exc
            assert resp is not None
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") == "failed":
                raise RuntimeError(f"Falha no login iGUT: {data.get('message')}")
            token = (
                (data.get("data") or {}).get("token")
                or data.get("token")
                or (data.get("data") or {}).get("access_token")
                or data.get("access_token")
            )
            if not token:
                raise RuntimeError("Resposta de login iGUT não retornou token.")
            self._access_token = str(token).strip()
            return self._access_token

    async def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        token = self._access_token or await self.login()
        headers = {
            "client_token": self.client_token,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }
        async with httpx.AsyncClient(timeout=35.0) as client:
            resp: httpx.Response | None = None
            for attempt in range(1, 4):
                try:
                    resp = await client.request(method, f"{self.base_url}{path}", headers=headers, json=body)
                    if resp.status_code == 401:
                        token = await self.login()
                        headers["Authorization"] = f"Bearer {token}"
                        resp = await client.request(method, f"{self.base_url}{path}", headers=headers, json=body)
                    if resp.status_code in _RETRYABLE_STATUSES and attempt < 3:
                        logger.warning("iGUT %s %s retornou %s (tentativa %d/3) — tentando novamente...", method, path, resp.status_code, attempt)
                        await asyncio.sleep(2.0 * attempt)
                        continue
                    break
                except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                    if attempt < 3:
                        logger.warning("iGUT %s %s oscilou (%s, tentativa %d/3) — tentando novamente...", method, path, type(exc).__name__, attempt)
                        await asyncio.sleep(2.0 * attempt)
                        continue
                    raise
            assert resp is not None
            if resp.status_code == 404:
                return {"status": "not_found", "data": []}
            resp.raise_for_status()
            return resp.json()

    async def list_scheduled_appointments(
        self,
        date_start: str,
        date_end: str | None = None,
        *,
        medico_id: int | str | None = None,
        include_test_doctors: bool = False,
        include_cancelled: bool = False,
    ) -> list[dict[str, Any]]:
        """Busca consultas agendadas (status=3) no período AAAA-MM-DD.

        A API do iGUT só filtra a agenda por data quando `medico_id` é informado
        (endpoint "Buscar por Médico"). Sem ele, use a busca por paciente.
        """
        payload: dict[str, Any] = {
            "Agendamento.data": date_start.strip(),
            "Agendamento.data_fim": (date_end or date_start).strip(),
            "Agendamento.status": 3,
        }
        if medico_id:
            payload["Agendamento.medico_id"] = int(str(medico_id).strip())
        response = await self._request("POST", "/v2/consultas/buscar", payload)
        return self._normalize_many(
            response,
            include_test_doctors=include_test_doctors,
            include_cancelled=include_cancelled,
        )

    async def list_professional_ids(self) -> list[str]:
        """Ids dos profissionais da clínica: a API só devolve a agenda do dia de um por vez."""
        response = await self._request("GET", "/v2/callcenters/profissionais")
        people = [p.get("Profissional") or p for p in response.get("data") or []]
        return list(dict.fromkeys(str(p["id"]).strip() for p in people if p.get("id")))

    async def find_patients(self, name: str) -> list[dict[str, Any]]:
        """Busca pacientes por nome (mínimo 3 letras). Retorna os dados crus."""
        term = (name or "").strip()
        if len(term) < 3:
            return []
        response = await self._request("GET", f"/v2/pacientes/listar?nome={quote(term)}")
        raw = response.get("data", []) if isinstance(response, dict) else []
        out: list[dict[str, Any]] = []
        for item in raw:
            pac = item.get("Paciente") or item
            if isinstance(pac, dict):
                out.append(pac)
        return out

    async def list_appointments_by_patient(
        self,
        *,
        patient_id: str | int | None = None,
        cpf: str | None = None,
        phone: str | None = None,
        include_cancelled: bool = False,
        status: int = 3,
    ) -> list[dict[str, Any]]:
        """Lista os agendamentos de um paciente (id, CPF ou celular): `status` 3 = agendados, 2 = a paciente já veio.

        Já veio: Finalizado (2), Fila de Espera (1) e Em Andamento (5). Caso real (18/12/2026): a consulta feita ficou em Fila de Espera,
        e a guia dela parecia livre.
        """
        payload: dict[str, Any] = {}
        if patient_id:
            payload["Paciente.id"] = str(patient_id).strip()
        elif cpf:
            payload["Paciente.cpf"] = str(cpf).strip()
        elif phone:
            payload["Paciente.celular"] = str(phone).strip()
        else:
            raise ValueError("Informe patient_id, cpf ou phone.")
        found: dict[str, dict[str, Any]] = {}
        for code in JA_VEIO if status == 2 else (status,):
            response = await self._request("POST", "/v2/consultas/buscar", {**payload, "Agendamento.status": code})
            found |= {a["appointment_id"]: a for a in self._normalize_many(response, include_cancelled=include_cancelled)}
        return list(found.values())

    @staticmethod
    def _extract_procedures(
        item: dict[str, Any],
        ag: dict[str, Any],
        tipo_at: dict[str, Any],
    ) -> tuple[list[dict[str, str]], list[str]]:
        """Extrai todos os procedimentos/eventos de um agendamento do iGUT (1 ou mais)."""
        procedures: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        tuss_codes: list[str] = []

        def _add_proc(name: str, code: str = "") -> None:
            clean_name = " ".join((name or "").strip().split())
            clean_code = re.sub(r"\D+", "", str(code or ""))
            if not clean_code and clean_name:
                m = re.search(r"\b(\d{8})\b", clean_name)
                if m:
                    clean_code = m.group(1)
            key = f"{clean_code}|{clean_name.upper()}"
            if not clean_name and not clean_code:
                return
            if key in seen_keys:
                return
            seen_keys.add(key)
            procedures.append({"name": clean_name, "tuss_code": clean_code})
            if clean_code and clean_code not in tuss_codes:
                tuss_codes.append(clean_code)

        # 1. Listas explícitas de procedimentos/serviços/exames retornadas pelo iGUT
        for container in (item, ag):
            for list_key in ("procedimentos", "Procedimentos", "servicos", "Servicos", "exames", "Exames", "Procedimento"):
                raw_val = container.get(list_key)
                if isinstance(raw_val, dict):
                    raw_val = [raw_val]
                if isinstance(raw_val, list):
                    for entry in raw_val:
                        if isinstance(entry, dict):
                            p_name = str(
                                entry.get("nome")
                                or entry.get("descricao")
                                or entry.get("procedimento")
                                or entry.get("servico")
                                or ""
                            ).strip()
                            p_code = str(
                                entry.get("codigo_tuss")
                                or entry.get("tuss")
                                or entry.get("codigo")
                                or ""
                            ).strip()
                            _add_proc(p_name, p_code)
                        elif isinstance(entry, str) and entry.strip():
                            _add_proc(entry)

        # 2. Campos textuais do agendamento (suporta múltiplos itens separados por +, ; ou ,)
        raw_primary = str(
            ag.get("tipodeatendimento")
            or ag.get("procedimento")
            or tipo_at.get("nome")
            or ""
        ).strip()
        if raw_primary:
            parts = [p.strip() for p in re.split(r"\s*(?:\+|;|\be\b(?=\s+(?:eco|us\b|ultra|consulta|exame|doppler|colpo|papanic|biops)))\s*", raw_primary, flags=re.I) if p.strip()]
            for part in parts:
                _add_proc(part)

        # 3. Códigos TUSS explícitos eventualmente informados em observação/texto_ura
        for extra_field in (ag.get("observacao"), ag.get("observacoes"), ag.get("texto_ura")):
            if isinstance(extra_field, str) and extra_field.strip():
                for m in re.finditer(r"\b(\d{8})\b", extra_field):
                    code = m.group(1)
                    if code not in tuss_codes:
                        tuss_codes.append(code)

        return procedures, tuss_codes

    def _normalize_many(
        self,
        response: Any,
        *,
        include_test_doctors: bool = False,
        include_cancelled: bool = False,
    ) -> list[dict[str, Any]]:
        raw_list = (
            response.get("data", [])
            if isinstance(response, dict)
            else (response if isinstance(response, list) else [])
        )
        if not isinstance(raw_list, list):
            return []

        appointments: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            ag = item.get("Agendamento") or item
            pac = item.get("Paciente") or {}
            prof = item.get("Profissional") or item.get("Medico") or {}
            conv = item.get("Convenio") or {}
            loc = item.get("Local") or item.get("Unidade") or {}
            tipo_at = item.get("TipoAtendimento") or {}
            status_avulso_obj = item.get("StatusAvulso") or {}
            status_avulso_str = (
                str(status_avulso_obj.get("nome") or "").strip()
                if isinstance(status_avulso_obj, dict)
                else str(status_avulso_obj or "").strip()
            )

            if not ag.get("id") or not ag.get("data"):
                continue

            confirmed_str = str(ag.get("confirmado") or "").strip()
            status_str = str(ag.get("status") or "").strip()
            if not include_cancelled and (
                re.search(r"desmarcad|cancelad|faltou", confirmed_str, re.I)
                or re.search(r"desmarcad|cancelad", status_str, re.I)
            ):
                continue

            prof_id = str(prof.get("id") or ag.get("medico_id") or "").strip()
            prof_name = str(prof.get("nome") or ag.get("profissional_solicitante") or "").strip()
            if not include_test_doctors and (prof_id == "36564" or re.search(r"ficticio|teste", prof_name, re.I)):
                continue

            procedures, explicit_tuss_codes = self._extract_procedures(item, ag, tipo_at)

            appointments.append(
                {
                    "appointment_id": str(ag["id"]),
                    "date": str(ag["data"]).strip(),
                    "time": str(ag.get("horario") or ag.get("hora_inicio") or "").strip()[:5],
                    "appointment_type": str(
                        ag.get("tipodeatendimento")
                        or ag.get("procedimento")
                        or tipo_at.get("nome")
                        or "Consulta"
                    ).strip(),
                    "appointment_type_id": str(tipo_at.get("id") or "").strip(),
                    "procedures": procedures,
                    "explicit_tuss_codes": explicit_tuss_codes,
                    "has_multiple_procedures": len(procedures) > 1 or len(explicit_tuss_codes) > 1,
                    "confirmed_status": confirmed_str or "Nao Confirmado",
                    "status": status_str or "Agendado",
                    "status_avulso": status_avulso_str,
                    "card_number": str(pac.get("numerocarteiraconvenio") or "").strip(),
                    # A recepção costuma digitar a carteirinha no agendamento, e não no cadastro.
                    "agenda_card_number": str(ag.get("numerocarteiraconvenio") or "").strip(),
                    "agenda_card_validity": str(ag.get("datavalidade") or "").strip(),
                    "texto_ura": str(ag.get("texto_ura") or "").strip(),
                    "patient": {
                        "id": str(pac.get("id") or ""),
                        "name": str(pac.get("nome") or pac.get("nomesocial") or "").strip(),
                        "cpf": str(pac.get("cpf") or "").strip(),
                        "phone": str(pac.get("celular") or "").strip(),
                        "birth_date": str(pac.get("datadenascimento") or "").strip(),
                        "email": str(pac.get("email") or "").strip(),
                    },
                    "professional": {
                        "id": prof_id,
                        "name": prof_name,
                        "specialty": str(prof.get("especialidade") or "").strip(),
                        "crm": str(ag.get("profissional_solicitante_crm") or "").strip(),
                        "cbo": str(ag.get("profissional_solicitante_cbo") or "").strip(),
                    },
                    "insurance": {
                        "id": str(conv.get("id") or ""),
                        "name": str(conv.get("nome") or "").strip(),
                    },
                    "unit": {
                        "id": str(loc.get("id") or "1"),
                        "name": str(loc.get("nome") or "Asa Norte").strip(),
                    },
                }
            )
        return appointments
