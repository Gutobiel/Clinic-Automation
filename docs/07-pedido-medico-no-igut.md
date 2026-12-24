# 07 — Pedido médico no iGUT

O sistema lê a agenda, separa quem precisa de pedido médico, preenche o pedido no iGUT e **para antes de salvar**. Salvar assina com o certificado do médico, por isso a conferência e o clique são dele. Depois, o PDF assinado vai para a pasta da paciente no Drive, e é esse PDF que a autorização usa.

> **Situação em 23/12/2026:** no iGUT real, com o cadastro de teste, foi testado achar a paciente, conferir os dados até antes de "Enviar", ler os pedidos já feitos e baixar os PDFs. **Preencher, salvar, enviar ao Drive e autorizar nos portais só foram testados em telas simuladas.**

As regras vêm do documento "Pedido médico no iGUT: passo a passo" e do vídeo "passo a passo v2", que ficam em `data/referencia/`, fora do GitHub, e das respostas da clínica. Onde os dois diferem, vale a resposta da clínica.

## Como usar

1. Abra `5_PREPARAR_PEDIDOS_MEDICOS.bat` e digite a data da agenda. ENTER usa a de amanhã.
2. Leia a lista. Nada foi preenchido até aqui.
3. Digite `s` para continuar no iGUT.
4. Entre no iGUT com o login do Dr. Marcondes e aperte ENTER. Todos os pedidos saem no nome dele.
5. O programa procura no Prontuário um pedido que já sirva. Se achar, pergunta se deve usar. Se não achar, preenche um novo e para. O **médico** confere paciente, exames e CID, clica em Salvar e depois em Finalizar. No lembrete de atestado, clica em Finalizar de novo.
6. Volte ao programa e aperte ENTER.
7. O programa pega o PDF no Prontuário, confere, lê os códigos do atendimento e guarda tudo no Drive. Se não achar o PDF, ele pede para você baixar.
8. Faça a autorização como sempre. Se a guia já tinha parado por falta do pedido, rode a autorização dela outra vez.

Se o PDF ficar para depois, digite `p`. Na próxima vez o programa procura de novo, qualquer que seja a data da agenda.

## O que a lista quer dizer

| Na lista | Significa |
| :--- | :--- |
| PRECISA DE PEDIDO | O programa sabe qual é o pedido e pode preencher. |
| CONFERIR COM ALGUÉM | O programa não teve certeza do pedido. Ele diz a dúvida e não preenche: alguém decide e faz à mão. |
| NÃO PRECISA | Fica de fora, com o motivo. |
| ASSINADO, MAS FALTA O PDF NO DRIVE | O médico já assinou, mas a autorização ainda não tem o PDF. |

## O que cada agendamento pede

Uma regra só vale quando explica **todas** as palavras do agendamento. Palavra desconhecida vira CONFERIR.

| Na agenda | No iGUT | CID |
| :--- | :--- | :--- |
| Ecografia obstétrica (simples ou com doppler), morfológica I e II, translucência nucal, ecocardiograma fetal, endovaginal | Exames > Ecografia > subgrupo de mesmo nome | Z34 |
| Transvaginal, transvaginal com doppler, abdome total, mamas, axilas, tireoide com doppler | Exames > Ecografia > Ecografia transvaginal ou Combo ginecológico | Z01.4 |
| Cardiotocografia | Exames > Obstetrícia > Cardiotocografia anteparto | Z34 |
| COMBO | Exames > Ecografia > Combo ginecológico: axilas, abdome total, mamas, tireoide e transvaginal com doppler. "COMBO com carótidas" marca os seis | Z01.4 |
| Preventivo ou coleta de preventivo | Exames > Ginecologia > Coleta de preventivo | Z01.4 |
| Citologia oncótica, em ginecologia | Exames > Ginecologia > Preventivo | Z01.4 |
| Preventivo, em obstetrícia | Exames > Obstetrícia > Preventivo | Z34 |
| Mamografia | Exames > Ginecologia > Mamografia digital bilateral | Z01.4 |
| Holter, doppler das carótidas | Exames > Cardiologia | I10 |
| Triagem ou oximetria | Exames > Ecografia, sem subgrupo: Triagem e Oximetria | R06.0 |
| Consulta de ginecologia ou obstetrícia, inclusive "em consultório" | Triagem; com a coleta, quando a agenda diz que é coleta | os dos exames |
| Nutrição | Relatório > Pedido nutri | E63.9 |
| Fonoaudiologia | Relatório > SESSÃO FONO | P92.5 e N64.0 |
| Fisioterapia | Relatório > Relatório Clínico Fisioterapeutico | N80.0 ou R10.2 |
| Psicologia | Relatório > Encaminho paciente para acompanhamento com psicólogo | F41 |

