"""Painel operacional, com pacientes fictícias e uma automação de mentira no lugar do iGUT e dos portais."""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from test_medical_orders import EM_USO, appt

from core.api.app import create_app
from core.api.painel import Painel
from core.config.settings import AppSettings
from core.database.painel_store import PainelStore
from core.domain.models import GuideJob, GuideJobStatus
from core.orchestrator.runner import GuideOrchestrator

AMANHA = (date.today() + timedelta(days=1)).isoformat()
# Paciente fictícia -> o que o convênio responde.
PESSOAS = [
    ("ANA FICTICIA", "Triagem", "autorizada"), ("BIA FICTICIA", "Consulta - 20 min", "autorizada"),
    ("CARLA FICTICIA", "Triagem", "em_analise"), ("DORA FICTICIA", "US Transvaginal", "negada"),
    ("EVA FICTICIA", "Triagem", "erro"), ("FLORA FICTICIA", "Triagem", "pessoa"), ("GABI FICTICIA", "Exame qualquer", ""),
    ("HELO FICTICIA", "Consulta - 20 min", "autorizada"),  # Postal Saúde: convênio que o painel ainda não faz
]


def cpf(n: int) -> str:
    base = [int(c) for c in f"{987654000 + n:09d}"]
    for size in (9, 10):
        total = sum(d * w for d, w in zip(base, range(size + 1, 1, -1)))
        base.append(0 if total % 11 < 2 else 11 - total % 11)
    return "".join(map(str, base))


def agenda() -> list:
    plans = []
    for n, (nome, tipo, _) in enumerate(PESSOAS):
        slot = {**appt(tipo, conv="POSTAL SAUDE (ECT)" if nome == "HELO FICTICIA" else "INAS - GDF", aid=str(7000 + n)), "date": AMANHA, "time": f"08:{n:02d}"}
        slot["patient"] = {"id": str(n), "name": nome, "cpf": cpf(n), "phone": "61900000006" if nome == "GABI FICTICIA" else ""}
        plans += EM_USO.orders(slot)
    return plans


class AutomacaoFalsa:
    def __init__(self) -> None:
        self.feitos: list[str] = []  # chave de cada pedido processado, na ordem
        self.aprovacoes: list = []
        self.segurar = threading.Event()  # set = deixa passar
        self.segurar.set()
        self.entrou = threading.Event()

    async def abrir_portais(self) -> None:
        self.portais = "abertos"

    async def fechar_portais(self) -> None:
        self.portais = "fechados"

    async def lista(self, dia: str) -> list:
        return agenda()

    async def agenda(self, de: str, ate: str) -> list:
        """A agenda do período, como a API do iGUT devolve (para o quadro que conta sem carregar a lista)."""
        self.leituras_agenda = getattr(self, "leituras_agenda", 0) + 1
        hoje, amanha = date.today().isoformat(), AMANHA
        def ag(n: int, dia: str, conv: str, status: str = "") -> dict:
            return {**appt("Consulta - 20 min", conv=conv, aid=str(9000 + n)), "date": dia, "status_avulso": status}
        return [ag(1, hoje, "INAS - GDF", "Autorizado"), ag(2, hoje, "INAS - GDF"), ag(3, amanha, "INAS - GDF", "Retorno"),
                ag(4, amanha, "INAS - GDF"), ag(5, amanha, "INAS - GDF", "AUTORIZADO"), ag(6, amanha, "POSTAL SAUDE (ECT)"),
                ag(7, amanha, "PARTICULAR"), ag(8, (date.today() + timedelta(days=40)).isoformat(), "INAS - GDF")]

    async def igut(self) -> dict:
        return {"aberto": True, "logado": True, "mensagem": "iGUT pronto."}

    async def igut_pronto(self) -> str:
        return ""

    async def abrir_igut(self) -> None:
        return None

    async def conferir(self, plans: list) -> dict:
        def previsao(plan) -> tuple[str, str]:
            nome = plan.appointment["patient"]["name"]
            if nome == "BIA FICTICIA":
                return "JÁ TEM GUIA", "Guia 555 de 20/12/2026. Não pede outra."
            if plan.decisao == "CONFERIR":
                return "PARA UMA PESSOA", plan.motivo
            if plan.decisao == "PREPARAR":
                return "O PROGRAMA FARIA", f"faz o pedido ({plan.resumo()}); pede a guia"
            return "O PROGRAMA FARIA", "pede a guia da consulta, sem pedido médico"
        return {p.chave: previsao(p) for p in plans}

    async def processar(self, plans: list, approval, renew: set) -> dict:
        self.entrou.set()
        while not self.segurar.is_set():
            await asyncio.sleep(0.01)
        resultado = {}
        for plan in plans:
            self.feitos.append(plan.chave)
            self.aprovacoes.append(approval and approval.covers(plan, date.today()))
            efeito = next(e for nome, _, e in PESSOAS if nome == plan.appointment["patient"]["name"])
            print(f">>> GUIA: {plan.appointment['patient']['name']}")  # vai para o registro do painel
            if efeito == "erro":
                raise RuntimeError("o portal caiu no meio")
            mensagem = {"autorizada": "GUIA AUTORIZADA: nº 1", "em_analise": "EM ANÁLISE no convênio: nº 2", "negada": "NEGADA: sem cobertura",
                        "pessoa": "PRECISA DE ALGUÉM: nome diferente"}[efeito]
            resultado[plan.chave] = {"situacao": efeito, "mensagem": mensagem, "guia": "13300001" if efeito == "autorizada" else ""}
        return resultado


