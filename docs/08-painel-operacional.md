# 08 — Painel de guias (manual da equipe)

O painel é a tela onde a equipe carrega a agenda do dia, o médico aprova os pedidos e a automação faz os pedidos médicos e as guias, uma paciente por vez. Ele abre no navegador deste computador, em `http://127.0.0.1:8765/painel`, e não fica acessível pela internet.

## Abrir

1. Dois cliques no atalho **Painel de guias**, na área de trabalho. Se ainda não houver atalho, use `INICIAR_PAINEL.bat`, na pasta do sistema. Para criar o atalho, rode `CRIAR_ATALHO_PAINEL.bat` uma vez.
2. Abre uma janela preta, que confere o sistema, e em seguida o navegador com o painel. **Deixe a janela preta aberta**, mesmo minimizada. Fechá-la fecha o painel.
3. Na primeira vez, a janela preta pede duas senhas: a do **médico** e a da **equipe**. Anote-as em lugar seguro.

## Entrar

- **Equipe**: escolha "Equipe", escreva o seu nome e a senha da equipe. O nome aparece no histórico ("quem tirou da lista", "quem resolveu").
- **Médico**: escolha "Médico" e a senha do médico. Só este perfil aprova a lista de pedidos médicos, porque aprovar autoriza o programa a assinar com o certificado dele.

## Rotina do dia

1. **Escolha o dia ou os dias** no calendário (o painel já abre no dia seguinte; veja *Vários dias* abaixo) e clique em **Carregar lista**. O painel lê a agenda no iGUT e mostra, para cada atendimento de convênio:
   - **Pedido médico + guia**: o exame precisa de pedido; o programa faz o pedido e depois pede a guia;
   - **Só a guia**: consulta, sem pedido médico;
   - **Uma pessoa confere**: a agenda não diz com clareza o que fazer. O programa não mexe nesse atendimento.
2. Se quiser, clique em **Conferir sem gravar**. O painel diz, em cada linha, o que faria: se já existe guia, se falta código, se falta o login do portal… Nada é gravado nem enviado.
3. **Tire da lista** quem não deve ser feito (botão *Tirar* na linha). Dá para devolver depois.
4. O **médico** entra e clica em **Aprovar pedidos**. A aprovação vale 30 dias, só para aqueles pedidos: se um pedido mudar depois, ele não é feito sem nova aprovação.
   - **Aprovar tudo por 30 dias**: o médico aprova de uma vez todos os pedidos que o programa conseguir montar nesse prazo, sem olhar um por um. Só o perfil do médico liga, e ele pode encerrar quando quiser. O que está em "uma pessoa confere" continua parado. Fica registrado quem ligou, quando e até que dia vale.
5. Abra o iGUT: clique no selo **iGUT** no alto da tela. Se o Chrome do iGUT estiver fechado, o painel abre. Entre com o login do médico. O selo fica **iGUT: pronto**.
6. Clique em **Iniciar**. A automação faz uma paciente por vez: pedido assinado no iGUT, PDF no Drive, guia no convênio, PDF da guia no Drive e número no iGUT.

## Agenda no iGUT (sem carregar a lista)

O quadro **Agenda no iGUT**, abaixo dos números, mostra de hoje até 7, 14 ou 30 dias à frente quantos atendimentos estão agendados, quantos já estão como **Autorizado** na agenda do iGUT e quantos **faltam**. Conta só os convênios que o sistema faz (hoje, o GDF e o Saúde Caixa) e não conta particular.

- Não precisa carregar a lista: lê direto a agenda do iGUT, em uns 20 segundos. Fica guardado por 10 minutos e se atualiza sozinho; o botão **Atualizar** lê na hora.
- **Precisam de alguém**: agenda com Retorno, Em análise ou Carteirinha vencida.
- Guia que está em análise no portal ainda conta como falta, porque a agenda só muda para Autorizado quando a guia sai.
- No calendário, cada dia mostra num número laranja quantos faltam. Clicar no cartão de um dia leva a ele no calendário.

## Só um computador por vez

Cada computador tem o próprio banco do painel: a lista, a aprovação do médico, o histórico, os problemas e as respostas da aba Perguntas ficam só nele. O que o sistema grava no iGUT, no Drive e no portal aparece para todos: uma guia autorizada num computador aparece como **Autorizada** no outro, e ele não pede de novo.

O risco está em **dois computadores rodando ao mesmo tempo**: os dois podem pegar a mesma paciente antes de a guia chegar ao iGUT. Por isso, **só um computador por vez aperta Iniciar**. Os outros podem carregar a lista e acompanhar. O painel lembra disso na faixa laranja perto dos botões e ao clicar em Iniciar. Como proteção extra, antes de pedir uma guia o sistema olha o próprio portal do convênio, que é o mesmo para todos:
- o portal é visto de novo **logo antes de enviar**, porque a equipe pode ter pedido nesse meio tempo;
- cada guia encontrada passa pelas regras de *Antes de pedir uma guia*, abaixo.