- **MAPA:** não existe na lista de exames do iGUT, por isso vira CONFERIR.
- **Sessões:** o número é lido no texto do relatório (fisioterapia 4, psicologia 10). Os modelos de nutrição e fono não dizem um número.
- **Não precisam de pedido:** retorno, consulta online, encaminhamento a especialista, receita, vacina, reembolso, rotina de pediatria, laboratório e rotinas de laboratório, o que é só particular (acupuntura, laser), o que a clínica não faz (pilates, drenagem, hidroginástica) e o que ela não autoriza (folículos, cariótipo, câmara hiperbárica, Implanon).
- **Só o médico faz:** atestado, liberação e relatório de viagem ou trabalho.

As regras ficam em `tenants/nova-gesta/medical_orders.json`.

## Quando o programa para

Ele para, explica o motivo e não salva nada quando:

- o login não é o do Dr. Marcondes;
- o CPF, o nome ou o convênio da tela não é o da agenda;
- há mais de um cadastro com o mesmo CPF;
- a consulta aberta não é de hoje ou é de outra pessoa;
- já há um pedido ou relatório começado nessa consulta;
- o caráter não está como ELETIVA;
- o grupo, o exame ou o modelo não existe na tela com o nome esperado;
- sobra um exame marcado que não faz parte do pedido;
- o iGUT traz um CID diferente do documento;
- há um aviso do iGUT na frente da tela. Os avisos de estoque ele fecha sozinho.

O programa também recusa o PDF que não abre ou que não traz nem o nome nem o CPF da paciente. Se faltar no PDF a data, o exame, o CID ou a assinatura do médico certo, ele mostra a dúvida e espera uma pessoa confirmar.

## Pedido que o médico já fez

Antes de preencher, o programa olha o Prontuário, sem abrir atendimento. Só oferece um pedido dos últimos 30 dias, da mesma paciente, com o mesmo exame e com assinatura digital do Dr. Marcondes ou do médico do atendimento. Quem decide usar é a pessoa. Pedido inativado, sem assinatura ou já usado em outro atendimento não entra. Para triagem, só vale pedido feito no dia.

## Do pedido à autorização

- O PDF vai para `03_Pedidos_Medicos` com o nome `AAAA-MM-DD_pedido_medico_igut-<número do atendimento>.pdf`. O número garante que o pedido de um atendimento nunca seja usado em outro.
- Sem pedido desse atendimento, a autorização aceita o mais recente enviado pelo CRM, como antes.
- Pedido com mais de 30 dias é recusado.
- **O código do exame é obrigatório.** O programa lê o código em "Códigos", no atendimento do iGUT, e o guarda junto do pedido. Se lá só houver o código da consulta, a autorização para e avisa: coloque o código do exame no iGUT.
- **Triagem dentro da consulta:** o pedido é feito, mas o sistema autoriza só a consulta. Quando a triagem não tem horário próprio na agenda, peça a autorização dela à parte.

| Convênio, quando há pedido | O que acontece hoje |
| :--- | :--- |
| Todos, inclusive Saúde Caixa e GDF Saúde | A IA entra no portal, anexa o PDF e pede a guia. Só termina bem com a guia **autorizada** ou **em análise**. Só foi testado em portal simulado: acompanhe na tela. |
| Consulta sem pedido | Continua igual. |

- A IA **não consegue** clicar em Validar, Enviar ou Concluir antes de anexar o pedido. Se não achar onde anexar, para e avisa.
- Solicitante: quem assinou o pedido. Executante: o médico da agenda.
- É preciso ter a chave da OpenAI ou do Gemini no `.env`. Sem ela, nada é enviado.
- O GDF aceita até 4 códigos por guia. Com mais, o sistema para.

