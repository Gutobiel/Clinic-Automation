# 06 - Decupagem do vídeo operacional e fluxo dos portais

> **Fonte**: `2026-11-27_16-34-03.mp4` (LogiCapture, 1280x720, 34min48s, 27/11/2026).
> **Objetivo**: transformar a operação manual observada em um roteiro determinístico de cliques, campos e regras para os workers Playwright.
> **Privacidade**: este documento não replica CPF, carteirinha ou telefone completos; os valores abaixo são os que aparecem no vídeo e servem apenas para explicar o fluxo.

---

## 1. O que o vídeo mostra (e o que não mostra)

O vídeo é uma sessão real de faturamento, com troca entre iGUT, WhatsApp, Portal do Associado AMHP e portais de convênio. Ele **não é um tutorial linear de um único portal**.

| Cobertura | Evidência no vídeo |
| :--- | :--- |
| iGUT: login, agenda, consultório, prontuário, guias, arquivos | 00:00-00:03, 00:07-00:08, 00:13-00:16, 00:20-00:21, 00:29-00:33 |
| WhatsApp com paciente (documentos/carteirinha) | 00:05-00:07 |
| AMHP TISS e Portal do Associado AMHP | 00:08:50-00:09:50 |
| **Saúde Caixa (Benner WES) - fluxo completo** | 00:10:25-00:28:30 |
| Plan-Assiste - **somente login** | 00:04:10-00:04:50 |
| Amil - **somente tela inicial/login** | 00:34:40 |
| GDF/INAS, Postal, TJDFT, PF, TST, Benner Conecta | **não aparecem no vídeo** (fluxo vem do catálogo/doc 04) |

**Conclusão importante**: o vídeo permite reproduzir com precisão o fluxo **Saúde Caixa** e o **ritual de fechamento no iGUT**. Para os demais convênios, o vídeo confirma o padrão (login → beneficiário → especialidade/procedimento → guia → validação), mas os seletores exatos precisam de uma captura ao vivo (DOM/trace) de cada portal.

---

## 2. Linha do tempo decupada

