"""Antes de pedir uma guia: o que fazer com cada guia que a paciente já tem (documento único de 29/12/2026, erro 2).

Só decide; quem lê o portal, "Códigos e Guia" e "Arquivos e Imagens" é outro. "Executada" no portal não prova que a guia foi
usada: no GDF ela fica assim segundos depois do pedido. Usada é a que tem um atendimento realizado depois da data dela.

    Mesmo procedimento, livre, não usada e válida ... usar esta
    Já usada em atendimento realizado .............. pedir nova
    Ligada a outro atendimento futuro .............. pedir nova
    De atendimento desmarcado ou com falta ......... usar, se for do mesmo procedimento (consulta: do mesmo médico)
    Em análise ..................................... esperar
    Vencida ou cancelada ........................... pedir nova
    Negada ......................................... avisar uma pessoa
    Sinais que se contradizem ...................... pessoa, com números e datas
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date

USAR, NOVA, ESPERAR, PESSOA = "USAR", "NOVA", "ESPERAR", "PESSOA"
REALIZADO, FUTURO, ABERTO, FALTOU, DESMARCADO = "realizado", "futuro", "não finalizado", "faltou", "desmarcado"
NAO_ACONTECEU = (FALTOU, DESMARCADO)

AUTORIZADA, EXECUTADA, ANALISE, PARCIAL, NEGADA, CANCELADA = "autorizada", "executada", "em análise", "autorizada em parte", "negada", "cancelada"
COMECADA = "começada e não enviada"
DOCUMENTOS = "esperando documentos da clínica"


@dataclass(frozen=True)
class Atendimento:
    """O atendimento que precisa de guia, ou outro da mesma paciente."""

    id: str
    dia: date
    hora: str = ""
    situacao: str = FUTURO
    medico: str = ""
    consulta: bool = False
    gestacao: bool = False  # o tipo ou a anotação fala de gestação (obstétrica, pré-natal, morfológica...)
    parto: bool = False  # "Acompanhamento Obstétrico": em out. a dez/2026, é o parto
    tipo: str = ""  # como está na agenda, em maiúsculas e sem acento

    def __str__(self) -> str:
        return f"{self.dia:%d/%m/%Y}{f' às {self.hora}' if self.hora else ''}"


@dataclass(frozen=True)
class Guia:
    """Uma guia da paciente no portal do convênio."""

    numero: str
    pedida_em: date
    situacao: str
    codigos: frozenset[str] = frozenset()
    consulta: bool = False
    validade: date | None = None
    medico: str = ""  # quem pediu, quando o portal diz
    motivo: str = ""  # por que o convênio negou, com as palavras dele

    def __str__(self) -> str:
        return f"nº {self.numero or 'sem número'} de {self.pedida_em:%d/%m/%Y} ({self.situacao}{f', vale até {self.validade:%d/%m/%Y}' if self.validade else ''})"


@dataclass(frozen=True)
class Decisao:
    fazer: str
    motivo: str
    guia: Guia | None = None

    @property
    def numero(self) -> str:
        return self.guia.numero if self.guia else ""


@dataclass
class Situacao:
    """Tudo o que se sabe da paciente: os atendimentos dela e a que atendimentos cada número de guia está ligado."""

    este: Atendimento
    outros: list[Atendimento] = field(default_factory=list)
    ligados: dict[str, list[Atendimento]] = field(default_factory=dict)  # número da guia -> atendimentos (Códigos e Guia, Arquivos)
    com_numero: set[str] = field(default_factory=set)  # atendimentos com uma guia lançada, qualquer que seja: não gastaram outra
    mesmo_procedimento: frozenset[str] = frozenset()  # códigos do mesmo procedimento (DIU hormonal e não hormonal): a guia com qualquer um serve

    def donos(self, numero: str) -> list[Atendimento]:
        return self.ligados.get(numero.lstrip("0"), [])


def _mesmo_medico(a: str, b: str) -> bool:
    x, y = [{w for w in n.upper().replace(".", " ").split() if len(w) > 2} for n in (a, b)]
    return not x or not y or len(x & y) >= min(2, len(x), len(y))


# Que atendimento gasta que guia. No pedido, o nome é o de quem assina (quase sempre o Dr. Marcondes), e não o de quem atende: o médico só
# serve para comparar consultas. Caso real (13/01/2027): a triagem e a coleta de 15/12 já tinham sido usadas em 17/12 e pareciam livres.
_FAMILIAS = (
    ("41401514", r"TRIAGEM|OXIMETRIA"), ("41301099", r"PREVENTIVO|COLETA"), ("20202", r"CARDIOTOCO"), ("413015", r"COLPOSCOP|VULVOSCOP"),
    ("409", r"ECOGRAFIA|ULTRASS|\bUS\b|DOPPLER|OBSTETRIC|MORFOLOG|VAGINAL|COMBO"),
)
GUIA_SOLTA_DIAS = 30  # a equipe pede a guia poucos dias antes: solta há mais tempo, já não dá para saber de qual atendimento é
_TRIAGEM_E_COLETA = frozenset({"41401514", "41301099"})
_OUTRO_SETOR = re.compile(r"LABORATORIO|MEDICACAO")  # tem guia própria, ou nenhuma


def _gasta(a: Atendimento, g: Guia) -> bool:
    """Este atendimento, que já foi feito, usou uma guia como esta?"""
    if a.situacao != REALIZADO or a.dia < g.pedida_em or (g.validade and a.dia > g.validade) or _OUTRO_SETOR.search(f"{a.medico.upper()} {a.tipo}"):
        return False
    if g.consulta:  # o retorno também conta: em dezembro/2026 a equipe pediu guia para retornos
        return (a.consulta or "RETORNO" in a.tipo) and _mesmo_medico(g.medico, a.medico)
    said = [words for code, words in _FAMILIAS if any(c.startswith(code) for c in g.codigos)]
    if not a.tipo or not said:
        return not a.consulta and _mesmo_medico(g.medico, a.medico)
    return any(re.search(words, a.tipo) for words in said)


def _ja_usadas(guias: list[Guia], s: Situacao) -> dict[str, Atendimento]:
    """As guias que a paciente já gastou sem ninguém lançar o número no iGUT: cada atendimento feito gasta uma, a mais antiga que servia.

    Sobrando uma, ela é a do próximo atendimento. Sobrando mais, a conta não fecha: vale como usada toda guia com um atendimento feito depois."""
    ligados = {a.id for donos in s.ligados.values() for a in donos}
    livres = sorted((g for g in guias if g.situacao in (AUTORIZADA, EXECUTADA) and all(d.situacao in NAO_ACONTECEU for d in s.donos(g.numero))),
                    key=lambda g: (g.situacao != EXECUTADA, g.pedida_em))
    feitos = [a for a in sorted([*s.outros, *_junto_da_consulta(s, guias)], key=lambda a: (a.dia, a.hora)) if a.id not in s.com_numero and a.id not in ligados]
    usadas: dict[str, Atendimento] = {}
    for a in feitos:
        if g := next((g for g in livres if g.numero not in usadas and _gasta(a, g)), None):
            usadas[g.numero] = a
    sobra = {g.numero: a for g in livres if g.numero not in usadas for a in feitos if _gasta(a, g)}
    return {**usadas, **sobra} if len(sobra) > 1 else usadas


def _junto_da_consulta(s: Situacao, guias: list[Guia]) -> list[Atendimento]:
    """A triagem e a coleta feitas na consulta sem ter horário na agenda: a equipe pede as três guias e nem sempre cria os três horários.
    Casos reais: a coleta pedida em 27/11/2026 com a consulta do mesmo dia (GDF) e a triagem de 02/12 (Saúde Caixa)."""
    achados = []
    for codigo, tipo, words in (("41401514", "TRIAGEM", _FAMILIAS[0][1]), ("41301099", "COLETA", _FAMILIAS[1][1])):
        if not any(codigo in g.codigos and g.codigos <= _TRIAGEM_E_COLETA for g in guias):
            continue
        com_horario = {a.dia for a in [s.este, *s.outros] if re.search(words, a.tipo) and not _OUTRO_SETOR.search(f"{a.medico.upper()} {a.tipo}")}
        achados += [replace(a, id=f"{a.id}-{tipo}", consulta=False, tipo=tipo) for a in s.outros
                    if a.situacao == REALIZADO and (a.consulta or "RETORNO" in a.tipo) and a.dia not in com_horario
                    and not re.search(r"SEMANAL|NUTRI|PSICO|FISIO|FONO", a.tipo)]
    return achados


def _faltou_junto(a: Atendimento, todos: list[Atendimento]) -> Atendimento:
    """A recepção marca a falta em um dos horários do dia, e a triagem ou a coleta ficam "não finalizadas" (caso real: 17/11/2026)."""
    dia = [b for b in todos if b.dia == a.dia and b.id != a.id]
    if a.situacao != ABERTO or any(b.situacao == REALIZADO for b in dia):
        return a
    falta = next((b for b in dia if b.situacao in NAO_ACONTECEU and _mesmo_medico(a.medico, b.medico)), None)
    return replace(a, situacao=falta.situacao) if falta else a


def julgar(guia: Guia, s: Situacao, codigos: frozenset[str], hoje: date, usadas: dict[str, Atendimento]) -> Decisao | None:
    """O que fazer por causa desta guia. None: ela não tem nada a ver com este atendimento.

    No GDF, "executada" não quer dizer usada: em 30/12/2026, as 21 guias de consultas que ainda iam acontecer já apareciam assim. Quem diz se
    a guia foi usada é o atendimento feito no iGUT. Sem como saber de qual atendimento ela é, vai guia nova (Lucas, 30/12/2026).
    """
    igual = guia.consulta if s.este.consulta else guia.codigos == codigos
    # DIU: a guia leva também o dispositivo (Mirena, 0000064078), que não é código da tabela TUSS, de 8 números.
    tuss = {c for c in guia.codigos if len(c) == 8}
    igual = igual or bool(s.mesmo_procedimento and tuss and tuss <= s.mesmo_procedimento)
    parecida = guia.consulta if s.este.consulta else bool(guia.codigos & codigos)
    so_triagem = not s.este.consulta and codigos <= _TRIAGEM_E_COLETA
    if so_triagem and guia.codigos - _TRIAGEM_E_COLETA and s.este.id not in {a.id for a in s.donos(guia.numero)}:
        return None  # caso real (06/01/2027): a guia de nutrição leva a oximetria junto, e não é a da triagem
    if not parecida:
        return None
    donos = s.donos(guia.numero)
    minha = any(d.id == s.este.id for d in donos)
    alheios = [d for d in donos if d.id != s.este.id]
    vencida = guia.validade is not None and guia.validade < s.este.dia
    era_de = None  # o atendimento desta guia, que não aconteceu

    if guia.situacao == CANCELADA:
        return Decisao(NOVA, f"A guia {guia} foi cancelada.", guia)
    if not minha and alheios:
        usada = [d for d in alheios if d.situacao == REALIZADO and d.dia >= guia.pedida_em]
        if usada:
            return Decisao(NOVA, f"A guia {guia} já foi usada no atendimento de {usada[0]}.", guia)
        futura = [d for d in alheios if d.situacao == FUTURO]
        if futura:
            return Decisao(NOVA, f"A guia {guia} é do atendimento de {futura[0]}.", guia)
        d = alheios[0]
        if vencida:
            return Decisao(NOVA, f"A guia {guia} era do atendimento de {d} e já venceu.", guia)
        if guia.situacao in (AUTORIZADA, EXECUTADA) and guia.consulta and not _mesmo_medico(d.medico or guia.medico, s.este.medico):
            return Decisao(NOVA, f"A guia {guia} é da consulta de {d} com outro profissional ({d.medico or guia.medico}) e não serve para esta.", guia)
        # Uma guia só cobre uma consulta: a dúvida fica para a primeira. Caso real: a guia de uma consulta desmarcada parava as quatro
        # consultas seguintes da paciente (08, 15, 22 e 29/01).
        primeira = min((a for a in s.outros if guia.consulta and a.consulta and a.situacao == FUTURO and guia.pedida_em <= a.dia < s.este.dia
                        and a.id not in s.com_numero and _mesmo_medico(a.medico, s.este.medico)), key=lambda a: a.dia, default=None)
        if primeira and guia.situacao in (AUTORIZADA, EXECUTADA) and all(x.situacao in NAO_ACONTECEU for x in alheios):
            return Decisao(NOVA, f"A guia {guia} era do atendimento de {d}, que não aconteceu ({d.situacao}). Ela fica para a consulta de {primeira}, que vem antes desta.", guia)
        # Casos reais: 95000120, da consulta de 04/01 desmarcada no Saúde Caixa, e 13000562, "executada" no GDF, da falta em 23/12.
        if guia.situacao in (AUTORIZADA, EXECUTADA) and igual and all(x.situacao in NAO_ACONTECEU for x in alheios):
            era_de = d
        elif guia.situacao in (AUTORIZADA, EXECUTADA) and any(x.situacao == ABERTO for x in alheios):
            return Decisao(NOVA, f"A guia {guia} é do atendimento de {d}, que não foi finalizado no iGUT, e não deste.", guia)
        elif guia.situacao != NEGADA:
            porque = f"que não aconteceu ({d.situacao})" if d.situacao in NAO_ACONTECEU else "que não foi finalizado no iGUT"
            return Decisao(PESSOA, f"A guia {guia} está no atendimento de {d}, {porque}. Se ela serve para este, lance o número em Códigos e Guia; "
                                   "se não serve, a equipe cancela no portal, e o sistema pede outra.", guia)
    if guia.situacao == NEGADA:
        porque = f' Motivo no portal: "{guia.motivo}"' if guia.motivo else " Veja o motivo no portal antes de pedir outra."
        return Decisao(PESSOA, f"O convênio negou a guia {guia}.{porque}", guia)
    if guia.situacao == ANALISE:
        return Decisao(ESPERAR, f"A guia {guia} já foi pedida. O sistema acompanha e não pede outra.", guia)
    if guia.situacao == DOCUMENTOS:
        return Decisao(PESSOA, f"O convênio pediu documentos para a guia {guia}, com prazo. A equipe envia no portal; o sistema não pede outra.", guia)
    if guia.situacao == COMECADA:
        return Decisao(PESSOA, f"A guia {guia} foi começada no portal e não foi enviada. Termine ou apague essa guia antes de pedir outra.", guia)
    if guia.situacao == PARCIAL:
        return Decisao(PESSOA, f"O convênio autorizou só uma parte da guia {guia}. Confira o que faltou.", guia)

    if minha:
        if not vencida:
            return Decisao(USAR, f"A guia {guia} já é deste atendimento.", guia)
        if guia.situacao == EXECUTADA:
            return Decisao(PESSOA, f"A guia {guia} já está neste atendimento e foi executada no portal, mas a data dela passou. Confira se ela ainda serve ou se é preciso outra.", guia)
        return Decisao(NOVA, f"A guia {guia} deste atendimento venceu sem ser usada.", guia)

    # Daqui em diante, a guia não está ligada a atendimento nenhum no iGUT.
    usada = usadas.get(guia.numero)
    if era_de is None and guia.consulta and not _mesmo_medico(guia.medico, s.este.medico):
        dele = [a for a in s.outros if a.consulta and a.situacao not in NAO_ACONTECEU and a.dia >= guia.pedida_em and guia.medico and _mesmo_medico(guia.medico, a.medico)]
        if dele or vencida:
            return None  # é da consulta com o outro médico
        return Decisao(PESSOA, f"A guia de consulta {guia} foi pedida por {guia.medico}, e não achei a consulta dela no iGUT. Confira de qual atendimento é.", guia)
    if vencida:
        veio = any(a.situacao == REALIZADO and a.consulta and a.dia >= guia.pedida_em and (not guia.consulta or _mesmo_medico(guia.medico, a.medico)) for a in s.outros)
        if guia.situacao == EXECUTADA and not usada and not veio and era_de is None:
            return Decisao(PESSOA, f"A guia {guia} foi executada no portal, mas não achei no iGUT o atendimento em que foi usada, e a data dela passou. Confira se é deste.", guia)
        return Decisao(NOVA, f"A guia {guia} venceu antes deste atendimento.", guia)
    if usada:
        return Decisao(NOVA, f"A guia {guia} foi usada no atendimento de {usada}.", guia)
    if era_de is None and (hoje - guia.pedida_em).days > GUIA_SOLTA_DIAS:
        return Decisao(NOVA, f"A guia {guia} foi pedida há mais de {GUIA_SOLTA_DIAS} dias e não está em nenhum atendimento no iGUT: não dá para saber de qual é.", guia)
    if not igual:
        return Decisao(PESSOA, f"A guia {guia} tem parte dos exames deste atendimento ({', '.join(sorted(guia.codigos))}) e não está ligada a nenhum. Confira se é dele.", guia)
    if era_de:
        return Decisao(USAR, f"A guia {guia} era do atendimento de {era_de}, que não aconteceu ({era_de.situacao}). É do mesmo procedimento, está livre e vale para o dia deste.", guia)
    return Decisao(USAR, f"A guia {guia} é do mesmo procedimento, está livre e vale para o dia do atendimento.", guia)


_ORDEM = {USAR: 0, ESPERAR: 1, PESSOA: 2, NOVA: 3}


def decidir(guias: list[Guia], s: Situacao, codigos: frozenset[str] | set[str], hoje: date) -> Decisao:
    """Uma decisão só para o atendimento: usar uma guia que já existe vale mais que esperar, que vale mais que chamar alguém."""
    wanted = frozenset(codigos)
    # Negada antiga, com outra guia pedida depois: já foi resolvida.
    novas = [g for g in guias if not (g.situacao == NEGADA and any(o.pedida_em >= g.pedida_em and o is not g and o.situacao not in (NEGADA, CANCELADA)
                                                                  and (o.consulta if s.este.consulta else o.codigos & wanted) for o in guias))]
    s = replace(s, outros=[_faltou_junto(a, s.outros) for a in s.outros],
                ligados={n: [_faltou_junto(a, s.outros) for a in donos] for n, donos in s.ligados.items()})
    # Só as guias do mesmo procedimento disputam os atendimentos já feitos.
    usadas = _ja_usadas([g for g in guias if (g.consulta if s.este.consulta else g.codigos & wanted)], s)
    achados = [d for d in (julgar(g, s, wanted, hoje, usadas) for g in novas) if d]
    if not achados:
        return Decisao(NOVA, "Não há guia deste procedimento para a paciente.")
    ligada = [d for d in achados if d.fazer in (USAR, ESPERAR) and any(o.id == s.este.id for o in s.donos(d.numero))]
    if ligada:
        return ligada[0]
    melhor = min(_ORDEM[d.fazer] for d in achados)
    iguais = [d for d in achados if _ORDEM[d.fazer] == melhor]
    escolhida = max(iguais, key=lambda d: d.guia.pedida_em if d.guia else date.min)
    if len(iguais) > 1 and escolhida.fazer == USAR:
        outras = ", ".join(str(d.guia) for d in iguais if d is not escolhida)
        return Decisao(USAR, f"{escolhida.motivo} ATENÇÃO: há outra guia livre do mesmo procedimento ({outras}); a equipe decide se cancela.", escolhida.guia)
    if escolhida.fazer in (NOVA, PESSOA):
        # Paciente com muitas guias antigas (caso real: sete): a explicação das duas mais novas e só o número das outras.
        novas_antes = sorted(iguais, key=lambda d: d.guia.pedida_em if d.guia else date.min, reverse=True)
        texto = " ".join(dict.fromkeys(d.motivo for d in novas_antes[:2]))
        resto = ", ".join(f"nº {d.numero} de {d.guia.pedida_em:%d/%m/%Y}" for d in novas_antes[2:] if d.guia)
        return Decisao(escolhida.fazer, texto + (f" Há outras mais antigas: {resto}." if resto else ""), escolhida.guia)
    return escolhida


# ---------------------------------------------------------------------- retorno

RETORNO, SEM_RETORNO = "RETORNO", "SEM RETORNO"


def gestante(este: Atendimento, outros: list[Atendimento]) -> bool:
    """A paciente está em pré-natal? O parto ("Acompanhamento Obstétrico" que já passou) encerra: depois dele, vale a regra comum."""
    parto = max((a.dia for a in outros if a.parto and a.situacao not in NAO_ACONTECEU and a.dia < este.dia), default=date.min)
    return este.gestacao or any(a.gestacao and a.dia > parto and abs((este.dia - a.dia).days) <= 280 for a in outros)


def retorno(este: Atendimento, outros: list[Atendimento], prazo: dict[str, int]) -> tuple[str, str]:
    """Consulta com o mesmo profissional, pouco depois de outra: dentro do prazo do convênio, não precisa de guia.

    `prazo`: {"retorno": 15} nos dois convênios (Lucas, 30/12/2026): até 15 dias é retorno; depois disso não é mais, e vai guia nova.
    Pré-natal não é retorno: são consultas seguidas, e a equipe pede guia em todas (out. a dez/2026: 22 de 26 no GDF e 28 de 28 no Saúde Caixa).
    """
    if not este.consulta or not prazo or gestante(este, outros):
        return SEM_RETORNO, ""
    antes = [a for a in outros if a.consulta and a.dia < este.dia and a.medico and este.medico and _mesmo_medico(a.medico, este.medico)]
    marcada = max((a for a in antes if a.situacao == FUTURO), key=lambda a: a.dia, default=None)
    antes = [a for a in antes if a.situacao == REALIZADO]
    ultima = max(antes, key=lambda a: a.dia, default=None)
    dias = (este.dia - ultima.dia).days if ultima else 0
    if ultima and dias <= prazo["retorno"]:
        return RETORNO, f"Retorno: a última consulta com este profissional foi em {ultima}, há {dias} dias. Dentro de {prazo['retorno']} dias não precisa de guia."
    if marcada and (este.dia - marcada.dia).days <= prazo["retorno"]:
        # Caso real (05/01 e 20/01/2027): a guia do dia 20 sairia antes de a consulta do dia 5 acontecer, e depois dela é retorno.
        return RETORNO, (f"Retorno: antes desta há outra consulta marcada com este profissional, em {marcada}, {(este.dia - marcada.dia).days} dias antes. "
                         "Se aquela for desmarcada ou a paciente faltar, carregue este dia de novo, e o sistema pede a guia.")
    return SEM_RETORNO, ""
