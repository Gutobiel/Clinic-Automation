"""Decide qual pedido médico preparar no iGUT para cada agendamento.

As regras ficam em `tenants/<clinica>/medical_orders.json`. Nada é adivinhado:
quando a agenda não diz com clareza o que pedir, a decisão é CONFERIR.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.domain.medical_order_policy import normalize_text

PREPARAR = "PREPARAR"
CONFERIR = "CONFERIR"
PULAR = "PULAR"


@dataclass
class ExamItem:
    grupo: str
    subgrupo: str
    marcar: list[str] | None  # None = "Selecionar/Desmarcar Todos"
    cid: str


@dataclass
class ReportItem:
    filtro: str
    modelo: str
    cids: list[str]
    cids_modo: str = "todos"


@dataclass
class OrderPlan:
    decisao: str
    motivo: str = ""
    exames: list[ExamItem] = field(default_factory=list)
    relatorio: ReportItem | None = None
    medico: str = ""
    avisos: list[str] = field(default_factory=list)
    appointment: dict[str, Any] = field(default_factory=dict)

    @property
    def cids(self) -> list[str]:
        if self.relatorio:
            return list(self.relatorio.cids)
        return list(dict.fromkeys(e.cid for e in self.exames))

    def resumo(self) -> str:
        if self.relatorio:
            return f"Relatório > {self.relatorio.modelo}"
        return "; ".join(
            f"{e.grupo} > {e.subgrupo} > {', '.join(e.marcar) if e.marcar else 'todos'}" for e in self.exames
        )


def _text(value: str) -> str:
    """Normaliza e troca US/USG/ULTRASSOM por ECOGRAFIA, para bater com o iGUT."""
    text = normalize_text(value)
    text = re.sub(r"\b(US|USG|ECO|ULTRASSOM|ULTRASSONOGRAFIA)\b", "ECOGRAFIA", text)
    return re.sub(r"\bOBST(ETRICO)?\b\.?", "OBSTETRICA", text)


def _trimestre(text: str) -> int | None:
    m = re.search(r"\b(III|II|I|[123])\s*[Oº°]?\s*TRI", text)
    if m:
        return {"I": 1, "II": 2, "III": 3, "1": 1, "2": 2, "3": 3}[m.group(1)]
    for word, number in (("PRIMEIRO", 1), ("SEGUNDO", 2), ("TERCEIRO", 3)):
        if f"{word} TRI" in text:
            return number
    return None


class MedicalOrderCatalog:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    @classmethod
    def load(cls, path: Path) -> "MedicalOrderCatalog":
        return cls(json.loads(path.read_text(encoding="utf-8")))

    @staticmethod
    def _match(rules: list[dict[str, Any]], text: str) -> dict[str, Any] | None:
        for rule in rules:
            if "trimestre" in rule and rule["trimestre"] != _trimestre(text):
                continue
            if all(term in text for term in rule["termos"]):
                return rule
        return None

    def plan(self, appt: dict[str, Any], *, incluir_particular: bool = False) -> OrderPlan:
        prof = appt.get("professional") or {}
        medico = str(prof.get("name") or "")
        full = _text(appt.get("appointment_type") or "")
        specialty = _text(prof.get("specialty") or "")

        def result(decisao: str, motivo: str = "", **kw: Any) -> OrderPlan:
            kw.setdefault("medico", medico)
            return OrderPlan(decisao, motivo, appointment=appt, **kw)

        if not incluir_particular and "PARTICULAR" in normalize_text((appt.get("insurance") or {}).get("name")):
            return result(PULAR, "Atendimento particular: não há autorização de convênio.")
        skip = self._match(self.data["pular"], full)
        if skip:
            return result(PULAR, skip["motivo"])

        # Um agendamento pode trazer vários exames ("Morfológica + Triagem").
        whole = self._match(self.data["exames"][:1], full)
        parts = [full] if whole else [p.strip() for p in re.split(r"\s*[+;|/]\s*", full) if p.strip()]
        exam_rules: list[dict[str, Any]] = []
        unknown: list[str] = []
        for part in parts:
            rule = self._match(self.data["exames"], part)
            if rule:
                if rule not in exam_rules:
                    exam_rules.append(rule)
            else:
                unknown.append(part)

        if exam_rules:
            if unknown:
                return result(CONFERIR, f"Não reconheci: {', '.join(unknown)}.")
            is_consult = "CONSULTA" in full
            if is_consult and any(r["id"] == "coleta_preventivo" for r in exam_rules):
                exam_rules.insert(0, next(r for r in self.data["exames"] if r["id"] == "triagem"))
                exam_rules = list({r["id"]: r for r in exam_rules}.values())
            if "PREVENTIVO" in full and ("OBSTETR" in specialty and "GINECO" not in specialty):
                return result(CONFERIR, "Preventivo em obstetrícia usa outro grupo (Obstetrícia > Preventivo). Confira qual pedir.")
            only_triage = [r["id"] for r in exam_rules] == ["triagem"]
            return result(
                PREPARAR,
                exames=[
                    ExamItem(r["grupo"], r["subgrupo"], None if r["marcar"] == "TODOS" else list(r["marcar"]), r["cid"])
                    for r in exam_rules
                ],
                medico=self.data["medico_triagem"] if only_triage else medico,
                avisos=[r["aviso"] for r in exam_rules if r.get("aviso")],
            )

        if any(k in full for k in ("ECOGRAFIA", "MORFOLOG", "COMBO", "DOPPLER", "EXAME")):
            return result(CONFERIR, "A agenda não diz qual exame ou trimestre pedir.")

        # Terapias: o tipo do agendamento manda; depois a especialidade do profissional.
        report = self._match(self.data["relatorios"], full) or self._match(self.data["relatorios"], specialty)
        if report:
            return result(
                PREPARAR,
                relatorio=ReportItem(report["filtro"], report["modelo"], list(report["cids"]), report.get("cids_modo", "todos")),
                medico=self.data["medico_terapias"],
                avisos=[report["aviso"]] if report.get("aviso") else [],
            )

        if "CONSULTORIO" in full:
            return result(CONFERIR, "Consulta em consultório: conferir o código antes de pedir.")
        if "CONSULTA" in full and re.search(r"GINECO|OBSTETR", f"{full} {specialty}"):
            triagem = next(r for r in self.data["exames"] if r["id"] == "triagem")
            return result(
                PREPARAR,
                exames=[ExamItem(triagem["grupo"], triagem["subgrupo"], list(triagem["marcar"]), triagem["cid"])],
                avisos=[triagem["aviso"], "Se a consulta for com coleta de preventivo, inclua a coleta."],
            )
        if "CONSULTA" in full or "PEDIATR" in f"{full} {specialty}":
            return result(PULAR, "Consulta sem pedido médico.")
        return result(CONFERIR, "Tipo de agendamento fora das regras do documento.")

    def plan_agenda(self, appts: list[dict[str, Any]], *, incluir_particular: bool = False) -> list[OrderPlan]:
        plans = [self.plan(a, incluir_particular=incluir_particular) for a in appts]

        def is_triage(plan: OrderPlan) -> bool:
            return bool(plan.exames) and all(e.marcar and "TRIAGEM" in e.marcar for e in plan.exames)

        def key(plan: OrderPlan) -> tuple[str, str]:
            pat = plan.appointment.get("patient") or {}
            return str(pat.get("id") or pat.get("name") or ""), str(plan.appointment.get("date") or "")

        # Paciente com horário próprio de triagem não recebe a triagem de novo pela consulta.
        own = {key(p) for p in plans if is_triage(p) and "TRIAGEM" in _text(p.appointment.get("appointment_type") or "")}
        for p in plans:
            if is_triage(p) and "TRIAGEM" not in _text(p.appointment.get("appointment_type") or "") and key(p) in own:
                p.decisao, p.motivo, p.exames, p.avisos = PULAR, "A triagem já está em outro horário do mesmo dia.", [], []
        return plans
