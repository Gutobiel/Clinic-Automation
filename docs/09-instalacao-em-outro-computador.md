# 09 — Instalar o sistema em outro computador

Para quem vai preparar um computador novo. Não é preciso saber programação: basta o link do GitHub e os acessos da clínica.

## Do que você precisa

- Windows 10 ou 11, com internet.
- **Google Chrome** instalado: o iGUT e o pedido médico abrem nele.
- **Os acessos da clínica.** Por segurança, eles **não ficam no GitHub**. Traga um destes:
  - o arquivo `.env` de um computador que já funciona (é o jeito mais rápido; leve por pen drive, nunca por e-mail ou WhatsApp); **ou**
  - os logins, para digitar na hora: API do iGUT, site do iGUT, GDF Saúde, AMHP (Saúde Caixa) e Google Drive (endereço da pasta da clínica, Client ID e Client Secret do Google).
- O Python não precisa estar instalado. Se faltar, o instalador pergunta se pode instalar sozinho.

## 1. Baixar

Abra este link. O download do ZIP começa sozinho:

**https://github.com/Gutobiel/Clinic-Automation/archive/refs/heads/feat/pedido-medico-igut-v2.zip**

> Use este link, que é o da versão `feat/pedido-medico-igut-v2`. O botão **Download ZIP** da página principal do GitHub baixa a `main`, que ainda não tem o painel.

1. Clique com o botão direito no ZIP baixado > **Propriedades** > marque **Desbloquear** > **OK**. Assim o Windows não reclama de cada atalho.
2. Botão direito no ZIP > **Extrair Tudo...** > escreva `C:\NovaGesta` > **Extrair**. Prefira um caminho curto e sem acentos.
3. Abra a pasta `C:\NovaGesta\Clinic-Automation-feat-pedido-medico-igut-v2`.

## 2. Abrir pela primeira vez

Dois cliques em **`INICIAR_PAINEL.bat`**. Se o Windows mostrar um aviso, clique em **Executar** (ou em **Mais informações > Executar assim mesmo**).

A janela preta faz tudo, nesta ordem:

1. **Instala o sistema.** Leva de 5 a 10 minutos na primeira vez. Se não houver Python, ela pergunta se pode instalar: digite `S` e aperte ENTER.
2. **Pergunta os acessos da clínica** (só na primeira vez):
   - `1` se você trouxe o arquivo `.env`: arraste o arquivo para dentro da janela preta e aperte ENTER;
   - `2` para digitar cada login. As senhas não aparecem enquanto você digita (é normal). ENTER pula um item, e aquela parte fica desligada até alguém completar.
   - A última pergunta é **"Este computador vai trabalhar de verdade?"**. `S` = faz os pedidos e envia as guias quando o médico aprova e alguém clica em Iniciar. `N` = **demonstração**: carrega e confere as listas, mas não grava nem envia nada.
   - Se você digitou o Client ID e o Client Secret do Google, ela oferece autorizar o Drive: o navegador abre, entre com a conta Google da clínica e clique em **Permitir**.
3. **Pede as senhas do painel** (médico e equipe). Crie e anote.
4. **Abre o painel** no navegador, em http://127.0.0.1:8765/painel.

Deixe a janela preta aberta enquanto usa o painel. Para fechar o painel, feche a janela.

Da segunda vez em diante, `INICIAR_PAINEL.bat` só abre o painel.

## 3. Entrar no iGUT

No painel, clique no selo **iGUT** (em cima, à direita). O Chrome do iGUT abre: entre com o login do médico e clique no selo de novo.

Pronto. A rotina do dia está no [manual do painel](08-painel-operacional.md). Para ter o atalho **Painel de guias** na área de trabalho, dê dois cliques em `CRIAR_ATALHO_PAINEL.bat` uma vez.

## Trocar uma senha ou completar um acesso

Feche o painel e dê dois cliques em **`CONFIGURAR_ACESSOS.bat`**. Ele faz as mesmas perguntas; ENTER mantém o que já está. A última pergunta muda o modo (trabalhar de verdade ou demonstração).

Os acessos ficam em `tenants\nova-gesta\.env`, só neste computador. O modelo, sem nenhuma senha, é `tenants\nova-gesta\.env.example`.

## Com Git (para quem desenvolve)

Facilita atualizar depois. No PowerShell:

```powershell
git clone -b feat/pedido-medico-igut-v2 https://github.com/Gutobiel/Clinic-Automation.git C:\NovaGesta\Clinic-Automation
cd C:\NovaGesta\Clinic-Automation
.\INICIAR_PAINEL.bat
```

## Rodar à mão, sem os atalhos

Os arquivos `.bat` só chamam estes comandos. No PowerShell, dentro da pasta do sistema (o Python 3.11 ou mais novo precisa estar instalado):

```powershell
# instalar (uma vez, ou depois de atualizar)
py -3.12 -m venv .venv            # ou: python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m playwright install chromium

# criar ou trocar os acessos da clínica (.env)
.venv\Scripts\python.exe -X utf8 scripts\configurar_clinica.py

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
2. **Com Git**: na pasta do sistema, `git pull`. **Sem Git**: baixe o ZIP novo, extraia numa pasta nova e copie para ela o arquivo `tenants\nova-gesta\.env` e a pasta `data` da pasta antiga.
3. Abra pelo `INICIAR_PAINEL.bat`. Se a lista de programas mudou, ele instala o que falta sozinho.

## Se algo der errado

| Mensagem | O que fazer |
| :--- | :--- |
| "Preciso do Python 3.11 ou mais novo" | Instale o Python 3.12 do python.org, marcando **"Add python.exe to PATH"**, e abra o `INICIAR_PAINEL.bat` de novo. |
| "Não consegui instalar os programas" | Confira a internet e abra o `INICIAR_PAINEL.bat` de novo. |
| "A configuração não foi criada" | Abra de novo e escolha `1` (arquivo) ou `2` (digitar). |
| "Esse arquivo não tem os acessos da clínica" | Você arrastou o modelo `.env.example` ou outro arquivo. Arraste o `.env` de verdade, ou escolha `2`. |
| "Falta o acesso da API do iGUT" e outros avisos de falta | Feche o painel e complete com `CONFIGURAR_ACESSOS.bat`. |
| "A porta 8765 está ocupada" | Feche o outro programa ou defina `PAINEL_PORTA` no `.env`. |
| Selo "iGUT: entrar" | Entre no iGUT com o login do médico, na janela do Chrome que o painel abriu. |
| Selo amarelo "Demonstração" | Este computador não faz pedidos nem envia guias. Para trabalhar de verdade, use `CONFIGURAR_ACESSOS.bat` e responda `S` na última pergunta. |
| "Falta o login do portal" | O `.env` não tem o login daquele convênio: use `CONFIGURAR_ACESSOS.bat`. |