@pytest.fixture
def painel(tmp_path, monkeypatch):
    monkeypatch.setenv("PAINEL_SENHA_MEDICO", "senha-do-medico")
    monkeypatch.setenv("PAINEL_SENHA_EQUIPE", "senha-da-equipe")
    settings = AppSettings(db_path=str(tmp_path / "jobs.db"), downloads_dir=str(tmp_path / "baixados"))
    falsa = AutomacaoFalsa()
    orch = GuideOrchestrator(settings)
    app = create_app(settings, orch, Painel(settings, falsa, medico="DR. FICTICIO"))
    with TestClient(app) as cliente:
        yield cliente, falsa, orch


def entrar(cliente: TestClient, perfil: str = "equipe") -> None:
    senha = {"medico": "senha-do-medico", "equipe": "senha-da-equipe"}[perfil]
    assert cliente.post("/painel/api/entrar", json={"perfil": perfil, "senha": senha, "nome": "Ana da Recepção"}).status_code == 200


def situacao(cliente: TestClient) -> dict:
    return cliente.get(f"/painel/api/situacao?dia={AMANHA}").json()


def esperar(cliente: TestClient, quando, segundos: float = 10) -> dict:
    fim = time.time() + segundos
    while time.time() < fim:
        dados = situacao(cliente)
        if quando(dados):
            return dados
        time.sleep(0.05)
    raise AssertionError(f"Não chegou: {situacao(cliente)['estado']}")


def test_sem_entrar_nada_abre_e_so_o_medico_aprova(painel) -> None:
    cliente, _, _ = painel
    assert cliente.get(f"/painel/api/situacao?dia={AMANHA}").status_code == 401
    assert cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA}).status_code == 401
    assert cliente.post("/painel/api/entrar", json={"perfil": "equipe", "senha": "errada"}).status_code == 401
    entrar(cliente)
    assert cliente.get("/painel/api/eu").json() == {"perfil": "equipe", "nome": "Ana da Recepção", "modo": "ASSISTED"}
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    negado = cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    assert negado.status_code == 403 and "Só o médico" in negado.json()["detail"]
    entrar(cliente, "medico")
    assert cliente.get("/painel/api/eu").json()["nome"] == "DR. FICTICIO"
    antes = cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    assert antes.status_code == 400 and "Conferir sem gravar" in antes.json()["detail"]  # aprova só depois de conferir
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    assert cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA}).json()["aprovados"] == 5


def test_sem_senhas_no_env_o_painel_nao_abre(painel, monkeypatch) -> None:
    cliente, _, _ = painel
    monkeypatch.setenv("PAINEL_SENHA_EQUIPE", "")
    r = cliente.post("/painel/api/entrar", json={"perfil": "equipe", "senha": ""})
    assert r.status_code == 503 and ".env" in r.json()["detail"]


def test_lista_tirar_devolver_e_indicadores_reais(painel) -> None:
    cliente, falsa, _ = painel
    entrar(cliente)
    vazio = situacao(cliente)
    assert vazio["itens"] == [] and vazio["indicadores"]["total"] == 0 and vazio["indicadores"]["progresso"] == 0  # nada inventado
    assert cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA}).json() == {"atendimentos": 8, "automatizados": 7}
    dados = situacao(cliente)
    helo = next(i for i in dados["itens"] if i["paciente"] == "HELO FICTICIA")
    assert not helo["automatizado"] and dados["indicadores"]["outros_convenios"] == 1 and dados["portais_ativos"] == ["gdf_saude", "saude_caixa"]
    assert [i["paciente"] for i in dados["itens"]][:2] == ["ANA FICTICIA", "BIA FICTICIA"]
    assert all("cpf" not in i and "plano" not in i for i in dados["itens"])  # a tela não recebe o CPF
    gabi = next(i for i in dados["itens"] if i["paciente"] == "GABI FICTICIA")
    assert gabi["decisao"] == "CONFERIR" and gabi["situacao"] == "Para uma pessoa"
    ind = dados["indicadores"]
    assert (ind["total"], ind["pendentes"], ind["autorizadas"], ind["problemas"]) == (7, 7, 0, 0)
    bia = next(i["chave"] for i in dados["itens"] if i["paciente"] == "BIA FICTICIA")
    assert cliente.post("/painel/api/lista/remover", json={"dia": AMANHA, "chave": bia}).status_code == 200
    assert situacao(cliente)["indicadores"]["total"] == 6
    assert cliente.post("/painel/api/lista/devolver", json={"dia": AMANHA, "chave": bia}).status_code == 200
    assert cliente.post("/painel/api/lista/remover", json={"dia": AMANHA, "chave": bia}).status_code == 200
    # Recarregar a agenda não devolve quem a equipe tirou.
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    assert next(i for i in situacao(cliente)["itens"] if i["chave"] == bia)["removido"]
    assert cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA}).json() == {"conferidos": 6}  # a Helo (Postal Saúde) fica de fora
    dados = situacao(cliente)
    ana = next(i for i in dados["itens"] if i["paciente"] == "ANA FICTICIA")
    assert ana["mensagem"].startswith("Conferido: faz o pedido") and ana["precisa_pedido"] == 1 and ana["situacao"] == "Aguardando"
    assert next(i for i in dados["itens"] if i["paciente"] == "GABI FICTICIA")["precisa_pedido"] == 0
    assert falsa.feitos == []  # conferir só lê
    # A guia que a equipe já tem aparece como autorizada, e conta nas autorizadas.
    cliente.post("/painel/api/lista/devolver", json={"dia": AMANHA, "chave": bia})
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    dados = situacao(cliente)
    assert next(i for i in dados["itens"] if i["chave"] == bia)["situacao"] == "Autorizada (equipe)"
    assert (dados["indicadores"]["autorizadas"], dados["indicadores"]["ja_tinham_guia"]) == (1, 1)


