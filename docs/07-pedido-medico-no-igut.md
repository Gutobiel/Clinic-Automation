# 07 — Pedido médico no iGUT

O sistema lê a agenda, separa quem precisa de pedido médico, preenche o pedido no iGUT e **para antes de salvar**. Salvar assina com o certificado do médico, por isso a conferência e o clique são dele. Depois, o PDF assinado vai para a pasta da paciente no Drive, e é esse PDF que a autorização usa.

> **Situação em 24/12/2026.** No iGUT real, com o cadastro de teste: o programa abriu o atendimento e preencheu um pedido de transvaginal; um teste à parte salvou, assinou e finalizou, e o PDF certo ficou no Prontuário. Em atendimentos reais, só leitura: pedidos, PDFs, códigos e guias. **Só foram testados em telas simuladas:** a aba Relatório, guardar no Drive e autorizar com pedido nos portais.

As regras vêm do documento "Pedido médico no iGUT: passo a passo" e do vídeo "passo a passo v2", que ficam em `data/referencia/`, fora do GitHub, e das respostas da clínica. Onde os dois diferem, vale a resposta da clínica.

## Como usar

1. Abra `5_PREPARAR_PEDIDOS_MEDICOS.bat` e digite a data da agenda. ENTER usa a de amanhã.
2. Leia a lista. Nada foi preenchido até aqui.
3. Digite `s` para continuar no iGUT.
4. Entre no iGUT com o login do Dr. Marcondes e aperte ENTER. Todos os pedidos saem no nome dele.
5. O programa procura no Prontuário um pedido que já sirva. Se achar, pergunta se deve usar. Se não achar, preenche um novo e para. O **médico** confere paciente, exames e CID, clica em Salvar e depois em Finalizar. No lembrete de atestado, clica em Finalizar de novo. Uma consulta pode ter mais de um pedido (triagem, coleta, exame): o programa prepara um de cada vez.
6. Volte ao programa e aperte ENTER.
7. O programa pega o PDF no Prontuário, confere, lê os códigos do atendimento e guarda tudo no Drive. Se não achar o PDF, ele pede para você baixar.
8. Faça a autorização como sempre. Se a guia já tinha parado por falta do pedido, rode a autorização dela outra vez.

Se o PDF ficar para depois, digite `p`. Na próxima vez o programa procura de novo, qualquer que seja a data da agenda.

## Uma aprovação para a lista do dia (em teste)

O médico confere a lista inteira uma vez, e o programa faz o resto. **Só foi testado na cópia das telas.** Enquanto não for testado no iGUT real, o programa só aceita este modo com o `--cpf` do cadastro de teste.

    .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --cpf CPF_DO_TESTE --data DD/MM/AAAA --incluir-particular --aprovar-lista

1. O programa olha o Prontuário. Pedido que um médico já fez, e que bate em tudo, é usado e não precisa de aprovação.
2. Ele mostra os outros, com exame, CID e avisos. O médico escreve os números que não devem ser feitos e, para aprovar o resto, o nome dele.
3. (Desligado por enquanto.) Se houver consultas que **podem ter coleta de preventivo**, elas aparecem numa segunda parte da mesma lista. O médico escreve os números das que vão ter; ENTER quer dizer nenhuma.
4. Sem perguntar mais nada, o programa preenche, confere a tela de novo, salva (isso assina), finaliza e guarda o PDF no Drive. Os pedidos da mesma paciente vão no mesmo atendimento.
5. No fim, mostra quem precisa de alguém, com o motivo.

**De onde vem a pergunta da coleta.** A recepção marca só "Consulta", e a equipe acrescenta a triagem e a coleta antes de autorizar. Em 233 consultas autorizadas (15/12/2026 a 07/01/2027), 89 tinham triagem, 48 coleta, 27 as duas e 123 nenhuma das duas. A coleta entrou em 37 das 59 pacientes novas ou sem consulta há mais de 6 meses, e em 11 das 75 que tinham vindo há menos tempo (sem contar os dois profissionais que não fizeram nenhuma no período). Por isso o programa pergunta só das primeiras e nunca decide sozinho.

