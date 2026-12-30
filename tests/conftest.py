"""Os testes nunca leem o .env verdadeiro.

Com ele, gravariam pacientes fictícios no Drive da clínica e mandariam alertas falsos no grupo. Nem usam o banco de verdade.
Este arquivo é lido antes de qualquer teste, e quem importa `load_dotenv` depois recebe esta versão.
"""
import os
import tempfile

import dotenv
from playwright.async_api import BrowserType as _BrowserType

dotenv.load_dotenv = lambda *args, **kwargs: False

# Importar core.api.app já monta o painel com o banco padrão, e abrir o painel marca como "interrompida" a execução que
# estiver rodando. Sem isto, rodar os testes mexia no banco de verdade com a automação trabalhando (29/12/2026).
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="testes-clinica-"), "testes.db")

# O painel liga IGUT_CDP_URL ao Chrome de verdade (porta 9223) quando roda uma lista, e a variável ficava valendo para os
# testes seguintes: eles abriam abas no iGUT do Lucas (29/12/2026). Vazia, o setdefault do painel não a troca; e, se algum
# teste ainda tentar essa porta, ele falha em vez de encostar no iGUT.
os.environ["IGUT_CDP_URL"] = ""
_conectar = _BrowserType.connect_over_cdp


async def _so_navegador_de_teste(self, endpoint_url, *args, **kwargs):
    if ":9223" in str(endpoint_url):
        raise AssertionError("Teste tentou usar o Chrome do iGUT de verdade (porta 9223).")
    return await _conectar(self, endpoint_url, *args, **kwargs)


_BrowserType.connect_over_cdp = _so_navegador_de_teste
