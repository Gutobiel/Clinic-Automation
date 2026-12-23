"""Os testes nunca leem o .env verdadeiro.

Com ele, gravariam pacientes fictícios no Drive da clínica e mandariam alertas falsos no grupo.
Este arquivo é lido antes de qualquer teste, e quem importa `load_dotenv` depois recebe esta versão.
"""
import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False
