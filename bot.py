import asyncio
import hashlib
import json
import os
import time
from collections import deque
from datetime import timedelta
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["DISCORD_TOKEN"]

# Arquivo onde o progresso fica salvo (na mesma pasta do bot.py)
STATE_FILE = Path(__file__).with_name("estado.json")

# Retrato de quem está limpando agora, regravado a cada STATUS_INTERVAL
# segundos. Só serve para o status.py (terminal); o bot nunca o lê.
STATUS_FILE = Path(__file__).with_name("status.json")
STATUS_INTERVAL = 5.0

# O Discord só apaga em lote mensagens com menos de 14 dias (margem de 5 min)
BULK_MAX_AGE = timedelta(days=14) - timedelta(minutes=5)

# O rate limit do Discord é por canal, então processar vários canais ao mesmo
# tempo multiplica a velocidade. É um limite do bot inteiro (somando todas as
# limpezas), para não esbarrar no limite global de ~50 requisições/s.
CANAIS_SIMULTANEOS = 8

# Exclusões individuais (mensagens com 14+ dias) em voo ao mesmo tempo, no bot
# INTEIRO (somando todos os canais e limpezas). O Discord tem um limite
# escondido para apagar mensagens antigas que não aparece nos cabeçalhos;
# mandar várias em paralelo só gera uma enxurrada de erros 429.
EXCLUSOES_SIMULTANEAS = 1

# Se o Discord continuar respondendo 429 mesmo depois das 5 tentativas do
# discord.py, esperamos e tentamos de novo (em vez de desistir do canal).
# A espera dobra a cada falha seguida, até este máximo (segundos).
ESPERA_429_MAX = 60.0

# Quantas páginas (de 100 mensagens) o leitor pode ficar à frente do apagador.
# Só guarda IDs, então é leve; limita o quanto se relê se o bot cair.
FILA_MAX_PAGINAS = 200

# Quantas páginas já lidas o apagador junta para processar de uma vez
# (permite apagar as antigas de várias páginas em paralelo).
LOTE_PAGINAS = 20

# Intervalo mínimo entre gravações de checkpoint no disco (segundos).
# Se o bot cair, no pior caso ele reanalisa alguns lotes — nada é perdido.
SAVE_INTERVAL = 5.0

# Tempo máximo que mensagens recentes ficam esperando para formar um lote
# de exclusão. Sem isso, um usuário com poucas mensagens recentes ficaria
# com "0 apagadas" até o bot ler o canal inteiro.
FLUSH_MAX_WAIT = 3.0

# Tempo estimado: a velocidade é medida nos últimos JANELA_VELOCIDADE segundos,
# e só é mostrada depois de pelo menos MEDICAO_MINIMA segundos de dados.
JANELA_VELOCIDADE = 600.0
MEDICAO_MINIMA = 30.0


class Velocidade:
    """Mede quantos itens por segundo um contador anda, numa janela recente."""

    def __init__(self, valor_inicial: int = 0):
        self.amostras: deque[tuple[float, int]] = deque([(time.monotonic(), valor_inicial)])

    def registrar(self, valor: int):
        agora = time.monotonic()
        self.amostras.append((agora, valor))
        # descarta amostras velhas, mas sempre guarda ao menos duas
        while len(self.amostras) > 2 and agora - self.amostras[1][0] > JANELA_VELOCIDADE:
            self.amostras.popleft()

    def por_segundo(self) -> Optional[float]:
        t0, v0 = self.amostras[0]
        _, v1 = self.amostras[-1]
        dt = time.monotonic() - t0  # até agora: se travou, a velocidade cai
        if dt < MEDICAO_MINIMA:
            return None
        return (v1 - v0) / dt


def formatar_duracao(segundos: float) -> str:
    if segundos < 60:
        return "menos de 1 min"
    minutos = round(segundos / 60)
    if minutos < 60:
        return f"~{minutos} min"
    horas, minutos = divmod(minutos, 60)
    if horas < 48:
        return f"~{horas} h {minutos:02d} min"
    return f"~{horas // 24} dias e {horas % 24} h"


