"""Aprovação do dia: os pedidos que o médico liberou para o sistema salvar no iGUT.

Salvar assina o pedido com o certificado do médico. Por isso o sistema só salva o que está na lista
aprovada, e com o conteúdo aprovado. Mudou a paciente, o exame, o código, a quantidade, o CID, o convênio
o médico ou o dia do atendimento: precisa aprovar de novo, e o aviso diz o que mudou. Mudou só o horário, o texto da agenda
ou a ordem: a aprovação continua valendo (documento único de 29/12/2026, erro 1). Ela vale 30 dias (Lucas, 30/12/2026).

O médico também pode aprovar de uma vez só, por 30 dias, todos os pedidos que o sistema sabe fazer (`geral`): ele não quer
aprovar um por um (Lucas, 30/12/2026). Quem dá essa aprovação é ele, com o login dele, e pode encerrar quando quiser.
O que o sistema não tem certeza continua indo para uma pessoa: só pedido com regra confirmada chega até aqui.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from core.domain.medical_order_catalog import PREPARAR, OrderPlan
from core.domain.medical_order_policy import normalize_text

SEM_APROVACAO = "Falta a aprovação do médico"
VALE_DIAS = 30  # quanto tempo vale a aprovação do médico, contado do dia em que ele aprovou
_NOMES = {
    "paciente": "a paciente", "dia": "o dia do atendimento", "convenio": "o convênio", "medico": "o médico que assina", "exames": "o exame",
    "codigos": "o código ou a quantidade", "cids": "o CID",
}


def _flat(value: Any) -> str:
    return " ".join(normalize_text(str(value or "")).split())


def approved_content(plan: OrderPlan) -> dict[str, Any]:
    """O que o médico aprova. Sem nome nem CPF: da paciente fica só um resumo embaralhado."""
    appt = plan.appointment
    patient = appt.get("patient") or {}
    person = _flat(patient.get("name")) + "|" + "".join(c for c in str(patient.get("cpf") or "") if c.isdigit())
    exams = [(f"{_flat(e.grupo)} > {_flat(e.subgrupo)} > " + (", ".join(sorted(map(_flat, e.marcar))) if e.marcar else "TODOS"), _flat(e.cid)) for e in plan.exames]
    cids = [f"{name}: {cid}" for name, cid in exams]
    codes = {str(c): 1 for c in plan.codigos}
    given = appt.get("igut_qtd") or {}
    for code in appt.get("igut_codes") or []:  # o que a equipe lançou em Códigos e Guia, com a quantidade
        codes[str(code)] = int(given.get(code) or codes.get(str(code)) or 1)
    codes |= {str(c): int(n) for c, n in ((appt.get("como_a_ultima") or {}).get("codigos") or {}).items()}  # terapia igual à última guia
    package = appt.get("pacote_mensal") or {}
    if package:  # guia do mês: a quantidade é a de sessões
        codes[f"sessões em {package.get('mes')}"] = int(package.get("sessoes") or 0)
    names = [name for name, _ in exams]
    if plan.relatorio:
        names.append(f"RELATORIO > {_flat(plan.relatorio.modelo)}")
        cids += [f"RELATORIO: {_flat(c)}" for c in plan.relatorio.cids]
        codes |= {str(c): codes.get(str(c), 1) for c in plan.relatorio.codigos_junto}
    return {
        "paciente": hashlib.sha256(person.encode()).hexdigest()[:20], "dia": str(appt.get("date"))[:10], "convenio": _flat((appt.get("insurance") or {}).get("name")),
        "medico": _flat(plan.medico), "exames": sorted(names), "codigos": sorted(f"{c} x{n}" for c, n in codes.items()), "cids": sorted(cids),
    }


def what_changed(before: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """O que mudou do aprovado para agora, em palavras ("o exame", "o CID"). Vazio: nada que precise de nova aprovação."""
    changed = [k for k in _NOMES if before.get(k) != now.get(k)]
    if "exames" in changed and "cids" in changed:  # cada CID leva o nome do exame: só diz "o CID" se ele mudou mesmo
        def only(content: dict[str, Any]) -> set[str]:
            return {str(c).rsplit(": ", 1)[-1] for c in content.get("cids") or []}
        if only(before) == only(now):
            changed.remove("cids")
    return [_NOMES[k] for k in changed]


@dataclass(frozen=True)
class DailyApproval:
    por: str  # quem aprovou
    em: datetime
    conteudos: dict[str, dict[str, Any]] = field(default_factory=dict, hash=False)  # por atendimento: o que foi aprovado
    geral: bool = False  # vale para todo pedido que o sistema sabe fazer, até `ate`

    @classmethod
    def of(cls, por: str, plans: list[OrderPlan], em: datetime | None = None) -> "DailyApproval":
        name = " ".join(por.split())
        if not name:
            raise ValueError("A aprovação precisa do nome de quem aprovou.")
        return cls(name, em or datetime.now(), {p.chave: approved_content(p) for p in plans})

    @classmethod
    def nenhuma(cls) -> "DailyApproval":
        """Ninguém aprovou nada: o que já tem pedido assinado segue; pedido novo não é feito."""
        return cls("", datetime.now())

    @property
    def ate(self) -> date:
        """Último dia em que vale."""
        return self.em.date() + timedelta(days=VALE_DIAS)

    def covers(self, plan: OrderPlan, today: date) -> bool:
        in_time = self.em.date() <= today <= self.ate
        if self.geral:
            return in_time and bool(self.por) and plan.decisao == PREPARAR
        return in_time and self.conteudos.get(plan.chave) == approved_content(plan)

    def why_not(self, plan: OrderPlan, today: date) -> str:
        """Por que este pedido não está aprovado, para a tela. Vazio quando está."""
        if self.covers(plan, today) or plan.appointment.get("pedido_do_medico"):  # o sistema não assina: usa o que o médico já assinou
            return ""
        before = self.conteudos.get(plan.chave)
        if before is None:
            return f"{SEM_APROVACAO}: este pedido ainda não foi aprovado."
        changed = what_changed(before, approved_content(plan))
        if changed:
            return f"{SEM_APROVACAO}: depois da aprovação mudou {' e '.join([', '.join(changed[:-1]), changed[-1]] if len(changed) > 1 else changed)}."
        return f"{SEM_APROVACAO}: a aprovação foi em {self.em:%d/%m/%Y} e vale {VALE_DIAS} dias. Aprove de novo."
