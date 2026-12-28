"""Painel operacional: a equipe carrega a lista do dia, o médico aprova e a automação roda, com pausa, retomada e parada.

Não há um segundo fluxo de automação aqui: o painel chama as mesmas funções do programa de linha de comando
(scripts/preparar_pedidos_medicos.py) e grava no mesmo banco da automação. Estratégia em massa: uma paciente por
vez, do começo ao fim (pedido, PDF no Drive, guia no convênio e no iGUT). Pausar e parar acontecem entre pacientes,
nunca no meio de um salvamento ou de um envio; retomar segue da próxima, sem refazer o que já foi feito.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import secrets
import time
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from core.config.settings import AppSettings
from core.database.painel_store import PainelStore
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, OrderPlan
from core.domain.medical_order_policy import normalize_text
from core.domain.order_approval import DailyApproval

STATIC = Path(__file__).with_name("painel_static")

# O que cada resultado vira na tela, e se é um problema que alguém precisa resolver.
SITUACOES: dict[str, tuple[str, bool]] = {
    "autorizada": ("Autorizada", False),
    "em_analise": ("Em análise", False),
    "negada": ("Negada", True),
    "ja_tem_guia": ("Autorizada (equipe)", False),
    "guia_velha": ("Guia vencida", True),
    "sem_portal": ("Convênio sem portal", False),
    "sem_login": ("Falta login do portal", True),
    "sem_pedido": ("Sem pedido no Drive", True),
    "sem_aprovacao": ("Falta aprovação do médico", True),
    "conferir": ("Para uma pessoa", True),
    "pessoa": ("Precisa de alguém", True),
}


class Automacao(Protocol):
    """O que o painel precisa da automação. A real usa o iGUT, o Drive e os portais; os testes usam uma de mentira."""

    async def lista(self, dia: str) -> list[OrderPlan]: ...

    async def igut(self) -> dict[str, Any]: ...

    async def abrir_igut(self) -> None: ...

    async def processar(self, plans: list[OrderPlan], approval: DailyApproval | None, renew: set[str]) -> dict[str, dict[str, str]]: ...

    async def conferir(self, plans: list[OrderPlan]) -> dict[str, tuple[str, str]]: ...


class AutomacaoReal:
    """A automação de verdade: as funções do programa de linha de comando, no Chrome do iGUT (porta de depuração)."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    @staticmethod
    def _programa() -> Any:
        from scripts import preparar_pedidos_medicos as programa

        return programa

    async def lista(self, dia: str) -> list[OrderPlan]:
        # Sem o iGUT logado, o programa não vê os códigos nem os tipos extras de cada agendamento e a lista sai errada.
        if not (await self.igut())["logado"]:
            raise RuntimeError("entre no iGUT com o login do médico (selo iGUT, lá em cima) e carregue de novo.")
        return await self._programa().plans_of_day(self.settings, dia)

    async def _browser(self, pw: Any) -> Any:
        programa = self._programa()
        if not programa.cdp_ready():
            raise RuntimeError("O Chrome do iGUT não está aberto. Clique em 'Abrir iGUT' e entre com o login do médico.")
        return await pw.chromium.connect_over_cdp(f"http://localhost:{programa.DEBUG_PORT}")

    async def igut(self) -> dict[str, Any]:
        from playwright.async_api import async_playwright

        programa = self._programa()
        if not programa.cdp_ready():
            return {"aberto": False, "logado": False, "mensagem": "O Chrome do iGUT está fechado."}
        async with async_playwright() as pw:
            browser = await self._browser(pw)
            page = next((p for p in browser.contexts[0].pages if "igut" in p.url), None)
            if page is None:
                return {"aberto": True, "logado": False, "mensagem": "O Chrome está aberto, mas sem o iGUT."}
            try:
                ok = "login" not in page.url and await page.evaluate(
                    "async () => { const r = await fetch('/consultas/agendada/0'); return !r.url.includes('login'); }"
                )
            except Exception:
                ok = False
            return {"aberto": True, "logado": bool(ok), "mensagem": "iGUT pronto." if ok else "Entre no iGUT com o login do médico."}

    async def abrir_igut(self) -> None:
        import subprocess

        programa = self._programa()
        if programa.cdp_ready():
            return
        profile = programa.ROOT / "data" / "igut_chrome_profile"
        profile.mkdir(parents=True, exist_ok=True)
        try:
            chrome = programa.find_browser()
        except SystemExit as exc:
            raise RuntimeError("O Google Chrome não está instalado neste computador.") from exc
        subprocess.Popen([
            chrome, f"--remote-debugging-port={programa.DEBUG_PORT}", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--start-maximized",
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
            self.settings.igut_web_url,
        ])
        for _ in range(60):
            if programa.cdp_ready():
                return
            await asyncio.sleep(0.5)
        raise RuntimeError("O Chrome não abriu.")

    async def processar(self, plans: list[OrderPlan], approval: DailyApproval | None, renew: set[str]) -> dict[str, dict[str, str]]:
        from playwright.async_api import async_playwright

        programa = self._programa()
        os.environ.setdefault("IGUT_CDP_URL", f"http://127.0.0.1:{programa.DEBUG_PORT}")  # o registro da guia usa esta janela
        unidade = "Asa Norte"
        results: dict[str, dict[str, str]] = {}
        async with async_playwright() as pw:
            browser = await self._browser(pw)
            done = programa.load_done()
            orders = [p for p in plans if p.decisao == PREPARAR and "pdf" not in done.get(p.chave, {}) and p.chave not in renew]
            if orders:
                # Se o iGUT já tem a guia (a equipe autorizou), não há pedido a fazer: só conferir a guia.
                from core.connectors.igut_records import IgutRecords

                page = await programa.igut_page(browser, self.settings, programa.refuse)
                keep = []
                for plan in orders:
                    try:
                        known = await IgutRecords(page).guide(str(plan.appointment["appointment_id"])) if not plan.guia else {}
                    except Exception:
                        known = {}
                    # já autorizado na agenda (mesmo sem número no iGUT): não faz pedido novo
                    if not (known or {}).get("numero") and not programa.autorizado_na_agenda(plan.appointment):
                        keep.append(plan)
                orders = keep + [p for p in plans if p.decisao == PREPARAR and p.chave in renew and "pdf" not in done.get(p.chave, {})]
            if orders and approval:
                for plan, reason in await programa.run_list(browser, self.settings, unidade, orders, approval=approval):
                    results[plan.chave] = {"situacao": "pessoa", "mensagem": reason, "guia": ""}
            elif orders:
                for plan in orders:
                    results[plan.chave] = {"situacao": "sem_aprovacao", "mensagem": "O médico ainda não aprovou este pedido.", "guia": ""}
            guides = [p for p in plans if p.decisao in (PREPARAR, PULAR) and p.chave not in results]
            if guides:
                results |= await programa.authorize(browser, self.settings, unidade, guides, renew=renew)
        return results

    async def conferir(self, plans: list[OrderPlan]) -> dict[str, tuple[str, str]]:
        from playwright.async_api import async_playwright

        out: dict[str, tuple[str, str]] = {}
        async with async_playwright() as pw:
            await self._programa().simulate(await self._browser(pw), self.settings, "Asa Norte", plans, out=out)
        return out


