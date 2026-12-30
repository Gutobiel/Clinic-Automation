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
import re
import os
import secrets
import time
from collections import deque
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from core.config.settings import AppSettings
from core.connectors.igut_session import IgutForaDoAr
from core.database.painel_store import PainelStore
from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog, OrderPlan
from core.domain.medical_order_policy import normalize_text
from core.domain.order_approval import SEM_APROVACAO, VALE_DIAS, DailyApproval
from core.domain.simple_notice import aviso_simples

STATIC = Path(__file__).with_name("painel_static")
MAX_DIAS = 31  # quantos dias dá para escolher de uma vez no calendário
# Enquanto o painel não mediu o próprio tempo (manual: 2 a 4 minutos por paciente), em segundos.
TEMPO_INICIAL = {"pedido": 240.0, "guia": 120.0, "carregar": 150.0, "conferir": 90.0}
AGENDA_VALIDA_SEGUNDOS = 600  # o resumo da agenda é lido de novo no iGUT depois de 10 minutos (ou no botão Atualizar)
AVISOS_DA_AGENDA = {"RETORNO", "EM ANALISE", "CARTEIRINHA VENCIDA"}  # já pedidas ou com aviso da equipe: não contam como "falta pedir"

def _motivo(exc: BaseException) -> str:
    """O porquê de um erro, nunca em branco (o tempo esgotado do iGUT vem sem texto)."""
    texto = str(exc).strip()
    if texto:
        return texto
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "o iGUT demorou demais para responder. Tente de novo em alguns minutos."
    return f"erro sem mensagem ({type(exc).__name__}). Tente de novo; se repetir, avise."


def _sem_guia(motivo: str) -> str:
    """O rótulo de quem não pede guia: o que a automação ainda não faz é diferente do que não precisa de guia."""
    return SITUACOES["fora" if motivo.startswith("Fora da automação") else "sem_guia"][0]


def _nada_a_fazer() -> tuple[str, ...]:
    """Situações em que não falta pedir nada: a equipe já autorizou ou já pediu, vai na guia do mês, não pede guia ou está fora."""
    return tuple(SITUACOES[k][0] for k in ("ja_tem_guia", "em_analise", "no_pacote", "sem_guia", "fora"))


def grupo_do_problema(p: dict[str, Any], hoje: str) -> str:
    """Em que lista da aba Problemas ele aparece: 'passou', 'carteirinha' (uma pessoa pede a nova), 'cbo' (um aviso por
    profissional) ou 'resolver'."""
    texto = str(p.get("mensagem") or "")
    if p["dia"] < hoje:
        return "passou"
    if "Falta o CBO" in texto:
        return "cbo"
    if re.search(r"carteirinha", texto, re.I) and re.search(r"FALTA|sem número|vencid|vence|não (?:achei|encontr)|incompleta", texto, re.I) \
            and "Paciente não encontrada" not in texto:
        return "carteirinha"
    return "resolver"


# O que cada resultado vira na tela, e se é um problema que alguém precisa resolver.
SITUACOES: dict[str, tuple[str, bool]] = {
    "autorizada": ("Autorizada", False),
    "em_analise": ("Em análise", False),
    "negada": ("Negada", True),
    "ja_tem_guia": ("Autorizada (equipe)", False),
    "no_pacote": ("Na guia do mês", False),  # sessão de fisioterapia: vai na guia do mês, pedida com a primeira sessão
    "sem_guia": ("Não pede guia", False),  # retorno, só particular, o que a clínica não faz
    "fora": ("Fora da automação", False),  # laboratório, medicação, Dra. Thauana: a equipe cuida, não é problema
    "guia_velha": ("Guia vencida", True),
    "sem_portal": ("Convênio sem portal", False),
    "sem_login": ("Falta login do portal", True),
    "sem_pedido": ("Sem pedido no Drive", True),
    "sem_aprovacao": ("Falta aprovação do médico", False),
    "conferir": ("Para uma pessoa", True),
    "pessoa": ("Precisa de alguém", True),
}


class Automacao(Protocol):
    """O que o painel precisa da automação. A real usa o iGUT, o Drive e os portais; os testes usam uma de mentira."""

    async def lista(self, dia: str) -> list[OrderPlan]: ...

    async def igut(self) -> dict[str, Any]: ...

    async def igut_pronto(self) -> str: ...

    async def abrir_igut(self) -> None: ...

    async def processar(self, plans: list[OrderPlan], approval: DailyApproval | None, renew: set[str]) -> dict[str, dict[str, str]]: ...

    async def conferir(self, plans: list[OrderPlan]) -> dict[str, tuple[str, str]]: ...

    async def abrir_portais(self) -> None: ...

    async def fechar_portais(self) -> None: ...

    async def agenda(self, de: str, ate: str) -> list[dict[str, Any]]: ...


VIGIA_OLHA_A_CADA = 600.0  # segundos: de quanto em quanto tempo o painel vê se já é hora de olhar as guias em análise


