"""Decide qual pedido médico preparar no iGUT para cada agendamento.

As regras ficam em `tenants/<clinica>/medical_orders.json`. Nada é adivinhado:
uma regra só vale quando explica todas as palavras do agendamento. Palavra
desconhecida, dois pedidos possíveis ou dado faltando viram CONFERIR.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from core.domain.medical_order_policy import normalize_text

PREPARAR = "PREPARAR"
CONFERIR = "CONFERIR"
PULAR = "PULAR"

_TRIMESTRES = {"PRIMEIRO": 1, "SEGUNDO": 2, "TERCEIRO": 3, "I": 1, "II": 2, "III": 3, "1": 1, "2": 2, "3": 3}
_ORDER_FILE = re.compile(r"_pedido_medico_igut-([\w-]+)\.pdf$", re.I)
_AVISO_GESTANTE = "Se a paciente for gestante, o certo é Obstetrícia > Preventivo (CID Z34)."


def order_file_name(signed_on: date, owner: str) -> str:
    """Nome do PDF em 03_Pedidos_Medicos. A chave do pedido (OrderPlan.chave) diz de que guia ele é."""
    return f"{signed_on.isoformat()}_pedido_medico_igut-{owner}.pdf"


def order_file_owner(name: str) -> str:
    """Chave do pedido no nome do PDF; vazio quando o arquivo não foi feito por este sistema."""
    match = _ORDER_FILE.search(name.strip())
    return match.group(1) if match else ""


@dataclass
class ExamItem:
    grupo: str
    subgrupo: str
    marcar: list[str] | None  # None = "Selecionar/Desmarcar Todos"
    cid: str
    lista_tem: str = ""  # exame que tem de estar no subgrupo antes de marcar todos
    no_pdf: list[str] = field(default_factory=list)  # nomes que o PDF tem de trazer; vazio = os de `marcar`


@dataclass
class ReportItem:
    filtro: str
    modelo: str
    cids: list[str]
    cids_modo: str = "todos"
    repetido_igual: bool = False  # há modelos de mesmo nome e mesmo texto; qualquer um serve
    codigos_junto: list[str] = field(default_factory=list)  # vão na guia junto do código de "Códigos", se o convênio aceita
    procedimento: list[str] = field(default_factory=list)  # o relatório só vale como pedido se trouxer um destes nomes

    def sem_procedimento(self, text: str) -> str:
        """Só o relatório basta para a guia quando ele diz o procedimento e o CID (equipe, 30/12/2026). Devolve o que falta; o CID é visto à parte."""
        body = re.sub(r"[^A-Z0-9]+", " ", normalize_text(text))
        if not self.procedimento or any(name in body for name in self.procedimento):
            return ""
        return f"o relatório não traz o nome do procedimento ({', '.join(n.lower() for n in self.procedimento[:3])})"


@dataclass
class OrderPlan:
    decisao: str
    motivo: str = ""
    exames: list[ExamItem] = field(default_factory=list)
    relatorio: ReportItem | None = None
    medico: str = ""
    avisos: list[str] = field(default_factory=list)
    appointment: dict[str, Any] = field(default_factory=dict)
    regras: list[str] = field(default_factory=list)  # ids das regras usadas
    guias: list[str] = field(default_factory=list)  # guias do convênio: "" é a do atendimento; "triagem", "coleta" e "exame" são separadas
    codigos: list[str] = field(default_factory=list)  # códigos da guia, quando a regra já diz
    proposta: str = ""  # o pedido que a tabela código -> pedido daria, enquanto ela espera o ok
    talvez_apos: int = 0  # coleta que a agenda não diz: só entra se o médico confirmar e a última consulta tiver mais dias que isso

    @property
    def guia(self) -> str:
        return self.guias[0] if len(self.guias) == 1 else ""

    @property
    def chave(self) -> str:
        """Identifica o pedido: o número do atendimento e, na guia separada, qual é ela."""
        number = str(self.appointment.get("appointment_id") or "")
        return f"{number}-{self.guia}" if self.guia else number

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


@dataclass
class _Achado:
    """O que uma parte do agendamento pede."""

    tipo: str  # exame | consulta | terapia | pular
    regra: dict[str, Any]


def _text(value: str | None) -> str:
    """Normaliza as formas de escrever que mudam só a aparência, não o pedido."""
    text = normalize_text(value)
    for short, word in (("C/", "COM "), ("P/", "PARA "), ("S/", "SEM ")):
        text = re.sub(rf"\b{short}", word, text)
    # Duração do horário. "24 HORAS" fica: faz parte do nome do Holter.
    text = re.sub(r"\b(?:\d+\s*MII?N(?:UTOS?)?|[12]\s*HORAS?)\b", " ", text)
    text = re.sub(r"\bPRE[\s-]+(NATAL|PARTO)\b", r"PRE\1", text)
    return re.sub(
        r"\b(PRIMEIRO|SEGUNDO|TERCEIRO|III|II|I|[123])[\sOº°.]*TRI(?:M\w*)?\b",
        lambda m: f"TRI{_TRIMESTRES[m.group(1)]}",
        text,
    )


def _is(word: str, term: str) -> bool:
    """Termo curto (até 3 letras) tem de ser a palavra inteira; os outros valem pelo começo."""
    return word == term or (len(term) > 3 and word.startswith(term))


def _any(words: list[str], terms: list[str]) -> bool:
    return any(_is(w, t) for w in words for t in terms)


def _groups(rule: dict[str, Any]) -> list[list[str]]:
    return [t if isinstance(t, list) else [t] for t in rule["termos"]]


class MedicalOrderCatalog:
    def __init__(self, data: dict[str, Any], *, com_tabela: bool = False) -> None:
        # A tabela código -> pedido que espera o ok do Lucas: sem ele, só serve para dizer qual seria o pedido.
        table = data.get("aguarda_ok") or {}
        self.proposta: MedicalOrderCatalog | None = None
        if table and (com_tabela or table.get("liberado")):
            data = self._with_table(data, table)
        elif table:
            self.proposta = MedicalOrderCatalog(data, com_tabela=True)
        self.data = data
        forbidden = {normalize_text(m) for m in data.get("modelos_proibidos", [])}
        for rule in data["relatorios"]:
            if normalize_text(rule["modelo"]) in forbidden:
                raise ValueError(f"O modelo '{rule['modelo']}' é proibido pelo documento e não pode virar pedido.")
        for rule in data["exames"]:
            if rule["marcar"] == "TODOS" and not rule.get("lista_tem"):
                raise ValueError(f"A regra '{rule['id']}' marca todos e precisa dizer um exame que tem de estar na lista (lista_tem).")
        # Palavras que pedem alguma coisa: uma regra de "pular" não pode engolir nenhuma delas.
        self._clinical = ["CONSULTA"] + [
            t for kind in ("exames", "relatorios", "conferir") for rule in data[kind] for alt in _groups(rule) for t in alt
        ]

    @classmethod
    def load(cls, path: Path) -> "MedicalOrderCatalog":
        return cls(json.loads(path.read_text(encoding="utf-8")))

    @staticmethod
    def _with_table(data: dict[str, Any], table: dict[str, Any]) -> dict[str, Any]:
        """As regras com a tabela código -> pedido dentro. Uma regra de mesmo id toma o lugar da antiga."""
        merged = dict(data)
        for kind in ("exames", "relatorios"):
            new = {r["id"]: r for r in table.get(kind) or []}
            merged[kind] = [{**r, **new.pop(r["id"], {})} for r in data[kind]] + list(new.values())
        by_code = dict(data.get("pelo_codigo") or {})
        by_code["conjuntos_primeiro"] = table.get("conjuntos_primeiro") or {}
        by_code["codigos_da_tabela"] = table.get("codigos") or {}
        by_code["so_acompanhado"] = table.get("so_acompanhado") or []
        return {**merged, "pelo_codigo": by_code, "exemplos": table.get("exemplos") or {}}

    # ------------------------------------------------------------------ leitura do texto

    def _words(self, text: str) -> list[str]:
        words = " ".join(self.data["sinonimos"].get(w, w) for w in re.findall(r"[A-Z0-9]+", text)).split()
        return [w for w in words if w not in self.data["palavras_neutras"]]

    def _kind(self, appt: dict[str, Any]) -> str:
        """Tipo do agendamento sem o que a clínica escreve a mais: duração, observação fixa e nome do profissional."""
        text = _text(str(appt.get("appointment_type") or ""))
        # Tipos secundários do agendamento no iGUT: dizem o exame quando o tipo é genérico ("Ecografia ambulatorial - 30 min").
        vagos = (self.data.get("secundarios") or {}).get("genericos", [])
        extras = self._extras(appt)
        if extras:
            text = " + ".join(extras) if any(text.strip().startswith(v) for v in vagos) else " + ".join([text, *extras])
        elif self.generic(appt):
            named, unknown = self._by_codes(appt)
            if named and not unknown:
                text = named  # o nome não diz; os códigos lançados no iGUT dizem
        for written, meaning in self.data["expressoes"].items():
            text = text.replace(written, f" {meaning} ")
        # "Transvaginal - Ana Exemplo", na agenda da própria Ana.
        doctor = re.sub(r"^DRA?\b\.?", "", normalize_text((appt.get("professional") or {}).get("name"))).split()
        head, _, tail = text.rpartition(" - ")
        if head and doctor and re.fullmatch(rf"\s*(?:DRA?\.? )?{re.escape(doctor[0])}(?: [A-Z]+){{0,3}}\s*", tail):
            text = head
        return " ".join(text.split())

    def _extras(self, appt: dict[str, Any]) -> list[str]:
        vagos = (self.data.get("secundarios") or {}).get("genericos", [])
        return [s for s in (_text(str(x)).strip() for x in appt.get("tipos_secundarios") or []) if s and not any(s.startswith(v) for v in vagos)]

    def generic(self, appt: dict[str, Any]) -> bool:
        """Marcação de nome genérico ("Procedimento", "Ecografia ambulatorial"): o exame está em Códigos e Guia, no iGUT."""
        flat = " ".join(_text(str(appt.get("appointment_type") or "")).split()).strip(" -")
        return flat in (self.data.get("pelo_codigo") or {}).get("tipos", [])

    def doctors_order(self, appt: dict[str, Any], codes: list[str]) -> dict[str, Any]:
        """Procedimento cujo pedido o próprio médico escreve (DIU, polipectomia): o que procurar no prontuário e no portal. Vazio = não é."""
        rules = self.data.get("pedido_do_medico") or {}
        if len(codes) != 1 or not isinstance(rule := rules.get(codes[0]), dict):
            return {}
        who = normalize_text((appt.get("insurance") or {}).get("name"))
        device = rule.get("dispositivos") or {}
        return {
            "nome": rule["nome"], "texto": rule["texto"], "codigos": codes, "procurar": [*codes, *rule.get("equivale", [])],
            "dispositivos": device if any(c in who for c in rule.get("dispositivo_nos_convenios", [])) else {}, "sem_exemplo": bool(device) and not any(
                c in who for c in rule.get("dispositivo_nos_convenios", [])),
            "falta": (self.data.get("sem_pedido_pronto") or {}).get(codes[0], ""),
            "recusado": next((t for c, t in (rule.get("recusado_nos_convenios") or {}).items() if c in who), ""),  # o portal não aceita o código
        }

    def _by_codes(self, appt: dict[str, Any]) -> tuple[str, list[str]]:
        """O exame pelos códigos lançados em Códigos e Guia; devolve também os códigos que o catálogo não sabe ler."""
        by_code = self.data.get("pelo_codigo") or {}
        codes = list(dict.fromkeys(c for c in (re.sub(r"\D", "", str(x)) for x in appt.get("igut_codes") or []) if c))
        insurance = normalize_text((appt.get("insurance") or {}).get("name"))
        # Linha da tabela que não tem caso autorizado neste convênio não vale nele.
        proved = self.data.get("exemplos") or {}
        no_case = [c for c in codes if c in proved and not any(normalize_text(k) in insurance for k in proved[c])]
        if no_case:
            return "", no_case
        whole = (by_code.get("conjuntos_primeiro") or {}).get("+".join(sorted(codes)))
        if isinstance(whole, dict):
            whole = next((v for k, v in whole.items() if normalize_text(k) in insurance), "")
        if whole:
            return whole, []
        given = appt.get("igut_qtd") or {}
        left = {c: int(given.get(c) or 1) for c in codes}  # quantidade em Códigos e Guia; sem ela, 1
        names: list[str] = []
        for pair, name in (by_code.get("pares") or {}).items():
            both = pair.split("+")
            if all(left.get(c, 0) >= 1 for c in both):
                names.append(name)
                for c in both:
                    left[c] -= 1
        unknown: list[str] = []
        table = by_code.get("codigos_da_tabela") or {}
        from_table: list[str] = []
        for c in codes:
            if left[c] <= 0:
                continue
            key = f"{c}x{left[c]}" if left[c] > 1 else c
            if key in by_code.get("codigos", {}):
                names.append(by_code["codigos"][key])
            else:
                unknown.append(c)
                from_table += [table[c]] if c in table else []
        if unknown:  # código a código não fechou: o conjunto inteiro pode ser um COMBO, como a equipe monta
            whole = "+".join(sorted(codes))
            if whole in (by_code.get("conjuntos") or {}):
                return by_code["conjuntos"][whole], []
            others = set(codes) - {"40901386"}  # o Doppler sozinho não diz de que exame é
            alone = bool(others) and others <= set(by_code.get("so_acompanhado") or []) and others <= set(unknown)
            if len(from_table) == len(unknown) and not alone:  # e só então a tabela aprovada, código a código
                return " + ".join([*names, *from_table]), []
            unknown = [c for c in unknown if c not in table or alone]
        return " + ".join(names), unknown

    @staticmethod
    def _unexplained(rule: dict[str, Any], words: list[str], extra: list[str] | None = None) -> list[str] | None:
        """Palavras que a regra não explica; None quando falta um dos termos da regra."""
        groups = _groups(rule)
        if not all(_any(words, alt) for alt in groups):
            return None
        known = [t for alt in groups for t in alt] + rule.get("aceita", []) + (extra or [])
        return [w for w in words if not _any([w], known)]

    def _report_area(self, words: list[str]) -> list[dict[str, Any]]:
        return [r for r in self.data["relatorios"] if all(_any(words, alt) for alt in _groups(r))]

    def _rule(self, rule_id: str) -> dict[str, Any]:
        return next(r for r in self.data["exames"] if r["id"] == rule_id)

    @staticmethod
    def _guide(rule: dict[str, Any], exams: list[dict[str, Any]], is_consult: bool) -> str:
        """Guia separada do pedido. A guia de uma consulta leva só a consulta; a triagem também não vai com um exame."""
        if is_consult:
            return rule.get("guia", "exame")
        return "triagem" if rule["id"] == "triagem" and len(exams) > 1 else ""

    def _classify(self, words: list[str], specialty: list[str], area: str, *, skip: bool = True) -> _Achado | None:
        if not words:
            return None
        for rule in self.data["pular"] if skip else []:
            left = self._unexplained(rule, words)
            if rule.get("so_medico") and (self._report_area(words) or self._report_area(specialty)):
                continue
            if left is not None and (rule.get("sempre") or not _any(left, self._clinical)):
                return _Achado("pular", rule)

        exams = [
            r for r in self.data["exames"] if r.get("area", area) == area and self._unexplained(r, words) == []
        ]
        if exams:
            return _Achado("exame", exams[0]) if len(exams) == 1 else None

        # Terapia: vale o que o agendamento diz; se ele for genérico, a especialidade do profissional.
        by_text, by_specialty = self._report_area(words), self._report_area(specialty)
        reports = by_text or by_specialty
        if reports:
            same = not (by_text and by_specialty) or by_text == by_specialty
            generic = {**reports[0], "termos": []} if not by_text else reports[0]
            if len(reports) == 1 and same and self._unexplained(generic, words, self.data["terapias_aceitam"]) == []:
                return _Achado("terapia", reports[0])
            return None

        others = [w for w in words if not _is(w, "CONSULTA")]
        is_consult = len(others) < len(words)
        if is_consult and _any(words + specialty, ["GINECO", "OBSTETR", "PRENATAL", "GESTANTE"]):
            known = all(_any([w], self.data["consulta"]["aceita"]) for w in others)
            return _Achado("consulta", self._rule("triagem")) if known else None
        if not _any(others, self._clinical):
            if _any(specialty, ["PEDIATR"]):
                return _Achado("pular", {"motivo": "Rotina de pediatria não precisa de pedido."})
            if is_consult and specialty:
                return _Achado("pular", {"motivo": "Consulta sem pedido médico."})
        return None

    def _read(self, text: str, specialty: list[str], area: str) -> tuple[list[_Achado], list[str]]:
        """Separa o agendamento em partes ("Morfológica + Triagem") e diz o que cada uma pede."""
        parts = [p for p in re.split(r"[+;|/,]", text) if self._words(p)]
        whole = self._classify(self._words(text), specialty, area, skip=len(parts) <= 1)
        # "Consulta + fisioterapia" com ginecologista são dois pedidos, não uma consulta de fisio.
        two_orders = whole and whole.tipo == "terapia" and len(parts) > 1 and not self._report_area(specialty)
        if whole and not two_orders:
            return [whole], []

        found: list[_Achado] = []
        unknown: list[str] = []
        is_scan = False

        def look(piece: str) -> _Achado | None:
            nonlocal is_scan
            words = self._words(piece)
            is_scan = is_scan or words[:1] == ["ECOGRAFIA"]
            hit = self._classify(words, specialty, area)
            # "Ecografia mamária e axilar": a palavra ecografia vale para as duas.
            return hit or (self._classify(["ECOGRAFIA", *words], specialty, area) if is_scan else None)

        for part in parts:
            hit = look(part)
            if hit:
                found.append(hit)
                continue
            pieces = [p for p in re.split(r"\s(?:E|COM)\s", part) if self._words(p)]
            hits = [look(p) for p in pieces]
            if len(pieces) > 1 and all(hits):
                found += [h for h in hits if h]
            else:
                unknown.append(" ".join(part.split()).strip(" -"))
        return found, unknown

    def _why_not(self, text: str, specialty: list[str]) -> str:
        words = self._words(text)
        for rule in self.data["conferir"]:
            if all(_any(words, alt) for alt in _groups(rule)):
                return rule["motivo"]
        by_text, by_specialty = self._report_area(words), self._report_area(specialty)
        if by_text and by_specialty and by_text != by_specialty:
            return "O agendamento é de uma área e o profissional é de outra."
        if words == ["CONSULTA"] and not specialty:
            return "A agenda não diz a especialidade da consulta."
        return f"Não reconheci: {text}." if words else "A agenda não diz o tipo do agendamento."

    # ------------------------------------------------------------------ decisão

    def table(self, insurance: str) -> str:
        """O nome da tabela de códigos do convênio em Config > Tabelas, no iGUT ("INAS - GDF" -> "GDF").

        Vazio quando não está no mapa ou serve a mais de uma: nunca escolhe uma parecida.
        """
        who = normalize_text(insurance)
        names = self.data.get("tabelas_igut") or {}
        found = {t for key, t in names.items() if not key.startswith("_") and re.search(rf"\b{re.escape(normalize_text(key))}\b", who)}
        return found.pop() if len(found) == 1 else ""

    def card_rule(self, insurance: str) -> dict[str, Any]:
        """Como é a carteirinha do convênio, para ler o número na foto. Vazio quando o programa ainda não a conhece."""
        who = normalize_text(insurance)
        return next((r for key, r in (self.data.get("carteirinhas") or {}).items() if not key.startswith("_") and key in who), {})

    @staticmethod
    def short_name(insurance: str) -> str:
        """O convênio como a equipe fala, para os avisos."""
        name = normalize_text(insurance)
        return "GDF" if "GDF" in name else "Saúde Caixa" if "CAIXA" in name else insurance.strip().title()

    def return_days(self, insurance: str) -> dict[str, int]:
        """O prazo de retorno do convênio: até `retorno` dias, sem guia; até `pessoa` dias, uma pessoa decide. Vazio = não sei."""
        who = normalize_text(insurance)
        return next((r for key, r in (self.data.get("retorno") or {}).items() if not key.startswith("_") and key in who), {})

    @property
    def finishes_old(self) -> bool:
        """A lista automática finaliza a consulta que ficou aberta de um dia anterior e começa uma nova."""
        return bool((self.data.get("consulta_antiga") or {}).get("finalizar"))

    def order_days(self, insurance: str) -> int:
        """Quantos dias o pedido médico vale neste convênio, contados da emissão."""
        who, rule = normalize_text(insurance), self.data.get("validade_do_pedido") or {}
        return int(next((d for key, d in rule.items() if not key.startswith("_") and key != "padrao" and key in who), rule.get("padrao", 30)))

    def no_guide(self, appt: dict[str, Any]) -> str:
        """Por que este atendimento não pede guia nenhuma (laboratório, particular, o que a clínica não faz). Vazio = pede.

        Pular o pedido médico não é o mesmo que pular a guia: uma consulta não tem pedido e tem guia; um exame de laboratório
        não pode virar guia de consulta.
        """
        if appt.get("retorno"):  # consulta dentro do prazo de retorno (scripts/preparar_pedidos_medicos.py, mark_returns)
            return str(appt["retorno"])
        prof = appt.get("professional") or {}
        who = normalize_text(f"{prof.get('name') or ''} {prof.get('specialty') or ''}")
        for agenda, why in (self.data.get("agendas_sem_guia") or {}).items():
            if agenda in who:
                return why
        found, unknown = self._read(self._kind(appt), self._words(_text(prof.get("specialty"))), "GINECOLOGIA")
        if (never := self.never_triage(appt)) and found and not unknown and all(f.tipo == "exame" and f.regra.get("id") == "triagem" for f in found):
            return never
        if found and not unknown and all(f.tipo == "pular" and f.regra.get("sem_guia") for f in found):
            return " ".join(dict.fromkeys(f.regra["motivo"] for f in found))
        return ""

    def never_triage(self, appt: dict[str, Any]) -> str:
        """Por que este convênio não leva triagem nem quando ela está marcada na agenda (o convênio glosa). Vazio = leva."""
        who = normalize_text((appt.get("insurance") or {}).get("name"))
        return next((why for name, why in (self.data["consulta"].get("nunca_triagem") or {}).items() if not name.startswith("_") and name in who), "")

    def plan(self, appt: dict[str, Any], **options: Any) -> OrderPlan:
        """O que o agendamento pede. Quando só a tabela que espera o ok resolve, fica com uma pessoa e diz qual seria o pedido."""
        found = self._plan(appt, **options)
        if found.decisao == CONFERIR and self.proposta:
            idea = self.proposta._plan(appt, **options)
            if idea.decisao == PREPARAR:
                found.proposta = f"{idea.resumo()} (CID {', '.join(idea.cids)})"
                # O código lançado continua no aviso: é por ele que a equipe confere.
                visto = found.motivo.replace("O sistema ainda não sabe qual pedido fazer para esse código.", "").strip()
                found.motivo = f"{visto} Pelos casos já autorizados, o pedido seria {found.proposta}. O sistema só usa depois do ok do Lucas na tabela de códigos.".strip()
        return found

    def _plan(
        self, appt: dict[str, Any], *, incluir_particular: bool = False, triagem_em_outro_horario: bool = False,
        guia: str | None = None,
    ) -> OrderPlan:
        """O que o agendamento pede. Pode juntar mais de um pedido; com `guia`, só o pedido daquela guia (ver `orders`)."""
        prof = appt.get("professional") or {}
        patient = appt.get("patient") or {}
        insurance = normalize_text((appt.get("insurance") or {}).get("name"))
        kind = str(appt.get("appointment_type") or "")
        text = self._kind(appt)
        specialty = self._words(_text(prof.get("specialty")))
        context = self._words(text)
        avisos: list[str] = []

        def result(decisao: str, motivo: str = "", **kw: Any) -> OrderPlan:
            return OrderPlan(decisao, motivo, avisos=avisos, appointment=appt, medico=self.data["medico"], **kw)

        if "PARTICULAR" in insurance and not incluir_particular:
            return result(PULAR, "Atendimento particular: não há autorização de convênio.")
        # Estados que a equipe marca na agenda e que pedem uma pessoa (ex.: "Em Análise": a guia já foi pedida).
        estado = " ".join(normalize_text(appt.get("status_avulso")).split())
        if estado and estado in (self.data.get("estado_da_agenda") or {}):
            return result(CONFERIR, self.data["estado_da_agenda"][estado])
        # Marcação genérica: o que vale são os códigos lançados no iGUT. Código que o catálogo não sabe ler: uma pessoa.
        if appt.get("igut_codes") and not self._extras(appt) and self.generic(appt):
            unknown = self._by_codes(appt)[1]
            if unknown:
                nomes = appt.get("igut_nomes") or {}
                lidos = "; ".join(f"{nomes.get(c) or 'sem nome'} ({c})" for c in unknown)
                if own := self.doctors_order(appt, unknown):
                    rest = [f"{nomes.get(c) or 'sem nome'} ({c})" for c in map(str, appt["igut_codes"]) if c not in own["codigos"]]
                    if rest:
                        avisos.append(f"Em Códigos e Guia também há {'; '.join(rest)}. Só vai nesta guia o que o médico pediu; confira se este precisa de outra.")
                    plan = result(PREPARAR, relatorio=ReportItem("", f"pedido que o médico já escreveu ({own['nome']})", [], procedimento=own["texto"]),
                                  codigos=list(own["codigos"]), regras=["pedido_do_medico"])
                    plan.appointment = {**appt, "pedido_do_medico": own}
                    return plan
                ditos = [t for c in unknown if (t := (self.data.get("sem_pedido_pronto") or {}).get(c))]
                if ditos:
                    return result(CONFERIR, f"Em Códigos e Guia, no iGUT: {lidos}. {' '.join(dict.fromkeys(ditos))}")
                if set(unknown) & set((self.data.get("aguarda_ok") or {}).get("exemplos") or {}) and not (self.proposta and not self.proposta._by_codes(appt)[1]):
                    return result(CONFERIR, f"Em Códigos e Guia, no iGUT: {lidos}. Não há caso anterior autorizado neste convênio com este código: o médico diz qual pedido fazer.")
                return result(CONFERIR, f"Em Códigos e Guia, no iGUT: {lidos}. O sistema ainda não sabe qual pedido fazer para esse código.")
        # Sem tipo na agenda, o conector devolve "Consulta" e nenhum procedimento.
        if appt.get("procedures") == [] and text == "CONSULTA":
            return result(CONFERIR, "A agenda não diz o tipo do agendamento.")

        # Obstetrícia só quando está claro; "Ginecologia e Obstetrícia" não diz se a paciente é gestante.
        obstetric = ["OBSTETR", "PRENATAL", "GESTANTE"]
        source = context if _any(context, [*obstetric, "GINECO"]) else specialty
        area = "OBSTETRICIA" if _any(source, obstetric) and not _any(source, ["GINECO"]) else "GINECOLOGIA"
        only_gyn = _any(source, ["GINECO"]) and not _any(source, obstetric)

        found, unknown = self._read(text, specialty, area)
        # O tipo não diz o exame, mas a equipe já lançou os códigos em Códigos e Guia: valem os códigos.
        if (unknown or not found) and appt.get("igut_codes") and not self.generic(appt):
            named, missing = self._by_codes(appt)
            if named and not missing:
                found, unknown = self._read(named, specialty, area)
                text = named
                avisos.append(f"O tipo do agendamento ({kind}) não diz o exame: valem os códigos lançados em Códigos e Guia, no iGUT.")
            else:
                nomes = appt.get("igut_nomes") or {}
                lidos = "; ".join(f"{nomes.get(c) or 'sem nome'} ({c})" for c in missing)
                return result(CONFERIR, f"Não reconheci o tipo do agendamento ({kind}), e em Códigos e Guia há código que o sistema ainda não sabe ler: {lidos}.")
        extra = [
            str(p.get("name")) for p in appt.get("procedures") or []
            if p.get("name") and normalize_text(p["name"]) not in normalize_text(kind)
        ]
        if extra:
            avisos.append(f"O iGUT também lista neste horário: {', '.join(extra)}. Confira se entra no pedido.")
        if unknown or not found:
            return result(CONFERIR, " ".join(dict.fromkeys(self._why_not(t, specialty) for t in unknown or [text])))

        for rule in self.data["exames"]:
            both = set(rule.get("junta", []))
            if both and both <= {f.regra.get("id") for f in found}:
                found = [f for f in found if f.regra.get("id") not in both] + [_Achado("exame", rule)]
        skipped = [f.regra["motivo"] for f in found if f.tipo == "pular"]
        reports = list({f.regra["id"]: f.regra for f in found if f.tipo == "terapia"}.values())
        is_consult = any(f.tipo == "consulta" for f in found)
        written = _any(context, _groups(self._rule("triagem"))[0])
        why = ""
        if triagem_em_outro_horario:
            why = "A triagem tem agendamento próprio no mesmo dia."
        elif not written and _any(self._words(insurance), self.data["consulta"]["sem_triagem"]):
            why = "A clínica não pede triagem neste convênio."
        elif not written and not self.data["consulta"]["acrescentar"]:
            why = "A agenda não pede triagem, e o programa não acrescenta sozinho."
        if never := self.never_triage(appt):
            why = never
        if (is_consult or never) and why and (is_consult or any(f.regra.get("id") == "triagem" for f in found)):
            skipped.insert(0, why)
            found = [f for f in found if f.regra.get("id") != "triagem"]
        exams = list({f.regra["id"]: f.regra for f in found if f.tipo in ("exame", "consulta")}.values())

        if not exams and not reports:
            return result(PULAR, " ".join(dict.fromkeys(skipped)))
        if reports and (exams or len(reports) > 1):
            return result(CONFERIR, "A agenda junta pedidos diferentes. Cada terapia e os exames são pedidos separados.")
        main_cids = {r["cid"] for r in exams if r["id"] != "triagem"}
        if len(main_cids) > 1:
            return result(CONFERIR, f"Os exames têm CIDs diferentes ({', '.join(sorted(main_cids))}). Confira se são pedidos separados.")
        if main_cids and _any(specialty, self.data["nao_medicos"]):
            return result(CONFERIR, "O profissional da agenda não é médico. Confira se o exame é mesmo neste horário.")

        missing = [
            what for what, ok in (
                ("o nome do paciente", str(patient.get("name") or "").strip()),
                ("o CPF do paciente", len(re.sub(r"\D", "", str(patient.get("cpf") or ""))) == 11),
                ("o convênio", insurance),
                ("o profissional", str(prof.get("name") or "").strip() or reports),
            ) if not ok
        ]
        if missing:
            return result(CONFERIR, f"Falta na agenda: {', '.join(missing)}.")

        avisos += [f"Fora do pedido: {motivo}" for motivo in dict.fromkeys(skipped)]
        only_triage = [r["id"] for r in exams] == ["triagem"]
        of_guide = {r["id"]: self._guide(r, exams, is_consult) for r in exams}
        exams = [r for r in exams if guia in (None, of_guide[r["id"]])]
        avisos += [r["aviso"] for r in exams + reports if r.get("aviso")]
        if reports:
            rule = reports[0]
            return result(
                PREPARAR,
                relatorio=ReportItem(
                    rule["filtro"], rule["modelo"], list(rule["cids"]), rule.get("cids_modo", "todos"),
                    bool(rule.get("repetido_igual")), list(rule.get("codigos_junto", [])), list(rule.get("procedimento", [])),
                ),
                regras=[rule["id"]],
            )

        if any(r.get("area") == "GINECOLOGIA" for r in exams) and not only_gyn:
            avisos.append(_AVISO_GESTANTE)
        if is_consult and only_triage:
            avisos.append("Se a consulta for com coleta de preventivo, faça também o pedido da coleta.")
        known = [self.data["guias"].get(r.get("guia", ""), {}).get("codigos", []) for r in exams]
        return result(
            PREPARAR,
            exames=[
                ExamItem(
                    r["grupo"], r["subgrupo"], None if r["marcar"] == "TODOS" else list(r["marcar"]), r["cid"],
                    r.get("lista_tem", ""), list(r.get("no_pdf", [])),
                )
                for r in exams
            ],
            regras=[r["id"] for r in exams],
            guias=list(dict.fromkeys(of_guide[r["id"]] for r in exams)),
            codigos=[code for codes in known for code in codes] if all(known) else [],
        )

    @staticmethod
    def by_insurance(value: Any, insurance: str) -> list[str]:
        """Uma lista de códigos, ou um dicionário convênio -> lista (cada convênio como a equipe faz nele; "_" é o padrão)."""
        if isinstance(value, dict):
            name = normalize_text(insurance)
            for key, codes in value.items():
                if key not in ("_", "padrao") and normalize_text(key) in name:
                    return list(codes)
            return list(value.get("padrao") or [])
        return list(value or [])

    def default_codes(self, plan: OrderPlan) -> tuple[list[str], list[str]]:
        """Códigos da guia pela regra (campo tuss), quando todas as regras do pedido trazem um: (principais, junto).
        Com um dicionário por convênio, vale o do convênio do atendimento (ex.: endovaginal 40901297 no Saúde Caixa)."""
        rules = {r["id"]: r for r in [*self.data["exames"], *self.data["relatorios"]]}
        insurance = str((plan.appointment.get("insurance") or {}).get("name") or "")
        chosen = [rules.get(rid) for rid in plan.regras]
        mains = [self.by_insurance(r.get("tuss"), insurance) if r else [] for r in chosen]
        if not chosen or not all(mains):
            return [], []
        main = list(dict.fromkeys(c for codes in mains for c in codes))
        extra = list(dict.fromkeys(c for r in chosen for c in self.junto(r, insurance) if c not in main))
        return main, extra

    def junto(self, rule: dict[str, Any], insurance: str) -> list[str]:
        """Os códigos que vão junto (nutrição: avaliações), os do convênio quando a regra diz."""
        per = rule.get("codigos_junto_por_convenio") or {}
        name = normalize_text(insurance)
        for key, codes in per.items():
            if key != "_" and normalize_text(key) in name:
                return list(codes)
        return list(rule.get("codigos_junto", []))

    @staticmethod
    def always_together(rule: dict[str, Any], insurance: str) -> bool:
        """A clínica manda estes códigos sempre juntos neste convênio, mesmo que a tabela do iGUT não mostre todos."""
        return any(normalize_text(c) in normalize_text(insurance) for c in rule.get("sempre_junto") or [])

    def always_together_codes(self, plan: OrderPlan) -> set[str]:
        """Os códigos da regra que vão mesmo sem estar na tabela do iGUT: os que vão sempre juntos e, onde as guias da equipe provam, o principal."""
        name = str((plan.appointment.get("insurance") or {}).get("name") or "")
        found: set[str] = set()
        for rule in self.data["relatorios"]:
            if rule["id"] in plan.regras:
                found |= set(self.junto(rule, name)) if self.always_together(rule, name) else set()
                found |= set(rule.get("tuss") or []) if any(normalize_text(c) in normalize_text(name) for c in rule.get("fora_da_tabela") or []) else set()
        return found

    def orders(self, appt: dict[str, Any], **options: Any) -> list[OrderPlan]:
        """Um pedido por guia do convênio.

        Nas guias já autorizadas, a triagem, a coleta e o exame feitos numa consulta estão
        em guias separadas, cada uma com o seu pedido e um CID só.
        """
        whole = self.plan(appt, **options)
        return [self.plan(appt, **options, guia=g) for g in whole.guias] if len(whole.guias) > 1 else [whole]

    def extras_of_consult(self, appt: dict[str, Any]) -> list[str]:
        """O que vai junto desta consulta em guia própria, no convênio e com o profissional dela: a triagem e, com ginecologista, a coleta.

        Só diz o que cabe. Se a paciente já tem uma marcada, se é gestante ou se já fez as do ano, quem vê é `add_triage_and_smear`
        (scripts/preparar_pedidos_medicos.py), que lê a agenda dela.
        """
        rule = self.data["consulta"].get("acrescenta_na_lista") or {}
        insurance = normalize_text((appt.get("insurance") or {}).get("name"))
        if not any(normalize_text(c) in insurance for c in rule.get("convenios") or []):
            return []
        specialty = self._words(_text((appt.get("professional") or {}).get("specialty")))
        kind = self._kind({**appt, "tipos_secundarios": []})
        found, unknown = self._read(kind, specialty, "GINECOLOGIA")
        if unknown or not found or any(f.tipo != "consulta" for f in found):
            return []
        pregnant = _any(self._words(kind), ["OBSTETR", "PRENATAL", "GESTANTE"]) and not _any(self._words(kind), ["GINECO"])
        return ["triagem", "coleta"] if self.obstetrician_smear_days(appt) or (_any(specialty, ["GINECO"]) and not pregnant) else ["triagem"]

    def obstetrician_smear_days(self, appt: dict[str, Any]) -> int:
        """Obstetra que pede a coleta quando não houve outra nestes dias (Dra. Ellen). 0 = a regra comum."""
        rule = (self.data["consulta"].get("acrescenta_na_lista") or {}).get("coleta") or {}
        doctor = normalize_text((appt.get("professional") or {}).get("name"))
        return next((days for name, days in (rule.get("obstetras") or {}).items() if normalize_text(name) == doctor), 0)

    def triage_with_exam(self, orders: list[OrderPlan]) -> None:
        """Triagem junto com o exame da mesma paciente no mesmo dia leva o CID do exame (regra da equipe)."""
        junto = self.data.get("triagem_junto") or {}
        if not junto.get("cid"):
            return

        def key(plan: OrderPlan) -> tuple[str, str]:
            pat = plan.appointment.get("patient") or {}
            return str(pat.get("id") or pat.get("name") or ""), str(plan.appointment.get("date") or "")

        for order in orders:
            if order.decisao != PREPARAR or order.regras != ["triagem"] or order.cids == [junto["cid"]]:
                continue
            with_exam = [o for o in orders if o is not order and o.decisao == PREPARAR and "triagem" not in o.regras
                         and key(o) == key(order) and set(o.cids) & set(junto.get("quando_o_exame_tem", []))]
            if with_exam:
                for item in order.exames:
                    item.cid = junto["cid"]
                order.avisos.append(f"CID {junto['cid']} na triagem porque ela vai junto com {with_exam[0].resumo()} (sozinha seria R06.0).")

    def possible_coletas(self, appts: list[dict[str, Any]], *, incluir_particular: bool = False) -> list[OrderPlan]:
        """O pedido da coleta para as consultas de ginecologia em que a agenda diz só "Consulta".

        A equipe marca de forma genérica e acrescenta a coleta antes de autorizar. Quem vai ter, o médico
        diz na aprovação do dia: aqui nada é decidido.
        """
        if not self.data["consulta"]["acrescentar"]:
            return []
        rule = self.data["consulta"]["coleta_talvez"]
        never = {normalize_text(n) for n in rule["nunca_profissional"]}
        found = []
        for appt in appts:
            prof, kind = appt.get("professional") or {}, self._kind(appt)
            said = self.orders(appt, incluir_particular=incluir_particular)
            if (
                "CONSULTA" not in self._words(kind)
                or any(p.decisao == CONFERIR or "coleta_preventivo" in p.regras for p in said)
                or not _any(self._words(kind) + self._words(_text(prof.get("specialty"))), ["GINECO"])
                or normalize_text(prof.get("name")) in never
                or _any(self._words(normalize_text((appt.get("insurance") or {}).get("name"))), rule["nunca_convenio"])
            ):
                continue
            with_coleta = {**appt, "appointment_type": f"{appt['appointment_type']} + Coleta de preventivo"}
            for plan in self.orders(with_coleta, incluir_particular=incluir_particular):
                if plan.decisao == PREPARAR and plan.regras == ["coleta_preventivo"]:
                    plan.appointment, plan.talvez_apos = appt, rule["dias_sem_consulta"]
                    found.append(plan)
        return found

    def guide_type(self, plan: OrderPlan) -> str:
        """Tipo de atendimento da guia separada: o da agenda é o da consulta."""
        return self.data["guias"].get(plan.guia, {}).get("tipo") or f"Exame: {plan.resumo()}"

    def plan_agenda(self, appts: list[dict[str, Any]], *, incluir_particular: bool = False) -> list[OrderPlan]:
        """Os pedidos do dia, um por guia."""

        def key_of(appt: dict[str, Any]) -> tuple[str, str]:
            pat = appt.get("patient") or {}
            return str(pat.get("id") or pat.get("name") or ""), str(appt.get("date") or "")

        # Profissional sem especialidade no cadastro do iGUT: vale a que a clínica informou (o resto segue igual).
        informadas = {k: v for k, v in (self.data.get("especialidade_do_profissional") or {}).items() if k != "_"}
        appts = [
            {**a, "professional": {**a["professional"], "specialty": informadas[str(a["professional"].get("id"))]}}
            if not (a.get("professional") or {}).get("specialty") and str((a.get("professional") or {}).get("id")) in informadas else a
            for a in appts
        ]
        # A equipe marca a coleta e a triagem como agendamentos próprios da paciente, e o iGUT repete esses tipos
        # como "secundários" da consulta. Esses já têm o seu agendamento (e a sua guia): não entram na consulta.
        types: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for a in appts:
            types.setdefault(key_of(a), []).append((str(a.get("appointment_id") or ""), " ".join(_text(str(a.get("appointment_type") or "")).split())))
        appts = [
            {**a, "tipos_secundarios": [
                s for s in a["tipos_secundarios"]
                if " ".join(_text(str(s)).split()) not in {t for i, t in types[key_of(a)] if i != str(a.get("appointment_id") or "")}
            ]} if a.get("tipos_secundarios") else a
            for a in appts
        ]
        plans = [self.plan(a, incluir_particular=incluir_particular) for a in appts]

        def key(plan: OrderPlan) -> tuple[str, str]:
            return key_of(plan.appointment)

        def own_slot(plan: OrderPlan) -> bool:
            return "CONSULTA" not in self._words(self._kind(plan.appointment))

        # Paciente com horário próprio de triagem não recebe a triagem de novo pela consulta.
        own = {key(p) for p in plans if p.decisao == PREPARAR and "triagem" in p.regras and own_slot(p)}
        orders = [
            order for p in plans for order in self.orders(
                p.appointment, incluir_particular=incluir_particular,
                triagem_em_outro_horario=not own_slot(p) and key(p) in own,
            )
        ]
        self.triage_with_exam(orders)
        return orders