Se alguém autorizar à mão no Saúde Caixa, o sistema ainda pode baixar a guia, guardar no Drive e fechar o iGUT. Veja o número do job com `scripts\mostrar_job.py`, rode `scripts\vincular_guia_ao_job.py --job-id <job> --auth <número da guia>` e execute o job de novo.

O atalho `1_EMITIR_GUIA_REAL_DO_DRIVE.bat` continua mostrando só atendimentos sem pedido. A opção `--incluir-com-pedido` mostra os outros.

## Teste com o cadastro de teste

Nunca teste com paciente real. Antes de começar:

- copie o `.env` para `tenants\nova-gesta`;
- marque um horário para o cadastro de teste com um médico de verdade, porque o sistema ignora o "médico teste";
- finalize qualquer consulta antiga aberta desse cadastro.

Abra a pasta do projeto, clique na barra de endereço, digite `cmd` e aperte ENTER. Na janela preta, escreva:

    5_PREPARAR_PEDIDOS_MEDICOS.bat --cpf CPF_DO_TESTE --data DD/MM/AAAA --incluir-particular

O programa mostra a lista sem abrir o iGUT e pergunta se deve continuar. Responda `n` na primeira vez e confira a lista. Só depois rode de novo e responda `s`: isso **abre um atendimento no iGUT**, mesmo que ninguém salve o pedido.

## Para quem mexe no código

| Arquivo | Papel |
| :--- | :--- |
| `tenants/nova-gesta/medical_orders.json` | Regras: exame, grupo, subgrupo, CID, modelo de relatório, o que pular e o que conferir. |
| `core/domain/medical_order_catalog.py` | Decide PREPARAR, CONFERIR ou PULAR. |
| `core/connectors/igut_orders.py` | Preenche a tela. Todo clique passa por uma função que recusa salvar, assinar e finalizar. |
| `core/connectors/igut_records.py` | Lê do iGUT, sem gravar: pedidos salvos, PDFs e códigos do atendimento. |
| `core/connectors/igut_order_pdf.py` | Confere o PDF assinado. |
| `scripts/preparar_pedidos_medicos.py` | Lista, procura pedido pronto, preenche, espera o médico e envia o PDF ao Drive. |
| `core/domain/medical_order_policy.py` | Diz à autorização quais atendimentos exigem pedido. |
| `core/auditor/anti_glosa.py` | Escolhe o pedido do atendimento e bloqueia se algo não bate. |
| `core/agent/browser_ai_agent.py` | A IA que opera o portal, com a trava que exige o pedido anexado. |

Testes: `.venv\Scripts\python.exe -m pytest -q`. A réplica das telas é `tests/fixtures/igut_replica.html`. Os testes nunca leem o `.env` verdadeiro.

O registro local `data/pedidos_assinados.json` guarda os dados do pedido só até o PDF chegar ao Drive. Depois fica só o número do pedido, para ele não ser usado duas vezes. Ele não vai para o GitHub.

## Em aberto

**Falta ver ou testar:**

- no iGUT real, a partir de "Enviar": preencher as abas Exames e Relatório, o médico salvar e o PDF chegar ao Drive;
- nos portais reais, "Anexar Arquivos" no Saúde Caixa e o anexo do pedido no GDF Saúde.

**Perguntas para a clínica:**

1. "COMBO" sem a palavra carótidas são mesmo os cinco exames sem as carótidas?
2. O exame MAPA não existe na lista do iGUT nem entre os tipos da agenda. O convênio paga sem pedido? Enquanto não houver resposta, continua CONFERIR; o Holter não serve no lugar, porque mede outra coisa.
3. Obstétrica com doppler junto com transvaginal, no mesmo horário: quais exames marcar? Em dois pedidos já feitos na clínica, foi um pedido só, com CID Z34, mas os exames eram os da morfológica do I trimestre. Como a agenda não diz isso, continua CONFERIR. Obstétrica simples com transvaginal não tem dúvida: um pedido só, Z34.
4. A triagem da consulta deve virar uma guia separada, com o código da oximetria?