## Antes de pedir uma guia

O sistema olha três lugares: o **portal do convênio**, **Códigos e Guia** e **Arquivos e Imagens**, no iGUT. Se um deles não abrir, ele não pede. Vale para o GDF e para o Saúde Caixa.

| A guia que ele achou | O que ele faz |
| :--- | :--- |
| Mesmo procedimento, livre e válida no dia | Usa essa. Não pede outra. |
| Já usada em um atendimento feito | Pede nova, depois de ver se não é retorno. |
| É de outro atendimento marcado | Pede nova. |
| Em análise | Espera. |
| Vencida ou cancelada | Pede nova. Se o portal diz "executada" e a paciente não veio a nenhuma consulta depois dela: chama uma pessoa. |
| Negada | Chama uma pessoa. |
| O convênio pediu documentos | Chama uma pessoa, com o que falta e o prazo (no Saúde Caixa, 2 dias úteis). |
| De um atendimento desmarcado ou com falta | Usa, se for do mesmo procedimento. Na consulta, só se for do mesmo médico; de outro médico, pede nova. |
| De um atendimento passado que ninguém finalizou | Pede nova. |
| Pedida há mais de 30 dias e fora de qualquer atendimento no iGUT | Pede nova. |
| Não dá para saber de qual atendimento é, e a paciente já foi atendida depois dela | Pede nova (Lucas, 30/12/2026). |
| Os sinais não combinam | Chama uma pessoa, com os números e as datas. |

"Executada" sozinho não quer dizer usada: no GDF, a guia fica assim segundos depois do pedido (em 30/12/2026, as 21 guias de consultas que ainda iam acontecer já apareciam assim). Só conta como usada se houve atendimento depois. Atendimento em *Finalizado*, *Fila de Espera* ou *Em Andamento* conta como feito.

Quando a equipe não lança o número no iGUT, o sistema faz a conta: **cada atendimento feito gasta uma guia, a mais antiga que servia**. Na consulta, compara o médico. Em triagem, coleta e exames, compara o procedimento, porque o nome na guia é o de quem assinou o pedido, e não o de quem atendeu. Laboratório e medicação não gastam guia da clínica. Também contam como usadas a triagem e a coleta de uma consulta já feita que não tinha horário próprio para elas na agenda, e as que receberam em *Códigos e Guia* o mesmo número da consulta do dia.

No Saúde Caixa, o exame que passa pela auditoria continua "Aberta" na tela principal da guia, mesmo depois de autorizado. A resposta fica na aba **Resumo**, e é ela que o sistema lê.

**Retorno** é a consulta com o mesmo profissional pouco tempo depois da última: até 15 dias, não pede guia; depois disso, pede uma nova. Vale para o GDF e para o Saúde Caixa. Pré-natal e sessões (fisioterapia, fono, psicologia) não entram nessa regra.

## Vários dias

Como na reserva de hotel: clique no primeiro dia e depois no último, e o painel escolhe todos os dias do meio. Também dá para ir clicando um por um (15, 16, 17...). Para recomeçar, clique num dia anterior ou dentro do intervalo.

São até 31 dias de uma vez. O limite existe porque carregar a lista leva alguns minutos por dia (ela abre cada atendimento no iGUT): 31 dias já dão mais de uma hora só para carregar, com o iGUT ocupado nesse tempo. Para só saber quantos faltam, use o quadro **Agenda no iGUT**, que é rápido.

- **Carregar**, **Conferir**, **Aprovar** e **Iniciar** valem para todos os dias escolhidos. Cada linha mostra a data.
- Cada dia continua com a **sua** lista, a **sua** aprovação do médico e a **sua** execução no Histórico.
- A automação faz **um dia depois do outro**. Se alguém clicar em **Parar** durante um dia, os dias seguintes não começam e ficam como estavam.

## Tempo estimado

No quadro **Progresso** aparece quanto falta para fazer os pendentes, e, durante a execução, a hora em que deve terminar. A conta é: cada paciente que falta vezes o tempo que uma paciente leva **neste computador**. Para isso, o painel guarda quanto cada paciente levou e usa a média das últimas. Paciente com pedido novo e paciente só com guia são contadas à parte. Antes da primeira execução, usa a estimativa do manual: 4 minutos com pedido novo e 2 minutos só com guia. Portal lento ou fora do ar aumenta o tempo.

## Explicações na tela

Passe o mouse sobre um botão, um número ou um passo para ver o que ele faz. Se o botão estiver desligado, a explicação diz também **por quê** (por exemplo: *"Clique em Conferir sem gravar antes"*).

## Filtros da lista

Acima da tabela dá para procurar por paciente, convênio ou tipo, e filtrar por **situação**, **especialidade** e **profissional**. A caixa *Mostrar também os convênios que o sistema ainda não faz* traz de volta os atendimentos de convênios sem automação, só para consulta.

