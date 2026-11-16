# Bot de limpeza de mensagens

Bot de Discord que apaga as mensagens de quem usa o comando, no servidor todo ou em um canal específico.

- **Qualquer membro pode usar, mas cada pessoa só apaga as próprias mensagens.** Ninguém consegue apagar mensagens de outra pessoa.
- **O progresso fica salvo.** Se o bot cair, a limpeza continua de onde parou.
- **Há dois modos.** O rápido usa a busca do Discord. O completo lê todo o histórico.
- **O `/limpar_status` mostra o andamento e o tempo estimado** para terminar.

Este guia tem três partes:

1. [**Instalação**](#parte-1-instalação): para quem vai hospedar o bot. Faça uma vez só.
2. [**Como usar**](#parte-2-como-usar): para os membros do servidor.
3. [**Manutenção**](#parte-3-manutenção): para manter o bot no ar e resolver problemas.

---

## Parte 1: Instalação

Leva uns 10 minutos. Você precisa de:

- um computador que vai ficar ligado enquanto o bot roda (os comandos abaixo são para Windows; veja a nota no passo 3 para Linux/macOS);
- **Python 3.11 ou mais novo**. Confira com `python --version`. Se não tiver, baixe em [python.org](https://www.python.org/downloads/) e marque **"Add python.exe to PATH"** na instalação;
- permissão de **Gerenciar Servidor** no servidor do Discord onde o bot vai entrar.

### Passo 1: Baixar o código

Com git:

```powershell
git clone <url-deste-repositório> bot-discord
cd bot-discord
```

Ou baixe o ZIP do repositório, extraia e abra um terminal dentro da pasta extraída.

### Passo 2: Criar o bot no Discord

1. Acesse o [Discord Developer Portal](https://discord.com/developers/applications) e clique em **New Application**. O nome que você escolher é o nome do bot.
2. No menu da esquerda, abra **Bot** e:
   - clique em **Reset Token** e **copie o token**. Ele só aparece uma vez e funciona como a senha do bot. Não mostre para ninguém;
   - desça até **Privileged Gateway Intents**, ligue **Message Content Intent** e clique em **Save Changes**. Sem isso, o modo rápido do `/limpar` não funciona. Para bots em 100 servidores ou mais, o Discord precisa aprovar essa opção.
3. No menu da esquerda, abra **OAuth2 → URL Generator** e marque:
   - em **Scopes**: `bot` e `applications.commands`;
   - em **Bot Permissions**: **View Channels**, **Read Message History** e **Manage Messages**.
4. Copie a URL gerada no fim da página, abra no navegador, escolha o seu servidor e clique em **Autorizar**.

O bot vai aparecer offline na lista de membros. É normal, porque ele ainda não está rodando.

### Passo 3: Instalar as dependências

No terminal, dentro da pasta do projeto:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> **Linux/macOS:** troque `.venv\Scripts\python.exe` por `.venv/bin/python` neste e em todos os outros comandos deste guia.

### Passo 4: Colocar o token

Crie um arquivo chamado **`.env`** na pasta do projeto, ao lado do `bot.py`, com esta linha:

```
DISCORD_TOKEN=cole_o_token_aqui
```

Troque `cole_o_token_aqui` pelo token copiado no passo 2, sem aspas e sem espaços.

O `.env` já está no `.gitignore`, então ele não vai para o git. Se o token vazar, volte em **Bot → Reset Token** e gere outro.

### Passo 5: Ligar o bot

```powershell
.venv\Scripts\python.exe bot.py
```

Deu certo se aparecer:

```
Comandos sincronizados.
Logado como NomeDoBot#1234 (...)
```

A linha `Comandos sincronizados.` só aparece na primeira vez e quando os comandos mudam. Nas outras vezes, aparece só o `Logado como ...`.

O bot fica ligado enquanto essa janela estiver aberta. Para desligar, aperte `Ctrl+C`. Para deixar o terminal livre ou rodar o bot escondido, veja [Rodar o bot em segundo plano](#rodar-o-bot-em-segundo-plano).

### Passo 6: Testar

1. No Discord, aperte `Ctrl+R` para recarregar a lista de comandos.
2. Em qualquer canal do servidor, digite `/limpar_status`.
3. O bot deve responder **"Você não tem nenhuma limpeza em andamento."**

Pronto, o bot está funcionando. Avise os membros do servidor e mande para eles a [Parte 2](#parte-2-como-usar).

---

## Parte 2: Como usar

Qualquer membro do servidor pode usar. **Cada comando só age sobre as mensagens de quem o executa**, e só essa pessoa vê as respostas do bot.

### Comandos

| Comando | O que faz |
|---|---|
| `/limpar` | Começa a apagar as suas mensagens. |
| `/limpar_status` | Mostra quantas já foram apagadas, até que data já apagou e o tempo estimado para terminar. |
| `/limpar_retomar` | Continua a sua limpeza se ela estiver pausada. |
| `/limpar_cancelar` | Para a sua limpeza. O que já foi apagado continua apagado. |

### Opções do `/limpar`

Todas são opcionais. Para ver as opções, depois de escolher `/limpar` aperte `Tab` ou clique em "opcionais".

| Opção | O que faz |
|---|---|
| **canal** | Limpa só esse canal. Se ficar vazio, limpa o servidor todo. |
| **modo** | **rápido** (padrão): usa a busca do Discord, como o filtro "de:" do aplicativo, e vai direto nas suas mensagens. Sem um canal escolhido, também encontra mensagens em tópicos e fóruns.<br>**completo**: lê o histórico inteiro de cada canal de texto. É mais lento, mas não depende da busca. Não inclui tópicos nem fóruns. |
| **limite** | Só no modo completo: quantas mensagens recentes analisar em cada canal (de 1 a 100.000). |

Exemplos:

```
/limpar                              → tudo, no servidor todo (modo rápido)
/limpar canal:#geral                 → só no #geral
/limpar modo:completo                → lê todo o histórico de cada canal
/limpar modo:completo limite:5000    → só as últimas 5.000 mensagens de cada canal
```

### Passo a passo recomendado

1. Use **`/limpar`**.
2. Acompanhe com **`/limpar_status`**.
3. Quando terminar, o bot avisa quantas mensagens apagou.
4. A busca do Discord às vezes deixa passar algumas mensagens, principalmente as muito antigas. Se ainda sobrar alguma, rode **`/limpar modo:completo`**.

Cada pessoa só pode ter uma limpeza por vez em cada servidor.

### Quanto tempo demora

- Mensagens com **menos de 14 dias** são apagadas em lotes de até 100, e isso é rápido.
- Mensagens **mais antigas** o Discord só deixa apagar **uma por vez**. Milhares de mensagens antigas levam horas.
- Se várias pessoas estiverem limpando ao mesmo tempo, elas dividem essa fila, e cada limpeza fica mais lenta.

O `/limpar_status` mostra o **tempo estimado** a partir de uns 30 segundos de limpeza. Ele usa a velocidade real dos últimos 10 minutos. No modo rápido, a estimativa é boa. No modo completo, é aproximada, porque não dá para saber quantas mensagens faltam.

### Se a limpeza parar

Se o bot cair ou for desligado, a sua limpeza fica **pausada**. Ela não volta sozinha, e o bot não avisa. Quando o bot estiver online de novo:

1. Use `/limpar_status`. A limpeza aparece como **⏸️ pausada**.
2. Use `/limpar_retomar`. Ela continua de onde parou.

Se não quiser continuar, use `/limpar_cancelar`.

---

## Parte 3: Manutenção

### Rodar o bot em segundo plano

**Opção simples:** abra o bot em outra janela, e o terminal atual fica livre.

```powershell
Start-Process .venv\Scripts\python.exe bot.py
```

**Opção escondida:** o bot roda sem nenhuma janela e grava as mensagens em arquivos de log.

```powershell
Start-Process .venv\Scripts\python.exe "-u bot.py" -WindowStyle Hidden -RedirectStandardOutput bot.log -RedirectStandardError erros.log
```

- Para acompanhar o log ao vivo:
  ```powershell
  Get-Content bot.log -Wait
  ```
- Para desligar o bot:
  ```powershell
  Get-Process python | Where-Object Path -like "*bot-discord*" | Stop-Process
  ```

Desligar o bot à força não perde mensagens. As limpezas em andamento ficam pausadas, e quem estava limpando usa `/limpar_retomar` quando o bot voltar.

### Ver quem está usando o bot

No computador onde o bot roda, em outro terminal na pasta do projeto:

```powershell
.venv\Scripts\python.exe status.py
```

Mostra se o bot está online, quem está limpando agora (com o tempo estimado) e quem está com a limpeza pausada. O script só lê os arquivos locais do bot e não passa pelo Discord, então ninguém do servidor consegue usá-lo.

### Problemas comuns

| Problema | Solução |
|---|---|
| `KeyError: 'DISCORD_TOKEN'` ao ligar | O `.env` não existe, está em outra pasta ou a linha está escrita errado. Veja o [passo 4](#passo-4-colocar-o-token). |
| `discord.errors.LoginFailure: Improper token` | O token está errado ou foi trocado. Gere outro em **Bot → Reset Token** e atualize o `.env`. |
| Os comandos não aparecem no Discord | Aperte `Ctrl+R` no Discord. Confira se o bot foi convidado com o scope `applications.commands` ([passo 2](#passo-2-criar-o-bot-no-discord)). |
| A opção **modo** não aparece | Ela é opcional. Depois de escolher `/limpar`, aperte `Tab` ou clique em "opcionais". |
| "O aplicativo não respondeu" | O bot está desligado. Ligue de novo ([passo 5](#passo-5-ligar-o-bot)). |
| "O Discord recusou a busca" | O **Message Content Intent** está desligado ([passo 2](#passo-2-criar-o-bot-no-discord)). Enquanto isso, use `/limpar modo:completo`. |
| No terminal: "O índice de busca do servidor ainda está sendo preparado" | O Discord ainda está indexando o servidor. O bot espera e tenta de novo sozinho. |
| No terminal: "Discord pediu para ir mais devagar" ou "We are being rate limited" | É normal. O bot espera e continua. |
| Canal "pulado (sem permissão)" no aviso final | O bot não tem **View Channels**, **Read Message History** ou **Manage Messages** nesse canal. Ajuste as permissões do canal e rode a limpeza de novo. |
| Tópico "pulado (tópico arquivado)" | O Discord não deixa apagar mensagens em tópicos arquivados. Desarquive o tópico e rode de novo. |

### Arquivos do projeto

| Arquivo | O que é | Vai para o git? |
|---|---|---|
| `bot.py` | Código do bot | Sim |
| `status.py` | Script que mostra quem está usando o bot | Sim |
| `requirements.txt` | Dependências do Python | Sim |
| `.env` | **Token do bot. É secreto.** | Não |
| `estado.json` | Progresso das limpezas, criado pelo bot. Se apagar, as limpezas pausadas são perdidas. | Não |
| `status.json` | Quem está limpando agora, regravado a cada 5 segundos. Pode ser apagado. | Não |
| `.venv/` | Ambiente virtual do Python. Dá para recriar com o [passo 3](#passo-3-instalar-as-dependências). | Não |
