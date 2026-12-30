"""A janela do iGUT entre uma paciente e outra: voltar para a tela inicial e saber se ele caiu mesmo.

Caso real (29/12/2026): depois de lançar uma guia, uma janela do iGUT ficou aberta com o login de quem marcou o horário. O programa
olhou uma vez só, achou que o iGUT não era do médico e parou 45 atendimentos, com um aviso para cada um.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from playwright.async_api import Error as PlaywrightError

from core.connectors.igut_orders import IgutOrderAssistant, same_doctor

ESPERAS = (0, 5, 15)  # segundos antes de cada uma das 3 tentativas
OLHAR = 6.0  # quanto espera o nome do médico aparecer no topo da tela, em cada tentativa

_FECHA_AVISOS = """() => {
    const seen = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const xis = [...document.querySelectorAll('.modal.in .close, .modal.show .close, .modal.in [data-dismiss="modal"], '
        + '.modal.show [data-dismiss="modal"], .modal.show [data-bs-dismiss="modal"], .modal.show .btn-close, .jconfirm-closeIcon')].filter(seen);
    xis.forEach(x => x.click());
    return xis.length;
}"""

# Mensagens de quando a tela do iGUT não respondeu: não são problema da paciente, então o programa tenta de novo sozinho.
_FALHA = re.compile(
    r"O iGUT não mostrou|não está aberto com o login|O login do iGUT caiu|O login é '|O Chrome do iGUT|iGUT não abriu|iGUT demorou demais|"
    r"Target (page|closed)|browser has been closed|net::ERR|iGUT não respondeu", re.I)


class IgutForaDoAr(RuntimeError):
    """O iGUT caiu mesmo (3 tentativas). A fila espera: não é problema de nenhuma paciente."""


def falha_do_igut(mensagem: str) -> bool:
    return bool(_FALHA.search(mensagem or ""))


async def tela_inicial(page: Any, url: str) -> bool:
    """Volta para a tela inicial, recarregando, e fecha os avisos que ficaram abertos. Nunca levanta erro: é a arrumação."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        for _ in range(3):
            if not await page.evaluate(_FECHA_AVISOS):
                break
            await asyncio.sleep(0.4)
        return True
    except (PlaywrightError, asyncio.TimeoutError):
        return False


async def _por_que_nao(page: Any, medico: str) -> str:
    """Vazio se o iGUT está aberto com o login do médico; senão, o que se vê na tela."""
    try:
        if "login" in page.url:
            return f"O iGUT saiu do login. Entre no iGUT com o login de {medico}."
        names, assistant, end = "", IgutOrderAssistant(page), asyncio.get_running_loop().time() + OLHAR
        while asyncio.get_running_loop().time() < end:
            names = await assistant.logged_doctor()
            if same_doctor(names, medico):
                return ""
            await asyncio.sleep(0.3)
        if names:
            return f"O iGUT está aberto com o login {names}. Entre no iGUT com o login de {medico}."
        return f"O iGUT não está aberto com o login de {medico}. Entre no iGUT e deixe a tela inicial aberta."
    except PlaywrightError:
        return "O iGUT não respondeu. Confira a internet e se a janela do Chrome do iGUT está aberta."


async def garantir(page: Any, url: str, medico: str, *, esperas: tuple[float, ...] | None = None) -> None:
    """Só diz que o iGUT caiu depois de 3 tentativas: olhar, voltar para a tela inicial e recarregar de novo, com espera."""
    motivo = ""
    for vez, segundos in enumerate(esperas or ESPERAS):
        if segundos:
            await asyncio.sleep(segundos)
        if vez:
            await tela_inicial(page, url)
        motivo = await _por_que_nao(page, medico)
        if not motivo:
            return
    raise IgutForaDoAr(motivo)
