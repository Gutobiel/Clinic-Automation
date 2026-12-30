"""Fisioterapia, fono e psicologia (documento único de 29/12/2026, 4.2).

GDF: a primeira vez é consulta; depois, uma guia por mês, com uma sessão por semana. Saúde Caixa: igual à última guia autorizada.
"""
from __future__ import annotations

import base64
import io
from datetime import date, timedelta
from pathlib import Path

import pytest

from core.domain.medical_order_catalog import CONFERIR, PREPARAR, PULAR, MedicalOrderCatalog
from core.domain.order_approval import approved_content
from core.domain.therapies import UltimaGuia, guia_de_cada_sessao, itens_da_guia, sessoes_ate_o_fim_do_mes
from scripts import preparar_pedidos_medicos as programa

ROOT = Path(__file__).resolve().parents[1]
CAT = MedicalOrderCatalog.load(ROOT / "tenants/nova-gesta/medical_orders.json")
ESPECIALIDADE = {"fisioterapia": "Fisioterapeuta geral", "fonoaudiologia": "Fonoaudióloga", "psicologia": "Psicóloga"}


def sessao(aid: str, dia: date, conv: str = "INAS - GDF", pid: str = "7", area: str = "fisioterapia", **mais) -> dict:
    return {
        "appointment_id": aid, "date": dia.isoformat(), "time": "08:30", "appointment_type": "Consulta Semanal",
        "patient": {"id": pid, "name": "Paciente Teste", "cpf": "529.982.247-25", "phone": ""},
        "professional": {"name": "FISIO TESTE", "specialty": ESPECIALIDADE[area]}, "insurance": {"name": conv}, **mais,
    }


class Agenda:
    """`antes`: os atendimentos já finalizados da paciente."""

    def __init__(self, sessoes: list[dict], falha: bool = False, antes: list[dict] | None = None) -> None:
        self.sessoes, self.falha = sessoes, falha
        self.antes = [sessao("1", date.today() - timedelta(days=40))] if antes is None else antes

    async def list_appointments_by_patient(self, *, patient_id: str, status: int = 3) -> list[dict]:
        if self.falha:
            raise RuntimeError("iGUT fora do ar")
        return [s for s in (self.sessoes if status == 3 else self.antes) if s["patient"]["id"] == patient_id]


def mes_que_vem(dia: int) -> date:
    d = date.today().replace(day=1) + timedelta(days=32)
    return d.replace(day=dia)


@pytest.mark.parametrize(("primeira", "quantas"), [
    ((2027, 1, 1), 5), ((2027, 1, 4), 4), ((2027, 2, 1), 4), ((2027, 2, 8), 3), ((2027, 1, 15), 3), ((2027, 1, 22), 2), ((2027, 1, 30), 1),
])
def test_uma_sessao_por_semana_ate_o_fim_do_mes(primeira, quantas) -> None:
    """Mês de 5 semanas, na 1ª: 5. De 4, na 1ª: 4; na 2ª: 3. De 5, na 3ª: 3, ou 2 se a primeira sessão for na semana seguinte."""
    assert sessoes_ate_o_fim_do_mes(date(*primeira)) == quantas


@pytest.mark.parametrize(("area", "codigos"), [("fisioterapia", ["50000179", "20103131"]), ("fonoaudiologia", ["50000616"]), ("psicologia", ["50000470"])])
async def test_gdf_a_guia_do_mes_vai_com_a_primeira_sessao(area, codigos) -> None:
    dias = [mes_que_vem(7), mes_que_vem(14), mes_que_vem(27)]
    sessoes = [sessao(str(900 + n), d, area=area) for n, d in enumerate(dias)]
    planos = [CAT.plan(s) for s in sessoes]
    assert all(p.decisao == PREPARAR for p in planos), [p.motivo for p in planos]
    await programa.monthly_packages(Agenda(sessoes, antes=[sessao("1", date.today() - timedelta(days=40), area=area)]), CAT, planos)
    primeira, *outras = planos
    pacote = primeira.appointment["pacote_mensal"]
    esperado = sessoes_ate_o_fim_do_mes(dias[0])  # as que cabem no mês, e não só as que já estão na agenda
    assert (pacote["mes"], pacote["sessoes"], pacote["codigo_da_sessao"]) == (dias[0].isoformat()[:7], esperado, codigos[0])
    assert primeira.decisao == PREPARAR and primeira.codigos == codigos
    for p in outras:  # nunca uma guia por sessão
        assert p.decisao == PULAR and "pacote_mensal" not in p.appointment
        assert f"pedida com a sessão de {dias[0]:%d/%m}" in p.appointment["coberto_por"]


