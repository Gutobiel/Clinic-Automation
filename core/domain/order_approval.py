"""Aprovação do dia: os pedidos que o médico liberou para o sistema salvar no iGUT.

Salvar assina o pedido com o certificado do médico. Por isso o sistema só salva o que está na
lista aprovada hoje, e do jeito que foi aprovado: se a agenda ou a regra mudar depois, o pedido
sai da aprovação e fica para a próxima lista.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date, datetime

from core.domain.medical_order_catalog import OrderPlan


def _content(plan: OrderPlan) -> str:
    """Resumo do que foi aprovado, sem guardar dados da paciente: muda se mudar a pessoa, o exame ou o CID."""
    appt = plan.appointment
    patient, insurance = appt.get("patient") or {}, appt.get("insurance") or {}
    approved = [
        plan.chave, str(appt.get("date"))[:10], patient.get("name"), patient.get("cpf"), insurance.get("name"), plan.medico,
        [asdict(e) for e in plan.exames], asdict(plan.relatorio) if plan.relatorio else None,
    ]
    return hashlib.sha256(json.dumps(approved, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class DailyApproval:
    por: str  # quem aprovou
    em: datetime
    pedidos: frozenset[str]

    @classmethod
    def of(cls, por: str, plans: list[OrderPlan], em: datetime | None = None) -> "DailyApproval":
        name = " ".join(por.split())
        if not name:
            raise ValueError("A aprovação precisa do nome de quem aprovou.")
        return cls(name, em or datetime.now(), frozenset(_content(p) for p in plans))

    def covers(self, plan: OrderPlan, today: date) -> bool:
        return self.em.date() == today and _content(plan) in self.pedidos
