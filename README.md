# 🏥 AEGIS Clinic Automation (`clinic-automation`)

> **Plataforma autônoma multi-setorial e multi-clínica da AEGIS Tecnologia** baseada em **Hermes Agent + Playwright Workers + Auditoria Anti-Glosa Multimodal**, integrada de forma **100% desacoplada** ao **AGS CRM**, **Google Drive** e **iGUT Clínicas**.

---

## 🎯 Propósito do Projeto

Automatizar rotinas operacionais complexas de clínicas médicas que hoje consomem horas diárias de trabalho manual — começando pela **Fase 1: Emissão Automática de Guias de Convênios (TISS / SP-SADT) + Auditoria Anti-Glosa + Fechamento no Prontuário iGUT** na **Clínica Nova Gesta**, mas desenhada desde o Dia 1 no padrão **`Core Reutilizável + Tenant Packs`** para replicação rápida em novas clínicas clientes.

```mermaid
flowchart LR
    PAC["👩 Paciente\n(WhatsApp)"] --> CRM["🤖 AGS CRM\nAtendimento IA +\nVision/OCR de Docs"]
    CRM -->|"Espelha docs +\nficha_paciente.json"| DRIVE["📂 Google Drive\nDossiê Vivo\npor Paciente"]
    CRM -.->|"Webhook leve"| AUTO["🪽 clinic-automation\nHermes Agent +\nAuditor Anti-Glosa +\nPlaywright Workers"]
    DRIVE <-->|"Lê docs / Salva PDF guia"| AUTO
    IGUT["🏥 iGUT Clínicas\nAgenda + Guias +\nArquivos"] <-->|"API REST + Worker Web"| AUTO
    AUTO <-->|"6 Motores = 9 Portais"| PORTAIS["🌐 Portais de Convênios\nGDF, Caixa, Postal, Amil,\nAMHP/Conecta, TJDFT, PF, TST"]
    AUTO <-->|"Alertas Anti-Glosa,\n2FA e Comandos"| GRUPO["💬 Grupo + DMs\nWhatsApp / Telegram\n(Recepção & Faturamento)"]
```

---

## ▶️ Começar pelo painel

Para a equipe da clínica, o sistema se usa pelo **Painel de guias**, que abre no navegador deste computador:

1. **Computador novo, só com o link:** baixe o ZIP desta versão em https://github.com/Gutobiel/Clinic-Automation/archive/refs/heads/feat/pedido-medico-igut-v2.zip, extraia e dê dois cliques em `INICIAR_PAINEL.bat`. Na primeira vez ele instala tudo (inclusive o Python, se faltar) e pergunta os acessos da clínica, que nunca vão para o GitHub. Passo a passo no [guia de instalação](docs/09-instalacao-em-outro-computador.md).
2. Depois, abra sempre pelo `INICIAR_PAINEL.bat` (ou rode `CRIAR_ATALHO_PAINEL.bat` uma vez e use o atalho **Painel de guias**). Para trocar uma senha: `CONFIGURAR_ACESSOS.bat`.
3. Siga o [manual do painel](docs/08-painel-operacional.md): carregar a lista do dia, o médico aprova, iniciar, acompanhar, resolver problemas.

O painel usa a mesma automação e o mesmo banco que a API (`/api/v1/jobs`, `/api/v1/summary`). Abre só em `127.0.0.1` e exige senha (perfis médico e equipe).

---

## 👩‍💻 Para quem desenvolve: pedido médico + painel (dez/2026)

**O que entrou.** O pedido médico no iGUT agora segue o passo a passo oficial da equipe, com a aba **Exames** e também a aba **Relatório** (nutrição, fono, fisio e psicologia), que a versão anterior não fazia. Ele está ligado ao resto do fluxo:

agenda no iGUT → pedido médico assinado → PDF conferido → Drive (`03_Pedidos_Medicos`) → guia no GDF → PDF da guia no Drive → número, status e PDF no iGUT.

Também há um **painel no navegador** para a equipe operar tudo sem terminal.

**O que já foi provado no sistema real (GDF + iGUT):**
- Uma consulta foi autorizada de ponta a ponta: guia autorizada, PDF no Drive, número, status e PDF anexados no atendimento do iGUT.
- Uma paciente com triagem, consulta e coleta recebeu 3 guias, como a equipe faz.
- Testes reais na aba Relatório acharam 2 erros de tela e 1 risco de pedido repetido, todos corrigidos e cobertos por teste.
- **Ainda não provado no real:** um pedido **novo** assinado seguido da guia. Não havia caso do GDF disponível. É o próximo teste.

