# 09 — Instalar o sistema em outro computador

Para quem vai preparar um computador novo da clínica. Não é preciso saber programação; siga a ordem.

## O que o computador precisa

- Windows 10 ou 11, com internet.
- **Python 3.11 ou mais novo**: baixe em https://www.python.org/downloads/ e, na instalação, marque **"Add python.exe to PATH"**.
- **Google Chrome**: o iGUT e o pedido médico abrem nele.
- Acesso aos mesmos logins da clínica (iGUT do médico, Google Drive e portais dos convênios).

## 1. Baixar o sistema do GitHub

O código está no GitHub da AEGIS. **O GitHub não tem senhas nem dados de pacientes**: eles ficam só no arquivo `.env` e na pasta `data`, que nunca são enviados.

- **Sem Git**: na página do repositório, clique em **Code > Download ZIP**, escolha a versão (ramificação) indicada pela equipe técnica e extraia a pasta, por exemplo em `C:\NovaGesta\Clinic-Automation`.
- **Com Git**: `git clone <endereço do repositório>` e `git checkout <ramificação indicada>`.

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
