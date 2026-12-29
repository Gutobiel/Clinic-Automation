"""A tabela de códigos de cada convênio no iGUT: Config > Tabelas > (convênio) > aba Códigos.

É a lista que a clínica mantém e a fonte certa dos códigos (vídeo do Lucas, 29/12/2026, em data/referencia). O iGUT a entrega
em páginas de até 100 linhas; as do GDF (174) e do Saúde Caixa (318) vêm em menos de 1 segundo. Só lê.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from core.domain.medical_order_catalog import normalize_text

VALE_POR = 3600.0  # segundos na memória: uma lista inteira do dia lê cada tabela uma vez só
PAGINA = 100  # o iGUT devolve só 25 linhas quando se pede mais que isto

_GET = """async path => {
    const answer = await fetch(path, {headers: {'X-Requested-With': 'XMLHttpRequest'}});
    return answer.ok && !answer.url.includes('/usuarios/login') ? await answer.text() : '';
}"""
_lidas: dict[str, tuple[float, dict[str, str]]] = {}
_vez: dict[Any, asyncio.Lock] = {}


class TableError(RuntimeError):
    """O iGUT não mostrou a tabela do convênio."""


def _clean(cell: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(cell))).strip()


async def _json(page: Any, path: str) -> dict[str, Any]:
    try:
        return json.loads(await page.evaluate(_GET, path))
    except ValueError as exc:
        raise TableError("O iGUT não mostrou as tabelas de códigos. Confira se ele está logado.") from exc


async def table(page: Any, name: str) -> dict[str, str]:
    """Código -> nome da tabela `name`, inteira. Se vier pela metade, dá erro: um código que falta mudaria a guia."""
    async with _vez.setdefault(asyncio.get_running_loop(), asyncio.Lock()):
        kept = _lidas.get(name)
        if kept and time.monotonic() - kept[0] < VALE_POR:
            return kept[1]
        ids = []
        for row in (await _json(page, "/crmtabelas/datatable2/"))["data"]:
            number = re.search(r"carregaTabelas\((\d+)\)", " ".join(map(str, row)))
            if number and normalize_text(_clean(row[0])) == normalize_text(name) and _clean(row[5]) == "ATIVO":
                ids.append(number.group(1))
        if len(ids) != 1:
            raise TableError(f"Em Config > Tabelas, no iGUT, há {len(ids)} tabelas ativas com o nome {name}. Era para ter uma.")
        rows: list[Any] = []
        total = 1
        while len(rows) < total:
            part = await _json(page, f"/crmtabelas/datatable3/{ids[0]}?iDisplayStart={len(rows)}&iDisplayLength={PAGINA}")
            total = int(part["recordsTotal"])
            if not part["data"]:
                raise TableError(f"A tabela {name} do iGUT veio pela metade ({len(rows)} de {total}).")
            rows += part["data"]
        codes: dict[str, str] = {}
        for row in rows:
            code = _clean(row[0])
            if re.fullmatch(r"\d{8}", code):
                codes[code] = codes.get(code) or _clean(row[1])
        _lidas[name] = (time.monotonic(), codes)
        return codes