class State:
    """Guarda as limpezas em andamento em disco."""

    def __init__(self, path: Path):
        self.path = path
        self.data = {"jobs": {}, "commands_hash": None}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text("utf-8")))
            except json.JSONDecodeError:
                print(f"Aviso: {path.name} está corrompido; começando do zero.")
        self._migrate()
        self._last_save = 0.0
        self._dirty = False

    def _migrate(self):
        # Sobras do antigo /autoapagar e do antigo /configurar_cargo, que foram removidos
        self.data.pop("auto_delete", None)
        self.data.pop("roles", None)

        for job in self.jobs.values():
            # Limpezas de antes do modo de busca existir eram todas "completo"
            job.setdefault("modo", "completo")
            # Formato antigo: um único checkpoint ("before"/"scanned") para channels[0]
            if "progress" in job:
                continue
            progress = {}
            if job.get("channels") and (job.get("before") or job.get("scanned")):
                progress[str(job["channels"][0])] = {
                    "before": job.get("before"),
                    "scanned": job.get("scanned", 0),
                }
            job["progress"] = progress
            job.pop("before", None)
            job.pop("scanned", None)

    def save(self, force: bool = True):
        now = time.monotonic()
        if not force and now - self._last_save < SAVE_INTERVAL:
            self._dirty = True
            return
        # Escreve num arquivo temporário e troca, para nunca deixar o JSON pela metade
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), "utf-8")
        os.replace(tmp, self.path)
        self._last_save = now
        self._dirty = False

    def flush(self):
        if self._dirty:
            self.save()

    @property
    def jobs(self) -> dict:
        return self.data["jobs"]


async def com_retry(fazer):
    """Executa a requisição e, se ela falhar com 429 (rate limit), espera e
    repete até dar certo. Outros erros (sem permissão, não encontrada...)
    sobem normalmente."""
    espera = 5.0
    while True:
        try:
            return await fazer()
        except discord.HTTPException as e:
            if e.status != 429:
                raise
            print(f"Discord pediu para ir mais devagar; tentando de novo em {espera:.0f}s.")
            await asyncio.sleep(espera)
            espera = min(espera * 2, ESPERA_429_MAX)


def can_purge(channel: discord.TextChannel) -> bool:
    p = channel.permissions_for(channel.guild.me)
    return p.view_channel and p.read_message_history and p.manage_messages


