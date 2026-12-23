# 07 — Pedido médico no iGUT

`5_PREPARAR_PEDIDOS_MEDICOS.bat` lê a agenda do dia seguinte, separa o que precisa de pedido, preenche o pedido no iGUT e **para antes de salvar**. Salvar assina com o certificado do médico; por isso a conferência e o clique são dele.

| Arquivo | Papel |
| :--- | :--- |
| `tenants/nova-gesta/medical_orders.json` | Regras editáveis: exame, grupo, subgrupo, CID e modelo de relatório. |
| `core/domain/medical_order_catalog.py` | Decide PREPARAR, CONFERIR ou PULAR. |
| `core/connectors/igut_orders.py` | Preenche a tela. Não tem função de salvar nem de finalizar. |
| `scripts/preparar_pedidos_medicos.py` | Lista, preenche e envia o PDF ao Drive (`03_Pedidos_Medicos`). |

O programa para e avisa quando: o login não é o do médico do pedido, o CPF não bate, a consulta aberta não é de hoje, o convênio é outro, já há pedido começado, ou o CID não é o esperado.

## Teste com o paciente de teste

    .venv\Scripts\python.exe scripts\preparar_pedidos_medicos.py --cpf CPF_DO_TESTE --data AAAA-MM-DD --incluir-particular --preparar

Preencher abre um atendimento no iGUT, mesmo sem salvar o pedido. Use só o paciente de teste até validar.

## Situação

- Testado em uma réplica das telas feita a partir do vídeo de 23/12/2026; **ainda não testado no iGUT real**.
- O PDF do pedido é baixado do iGUT à mão e arrastado para a janela do programa.