# ---------------------------------------------------------------------- quem está usando


class Sessao:
    """Entrada no painel: médico ou equipe, com as senhas do arquivo .env. O médico é o único que aprova a lista."""

    def __init__(self) -> None:
        self.segredo = (os.getenv("PAINEL_SEGREDO") or secrets.token_hex(32)).encode()

    @staticmethod
    def senhas() -> dict[str, str]:
        return {"medico": os.getenv("PAINEL_SENHA_MEDICO", ""), "equipe": os.getenv("PAINEL_SENHA_EQUIPE", "")}

    def criar(self, perfil: str, nome: str) -> str:
        corpo = base64.urlsafe_b64encode(json.dumps({"perfil": perfil, "nome": nome, "ate": time.time() + 12 * 3600}).encode()).decode()
        return f"{corpo}.{hmac.new(self.segredo, corpo.encode(), hashlib.sha256).hexdigest()}"

    def ler(self, valor: str | None) -> dict[str, Any] | None:
        if not valor or "." not in valor:
            return None
        corpo, assinatura = valor.rsplit(".", 1)
        if not hmac.compare_digest(assinatura, hmac.new(self.segredo, corpo.encode(), hashlib.sha256).hexdigest()):
            return None
        dados = json.loads(base64.urlsafe_b64decode(corpo))
        return dados if dados.get("ate", 0) > time.time() else None