| Tempo | Tela / ação observada |
| :--- | :--- |
| 00:00:00 | iGUT aberto na agenda semanal (usuário `lucas.santos`). |
| 00:00:20 | Tela de login do iGUT. |
| 00:00:30 | Tentativa de login com falha ("Falha no Login"). |
| 00:01:05 | Login corrigido e carregado. |
| 00:01:20 | iGUT "Solicitações e Senhas": lista com botões laranja (aguardando) e verdes (autorizado). |
| 00:03:30 | Agenda do dia 01/12/2026. Paciente Cristiane de Souza Melo, convênio Plan-Assiste (MPU), 10:00. |
| 00:04:10 | Portal Plan-Assiste (Autorizador Web) aberto; página de login. |
| 00:04:30 | Popup do portal abre, mas fica em branco. |
| 00:05:00 | Operador migra para o WhatsApp e conversa com a paciente (documentos). |
| 00:07:20 | Volta ao iGUT: ficha do agendamento. |
| 00:07:40 | Lista de solicitações/senhas. |
| 00:07:50 | Detalhe do agendamento + visualização da carteirinha. |
| 00:08:00 | Carteirinha Plan-Assiste (matrícula, validade, titular). |
| 00:08:50 | **AMHP TISS** (`amhptiss.amhp.com.br/Default.aspx`): dashboard, menus Atendentes, Consultório, Ferramentas, Perfil, Token. |
| 00:09:12 | **Portal do Associado AMHP** (`portal.amhp.com.br/inicio`). |
| 00:09:52 | Faturamento > Convênios > **SAÚDE CAIXA**: cartões AUTORIZAÇÕES, MATERIAIS/OPME, INFORMATIVOS, CÓDIGOS PRÓPRIOS, LINKS, TRATAMENTOS SERIADOS, TISS. |
| 00:10:25 | **Benner WES Saúde Caixa** (`credenciadosaude.caixa.gov.br/pagemain.aspx`): menu SP-SADT, Internações, Odontológica, Pesquisa, Relatórios, Elegibilidade, Logoff. |
| 00:10:40 | Formulário "Guia de solicitação SADT" aberto e vazio. |
| 00:11:10 | Carteirinha Saúde Caixa da paciente (frente/verso). |
| 00:12:30 | Campo **Beneficiário** preenchido com o **CPF sem pontuação**; o portal resolve o nome. |
| 00:13:35 | iGUT: ficha da paciente com convênio SAUDE CAIXA, token/carteirinha, validade, status "Em Análise" e botão **Códigos e Guia**. |
| 00:14:00 | Portal do Associado > Saúde Caixa > AUTORIZAÇÕES: aviso para usar **número da carteirinha** e conferir o nome completo; botão **Entrar no portal**. |
| 00:15:00 | Popup "Pesquisar" do Benner WES com tipos de solicitação: Consulta (4), Exames (23), Outras Terapias (2), Terapia Renal (15), Procedimentos (2), Quimioterapia (8), Radioterapia (9), Tomografia (1), Ressonância (1), Terapia Renal Substitutiva (10). |
| 00:15:45 | Cabeçalho SADT preenchido: Beneficiário RAQUEL..., Prestadores AMHPDF, Endereço ASA SUL, Indicadores TISS. |
| 00:16:25 | iGUT "Guias e Códigos" de uma guia anterior: Nº 478, Nº Guia Operadora 93327430, carteirinha, validade, códigos 50000560 / 20101090 / 20101104. |
| 00:17:00 | Aba **Inserir eventos**: Data de Atendimento, Evento, Quantidade, Item de custo, Código tabela, Situação. |
| 00:19:00 | Lista **Eventos Solicitados** com 3 itens, todos "Não validado". |
| 00:20:25 | iGUT Prontuário: tabela de guias (Nº Guia, Data, Baixa, Nº Fiscal, Lote, Médico, Convênio, Unidade, Tipo). |
| 00:21:25 | PDF **Pedido Médico** do iGUT (nutrição + avaliações, CID, CRM). |
| 00:22:00 | **Anexar Arquivos** no portal: Tipo do documento = SOLICITAÇÃO MÉDICA, arquivo até 3 MB, Responsável AMHPDF. |
| 00:25:30 | SADT com os eventos e situação "Não validado"; seções de anexos (quimioterapia, radioterapia, OPME). |
| 00:26:45 | Impressão da **Guia SP/SADT** no Firefox (salvar como `report.pdf`). |
| 00:27:40 | iGUT "Guias e Códigos" novamente (conferência dos códigos). |
| 00:28:30 | PDF final da Guia SP/SADT: Nº Guia no prestador/operadora **94200520**, senha **942005201**, validade **27/03/2027**, 3 procedimentos. |
| 00:29:55 | iGUT "Enviar arquivo": caminho do PDF, Nome do documento "AUT", Tipo, Data, Observação, botão **Indicar Documento**. |
| 00:30:50 | Anexo do PDF com nome "AUT CONSULTA JULIANA 01/12" e data 01/12/2026. |
| 00:31:15 | Lista de arquivos do paciente: "AUT CONSULTA - DRA MARCOS (10/11)", "AUT EXAME...", "AUT TRIAGEM...". |
| 00:33:30 | iGUT + aba do Portal do Associado. |
| 00:34:40 | **Amil** (`credenciado.amil.com.br/home`) - apenas tela inicial; vídeo termina. |

---

## 3. Padrão comum de todos os portais

Todo portal de convênio segue o mesmo esqueleto, mudando apenas os rótulos e o tipo de guia:

