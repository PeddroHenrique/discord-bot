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

Pronto, o bot está funcionando.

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
---

## Parte 3: Manutenção

### Ver quem está usando o bot

No computador onde o bot roda, em outro terminal na pasta do projeto:

```powershell
.venv\Scripts\python.exe status.py
```

Mostra se o bot está online, quem está limpando agora (com o tempo estimado) e quem está com a limpeza pausada. O script só lê os arquivos locais do bot e não passa pelo Discord, então ninguém do servidor consegue usá-lo.