def test_o_que_vai_para_uma_pessoa_traz_nome_dia_hora_e_telefone(painel) -> None:
    """Quem resolve precisa ligar para a paciente sem procurar no prontuário. O CPF continua fora da tela."""
    cliente, _, _ = painel
    entrar(cliente, "medico")
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    dados = esperar(cliente, lambda d: d["estado"] == "parada")
    gabi = next(p for p in dados["problemas"] if p["paciente"] == "GABI FICTICIA")
    assert (gabi["dia"], gabi["horario"], gabi["telefone"], gabi["tipo"]) == (AMANHA, "08:06", "61900000006", "Exame qualquer")
    assert next(i for i in dados["itens"] if i["paciente"] == "GABI FICTICIA")["telefone"] == "61900000006"
    dora = next(p for p in dados["problemas"] if p["paciente"] == "DORA FICTICIA")
    assert dora["telefone"] == ""  # sem telefone no cadastro: a tela diz isso
    assert not any("cpf" in p or "plano_json" in p for p in dados["problemas"] + dados["itens"])


def test_execucao_completa_com_resultados_problemas_e_historico(painel) -> None:
    cliente, falsa, orch = painel
    entrar(cliente, "medico")
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    assert cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA}).json()["aprovados"] == 5
    assert cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA}).status_code == 200
    dados = esperar(cliente, lambda d: d["estado"] == "parada")
    por_nome = {i["paciente"]: i for i in dados["itens"]}
    assert por_nome["ANA FICTICIA"]["situacao"] == "Autorizada" and por_nome["ANA FICTICIA"]["guia"] == "13300001"
    assert por_nome["CARLA FICTICIA"]["situacao"] == "Em análise"
    assert por_nome["DORA FICTICIA"]["situacao"] == "Negada"
    assert por_nome["EVA FICTICIA"]["situacao"] == "Precisa de alguém" and "o portal caiu no meio" in por_nome["EVA FICTICIA"]["mensagem"]
    assert por_nome["FLORA FICTICIA"]["situacao"] == "Precisa de alguém"  # o erro da Eva não parou a Flora
    assert por_nome["GABI FICTICIA"]["situacao"] == "Para uma pessoa"
    ind = dados["indicadores"]
    assert (ind["autorizadas"], ind["em_analise"], ind["negadas"], ind["pendentes"], ind["feitos"], ind["progresso"]) == (2, 1, 1, 0, 7, 100)
    assert ind["problemas"] == 4  # negada, erro, pessoa e "para uma pessoa"
    assert all(falsa.aprovacoes[n] for n, chave in enumerate(falsa.feitos) if chave.endswith(("7000", "7004", "7005")))  # aprovados pelo médico
    assert len(falsa.feitos) == len(set(falsa.feitos)) == 6  # cada pedido uma vez só; a Gabi não vai para a automação
    assert next(i for i in dados["itens"] if i["paciente"] == "HELO FICTICIA")["situacao"] == "Aguardando"  # outro convênio: nunca processado
    textos = [l["texto"] for l in dados["log"]]
    assert ">>> GUIA: ANA FICTICIA" in textos and "Execução concluída." in textos
    # Histórico e problema resolvido, com quem e quando.
    [execucao] = cliente.get("/painel/api/historico").json()["execucoes"]
    assert (execucao["estado"], execucao["iniciado_por"], execucao["resumo"]["autorizadas"]) == ("concluida", "DR. FICTICIO", 2)
    problema = next(p for p in dados["problemas"] if "NEGADA" in p["mensagem"])
    assert cliente.post(f"/painel/api/problemas/{problema['id']}/resolver", json={"nota": "liguei para o convênio"}).status_code == 200
    resolvido = next(p for p in situacao(cliente)["problemas"] if p["id"] == problema["id"])
    assert resolvido["resolvido_por"] == "DR. FICTICIO" and resolvido["nota"] == "liguei para o convênio" and resolvido["resolvido_em"]
    assert situacao(cliente)["indicadores"]["problemas"] == 3
    assert cliente.post(f"/painel/api/problemas/{problema['id']}/resolver", json={}).status_code == 409
    # Iniciar de novo não refaz nada: tudo já foi feito. Só a guia em análise é vista outra vez no portal, sem pedir outra.
    assert cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA}).status_code == 200
    esperar(cliente, lambda d: d["estado"] == "parada")
    assert falsa.feitos[6:] == [por_nome["CARLA FICTICIA"]["chave"]]


