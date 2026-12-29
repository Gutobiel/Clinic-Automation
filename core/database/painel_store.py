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


VOLTA_PARA_A_LISTA = (
    "(painel_itens.etapa = 'na_lista' OR (painel_itens.etapa = 'concluido' "
    "AND COALESCE(painel_itens.guia, '') = '' AND (painel_itens.situacao IN ('Para uma pessoa', 'Falta aprovação do médico') "
    "OR painel_itens.mensagem LIKE 'O programa parou nesta paciente:%' OR painel_itens.mensagem LIKE '%MISSING_CARD_NUMBER%' "
    "OR painel_itens.mensagem LIKE '%MaidaLookupError%')) "
    # Aviso falso, corrigido em 29/12/2026: a guia da equipe era conferida pelo código de consulta.
    "OR (painel_itens.etapa = 'concluido' AND painel_itens.mensagem LIKE '%é de outro procedimento (não tem 10101012)%'))"
)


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

    def aprovar(self, dia: str, por: str, em: str, pedidos: list[str], chaves: list[str]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO painel_aprovacoes (dia, por, em, pedidos_json, chaves_json) VALUES (?, ?, ?, ?, ?)",
                (dia, por, em, json.dumps(pedidos), json.dumps(chaves)),
            )

    def aprovacao(self, dia: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM painel_aprovacoes WHERE dia = ?", (dia,)).fetchone()
        if not row:
            return None
        return {"por": row["por"], "em": row["em"], "pedidos": json.loads(row["pedidos_json"]), "chaves": json.loads(row["chaves_json"])}

    def desfazer_aprovacao(self, dia: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM painel_aprovacoes WHERE dia = ?", (dia,))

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

    def interromper_abertas(self) -> None:
        """O programa fechou no meio: a execução que estava rodando fica como interrompida."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE painel_execucoes SET estado = 'interrompida', terminado_em = ? WHERE estado IN ('rodando', 'pausada', 'parando')",
                (agora(),),
            )
            conn.execute("UPDATE painel_itens SET etapa = 'interrompido', situacao = 'Interrompido' WHERE etapa = 'processando'")

    # ------------------------------------------------------------------ problemas

    def problema(self, dia: str, chave: str, mensagem: str) -> None:
        """Um problema aberto por atendimento e motivo: o mesmo motivo de novo não duplica."""
        with self._connect() as conn:
            aberto = conn.execute(
                "SELECT 1 FROM painel_problemas WHERE dia = ? AND chave = ? AND mensagem = ? AND resolvido_em = ''", (dia, chave, mensagem)
            ).fetchone()
            if not aberto:
                conn.execute("INSERT INTO painel_problemas (dia, chave, mensagem, criado_em) VALUES (?, ?, ?, ?)", (dia, chave, mensagem, agora()))

    def problemas(self, dia: str | None = None, abertos: bool = False) -> list[dict[str, Any]]:
        where, params = [], []
        if dia:
            where.append("p.dia = ?")
            params.append(dia)
        if abertos:
            where.append("p.resolvido_em = ''")
        sql = (
            "SELECT p.*, i.paciente, i.tipo, i.convenio, i.horario FROM painel_problemas p "
            "LEFT JOIN painel_itens i ON i.dia = p.dia AND i.chave = p.chave"
            + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY p.resolvido_em != '', p.id DESC"
        )
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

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
