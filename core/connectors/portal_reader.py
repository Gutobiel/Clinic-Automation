"""Conferência sem gravar: lê no portal do convênio as guias que a paciente já tem e diz o que seria feito. Nunca envia nada.

O GDF é aberto uma vez e o histórico da clínica é lido inteiro, então conferir muitos dias custa quase o mesmo que um. O portal do
Saúde Caixa só aceita uma sessão por vez e leva perto de 1 minuto por paciente: só entra quando for pedido (`portais`); sem ele, a
conferência usa "Códigos e Guia" e "Arquivos e Imagens", e o portal é visto na hora de pedir.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from core.connectors.benner_wes import BennerWesConnector
from core.connectors.igut_orders import OrderPreparationError
from core.connectors.maida_gdf import GUIAS_ANTES_DIAS, MaidaGdfConnector
from core.domain.guide_decision import PESSOA, Decisao

logger = logging.getLogger(__name__)
NOMES = {"gdf_saude": "GDF", "saude_caixa": "Saúde Caixa"}


class LeitorDosPortais:
    def __init__(self, orch: Any, portais: tuple[str, ...] = ("gdf_saude",), headless: bool = True) -> None:
        self.orch, self.portais, self.headless = orch, portais, headless
        self._abertos: dict[str, Any] = {}
        self.falhou: dict[str, str] = {}  # portal -> por que não abriu
        self.escolhidas: list[tuple[str, str]] = []  # (guia, atendimento): guia livre já dada a um atendimento não serve para outro

    def _novo(self, portal: str) -> Any:
        s = self.orch.settings
        login = self.orch._portal_credentials(portal if portal == "gdf_saude" else "amhp")
        kind = MaidaGdfConnector if portal == "gdf_saude" else BennerWesConnector
        return kind(username=login["username"], password=login["password"], headless=self.headless, downloads_dir=s.downloads_dir, screenshots_dir=s.screenshots_dir)

    async def _portal(self, portal: str) -> Any | None:
        if portal not in self.portais or portal in self.falhou:
            return None
        if portal not in self._abertos:
            conector = self._novo(portal)
            try:
                await conector.start()
                await conector.abrir_para_ler((date.today() - timedelta(days=GUIAS_ANTES_DIAS)).isoformat())
            except Exception as exc:  # noqa: BLE001 - sem o portal, a conferência segue com o iGUT e diz isso
                logger.warning("Conferência: o portal %s não abriu: %s", portal, str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
                self.falhou[portal] = str(exc).splitlines()[0]
                await conector.stop()
                return None
            self._abertos[portal] = conector
        return self._abertos[portal]

    async def decidir(self, portal: str, check: Any, *, card_number: str, patient: dict[str, Any], codes: list[str]) -> Decisao | None:
        """A decisão que a execução tomaria com as guias que estão no portal. None: o portal não foi lido."""
        conector = await self._portal(portal)
        if conector is None:
            return None
        try:
            return await conector.olhar(check, card_number=card_number, patient_cpf=str(patient.get("cpf") or ""),
                                        patient_name=str(patient.get("name") or ""), codes=tuple(codes), consulta=check.este.consulta)
        except OrderPreparationError:  # o iGUT é que não respondeu
            raise
        except Exception as exc:  # noqa: BLE001 - uma guia que não abriu impede de decidir: na execução também pararia
            return Decisao(PESSOA, f"Não consegui ler no {NOMES[portal]} as guias desta paciente: {str(exc).splitlines()[0]}")

    async def close(self) -> None:
        for conector in self._abertos.values():
            try:
                await conector.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ao fechar o portal da conferência: %s", exc)
        self._abertos = {}