**Onde mexer:**

| Arquivo | Papel |
| :--- | :--- |
| `tenants/nova-gesta/medical_orders.json` | Regras: o que cada agendamento pede, grupos, exames, CIDs, modelos de relatório |
| `core/domain/medical_order_catalog.py` | Decide o que pedir (ou manda para uma pessoa) |
| `core/connectors/igut_orders.py` | Preenche o pedido no iGUT (Exames e Relatório) |
| `core/connectors/igut_order_pdf.py` | Confere o PDF assinado (paciente, CPF, exame, CID, assinatura) |
| `core/connectors/maida_gdf.py` | Guia no portal do GDF (consulta e SP/SADT com pedido) |
| `core/connectors/igut_web.py` / `igut_records.py` | Fechamento no iGUT e leitura de códigos e guias |
| `scripts/preparar_pedidos_medicos.py` | Comando único: lista do dia → pedido → guia |
| `core/api/painel.py` + `core/api/painel_static/` | Painel (FastAPI + HTML/JS/CSS sem framework) |
| `core/database/painel_store.py` | Lista do dia, aprovações, problemas e respostas da equipe (SQLite) |
| `tenants/nova-gesta/perguntas_equipe.json` | Perguntas em aberto para a clínica, mostradas na aba **Perguntas** |

**Rodar e testar:**

```powershell
0_INSTALAR_AMBIENTE.bat                         # cria o .venv (o INICIAR_PAINEL.bat chama sozinho quando precisa)
CONFIGURAR_ACESSOS.bat                          # cria ou troca os acessos da clínica (tenants\nova-gesta\.env)
.\.venv\Scripts\python.exe -m pytest -q        # suíte completa (cerca de 400 testes; usa uma réplica das telas do iGUT e um portal fictício)
INICIAR_PAINEL.bat                              # painel em http://127.0.0.1:8765/painel
.\.venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --data 05/01/2027   # só lista, não grava nada
```

O passo a passo de uso do painel está em [docs/08](docs/08-painel-operacional.md), e o do pedido médico em [docs/07](docs/07-pedido-medico-no-igut.md).

**Regras que o código protege (não afrouxar):**
1. O programa só salva o pedido (que assina com o certificado do médico) se o médico aprovou a lista do dia no painel ou na linha de comando.
2. Nome, CPF, convênio, carteirinha, código, CID ou profissional diferentes fazem o programa parar e abrir um problema. Ele nunca escolhe uma opção "parecida".
3. Não pede guia de novo se já existe uma válida, em análise ou enviada. Envio interrompido: procura no portal antes de reenviar.
4. Nunca inventa CID, exame ou código: na dúvida, o caso vai para uma pessoa ou vira pergunta para a equipe.
5. Nunca emite atestado, liberação ou relatório de viagem ou trabalho.
6. Nada de `.env`, senhas, PDFs, prints ou dados de pacientes no Git. O repositório é público.

**Pendências conhecidas:** o teste real de um pedido novo com guia; as respostas da equipe na aba Perguntas (que viram regra); triagem e preventivo automáticos nos outros convênios; lançar sozinho no iGUT o número da segunda guia do COMBO; outros portais além do GDF; e execução em horário automático.

---

## 📚 Mapa da Documentação Arquitetural