# ---------------------------------------------------------------------- execução


class _Registro(io.TextIOBase):
    """O que o programa escreve no terminal vai, linha por linha, para o registro do painel."""

    def __init__(self, painel: "Painel") -> None:
        self.painel, self.resto = painel, ""

    def write(self, texto: str) -> int:
        self.resto += texto
        *linhas, self.resto = self.resto.split("\n")
        for linha in linhas:
            if linha.strip():
                self.painel.registrar(linha.rstrip())
        return len(texto)

    def flush(self) -> None:
        if self.resto.strip():
            self.painel.registrar(self.resto.rstrip())
        self.resto = ""


class Painel:
    def __init__(self, settings: AppSettings, automacao: Automacao | None = None, *, medico: str = "") -> None:
        self.settings = settings
        self.store = PainelStore(settings.db_path)
        self.store.interromper_abertas()
        self.automacao: Automacao = automacao or AutomacaoReal(settings)
        self.medico = medico or os.getenv("PAINEL_NOME_MEDICO", "") or self._medico_das_regras()
        self.estado = "parada"  # parada, rodando, pausando, pausada, parando
        self.dia = ""
        self.execucao = 0
        self.atual: dict[str, str] = {}
        self.chave_atual = ""
        self._continuar = asyncio.Event()
        self._continuar.set()
        self._tarefa: asyncio.Task | None = None
        self.ocupado = ""  # carregando a lista ou conferindo: um de cada vez
        # Portais que o sistema já faz de verdade. Os outros convênios ficam com a equipe e fora da execução.
        self.portais = [p.strip() for p in (os.getenv("PAINEL_PORTAIS") or "gdf_saude").split(",") if p.strip()]

    def _medico_das_regras(self) -> str:
        """O médico que assina os pedidos, das regras da clínica (medical_orders.json)."""
        regras = Path(__file__).resolve().parents[2] / "tenants" / self.settings.tenant_slug / "medical_orders.json"
        try:
            return str(json.loads(regras.read_text(encoding="utf-8")).get("medico") or "Médico")
        except (OSError, ValueError):
            return "Médico"

    def registrar(self, texto: str, nivel: str = "info") -> None:
        if self.dia:
            self.store.log(self.dia, texto, execucao=self.execucao, chave=self.chave_atual, nivel=nivel)

    # -------------------------------------------------------------- lista do dia

    async def carregar(self, dia: str) -> int:
        if self.estado not in ("parada",):
            raise HTTPException(409, "A automação está rodando. Pare antes de recarregar a lista.")
        self.ocupado, self.dia = "carregando", dia
        try:
            self.registrar(f"Lendo a agenda de {date.fromisoformat(dia):%d/%m/%Y} no iGUT...")
            plans = await self.automacao.lista(dia)
            from core.config.settings import load_tenant_pack
            from core.orchestrator.router import PortalRouter

            router = PortalRouter(load_tenant_pack(self.settings.tenant_slug))
            itens = []
            for plan in plans:
                a = plan.appointment
                motivo = plan.motivo if plan.decisao != PREPARAR else ""
                if plan.decisao == CONFERIR and a.get("anotacao"):
                    motivo = f"{motivo} Anotação da agenda: \"{a['anotacao']}\"."
                # O "Autorizado" que a equipe marca na agenda do iGUT já aparece ao carregar; a conferência confirma a guia.
                autorizado = normalize_text(a.get("status_avulso")) == "AUTORIZADO"
                if autorizado:
                    motivo = "No iGUT, este atendimento já está como Autorizado."
                rota = router.resolve(a["insurance"]["name"], (a.get("professional") or {}).get("specialty") or "",
                                      a.get("appointment_type") or "", a.get("explicit_tuss_codes"))
                itens.append({
                    "portal": rota.portal_key if rota else "",
                    "chave": plan.chave, "atendimento": str(a.get("appointment_id") or ""), "horario": str(a.get("time") or ""),
                    "paciente": str(a["patient"]["name"]), "cpf": str(a["patient"].get("cpf") or ""),
                    "tipo": str(a.get("appointment_type") or ""), "convenio": str(a["insurance"]["name"]),
                    "profissional": str((a.get("professional") or {}).get("name") or ""), "decisao": plan.decisao,
                    "resumo": plan.resumo() if plan.decisao == PREPARAR else "",
                    "situacao": SITUACOES["ja_tem_guia"][0] if autorizado else "Para uma pessoa" if plan.decisao == CONFERIR else "Aguardando",
                    "mensagem": motivo,
                    "plano": asdict(plan),
                })
            self.store.salvar_lista(dia, itens)
            self.registrar(f"Lista carregada: {len(itens)} atendimento(s) de convênio.")
            return len(itens)
        except HTTPException:
            raise
        except Exception as exc:
            self.registrar(f"Não consegui carregar a lista: {exc}", "erro")
            raise HTTPException(502, f"Não consegui carregar a lista: {exc}") from exc
        finally:
            self.ocupado = ""

    def aprovar(self, dia: str, por: str, chaves: list[str] | None) -> int:
        """O médico aprova os pedidos da lista (todos, ou só os que ele escolher). Guarda o conteúdo de cada um:
        se o pedido mudar depois, a aprovação não vale para ele."""
        pedidos = [i for i in self.itens_ativos(dia) if i["decisao"] == PREPARAR and not i["removido"] and i["etapa"] == "na_lista"]
        if any(i["precisa_pedido"] == -1 for i in pedidos):
            raise HTTPException(400, "Clique em 'Conferir sem gravar' antes: o médico aprova só os pedidos que vão ser feitos de verdade.")
        itens = [i for i in pedidos if i["precisa_pedido"] == 1]
        if chaves is not None:
            itens = [i for i in itens if i["chave"] in set(chaves)]
        if not itens:
            raise HTTPException(400, "Não há pedido novo para aprovar: os outros já têm guia ou pedido, ou vão para uma pessoa.")
        from scripts.preparar_pedidos_medicos import plan_from_dict

        plans = [plan_from_dict(i["plano"]) for i in itens]
        approval = DailyApproval.of(por, plans)
        self.store.aprovar(dia, approval.por, approval.em.isoformat(timespec="seconds"), sorted(approval.pedidos), [i["chave"] for i in itens])
        self.dia = dia
        self.registrar(f"{approval.por} aprovou {len(itens)} pedido(s) médico(s).")
        return len(itens)

    def aprovacao(self, dia: str) -> DailyApproval | None:
        saved = self.store.aprovacao(dia)
        if not saved:
            return None
        return DailyApproval(saved["por"], datetime.fromisoformat(saved["em"]).replace(tzinfo=None), frozenset(saved["pedidos"]))

    # -------------------------------------------------------------- controle

    def iniciar(self, dia: str, por: str) -> int:
        if self.estado != "parada":
            raise HTTPException(409, "A automação já está rodando.")
        if not self.store.itens(dia):
            raise HTTPException(400, "Carregue a lista do dia antes de iniciar.")
        self.dia, self.estado = dia, "rodando"
        self.execucao = self.store.nova_execucao(dia, por)
        self._continuar.set()
        self.registrar(f"Execução iniciada por {por}.")
        self._tarefa = asyncio.create_task(self._rodar(dia))
        return self.execucao

    def pausar(self) -> None:
        if self.estado != "rodando":
            raise HTTPException(409, "A automação não está rodando.")
        self.estado = "pausando"
        self._continuar.clear()
        self.registrar("Pausa pedida: termino a paciente atual e espero.")

    def retomar(self, dia: str, por: str) -> int:
        if self.estado in ("pausada", "pausando"):
            self.estado = "rodando"
            self.store.estado_execucao(self.execucao, "rodando")
            self._continuar.set()
            self.registrar(f"Retomado por {por}.")
            return self.execucao
        if self.estado == "parada":
            return self.iniciar(dia, por)  # continua dos que ainda não foram feitos
        raise HTTPException(409, "A automação já está rodando.")

    def parar(self, por: str) -> None:
        if self.estado == "parada":
            raise HTTPException(409, "A automação já está parada.")
        self.estado = "parando"
        self._continuar.set()
        self.registrar(f"Parada pedida por {por}: termino a paciente atual e paro. Nada fica pela metade.")

    async def _vez(self) -> bool:
        """Ponto seguro entre pacientes: respeita a pausa e a parada."""
        if self.estado == "pausando":
            self.estado = "pausada"
            self.store.estado_execucao(self.execucao, "pausada")
            self.registrar("Pausado. Clique em Retomar para continuar.")
        await self._continuar.wait()
        return self.estado == "rodando"

    async def _rodar(self, dia: str) -> None:
        final = "concluida"
        try:
            aprovacao = self.aprovacao(dia)
            fila = [i for i in self.itens_ativos(dia) if not i["removido"] and i["etapa"] in ("na_lista", "interrompido")]
            # A mesma paciente (todas as guias dela) vai de uma vez, do começo ao fim.
            grupos: dict[str, list[dict[str, Any]]] = {}
            for item in fila:
                grupos.setdefault(item["cpf"] or item["chave"], []).append(item)
            self.registrar(f"{len(fila)} atendimento(s) de {len(grupos)} paciente(s) para fazer.")
            from scripts.preparar_pedidos_medicos import plan_from_dict

            for itens in grupos.values():
                if not await self._vez():
                    final = "parada"
                    break
                for item in itens:
                    if item["decisao"] == CONFERIR:
                        self._resultado(dia, item, {"situacao": "conferir", "mensagem": item["mensagem"] or "A agenda não diz o que fazer."})
                fazer = [i for i in itens if i["decisao"] != CONFERIR]
                if not fazer:
                    continue
                self.atual = {"paciente": fazer[0]["paciente"], "horario": fazer[0]["horario"], "tipo": ", ".join(i["tipo"] for i in fazer)}
                for item in fazer:
                    self.store.atualizar_item(dia, item["chave"], etapa="processando", situacao="Em andamento", mensagem="")
                self.chave_atual = fazer[0]["chave"]
                plans = [plan_from_dict(i["plano"]) for i in fazer]
                renew = {i["chave"] for i in fazer if i["nova_guia"]}
                registro = _Registro(self)
                try:
                    with contextlib.redirect_stdout(registro):
                        results = await self.automacao.processar(plans, aprovacao, renew)
                except Exception as exc:  # um erro nesta paciente não para as outras
                    results = {i["chave"]: {"situacao": "pessoa", "mensagem": f"O programa parou nesta paciente: {exc}"} for i in fazer}
                finally:
                    registro.flush()
                    self.chave_atual = ""
                for item in fazer:
                    self._resultado(dia, item, results.get(item["chave"]) or {
                        "situacao": "pessoa", "mensagem": "O programa não disse o que aconteceu com este atendimento."})
        except Exception as exc:
            final = "erro"
            self.registrar(f"A execução parou com erro: {exc}", "erro")
        finally:
            self.atual = {}
            if final == "concluida" and self.estado == "parando":
                final = "parada"
            self.store.fechar_execucao(self.execucao, final, self.indicadores(dia))
            self.registrar({"concluida": "Execução concluída.", "parada": "Execução parada. Retome quando quiser: continua de onde parou.",
                            "erro": "Execução interrompida por erro."}[final], "erro" if final == "erro" else "info")
            self.estado = "parada"
            self._continuar.set()

    def _resultado(self, dia: str, item: dict[str, Any], res: dict[str, str]) -> None:
        situacao = res.get("situacao") or "pessoa"
        rotulo, problema = SITUACOES.get(situacao, ("Precisa de alguém", True))
        mensagem = res.get("mensagem") or ""
        if res.get("pendencias"):
            mensagem = f"{mensagem} Pendência: {res['pendencias']}"
            problema = True
        self.store.atualizar_item(dia, item["chave"], etapa="concluido", situacao=rotulo, mensagem=mensagem, guia=res.get("guia") or "")
        # O resultado fica no passo a passo da paciente e no registro geral.
        self.store.log(dia, f"{item['horario']} {item['paciente']} | {item['tipo']}: {rotulo}" + (f" — {mensagem}" if mensagem else ""),
                       execucao=self.execucao, chave=item["chave"], nivel="erro" if problema else "info")
        if problema:
            self.store.problema(dia, item["chave"], f"{rotulo}: {mensagem}" if mensagem else rotulo)

    # -------------------------------------------------------------- o que a tela mostra

    def itens_ativos(self, dia: str) -> list[dict[str, Any]]:
        """Só os convênios que o sistema já faz (PAINEL_PORTAIS)."""
        return [i for i in self.store.itens(dia) if i.get("portal") in self.portais]

    def indicadores(self, dia: str) -> dict[str, Any]:
        todos = self.store.itens(dia)
        itens = [i for i in todos if not i["removido"] and i.get("portal") in self.portais]
        conta = {rotulo: sum(i["situacao"] == rotulo for i in itens) for rotulo, _ in SITUACOES.values()}
        equipe = conta[SITUACOES["ja_tem_guia"][0]]
        com_equipe = [i for i in itens if i["etapa"] == "na_lista" and i["situacao"] == SITUACOES["ja_tem_guia"][0]]
        feitos = sum(i["etapa"] == "concluido" for i in itens) + len(com_equipe)  # já autorizado pela equipe: nada a fazer
        return {
            "total": len(itens),
            "removidos": sum(i["removido"] for i in todos),
            "outros_convenios": sum(i.get("portal") not in self.portais for i in todos),
            "autorizadas": conta["Autorizada"] + equipe,  # pelo sistema e pela equipe
            "ja_tinham_guia": equipe,
            "em_analise": conta["Em análise"],
            "negadas": conta["Negada"],
            "pendentes": sum(i["etapa"] in ("na_lista", "interrompido", "processando") for i in itens) - len(com_equipe),
            "problemas": len(self.store.problemas(dia, abertos=True)),
            "feitos": feitos,
            "progresso": round(100 * feitos / len(itens)) if itens else 0,
        }

    def situacao(self, dia: str, *, desde: int = 0) -> dict[str, Any]:
        aprovacao = self.store.aprovacao(dia)
        return {
            "dia": dia,
            "estado": self.estado if (not self.dia or self.dia == dia) else "parada",
            "dia_em_execucao": self.dia if self.estado != "parada" else "",
            "ocupado": self.ocupado,
            "atual": self.atual,
            "execucao": self.execucao,
            "aprovacao": aprovacao and {k: aprovacao[k] for k in ("por", "em", "chaves")},
            "indicadores": self.indicadores(dia),
            "itens": [{**{k: v for k, v in i.items() if k not in ("plano", "plano_json", "cpf")}, "automatizado": i.get("portal") in self.portais,
                       "especialidade": str(((i["plano"].get("appointment") or {}).get("professional") or {}).get("specialty") or "")}
                      for i in self.store.itens(dia)],
            "portais_ativos": self.portais,
            "problemas": self.store.problemas(dia),
            "log": self.store.logs(dia, desde=desde),
        }


