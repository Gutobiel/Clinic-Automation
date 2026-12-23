from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

# Palavras que caracterizam exame/procedimento (sempre exigem pedido médico).
# A lista é intencionalmente conservadora: "consulta", "avaliação" e "sessão"
# NÃO entram aqui, pois dependem da especialidade (ver regras do tenant).
DEFAULT_EXAM_KEYWORDS = (
    "ECOGRAFIA",
    "ECOGRAFICO",
    "EXAME",
    "ULTRASSOM",
    "ULTRASSONOGRAFIA",
    "MORFOLOG",
    "DOPPLER",
    "RESSONANCIA",
    "TOMOGRAFIA",
    "MAMOGRAFIA",
    "RADIOGRAFIA",
    "RAIO X",
    "LABORATORIO",
    "COLETA",
    "BIOPSIA",
    "ENDOSCOPIA",
    "COLONOSCOPIA",
    "ELETROCARDIOGRAMA",
    "ELETROENCEFALOGRAMA",
    "CIRURGIA",
    "PROCEDIMENTO",
    "COMBO",
    "ECOCARDIO",
    "CARDIOTOCO",
    "PREVENTIVO",
    "TRIAGEM",
    "OXIMETRIA",
)


def normalize_text(text: str | None) -> str:
    """Maiúsculas, sem acentos e com espaços normalizados."""
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped.upper()).strip()


@dataclass(frozen=True)
class MedicalOrderDecision:
    required: bool
    reason: str | None = None
    rule_id: str | None = None


class MedicalOrderPolicy:
    """Decide se um atendimento exige pedido médico antes de solicitar autorização.

    Regra de negócio da Nova Gesta (configurável em `config.json`):
    - Consultas em geral NÃO exigem pedido médico.
    - Nutrição (consulta e avaliações) exige.
    - Fonoaudiologia: sessão e laser exigem.
    - Fisioterapia: sessão exige.
    - Psicologia: sessão exige.
    - Exames/procedimentos sempre exigem.

    A política é aplicada no roteamento (`PortalRouter`), de modo que o
    resultado chega ao Auditor Anti-Glosa e ao agente do navegador já correto.
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = config or {}
        self.default_requires = bool(cfg.get("default_requires", False))
        self.always_requires_for_exams = bool(cfg.get("always_requires_for_exams", True))
        raw_keywords = cfg.get("exam_keywords") or DEFAULT_EXAM_KEYWORDS
        self.exam_keywords = tuple(normalize_text(k) for k in raw_keywords if normalize_text(k))
        self.rules: list[dict[str, Any]] = [r for r in (cfg.get("rules") or []) if isinstance(r, dict)]

    @classmethod
    def from_tenant_config(cls, tenant_config: dict[str, Any] | None) -> "MedicalOrderPolicy":
        cfg = (tenant_config or {}).get("medical_order_policy") or {}
        return cls(cfg)

    def evaluate(
        self,
        *,
        specialty: str = "",
        appointment_type: str = "Consulta",
        procedure_codes: Iterable[str] | None = None,
    ) -> MedicalOrderDecision:
        spec = normalize_text(specialty)
        appt = normalize_text(appointment_type)
        codes = [str(c).strip() for c in (procedure_codes or []) if str(c).strip()]

        if self.always_requires_for_exams and self._is_exam(appt):
            return MedicalOrderDecision(
                required=True,
                reason="Exame/procedimento identificado no tipo de atendimento; pedido médico obrigatório.",
                rule_id="exame",
            )

        for rule in self.rules:
            if not self._matches_any(rule.get("specialties"), spec):
                continue
            if not self._matches_appointment_types(rule.get("appointment_types"), appt):
                continue
            required_codes = [str(c).strip() for c in (rule.get("procedure_codes") or []) if str(c).strip()]
            if required_codes and not any(code in codes for code in required_codes):
                continue
            return MedicalOrderDecision(
                required=bool(rule.get("requires", True)),
                reason=str(rule.get("reason") or "") or None,
                rule_id=str(rule.get("id") or "") or None,
            )

        return MedicalOrderDecision(
            required=self.default_requires,
            reason=(
                "Regra padrão do tenant exige pedido médico para este atendimento."
                if self.default_requires
                else "Consulta sem exigência de pedido médico pela política do tenant."
            ),
            rule_id="default",
        )

    def _is_exam(self, appt_norm: str) -> bool:
        return any(keyword in appt_norm for keyword in self.exam_keywords)

    @staticmethod
    def _matches_any(needles: Any, haystack: str) -> bool:
        if not needles:
            return False
        if isinstance(needles, str):
            needles = [needles]
        for needle in needles:
            n = normalize_text(needle)
            if n and haystack and (n in haystack or haystack in n):
                return True
        return False

    @classmethod
    def _matches_appointment_types(cls, allowed: Any, appt_norm: str) -> bool:
        if not allowed:
            return True
        if isinstance(allowed, str):
            allowed = [allowed]
        for item in allowed:
            n = normalize_text(item)
            if not n:
                continue
            if n == "*" or (appt_norm and (n in appt_norm or appt_norm in n)):
                return True
        return False