class AutomacaoReal:
    """A automação de verdade: as funções do programa de linha de comando, no Chrome do iGUT (porta de depuração)."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self._leitor: Any = None  # os portais abertos só para ler, durante a conferência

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

        from core.connectors.igut_records import igut_tab

        programa = self._programa()
        if not programa.cdp_ready():
            return {"aberto": False, "logado": False, "mensagem": "O Chrome do iGUT está fechado."}
        async with async_playwright() as pw:
            browser = await self._browser(pw)
            page = igut_tab(browser.contexts[0].pages, self.settings.igut_web_url)
            if page is None:
                return {"aberto": True, "logado": False, "mensagem": "O Chrome está aberto, mas sem o iGUT."}
            try:
                ok = "login" not in page.url and await page.evaluate(
                    "async () => { const r = await fetch('/consultas/agendada/0'); return !r.url.includes('login'); }"
                )
            except Exception:
                ok = False
            return {"aberto": True, "logado": bool(ok), "mensagem": "iGUT pronto." if ok else "Entre no iGUT com o login do médico."}

    async def igut_pronto(self) -> str:
        """Vazio se o iGUT está aberto com o login do médico dos pedidos; senão, o que falta."""
        from playwright.async_api import async_playwright

        from core.connectors.igut_records import igut_tab
        from core.connectors.igut_session import garantir

        if not self._programa().cdp_ready():
            return "O Chrome do iGUT está fechado. Clique no selo iGUT, lá em cima, e entre com o login do médico."
        async with async_playwright() as pw:
            try:
                browser = await self._browser(pw)
                page = igut_tab(browser.contexts[0].pages, self.settings.igut_web_url)
                if page is None:
                    return "O Chrome está aberto, mas sem o iGUT. Clique no selo iGUT, lá em cima, e entre com o login do médico."
                await garantir(page, self.settings.igut_web_url, self._medico(), esperas=(0,))
            except IgutForaDoAr as exc:
                return str(exc)
            except Exception as exc:  # o Chrome fechou no meio da conferência
                return f"O iGUT não respondeu: {_motivo(exc)}"
        return ""

    def _medico(self) -> str:
        from core.config.settings import load_tenant_pack

        return str((load_tenant_pack(self.settings.tenant_slug).medical_orders or {}).get("medico") or "")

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

        from core.connectors.igut_session import falha_do_igut, garantir, tela_inicial

        programa = self._programa()
        os.environ.setdefault("IGUT_CDP_URL", f"http://127.0.0.1:{programa.DEBUG_PORT}")  # o registro da guia usa esta janela
        if not programa.cdp_ready():
            raise IgutForaDoAr("O Chrome do iGUT está fechado. Clique no selo iGUT, lá em cima, e entre com o login do médico.")
        async with async_playwright() as pw:
            browser = await self._browser(pw)
            page = await programa.igut_page(browser, self.settings, programa.refuse)
            await garantir(page, self.settings.igut_web_url, self._medico())  # antes de começar: aberto e com o login do médico
            try:
                results = await self._uma_paciente(browser, page, plans, approval, renew)
            finally:  # com ou sem erro: volta para a tela inicial e fecha os avisos, para a próxima paciente começar limpa
                await tela_inicial(page, self.settings.igut_web_url)
        for res in results.values():
            if res["situacao"] == "pessoa" and falha_do_igut(res["mensagem"]):
                res["situacao"] = "igut_fora"  # não é problema da paciente: a fila refaz sozinha
        return results

    async def _uma_paciente(self, browser: Any, page: Any, plans: list[OrderPlan], approval: DailyApproval | None, renew: set[str]) -> dict[str, dict[str, str]]:
        programa = self._programa()
        unidade = "Asa Norte"
        results: dict[str, dict[str, str]] = {}
        programa.drop_expired(self.settings, [p for p in plans if p.decisao == PREPARAR])  # pedido que venceu: vai um novo
        done = programa.load_done()
        orders = [p for p in plans if p.decisao == PREPARAR and "pdf" not in done.get(p.chave, {}) and p.chave not in renew]
        if orders:
            # Se o iGUT já tem a guia (a equipe autorizou), não há pedido a fazer: só conferir a guia.
            from core.connectors.igut_records import IgutRecords

            keep = []
            for plan in orders:
                try:
                    known = await IgutRecords(page).guide(str(plan.appointment["appointment_id"])) if not plan.guia else {}
                except Exception:
                    known = {}
                # já autorizado ou em análise na agenda (mesmo sem número no iGUT): não faz pedido novo
                if not (known or {}).get("numero") and not programa.guia_na_agenda(plan.appointment):
                    keep.append(plan)
            orders = keep + [p for p in plans if p.decisao == PREPARAR and p.chave in renew and "pdf" not in done.get(p.chave, {})]
        if orders:
            # Sem aprovação nenhuma também entra: o pedido que já está assinado no iGUT é usado; só o novo precisa dela.
            for plan, reason in await programa.run_list(browser, self.settings, unidade, orders, approval=approval or DailyApproval.nenhuma()):
                results[plan.chave] = {"situacao": "sem_aprovacao" if reason.startswith(SEM_APROVACAO) else "pessoa", "mensagem": reason, "guia": ""}
        guides = [p for p in plans if p.decisao in (PREPARAR, PULAR) and p.chave not in results]
        if guides:
            results |= await programa.authorize(browser, self.settings, unidade, guides, renew=renew)
        return results

    async def agenda(self, de: str, ate: str) -> list[dict[str, Any]]:
        """A agenda do período inteiro, de todos os profissionais, pela API do iGUT: rápido (uns 20 s para 14 dias),
        sem abrir atendimento nem o Chrome. Serve para contar; a lista do dia continua vindo de 'Carregar lista'."""
        from core.connectors.igut_api import IgutApiConnector

        api = IgutApiConnector(self.settings)
        if not api.is_configured():
            raise RuntimeError(f"Falta o acesso ao iGUT: copie o arquivo .env para a pasta tenants\\{self.settings.tenant_slug}.")
        ids = await api.list_professional_ids()
        juntos = asyncio.Semaphore(6)  # mais que isso pesaria no iGUT da clínica

        async def de_um(medico_id: str) -> list[dict[str, Any]]:
            async with juntos:
                return await api.list_scheduled_appointments(de, ate, medico_id=medico_id)

        todos = [a for parte in await asyncio.gather(*map(de_um, ids)) for a in parte]
        return list({a["appointment_id"]: a for a in todos}.values())

    async def conferir(self, plans: list[OrderPlan]) -> dict[str, tuple[str, str]]:
        from playwright.async_api import async_playwright

        out: dict[str, tuple[str, str]] = {}
        async with async_playwright() as pw:
            await self._programa().simulate(await self._browser(pw), self.settings, "Asa Norte", plans, out=out, leitor=self._leitor)
        return out

    async def abrir_portais(self) -> None:
        """Para a conferência: um leitor só para todos os dias escolhidos, que abre o portal quando precisar."""
        from core.connectors.portal_reader import LeitorDosPortais
        from core.orchestrator.runner import GuideOrchestrator

        self._leitor = LeitorDosPortais(GuideOrchestrator(self.settings))

    async def fechar_portais(self) -> None:
        leitor, self._leitor = self._leitor, None
        if leitor:
            await leitor.close()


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


DEMONSTRACAO = ("Este computador está em modo demonstração: carrega e confere as listas, mas não faz pedidos nem envia guias. "
                "Para trabalhar de verdade, feche o painel, rode CONFIGURAR_ACESSOS.bat e responda S na última pergunta.")


def procedimento(item: dict[str, Any]) -> str:
    """O que vai ser feito no atendimento, além do tipo da agenda ("Consulta 30 MIN", "Triagem"...): os exames de
    Códigos e Guia no iGUT, o pedido que o sistema montou (combo, sessão de fono...) ou os tipos extras da agenda."""
    plano = item.get("plano") or {}
    a = plano.get("appointment") or {}
    resumo = [p.split(" > ") for p in str(item.get("resumo") or "").split("; ") if p.strip()]
    grupos = list(dict.fromkeys(p[1] if len(p) > 1 else p[0] for p in resumo))
    if not grupos:  # o plano que foi para uma pessoa também diz o que seria feito
        relatorio = plano.get("relatorio") or {}
        grupos = ([str(relatorio.get("modelo") or "")] if relatorio.get("modelo") else
                  list(dict.fromkeys(str(e.get("subgrupo") or "") for e in plano.get("exames") or [] if isinstance(e, dict) and e.get("subgrupo"))))
    nomes = list(dict.fromkeys(str(n).removeprefix("US - ").split(" (")[0].strip() for n in (a.get("igut_nomes") or {}).values() if n))
    if nomes:
        combo = next((g for g in grupos if "COMBO" in g.upper()), "")
        return f"{combo}: {', '.join(nomes)}" if combo else ", ".join(nomes)
    if grupos:
        return ", ".join(grupos)
    extras = [str(t.get("nome") or t.get("name") or "") if isinstance(t, dict) else str(t) for t in a.get("tipos_secundarios") or []]
    return ", ".join(e for e in extras if e)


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
        self.ocupado_dia = ""  # o dia que está sendo carregado ou conferido
        self.ocupado_conta = (0, 0)  # (dias prontos, total de dias) da carga ou da conferência
        self.dias_execucao: list[str] = []  # os dias da execução atual, na ordem
        # Portais que o sistema já faz de verdade. Os outros convênios ficam com a equipe e fora da execução.
        self.portais = [p.strip() for p in (os.getenv("PAINEL_PORTAIS") or "gdf_saude,saude_caixa").split(",") if p.strip()]
        self._agenda: dict[tuple[str, str], dict[str, Any]] = {}  # resumo da agenda por período, com a hora da leitura
        self._agenda_vez = asyncio.Lock()  # uma leitura da agenda por vez
        self._inicio: date | None = None  # o dia em que a execução atual começou
        self._passados_em = ""  # em que dia os problemas de atendimentos passados foram guardados no Histórico
        self.aviso_igut = ""  # por que a fila está esperando o iGUT (um aviso só, para todas)
        self.espera_igut = 30.0  # de quanto em quanto tempo olha se ele voltou, em segundos
        self._so_analise = False  # a execução atual só vê as guias que estão em análise
        self._vigia: asyncio.Task | None = None  # vê sozinho as guias em análise, de tempos em tempos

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

    def _livre(self, o_que: str) -> None:
        if self.estado != "parada":
            raise HTTPException(409, f"A automação está rodando. Pare antes de {o_que}.")
        if self.ocupado:
            raise HTTPException(409, "Espere terminar: o painel ainda está " + ("carregando a lista." if self.ocupado == "carregando" else "conferindo."))

    async def carregar(self, dia: str) -> int:
        return (await self.carregar_varios([dia]))["atendimentos"]

    async def carregar_varios(self, dias: list[str]) -> dict[str, int]:
        """Lê a agenda de cada dia, um depois do outro. Cada dia continua com a sua lista, aprovação e execução."""
        self._livre("recarregar a lista")
        self.ocupado, self.ocupado_conta = "carregando", (0, len(dias))
        total = automatizados = 0
        try:
            for n, dia in enumerate(dias):
                self.ocupado_dia, self.ocupado_conta = dia, (n, len(dias))
                inicio = time.perf_counter()
                total += await self._carregar_um(dia)
                self.store.tempo("carregar", time.perf_counter() - inicio)
                automatizados += len(self.itens_ativos(dia))
        finally:
            self.ocupado, self.ocupado_dia, self.ocupado_conta = "", "", (0, 0)
        return {"atendimentos": total, "automatizados": automatizados}

    async def _carregar_um(self, dia: str) -> int:
        self.dia = dia
        try:
            self.registrar(f"Lendo a agenda de {date.fromisoformat(dia):%d/%m/%Y} no iGUT...")
            plans = await self.automacao.lista(dia)
            from core.config.settings import load_tenant_pack
            from core.orchestrator.router import PortalRouter

            pack = load_tenant_pack(self.settings.tenant_slug)
            router, catalogo = PortalRouter(pack), MedicalOrderCatalog(pack.medical_orders)
            itens = []
            for plan in plans:
                a = plan.appointment
                motivo = plan.motivo if plan.decisao != PREPARAR else ""
                if plan.decisao == CONFERIR and a.get("anotacao"):
                    motivo = f"{motivo} Anotação da agenda: \"{a['anotacao']}\"."
                # O "Autorizado" que a equipe marca na agenda do iGUT já aparece ao carregar; a conferência confirma a guia.
                estado = " ".join(normalize_text(a.get("status_avulso")).split())
                autorizado, em_analise = estado == "AUTORIZADO", estado == "EM ANALISE"
                if autorizado:
                    motivo = "No iGUT, este atendimento já está como Autorizado."
                if em_analise:
                    motivo = "No iGUT, este atendimento já está como Em Análise: a guia foi pedida. O sistema acompanha e não pede outra."
                if a.get("coberto_por"):
                    motivo = a["coberto_por"]
                sem_guia = "" if autorizado or em_analise or a.get("coberto_por") else catalogo.no_guide(a)
                motivo = sem_guia or motivo
                rota = router.resolve(a["insurance"]["name"], (a.get("professional") or {}).get("specialty") or "",
                                      a.get("appointment_type") or "", a.get("explicit_tuss_codes"))
                itens.append({
                    "portal": rota.portal_key if rota else "",
                    "chave": plan.chave, "atendimento": str(a.get("appointment_id") or ""), "horario": str(a.get("time") or ""),
                    "paciente": str(a["patient"]["name"]), "cpf": str(a["patient"].get("cpf") or ""),
                    "tipo": str(a.get("appointment_type") or ""), "convenio": str(a["insurance"]["name"]),
                    "profissional": str((a.get("professional") or {}).get("name") or ""), "decisao": plan.decisao,
                    "resumo": plan.resumo() if plan.decisao == PREPARAR else "",
                    "situacao": SITUACOES["no_pacote"][0] if a.get("coberto_por") else SITUACOES["ja_tem_guia"][0] if autorizado
                    else SITUACOES["em_analise"][0] if em_analise
                    else _sem_guia(sem_guia) if sem_guia
                    else "Para uma pessoa" if plan.decisao == CONFERIR else "Aguardando",
                    "mensagem": motivo,
                    "plano": asdict(plan),
                })
            self.store.salvar_lista(dia, itens)
            # Só em dia que ainda vem: no próprio dia, o atendimento já feito também sai da agenda. Agenda vazia não fecha nada.
            if itens and dia > date.today().isoformat() and (sairam := self.store.sairam_da_agenda(dia, {i["chave"] for i in itens})):
                self.registrar(f"{sairam} problema(s) fechado(s): o atendimento saiu da agenda (remarcado ou desmarcado).")
            self.registrar(f"Lista carregada: {len(itens)} atendimento(s) de convênio.")
            return len(itens)
        except HTTPException:
            raise
        except Exception as exc:
            motivo = _motivo(exc)
            self.registrar(f"Não consegui carregar a lista: {motivo}", "erro")
            raise HTTPException(502, f"Não consegui carregar a lista de {date.fromisoformat(dia):%d/%m}: {motivo}") from exc

    async def conferir_varios(self, dias: list[str]) -> int:
        """Só lê: diz o que a automação faria com cada atendimento, sem gravar nem enviar nada."""
        self._livre("conferir")
        from scripts.preparar_pedidos_medicos import plan_from_dict

        self.ocupado, self.ocupado_conta = "conferindo", (0, len(dias))
        conferidos = 0
        try:
            await self.automacao.abrir_portais()
            for n, dia in enumerate(dias):
                self.ocupado_dia, self.ocupado_conta, self.dia = dia, (n, len(dias)), dia
                abertos = {p["chave"] for p in self.store.problemas(dia, abertos=True)}
                # O que já terminou com problema também é conferido de novo: se a equipe resolveu, o problema fecha sozinho.
                itens = [i for i in self.itens_ativos(dia) if not i["removido"] and (i["etapa"] == "na_lista" or (i["etapa"] == "concluido" and i["chave"] in abertos))]
                if not itens:
                    continue
                inicio = time.perf_counter()
                try:
                    out = await self.automacao.conferir([plan_from_dict(i["plano"]) for i in itens])
                except Exception as exc:
                    raise HTTPException(502, f"Não consegui conferir {date.fromisoformat(dia):%d/%m}: {exc}") from exc
                self.store.tempo("conferir", time.perf_counter() - inicio)
                # O que a conferência achou já aparece na situação da linha (a guia da equipe aparece como autorizada).
                rotulos = {"O PROGRAMA FARIA": "Aguardando", "JÁ TEM GUIA": SITUACOES["ja_tem_guia"][0], "EM ANÁLISE": SITUACOES["em_analise"][0], "GUIA VENCIDA": "Guia vencida",
                           "SEM LOGIN DO PORTAL": "Falta login do portal", "PARA UMA PESSOA": "Para uma pessoa", "SEM AUTORIZAÇÃO": "Convênio sem portal",
                           "NA GUIA DO MÊS": SITUACOES["no_pacote"][0], "NÃO PEDE GUIA": SITUACOES["sem_guia"][0], "FORA DA AUTOMAÇÃO": SITUACOES["fora"][0]}
                etapa = {i["chave"]: i["etapa"] for i in itens}
                for chave, (grupo, texto) in out.items():
                    self._reconferido(dia, chave, etapa.get(chave, ""), grupo, aviso_simples(texto), rotulos.get(grupo, ""), chave in abertos)
                    # Só "faz o pedido" pede a aprovação do médico; guia que já existe, pedido que já existe e dúvidas não.
                    novo = grupo == "O PROGRAMA FARIA" and "faz o pedido" in texto
                    self.store.previsao(dia, chave, f"Conferido: {aviso_simples(texto)}", novo, rotulos.get(grupo, ""))
                self.registrar(f"Conferência sem gravar: {len(out)} atendimento(s) analisados.")
                conferidos += len(out)
        finally:
            await self.automacao.fechar_portais()
            self.ocupado, self.ocupado_dia, self.ocupado_conta = "", "", (0, 0)
        return conferidos

    def _reconferido(self, dia: str, chave: str, etapa: str, grupo: str, texto: str, rotulo: str, aberto: bool) -> None:
        """Conferir de novo cada problema antes de mostrar: resolvido, fecha; continua, fica com o motivo de agora."""
        if not aberto:
            return
        resolvido = grupo in ("JÁ TEM GUIA", "EM ANÁLISE", "NA GUIA DO MÊS", "NÃO PEDE GUIA", "FORA DA AUTOMAÇÃO")
        if resolvido:
            self.store.fechar_problema(dia, chave, f"Conferido de novo e resolvido: {texto}")
            if etapa == "concluido":  # tinha guia com problema (parcial, negada) e a equipe já resolveu
                self.store.atualizar_item(dia, chave, situacao=rotulo, mensagem=f"Conferido: {texto}")
        elif etapa == "na_lista" and grupo == "O PROGRAMA FARIA":
            self.store.fechar_problema(dia, chave, "Conferido de novo: o sistema já consegue fazer. Voltou para a lista.")
        elif etapa == "na_lista" and rotulo:
            self.store.problema(dia, chave, f"{rotulo}: {texto}")

    def _pedidos(self, dia: str) -> list[dict[str, Any]]:
        return [i for i in self.itens_ativos(dia) if i["decisao"] == PREPARAR and not i["removido"] and i["etapa"] == "na_lista"
                and not (i["plano"].get("appointment") or {}).get("pedido_do_medico")]  # DIU, pólipo: o médico já escreveu e assinou

    def _para_aprovar(self, dia: str) -> list[dict[str, Any]]:
        """Todos os pedidos que o sistema pode ter de fazer: os novos e os que devem usar um pedido já assinado.

        Caso real (29/12/2026): cinco pedidos de 04, 13 e 20/01 iam usar um pedido que já existia, por isso ficaram fora da
        aprovação; na hora o pedido antigo não serviu, era preciso um novo, e eles pararam por falta de aprovação.
        """
        return [i for i in self._pedidos(dia) if i["situacao"] in ("Aguardando", SITUACOES["sem_aprovacao"][0])]

    def _cobertura(self, dia: str) -> dict[str, Any]:
        """Quantos dos pedidos do dia estão aprovados agora, e quais faltam, com o motivo."""
        from scripts.preparar_pedidos_medicos import plan_from_dict

        aprovacao, itens = self.aprovacao(dia) or DailyApproval.nenhuma(), self._para_aprovar(dia)
        faltam = []
        for i in itens:
            motivo = aprovacao.why_not(plan_from_dict(i["plano"]), date.today()) if i["plano"].get("appointment") else ""
            if motivo:
                faltam.append({"dia": dia, "chave": i["chave"], "horario": i["horario"], "paciente": i["paciente"], "motivo": motivo.removeprefix(f"{SEM_APROVACAO}: ")})
        fora = [{"dia": dia, "chave": i["chave"], "horario": i["horario"], "paciente": i["paciente"], "motivo": i["mensagem"] or i["situacao"]}
                for i in self.itens_ativos(dia) if not i["removido"] and i["etapa"] == "na_lista" and i["situacao"] in ("Para uma pessoa", "Guia vencida", "Falta login do portal")]
        return {"aprovados": len(itens) - len(faltam), "total": len(itens), "faltam": faltam, "fora": fora}

    def aprovar(self, dia: str, por: str, chaves: list[str] | None) -> int:
        return self.aprovar_varios([dia], por, chaves)

    def aprovar_varios(self, dias: list[str], por: str, chaves: list[str] | None) -> int:
        """O médico aprova os pedidos novos dos dias escolhidos (todos, ou só os que ele escolher). Cada dia guarda a sua
        aprovação, com o conteúdo de cada pedido: se o pedido mudar depois, a aprovação não vale para ele."""
        sem_conferir = [d for d in dias if any(i["precisa_pedido"] == -1 for i in self._pedidos(d))]
        if sem_conferir:
            quais = ", ".join(f"{date.fromisoformat(d):%d/%m}" for d in sem_conferir)
            raise HTTPException(400, "Clique em 'Conferir sem gravar' antes: o médico aprova o que a conferência mostra"
                                + (f" (falta conferir {quais})." if len(dias) > 1 else "."))
        total = sum(self._aprovar_dia(dia, por, chaves) for dia in dias)
        if not total:
            raise HTTPException(400, "Não há pedido para aprovar: os atendimentos já têm guia ou vão para uma pessoa.")
        return total

    def _aprovar_dia(self, dia: str, por: str, chaves: list[str] | None) -> int:
        itens = self._para_aprovar(dia)
        if chaves is not None:
            itens = [i for i in itens if i["chave"] in set(chaves)]
        if not itens:
            return 0
        from scripts.preparar_pedidos_medicos import plan_from_dict

        plans = [plan_from_dict(i["plano"]) for i in itens]
        approval = DailyApproval.of(por, plans)
        self.store.aprovar(dia, approval.por, approval.em.isoformat(timespec="seconds"), approval.conteudos)
        for i in itens:  # o que tinha parado por falta de aprovação volta para a fila
            if i["situacao"] == SITUACOES["sem_aprovacao"][0]:
                self.store.atualizar_item(dia, i["chave"], situacao="Aguardando", mensagem="Aprovado. Entra na próxima execução.")
        # Direto no registro do dia: mexer em self.dia com a automação rodando faria a tela dizer que ela parou.
        self.store.log(dia, f"{approval.por} aprovou {len(itens)} pedido(s) médico(s).")
        return len(itens)

    def aprovacao_geral(self) -> DailyApproval | None:
        """A aprovação do médico para todos os pedidos que o sistema sabe fazer. None se não há, se ele encerrou ou se passou o prazo."""
        saved = self.store.aprovacao_geral()
        if not saved:
            return None
        geral = DailyApproval(saved["por"], datetime.fromisoformat(saved["em"]).replace(tzinfo=None), geral=True)
        return geral if date.today() <= geral.ate else None

    def aprovar_geral(self, por: str) -> str:
        """Só o médico chama (a rota confere). Devolve o último dia em que vale."""
        em = datetime.now()
        self.store.encerrar_geral(por)
        self.store.aprovar_geral(por, em.isoformat(timespec="seconds"))
        return DailyApproval(por, em, geral=True).ate.isoformat()

    def _geral_na_tela(self) -> dict[str, str] | None:
        geral = self.aprovacao_geral()
        return geral and {"por": geral.por, "em": geral.em.isoformat(timespec="seconds"), "ate": geral.ate.isoformat()}

    def aprovacao(self, dia: str) -> DailyApproval | None:
        """O que o médico aprovou para o dia e ainda vale (30 dias), contando, com a automação rodando, do dia em que ela começou:
        a execução que atravessa a meia-noite termina com a mesma aprovação. O que já venceu fica junto só se nada valer, para o
        aviso dizer de quando é."""
        if geral := self.aprovacao_geral():
            return geral
        saved = self.store.aprovacao(dia)
        if not saved:
            return None
        inicio = min(self._inicio or date.today(), date.today()) - timedelta(days=VALE_DIAS)
        horas = {k: datetime.fromisoformat(v).replace(tzinfo=None) for k, v in saved["horas"].items()}
        valendo = {k: c for k, c in saved["conteudos"].items() if horas[k].date() >= inicio}
        em = min((horas[k] for k in valendo), default=max(horas.values()))
        if valendo and em.date() + timedelta(days=VALE_DIAS) < date.today():  # venceu à meia-noite, com a execução no meio
            em = datetime.combine(date.today(), datetime.min.time()) - timedelta(days=VALE_DIAS)
        return DailyApproval(saved["por"], em, valendo or saved["conteudos"])

    # -------------------------------------------------------------- controle

    def _fila(self, dia: str) -> list[dict[str, Any]]:
        """O que falta fazer no dia. As guias em análise entram sempre: o sistema vê se o convênio já respondeu e não pede outra."""
        itens = [i for i in self.itens_ativos(dia) if not i["removido"]]
        analise = [i for i in itens if i["situacao"] == SITUACOES["em_analise"][0] and i["etapa"] != "processando"]
        if self._so_analise:
            return analise
        return [i for i in itens if i["etapa"] in ("na_lista", "interrompido") or i in analise]

    def acompanhar(self, por: str) -> int:
        """Vê no portal só as guias em análise, de todos os dias carregados. Autorizada, a agenda muda para Autorizado. Não pede nada."""
        dias = self.store.dias_com_situacao(SITUACOES["em_analise"][0], (date.today() - timedelta(days=60)).isoformat())
        if not dias:
            raise HTTPException(409, "Não há guia em análise nos dias carregados.")
        return self.iniciar(dias, por, so_analise=True)

    def _horas_da_vigia(self) -> float:
        from core.config.settings import load_tenant_pack

        try:
            regra = load_tenant_pack(self.settings.tenant_slug).medical_orders.get("acompanhar_em_analise") or {}
            return float(regra.get("a_cada_horas") or 0)
        except (OSError, ValueError, AttributeError):
            return 0.0

    def vigiar(self) -> None:
        """Começa a ver sozinho as guias em análise, se a clínica ligou isso nas regras (acompanhar_em_analise)."""
        if self._vigia and not self._vigia.done():
            return
        if horas := self._horas_da_vigia():
            self._vigia = asyncio.create_task(self._vigiar(horas * 3600))

    async def _vigiar(self, segundos: float) -> None:
        """A hora da última vez fica guardada: fechar e abrir o painel não atrasa nem repete. Sem o iGUT aberto e logado, espera por ele."""
        while True:
            await asyncio.sleep(min(segundos, VIGIA_OLHA_A_CADA))
            ultima = self.store.ultima_execucao_de("Sistema")
            if ultima and (datetime.now().astimezone() - datetime.fromisoformat(ultima)).total_seconds() < segundos:
                continue
            if self.estado != "parada" or self.ocupado or await self.automacao.igut_pronto():
                continue
            with contextlib.suppress(HTTPException):  # nada em análise, ou modo de demonstração
                self.acompanhar("Sistema")

    def iniciar(self, dias: str | list[str], por: str, *, so_analise: bool = False) -> int:
        dias = [dias] if isinstance(dias, str) else list(dias)
        if self.settings.automation_mode == "SHADOW":
            raise HTTPException(409, DEMONSTRACAO)
        if self.estado != "parada":
            raise HTTPException(409, "A automação já está rodando.")
        if self.ocupado:
            raise HTTPException(409, "Espere a lista terminar de carregar ou de ser conferida.")
        com_lista = [d for d in dias if self.store.itens(d)]
        if not com_lista:
            raise HTTPException(400, "Carregue a lista do dia antes de iniciar.")
        self._so_analise = so_analise
        for d in ([] if so_analise else com_lista):  # o que parou antes só porque o iGUT não estava aberto entra de novo, sem ninguém precisar pedir
            if voltou := self.store.devolver_falhas_do_igut(d):
                self.store.log(d, f"{voltou} atendimento(s) que tinham parado porque o iGUT não respondeu voltaram para a fila.")
        # Um dia depois do outro, só os que ainda têm o que fazer (cada dia fica com a sua execução no histórico).
        fila = [d for d in com_lista if self._fila(d)] or com_lista[:1]
        self.dias_execucao, self.dia, self.estado, self._inicio = fila, fila[0], "rodando", date.today()
        self.execucao = self.store.nova_execucao(fila[0], por)
        self._continuar.set()
        self.registrar(f"{'Conferindo as guias em análise, a pedido de' if so_analise else 'Execução iniciada por'} {por}." + (f" Dias: {', '.join(f'{date.fromisoformat(d):%d/%m}' for d in fila)}." if len(fila) > 1 else ""))
        self._tarefa = asyncio.create_task(self._rodar_dias(fila, por))
        return self.execucao

    def pausar(self) -> None:
        if self.estado != "rodando":
            raise HTTPException(409, "A automação não está rodando.")
        self.estado = "pausando"
        self._continuar.clear()
        self.registrar("Pausa pedida: termino a paciente atual e espero.")

    def retomar(self, dia: str | list[str], por: str) -> int:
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

    async def _esperar_igut(self, motivo: str) -> bool:
        """O iGUT caiu: a fila inteira para, com um aviso só, e continua sozinha quando ele voltar. Falso se mandarem parar."""
        if self.estado == "parando":
            return False
        self.atual, self.aviso_igut, self.estado = {}, motivo, "pausada"
        self.store.estado_execucao(self.execucao, "pausada")
        self._continuar.clear()
        self.registrar(f"A fila parou para esperar o iGUT. {motivo} Quando ele voltar, o sistema continua sozinho.", "erro")
        while self.estado == "pausada":
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._continuar.wait(), self.espera_igut)
            if self.estado != "pausada":  # alguém clicou em Retomar ou em Parar
                break
            self.aviso_igut = await self.automacao.igut_pronto()
            if not self.aviso_igut and self.estado == "pausada":
                self.estado = "rodando"
                self.store.estado_execucao(self.execucao, "rodando")
                self._continuar.set()
                self.registrar("O iGUT voltou. Continuo de onde parei.")
        self.aviso_igut = ""
        return self.estado == "rodando"

    async def _rodar_dias(self, dias: list[str], por: str) -> None:
        try:
            for n, dia in enumerate(dias):
                if n:
                    if self.estado == "parando":
                        break
                    self.dia, self.execucao = dia, self.store.nova_execucao(dia, por)
                    self.registrar(f"Execução iniciada por {por} (dia {n + 1} de {len(dias)}).")
                if await self._rodar(dia) != "concluida":
                    break
        finally:
            self.atual, self.dias_execucao, self._inicio, self.aviso_igut, self._so_analise = {}, [], None, "", False
            self.estado = "parada"
            self._continuar.set()

    async def _rodar(self, dia: str) -> str:
        final = "concluida"
        try:
            fila = self._fila(dia)
            # A mesma paciente (todas as guias dela) vai de uma vez, do começo ao fim.
            grupos: dict[str, list[dict[str, Any]]] = {}
            for item in fila:
                grupos.setdefault(item["cpf"] or item["chave"], []).append(item)
            self.registrar(f"{len(fila)} atendimento(s) de {len(grupos)} paciente(s) para fazer.")
            from scripts.preparar_pedidos_medicos import plan_from_dict

            espera = deque(grupos.values())
            refeitos: set[str] = set()  # o que já foi refeito uma vez por falha do iGUT
            while espera:
                itens = espera.popleft()
                if not await self._vez():
                    final = "parada"
                    break
                for item in itens:
                    if item["decisao"] == CONFERIR and item["situacao"] in _nada_a_fazer():  # a equipe já pediu ou já autorizou
                        self.store.atualizar_item(dia, item["chave"], etapa="concluido")
                    elif item["decisao"] == CONFERIR:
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
                inicio = time.perf_counter()
                caiu = ""
                try:
                    with contextlib.redirect_stdout(registro):
                        results = await self.automacao.processar(plans, self.aprovacao(dia), renew)
                    # Quanto esta paciente levou: é a base do tempo estimado (com pedido novo e só guia à parte).
                    self.store.tempo("pedido" if any(i["decisao"] == PREPARAR and i["precisa_pedido"] == 1 for i in fazer) else "guia",
                                     time.perf_counter() - inicio)
                except IgutForaDoAr as exc:  # nem começou: nada foi feito com esta paciente
                    caiu = str(exc)
                    results = {i["chave"]: {"situacao": "igut_fora", "mensagem": caiu} for i in fazer}
                except Exception as exc:  # um erro nesta paciente não para as outras; a guia que já foi pedida continua em análise
                    parou = f"O programa parou nesta paciente: {_motivo(exc)}"
                    results = {i["chave"]: {"situacao": "em_analise", "mensagem": f"Não consegui ver a resposta do convênio agora. {parou}", "guia": i["guia"]}
                               if i["situacao"] == SITUACOES["em_analise"][0] else {"situacao": "pessoa", "mensagem": parou} for i in fazer}
                finally:
                    registro.flush()
                    self.chave_atual = ""
                # O que falhou só porque o iGUT não respondeu volta para a frente da fila e é refeito sozinho.
                falhou = [i for i in fazer if (results.get(i["chave"]) or {}).get("situacao") == "igut_fora"]
                if falhou:
                    caiu = caiu or await self.automacao.igut_pronto()
                    de_novo = [i for i in falhou if caiu or i["chave"] not in refeitos]
                    for item in falhou:
                        if item in de_novo:
                            self.store.atualizar_item(dia, item["chave"], etapa="na_lista", situacao="Aguardando", mensagem="O iGUT não respondeu. O sistema refaz sozinho.")
                        else:  # o iGUT está bom e falhou de novo: aí é com uma pessoa
                            results[item["chave"]]["situacao"] = "pessoa"
                    if de_novo:
                        espera.appendleft(de_novo)
                        fazer = [i for i in fazer if i not in de_novo]
                        if not caiu:
                            refeitos |= {i["chave"] for i in de_novo}
                for item in fazer:
                    self._resultado(dia, item, results.get(item["chave"]) or {
                        "situacao": "pessoa", "mensagem": "O programa não disse o que aconteceu com este atendimento."})
                if caiu and not await self._esperar_igut(caiu):
                    final = "parada"
                    break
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
        return final

    def _resultado(self, dia: str, item: dict[str, Any], res: dict[str, str]) -> None:
        situacao = res.get("situacao") or "pessoa"
        rotulo, problema = SITUACOES.get(situacao, ("Precisa de alguém", True))
        mensagem = aviso_simples(res.get("mensagem") or "")
        if res.get("pendencias"):
            mensagem = f"{mensagem} Pendência: {aviso_simples(res['pendencias'])}"
            problema = True
        # Falta de aprovação não é problema para alguém investigar: nada foi enviado, o atendimento fica na lista e entra
        # na próxima execução, depois que o médico aprovar. A tela mostra "X de Y pedidos aprovados" e quais faltam.
        espera = situacao == "sem_aprovacao"
        self.store.atualizar_item(dia, item["chave"], etapa="na_lista" if espera else "concluido", situacao=rotulo, mensagem=mensagem, guia=res.get("guia") or "")
        # O resultado fica no passo a passo da paciente e no registro geral.
        self.store.log(dia, f"{item['horario']} {item['paciente']} | {item['tipo']}: {rotulo}" + (f" — {mensagem}" if mensagem else ""),
                       execucao=self.execucao, chave=item["chave"], nivel="erro" if problema else "info")
        if problema:
            self.store.problema(dia, item["chave"], f"{rotulo}: {mensagem}" if mensagem else rotulo)
        else:
            self.store.fechar_problema(dia, item["chave"], f"Resolvido na execução: {rotulo.lower()}.")

    # -------------------------------------------------------------- o que a tela mostra

    def itens_ativos(self, dia: str) -> list[dict[str, Any]]:
        """Só os convênios que o sistema já faz (PAINEL_PORTAIS)."""
        return [i for i in self.store.itens(dia) if i.get("portal") in self.portais]

    def indicadores(self, dia: str) -> dict[str, Any]:
        todos = self.store.itens(dia)
        itens = [i for i in todos if not i["removido"] and i.get("portal") in self.portais]
        conta = {rotulo: sum(i["situacao"] == rotulo for i in itens) for rotulo, _ in SITUACOES.values()}
        equipe = conta[SITUACOES["ja_tem_guia"][0]]
        com_equipe = [i for i in itens if i["etapa"] == "na_lista" and i["situacao"] in _nada_a_fazer()]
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

    def _problemas(self, dia: str) -> list[dict[str, Any]]:
        hoje = date.today().isoformat()
        if self._passados_em != hoje:  # uma vez por dia: o que já passou sai da lista e vai para o Histórico
            self._passados_em = hoje
            self.store.guardar_passados(hoje)
        return [{**p, "grupo": grupo_do_problema(p, hoje)} for p in self.store.problemas(dia)]

    def situacao(self, dia: str, *, desde: int = 0) -> dict[str, Any]:
        aprovacao = self.store.aprovacao(dia)
        return {
            "dia": dia,
            "estado": self.estado if (not self.dia or self.dia == dia) else "parada",
            "dia_em_execucao": self.dia if self.estado != "parada" else "",
            "ocupado": self.ocupado,
            "aviso_igut": self.aviso_igut,
            "atual": self.atual,
            "execucao": self.execucao,
            "aprovacao": aprovacao and {k: aprovacao[k] for k in ("por", "em", "chaves")},
            "cobertura": self._cobertura(dia),
            "indicadores": self.indicadores(dia),
            "itens": [{**{k: v for k, v in i.items() if k not in ("plano", "plano_json", "cpf")}, "automatizado": i.get("portal") in self.portais,
                       "procedimento": procedimento(i),
                       "telefone": str(((i["plano"].get("appointment") or {}).get("patient") or {}).get("phone") or ""),
                       "especialidade": str(((i["plano"].get("appointment") or {}).get("professional") or {}).get("specialty") or "")}
                      for i in self.store.itens(dia)],
            "portais_ativos": self.portais,
            "problemas": self._problemas(dia),
            "log": self.store.logs(dia, desde=desde),
        }

    def situacao_varios(self, dias: list[str], *, desde: int = 0) -> dict[str, Any]:
        """Os dias escolhidos no calendário, juntos: a lista, os números, os problemas e o registro de todos eles."""
        partes = [self.situacao(d, desde=desde) for d in dias]
        somas = ("total", "removidos", "outros_convenios", "autorizadas", "ja_tinham_guia", "em_analise", "negadas", "pendentes", "problemas", "feitos")
        ind = {k: sum(p["indicadores"][k] for p in partes) for k in somas}
        ind["progresso"] = round(100 * ind["feitos"] / ind["total"]) if ind["total"] else 0
        aprovadas = [p["aprovacao"] for p in partes if p["aprovacao"]]
        ultima = max(aprovadas, key=lambda a: a["em"]) if aprovadas else None
        rodando = self.estado != "parada" and self.dia in dias
        conta = self.ocupado_conta
        return {
            "dia": dias[0], "dias": dias,
            "estado": self.estado if rodando else "parada",
            "dia_em_execucao": self.dia if self.estado != "parada" else "",
            "dias_em_execucao": self.dias_execucao,
            "ocupado": self.ocupado, "ocupado_dia": self.ocupado_dia,
            "ocupado_conta": {"prontos": conta[0], "total": conta[1]},
            "atual": self.atual if rodando else {},
            "aviso_igut": self.aviso_igut if rodando else "",
            "execucao": self.execucao,
            "aprovacao": ultima and {"por": ultima["por"], "em": ultima["em"], "chaves": [c for a in aprovadas for c in a["chaves"]],
                                     "dias": len(aprovadas)},
            "aprovacao_geral": self._geral_na_tela(),
            "cobertura": {"aprovados": sum(p["cobertura"]["aprovados"] for p in partes), "total": sum(p["cobertura"]["total"] for p in partes),
                          "faltam": [f for p in partes for f in p["cobertura"]["faltam"]], "fora": [f for p in partes for f in p["cobertura"]["fora"]]},
            "indicadores": ind,
            "itens": [{**i, "dia": p["dia"]} for p in partes for i in p["itens"]],
            "portais_ativos": self.portais,
            "problemas": sorted((pr for p in partes for pr in p["problemas"]), key=lambda pr: (pr["resolvido_em"] != "", -pr["id"])),
            "log": sorted((linha for p in partes for linha in p["log"]), key=lambda linha: linha["id"])[-300:],
            "estimativa": self.estimativa(dias),
        }

    # -------------------------------------------------------------- resumo da agenda (sem carregar a lista)

    async def resumo_agenda(self, dias: int, *, forcar: bool = False) -> dict[str, Any]:
        """Quantos atendimentos que o sistema faz estão agendados de hoje em diante, quantos já estão como Autorizado na
        agenda do iGUT e quantos faltam. Lê a agenda de novo depois de 10 minutos, ou quando a pessoa pede."""
        de = date.today()
        periodo = (de.isoformat(), (de + timedelta(days=dias - 1)).isoformat())
        guardado = self._agenda.get(periodo)
        if guardado and not forcar and time.time() - guardado["lido"] < AGENDA_VALIDA_SEGUNDOS:
            return guardado["dados"]
        async with self._agenda_vez:
            guardado = self._agenda.get(periodo)  # outra pessoa pode ter acabado de ler
            if guardado and time.time() - guardado["lido"] < (5 if forcar else AGENDA_VALIDA_SEGUNDOS):
                return guardado["dados"]
            try:
                agenda = await self.automacao.agenda(*periodo)
            except Exception as exc:
                raise HTTPException(502, f"Não consegui ler a agenda no iGUT: {exc}") from exc
            dados = self._contar_agenda(agenda, *periodo)
            self._agenda[periodo] = {"lido": time.time(), "dados": dados}
            return dados

    def _contar_agenda(self, agenda: list[dict[str, Any]], de: str, ate: str) -> dict[str, Any]:
        from core.config.settings import load_tenant_pack
        from core.orchestrator.router import PortalRouter

        router = PortalRouter(load_tenant_pack(self.settings.tenant_slug))
        por_dia: dict[str, dict[str, int]] = {}
        fora = 0
        for a in agenda:
            dia = str(a.get("date") or "")[:10]
            convenio = str((a.get("insurance") or {}).get("name") or "")
            if not (de <= dia <= ate) or "PARTICULAR" in normalize_text(convenio):
                continue
            rota = router.resolve(convenio, str((a.get("professional") or {}).get("specialty") or ""),
                                  str(a.get("appointment_type") or ""), a.get("explicit_tuss_codes"))
            if not rota or rota.portal_key not in self.portais:  # convênio que o sistema ainda não faz
                fora += 1
                continue
            conta = por_dia.setdefault(dia, {"agendadas": 0, "autorizadas": 0, "faltam": 0, "avisos": 0})
            conta["agendadas"] += 1
            status = normalize_text(a.get("status_avulso"))
            if status == "AUTORIZADO":
                conta["autorizadas"] += 1
            elif status in AVISOS_DA_AGENDA:
                conta["avisos"] += 1
            else:
                conta["faltam"] += 1
        total = {k: sum(c[k] for c in por_dia.values()) for k in ("agendadas", "autorizadas", "faltam", "avisos")}
        return {"de": de, "ate": ate, "lido_em": datetime.now().astimezone().isoformat(timespec="seconds"),
                "total": total, "dias": [{"dia": d, **por_dia[d]} for d in sorted(por_dia)],
                "outros_convenios": fora, "portais": self.portais}

    def _media(self, tipo: str) -> tuple[float, int]:
        medido = self.store.tempo_medio(tipo)
        return medido if medido else (TEMPO_INICIAL[tipo], 0)

    def estimativa(self, dias: list[str]) -> dict[str, Any]:
        """Quanto falta, em segundos: cada paciente que ainda vai ser feita vezes o tempo que uma paciente leva aqui
        (a mediana das últimas; antes de medir, o do manual). Paciente com pedido novo demora mais que só guia."""
        com_pedido: set[tuple[str, str]] = set()
        so_guia: set[tuple[str, str]] = set()
        for dia in dias:
            for i in self.itens_ativos(dia):
                if i["removido"] or i["decisao"] == CONFERIR or i["etapa"] not in ("na_lista", "interrompido", "processando"):
                    continue
                if i["situacao"] in _nada_a_fazer():
                    continue
                quem = (dia, i["cpf"] or i["chave"])  # a mesma paciente faz todas as guias de uma vez
                (com_pedido if i["decisao"] == PREPARAR and i["precisa_pedido"] != 0 else so_guia).add(quem)
        so_guia -= com_pedido
        (pedido, n_pedido), (guia, n_guia) = self._media("pedido"), self._media("guia")
        carregar, n_carregar = self._media("carregar")
        conferir, _ = self._media("conferir")
        return {
            "pacientes": len(com_pedido) + len(so_guia), "com_pedido": len(com_pedido), "so_guia": len(so_guia),
            "segundos": round(len(com_pedido) * pedido + len(so_guia) * guia),
            "por_paciente": {"pedido": round(pedido), "guia": round(guia)},
            "medidas": n_pedido + n_guia,  # 0 = ainda é a estimativa do manual
            "carregar_dia": round(carregar + conferir), "medidas_carregar": n_carregar,
        }


# ---------------------------------------------------------------------- rotas


class Entrada(BaseModel):
    perfil: str
    senha: str
    nome: str = ""


class Dia(BaseModel):
    dia: str = ""
    dias: list[str] | None = None  # vários dias escolhidos no calendário


class Aprovacao(BaseModel):
    dia: str = ""
    dias: list[str] | None = None
    chaves: list[str] | None = None


class AprovacaoGeral(BaseModel):
    ligar: bool = True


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

    def dias_validos(dados: Dia | Aprovacao) -> list[str]:
        """Um dia (`dia`) ou vários (`dias`), sem repetir e em ordem."""
        dias = sorted({dia_valido(d) for d in (dados.dias or ([dados.dia] if dados.dia else []))})
        if not dias:
            raise HTTPException(400, "Escolha o dia no calendário.")
        if len(dias) > MAX_DIAS:
            raise HTTPException(400, f"Escolha até {MAX_DIAS} dias de uma vez.")
        return dias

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
        return {"perfil": quem["perfil"], "nome": quem["nome"], "modo": painel.settings.automation_mode}

    @rotas.get("/painel/api/situacao")
    async def situacao(dia: str = "", dias: str = "", desde: int = 0, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        escolhidos = dias_validos(Dia(dia=dia, dias=[d for d in dias.split(",") if d] or None))
        painel.vigiar()
        dados = painel.situacao_varios(escolhidos, desde=desde)
        guias: dict[str, int] = {}
        for d in escolhidos if guide_summary else []:
            for k, v in (guide_summary(d) or {}).items():
                guias[k] = guias.get(k, 0) + v
        dados["guias_no_sistema"] = guias
        return dados

    @rotas.get("/painel/api/agenda-resumo")
    async def agenda_resumo(dias: int = 14, forcar: bool = False, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        """Para o quadro da agenda: conta sem carregar a lista (só lê o iGUT)."""
        if dias not in (7, 14, 30):
            raise HTTPException(400, "Escolha 7, 14 ou 30 dias.")
        return await painel.resumo_agenda(dias, forcar=forcar)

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
        return {"execucoes": painel.store.execucoes(), **painel.store.passados(date.today().isoformat())}

    @rotas.get("/painel/api/registro")
    async def registro(dia: str, chave: str = "", quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"log": painel.store.logs(dia_valido(dia), chave=chave, limite=500)}

    @rotas.post("/painel/api/lista/carregar")
    async def carregar(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return await painel.carregar_varios(dias_validos(dados))

    @rotas.post("/painel/api/lista/remover")
    async def remover(dados: Item, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        if not painel.store.remover(dia_valido(dados.dia), dados.chave, quem["nome"]):
            raise HTTPException(409, "Este atendimento já foi feito ou não está na lista.")
        # Direto no registro do dia: mexer em painel.dia com a automação rodando faria a tela dizer que ela parou.
        painel.store.log(dia_valido(dados.dia), f"{quem['nome']} tirou um atendimento da lista.")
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
        dias = dias_validos(dados)
        aprovados = painel.aprovar_varios(dias, quem["nome"], dados.chaves)
        partes = [painel._cobertura(d) for d in dias]
        return {"aprovados": aprovados, "total": sum(p["total"] for p in partes), "faltam": [f for p in partes for f in p["faltam"]],
                "fora": [f for p in partes for f in p["fora"]]}

    @rotas.post("/painel/api/aprovacao-geral")
    async def aprovacao_geral(dados: AprovacaoGeral, quem: dict[str, Any] = Depends(medico)) -> dict[str, Any]:
        """O médico aprova de uma vez os pedidos dos próximos 30 dias, ou encerra essa aprovação. Só o perfil Médico."""
        if not dados.ligar:
            painel.store.encerrar_geral(quem["nome"])
            return {"ate": ""}
        return {"ate": painel.aprovar_geral(quem["nome"])}

    @rotas.post("/painel/api/lista/conferir")
    async def conferir(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        """Só lê: diz o que a automação faria com cada atendimento, sem gravar nem enviar nada."""
        return {"conferidos": await painel.conferir_varios(dias_validos(dados))}

    @rotas.post("/painel/api/execucao/iniciar")
    async def iniciar(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"execucao": painel.iniciar(dias_validos(dados), quem["nome"])}

    @rotas.post("/painel/api/execucao/acompanhar")
    async def acompanhar(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"execucao": painel.acompanhar(quem["nome"])}

    @rotas.post("/painel/api/execucao/pausar")
    async def pausar(quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        painel.pausar()
        return {"estado": painel.estado}

    @rotas.post("/painel/api/execucao/retomar")
    async def retomar(dados: Dia, quem: dict[str, Any] = Depends(usuario)) -> dict[str, Any]:
        return {"execucao": painel.retomar(dias_validos(dados), quem["nome"])}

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