```text
1. LOGIN
   └─ usuário/senha do prestador (ou SSO via Portal do Associado AMHP)
2. IDENTIFICAR O BENEFICIÁRIO
   └─ CPF (somente números) OU número da carteirinha/matrícula
   └─ conferir nome completo (homônimos) e validade
3. IDENTIFICAR O PRESTADOR/SOLICITANTE
   └─ CNPJ/razão social, unidade, profissional executante, CBO/CRM
4. ESCOLHER O TIPO DE GUIA
   └─ Consulta (1 passo) OU SP/SADT (cabeçalho + eventos)
5. INFORMAR ESPECIALIDADE / PROCEDIMENTO
   └─ código da tabela do convênio (TUSS ou tabela própria)
   └─ quantidade, data de atendimento, caráter, tipo de consulta
6. VALIDAR / SOLICITAR
   └─ o portal gera Nº da Guia, Senha e Validade
7. SALVAR O PDF E FECHAR NO iGUT
   └─ anexar PDF + preencher "Códigos e Guia"
```

### 3.1 Dados que vêm do iGUT

| Dado | Onde está no iGUT | Usado no portal |
| :--- | :--- | :--- |
| Nome, CPF, nascimento, telefone | Ficha do paciente / prontuário | Busca do beneficiário |
| Convênio e carteirinha (token) | Ficha do agendamento / carteirinha | Identificação do beneficiário |
| Validade da carteirinha | Ficha / carteirinha | Validação e preenchimento |
| Profissional, CRM, CBO, especialidade | Agendamento / doctors.json | Prestador solicitante/executante |
| Tipo de atendimento e duração | Agenda (ex.: "Consulta 30 MIN", "Consulta Nutricional") | Tipo de guia e procedimento |
| Códigos e quantidades | Modal **Códigos e Guia** | Eventos/procedimentos |
| Nº da guia anterior | Prontuário / "Guias e Códigos" | Conferência e histórico |
| Pedido médico (quando exigido) | Arquivos e Imagens / Google Drive | Anexo "SOLICITAÇÃO MÉDICA" |

### 3.2 Ritual de fechamento no iGUT (observado no vídeo)

1. Abrir o agendamento no **Consultório**.
2. Conferir token/carteirinha e validade.
3. Abrir **Códigos e Guia**.
4. Preencher **Nº Guia Operadora**, **Senha**, **Validade da Senha**, **Data Autorização** e **Tipo de Atendimento**.
5. Incluir os códigos autorizados com quantidade.
6. **Salvar**.
7. Em **Arquivos e Imagens > Enviar arquivo**:
   - selecionar o PDF da guia;
   - Nome do documento no padrão `AUT CONSULTA - DRA <MÉDICO> (<DD/MM>)` ou `AUT EXAME - DR <MÉDICO> (<DD/MM>)`;
   - clicar em **Indicar Documento**.
8. Confirmar que o status do agendamento ficou **Autorizado**.

---

## 4. Fluxo Saúde Caixa (Benner WES) - clique a clique

Este é o único fluxo completo do vídeo. Ele serve de referência para os demais portais Benner WES (Postal e Plan-Assiste).

### 4.1 Entrada

1. Portal do Associado AMHP (`portal.amhp.com.br`) → **Faturamento**.
2. **Convênios** → **SAÚDE CAIXA**.
3. Cartão **AUTORIZAÇÕES** → botão **Entrar no portal**.
4. No Benner WES (`credenciadosaude.caixa.gov.br/pagemain.aspx`), menu superior **SP-SADT** → **SP/SADT Solicitado**.

> Aviso do próprio portal: usar o **número da carteirinha** e conferir o nome completo para evitar cobrança de homônimos. No vídeo o operador buscou por **CPF sem pontuação** e o portal resolveu o nome; a orientação oficial é a carteirinha.

### 4.2 Cabeçalho da guia ("Guia de solicitação SADT")

