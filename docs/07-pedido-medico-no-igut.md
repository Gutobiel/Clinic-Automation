# 07 — Pedido médico no iGUT

O sistema lê a agenda, separa quem precisa de pedido médico, preenche o pedido no iGUT e **para antes de salvar**. Salvar assina com o certificado do médico, por isso a conferência e o clique são dele. Depois, o PDF assinado vai para a pasta da paciente no Drive, e é esse PDF que a autorização usa.

> **Situação:** testado em uma réplica das telas e em um Drive simulado. **Ainda não testado no iGUT real nem nos portais dos convênios.**

As regras vêm do documento "Pedido médico no iGUT: passo a passo" e do vídeo "passo a passo v2", de 23/12/2026. Eles ficam em `data/referencia/`, fora do GitHub.

## Como usar

1. Abra `5_PREPARAR_PEDIDOS_MEDICOS.bat` e digite a data da agenda. ENTER usa a de amanhã.
2. Leia a lista. Nada foi preenchido até aqui.
3. Digite `s` para continuar no iGUT.
4. Entre no iGUT com o login do médico que o programa pedir e aperte ENTER. A assinatura é sempre de quem está logado.
5. O programa preenche um pedido e para. O **médico** confere paciente, exames e CID, clica em Salvar e depois em Finalizar. No lembrete de atestado, clica em Finalizar de novo.
6. Volte ao programa e aperte ENTER.
7. No iGUT, abra o pedido salvo e baixe o PDF. Aperte ENTER de novo. O programa confere o PDF e o guarda no Drive.
8. Faça a autorização como sempre. Se a guia já tinha parado por falta do pedido, rode a autorização dela outra vez.

Se o PDF ficar para depois, digite `p`. Na próxima vez o programa pede de novo, qualquer que seja a data da agenda.

## O que a lista quer dizer

| Na lista | Significa |
| :--- | :--- |
| PRECISA DE PEDIDO | O programa sabe qual é o pedido e pode preencher. |
| CONFERIR COM ALGUÉM | Há dúvida. O programa diz qual e não preenche. |
| NÃO PRECISA | Fica de fora, com o motivo. |
| ASSINADO, MAS FALTA O PDF NO DRIVE | O médico já assinou, mas a autorização ainda não tem o PDF. |

## O que cada agendamento pede

Uma regra só vale quando explica **todas** as palavras do agendamento. Palavra desconhecida vira CONFERIR.

| Na agenda | No iGUT | CID |
| :--- | :--- | :--- |
| Ecografia obstétrica (simples ou com doppler), morfológica I e II, translucência nucal, ecocardiograma fetal, endovaginal | Exames > Ecografia > subgrupo de mesmo nome | Z34 |
| Transvaginal, transvaginal com doppler, abdome total, mamas, axilas, tireoide com doppler | Exames > Ecografia > Ecografia transvaginal ou Combo ginecológico | Z01.4 |
| Cardiotocografia | Exames > Obstetrícia > Cardiotocografia anteparto | Z34 |
| Coleta de preventivo | Exames > Ginecologia > Coleta de preventivo | Z01.4 |
| Citologia oncótica ou preventivo, em ginecologia | Exames > Ginecologia > Preventivo | Z01.4 |
| Preventivo, em obstetrícia | Exames > Obstetrícia > Preventivo | Z34 |
| Mamografia | Exames > Ginecologia > Mamografia digital bilateral | Z01.4 |
| MAPA, Holter, doppler das carótidas | Exames > Cardiologia | I10 (em dúvida) |
| Triagem | Exames > Ecografia, sem subgrupo: Triagem e Oximetria | R06.0 (em dúvida) |
| Consulta de ginecologia ou obstetrícia | Triagem; com a coleta, quando a agenda diz que é coleta | os dos exames |
| Nutrição | Relatório > Pedido nutri | E63.9 |
| Fonoaudiologia | Relatório > SESSÃO FONO | P92.5 e N64.0 |
| Fisioterapia | Relatório > Relatório Clínico Fisioterapeutico | N80.0 ou R10.2 |
| Psicologia | Relatório > Encaminho paciente para acompanhamento com psicólogo | F41 |

- **CID em dúvida:** o documento ainda não confirmou estes CIDs. O programa só aceita se o próprio iGUT trouxer o CID ao marcar o exame. Ele nunca digita um CID em dúvida.
- **Terapias:** são preparadas no login do Dr. Marcondes, onde os modelos aparecem.
- **Não precisam de pedido:** encaminhamento a especialista, receita, vacina, reembolso, rotina de pediatria, laboratório, o que é só particular e o que a clínica não faz.
- **Só o médico faz:** atestado, liberação e relatório de viagem ou trabalho.

As regras ficam em `tenants/nova-gesta/medical_orders.json`.

## Quando o programa para

Ele para, explica o motivo e não salva nada quando:

- o login não é o do médico do pedido;
- o CPF, o nome ou o convênio da tela não é o da agenda;
- há mais de um cadastro com o mesmo CPF;
- a consulta aberta não é de hoje ou é de outra pessoa;
- já há um pedido ou relatório começado nessa consulta;
- o caráter não está como ELETIVA;
- o grupo, o exame ou o modelo não existe na tela com o nome esperado;
- sobra um exame marcado que não faz parte do pedido;
- o iGUT traz um CID diferente do documento.

O programa também recusa o PDF que não abre ou que não traz nem o nome nem o CPF da paciente. Se faltar no PDF a data, o exame, o CID ou a assinatura do médico certo, ele mostra a dúvida e espera uma pessoa confirmar.

## Do pedido à autorização

- O PDF vai para `03_Pedidos_Medicos` com o nome `AAAA-MM-DD_pedido_medico_igut-<número do atendimento>.pdf`. O número garante que o pedido de um atendimento nunca seja usado em outro.
- Sem pedido desse atendimento, a autorização aceita o mais recente enviado pelo CRM, como antes.
- Pedido com mais de 30 dias é recusado.
- **O código do exame é obrigatório.** Sem o código (TUSS) no agendamento, a autorização para e avisa. O código de consulta não serve para exame nem para terapia. O sistema lê um código de 8 números escrito no procedimento ou na observação do agendamento.
- **Triagem dentro da consulta:** o pedido é feito, mas o sistema autoriza só a consulta. Quando a triagem não tem horário próprio na agenda, peça a autorização dela à parte.

| Convênio, quando há pedido | O que acontece hoje |
| :--- | :--- |
| Saúde Caixa | Para e avisa: o sistema ainda não sabe anexar o pedido. Autorize à mão. |
| GDF Saúde, consulta com pedido (nutrição, por exemplo) | Igual: autorize à mão. |
| GDF Saúde, exame ou terapia, e os outros convênios | O agente de IA anexa o PDF. Só foi testado no portal simulado: acompanhe na tela. |

No Saúde Caixa, depois de autorizar à mão, o sistema ainda pode baixar a guia, guardar no Drive e fechar o iGUT. Veja o número do job com `scripts\mostrar_job.py`, rode `scripts\vincular_guia_ao_job.py --job-id <job> --auth <número da guia>` e execute o job de novo.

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
| `core/connectors/igut_order_pdf.py` | Confere o PDF assinado. |
| `scripts/preparar_pedidos_medicos.py` | Lista, preenche, espera o médico e envia o PDF ao Drive. |
| `core/domain/medical_order_policy.py` | Diz à autorização quais atendimentos exigem pedido. |
| `core/auditor/anti_glosa.py` | Escolhe o pedido do atendimento e bloqueia se algo não bate. |

Testes: `.venv\Scripts\python.exe -m pytest -q`. A réplica das telas é `tests/fixtures/igut_replica.html`. Os testes nunca leem o `.env` verdadeiro.

O registro local `data/pedidos_assinados.json` guarda os dados do pedido só até o PDF chegar ao Drive. Ele não vai para o GitHub.

## Em aberto

**Telas que ainda não vimos.** Com elas dá para tirar passos manuais:

- o que o iGUT abre depois de Salvar, a setinha ao lado de cada data no histórico e o botão de imprimir;
- os subgrupos e nomes exatos de Cardiologia, Obstetrícia e Ginecologia;
- "Anexar Arquivos" no Saúde Caixa e o anexo do pedido no GDF Saúde.

**Perguntas para a clínica:**

1. Qual é o código (TUSS) de cada exame e terapia em cada convênio, e onde a equipe anota esse código no agendamento?
2. Consulta em consultório: qual código conferir, e onde?
3. Quem envia o pedido em cada portal, a IA ou a equipe?
4. Como o relatório salvo (nutrição, fono, fisio e psico) vira pedido para o convênio?
5. Estão certos os CIDs I10 e I20 (cardiologia), R06.0 (triagem) e R32 (drenagem)? Quais são os de folículos, cariótipo, câmara hiperbárica, Implanon e nutricionista 3?
6. A oximetria está no lugar certo, e qual é o código dela?
7. Quem assina a triagem: o médico do atendimento ou sempre o Dr. Marcondes?
8. O pedido de psicologia também sai no login do Dr. Marcondes? Os modelos de nutrição e fono serão liberados para os outros médicos?
9. O que entra no COMBO? Quais exames entram na morfológica do I trimestre?
10. Triagem e exame podem ir no mesmo pedido, com dois CIDs?
11. "Preventivo" sozinho é a coleta ou a citologia?
12. Um pedido de terapia vale para várias sessões?
13. Retorno e consulta online precisam de triagem?
14. A médica das ecografias não está no cadastro de médicos do sistema. Ela tem login próprio e assina os pedidos dela?