- **A aprovação vale 30 dias** e só para o que estava na lista. Se mudar a paciente, o convênio, o exame ou o CID, precisa aprovar de novo.
- **Param só aquele pedido:** qualquer motivo de "Quando o programa para", CID que precisou ser digitado, modelo com espaço em branco, ou pedido parecido já feito, mas com dúvida.
- **Param a lista inteira:** o login caiu, o iGUT salvou sem assinatura digital, não confirmou que salvou, ou o PDF que acabou de ser salvo não bate com o aprovado.
- **Não finaliza** um atendimento que já estava aberto antes do programa, nem quando aparece uma pergunta que ele não conhece. O pedido fica salvo e alguém finaliza.
- Ao finalizar, ele nunca emite atestado nem encaminha a paciente.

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
| Consulta de ginecologia ou obstetrícia, inclusive "em consultório" | Um pedido de triagem e, com ginecologista, outro da coleta (ver abaixo). Se a consulta trouxer um exame, mais um | o de cada pedido |
| Nutrição | Relatório > Pedido nutri | E63.9 |
| Fonoaudiologia | Relatório > SESSÃO FONO | P92.5 e N64.0 |
| Fisioterapia | Relatório > Relatório Clínico Fisioterapeutico | N80.0 ou R10.2 |
| Psicologia | Relatório > Encaminho paciente para acompanhamento com psicólogo | F41 |

- **Triagem e coleta entram sozinhas no GDF e no Saúde Caixa** (regra da clínica, 30/12/2026). A recepção marca só "Consulta"; o sistema acrescenta o que a equipe de autorização acrescentava:
  - ginecologista: triagem e coleta;
  - obstetra ou pré-natal: só triagem (nas guias de 2026: 95 de 103 consultas no GDF e 32 de 37 no Saúde Caixa);
  - **não acrescenta** se a equipe já marcou a triagem ou a coleta naquele dia, inclusive como "Procedimento - Ambulatório"; se é retorno; se a **equipe** já autorizou a consulta. Quando foi este sistema que pediu a guia da consulta, ele acrescenta a triagem e a coleta que faltam;
  - **não acrescenta a coleta** de gestante, de menor de 18 anos nem de quem já fez duas em 365 dias (o convênio nega a terceira);
  - **exceção, Dra. Ellen (obstetra):** ela também pede a coleta, mesmo em gestante, se a paciente não teve outra nos últimos 30 dias (30/12/2026). O programa olha a agenda e o código 41301099 em Códigos e Guia; se não conseguir ler, não acrescenta. O limite de duas em 365 dias continua. Fica em `medical_orders.json` (`acrescenta_na_lista.coleta.obstetras`);
  - se o histórico da paciente não abriu, não acrescenta e avisa.
  - Desligar: `consulta.acrescenta_na_lista`, em `tenants/nova-gesta/medical_orders.json`. Nos outros convênios, continua valendo só o que está na agenda.
- **Triagem na consulta:** não é pedida em Postal, Amil, Fascal, Bombeiros (CBMDF), Plenum, TST, BRB, PMDF e TRT, porque a equipe não pede nesses convênios (1.510 consultas, de 01/10 a 23/12/2026). Se a agenda escrever Triagem ou Oximetria, o pedido é feito.
- **MAPA:** não existe na lista de exames do iGUT, por isso vira CONFERIR. O médico o pede por escrito, na aba Relatório.
- **Nutrição, fono, fisioterapia e psicologia: vai só o relatório** (regra da clínica, 30/12/2026). Ele precisa ter o **nome do procedimento** e o **CID**. Se faltar um dos dois, no modelo do iGUT ou no PDF assinado, o programa para.
- **Sessões:** o número é lido no texto do relatório (fisioterapia 4, psicologia 10). Os modelos de nutrição e fono não dizem um número.
- **Não precisam de pedido:** retorno, consulta online, encaminhamento a especialista, receita, vacina, reembolso, rotina de pediatria, laboratório e rotinas de laboratório, o que é só particular (acupuntura, laser), o que a clínica não faz (pilates, drenagem, hidroginástica) e o que ela não autoriza (folículos, cariótipo, câmara hiperbárica, Implanon).
- **Só o médico faz:** atestado, liberação e relatório de viagem ou trabalho.