@pytest.mark.parametrize("area", list(ESPECIALIDADE))
async def test_gdf_paciente_nova_a_primeira_vez_e_consulta(area) -> None:
    sessoes = [sessao("901", mes_que_vem(5), area=area), sessao("902", mes_que_vem(12), area=area)]
    outra_area = next(a for a in ESPECIALIDADE if a != area)
    planos = [CAT.plan(s) for s in sessoes]
    await programa.monthly_packages(Agenda(sessoes, antes=[sessao("1", date.today() - timedelta(days=9), area=outra_area)]), CAT, planos)
    primeira, segunda = planos
    # Códigos das primeiras guias de 2026 no portal do GDF (Lucas, 30/12/2026: "procurar esse código em agendamentos antigos").
    codigo = {"fisioterapia": "50000144", "fonoaudiologia": "50000586", "psicologia": "50000462"}[primeira.regras[0]]
    assert primeira.decisao == PREPARAR and primeira.codigos == [codigo] and "primeira vez" in " ".join(primeira.avisos)
    assert segunda.decisao == PULAR and "depois da primeira consulta" in segunda.appointment["coberto_por"]
    assert not any("pacote_mensal" in p.appointment for p in planos)


async def test_quem_faltou_na_primeira_consulta_continua_paciente_nova() -> None:
    sessoes = [sessao("901", mes_que_vem(5))]
    planos = [CAT.plan(s) for s in sessoes]
    faltou = sessao("1", date.today() - timedelta(days=9), confirmed_status="Faltou")
    await programa.monthly_packages(Agenda(sessoes, antes=[faltou]), CAT, planos)
    assert planos[0].decisao == PREPARAR and planos[0].codigos == ["50000144"]


async def test_sem_o_codigo_da_primeira_consulta_fica_com_uma_pessoa(monkeypatch) -> None:
    for pack in CAT.data["pacotes_mensais"]:
        monkeypatch.delitem(pack, "primeira_vez", raising=False)
    planos = [CAT.plan(sessao("901", mes_que_vem(5)))]
    await programa.monthly_packages(Agenda([planos[0].appointment], antes=[]), CAT, planos)
    assert planos[0].decisao == CONFERIR and "primeira vez" in planos[0].motivo and "Não sei o código" in planos[0].motivo


async def test_gdf_mais_de_uma_sessao_por_semana_vira_pergunta() -> None:
    sessoes = [sessao(str(900 + d), mes_que_vem(d)) for d in (15, 17, 19, 22, 24)]
    planos = [CAT.plan(s) for s in sessoes]
    await programa.monthly_packages(Agenda(sessoes), CAT, planos)
    assert planos[0].decisao == CONFERIR and "a agenda tem 5 sessões" in planos[0].motivo and "Diga quantas pedir" in planos[0].motivo


async def test_sessao_que_ja_passou_nao_segura_a_guia_do_mes() -> None:
    """Se a primeira sessão do mês já passou, a guia vai com a próxima (o GDF mostra se a equipe já pediu)."""
    ontem, hoje = date.today() - timedelta(days=1), date.today()
    if ontem.month != hoje.month:
        ontem = hoje  # dia 1: não há sessão anterior no mês
    sessoes = [sessao("801", ontem), sessao("802", hoje)]
    planos = [CAT.plan(s) for s in sessoes]
    await programa.monthly_packages(Agenda(sessoes), CAT, planos)
    com_guia = [p for p in planos if p.appointment.get("pacote_mensal")]
    assert [p.appointment["appointment_id"] for p in com_guia] == ["802" if ontem != hoje else "801"]


