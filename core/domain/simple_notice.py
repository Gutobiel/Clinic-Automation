"""Os avisos que a equipe lê: português simples, sem nome de erro nem código interno (documento único de 29/12/2026, 3.8)."""
from __future__ import annotations

import re

_TROCAS: tuple[tuple[str, str], ...] = (
    (r"PRECISA DE ALGU[ÉE]M:\s*", ""),
    (r"Auditoria Anti-Glosa bloqueou a guia de [^\n]*?\([^)\n]*\):\s*", "Não pedi a guia. "),
    (r"-?\s*\[[A-Z][A-Z_]{4,}\]\s*", ""),
    (r"\b(?:BennerNeedsPerson|BennerWes|BennerLookup|MaidaGdf|MaidaLookup|MaidaNeedsPerson|Playwright|Runtime|Order\w+)(?:Error)?:\s*", ""),
    (r"\bTimeoutError:?\s*", "o site demorou demais para responder. "),
    (r"\b[A-Z]\w+(?:Error|Exception)\b:?\s*", ""),
    (r"(?:Page|Locator|Frame|BrowserContext)\.\w+: Timeout \d+ ?ms exceeded\.?", "o site demorou demais para responder."),
    (r"Timeout \d+ ?ms exceeded\.?", "o site demorou demais para responder."),
    (r"(?:Page|Locator|Frame|BrowserContext)\.\w+:\s*", ""),
    (r"net::ERR_\w+(?: at \S+)?", "a internet ou o site falhou"),
    (r"Nenhuma opção compatível selecionada no campo '([^']+)'(?: \([^)]*\))?", r"o portal não mostrou a opção certa no campo '\1'"),
    (r"\s*\((?:termos|pref)=[^)]*\)", ""),
    (r"\s*Call log:.*", ""),
)


def aviso_simples(texto: str) -> str:
    """A mesma mensagem, sem o que só interessa a programador. Texto que já é simples não muda."""
    out = str(texto or "")
    for padrao, troca in _TROCAS:
        out = re.sub(padrao, troca, out, flags=re.S if "Call log" in padrao else 0)
    out = re.sub(r"\s*\n\s*", " ", out)
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    if out[:12] != str(texto or "").strip()[:12]:  # tirou o começo: a frase que sobrou começa com maiúscula
        out = out[:1].upper() + out[1:]
    return out