def test_pausar_retomar_e_parar_entre_pacientes_sem_duplicar(painel) -> None:
    cliente, falsa, _ = painel
    entrar(cliente, "medico")
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    falsa.segurar.clear()
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    assert falsa.entrou.wait(5)
    assert situacao(cliente)["atual"]["paciente"] == "ANA FICTICIA"
    assert cliente.post("/painel/api/execucao/pausar", json={}).json()["estado"] == "pausando"
    assert cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA}).status_code == 409  # não mexe na lista rodando
    falsa.segurar.set()  # a Ana termina: a pausa acontece depois dela, nunca no meio
    dados = esperar(cliente, lambda d: d["estado"] == "pausada")
    assert falsa.feitos == [next(i["chave"] for i in dados["itens"] if i["paciente"] == "ANA FICTICIA")]
    time.sleep(0.3)
    assert len(falsa.feitos) == 1  # pausada de verdade
    falsa.segurar.clear()  # a próxima paciente fica presa no meio
    falsa.entrou.clear()
    assert cliente.post("/painel/api/execucao/retomar", json={"dia": AMANHA}).json()["execucao"] == dados["execucao"]
    assert falsa.entrou.wait(5)
    assert cliente.post("/painel/api/execucao/parar", json={}).json()["estado"] == "parando"
    falsa.segurar.set()
    dados = esperar(cliente, lambda d: d["estado"] == "parada")
    feitos = len(falsa.feitos)
    assert feitos == 2  # terminou a que estava no meio e parou
    assert dados["indicadores"]["pendentes"] > 0  # parou antes do fim, sem nada pela metade
    assert not [i for i in dados["itens"] if i["etapa"] == "processando"]
    [ultima, *_] = cliente.get("/painel/api/historico").json()["execucoes"]
    assert ultima["estado"] == "parada"
    # Retomar depois de parar continua dos que faltam, sem repetir ninguém.
    cliente.post("/painel/api/execucao/retomar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "parada" and d["indicadores"]["pendentes"] == 0)
    assert len(falsa.feitos) == len(set(falsa.feitos)) == 6 and len(falsa.feitos) > feitos


def test_programa_fechado_no_meio_volta_como_interrompido(tmp_path, monkeypatch) -> None:
    settings = AppSettings(db_path=str(tmp_path / "jobs.db"))
    primeiro = Painel(settings, AutomacaoFalsa())
    primeiro.store.salvar_lista(AMANHA, [{
        "chave": "1", "atendimento": "1", "horario": "08:00", "paciente": "ANA FICTICIA", "cpf": "", "tipo": "Triagem", "convenio": "INAS - GDF",
        "profissional": "", "decisao": "PULAR", "resumo": "", "situacao": "Aguardando", "mensagem": "", "plano": {}, "portal": "gdf_saude",
    }])
    execucao = primeiro.store.nova_execucao(AMANHA, "Ana")
    primeiro.store.atualizar_item(AMANHA, "1", etapa="processando", situacao="Em andamento")
    segundo = Painel(settings, AutomacaoFalsa())  # o programa abriu de novo
    [item] = segundo.store.itens(AMANHA)
    assert (item["etapa"], item["situacao"]) == ("interrompido", "Interrompido")
    assert next(e for e in segundo.store.execucoes() if e["id"] == execucao)["estado"] == "interrompida"
    assert segundo.indicadores(AMANHA)["pendentes"] == 1  # entra de novo na próxima execução


def test_o_resumo_antigo_e_o_painel_veem_o_mesmo_banco(painel) -> None:
    cliente, _, orch = painel
    entrar(cliente)
    job = GuideJob(id="g1", tenant_slug="nova-gesta", igut_appointment_id="7000", patient_name="ANA FICTICIA", insurance_name="INAS - GDF",
                   appointment_date=AMANHA, status=GuideJobStatus.AUTHORIZED)
    orch.store.upsert_job(job)
    assert cliente.get(f"/api/v1/summary?appointment_date={AMANHA}").json()["counts"] == {"AUTHORIZED": 1}
    assert situacao(cliente)["guias_no_sistema"] == {"AUTHORIZED": 1}
    assert cliente.get("/health").json()["status"] == "ok" and cliente.get("/").json()["painel"] == "/painel"


def test_calendario_marca_so_os_dias_com_lista(painel) -> None:
    """O calendário põe um ponto só nos dias que têm lista carregada, com quantos atendimentos e quantos já foram feitos."""
    cliente, _, _ = painel
    hoje = date.today().isoformat()
    de, ate = hoje, (date.today() + timedelta(days=5)).isoformat()
    assert cliente.get(f"/painel/api/dias?de={de}&ate={ate}").status_code == 401  # sem entrar, nada
    entrar(cliente)
    assert cliente.get(f"/painel/api/dias?de={de}&ate={ate}").json()["dias"] == {}
    assert cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA}).status_code == 200
    dias = cliente.get(f"/painel/api/dias?de={de}&ate={ate}").json()["dias"]
    assert list(dias) == [AMANHA] and dias[AMANHA]["feitos"] == 0 and dias[AMANHA]["total"] > 0
    assert cliente.get("/painel/api/dias?de=ontem&ate=hoje").status_code in (400, 422)


def test_autorizado_na_agenda_aparece_ja_ao_carregar(painel) -> None:
    """O "Autorizado" que a equipe marca no iGUT aparece ao carregar, e não conta como pendente."""
    cliente, falsa, _ = painel
    original = agenda()
    for plan in original:
        if plan.appointment["patient"]["name"] == "ANA FICTICIA":
            plan.appointment["status_avulso"] = "Autorizado"

    async def lista(dia: str) -> list:
        return original

    falsa.lista = lista
    entrar(cliente)
    assert cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA}).status_code == 200
    d = situacao(cliente)
    ana = [i for i in d["itens"] if i["paciente"] == "ANA FICTICIA"]
    assert ana and all(i["situacao"] == "Autorizada (equipe)" and "já está como Autorizado" in i["mensagem"] for i in ana)
    outras = [i for i in d["itens"] if i["paciente"] != "ANA FICTICIA" and i["automatizado"]]
    assert all(i["situacao"] != "Autorizada (equipe)" for i in outras)
    assert d["indicadores"]["autorizadas"] == len(ana) and d["indicadores"]["pendentes"] == len(outras)
    assert all(i["especialidade"] for i in d["itens"])