async def test_outro_convenio_e_agenda_fora_do_ar() -> None:
    outro = [sessao("701", mes_que_vem(5), conv="POSTAL SAUDE (ECT)")]
    planos = [CAT.plan(s) for s in outro]
    await programa.monthly_packages(Agenda(outro), CAT, planos)
    assert "pacote_mensal" not in planos[0].appointment and "coberto_por" not in planos[0].appointment  # só no GDF
    gdf = [sessao("702", mes_que_vem(5))]
    planos = [CAT.plan(s) for s in gdf]
    await programa.monthly_packages(Agenda(gdf, falha=True), CAT, planos)
    assert planos[0].decisao == CONFERIR and "não consegui ler as sessões" in planos[0].motivo  # nunca uma guia por sessão


# ------------------------------------------------------------------ Saúde Caixa: segue a última guia


def pdf(*itens: tuple[str, str, int, int]) -> bytes:
    """Um PDF com o texto que as guias do Saúde Caixa têm."""
    linhas = ["27 - QT.SOLICIT. 28 - QT.AUTORIZ."] + [f"22 {c} {nome} {a} {b}" for c, nome, a, b in itens] + ["DADOS DO CONTRATADO EXECUTANTE"]
    texto = " ".join(f"BT /F1 9 Tf 20 {700 - 14 * n} Td ({t}) Tj ET" for n, t in enumerate(linhas))
    partes = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
              b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
              b"<< /Length %d >>\nstream\n%s\nendstream" % (len(texto), texto.encode("latin-1")), b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, onde = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for n, p in enumerate(partes, 1):
        onde.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (n, p))
    xref = out.tell()
    out.write(b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in onde) + b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % xref)
    return out.getvalue()


class Arquivos:
    def __init__(self, *arquivos: tuple[date, str, bytes]) -> None:
        self.arquivos = arquivos

    async def files(self, _id: str) -> list[tuple[str, str]]:
        return [(f"{d:%d/%m/%Y} {nome}", f"/integracaos/s3/arquivo/{n}.pdf") for n, (d, nome, _) in enumerate(self.arquivos)]

    async def file(self, url: str) -> str:
        return base64.b64encode(self.arquivos[int(url.rsplit("/", 1)[1].split(".")[0])][2]).decode()


FISIO = pdf(("5.00.00.144", "CONSULTA AMBULATORIAL EM FISIOTERAPIA", 1, 1), ("2.02.03.020", "ELETROESTIMULACAO DO ASSOALHO PELVICO", 5, 5))


async def seguir(sessoes: list[dict], arquivos: Arquivos | None, antes: list[dict]) -> list:
    planos = [CAT.plan(s) for s in sessoes]
    assert all(p.decisao == PREPARAR for p in planos), [p.motivo for p in planos]
    await programa.monthly_packages(Agenda(sessoes, antes=antes), CAT, planos)
    assert not any("pacote_mensal" in p.appointment for p in planos)  # a regra do GDF não vale aqui
    await programa.follow_last_guides(Agenda(sessoes, antes=antes), CAT, planos, arquivos)
    return planos


async def test_caixa_segue_a_ultima_guia_com_os_mesmos_codigos_e_quantidades() -> None:
    """02/12/2026: 50000144 x1 + 20203020 x5, na mesma guia. Acabaram as 5 sessões: vai uma igual."""
    inicio = date.today() - timedelta(days=40)
    antes = [sessao(str(n), inicio + timedelta(days=7 * n), conv="SAUDE CAIXA") for n in range(5)]
    sessoes = [sessao(str(900 + n), date.today() + timedelta(days=7 * (n + 1)), conv="SAUDE CAIXA") for n in range(3)]
    velha = pdf(("8.60.10.360", "OUTRO CODIGO", 4, 4))
    primeira, segunda, terceira = await seguir(sessoes, Arquivos((inicio - timedelta(days=60), "AUT FISIO", velha), (inicio, f"AUT FISIO - DRA FULANA ({inicio:%d/%m})", FISIO)), antes)
    assert primeira.decisao == PREPARAR and primeira.codigos == ["20203020", "50000144"]
    assert primeira.appointment["como_a_ultima"]["codigos"] == {"20203020": 5, "50000144": 1}
    assert {"20203020 x5", "50000144 x1"} <= set(approved_content(primeira)["codigos"])  # o médico aprova com a quantidade
    for p in (segunda, terceira):
        assert p.decisao == PULAR and f"pedida com a sessão de {sessoes[0]['date'][8:]}/{sessoes[0]['date'][5:7]}" in p.appointment["coberto_por"]