class PurgeBot(discord.Client):
    def __init__(self):
        # max_messages=None: o bot não usa o cache de mensagens do gateway,
        # então não gasta memória/CPU guardando as últimas 1000 mensagens.
        super().__init__(intents=discord.Intents.default(), max_messages=None)
        self.tree = app_commands.CommandTree(self)
        self.state = State(STATE_FILE)
        self.tasks: dict[str, asyncio.Task] = {}
        # Vagas de canal compartilhadas por TODAS as limpezas em andamento
        self.channel_slots = asyncio.Semaphore(CANAIS_SIMULTANEOS)
        # Vagas de exclusão individual, também compartilhadas pelo bot inteiro
        self.delete_slots = asyncio.Semaphore(EXCLUSOES_SIMULTANEAS)
        # Progresso em memória: job -> canal -> info (ver purge_channel)
        self.live: dict[str, dict[int, dict]] = {}
        # Progresso em memória do modo busca: job -> info (ver search_job)
        self.live_busca: dict[str, dict] = {}
        self._resumed = False

    async def setup_hook(self):
        # Sincronizar os comandos é lento e tem rate limit apertado;
        # só sincroniza quando a definição dos comandos mudou.
        payload = [c.to_dict(self.tree) for c in self.tree.get_commands()]
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        if self.state.data.get("commands_hash") != digest:
            await self.tree.sync()
            self.state.data["commands_hash"] = digest
            self.state.save()
            print("Comandos sincronizados.")
        self._status_task = asyncio.create_task(self.publicar_status())

    async def close(self):
        self.state.flush()
        task = getattr(self, "_status_task", None)
        if task:
            task.cancel()
        try:
            self.gravar_status(online=False)
        except OSError:
            pass
        await super().close()

    # ---------- status.json (para o status.py no terminal) ----------

    async def publicar_status(self):
        while True:
            try:
                self.gravar_status(online=True)
            except OSError as e:
                print(f"Não consegui gravar {STATUS_FILE.name}: {e}")
            await asyncio.sleep(STATUS_INTERVAL)

    def gravar_status(self, online: bool):
        limpezas = {}
        for key, job in self.state.jobs.items():
            guild = self.get_guild(job["guild_id"])
            user = self.get_user(job["user_id"])
            limpezas[key] = {
                "usuario": job.get("user_nome") or (user.name if user else None),
                "servidor": guild.name if guild else job.get("guild_nome"),
                "rodando": online and self.is_running(key),
                "tempo_estimado": self.tempo_estimado(key, job),
            }
        dados = {"online": online, "atualizado": time.time(), "limpezas": limpezas}
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(dados, indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, STATUS_FILE)

    def tempo_estimado(self, key: str, job: dict) -> Optional[str]:
        if not self.is_running(key):
            return None
        if job["modo"] == "busca":
            info = self.live_busca.get(key)
            eta = estimar_busca(info)[1] if info else None
        else:
            # canais rodam em paralelo: o mais demorado dá o tempo
            etas = [estimar_canal(i) for i in self.live.get(key, {}).values()]
            etas = [e for e in etas if e is not None]
            eta = max(etas) if etas else None
        return formatar_duracao(eta) if eta is not None else None

    async def on_ready(self):
        print(f"Logado como {self.user} ({self.user.id})")
        # on_ready pode disparar de novo em reconexões; só registra uma vez.
        # Limpezas interrompidas NÃO são retomadas sozinhas e ninguém é avisado:
        # elas aparecem como pausadas no /limpar_status até alguém usar
        # /limpar_retomar (ou /limpar_cancelar).
        if not self._resumed:
            self._resumed = True
            for job in self.state.jobs.values():
                guild = self.get_guild(job["guild_id"])
                nome = guild.name if guild else job["guild_id"]
                print(
                    f"Limpeza pausada em '{nome}': usuário {job['user_id']}, "
                    f"{job['total']} apagadas, {resumo_restante(job)}."
                )

    def is_running(self, key: str) -> bool:
        task = self.tasks.get(key)
        return task is not None and not task.done()

    # ---------- limpeza com checkpoint ----------

    def start_job(self, key: str, interaction: Optional[discord.Interaction] = None):
        task = self.tasks.get(key)
        if task and not task.done():
            return
        self.tasks[key] = asyncio.create_task(self.run_job(key, interaction))

    async def run_job(self, key: str, interaction: Optional[discord.Interaction]):
        try:
            job = self.state.jobs.get(key)
            if job is None:
                return
            guild = self.get_guild(job["guild_id"])
            if guild is None:  # o bot saiu do servidor
                self.state.jobs.pop(key, None)
                self.state.save()
                return

            if job["modo"] == "busca":
                await self.search_job(guild, job, key)
            else:
                async with asyncio.TaskGroup() as tg:
                    for ch_id in list(job["channels"]):
                        tg.create_task(self.process_channel(guild, ch_id, job, key))

            if self.state.jobs.pop(key, None) is None:  # cancelado no meio
                return
            self.state.save()
            await self.notify(job, interaction)
        finally:
            if self.tasks.get(key) is asyncio.current_task():
                self.tasks.pop(key, None)
                self.live.pop(key, None)
                self.live_busca.pop(key, None)

    async def process_channel(self, guild: discord.Guild, ch_id: int, job: dict, key: str):
        async with self.channel_slots:
            if key not in self.state.jobs:
                return
            ch = guild.get_channel(ch_id)
            if isinstance(ch, discord.TextChannel) and can_purge(ch):
                # Pula sem nenhuma requisição: canal vazio, ou cuja última mensagem
                # é anterior à criação da conta do usuário (IDs são cronológicos).
                if ch.last_message_id is not None and ch.last_message_id > job["user_id"]:
                    try:
                        await self.purge_channel(ch, job)
                    except discord.HTTPException as e:
                        job["skipped"].append(f"{ch.mention} ({motivo_erro(e)})")
                    except Exception as e:  # não deixa um canal derrubar a limpeza toda
                        print(f"Erro inesperado em #{ch.name}: {e!r}")
                        job["skipped"].append(f"{ch.mention} (erro inesperado)")
            elif ch is not None:
                job["skipped"].append(ch.mention)

            if key not in self.state.jobs:
                return
            # canal concluído: remove da fila e descarta o checkpoint dele
            job["channels"].remove(ch_id)
            job["progress"].pop(str(ch_id), None)
            self.live.get(key, {}).pop(ch_id, None)
            self.state.save()

    async def purge_channel(self, ch: discord.TextChannel, job: dict):
        """Limpa um canal com dois trabalhadores independentes:

        - o LEITOR percorre o histórico (100 por requisição) e põe numa fila só
          os IDs das mensagens do usuário, sem nunca esperar exclusões;
        - o APAGADOR consome a fila: recentes em lotes de até 100 (bulk delete),
          antigas uma a uma, várias em paralelo.

        Leitura e exclusão usam rotas com rate limits separados, então o tempo
        total fica perto do maior dos dois, e não da soma. O checkpoint só avança
        até a última página cujas mensagens já foram TODAS apagadas.
        """
        http = self.http
        ch_id = ch.id
        user_id = job["user_id"]
        alvo = str(user_id)  # a API devolve IDs como texto; compara sem converter
        limit = job["limit"]
        prog = job["progress"].setdefault(str(ch_id), {"before": None, "scanned": 0})
        # Progresso em memória para o /limpar_status e o terminal:
        # até onde o LEITOR chegou e quantas mensagens do usuário ele achou,
        # e quantas o APAGADOR já processou (achadas - feitas = na fila).
        info = {"lidas": prog["scanned"], "lido_ate": None, "achadas": 0, "feitas": 0}
        # Para o tempo estimado: mede a velocidade com que o checkpoint avança.
        # Com limite, conta mensagens lidas (o total é conhecido). Sem limite,
        # mede o recuo no tempo, até a criação do canal ou da conta do usuário,
        # o que vier depois — dali pra trás não há o que ler.
        if limit is not None:
            info["avanco"] = lambda: prog["scanned"]
            info["falta"] = lambda: limit - prog["scanned"]
        else:
            inicio = prog["before"] or discord.utils.time_snowflake(discord.utils.utcnow())
            piso = max(ch_id, user_id)
            info["avanco"] = lambda: inicio - (prog["before"] or inicio)
            info["falta"] = lambda: (prog["before"] or inicio) - piso
        info["velocidade"] = Velocidade(info["avanco"]())
        self.live.setdefault(job_key(job["guild_id"], user_id), {})[ch_id] = info
        queue: asyncio.Queue = asyncio.Queue(maxsize=FILA_MAX_PAGINAS)

        async def leitor():
            cursor, lidas = prog["before"], prog["scanned"]
            try:
                while True:
                    n = 100 if limit is None else min(100, limit - lidas)
                    if n <= 0:
                        break
                    # JSON cru: evita montar objetos Message (embeds, anexos,
                    # membros...) para milhares de mensagens que nem são do alvo
                    page = await com_retry(
                        lambda n=n, c=cursor: http.logs_from(ch_id, n, before=c)
                    )
                    if not page:
                        break
                    cursor = int(page[-1]["id"])
                    lidas += len(page)
                    ids = [int(m["id"]) for m in page if m["author"]["id"] == alvo]
                    info["lidas"] = lidas
                    info["lido_ate"] = discord.utils.snowflake_time(cursor)
                    info["achadas"] += len(ids)
                    await queue.put((cursor, lidas, ids))
                    if lidas % 5000 < len(page):
                        print(f"[#{ch.name}] {descrever_progresso(prog, info)} · "
                              f"{job['total']} apagadas no total")
                    # Fim do histórico, ou chegou antes da criação da conta do
                    # usuário: dali pra trás é impossível existir mensagem dele.
                    if len(page) < n or cursor < user_id:
                        break
            except Exception as e:
                await queue.put(e)
                return
            await queue.put(None)

        recentes: list[int] = []  # aguardando completar um bulk delete
        recentes_desde = 0.0
        marca = None              # (before, lidas) da última página já entregue

        def commit():
            if marca is not None:
                prog["before"], prog["scanned"] = marca
                info["velocidade"].registrar(info["avanco"]())
                self.state.save(force=False)

        async def apagar(ids: list[int], em_lote: bool):
            if em_lote:
                apagadas = await self.bulk_delete_ids(ch_id, ids)
            else:
                apagadas = await self.delete_ids(ch_id, ids)
            job["total"] += apagadas
            info["feitas"] += len(ids)

        async def esvaziar_recentes():
            while recentes:
                lote = recentes[:100]
                del recentes[:100]
                await apagar(lote, em_lote=True)

        leitura = asyncio.create_task(leitor())
        try:
            while True:
                # Com recentes acumuladas, espera no máximo até completar FLUSH_MAX_WAIT
                espera = None
                if recentes:
                    espera = max(0.0, FLUSH_MAX_WAIT - (time.monotonic() - recentes_desde))
                try:
                    async with asyncio.timeout(espera):
                        item = await queue.get()
                except TimeoutError:
                    await esvaziar_recentes()
                    commit()
                    continue

                # Junta o que já estiver na fila para processar de uma vez
                paginas = []
                while not (item is None or isinstance(item, Exception)):
                    paginas.append(item)
                    if len(paginas) >= LOTE_PAGINAS or queue.empty():
                        item = False  # nada de especial: só encerra o lote
                        break
                    item = queue.get_nowait()

                if paginas:
                    corte = discord.utils.time_snowflake(discord.utils.utcnow() - BULK_MAX_AGE)
                    antigas = []
                    for _, _, ids in paginas:
                        for i in ids:
                            if i > corte:
                                if not recentes:
                                    recentes_desde = time.monotonic()
                                recentes.append(i)
                            else:
                                antigas.append(i)
                    while len(recentes) >= 100:
                        lote = recentes[:100]
                        del recentes[:100]
                        await apagar(lote, em_lote=True)
                    if antigas:
                        await esvaziar_recentes()  # daqui pra trás só há antigas
                        # Em pedaços pequenos, para o total e o status andarem
                        # enquanto apaga (as exclusões já são uma por vez mesmo)
                        for k in range(0, len(antigas), 10):
                            await apagar(antigas[k:k + 10], em_lote=False)
                    marca = paginas[-1][:2]
                    if not recentes:
                        commit()

                if item is None:  # leitor terminou
                    break
                if isinstance(item, Exception):  # leitor falhou: apaga o que já leu
                    await esvaziar_recentes()
                    commit()
                    raise item

            await esvaziar_recentes()
            commit()
        finally:
            leitura.cancel()

    # ---------- modo busca ----------

    async def search_job(self, guild: discord.Guild, job: dict, key: str):
        """Modo rápido: usa a busca do Discord (como o "de:" do aplicativo) para
        ir direto nas mensagens do usuário, sem ler o histórico de cada canal.
        Também encontra mensagens em tópicos e fóruns.

        Os resultados vêm da mais nova para a mais antiga, 25 por vez. Depois de
        apagar uma página, a próxima busca pede só mensagens mais antigas que a
        última vista (max_id), então mensagens apagadas que o índice ainda não
        esqueceu não voltam a aparecer. Esse max_id é o checkpoint salvo.

        O índice de busca pode deixar passar mensagens; para garantir, existe o
        modo completo.
        """
        alvo = str(job["user_id"])
        prog = job.setdefault("busca", {"before": None})
        # restantes = total que a última busca disse faltar; feitas_na_busca =
        # quantas já tinham sido processadas naquela hora (para descontar)
        info = {"restantes": None, "feitas_na_busca": 0, "achadas": 0, "feitas": 0,
                "processadas": 0, "velocidade": Velocidade()}
        self.live_busca[key] = info
        com_erro: set[int] = set()  # canais/tópicos onde apagar falhou

        while key in self.state.jobs:
            params = [("author_id", alvo), ("include_nsfw", "true"), ("limit", "25")]
            params += [("channel_id", str(c)) for c in job["channels"]]
            if prog["before"]:
                params.append(("max_id", str(prog["before"])))
            try:
                data = await self.buscar(guild.id, params)
            except discord.Forbidden:
                job["erro"] = (
                    "O Discord recusou a busca. Confira se o **Message Content Intent** está "
                    "ligado no Developer Portal, ou use `/limpar modo:completo`."
                )
                return

            msgs = [m for grupo in data.get("messages", []) for m in grupo]
            if not msgs:
                break  # acabaram os resultados
            info["restantes"] = data.get("total_results")
            info["feitas_na_busca"] = info["feitas"]

            # A busca já filtra pelo autor, mas conferimos de novo: nunca apagar
            # mensagem de outra pessoa.
            por_canal: dict[int, list[int]] = {}
            for m in msgs:
                if m["author"]["id"] == alvo:
                    por_canal.setdefault(int(m["channel_id"]), []).append(int(m["id"]))
            info["achadas"] += sum(len(ids) for ids in por_canal.values())

            corte = discord.utils.time_snowflake(discord.utils.utcnow() - BULK_MAX_AGE)
            for ch_id, ids in por_canal.items():
                if ch_id in com_erro:
                    info["feitas"] += len(ids)
                    continue
                recentes = [i for i in ids if i > corte]
                antigas = [i for i in ids if i <= corte]
                # recentes em um lote só; antigas em pedaços de 10 para o
                # total e o status andarem enquanto apaga
                lotes = ([(recentes, True)] if recentes else []) + [
                    (antigas[k:k + 10], False) for k in range(0, len(antigas), 10)
                ]
                feitas_aqui = 0
                try:
                    for lote, em_lote in lotes:
                        if em_lote:
                            job["total"] += await self.bulk_delete_ids(ch_id, lote)
                        else:
                            job["total"] += await self.delete_ids(ch_id, lote)
                        feitas_aqui += len(lote)
                        info["feitas"] += len(lote)
                        # a velocidade conta só o que foi de fato apagado (não os pulados)
                        info["processadas"] += len(lote)
                        info["velocidade"].registrar(info["processadas"])
                except discord.HTTPException as e:
                    # ex.: tópico arquivado ou sem permissão; segue com os outros
                    com_erro.add(ch_id)
                    job["skipped"].append(f"<#{ch_id}> ({motivo_erro(e)})")
                    info["feitas"] += len(ids) - feitas_aqui

            if key not in self.state.jobs:  # cancelado no meio
                return
            prog["before"] = min(int(m["id"]) for m in msgs)
            self.state.save(force=False)

    async def buscar(self, guild_id: int, params: list[tuple[str, str]]) -> dict:
        """Faz uma busca, esperando se o índice do servidor ainda não estiver pronto."""
        route = discord.http.Route(
            "GET", "/guilds/{guild_id}/messages/search", guild_id=guild_id
        )
        while True:
            data = await com_retry(lambda: self.http.request(route, params=params))
            if isinstance(data, dict) and "messages" in data:
                return data
            # Resposta 202: o Discord ainda está indexando o servidor
            espera = (data or {}).get("retry_after") or 2
            print(f"O índice de busca do servidor ainda está sendo preparado; "
                  f"tentando de novo em {espera}s.")
            await asyncio.sleep(espera)

    # ---------- exclusão ----------

    async def bulk_delete_ids(self, ch_id: int, ids: list[int]) -> int:
        if len(ids) == 1:  # o bulk delete exige de 2 a 100 mensagens
            return await self.delete_ids(ch_id, ids)
        try:
            await com_retry(lambda: self.http.delete_messages(ch_id, ids))
            return len(ids)
        except discord.Forbidden:
            raise
        except discord.HTTPException:
            # ex.: alguma passou dos 14 dias ou já foi apagada; tenta uma a uma.
            # (429 nunca chega aqui: o com_retry insiste no próprio lote.)
            return await self.delete_ids(ch_id, ids)

    async def delete_ids(self, ch_id: int, ids: list[int]) -> int:
        """Apaga uma a uma. As vagas (delete_slots) são do bot inteiro, porque o
        limite do Discord para apagar mensagens antigas não é só por canal."""

        async def uma(msg_id: int) -> int:
            async with self.delete_slots:
                try:
                    await com_retry(lambda: self.http.delete_message(ch_id, msg_id))
                    return 1
                except discord.NotFound:
                    return 0  # já tinha sido apagada

        resultados = await asyncio.gather(*(uma(i) for i in ids), return_exceptions=True)
        for r in resultados:
            if isinstance(r, BaseException):
                raise r
        return sum(resultados)

    async def notify(self, job: dict, interaction: Optional[discord.Interaction]):
        if job.get("erro"):
            msg = (f"Limpeza interrompida depois de apagar **{job['total']}** das suas "
                   f"mensagens.\n⚠️ {job['erro']}")
        else:
            msg = f"Limpeza concluída: apaguei **{job['total']}** das suas mensagens."
            if job["modo"] == "busca":
                msg += ("\nA busca do Discord pode deixar passar algumas. Para garantir, "
                        "rode depois `/limpar modo:completo`.")
        if job["skipped"]:
            msg += "\nPulei: " + ", ".join(job["skipped"][:15])

        # 1º tenta responder no próprio comando (só funciona por 15 min)
        if interaction is not None:
            try:
                await interaction.followup.send(msg, ephemeral=True)
                return
            except discord.HTTPException:
                pass
        # senão, manda por DM para quem pediu
        try:
            user = self.get_user(job["requested_by"]) or await self.fetch_user(job["requested_by"])
            await user.send(msg)
        except discord.HTTPException:
            print(msg)