| Documento | O que você encontra lá |
| :--- | :--- |
| **[01 — Arquitetura e Matriz "O que faz o quê"](docs/01-arquitetura-e-responsabilidades.md)** | Topologia completa do ecossistema, fronteiras claras de responsabilidade entre **AGS CRM**, **Google Drive**, **iGUT**, **Hermes Agent**, **Playwright Workers** e **Equipe Humana**, além da infraestrutura da VPS Hostinger. |
| **[02 — Fluxos Operacionais e Diagramas](docs/02-fluxos-e-diagramas.md)** | Diagramas de sequência, fluxograma ponta a ponta da emissão de guias com barreira Anti-Glosa, máquina de estados dos jobs (`GuideJob`) e fluxos de interação no Grupo/DM WhatsApp & Telegram. |
| **[03 — Contrato Google Drive ⇄ AGS CRM ⇄ Hermes](docs/03-contrato-google-drive-e-crm.md)** | Estrutura oficial de pastas por paciente no Google Drive, schema completo do `ficha_paciente.json`, contrato de webhooks assíncronos e estratégia multi-tenant de autenticação Google (Service Account / OAuth). |
| **[04 — Catálogo dos 6 Motores = 9 Portais + iGUT](docs/04-catalogo-motores-e-portais.md)** | Blueprint técnico dos 9 portais mapeados da Nova Gesta, tabela de códigos por operadora, regras anti-bloqueio (AMHP) e ritual obrigatório de fechamento em 3 passos no iGUT. |
| **[05 — Estrutura do Repositório e Roadmap](docs/05-estrutura-repo-e-roadmap.md)** | Organização de código (`core/` + `tenants/`), stack tecnológica e plano de execução sprint a sprint (da integração Drive no AGS CRM até a operação autônoma). |
| **[06 — Decupagem do Vídeo e Fluxo dos Portais](docs/06-decupsagem-video-e-portais.md)** | Linha do tempo do vídeo operacional, fluxo Saúde Caixa clique a clique, ritual de fechamento no iGUT, regra de pedido médico e lacunas para calibração dos seletores. |
| **[07 — Pedido Médico no iGUT](docs/07-pedido-medico-no-igut.md)** | Como usar o preparo de pedidos, o que cada agendamento pede, quando o sistema para, como o PDF assinado chega à autorização e as perguntas em aberto para a clínica. |
| **[08 — Painel de guias (manual da equipe)](docs/08-painel-operacional.md)** | Abrir, entrar, rotina do dia, botões (iniciar, pausar, retomar, parar), indicadores, problemas e como a lista é percorrida em massa. |
| **[09 — Instalar em outro computador](docs/09-instalacao-em-outro-computador.md)** | Computador novo só com o link do GitHub: download, instalação automática, acessos da clínica (arquivo ou digitados), modo demonstração, atualização e solução de problemas. |

---

## 🧱 Princípios Inegociáveis da Arquitetura

1. **Desacoplamento Total do AGS CRM**: O `clinic-automation` roda em servidor próprio (**VPS Hostinger Ubuntu 24.04 — Datacenter Brasil**) e conversa com o AGS CRM apenas via **Google Drive compartilhado** e **Webhooks/REST**. Uma falha em portal de convênio jamais afeta o WhatsApp de atendimento da clínica.
2. **IA Operando o Navegador + Monitoramento Contínuo de Aprovação**:
   - **Browser AI Agent (`core/agent/browser_ai_agent.py`)** = observa a página em tempo real (DOM + texto + HUD visual), decide cada clique/preenchimento/upload (via OpenAI GPT-4o, Gemini Flash ou planejador semântico local), submete a guia e **permanece acompanhando** o status `EM ANÁLISE` até sair `AUTORIZADA` (baixando o PDF) ou `NEGADA`.
   - **Guardrails Rígidos** = nunca clica em *"Esqueci minha senha"* e pausa imediatamente (`AWAITING_HUMAN_2FA`) caso surja CAPTCHA ou 2FA.
3. **Barreira Anti-Glosa Antes de Abrir Qualquer Portal**: Carteirinha vencida, pedido sem assinatura/carimbo/CRM ou exame sem código TUSS trava a emissão **antes** de bater no portal e dispara alerta imediato no grupo da clínica.
4. **Replicabilidade Multi-Clínica (`Core + Tenant Pack`)**: Os conectores, auditor Anti-Glosa e o agente IA de navegador pertencem ao `core/`. Cada nova clínica adiciona apenas seu diretório em `tenants/<clinica>/` com constantes, portais, tabela TUSS/médicos e credenciais isoladas.
5. **Zero Segredos no Git**: Senhas de portais, JSONs de Service Account e cookies de sessão (`storage_state/`) nunca são versionados (protegidos por `.gitignore` e `.env` com permissão `chmod 600` na VPS).

---

## 🚀 Como Rodar Localmente (Sprint 1)

```powershell
# 1. Instalar dependências e Chromium (dentro do .venv)
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium

# 2. Rodar toda a suíte automatizada (inclui teste E2E real no Chromium!)
.\.venv\Scripts\python.exe -m pytest -v

# 3. Subir a API FastAPI + Portal Simulador TISS (/mock-portal)
.\.venv\Scripts\uvicorn.exe core.api.app:app --reload --port 8000

# 4. Assistir a demonstração VISUAL AO VIVO na tela (IA clicando, preenchendo e aguardando aprovação!)
.\.venv\Scripts\python.exe scripts\demo_visual_guia.py --delay 6 --outcome authorized
```
