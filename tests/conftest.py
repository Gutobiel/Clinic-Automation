"""Os testes nunca leem o .env verdadeiro.

Com ele, gravariam pacientes fictícios no Drive da clínica e mandariam alertas falsos no grupo. Nem usam o banco de verdade.
Este arquivo é lido antes de qualquer teste, e quem importa `load_dotenv` depois recebe esta versão.
"""
import os
import tempfile

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

# Importar core.api.app já monta o painel com o banco padrão, e abrir o painel marca como "interrompida" a execução que
# estiver rodando. Sem isto, rodar os testes mexia no banco de verdade com a automação trabalhando (29/12/2026).
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="testes-clinica-"), "testes.db")