bot = PurgeBot()


def job_key(guild_id: int, user_id: int) -> str:
    return f"{guild_id}:{user_id}"


def motivo_erro(e: discord.HTTPException) -> str:
    if isinstance(e, discord.Forbidden):
        return "sem permissão"
    if e.code == 50083:  # operação em tópico arquivado
        return "tópico arquivado"
    return f"erro {e.status}"


def resumo_restante(job: dict) -> str:
    if job["modo"] == "busca":
        return "modo rápido (busca)"
    return f"{len(job['channels'])} canal(is) restante(s)"


def descrever_progresso(prog: dict, info: Optional[dict]) -> str:
    """Texto de progresso de um canal, separando leitura de exclusão.

    "apagado até" vem do checkpoint salvo: tudo daquela data para cá já foi
    apagado com certeza. A leitura costuma estar bem à frente."""
    if prog.get("before"):
        apagado = f"apagado até {discord.utils.snowflake_time(prog['before']):%d/%m/%Y}"
    else:
        apagado = "apagando as mais recentes"
    def num(n: int) -> str:
        return f"{n:,}".replace(",", ".")

    if info is None:  # limpeza pausada: só há o checkpoint
        return f"{num(prog.get('scanned', 0))} lidas · {apagado}"
    lido = f", lido até {info['lido_ate']:%d/%m/%Y}" if info["lido_ate"] else ""
    fila = info["achadas"] - info["feitas"]
    texto = f"{num(info['lidas'])} lidas{lido} · {apagado}"
    if fila:
        texto += f" · {fila} suas na fila para apagar"
    eta = estimar_canal(info)
    texto += f" · falta {formatar_duracao(eta)}" if eta is not None else " · calculando tempo..."
    return texto