async def test_caixa_enquanto_a_ultima_guia_tem_sessoes_nao_pede_outra() -> None:
    inicio = date.today() - timedelta(days=10)
    antes = [sessao("1", inicio, conv="SAUDE CAIXA")]
    sessoes = [sessao("901", date.today() + timedelta(days=3), conv="SAUDE CAIXA")]
    dez = pdf(("5.00.00.233", "ATENDIMENTO FISIOTERAPEUTICO AMBULATORIAL", 10, 10))
    [p] = await seguir(sessoes, Arquivos((inicio, "AUT FISIO", dez)), antes)
    assert p.decisao == PULAR and "tem 10 sessões" in p.motivo and "é a 2ª dela" in p.motivo and "Não peço outra" in p.motivo


@pytest.mark.parametrize(("area", "codigos"), [
    ("fisioterapia", {"50000144": 1, "20203020": 4}), ("fonoaudiologia", {"50000616": 4}), ("psicologia", None),
])
async def test_caixa_sem_guia_anterior_vai_como_a_equipe_pede_a_primeira(area, codigos) -> None:
    """Guias da equipe de nov. e dez/2026: fisio 50000144 x1 + 20203020 x4; fono 50000616 x4. Psicologia não tem caso novo: uma pessoa."""
    sessoes = [sessao(str(900 + n), mes_que_vem(1) + timedelta(days=7 * n), conv="SAUDE CAIXA", area=area) for n in range(5)]
    outra = {"fisioterapia": "AUT FONO", "fonoaudiologia": "AUT PSICOLOGIA", "psicologia": "AUT FISIO"}[area]
    planos = await seguir(sessoes, Arquivos((date.today(), outra, FISIO)), [])
    if codigos is None:
        assert all(p.decisao == CONFERIR and "não achei uma guia anterior" in p.motivo for p in planos)
        return
    primeira, *meio, quinta = planos
    for p in (primeira, quinta):  # a 5ª sessão passa das 4 da guia: outra igual
        assert p.decisao == PREPARAR and p.appointment["como_a_ultima"] == {"guia": "", "codigos": codigos} and set(p.codigos) == set(codigos)
        assert {f"{c} x{n}" for c, n in codigos.items()} <= set(approved_content(p)["codigos"])  # o médico aprova com a quantidade
        assert any("Primeira guia" in w for w in p.avisos)
    assert all(p.decisao == PULAR and "pedida com a sessão de" in p.appointment["coberto_por"] for p in meio)


async def test_caixa_sem_o_igut_aberto_nao_adivinha() -> None:
    [p] = await seguir([sessao("901", mes_que_vem(5), conv="SAUDE CAIXA")], None, [])
    assert p.decisao == CONFERIR and "o iGUT precisa estar aberto" in p.motivo


def test_itens_da_guia_nos_dois_convenios() -> None:
    caixa = "22 5.00.00.616 SESSAO INDIVIDUAL AMBULATORIAL DE FONOAUDIOLOGIA / TERAPIA 5 4 22 3.16.02.215 LASER 5 0 DADOS"
    gdf = "PROCEDIMENTOS 50000179 SESSAO AMBULATORIAL EM FISIOTERAPIA 4 4 PROCEDIMENTOS 20103131 BIOFEEDBACK COM EMG 4 4 38311"
    assert itens_da_guia(caixa) == {"50000616": 4}  # vale o que foi autorizado; o que não foi fica de fora
    assert itens_da_guia(gdf) == {"50000179": 4, "20103131": 4}


def test_guia_vencida_nao_cobre_sessao_nova() -> None:
    hoje = date(2027, 1, 4)
    ultima = UltimaGuia("95700000", date(2026, 9, 1), (("50000233", 10),), validade=date(2026, 12, 30))
    assert guia_de_cada_sessao([("a", date(2026, 9, 8)), ("b", date(2027, 1, 5))], ultima, hoje) == {"a": ("ultima", date(2026, 9, 1), 1), "b": ("nova", date(2027, 1, 5), 1)}