As regras ficam em `tenants/nova-gesta/medical_orders.json`.

### Quando o nome do agendamento não diz o exame

- "Procedimento", "Procedimento - Ambulatório", "Rotina preventivo" e "Ecografia ambulatorial" (sem tipo secundário) não dizem o exame. O programa lê o que a equipe lançou em **Códigos e Guia**, com a quantidade, e só aceita códigos cujo nome não deixa dúvida (`pelo_codigo` no catálogo):
  - 40901300 transvaginal; com um Doppler 40901386, transvaginal com doppler;
  - 40901203 tireoide, com o seu Doppler (por isso a transvaginal e a tireoide juntas pedem Doppler x2);
  - 40901211 x2 axilas; 40901114 mamas; 40901122 abdome total; 41301099 coleta de preventivo.
- O mesmo vale para qualquer tipo que o catálogo não reconhece: se o exame está em Códigos e Guia, valem os códigos, e o aviso diz isso.
- Código que o catálogo não sabe ler (ex.: colposcopia 41301544, Doppler que sobra, 40901211 com quantidade 1): uma pessoa, e a mensagem diz qual código.
- Antes de mandar um caso para uma pessoa, a conferência olha Códigos e Guia: **se a equipe já lançou a guia, aparece "Autorizada (equipe)"**, e não "Para uma pessoa".

### Carteirinha pela foto

Antes de pedir a guia, o programa procura a carteirinha no **agendamento**, no **cadastro** e, se não houver número digitado, nas **fotos dos
arquivos da paciente** no iGUT (deitadas ou de cabeça para baixo também). A leitura é feita pelo leitor de texto do Windows: **a foto não sai do computador**.

Nos arquivos há RG, OAB, guia e carteirinha de outras pessoas ou convênios. O número só vale se:

- a foto é do convênio do atendimento, e o número tem o tamanho certo (GDF 9 ou 14 dígitos; Saúde Caixa 16);
- logo abaixo do número está o nome **desta** paciente (a do Saúde Caixa mostra também o titular);
- pelo menos três das cinco leituras dão o mesmo número, e nenhuma dá outro;
- no Saúde Caixa, os 12 primeiros dígitos são os do "Código beneficiário" da mesma carteirinha.

Duas carteirinhas do mesmo convênio com números diferentes: uma pessoa escolhe. Só entra no **cadastro** o número com que o portal achou a
paciente e autorizou a guia; número que alguém digitou nunca é trocado. O cadastro é relido depois, para garantir que só a carteirinha mudou.
A gravação está ligada (`gravar_no_cadastro`). Testada em 30/12/2026 no iGUT real, só no cadastro de teste: GDF com 9 e com 14 dígitos e Saúde Caixa
com 16. Gravou só a carteirinha, não trocou número que já existia e recusou convênio diferente do cadastro.

Medido em 29/12/2026 com 33 pacientes que tinham foto e número digitado: 26 iguais, 7 para uma pessoa, **nenhum errado**. Desde 30/12/2026 também lê PDF, mesmo sem nome
(ficam de fora os que dizem guia, pedido, laudo, exame ou documento), e sobrenome "Nascimento" não é mais confundido com o campo "Nasc.".
Nome impresso mais curto que o do cadastro: o programa mostra o final do número, e uma pessoa confere.
Convênio novo: acrescente a carteirinha dele em `carteirinhas`, no catálogo, e meça antes de usar.

### Laboratório e o que não pede guia

Pular o pedido médico não é pular a guia: uma consulta não tem pedido, mas tem guia. Já laboratório, vacina, "só particular" e o que a
clínica não faz **não pedem guia nenhuma** (`sem_guia` nas regras de `pular` e `agendas_sem_guia`, no catálogo). No painel aparecem como
**"Não pede guia"**. Em 29/12/2026, sem essa trava, duas agendas de laboratório saíram com a guia de consulta (10101012) no Saúde Caixa e foram canceladas.