def estimar_canal(info: dict) -> Optional[float]:
    """Segundos até terminar um canal no modo completo, no ritmo atual.
    Supõe mensagens espalhadas por igual no tempo, então é aproximado."""
    v = info["velocidade"].por_segundo()
    if not v or v <= 0:
        return None
    return max(0, info["falta"]()) / v


def estimar_busca(info: dict) -> tuple[Optional[int], Optional[float]]:
    """(mensagens que faltam, segundos até terminar) no modo busca."""
    if info["restantes"] is None:
        return None, None
    # A última busca disse quantas faltavam; desconta o que já foi feito desde então
    falta = max(0, info["restantes"] - (info["feitas"] - info["feitas_na_busca"]))
    v = info["velocidade"].por_segundo()
    if not v or v <= 0:
        return falta, None
    return falta, falta / v


# ---------- comandos ----------
# Qualquer pessoa pode usar os comandos, mas cada um só age sobre as
# mensagens (e a limpeza) de quem o executou.


@bot.tree.command(name="limpar", description="Apaga as suas mensagens neste servidor")
@app_commands.describe(
    canal="Canal específico (vazio = o servidor todo)",
    modo="rápido = usa a busca do Discord (padrão); completo = lê o histórico inteiro",
    limite="Só no modo completo: quantas mensagens recentes de cada canal analisar",
)
@app_commands.choices(modo=[
    app_commands.Choice(name="rápido (busca do Discord)", value="busca"),
    app_commands.Choice(name="completo (lê todo o histórico)", value="completo"),
])
@app_commands.guild_only()
async def limpar(
    interaction: discord.Interaction,
    canal: Optional[discord.TextChannel] = None,
    modo: Optional[app_commands.Choice[str]] = None,
    limite: Optional[app_commands.Range[int, 1, 100000]] = None,
):
    modo_v = modo.value if modo else "busca"
    key = job_key(interaction.guild_id, interaction.user.id)
    if key in bot.state.jobs:
        if bot.is_running(key):
            text = ("Você já tem uma limpeza em andamento. "
                    "Use `/limpar_status` ou `/limpar_cancelar`.")
        else:
            text = ("Você tem uma limpeza **pausada**. "
                    "Use `/limpar_retomar` para continuar ou `/limpar_cancelar` para descartar.")
        await interaction.response.send_message(text, ephemeral=True)
        return

    if modo_v == "busca":
        # Na busca, "channels" é só um filtro (vazio = servidor todo, com tópicos)
        channels = [canal] if canal else []
        onde = f"em {canal.mention}" if canal else "no servidor todo"
        inicio = f"Comecei a procurar e apagar as suas mensagens {onde} usando a busca do Discord."
    else:
        channels = [canal] if canal else interaction.guild.text_channels
        inicio = f"Comecei a apagar as suas mensagens em {len(channels)} canal(is), lendo todo o histórico."
    # Responde ANTES de salvar: se a resposta falhar (interação expirada),
    # nada fica gravado para começar sozinho depois.
    await interaction.response.send_message(
        f"{inicio} Aviso quando terminar. Se o bot cair, ela fica pausada: confira com "
        "`/limpar_status` e use `/limpar_retomar` para continuar de onde parou.",
        ephemeral=True,
    )
    bot.state.jobs[key] = {
        "guild_id": interaction.guild_id,
        "user_id": interaction.user.id,
        "requested_by": interaction.user.id,
        "user_nome": interaction.user.name,       # só para o status.py
        "guild_nome": interaction.guild.name,     # só para o status.py
        "modo": modo_v,
        "channels": [c.id for c in channels],
        "progress": {},   # modo completo: checkpoint por canal {"before": id, "scanned": n}
        "busca": {"before": None},  # modo busca: checkpoint {"before": id}
        "limit": limite if modo_v == "completo" else None,
        "total": 0,
        "skipped": [],
    }
    bot.state.save()
    bot.start_job(key, interaction)


