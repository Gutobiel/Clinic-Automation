"""Até quando o pedido médico serve para pedir a guia (documento único de 29/12/2026, erro 4)."""
from __future__ import annotations

from datetime import date, timedelta


def pedido_vale(emitido: date, pedindo_em: date, atendimento: date, dias: int) -> bool:
    """O pedido precisa valer no dia em que a guia é pedida e, por segurança, também no dia do atendimento.

    Quando o atendimento está tão longe que nem um pedido feito hoje chegaria até lá, basta valer hoje: fazer outro não adianta.
    """
    prazo = timedelta(days=dias)
    if emitido + prazo < pedindo_em:
        return False
    return emitido + prazo >= atendimento or pedindo_em + prazo < atendimento