Para cancelar no Saúde Caixa são **dois passos**, na tela Cancelamento: "Cancelar Guia" e depois "Cancelar Autorização". O portal diz
"Cancelamento efetuado com sucesso" já no primeiro, com a autorização ainda valendo. A prova é a guia sair da tela Cancelamento (`cancel_guide`).

### Onde o programa acha o código, quando a equipe não lançou

Na ordem (o que a equipe lança em Códigos e Guia sempre vale mais):

1. **Códigos e Guia** do atendimento.
2. **Códigos aprendidos** com as guias da equipe (`scripts/aprender_codigos.py`, `data/codigos_aprendidos.json`).
3. **Código da regra** (`tuss` no catálogo), que pode ser diferente por convênio, como a equipe faz em cada um. Exemplo: endovaginal do 1º trimestre 40901297 nos dois; nutrição com 4 códigos no GDF e 3 no Saúde Caixa.

**A lista certa é a tabela do convênio: Config > Tabelas > (convênio) > editar > aba Códigos.** O programa lê a tabela inteira
(GDF e Saúde Caixa em menos de 1 segundo cada) uma vez por hora e confere nela. O mapa convênio → tabela é `tabelas_igut`, no catálogo;
convênio novo: acrescente uma linha ali. Código que não está na tabela (ex.: fono e nutrição no Saúde Caixa) ainda pode valer pelas listas do atendimento:

O código só vale se o convênio aceita. Isso quer dizer: estar nas listas da clínica na janela **Códigos** do iGUT ("Códigos para Atendimento" e "-TIPO-") **ou** na tabela completa do convênio (o botão Buscar dessa janela). No Saúde Caixa, as ecografias só estão na tabela completa, e as terapias só nas listas.

O COMBO lançado com quantidade 1 (como no Saúde Caixa) é reconhecido pelo conjunto inteiro de códigos (`conjuntos` no catálogo).

### Terapias do mês (GDF e Saúde Caixa)

Cada pacote tem o seu convênio e o seu código (`pacotes_mensais` no catálogo):

| Convênio | Terapia | Guia do mês |
| :--- | :--- | :--- |
| GDF | Fisioterapia, fono e psicologia | Códigos da última guia da paciente no GDF; quantidade = sessões do mês; tipo "03 - Outras Terapias". Paciente nova: só a consulta da especialidade, x1 |
| Saúde Caixa | Fisioterapia, fono e psicologia | Mesmos códigos e quantidades da última guia autorizada; outra guia só quando as sessões dela acabam. Paciente nova: `primeira_guia`, lida nas guias da equipe (psicologia sem guia anterior fica com uma pessoa) |

Se o portal já tem a guia do mês, o programa só a acompanha.

### Fisioterapia no GDF: uma guia por mês

Como a equipe sempre fez (histórico do GDF, set a dez/2026): **uma guia por paciente por mês**, com todas as sessões do mês como quantidade (`pacote_mensal` no catálogo).

- A guia vai com a primeira sessão do mês de hoje em diante; as outras sessões aparecem como **"Na guia do mês"** e não pedem nada.
- A quantidade é o número de sessões da paciente no mês, na agenda do iGUT.
- Os códigos são copiados da **última guia de fisioterapia da paciente no GDF** (sessão 50000179 + eletroestimulação 20203020 + biofeedback 20103131 ou dinamometria 40104010). Sem guia anterior, a equipe decide.
- Se o GDF já tem a guia de fisioterapia do mês (pedida a partir da última semana do mês anterior), o programa **não envia outra**: só acompanha a que existe.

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

Antes de preencher, o programa olha o Prontuário, sem abrir atendimento: a aba Exames e a aba Relatórios, onde muitos pedidos são escritos à mão. Só oferece um pedido dos últimos 30 dias, da mesma paciente, com o mesmo exame e com assinatura digital do Dr. Marcondes ou do médico do atendimento. Quem decide usar é a pessoa. Pedido inativado, sem assinatura ou já usado em outro atendimento não entra.