@bot.tree.command(name="limpar_retomar", description="Continua a sua limpeza pausada")
@app_commands.guild_only()
async def limpar_retomar(interaction: discord.Interaction):
    key = job_key(interaction.guild_id, interaction.user.id)
    job = bot.state.jobs.get(key)
    if job is None:
        text = "Você não tem nenhuma limpeza pausada."
    elif bot.is_running(key):
        text = "A sua limpeza já está em andamento."
    else:
        text = (f"Retomando a sua limpeza: {job['total']} já apagadas, "
                f"{resumo_restante(job)}.")
    await interaction.response.send_message(text, ephemeral=True)
    if job is not None and not bot.is_running(key):
        job["requested_by"] = interaction.user.id  # o aviso final vai para quem retomou
        job["user_nome"] = interaction.user.name   # preenche limpezas antigas sem nome
        job["guild_nome"] = interaction.guild.name
        bot.state.save()
        bot.start_job(key, interaction)


@bot.tree.command(name="limpar_status", description="Mostra o andamento da sua limpeza")
@app_commands.guild_only()
async def limpar_status(interaction: discord.Interaction):
    key = job_key(interaction.guild_id, interaction.user.id)
    j = bot.state.jobs.get(key)
    if j is None:
        await interaction.response.send_message(
            "Você não tem nenhuma limpeza em andamento.", ephemeral=True
        )
        return
    rodando = bot.is_running(key)
    situacao = "em andamento" if rodando else "⏸️ pausada (use `/limpar_retomar`)"
    linhas = [f"**{j['total']} apagadas** · {situacao} · {resumo_restante(j)}"]
    if j["modo"] == "busca":
        before = j["busca"]["before"]
        linhas.append(
            f"apagado até {discord.utils.snowflake_time(before):%d/%m/%Y}" if before
            else "apagando as mais recentes"
        )
        info = bot.live_busca.get(key) if rodando else None
        if info:
            falta, eta = estimar_busca(info)
            if falta is not None:
                linhas.append(f"faltam cerca de {falta} mensagens (pela busca do Discord)")
            if eta is not None:
                v = info["velocidade"].por_segundo() * 60
                linhas.append(f"⏱️ tempo estimado: **{formatar_duracao(eta)}** "
                              f"(no ritmo atual de {v:.0f} mensagens/min)")
            elif falta:
                linhas.append("⏱️ tempo estimado: calculando (precisa de ~30 s de medição)")
        await interaction.response.send_message("\n".join(linhas), ephemeral=True)
        return
    live = bot.live.get(key, {}) if rodando else {}
    for c, prog in list(j["progress"].items())[:CANAIS_SIMULTANEOS]:
        linhas.append(f"<#{c}>: {descrever_progresso(prog, live.get(int(c)))}")
    if rodando and len(linhas) == 1:
        linhas.append("aguardando vaga para começar os canais")
    esperando = len(j["channels"]) - len(j["progress"])
    if rodando and esperando > 0:
        linhas.append(f"⏱️ O tempo de cada canal é aproximado e não conta os "
                      f"{esperando} canal(is) que ainda não começaram.")
    await interaction.response.send_message("\n".join(linhas), ephemeral=True)


@bot.tree.command(name="limpar_cancelar", description="Cancela a sua limpeza")
@app_commands.guild_only()
async def limpar_cancelar(interaction: discord.Interaction):
    key = job_key(interaction.guild_id, interaction.user.id)
    job = bot.state.jobs.pop(key, None)
    if job is None:
        await interaction.response.send_message(
            "Você não tem nenhuma limpeza em andamento.", ephemeral=True
        )
        return
    bot.state.save()
    task = bot.tasks.pop(key, None)
    if task:
        task.cancel()
    await interaction.response.send_message(
        f"Cancelei. Já tinham sido apagadas {job['total']} mensagens suas.",
        ephemeral=True,
    )


@limpar.error
@limpar_retomar.error
@limpar_status.error
@limpar_cancelar.error
async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    msg = f"Erro: {error}"
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


if __name__ == "__main__":
    bot.run(TOKEN)