# ---------------------------------------------------------------------- rotas


class Entrada(BaseModel):
    perfil: str
    senha: str
    nome: str = ""


class Dia(BaseModel):
    dia: str


class Aprovacao(BaseModel):
    dia: str
    chaves: list[str] | None = None


class Item(BaseModel):
    dia: str
    chave: str


class Resposta(BaseModel):
    pergunta: str
    texto: str


class Resolucao(BaseModel):
    nota: str = ""


def criar_rotas(painel: Painel, guide_summary: Any = None) -> APIRouter:
    """`guide_summary(dia)`: a contagem das guias no banco da automação (a mesma do /api/v1/summary)."""
    rotas = APIRouter()
    sessao = Sessao()

    def usuario(request: Request) -> dict[str, Any]:
        quem = sessao.ler(request.cookies.get("painel"))
        if not quem:
            raise HTTPException(401, "Entre no painel.")
        return quem

    def medico(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        if quem["perfil"] != "medico":
            raise HTTPException(403, "Só o médico aprova a lista.")
        return quem

    def dia_valido(texto: str) -> str:
        try:
            return date.fromisoformat(texto).isoformat()
        except ValueError as exc:
            raise HTTPException(400, "Data inválida.") from exc

    @rotas.get("/painel")
    async def pagina() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @rotas.get("/painel/{arquivo}")
    async def arquivo(arquivo: str) -> FileResponse:
        caminho = (STATIC / arquivo).resolve()
        if caminho.parent != STATIC.resolve() or not caminho.is_file():
            raise HTTPException(404)
        return FileResponse(caminho)

    @rotas.post("/painel/api/entrar")
    async def entrar(dados: Entrada, response: Response) -> dict[str, Any]:
        senhas = Sessao.senhas()
        if dados.perfil not in senhas:
            raise HTTPException(400, "Perfil inválido.")
        if not senhas[dados.perfil]:
            raise HTTPException(503, "As senhas do painel ainda não foram definidas no arquivo .env (veja o manual).")
        if not hmac.compare_digest(dados.senha, senhas[dados.perfil]):
            raise HTTPException(401, "Senha errada.")
        nome = painel.medico if dados.perfil == "medico" else (" ".join(dados.nome.split()) or "Equipe")
        response.set_cookie("painel", sessao.criar(dados.perfil, nome), httponly=True, samesite="strict", max_age=12 * 3600)
        return {"perfil": dados.perfil, "nome": nome}

    @rotas.post("/painel/api/sair")
    async def sair(response: Response) -> dict[str, Any]:
        response.delete_cookie("painel")
        return {"ok": True}

    @rotas.get("/painel/api/eu")
    async def eu(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"perfil": quem["perfil"], "nome": quem["nome"]}

    @rotas.get("/painel/api/situacao")
    async def situacao(dia: str, desde: int = 0, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        dia = dia_valido(dia)
        dados = painel.situacao(dia, desde=desde)
        dados["guias_no_sistema"] = guide_summary(dia) if guide_summary else {}
        return dados

    @rotas.get("/painel/api/dias")
    async def dias(de: str, ate: str, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        """Para o calendário: os dias que têm lista carregada."""
        return {"dias": painel.store.dias(dia_valido(de), dia_valido(ate))}

    def perguntas_da_clinica() -> dict[str, Any]:
        arquivo = Path(__file__).resolve().parents[2] / "tenants" / painel.settings.tenant_slug / "perguntas_equipe.json"
        return json.loads(arquivo.read_text(encoding="utf-8")) if arquivo.exists() else {"perguntas": []}

    @rotas.get("/painel/api/perguntas")
    async def perguntas(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        """O que o sistema ainda precisa saber da equipe, com as respostas já dadas (no banco, fora do GitHub)."""
        dados, respostas = perguntas_da_clinica(), painel.store.respostas()
        lista = [{**p, "respostas": respostas.get(p["id"], [])} for p in dados.get("perguntas", [])]
        outros = [{"id": "outro", "tema": "Outros assuntos", "pergunta": "Algo que o sistema precisa saber e não está nesta lista?",
                   "por_que": "Escreva aqui qualquer regra, exceção ou cuidado que a equipe conhece.", "respostas": respostas.get("outro", [])}]
        return {"perguntas": lista + outros, "abertas": sum(not p["respostas"] for p in lista)}

    @rotas.post("/painel/api/perguntas/responder")
    async def responder(dados: Resposta, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        texto = " ".join(dados.texto.split())
        if not texto:
            raise HTTPException(400, "Escreva a resposta.")
        if len(texto) > 4000:
            raise HTTPException(400, "Resposta muito longa: até 4000 letras.")
        ids = {p["id"] for p in perguntas_da_clinica().get("perguntas", [])} | {"outro"}
        if dados.pergunta not in ids:
            raise HTTPException(404, "Pergunta não encontrada.")
        numero = painel.store.responder(dados.pergunta, texto, quem["nome"], quem["perfil"])
        painel.store.log(date.today().isoformat(), f"Resposta da equipe ({quem['nome']}) à pergunta {dados.pergunta}.")
        return {"resposta": numero}

    @rotas.get("/painel/api/historico")
    async def historico(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"execucoes": painel.store.execucoes()}

    @rotas.get("/painel/api/registro")
    async def registro(dia: str, chave: str = "", quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"log": painel.store.logs(dia_valido(dia), chave=chave, limite=500)}

    @rotas.post("/painel/api/lista/carregar")
    async def carregar(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        dia = dia_valido(dados.dia)
        total = await painel.carregar(dia)
        return {"atendimentos": total, "automatizados": len(painel.itens_ativos(dia))}

    @rotas.post("/painel/api/lista/remover")
    async def remover(dados: Item, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        if not painel.store.remover(dia_valido(dados.dia), dados.chave, quem["nome"]):
            raise HTTPException(409, "Este atendimento já foi feito ou não está na lista.")
        painel.dia = dados.dia
        painel.registrar(f"{quem['nome']} tirou um atendimento da lista.")
        return {"ok": True}

    @rotas.post("/painel/api/lista/devolver")
    async def devolver(dados: Item, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        if not painel.store.remover(dia_valido(dados.dia), dados.chave, quem["nome"], removido=False):
            raise HTTPException(409, "Este atendimento já foi feito ou não está na lista.")
        return {"ok": True}

    @rotas.post("/painel/api/lista/nova-guia")
    async def nova_guia(dados: Item, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        item = painel.store.item(dia_valido(dados.dia), dados.chave)
        if not item or item["situacao"] != "Guia vencida":
            raise HTTPException(409, "Só para atendimento com guia vencida.")
        painel.store.pedir_nova_guia(dados.dia, dados.chave, True)
        if item["decisao"] == PREPARAR:  # guia nova de exame precisa de pedido novo, com a aprovação do médico
            painel.store.previsao(dados.dia, dados.chave, item["mensagem"], True)
        painel.store.atualizar_item(dados.dia, dados.chave, etapa="na_lista", situacao="Aguardando",
                                    mensagem=f"{quem['nome']} confirmou: pedir guia nova.")
        return {"ok": True}

    @rotas.post("/painel/api/lista/aprovar")
    async def aprovar(dados: Aprovacao, quem: dict[str, Any] = Depends(medico)) -> dict[str, Any]:
        return {"aprovados": painel.aprovar(dia_valido(dados.dia), quem["nome"], dados.chaves)}

    @rotas.post("/painel/api/lista/conferir")
    async def conferir(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        """Só lê: diz o que a automação faria com cada atendimento, sem gravar nem enviar nada."""
        dia = dia_valido(dados.dia)
        if painel.estado != "parada" or painel.ocupado:
            raise HTTPException(409, "Espere a automação terminar.")
        from scripts.preparar_pedidos_medicos import plan_from_dict

        itens = [i for i in painel.itens_ativos(dia) if not i["removido"] and i["etapa"] == "na_lista"]
        painel.ocupado, painel.dia = "conferindo", dia
        try:
            out = await painel.automacao.conferir([plan_from_dict(i["plano"]) for i in itens])
        except Exception as exc:
            raise HTTPException(502, f"Não consegui conferir: {exc}") from exc
        finally:
            painel.ocupado = ""
        # O que a conferência achou já aparece na situação da linha (a guia da equipe aparece como autorizada).
        rotulos = {"O PROGRAMA FARIA": "Aguardando", "JÁ TEM GUIA": SITUACOES["ja_tem_guia"][0], "GUIA VENCIDA": "Guia vencida",
                   "SEM LOGIN DO PORTAL": "Falta login do portal", "PARA UMA PESSOA": "Para uma pessoa", "SEM AUTORIZAÇÃO": "Convênio sem portal"}
        for chave, (grupo, texto) in out.items():
            # Só "faz o pedido" pede a aprovação do médico; guia que já existe, pedido que já existe e dúvidas não.
            novo = grupo == "O PROGRAMA FARIA" and "faz o pedido" in texto
            painel.store.previsao(dia, chave, f"Conferido: {texto}", novo, rotulos.get(grupo, ""))
        painel.registrar(f"Conferência sem gravar: {len(out)} atendimento(s) analisados.")
        return {"conferidos": len(out)}

    @rotas.post("/painel/api/execucao/iniciar")
    async def iniciar(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"execucao": painel.iniciar(dia_valido(dados.dia), quem["nome"])}

    @rotas.post("/painel/api/execucao/pausar")
    async def pausar(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        painel.pausar()
        return {"estado": painel.estado}

    @rotas.post("/painel/api/execucao/retomar")
    async def retomar(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"execucao": painel.retomar(dia_valido(dados.dia), quem["nome"])}

    @rotas.post("/painel/api/execucao/parar")
    async def parar(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        painel.parar(quem["nome"])
        return {"estado": painel.estado}

    @rotas.post("/painel/api/problemas/{problema}/resolver")
    async def resolver(problema: int, dados: Resolucao, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        if not painel.store.resolver(problema, quem["nome"], dados.nota.strip()):
            raise HTTPException(409, "Este problema já foi resolvido.")
        return {"ok": True}

    @rotas.get("/painel/api/igut")
    async def igut(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        try:
            return await painel.automacao.igut()
        except Exception as exc:
            return {"aberto": False, "logado": False, "mensagem": f"Não consegui ver o iGUT: {exc}"}

    @rotas.post("/painel/api/igut/abrir")
    async def abrir(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        try:
            await painel.automacao.abrir_igut()
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"ok": True}

    return rotas