def test_perguntas_para_a_equipe(painel) -> None:
    """A equipe responde no painel; a resposta fica com nome e data, e a pergunta sai das abertas."""
    cliente, _, _ = painel
    assert cliente.get("/painel/api/perguntas").status_code == 401
    entrar(cliente)
    d = cliente.get("/painel/api/perguntas").json()
    ids = [p["id"] for p in d["perguntas"]]
    assert "nutricao-bioimpedancia" in ids and "teleatendimento" in ids and ids[-1] == "outro"
    assert d["abertas"] == len(ids) - 1
    assert all(p["pergunta"] and p["por_que"] and p["tema"] for p in d["perguntas"])
    assert cliente.post("/painel/api/perguntas/responder", json={"pergunta": "teleatendimento", "texto": "   "}).status_code == 400
    assert cliente.post("/painel/api/perguntas/responder", json={"pergunta": "nao-existe", "texto": "x"}).status_code == 404
    assert cliente.post("/painel/api/perguntas/responder", json={"pergunta": "teleatendimento", "texto": "Não precisa  de guia."}).status_code == 200
    assert cliente.post("/painel/api/perguntas/responder", json={"pergunta": "outro", "texto": "Cuidado com o PROASA."}).status_code == 200
    d = cliente.get("/painel/api/perguntas").json()
    respondida = next(p for p in d["perguntas"] if p["id"] == "teleatendimento")
    assert [(r["texto"], r["por"]) for r in respondida["respostas"]] == [("Não precisa de guia.", "Ana da Recepção")]
    assert d["abertas"] == len(ids) - 2  # "outro" não conta como pergunta aberta


def test_perguntas_nao_tem_dado_de_paciente() -> None:
    """O arquivo das perguntas vai para o GitHub: só dia, horário, convênio e profissional, nunca paciente."""
    import json
    import re
    from pathlib import Path
    texto = (Path(__file__).resolve().parents[1] / "tenants" / "nova-gesta" / "perguntas_equipe.json").read_text(encoding="utf-8")
    json.loads(texto)
    assert not re.search(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}", texto)  # CPF
    assert not re.search(r"\b\d{6}\b", texto)  # número de atendimento do iGUT (os códigos TUSS têm 8 dígitos)
    assert not re.search(r"\b\d{9,}\b", texto)  # carteirinha ou CPF sem pontos


# ------------------------------------------------------------------ vários dias de uma vez

DEPOIS = (date.today() + timedelta(days=2)).isoformat()


def situacao_dias(cliente: TestClient, *dias: str) -> dict:
    return cliente.get(f"/painel/api/situacao?dias={','.join(dias)}").json()


def esperar_parar(cliente: TestClient, *dias: str, segundos: float = 10) -> dict:
    fim = time.time() + segundos
    while time.time() < fim:
        dados = situacao_dias(cliente, *dias)
        if dados["estado"] == "parada" and not dados["dias_em_execucao"]:
            return dados
        time.sleep(0.05)
    raise AssertionError("A execução não terminou.")