## As abas

| Aba | Para que serve |
| :--- | :--- |
| **Lista do dia** | Os atendimentos do dia, o que o sistema fará em cada um e a situação de cada guia. |
| **Problemas** | O que precisa de uma pessoa, com o motivo. |
| **Histórico** | Cada execução: quem iniciou, quando, quantas autorizadas e quantos problemas. |
| **Perguntas** | O que o sistema ainda precisa saber da equipe (códigos, CIDs, cadastros, guias em análise...). Cada pessoa responde do seu jeito; a resposta fica com o nome e a data e só vira regra depois de conferida por quem cuida do sistema. |
| **Guias no sistema** | Todas as guias que a automação já pediu para o dia escolhido e como estão agora. |

## Os botões

| Botão | O que faz |
| :--- | :--- |
| **Iniciar** | Começa pelos atendimentos que ainda não foram feitos. |
| **Pausar** | Termina a paciente atual e espera. Nunca para no meio de um salvamento no iGUT ou de um envio ao convênio. |
| **Retomar** | Continua de onde parou, sem refazer quem já foi feito. Também serve depois de **Parar**. |
| **Parar** | Termina a paciente atual e encerra a execução. Nada fica pela metade; o que faltou fica como *Aguardando*. |
| **Pedir guia nova** | Aparece quando o iGUT tem uma guia vencida. Use só quando a equipe confirmar que precisa de outra. |
| **Ver** | Mostra o atendimento e o passo a passo do que a automação fez com ele. |

## Os números do alto

- **Na lista**: atendimentos de convênio do dia, sem os que foram tirados.
- **Autorizadas**, **Em análise** e **Negadas**: respostas dos convênios.
- **Pendentes**: ainda não foram feitos.
- **Problemas abertos**: precisam de uma pessoa; ficam até alguém marcar como resolvido.
- **Progresso**: quantos já foram feitos.

Os números vêm do banco da automação. Sem lista, tudo fica em zero. A aba **Guias no sistema** mostra a mesma contagem que o resumo da API (`/api/v1/summary`), porque os dois leem o mesmo banco.

## Problemas

Vão para a aba **Problemas**, com o motivo: guia negada, documento faltando, PDF de outra pessoa, nome ou CPF diferente, portal fora do ar, falta de código ou de login… Depois de resolver (por exemplo, a equipe autorizou à mão), clique em **Marcar como resolvido** e escreva o que foi feito. Fica registrado quem resolveu e quando. Quando a causa some (por exemplo, a guia aparece no iGUT), o problema se fecha sozinho na próxima conferência.

## O que o sistema nunca faz

- Assinar pedido sem a aprovação do médico, do dia ou a geral de 30 dias.
- Pedir guia de novo quando o iGUT ou o portal já têm uma (válida, em análise ou enviada). Se o envio foi interrompido, ele procura no portal antes de qualquer coisa.
- Anexar pedido de outra paciente: o PDF é conferido (nome e CPF) antes de ir para o convênio.
- Emitir atestado, liberação ou relatório de viagem ou trabalho.
- Inventar código, CID ou exame: na dúvida, o atendimento vai para uma pessoa.

## Como a lista é percorrida (processamento em massa)

Avaliamos três formas:

| Forma | Velocidade | Risco de misturar pacientes | Retomar depois de cair |
| :--- | :--- | :--- | :--- |
| Uma etapa para todas (todos os pedidos, depois todas as guias) | Boa | Médio: muita coisa aberta ao mesmo tempo | Difícil: cada paciente fica em uma etapa diferente |
| Várias pacientes ao mesmo tempo | A maior | **Alto**: o iGUT é uma só janela, com um só login | Difícil |
| **Uma paciente por vez, do começo ao fim** | Suficiente (2 a 4 min por paciente) | **Nenhum**: só existe uma paciente aberta | **Simples**: cada passo fica gravado |

Escolhemos **uma paciente por vez, do começo ao fim**. A segurança entre pacientes vale mais que a velocidade, e a execução pode rodar sozinha, de madrugada ou durante o dia, com o painel mostrando tudo. Cada passo fica gravado (pedido assinado, PDF no Drive, envio ao convênio, número da guia), então rodar de novo nunca repete o que já foi feito. Se o programa fechar no meio, o atendimento aparece como *Interrompido* e entra de novo na próxima execução, conferindo o portal antes de qualquer reenvio.

Regras das guias:
- **Já autorizada** no iGUT: não pede outra e passa para a próxima.
- **Em análise**: só acompanha pelo número; nunca cria outra.
- **Envio interrompido**: procura a guia no histórico do portal antes de qualquer reenvio.
- **Divergência** (nome, CPF, carteirinha, código, CID ou profissional): para aquele atendimento e abre um problema no painel.
