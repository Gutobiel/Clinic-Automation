"""Fisioterapia, fonoaudiologia e psicologia: quantas sessões vão na guia (documento único de 29/12/2026, 4.2).

GDF: a primeira vez é consulta da especialidade; depois, uma guia por mês, com uma sessão por semana até o fim do mês.
Saúde Caixa: não copia a regra do GDF. Segue a última guia autorizada, com os mesmos códigos e quantidades.
"""
from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

# "22 5.00.00.616 SESSAO INDIVIDUAL AMBULATORIAL DE FONOAUDIOLOGIA / TERAPIA 5 5": código, nome, pedidas e autorizadas.
_ITEM = re.compile(r"(?<![\d.])(\d\.?\d{2}\.?\d{2}\.?\d{3})\s+([A-Za-zÀ-ú(][^\d\n]{4,120}?)\s+(\d{1,2})\s+(\d{1,2})(?!\d)")


def sessoes_ate_o_fim_do_mes(primeira: date) -> int:
    """Uma por semana, a partir da primeira sessão da guia. Mês de 5 semanas, na 1ª: 5; de 4, na 2ª: 3; de 5, na 3ª: 3."""
    return (monthrange(primeira.year, primeira.month)[1] - primeira.day) // 7 + 1


def itens_da_guia(texto: str) -> dict[str, int]:
    """Os códigos e as quantidades autorizadas que estão no texto do PDF da guia. Item não autorizado (0) fica de fora."""
    found: dict[str, int] = {}
    for code, _name, _asked, given in _ITEM.findall(" ".join(texto.split())):
        if int(given):
            found[code.replace(".", "")] = int(given)
    return found


@dataclass(frozen=True)
class UltimaGuia:
    numero: str
    desde: date  # o dia da primeira sessão dela, ou o dia em que foi guardada
    codigos: tuple[tuple[str, int], ...]
    validade: date | None = None

    @property
    def sessoes(self) -> int:
        return max((n for _, n in self.codigos), default=0)

    def __str__(self) -> str:
        return f"{'nº ' + self.numero + ' ' if self.numero else ''}de {self.desde:%d/%m/%Y}"


def guia_de_cada_sessao(sessoes: Iterable[tuple[str, date]], ultima: UltimaGuia, hoje: date) -> dict[str, tuple[str, date, int]]:
    """Saúde Caixa: em que guia vai cada sessão, na ordem. ("ultima", dia da guia, qual sessão dela) ou ("nova", dia da primeira, qual).

    Só pede outra quando as sessões da última acabam (ou ela vence); a nova tem o mesmo número de sessões.
    """
    out: dict[str, tuple[str, date, int]] = {}
    kind, start, used = "ultima", ultima.desde, 0
    for ident, day in sorted(sessoes, key=lambda s: (s[1], s[0])):
        if day < ultima.desde:
            continue
        over = used >= ultima.sessoes or (kind == "ultima" and ultima.validade is not None and day > ultima.validade)
        if over:
            kind, start, used = "nova", day, 0
        used += 1
        out[ident] = (kind, start, used)
        if kind == "nova" and day < hoje:  # sessão que já passou sem guia: ninguém pede para trás; a guia nova começa na próxima
            used = ultima.sessoes
    return out