def test_varios_dias_carrega_confere_aprova_e_faz_um_dia_depois_do_outro(painel) -> None:
    cliente, falsa, _ = painel
    entrar(cliente)
    um = cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA}).json()
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    so_um = situacao(cliente)["estimativa"]

    # Os dois dias juntos: fora de ordem e repetido no pedido, em ordem e sem repetir na resposta.
    dois = cliente.post("/painel/api/lista/carregar", json={"dias": [DEPOIS, AMANHA, DEPOIS]}).json()
    assert dois == {"atendimentos": 2 * um["atendimentos"], "automatizados": 2 * um["automatizados"]}
    dados = situacao_dias(cliente, AMANHA, DEPOIS)
    assert dados["dias"] == [AMANHA, DEPOIS]
    assert {i["dia"] for i in dados["itens"]} == {AMANHA, DEPOIS}  # cada linha diz de que dia é
    assert dados["indicadores"]["total"] == 2 * um["automatizados"]

    # O médico só aprova depois de conferir TODOS os dias, e cada dia guarda a sua aprovação.
    entrar(cliente, "medico")
    antes = cliente.post("/painel/api/lista/aprovar", json={"dias": [AMANHA, DEPOIS]})
    assert antes.status_code == 400 and "falta conferir" in antes.json()["detail"]
    assert cliente.post("/painel/api/lista/conferir", json={"dias": [AMANHA, DEPOIS]}).json()["conferidos"] == 2 * um["automatizados"]
    assert situacao_dias(cliente, AMANHA, DEPOIS)["estimativa"]["pacientes"] == 2 * so_um["pacientes"]
    assert cliente.post("/painel/api/lista/aprovar", json={"dias": [AMANHA, DEPOIS]}).json()["aprovados"] == 10
    assert situacao(cliente)["aprovacao"]["chaves"] and situacao_dias(cliente, DEPOIS)["aprovacao"]["chaves"]

    assert cliente.post("/painel/api/execucao/iniciar", json={"dias": [AMANHA, DEPOIS]}).status_code == 200
    esperar_parar(cliente, AMANHA, DEPOIS)
    execucoes = cliente.get("/painel/api/historico").json()["execucoes"]
    assert [e["dia"] for e in reversed(execucoes)] == [AMANHA, DEPOIS]  # um dia depois do outro, cada um no histórico
    assert all(e["estado"] == "concluida" for e in execucoes)
    assert len(falsa.feitos) == 2 * len(set(falsa.feitos))  # cada dia fez a sua lista, uma vez
    assert sum(bool(a) for a in falsa.aprovacoes) == 2 * sum(bool(a) for a in falsa.aprovacoes[: len(falsa.aprovacoes) // 2])
    assert any(falsa.aprovacoes)  # os pedidos dos dois dias chegaram com a aprovação do médico daquele dia
    depois = situacao_dias(cliente, AMANHA, DEPOIS)
    assert depois["indicadores"]["pendentes"] == 0 and depois["estimativa"]["pacientes"] == 0


def test_parar_no_primeiro_dia_nao_comeca_o_segundo(painel) -> None:
    cliente, falsa, _ = painel
    entrar(cliente)
    cliente.post("/painel/api/lista/carregar", json={"dias": [AMANHA, DEPOIS]})
    falsa.segurar.clear()
    cliente.post("/painel/api/execucao/iniciar", json={"dias": [AMANHA, DEPOIS]})
    assert falsa.entrou.wait(5)
    rodando = situacao_dias(cliente, AMANHA, DEPOIS)
    assert rodando["estado"] == "rodando" and rodando["dias_em_execucao"] == [AMANHA, DEPOIS]
    assert situacao_dias(cliente, DEPOIS)["estado"] == "parada"  # olhando só o outro dia: este ainda não está rodando
    cliente.post("/painel/api/execucao/parar", json={})
    falsa.segurar.set()
    esperar_parar(cliente, AMANHA, DEPOIS)
    execucoes = cliente.get("/painel/api/historico").json()["execucoes"]
    assert [e["dia"] for e in execucoes] == [AMANHA] and execucoes[0]["estado"] == "parada"
    assert all(i["etapa"] == "na_lista" for i in situacao_dias(cliente, DEPOIS)["itens"])  # o segundo dia ficou intacto


def test_tempo_estimado_comeca_pelo_manual_e_passa_a_usar_o_medido(painel) -> None:
    cliente, _, _ = painel
    entrar(cliente)
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    e = situacao(cliente)["estimativa"]
    # Antes de medir: 4 min por paciente com pedido novo e 2 min só guia (o manual diz de 2 a 4 min).
    assert e["medidas"] == 0 and e["por_paciente"] == {"pedido": 240, "guia": 120}
    assert e["pacientes"] == e["com_pedido"] + e["so_guia"] > 0
    assert e["segundos"] == e["com_pedido"] * 240 + e["so_guia"] * 120
    entrar(cliente, "medico")
    cliente.post("/painel/api/lista/aprovar", json={"dia": AMANHA})
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar_parar(cliente, AMANHA)
    medido = situacao(cliente)["estimativa"]
    assert medido["medidas"] > 0 and medido["por_paciente"]["guia"] < 120  # a automação de mentira é rápida
    assert medido["pacientes"] == 0 and medido["segundos"] == 0  # nada pendente


def test_no_maximo_31_dias_de_uma_vez(painel) -> None:
    cliente, _, _ = painel
    entrar(cliente)
    muitos = [(date.today() + timedelta(days=n)).isoformat() for n in range(1, 33)]
    r = cliente.post("/painel/api/lista/carregar", json={"dias": muitos})
    assert r.status_code == 400 and "até 31 dias" in r.json()["detail"]
    assert cliente.get(f"/painel/api/situacao?dias={','.join(muitos)}").status_code == 400
    assert cliente.post("/painel/api/lista/carregar", json={"dias": []}).status_code == 400


def test_quadro_da_agenda_conta_sem_carregar_a_lista_e_so_o_que_o_sistema_faz(painel) -> None:
    cliente, falsa, _ = painel
    entrar(cliente)
    r = cliente.get("/painel/api/agenda-resumo?dias=14").json()
    # Só os convênios que o sistema faz (GDF e Saúde Caixa), sem o particular, o Postal Saúde e o dia fora do período.
    assert r["total"] == {"agendadas": 5, "autorizadas": 2, "faltam": 2, "avisos": 1}
    assert [(d["dia"], d["agendadas"], d["autorizadas"], d["faltam"], d["avisos"]) for d in r["dias"]] == [
        (date.today().isoformat(), 2, 1, 1, 0), (AMANHA, 3, 1, 1, 1)]
    assert r["outros_convenios"] == 1 and r["portais"] == ["gdf_saude", "saude_caixa"]  # o Postal Saúde (ainda não automatizado)
    assert not situacao(cliente)["itens"]  # nada foi carregado na lista
    # Guardado por 10 minutos: abrir de novo não lê o iGUT; o botão Atualizar lê.
    cliente.get("/painel/api/agenda-resumo?dias=14")
    assert falsa.leituras_agenda == 1
    cliente.get("/painel/api/agenda-resumo?dias=14&forcar=true")
    assert falsa.leituras_agenda == 1  # acabou de ler (menos de 5 s): não lê de novo
    assert cliente.get("/painel/api/agenda-resumo?dias=10").status_code == 400
    assert cliente.get("/painel/api/agenda-resumo?dias=7").status_code == 200 and falsa.leituras_agenda == 2  # outro período


def test_quadro_da_agenda_avisa_quando_o_igut_nao_responde(painel) -> None:
    cliente, falsa, _ = painel
    entrar(cliente)

    async def caiu(de: str, ate: str) -> list:
        raise RuntimeError("tempo esgotado")

    falsa.agenda = caiu
    r = cliente.get("/painel/api/agenda-resumo?dias=14")
    assert r.status_code == 502 and "Não consegui ler a agenda no iGUT: tempo esgotado" in r.json()["detail"]


def test_erro_sem_texto_ganha_um_motivo() -> None:
    from core.api.painel import _motivo
    assert "demorou demais" in _motivo(TimeoutError())
    assert "RuntimeError" in _motivo(RuntimeError())
    assert _motivo(RuntimeError("sem login")) == "sem login"


def test_carregar_de_novo_reavalia_o_que_ficou_para_uma_pessoa_sem_guia(tmp_path) -> None:
    """Caso real (28/12/2026): duas ecografias de 15/01 acabaram 'Para uma pessoa' com a regra antiga e ficaram presas,
    mesmo depois de o sistema aprender a fazê-las. O que teve guia, ou foi autorizado, fica como está."""
    from core.database.painel_store import PainelStore

    store = PainelStore(str(tmp_path / "p.db"))

    def item(chave: str, situacao: str, mensagem: str = "") -> dict:
        return {"chave": chave, "atendimento": chave, "horario": "10:00", "paciente": "P", "cpf": "", "tipo": "Ecografia",
                "convenio": "INAS - GDF", "profissional": "X", "decisao": "PREPARAR", "resumo": "", "situacao": situacao,
                "mensagem": mensagem, "plano": {}, "portal": "gdf_saude"}

    store.salvar_lista(AMANHA, [item("1", "Aguardando"), item("2", "Aguardando"), item("3", "Aguardando"), item("4", "Aguardando")])
    store.atualizar_item(AMANHA, "1", etapa="concluido", situacao="Para uma pessoa", mensagem="A agenda não diz com clareza")
    store.atualizar_item(AMANHA, "4", etapa="concluido", situacao="Falta aprovação do médico")  # nada foi enviado
    store.atualizar_item(AMANHA, "2", etapa="concluido", situacao="Autorizada", guia="13200045")
    store.atualizar_item(AMANHA, "3", etapa="concluido", situacao="Para uma pessoa", guia="13200099")  # houve guia: não mexe
    store.salvar_lista(AMANHA, [item("1", "Aguardando", "nova regra"), item("2", "Aguardando"), item("3", "Aguardando"), item("4", "Aguardando")])
    vistos = {i["chave"]: (i["etapa"], i["situacao"], i["mensagem"]) for i in store.itens(AMANHA)}
    assert vistos["1"] == ("na_lista", "Aguardando", "nova regra") and vistos["4"][:2] == ("na_lista", "Aguardando")
    assert vistos["2"][:2] == ("concluido", "Autorizada") and vistos["3"][:2] == ("concluido", "Para uma pessoa")


def test_computador_de_demonstracao_nao_inicia(painel) -> None:
    """Instalado só para ver (modo SHADOW): carrega e confere, mas o Iniciar não faz pedido nem envia guia."""
    cliente, _, _ = painel
    entrar(cliente, "medico")
    assert cliente.get("/painel/api/eu").json()["modo"] == "ASSISTED"
    cliente.app.state.painel.settings.automation_mode = "SHADOW"
    assert cliente.get("/painel/api/eu").json()["modo"] == "SHADOW"
    r = cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    assert r.status_code == 409 and "modo demonstração" in r.json()["detail"]
    assert situacao(cliente)["estado"] == "parada"


def test_coluna_atendimento_mostra_o_que_vai_ser_feito() -> None:
    from core.api.painel import procedimento

    combo = {"resumo": "Ecografia > COMBO GINECOLÓGICO > ECOGRAFIA MAMÁRIA BILATERAL",
             "plano": {"appointment": {"igut_nomes": {"40901114": "US - Mamas", "40901300": "US - Transvaginal (útero, ovário)"}}}}
    assert procedimento(combo) == "COMBO GINECOLÓGICO: Mamas, Transvaginal"
    assert procedimento({"resumo": "Relatório > SESSÃO FONO", "plano": {"appointment": {}}}) == "SESSÃO FONO"
    para_pessoa = {"resumo": "", "plano": {"exames": [{"subgrupo": "CARDIOTOCOGRAFIA ANTEPARTO"}], "appointment": {}}}
    assert procedimento(para_pessoa) == "CARDIOTOCOGRAFIA ANTEPARTO"
    assert procedimento({"resumo": "", "plano": {"appointment": {"tipos_secundarios": ["TRIAGEM"]}}}) == "TRIAGEM"
    assert procedimento({"resumo": "", "plano": {"appointment": {}}}) == ""  # consulta simples: fica só o tipo da agenda


def test_tirar_um_atendimento_nao_muda_o_dia_da_execucao(painel) -> None:
    """Caso real (29/12/2026): tirar um item de outro dia, com a automação rodando, fazia a tela dizer que ela parou."""
    cliente, _, _ = painel
    entrar(cliente)
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    item = esperar(cliente, lambda d: d["itens"] and not d["ocupado"])["itens"][0]
    p = cliente.app.state.painel
    p.dia = "2027-01-05"
    assert cliente.post("/painel/api/lista/remover", json={"dia": AMANHA, "chave": item["chave"]}).status_code == 200
    assert p.dia == "2027-01-05"


@pytest.mark.parametrize(("mensagem", "guia", "volta"), [
    ("O programa parou nesta paciente: O iGUT não está aberto com o login de DR. FICTICIO.", "", True),
    ("PRECISA DE ALGUÉM: A guia 13200001 do GDF é de outro procedimento (não tem 10101012). Confira; o programa não pede outra.", "13200001", True),
    ("PRECISA DE ALGUÉM: Auditoria Anti-Glosa bloqueou a guia:\n- [MISSING_CARD_NUMBER] Número da carteirinha", "", True),
    ("PRECISA DE ALGUÉM: MaidaLookupError: Nenhuma opção no campo 'Código CBO'", "", True),
    ("PRECISA DE ALGUÉM: O GDF já tem guia de consulta desta paciente pedida nos últimos 10 dias (nº 13200002).", "", True),  # agora o sistema vê de qual atendimento é a guia
    ("PRECISA DE ALGUÉM: A solicitação chegou a ser enviada ao GDF, mas o site caiu. Confira no portal; o programa não envia de novo.", "", False),
    ("PRECISA DE ALGUÉM: A guia 13200003 do GDF é de outro procedimento (não tem 41401514). Confira.", "13200003", False),
])
def test_o_que_parou_por_defeito_do_programa_volta_ao_carregar(tmp_path, mensagem, guia, volta) -> None:
    store = PainelStore(str(tmp_path / "p.db"))
    item = {"chave": "1", "atendimento": "1", "horario": "08:00", "paciente": "ANA FICTICIA", "cpf": "", "tipo": "TRIAGEM", "convenio": "GDF",
            "profissional": "", "decisao": "PULAR", "resumo": "", "situacao": "Aguardando", "mensagem": "", "plano": {}, "portal": "gdf_saude"}
    store.salvar_lista(AMANHA, [item])
    store.atualizar_item(AMANHA, "1", etapa="concluido", situacao="Precisa de alguém", mensagem=mensagem, guia=guia)
    store.salvar_lista(AMANHA, [item])
    [depois] = store.itens(AMANHA)
    assert (depois["etapa"], depois["situacao"]) == (("na_lista", "Aguardando") if volta else ("concluido", "Precisa de alguém"))


def test_medico_aprova_tudo_por_30_dias_uma_vez_so(painel) -> None:
    """O médico não quer aprovar um por um (Lucas, 30/12/2026): aprova uma vez, por 30 dias, com o login dele, e pode encerrar."""
    cliente, falsa, _ = painel
    entrar(cliente)
    cliente.post("/painel/api/lista/carregar", json={"dia": AMANHA})
    cliente.post("/painel/api/lista/conferir", json={"dia": AMANHA})
    negado = cliente.post("/painel/api/aprovacao-geral", json={"ligar": True})
    assert negado.status_code == 403 and "Só o médico" in negado.json()["detail"]
    assert situacao(cliente)["aprovacao_geral"] is None and situacao(cliente)["cobertura"]["aprovados"] == 0
    entrar(cliente, "medico")
    ate = cliente.post("/painel/api/aprovacao-geral", json={"ligar": True}).json()["ate"]
    assert ate == (date.today() + timedelta(days=30)).isoformat()
    dados = situacao(cliente)
    assert dados["aprovacao_geral"]["por"] == "DR. FICTICIO" and dados["aprovacao_geral"]["ate"] == ate
    assert dados["cobertura"]["aprovados"] == dados["cobertura"]["total"] == 5
    entrar(cliente)  # a equipe inicia; o que o médico liberou vale
    falsa.segurar.set()
    cliente.post("/painel/api/execucao/iniciar", json={"dia": AMANHA})
    esperar(cliente, lambda d: d["estado"] == "parada" and falsa.feitos)
    assert falsa.aprovacoes and True in falsa.aprovacoes
    entrar(cliente, "medico")
    assert cliente.post("/painel/api/aprovacao-geral", json={"ligar": False}).json() == {"ate": ""}
    assert situacao(cliente)["aprovacao_geral"] is None


def test_aprovacao_geral_vence_e_nao_cobre_o_que_e_para_uma_pessoa(tmp_path) -> None:
    from datetime import datetime

    from core.database.painel_store import PainelStore
    from core.domain.medical_order_catalog import CONFERIR, PREPARAR, OrderPlan
    from core.domain.order_approval import DailyApproval

    hoje = date.today()
    sabe, duvida = OrderPlan(PREPARAR), OrderPlan(CONFERIR)
    geral = DailyApproval("DR. FICTICIO", datetime.now(), geral=True)
    assert geral.covers(sabe, hoje) and geral.covers(sabe, hoje + timedelta(days=30))
    assert not geral.covers(sabe, hoje + timedelta(days=31)) and not geral.covers(duvida, hoje)
    assert not DailyApproval("", datetime.now(), geral=True).covers(sabe, hoje)  # sem o nome de quem aprovou, não vale
    store = PainelStore(str(tmp_path / "p.db"))
    assert store.aprovacao_geral() is None
    store.aprovar_geral("DR. FICTICIO", "2026-12-30T10:00:00")
    assert store.aprovacao_geral() == {"por": "DR. FICTICIO", "em": "2026-12-30T10:00:00"}
    store.encerrar_geral("DR. FICTICIO")
    assert store.aprovacao_geral() is None