| Campo | Valor/ação observada |
| :--- | :--- |
| Nº Guia Solicitação | Gerado pelo portal (ex.: 6007358600012). |
| Autorização / Guia | Em branco na criação. |
| Data de atendimento | Data/hora do atendimento (ex.: 27/11/2026 15:44). |
| Data de emissão | Gerada automaticamente. |
| Beneficiário | CPF sem pontuação ou carteirinha; confirmar nome completo. |
| Atendimento ao recém-nato | Desmarcado. |
| Solicitante | AMHPDF (CNPJ 07.358.600/0173). |
| Local de execução | AMHPDF. |
| Executante | AMHPDF. |
| Endereço do executor | ASA SUL. |
| CBO Solicitante | Ex.: "Médico ginecologista e obstetra" (preenchido após o beneficiário). |
| Recebedor | AMHPDF. |
| Indicador de Acidente | Selecionar conforme o caso (ex.: não acidente). |
| Tipo de doença | Ex.: Agudo. |
| Tipo de consulta | Primeira Consulta / Seguimento. |
| Tipo de atendimento | Consulta. |
| Caráter do atendimento | Eletivo. |
| Cobertura Especial | (nenhum), quando aplicável. |
| C.I.D. Principal | CID do pedido (ex.: 10-63 no pedido de nutrição). |
| Observação | **Incluir e-mail e telefone da clínica** (Informativo AMHP 043/2019). |

Ações: **Salvar** (grava o cabeçalho) ou **Salvar / Novo**.

### 4.3 Eventos (procedimentos)

1. Abrir a aba **Inserir eventos**.
2. Para cada procedimento:
   - **Data de Atendimento**;
   - **Evento** (descrição do procedimento);
   - **Quantidade**;
   - **Item de custo** (quando aplicável);
   - **Código tabela** (Tabela 22);
   - **Situação** = "Não validado" (inicial).
3. Clicar em **Salvar** (ou **Salvar / Novo** para incluir outro).
4. Conferir a lista **Eventos Solicitados**:
   - `50000560` - Consulta ambulatorial por nutricionista;
   - `20101090` - Avaliação da composição corporal por antropometria (inclui consulta);
   - `20101104` - Avaliação da composição corporal por bioimpedanciometria.
5. Clicar em **Validar**.

### 4.4 Anexo do pedido médico (quando exigido)

1. Abrir **Anexar Arquivos**.
2. **Tipo do documento** = `SOLICITAÇÃO MÉDICA`.
3. **Anexo** → **Procurar** → selecionar o PDF (limite 3 MB).
4. **Responsável** = AMHPDF.
5. **Salvar**.

### 4.5 Resultado e impressão

1. Após validar, o portal exibe **Nº da Guia / Nº Guia Operadora**, **Senha** e **Validade**.
2. Imprimir a **Guia de Serviço Profissional / SP-SADT** (no vídeo: Firefox → Salvar como PDF).
3. Guardar o PDF e transportar os dados para o iGUT.

### 4.6 Exemplo real do vídeo

| Campo | Valor |
| :--- | :--- |
| Nº Guia no prestador / operadora | `94200520` |
| Senha | `942005201` |
| Validade da senha | `27/03/2027` |
| Carteirinha | `0101128730030161` |
| Validade da carteira | `22/02/2041` |
| Beneficiário | RAQUEL WANDERLEY DA CUNHA |
| Contratado | ASSOCIAÇÃO DOS MÉDICOS DE HOSPITAIS PRIVADOS DO DF - AMHPDF |
| CNPJ | 0073586000173 |
| CBO | 225250 |
| Conselho/CRM | 17841 / DF |
| Profissional solicitante | MARCOS CARNEIRO LEITE JUNIOR |
| Tipo de consulta | 1 - Primeira Consulta |
| Tipo de atendimento | 4 - Consulta |
| Caráter | 9 - Eletivo |
| Tabela | 22 |
| Procedimentos | 50000560, 20101090, 20101104 (qtd. 1 cada) |

---

## 5. Regra de pedido médico (política do tenant)

