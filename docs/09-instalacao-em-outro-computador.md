# 09 — Instalar o sistema em outro computador

Para quem vai preparar um computador novo da clínica. Não é preciso saber programação; siga a ordem.

## O que o computador precisa

- Windows 10 ou 11, com internet.
- **Python 3.11 ou mais novo**: baixe em https://www.python.org/downloads/ e, na instalação, marque **"Add python.exe to PATH"**.
- **Google Chrome**: o iGUT e o pedido médico abrem nele.
- Acesso aos mesmos logins da clínica (iGUT do médico, Google Drive e portais dos convênios).

## 1. Baixar o sistema do GitHub

O código está no GitHub da AEGIS. **O GitHub não tem senhas nem dados de pacientes**: eles ficam só no arquivo `.env` e na pasta `data`, que nunca são enviados.

Endereço: **https://github.com/Gutobiel/Clinic-Automation**. A versão com o pedido médico, o painel, o GDF e o Saúde Caixa está na ramificação **`feat/pedido-medico-igut-v2`** (ainda não está na `main`).

- **Sem Git** (mais simples): abra https://github.com/Gutobiel/Clinic-Automation/tree/feat/pedido-medico-igut-v2, clique no botão verde **Code > Download ZIP** e extraia a pasta, por exemplo em `C:\NovaGesta\Clinic-Automation` (de preferência um caminho sem acentos).
- **Com Git** (facilita atualizar depois), no PowerShell:

  ```powershell
  git clone https://github.com/Gutobiel/Clinic-Automation.git C:\NovaGesta\Clinic-Automation
  cd C:\NovaGesta\Clinic-Automation
  git checkout feat/pedido-medico-igut-v2
  ```

## 2. Instalar

Dois cliques em `0_INSTALAR_AMBIENTE.bat`. Ele cria o ambiente, instala os programas e o navegador de automação. Leva alguns minutos.

## 3. Copiar a configuração da clínica

O arquivo `tenants\nova-gesta\.env` tem as senhas e chaves. **Não está no GitHub.** Copie-o de um computador que já funciona, por pen drive ou por um meio seguro combinado com a equipe técnica. Não mande por e-mail nem por WhatsApp.

Se for montar do zero, use `tenants\nova-gesta\.env.example` como modelo: ele mostra todos os campos, sem nenhum valor.

## 4. Ligar o Google Drive (uma vez)

Rode `scripts\renovar_google_oauth.bat` e entre com a conta Google da clínica quando o navegador pedir.

## 5. Abrir o painel

1. Rode `CRIAR_ATALHO_PAINEL.bat` uma vez: aparece o atalho **Painel de guias** na área de trabalho.
2. Abra pelo atalho. Na primeira vez, a janela preta pede as senhas do painel (médico e equipe).
3. No painel, clique no selo **iGUT** para abrir o Chrome do iGUT e entre com o login do médico.

Pronto. A rotina do dia está no [manual do painel](08-painel-operacional.md).

## Rodar à mão, sem os atalhos

Os arquivos `.bat` só chamam estes comandos. No PowerShell, dentro da pasta do sistema:

```powershell
cd C:\NovaGesta\Clinic-Automation

# instalar (uma vez, ou depois de atualizar)
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m playwright install chromium

# abrir o painel (deixe esta janela aberta; para fechar o painel, Ctrl+C ou feche a janela)
.venv\Scripts\python.exe -X utf8 scripts\iniciar_painel.py
```

O navegador abre sozinho em **http://127.0.0.1:8765/painel**. Se não abrir, cole esse endereço no Chrome. O painel só abre neste computador (127.0.0.1).

Para ver, sem gravar nada, o que o sistema faria com a agenda de um dia (sem o painel):

```powershell
.venv\Scripts\python.exe -X utf8 scripts\preparar_pedidos_medicos.py --data 15/01/2027 --simular
```

Para rodar os testes automáticos: `.venv\Scripts\python.exe -m pytest -q`.

> O histórico do painel (listas, aprovações, problemas) fica em `data\clinic_automation.db`, **só neste computador**. Outro computador começa com o painel vazio. Só um computador por vez deve apertar **Iniciar**, e o portal do Saúde Caixa aceita uma sessão por vez.

## Atualizar para uma versão nova

1. Feche o painel (feche a janela preta).
2. **Com Git**: na pasta do sistema, `git pull`. **Sem Git**: baixe o ZIP novo e copie por cima, **mantendo** `tenants\nova-gesta\.env` e a pasta `data`.
3. Rode `0_INSTALAR_AMBIENTE.bat` de novo (instala o que tiver mudado) e abra o painel.

## Se algo der errado

| Mensagem | O que fazer |
| :--- | :--- |
| "Faltam programas do sistema" | Rode `0_INSTALAR_AMBIENTE.bat`. |
| "Falta o arquivo de configuração" | Copie o `.env` para `tenants\nova-gesta` (passo 3). |
| "A porta 8765 está ocupada" | Feche o outro programa ou defina `PAINEL_PORTA` no `.env`. |
| Selo "iGUT: entrar" | Entre no iGUT com o login do médico, na janela do Chrome que o painel abriu. |
| "Falta o login do portal" | O `.env` não tem o login daquele convênio. |
