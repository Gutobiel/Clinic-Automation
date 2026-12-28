"""Aprende o código de cada exame com as guias que a equipe já autorizou. Só lê o iGUT; nada é gravado nele.

Para cada convênio e exame (como o sistema entende o agendamento), olha os atendimentos autorizados (com número de guia
no iGUT) dos últimos meses e anota os códigos que a equipe lançou em "Códigos". Só vira regra quando todas as vezes foi
o mesmo código, em pelo menos 2 atendimentos, e o código está na lista "Códigos para Atendimento" do convênio.

Uso (com o iGUT aberto e logado no Chrome do programa):
    .venv\\Scripts\\python.exe scripts\\aprender_codigos.py [--dias 120]
Resultado: data/codigos_aprendidos.json (fora do GitHub).
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.async_api import async_playwright  # noqa: E402

from core.config.settings import AppSettings, load_tenant_pack  # noqa: E402
from core.connectors.igut_api import IgutApiConnector  # noqa: E402
from core.connectors.igut_records import IgutRecords  # noqa: E402
from core.domain.medical_order_catalog import PREPARAR, MedicalOrderCatalog  # noqa: E402
from core.domain.medical_order_policy import normalize_text  # noqa: E402
from core.orchestrator.router import PortalRouter  # noqa: E402

TABELA = ROOT / "data" / "codigos_aprendidos.json"
MINIMO = 2


def chave(convenio: str, exame: str) -> str:
    return f"{normalize_text(convenio).strip()} | {exame}"


def carregar() -> dict[str, Any]:
    return json.loads(TABELA.read_text(encoding="utf-8")) if TABELA.exists() else {"exames": {}, "convenios": {}}


def codigo_aprendido(tabela: dict[str, Any], convenio: str, exame: str) -> tuple[list[str], str]:
    """Os códigos aprendidos para este exame neste convênio, e a explicação. Vazio quando não há regra segura."""
    item = tabela.get("exames", {}).get(chave(convenio, exame))
    if not item or not item.get("certo"):
        return [], ""
    lista = set(tabela.get("convenios", {}).get(normalize_text(convenio).strip(), []))
    codes = item["codigos"]
    if lista and not set(codes) <= lista:
        return [], ""
    return codes, f"Código aprendido das guias anteriores da equipe ({item['vezes']} de {item['vezes']}): {', '.join(codes)}."


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dias", type=int, default=120)
    args = parser.parse_args()
    settings = AppSettings.load()
    catalog = MedicalOrderCatalog.load(ROOT / "tenants" / settings.tenant_slug / "medical_orders.json")
    router = PortalRouter(load_tenant_pack(settings.tenant_slug))
    api = IgutApiConnector(settings)
    fim, inicio = date.today() - timedelta(days=1), date.today() - timedelta(days=args.dias)
    ids = [str(i) for i in await api.list_professional_ids()]
    print(f"Lendo {args.dias} dias de agenda de {len(ids)} profissionais...")
    vez = asyncio.Semaphore(6)

    async def agenda(medico: str) -> list[dict[str, Any]]:
        async with vez:
            try:
                return await api.list_scheduled_appointments(inicio.isoformat(), fim.isoformat(), medico_id=medico)
            except Exception:
                return []

    appts = [a for lista in await asyncio.gather(*map(agenda, ids)) for a in lista]
    appts = [a for a in appts if "PARTICULAR" not in normalize_text(a["insurance"]["name"])]
    planos = [p for p in catalog.plan_agenda(appts) if p.decisao == PREPARAR and not p.guia and not p.codigos]
    print(f"{len(appts)} atendimentos de convênio; {len(planos)} exames com pedido para olhar.")
    vistos: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    convenios: dict[str, set[str]] = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9223")
        page = next((p for p in browser.contexts[0].pages if "igut" in p.url and "login" not in p.url), None)
        if page is None:
            raise SystemExit("Abra o iGUT no Chrome do programa e entre com o login do médico.")
        records = IgutRecords(page)
        for n, plan in enumerate(planos, 1):
            a = plan.appointment
            try:
                if not (await records.guide(str(a["appointment_id"])))["numero"]:
                    continue  # ainda não autorizado: não ensina nada
                rows = await records.codes(str(a["appointment_id"]))
            except Exception:
                continue
            codes = sorted({c for c, nome in rows if c not in router.consult_codes | router.separate_codes and not nome.upper().startswith("CONSULTA")})
            if codes:
                vistos[chave(a["insurance"]["name"], plan.resumo())][tuple(codes)] += 1
            conv = normalize_text(a["insurance"]["name"]).strip()
            if conv not in convenios:
                html = await page.evaluate("async id => await (await fetch('/convenios/codigosatendimento/' + id + '/1/')).text()", str(a["appointment_id"]))
                convenios[conv] = set(await page.evaluate(
                    "h => [...new DOMParser().parseFromString(h, 'text/html').querySelectorAll('tr')].map(r => (r.querySelector('td') || {}).textContent || '')"
                    ".map(t => t.trim()).filter(t => /^\\d{8}$/.test(t))", html))
            if n % 50 == 0:
                print(f"  {n} de {len(planos)} olhados...")
    exames = {}
    for k, cont in vistos.items():
        (codes, vezes), total = cont.most_common(1)[0], sum(cont.values())
        exames[k] = {"codigos": list(codes), "vezes": vezes, "de": total, "certo": vezes == total and total >= MINIMO,
                     "outros": [list(c) for c in cont if c != codes]}
    TABELA.parent.mkdir(parents=True, exist_ok=True)
    TABELA.write_text(json.dumps({"feito_em": datetime.now().isoformat(timespec="seconds"), "dias": args.dias,
                                  "exames": exames, "convenios": {k: sorted(v) for k, v in convenios.items()}}, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    certos = [k for k, v in exames.items() if v["certo"]]
    print(f"\nPronto: {len(exames)} exames vistos; {len(certos)} com código certo (sempre o mesmo).")
    for k in sorted(certos):
        print(f"  {k}: {', '.join(exames[k]['codigos'])} ({exames[k]['vezes']}x)")
    for k in sorted(set(exames) - set(certos)):
        print(f"  SEM REGRA: {k}: {exames[k]['de']} caso(s), códigos diferentes ou poucos casos")


if __name__ == "__main__":
    asyncio.run(main())