A regra abaixo está implementada em `core/domain/medical_order_policy.py` e configurada em `tenants/nova-gesta/config.json` → `medical_order_policy`. Ela segue o documento de 23/12/2026; como o pedido é feito no iGUT está em [07](07-pedido-medico-no-igut.md).

| Especialidade / situação | Exige pedido médico? | Observação |
| :--- | :---: | :--- |
| Consultas em geral (Ginecologia, Obstetrícia, Pediatria, Clínica Médica etc.) | **Não** | Fluxo de consulta simples. |
| Nutrição - consulta | **Sim** | Inclui consulta nutricional. |
| Nutrição - avaliações (composição corporal, antropometria, bioimpedância) | **Sim** | Inclui os códigos 20101090 e 20101104. |
| Fonoaudiologia, fisioterapia e psicologia - consulta e sessão | **Sim** | Mudou em 23/12/2026: antes, só a sessão exigia. |
| Outras terapias (laser, pilates, acupuntura, drenagem, hidroginástica, RPG) | **Sim** | Qualquer que seja o profissional. |
| Coleta de preventivo, cardiotocografia, triagem e oximetria | **Sim** | Confirmado no documento de 23/12/2026. |
| Exames e procedimentos (ecografia, US, Eco, Doppler, Holter, MAPA, citologia, tomografia, laboratório, cirurgia etc.) | **Sim** | Sempre, independentemente do convênio. |

> A política é **soberana sobre o catálogo do portal**. Exemplo: o GDF Saúde tem `requires_medical_order_attachment=true` no `portals.json`, mas uma consulta simples ginecológica passa a **não** exigir pedido; um exame no GDF continua exigindo.

### 5.1 Como o tipo de guia é decidido

| Situação | Tipo de guia |
| :--- | :--- |
| Consulta simples, 1 código | `Consulta` |
| Exame/procedimento | `SP/SADT` |
| Sessão/terapia (fono, fisio, psico, laser) | `SP/SADT` |
| Solicitação com 2+ códigos (ex.: nutrição + avaliações) | `SP/SADT` |

---

## 6. Mapa por portal

| Portal | Entrada | Motor | Fluxo | Evidência |
| :--- | :--- | :--- | :--- | :--- |
| **Saúde Caixa** | Portal do Associado AMHP → Faturamento → Convênios → Saúde Caixa → Autorizações → Entrar no portal | `BennerWesWorker` | SP-SADT em 2 passos: cabeçalho → Salvar → Inserir eventos → Validar → PDF | **Vídeo completo** |
| **Plan-Assiste (MPU)** | `sistema.planassiste.mpu.mp.br/autorizadorweb/pagemain.aspx` | `BennerWesWorker` | SADT em 2 passos; tabela própria por especialidade | Login no vídeo + doc 04 |
| **Postal Saúde** | `autorizador.postalsaudeservicos.com.br/AutorizadorPRO/pagemain.aspx` | `BennerWesWorker` | Consulta em 1 passo (`Solicitação de Consulta` → Validar); SADT para exames | Doc 04 |
| **Amil** | `credenciado.amil.com.br/pedidos-autorizacao` | `AmilWorker` | Busca por CPF/carteirinha; Data de solicitação + Atendimento RN; TUSS 10101012 | Login no vídeo + doc 04 |
| **GDF Saúde / INAS** | `gdf.maida.health/sso/login` | `MaidaGdfWorker` | SP-SADT; máx. 4 itens/guia; anexo; "Capturar guia > Executar itens" | Doc 04 + execuções reais |
| **Benner Conecta (AMHP)** | `portalconectasaude.com.br/Account/Login` | `BennerConectaWorker` | Wizard de 3 passos em `/Guias/Consulta/NovaConsulta`; tabela própria por operadora | Doc 04 |
| **Pró-Saúde TJDFT** | `prosaudeconecta.tjdft.jus.br/Guias/Consulta/NovaConsulta` | `BennerConectaWorker` | Wizard de 3 passos; tabela própria | Doc 04 |
| **PF Saúde (WebPlan)** | `novowebplanpfdf.facilinformatica.com.br/GuiasTISS/Logon` | `WebPlanWorker` | GuiaConsulta; tabela própria; fallback `BCWQM-0` | Doc 04 |
| **TST-Saúde** | `aplicacao.tstsaude.tst.jus.br/tstsaude/SolicitarProcedimento.do` | `TstSaudeWorker` | Selecionar "Tabela TUSS" (10101012) para consulta | Doc 04 |