A triagem e a coleta são de cada consulta: só vale o pedido feito depois da consulta anterior da paciente. Conferido em 96 pedidos reais: 83 passaram nessa regra, e os outros 13 eram de uma consulta anterior.

### DIU e pólipo: o médico escreve, o programa usa

Nesses dois, o próprio médico escreve o pedido em Relatório, com o código e o CID, e assina. O programa **nunca** escreve este pedido. Ele:

1. procura no portal a guia que a equipe já pediu (DIU hormonal e não hormonal valem como o mesmo procedimento) e usa essa;
2. se não há guia, usa o pedido assinado, com o código e o CID que o médico pôs; no GDF, o DIU leva também o dispositivo (Mirena ou Kyleena);
3. se falta o pedido, o CID ou o dispositivo, diz o que falta e para.

**Pólipo no GDF:** em 30/12/2026 o portal recusou o código 31303072 na guia de SP/SADT, como Exame e como Pequena Cirurgia ("incompatível com o
tipo de guia solicitado"). O programa não tenta de novo: a equipe confirma com o GDF qual guia ou código usar.

### Regras confirmadas em 30/12/2026

- **TJDFT nunca leva triagem** (dá glosa). A consulta e o preventivo continuam.
- **Dra. Ellen** pede preventivo só se não houve coleta nos últimos 30 dias. O programa olha os códigos de todas as consultas da paciente no período,
  com qualquer profissional, e as guias de coleta guardadas. Se não conseguir ler, para e avisa: não supõe que não houve.
- **Aviso vermelho do GDF** no lugar da guia: o motivo vai para a tela, e o atendimento não fica marcado como enviado.
- O número da guia é lido na tela "Códigos e Guia", e não no registro de alterações, que pode estar atrasado.

## Uma guia para cada pedido

Nas guias que a equipe já autorizou, a consulta vai sozinha, e a triagem, a coleta e o exame feitos nela têm guia própria. O sistema faz igual:

| Guia | Código | Pedido |
| :--- | :--- | :--- |
| Consulta | o da consulta, como antes | não precisa |
| Triagem | 41401514 (oximetria não invasiva) | o da triagem |
| Coleta de preventivo | 41301099 | o da coleta |
| Exame feito na consulta | o que está na guia do exame, em "Códigos" | o do exame |

- A guia da consulta não espera as outras.
- **Falta lançar à mão:** o sistema guarda o PDF da guia da triagem, da coleta ou do exame no iGUT, mas o número dela uma pessoa ainda precisa digitar, em "Códigos", na aba dessa guia. A mensagem de guia autorizada lembra disso.

## Do pedido à autorização

- O PDF vai para `03_Pedidos_Medicos` com o nome `AAAA-MM-DD_pedido_medico_igut-<número do atendimento>.pdf`; na guia separada, o número ganha `-triagem`, `-coleta` ou `-exame`. É esse nome que impede o pedido de uma guia de ser usado em outra.
- Sem pedido desse atendimento, a autorização aceita o mais recente enviado pelo CRM, como antes. Na triagem e na coleta de uma consulta, não: o que a paciente manda é de outro exame.
- Pedido com mais de 30 dias é recusado.
- **O código do exame é obrigatório.** O programa lê o código em "Códigos", no atendimento do iGUT, e o guarda junto do pedido. Se lá só houver o código da consulta, a autorização para e avisa: coloque o código do exame no iGUT.

| Convênio, quando há pedido | O que acontece hoje |
| :--- | :--- |
| GDF Saúde | O conector do GDF (sem IA) preenche a SP/SADT, anexa o PDF e envia uma vez. Testado no portal real. |
| Saúde Caixa | O conector do Saúde Caixa (sem IA, desde 28/12/2026): cabeçalho, eventos com a quantidade do iGUT, **Inserir anexos > SOLICITAÇÃO MÉDICA**, Salvar e Validar. Envio completo feito no portal real em 30/12/2026, em dois casos (nutrição com 4 códigos e obstétrica com doppler). Com pedido, ou com mais de um código, o programa relê a guia na aba **Resumo** e só diz "autorizada" se todos os códigos estiverem autorizados; se um estiver em análise, ou se não der para ler, a guia fica em análise. |
| Outros convênios | A IA entra no portal, anexa o PDF e pede a guia. Só foi testado em portal simulado. |
| Consulta sem pedido | Continua igual. |

- **Guia repetida (os dois convênios):** a equipe costuma pedir as guias dias antes e só depois lançar no iGUT (caso real: 28/12/2026, três guias do Saúde Caixa pedidas no dia, ainda fora do iGUT). Por isso, antes de pedir, o programa olha o próprio portal:
  - Saúde Caixa, consulta ou pedido: o programa lê **todas as páginas** da lista (20 por página, da mais antiga para a mais nova) e só confia nela quando mostra a busca desta paciente (ou "Nenhum registro foi encontrado"). Cada guia dos últimos 10 dias (ou desde o pedido, se for mais antigo) é aberta na aba Resumo: se tiver o mesmo código (na consulta, qualquer código de consulta 1.01.01.xxx), **para tudo** e chama uma pessoa. Guia que não abre também para.
  - GDF com pedido: guia com o mesmo código nos últimos 10 dias (ou desde o pedido) para tudo. A consulta do GDF já fazia isso.
- Saúde Caixa com pedido: O PDF tem de ter até 3 MB. O tipo de atendimento vem do código (`tipo_atendimento_com_pedido` em `portals.json`: exames → "Exames", nutrição → "Consulta", terapias → "Outras Terapias"). Guia com códigos de tipos diferentes só sai se a equipe já fez igual (`tipo_atendimento_codigos_juntos`: nutrição com bioimpedância sai como "Consulta"); código fora da tabela, CID ou código que não aparece exatamente na pesquisa do portal: para, sem enviar. Nunca escolhe "o primeiro da lista". Na janela de pesquisa do portal, só a linha da própria opção vale, e o campo é conferido depois do clique: em 30/12/2026 o programa clicava em "Cancelar", porque a tela real tem tabelas dentro de tabelas. Se o portal responde "Verifique mensagens nos campos", o programa para e mostra o campo.
- Solicitante, na guia com pedido: quem assinou o pedido. Na consulta do GDF: o médico da agenda, se o CRM dele estiver na lista do portal; se não estiver, o Dr. Marcondes. Executante: o médico da agenda.
- Nos outros convênios, é preciso ter a chave da OpenAI ou do Gemini no `.env`.
- O GDF aceita até 4 códigos por guia. O COMBO tem mais, e o sistema pede **duas guias**, divididas como a equipe sempre fez (histórico do GDF, set a dez/2026; regra em `tenants/nova-gesta/portals.json`, `guias_divididas`):
  - guia 1: transvaginal, mamas, doppler colorido e, com carótidas, doppler dos vasos cervicais;
  - guia 2: abdome total, tireoide e estruturas superficiais (axilas).
  A segunda só é pedida depois que a primeira sai (autorizada ou em análise). A primeira vai para "Códigos e Guia"; o número da segunda fica para a equipe lançar, como hoje ela faz, num segundo horário. Com um código fora dessa divisão, o sistema para e a equipe decide.
- A quantidade de cada código é a de "Códigos e Guia" no iGUT (axilas e doppler costumam ir com 2). O resumo do portal tem de mostrar a mesma quantidade, senão nada é enviado.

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
| `core/domain/medical_order_catalog.py` | Decide PREPARAR, CONFERIR ou PULAR, e separa os pedidos por guia. |
| `core/domain/order_approval.py` | A aprovação do dia: quem aprovou, quando e quais pedidos. |
| `core/connectors/igut_orders.py` | Preenche a tela. Todo clique passa por uma função que recusa salvar, assinar e finalizar, salvo para um pedido da lista aprovada no dia. |
| `core/connectors/igut_records.py` | Lê do iGUT, sem gravar: pedidos salvos, PDFs e códigos do atendimento. |
| `core/connectors/igut_tables.py` | A tabela de códigos de cada convênio (Config > Tabelas). |
| `core/connectors/card_photo.py` e `scripts/ler_foto_windows.ps1` | A carteirinha pela foto, lida no próprio computador. |
| `core/connectors/igut_patient.py` | Grava a carteirinha confirmada no cadastro da paciente. |
| `core/connectors/igut_order_pdf.py` | Confere o PDF assinado. |
| `scripts/preparar_pedidos_medicos.py` | Lista, procura pedido pronto, preenche, espera o médico e envia o PDF ao Drive. |
| `core/orchestrator/runner.py` | Cria uma guia para a consulta e uma para cada pedido dela. |
| `core/domain/medical_order_policy.py` | Diz à autorização quais atendimentos exigem pedido. |
| `core/auditor/anti_glosa.py` | Escolhe o pedido do atendimento e bloqueia se algo não bate. |
| `core/agent/browser_ai_agent.py` | A IA que opera o portal, com a trava que exige o pedido anexado. |

Testes: `.venv\Scripts\python.exe -m pytest -q`. A réplica das telas é `tests/fixtures/igut_replica.html`. Os testes nunca leem o `.env` verdadeiro.

O registro local `data/pedidos_assinados.json` guarda os dados do pedido só até o PDF chegar ao Drive. Depois fica só o número do pedido, para ele não ser usado duas vezes. Ele não vai para o GitHub.

## Em aberto

**Combinado com a clínica, ainda não feito:** o painel, com login, para aprovar a lista com um clique e mostrar os problemas até alguém resolver.

**Falta ver ou testar:**

- um dia inteiro de guias com pedido, de uma vez, nos dois convênios (em 30/12/2026 foram casos escolhidos um a um: 1 no GDF e 2 no Saúde Caixa);
- fono, fisioterapia e psicologia até a guia, nos portais reais (só a nutrição já foi, no Saúde Caixa);
- finalizar no iGUT real a consulta antiga que ficou aberta (`consulta_antiga`), começar a nova e seguir até a guia.

**Como o iGUT abre a consulta:** a página da consulta é lida (GET) e gravada (POST) no mesmo endereço, `/consultas/edit/<número>`. A trava que impede a gravação automática barra só o POST; se barrar também o GET, a tela fica parada em "Carregando".

**Perguntas para a clínica:**

1. (Respondida em 30/12/2026: ginecologista leva triagem e coleta; obstetra, só triagem.)
2. Em MPU, PF, Câmara, Proasa, E-Vida, BACEN, TRF e Serpro, só parte das consultas tem triagem. O que decide? Enquanto não houver resposta, o sistema não acrescenta triagem em nenhuma.
3. (Colposcopia e DIU respondidos: ver "DIU e pólipo".) Pólipo no GDF: qual guia ou código o convênio aceita?
4. O MAPA é pedido por escrito. O documento diz CID I10, mas um pedido já feito traz I49. Qual vale? Enquanto não houver resposta, continua CONFERIR; o Holter não serve no lugar, porque mede outra coisa.
5. "COMBO" sem a palavra carótidas são mesmo os cinco exames sem as carótidas?
6. Obstétrica com doppler junto com transvaginal, no mesmo horário: quais exames marcar? Em dois pedidos já feitos, foi um pedido só, com CID Z34, mas os exames eram os da morfológica do I trimestre. Como a agenda não diz isso, continua CONFERIR. Obstétrica simples com transvaginal não tem dúvida: um pedido só, Z34.
7. O código da consulta em `procedures_map.json` é diferente do que está nas guias já autorizadas no iGUT. Pode trocar?

| Convênio | No sistema | Nas guias do iGUT |
| :--- | :--- | :--- |
| TJDF, ginecologia | 90050690 | 90050390 |
| TJDF, pediatria | 90050288 | 90050266 |
| MPU, ginecologia | 10101012 | 700010456 |
| PF Saúde, ginecologia | 10101012 | 70010456 |
| Senado, pediatria | 000010530 | 00010707 |
| Câmara dos Deputados | vai para o portal do TJDFT, com 90050690 | 700010456 |
