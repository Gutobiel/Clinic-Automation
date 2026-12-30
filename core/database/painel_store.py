"""O que o painel operacional guarda: a lista do dia, as execuções, os problemas e o registro do que aconteceu.

Fica no mesmo arquivo SQLite da automação (guide_jobs), para o painel e o resumo verem sempre o mesmo estado.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


def agora() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# O que parou sem guia nenhuma volta a ser conferido ao carregar a lista: o problema some quando a causa é resolvida, sem ninguém
# marcar à mão (documento único, 3.6). Não volta o que pode ter chegado ao portal ("Confira no portal"): uma pessoa olha antes.
VOLTA_PARA_A_LISTA = (
    "(painel_itens.etapa = 'na_lista' OR (painel_itens.etapa = 'concluido' "
    "AND COALESCE(painel_itens.guia, '') = '' AND painel_itens.mensagem NOT LIKE '%Confira no portal%' "
    "AND painel_itens.situacao IN ('Para uma pessoa', 'Precisa de alguém', 'Falta aprovação do médico', 'Sem pedido no Drive', "
    "'Falta login do portal', 'Guia vencida')) "
    # Aviso falso, corrigido em 29/12/2026: a guia da equipe era conferida pelo código de consulta.
    "OR (painel_itens.etapa = 'concluido' AND painel_itens.mensagem LIKE '%é de outro procedimento (não tem 10101012)%'))"
)
# Problema de dia que já passou: sai da lista e fica no Histórico. Ginecologia e laboratório podem ter guia no dia ou depois: ficam abertos, à parte.
JA_PASSOU = "O atendimento já passou: guardado no Histórico."
SAIU_DA_AGENDA = "O atendimento saiu da agenda (remarcado ou desmarcado). Se foi remarcado, ele aparece na lista do dia novo."
GUIA_DEPOIS = ("GINECO", "LABORAT")


class PainelStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS painel_itens (
                    dia TEXT NOT NULL,
                    chave TEXT NOT NULL,
                    atendimento TEXT NOT NULL,
                    horario TEXT NOT NULL DEFAULT '',
                    paciente TEXT NOT NULL DEFAULT '',
                    cpf TEXT NOT NULL DEFAULT '',
                    tipo TEXT NOT NULL DEFAULT '',
                    convenio TEXT NOT NULL DEFAULT '',
                    profissional TEXT NOT NULL DEFAULT '',
                    decisao TEXT NOT NULL DEFAULT '',
                    resumo TEXT NOT NULL DEFAULT '',
                    removido INTEGER NOT NULL DEFAULT 0,
                    removido_por TEXT NOT NULL DEFAULT '',
                    nova_guia INTEGER NOT NULL DEFAULT 0,
                    etapa TEXT NOT NULL DEFAULT 'na_lista',
                    situacao TEXT NOT NULL DEFAULT 'Aguardando',
                    mensagem TEXT NOT NULL DEFAULT '',
                    guia TEXT NOT NULL DEFAULT '',
                    plano_json TEXT NOT NULL DEFAULT '{}',
                    ordem INTEGER NOT NULL DEFAULT 0,
                    atualizado_em TEXT NOT NULL,
                    PRIMARY KEY (dia, chave)
                );
                CREATE TABLE IF NOT EXISTS painel_execucoes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dia TEXT NOT NULL,
                    estado TEXT NOT NULL,
                    iniciado_por TEXT NOT NULL DEFAULT '',
                    iniciado_em TEXT NOT NULL,
                    terminado_em TEXT NOT NULL DEFAULT '',
                    resumo_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS painel_aprovacoes (
                    dia TEXT PRIMARY KEY,
                    por TEXT NOT NULL,
                    em TEXT NOT NULL,
                    pedidos_json TEXT NOT NULL,
                    chaves_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS painel_aprovados (
                    dia TEXT NOT NULL,
                    chave TEXT NOT NULL,
                    por TEXT NOT NULL,
                    em TEXT NOT NULL,
                    conteudo_json TEXT NOT NULL,
                    PRIMARY KEY (dia, chave)
                );
                CREATE TABLE IF NOT EXISTS painel_aprovacao_geral (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    por TEXT NOT NULL,
                    em TEXT NOT NULL,
                    encerrada_por TEXT NOT NULL DEFAULT '',
                    encerrada_em TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS painel_problemas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dia TEXT NOT NULL,
                    chave TEXT NOT NULL,
                    mensagem TEXT NOT NULL,
                    criado_em TEXT NOT NULL,
                    resolvido_por TEXT NOT NULL DEFAULT '',
                    resolvido_em TEXT NOT NULL DEFAULT '',
                    nota TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS painel_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dia TEXT NOT NULL,
                    execucao INTEGER NOT NULL DEFAULT 0,
                    chave TEXT NOT NULL DEFAULT '',
                    momento TEXT NOT NULL,
                    nivel TEXT NOT NULL DEFAULT 'info',
                    texto TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS painel_log_dia ON painel_log(dia, id);
                CREATE TABLE IF NOT EXISTS painel_tempos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tipo TEXT NOT NULL,
                    segundos REAL NOT NULL,
                    em TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS painel_respostas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pergunta TEXT NOT NULL,
                    texto TEXT NOT NULL,
                    por TEXT NOT NULL,
                    perfil TEXT NOT NULL DEFAULT '',
                    em TEXT NOT NULL
                );
                """
            )
            colunas = {r["name"] for r in conn.execute("PRAGMA table_info(painel_itens)").fetchall()}
            if "portal" not in colunas:  # o portal do convênio; "" = sem portal no sistema
                conn.execute("ALTER TABLE painel_itens ADD COLUMN portal TEXT NOT NULL DEFAULT ''")
            if "precisa_pedido" not in colunas:  # -1 = ainda não conferido; 0 = não faz pedido novo; 1 = faz
                conn.execute("ALTER TABLE painel_itens ADD COLUMN precisa_pedido INTEGER NOT NULL DEFAULT -1")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    # ------------------------------------------------------------------ lista do dia

    def salvar_lista(self, dia: str, itens: list[dict[str, Any]]) -> None:
        # Carregar de novo reavalia o que está na lista e o que acabou "Para uma pessoa" sem guia nenhuma (nada foi enviado):
        # as regras podem ter mudado desde então (caso real, 28/12/2026: duas ecografias de 15/01 presas na mensagem antiga).
        """Atualiza a lista com a agenda. O que já andou fica como está; o que saiu da agenda sai da lista."""
        chaves = [i["chave"] for i in itens]
        with self._connect() as conn:
            for ordem, item in enumerate(itens):
                conn.execute(
                    """
                    INSERT INTO painel_itens (dia, chave, atendimento, horario, paciente, cpf, tipo, convenio, profissional,
                        decisao, resumo, situacao, mensagem, plano_json, ordem, atualizado_em, portal)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dia, chave) DO UPDATE SET
                        horario = excluded.horario, paciente = excluded.paciente, cpf = excluded.cpf, tipo = excluded.tipo,
                        convenio = excluded.convenio, profissional = excluded.profissional, decisao = excluded.decisao,
                        resumo = excluded.resumo, plano_json = excluded.plano_json, ordem = excluded.ordem, portal = excluded.portal,
                        situacao = CASE WHEN {volta} THEN excluded.situacao ELSE painel_itens.situacao END,
                        precisa_pedido = CASE WHEN {volta} THEN -1 ELSE painel_itens.precisa_pedido END,
                        mensagem = CASE WHEN {volta} THEN excluded.mensagem ELSE painel_itens.mensagem END,
                        etapa = CASE WHEN {volta} THEN 'na_lista' ELSE painel_itens.etapa END,
                        atualizado_em = excluded.atualizado_em
                    """.format(volta=VOLTA_PARA_A_LISTA),
                    (dia, item["chave"], item["atendimento"], item["horario"], item["paciente"], item["cpf"], item["tipo"],
                     item["convenio"], item["profissional"], item["decisao"], item["resumo"], item["situacao"], item["mensagem"],
                     json.dumps(item["plano"], ensure_ascii=False), ordem, agora(), item.get("portal", "")),
                )
            marks = ",".join("?" * len(chaves)) or "''"
            conn.execute(f"DELETE FROM painel_itens WHERE dia = ? AND etapa = 'na_lista' AND chave NOT IN ({marks})", (dia, *chaves))

    def sairam_da_agenda(self, dia: str, na_agenda: set[str]) -> int:
        """Remarcado ou desmarcado, sem guia: sai da lista e o problema dele fecha. Com guia, fica à vista (a guia existe no convênio)."""
        with self._connect() as conn:
            fora = {r["chave"]: f"{r['horario']} {r['paciente']}: " for r in conn.execute(
                "SELECT chave, horario, paciente FROM painel_itens WHERE dia = ? AND etapa = 'concluido' AND COALESCE(guia, '') = '' "
                "AND mensagem NOT LIKE '%Confira no portal%'", (dia,)) if r["chave"] not in na_agenda}
            for chave in fora:
                conn.execute("DELETE FROM painel_itens WHERE dia = ? AND chave = ?", (dia, chave))
            na_lista = {r["chave"] for r in conn.execute("SELECT chave FROM painel_itens WHERE dia = ?", (dia,))}
        orfaos = {p["chave"] for p in self.problemas(dia, abertos=True)} - na_agenda - na_lista
        return sum(self.fechar_problema(dia, chave, fora.get(chave, "") + SAIU_DA_AGENDA) for chave in orfaos)

    def itens(self, dia: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM painel_itens WHERE dia = ? ORDER BY ordem, horario, chave", (dia,)).fetchall()
        return [{**dict(r), "removido": bool(r["removido"]), "nova_guia": bool(r["nova_guia"]), "plano": json.loads(r["plano_json"])} for r in rows]

    def dias(self, de: str, ate: str) -> dict[str, dict[str, int]]:
        """Dias com lista carregada entre `de` e `ate`: quantos atendimentos e quantos já foram feitos."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dia, COUNT(*) AS total, SUM(etapa = 'concluido') AS feitos FROM painel_itens "
                "WHERE dia BETWEEN ? AND ? AND removido = 0 GROUP BY dia", (de, ate),
            ).fetchall()
        return {r["dia"]: {"total": int(r["total"]), "feitos": int(r["feitos"] or 0)} for r in rows}

    def item(self, dia: str, chave: str) -> dict[str, Any] | None:
        return next((i for i in self.itens(dia) if i["chave"] == chave), None)

    def remover(self, dia: str, chave: str, por: str, removido: bool = True) -> bool:
        with self._connect() as conn:
            done = conn.execute(
                "UPDATE painel_itens SET removido = ?, removido_por = ?, atualizado_em = ? WHERE dia = ? AND chave = ? AND etapa = 'na_lista'",
                (int(removido), por if removido else "", agora(), dia, chave),
            ).rowcount
        return bool(done)

    def previsao(self, dia: str, chave: str, mensagem: str, precisa_pedido: bool, situacao: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE painel_itens SET mensagem = ?, precisa_pedido = ?, situacao = CASE WHEN ? != '' THEN ? ELSE situacao END, "
                "atualizado_em = ? WHERE dia = ? AND chave = ? AND etapa = 'na_lista'",
                (mensagem, int(precisa_pedido), situacao, situacao, agora(), dia, chave),
            )

    def pedir_nova_guia(self, dia: str, chave: str, sim: bool) -> bool:
        with self._connect() as conn:
            return bool(conn.execute(
                "UPDATE painel_itens SET nova_guia = ?, atualizado_em = ? WHERE dia = ? AND chave = ?", (int(sim), agora(), dia, chave)
            ).rowcount)

    def atualizar_item(self, dia: str, chave: str, *, etapa: str | None = None, situacao: str | None = None,
                       mensagem: str | None = None, guia: str | None = None) -> None:
        fields = {k: v for k, v in (("etapa", etapa), ("situacao", situacao), ("mensagem", mensagem), ("guia", guia)) if v is not None}
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._connect() as conn:
            conn.execute(f"UPDATE painel_itens SET {sets}, atualizado_em = ? WHERE dia = ? AND chave = ?", (*fields.values(), agora(), dia, chave))

    # ------------------------------------------------------------------ aprovação do médico

    # Uma linha por pedido (painel_aprovados): aprovar mais um não apaga os que já estavam aprovados.
    # A tabela antiga, painel_aprovacoes, fica só como registro do que foi aprovado até 29/12/2026.

    def aprovar(self, dia: str, por: str, em: str, conteudos: dict[str, dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO painel_aprovados (dia, chave, por, em, conteudo_json) VALUES (?, ?, ?, ?, ?)",
                [(dia, chave, por, em, json.dumps(c, ensure_ascii=False)) for chave, c in conteudos.items()],
            )

    def aprovacao(self, dia: str) -> dict[str, Any] | None:
        """A aprovação do dia: quem e quando (a mais nova), e o que foi aprovado em cada pedido, com a hora de cada um."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM painel_aprovados WHERE dia = ? ORDER BY em", (dia,)).fetchall()
        if not rows:
            return None
        return {"por": rows[-1]["por"], "em": rows[-1]["em"], "chaves": [r["chave"] for r in rows],
                "conteudos": {r["chave"]: json.loads(r["conteudo_json"]) for r in rows}, "horas": {r["chave"]: r["em"] for r in rows}}

    # A aprovação geral do médico: uma linha por vez que ele aprovou, nunca apagada, para sempre dar para saber quem liberou e quando.

    def aprovar_geral(self, por: str, em: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT INTO painel_aprovacao_geral (por, em) VALUES (?, ?)", (por, em))

    def aprovacao_geral(self) -> dict[str, str] | None:
        """A última, se o médico não a encerrou. Quem usa confere o prazo."""
        with self._connect() as conn:
            row = conn.execute("SELECT por, em, encerrada_em FROM painel_aprovacao_geral ORDER BY id DESC LIMIT 1").fetchone()
        return {"por": row["por"], "em": row["em"]} if row and not row["encerrada_em"] else None

    def encerrar_geral(self, por: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE painel_aprovacao_geral SET encerrada_por = ?, encerrada_em = ? WHERE encerrada_em = ''", (por, agora()))

    def desfazer_aprovacao(self, dia: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM painel_aprovados WHERE dia = ?", (dia,))

    # ------------------------------------------------------------------ execuções

    def nova_execucao(self, dia: str, por: str) -> int:
        with self._connect() as conn:
            return int(conn.execute(
                "INSERT INTO painel_execucoes (dia, estado, iniciado_por, iniciado_em) VALUES (?, 'rodando', ?, ?)", (dia, por, agora())
            ).lastrowid)

    def fechar_execucao(self, execucao: int, estado: str, resumo: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE painel_execucoes SET estado = ?, terminado_em = ?, resumo_json = ? WHERE id = ?",
                (estado, agora(), json.dumps(resumo, ensure_ascii=False), execucao),
            )

    def estado_execucao(self, execucao: int, estado: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE painel_execucoes SET estado = ? WHERE id = ?", (estado, execucao))

    def execucoes(self, limite: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM painel_execucoes ORDER BY id DESC LIMIT ?", (limite,)).fetchall()
        return [{**dict(r), "resumo": json.loads(r["resumo_json"])} for r in rows]

    def ultima_execucao_de(self, por: str) -> str:
        """Quando começou a última execução iniciada por `por` (ex.: "Sistema"). Vazio: nunca."""
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(iniciado_em) AS em FROM painel_execucoes WHERE iniciado_por = ?", (por,)).fetchone()
        return (row["em"] if row else "") or ""

    def interromper_abertas(self) -> None:
        """O programa fechou no meio: a execução que estava rodando fica como interrompida."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE painel_execucoes SET estado = 'interrompida', terminado_em = ? WHERE estado IN ('rodando', 'pausada', 'parando')",
                (agora(),),
            )
            conn.execute("UPDATE painel_itens SET etapa = 'interrompido', situacao = 'Interrompido' WHERE etapa = 'processando'")

    def dias_com_situacao(self, situacao: str, desde: str) -> list[str]:
        with self._connect() as conn:
            return [r["dia"] for r in conn.execute(
                "SELECT DISTINCT dia FROM painel_itens WHERE situacao = ? AND removido = 0 AND etapa != 'processando' AND dia >= ? ORDER BY dia", (situacao, desde))]

    def devolver_falhas_do_igut(self, dia: str) -> int:
        """Volta para a fila o que parou só porque o iGUT não estava aberto (nada foi enviado) e fecha o problema de cada um."""
        so_igut = "(mensagem LIKE '%O iGUT não está aberto%' OR mensagem LIKE '%O Chrome do iGUT%')"
        with self._connect() as conn:
            chaves = [r["chave"] for r in conn.execute(
                f"SELECT chave FROM painel_itens WHERE dia = ? AND etapa = 'concluido' AND removido = 0 AND COALESCE(guia, '') = '' AND {so_igut}", (dia,))]
            for chave in chaves:
                conn.execute("UPDATE painel_itens SET etapa = 'na_lista', situacao = 'Aguardando', mensagem = '', atualizado_em = ? WHERE dia = ? AND chave = ?",
                             (agora(), dia, chave))
                conn.execute(f"UPDATE painel_problemas SET resolvido_por = 'Sistema', resolvido_em = ?, nota = 'Não era problema da paciente: o iGUT não respondeu. Voltou para a fila.' "
                             f"WHERE dia = ? AND chave = ? AND resolvido_em = '' AND {so_igut}", (agora(), dia, chave))
        return len(chaves)

    # ------------------------------------------------------------------ problemas

    def problema(self, dia: str, chave: str, mensagem: str) -> None:
        """Um problema aberto por atendimento: o mesmo motivo de novo não duplica, e o motivo novo substitui o anterior."""
        with self._connect() as conn:
            conn.execute("UPDATE painel_problemas SET resolvido_por = 'Sistema', resolvido_em = ?, nota = 'Conferido de novo: o motivo agora é outro.' "
                         "WHERE dia = ? AND chave = ? AND mensagem != ? AND resolvido_em = ''", (agora(), dia, chave, mensagem))
            aberto = conn.execute(
                "SELECT 1 FROM painel_problemas WHERE dia = ? AND chave = ? AND mensagem = ? AND resolvido_em = ''", (dia, chave, mensagem)
            ).fetchone()
            if not aberto:
                conn.execute("INSERT INTO painel_problemas (dia, chave, mensagem, criado_em) VALUES (?, ?, ?, ?)", (dia, chave, mensagem, agora()))

    def fechar_problema(self, dia: str, chave: str, nota: str) -> int:
        """A causa foi resolvida: o sistema fecha sozinho e diz por quê."""
        with self._connect() as conn:
            return conn.execute("UPDATE painel_problemas SET resolvido_por = 'Sistema', resolvido_em = ?, nota = ? WHERE dia = ? AND chave = ? AND resolvido_em = ''",
                                (agora(), nota, dia, chave)).rowcount

    def guardar_passados(self, hoje: str) -> int:
        """Atendimento que já passou não precisa mais de ninguém: vai para o Histórico, menos ginecologia e laboratório."""
        feitos = 0
        for p in self.problemas(abertos=True):
            if p["dia"] < hoje and not p["guia_depois"]:
                feitos += self.fechar_problema(p["dia"], p["chave"], JA_PASSOU)
        return feitos

    def passados(self, hoje: str, limite: int = 200) -> dict[str, list[dict[str, Any]]]:
        """Para o Histórico: os que ainda podem ter guia (ginecologia e laboratório), os guardados e as consultas antigas finalizadas."""
        todos = self.problemas()
        with self._connect() as conn:
            consultas = [dict(r) for r in conn.execute(
                "SELECT dia, momento, texto FROM painel_log WHERE texto LIKE '%Consulta antiga finalizada:%' ORDER BY id DESC LIMIT ?", (limite,))]
        return {"podem_ter_guia": [p for p in todos if not p["resolvido_em"] and p["dia"] < hoje][:limite],
                "guardados": [p for p in todos if p["nota"] == JA_PASSOU][:limite], "consultas_finalizadas": consultas}

    def problemas(self, dia: str | None = None, abertos: bool = False) -> list[dict[str, Any]]:
        where, params = [], []
        if dia:
            where.append("p.dia = ?")
            params.append(dia)
        if abertos:
            where.append("p.resolvido_em = ''")
        sql = (
            "SELECT p.*, i.paciente, i.tipo, i.convenio, i.horario, i.profissional, i.plano_json FROM painel_problemas p "
            "LEFT JOIN painel_itens i ON i.dia = p.dia AND i.chave = p.chave"
            + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY p.resolvido_em != '', p.id DESC"
        )
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        for r in rows:
            appt = json.loads(r.pop("plano_json") or "{}").get("appointment") or {}
            r["telefone"] = str((appt.get("patient") or {}).get("phone") or "")
            what = f"{r['tipo'] or ''} {r['profissional'] or ''} {(appt.get('professional') or {}).get('specialty') or ''}".upper()
            r["guia_depois"] = any(word in what for word in GUIA_DEPOIS)
        return rows

    def resolver(self, problema: int, por: str, nota: str) -> bool:
        with self._connect() as conn:
            return bool(conn.execute(
                "UPDATE painel_problemas SET resolvido_por = ?, resolvido_em = ?, nota = ? WHERE id = ? AND resolvido_em = ''",
                (por, agora(), nota, problema),
            ).rowcount)

    # ------------------------------------------------------------------ perguntas para a equipe

    def responder(self, pergunta: str, texto: str, por: str, perfil: str = "") -> int:
        with self._connect() as conn:
            return int(conn.execute(
                "INSERT INTO painel_respostas (pergunta, texto, por, perfil, em) VALUES (?, ?, ?, ?, ?)",
                (pergunta, texto, por, perfil, agora()),
            ).lastrowid)

    def respostas(self) -> dict[str, list[dict[str, Any]]]:
        """Todas as respostas, por pergunta, da mais antiga para a mais nova (nada é apagado: fica o histórico)."""
        out: dict[str, list[dict[str, Any]]] = {}
        with self._connect() as conn:
            for r in conn.execute("SELECT * FROM painel_respostas ORDER BY id").fetchall():
                out.setdefault(r["pergunta"], []).append(dict(r))
        return out

    # ------------------------------------------------------------------ quanto tempo cada etapa leva (para a estimativa)

    def tempo(self, tipo: str, segundos: float) -> None:
        """tipo: 'pedido' (paciente com pedido novo), 'guia' (só a guia), 'carregar' e 'conferir' (um dia)."""
        if segundos < 0:
            return
        with self._connect() as conn:
            conn.execute("INSERT INTO painel_tempos (tipo, segundos, em) VALUES (?, ?, ?)", (tipo, float(segundos), agora()))

    def tempo_medio(self, tipo: str, ultimos: int = 30) -> tuple[float, int] | None:
        """A mediana das últimas medições (uma paciente que travou não estraga a média) e quantas foram."""
        with self._connect() as conn:
            valores = sorted(r[0] for r in conn.execute(
                "SELECT segundos FROM painel_tempos WHERE tipo = ? ORDER BY id DESC LIMIT ?", (tipo, ultimos)).fetchall())
        if not valores:
            return None
        meio = len(valores) // 2
        mediana = valores[meio] if len(valores) % 2 else (valores[meio - 1] + valores[meio]) / 2
        return mediana, len(valores)

    # ------------------------------------------------------------------ registro do que acontece

    def log(self, dia: str, texto: str, *, execucao: int = 0, chave: str = "", nivel: str = "info") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO painel_log (dia, execucao, chave, momento, nivel, texto) VALUES (?, ?, ?, ?, ?, ?)",
                (dia, execucao, chave, agora(), nivel, texto),
            )

    def logs(self, dia: str, desde: int = 0, chave: str = "", limite: int = 300) -> list[dict[str, Any]]:
        sql = "SELECT * FROM painel_log WHERE dia = ? AND id > ?" + (" AND chave = ?" if chave else "") + " ORDER BY id DESC LIMIT ?"
        params: list[Any] = [dia, desde, *([chave] if chave else []), limite]
        with self._connect() as conn:
            return [dict(r) for r in reversed(conn.execute(sql, params).fetchall())]