---

## 7. O que já está implementado no código

| Arquivo | Papel |
| :--- | :--- |
| `core/domain/medical_order_policy.py` | Decide se o atendimento exige pedido médico (regra da clínica). |
| `tenants/nova-gesta/config.json` → `medical_order_policy` | Regras editáveis por tenant (nutrição, fono, fisio, psico, exames). |
| `core/orchestrator/router.py` | Aplica a política, define `requires_medical_order_attachment`, `guide_type` e injeta o fluxo do portal. |
| `tenants/nova-gesta/portal_flows.json` | Roteiro operacional por portal (passos, campos, regras) usado pelo agente. |
| `core/agent/browser_ai_agent.py` | Recebe `portal_flow`, `guide_type` e `medical_order_reason` no prompt do planejador. |
| `core/auditor/anti_glosa.py` | Bloqueia a guia se o pedido médico for exigido e estiver ausente/vencido/sem assinatura. |

---

## 8. Lacunas para "cliques exatos" e próximos passos

O vídeo entrega **sequência, rótulos e regras**, mas não entrega o DOM. Para transformar em Playwright determinístico (e não depender de IA a cada passo), ainda faltam:

1. **Captura do DOM ao vivo** de cada portal (trace/screenshot + HTML) para mapear `id`, `name` e seletores ASP.NET do Benner WES.
2. **Vídeo ou acesso** aos formulários internos de Plan-Assiste, Amil, GDF, Postal, TJDFT, PF, TST e Conecta (o vídeo só mostra login de Plan-Assiste e Amil).
3. **Credenciais/sessões** de cada portal (ou `storage_state`) para testar o fluxo completo.
4. **Leitura dos códigos no iGUT**: o conector atual (`core/connectors/igut_api.py`) lê agenda, paciente, profissional e convênio, mas **ainda não lê o modal "Códigos e Guia"**. Para consultas simples o roteador usa o TUSS padrão `10101012`; para nutrição/exames é preciso enriquecer o `GuideJob.procedure_codes` via API/web do iGUT ou receber os códigos do CRM. Sem o código do exame ou da terapia, a auditoria para e avisa.
5. ~~Confirmação da clínica sobre exceções da regra de pedido médico.~~ Respondido em 23/12/2026: fono, fisio e psico exigem pedido na consulta e na sessão.

Sugestão de calibração (por portal):

```powershell
# Abrir o portal com gravação de trace e DOM para calibrar seletores
.\.venv\Scripts\python.exe scripts\calibrar_portal.py --portal saude_caixa --url "https://credenciadosaude.caixa.gov.br/pagemain.aspx"
```

Enquanto a calibração não é feita, o agente usa o `portal_flow` como guia semântico e o fallback local; a regra de pedido médico já está determinística.

---

## 9. Resumo executivo

- O vídeo foi decupado e o fluxo **Saúde Caixa** está mapeado campo a campo.
- O padrão **login → beneficiário (CPF/carteirinha) → prestador → tipo de guia → procedimento → validar → PDF → iGUT** se repete nos 9 portais.
- A regra **"consulta simples não exige pedido; exames, nutrição, fono, fisio, psico e outras terapias exigem"** está implementada e testada.
- O que falta para "cliques exatos" é a captura do DOM/seletores de cada portal; o vídeo sozinho não contém essa informação.
