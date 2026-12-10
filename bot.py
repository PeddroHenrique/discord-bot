import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from collections import deque
from datetime import datetime, timedelta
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

# Exclusões individuais (mensagens com 14+ dias) em voo ao mesmo tempo, no bot
# INTEIRO (somando todas as limpezas). Quem controla a VELOCIDADE é o Ritmo
# (abaixo); estas vagas só deixam algumas requisições sobrepostas, para que a
# demora de ida e volta de cada uma não segure o ritmo abaixo do alvo.
EXCLUSOES_SIMULTANEAS = 3

# Ritmo das exclusões individuais (segundos entre o início de uma e da próxima).
# 0.2 s = 5 por segundo, o limite que o Discord informa nos cabeçalhos. O
# Discord também tem um limite escondido (não aparece nos cabeçalhos) para
# apagar mensagens antigas: quando ele responde 429, o intervalo dobra; depois
# de RITMO_SUCESSOS exclusões seguidas sem 429, ele volta a acelerar 10%, mas
# sem passar de 90% da velocidade em que o último 429 aconteceu (esse "piso"
# vale por RITMO_PISO_DURACAO segundos e depois volta a testar os 5/s).
RITMO_INTERVALO_MIN = 0.2
RITMO_INTERVALO_MAX = 5.0
RITMO_SUCESSOS = 25
RITMO_PISO_DURACAO = 600.0

# Se o Discord continuar respondendo 429 mesmo depois das 5 tentativas do
# discord.py, esperamos e tentamos de novo (em vez de desistir).
# A espera dobra a cada falha seguida, até este máximo (segundos).
ESPERA_429_MAX = 60.0

# Intervalo mínimo entre gravações de checkpoint no disco (segundos).
# Se o bot cair, no pior caso ele refaz algumas buscas — nada é perdido.
SAVE_INTERVAL = 5.0

# Tempo estimado: a velocidade é medida nos últimos JANELA_VELOCIDADE segundos,
# e só é mostrada depois de pelo menos MEDICAO_MINIMA segundos de dados.
JANELA_VELOCIDADE = 600.0
MEDICAO_MINIMA = 30.0


class Ritmo:
    """Espaça as exclusões individuais e se adapta aos 429 do Discord.

    Em vez de mandar o mais rápido possível e deixar o Discord frear com 429
    (cada 429 também conta para o limite de 10.000 requisições inválidas em
    10 min, que leva a bloqueio temporário), o bot só começa uma exclusão
    quando chega a vez dela, e ajusta o intervalo pelo que o Discord responde.
    """

    def __init__(self):
        self.intervalo = RITMO_INTERVALO_MIN
        self.piso = RITMO_INTERVALO_MIN
        self.ultimo_429 = 0.0
        self.sucessos = 0
        self._proxima = 0.0
        self._lock = asyncio.Lock()

    def por_segundo(self) -> float:
        return 1 / self.intervalo

    async def aguardar_vez(self):
        async with self._lock:
            agora = time.monotonic()
            if self._proxima > agora:
                await asyncio.sleep(self._proxima - agora)
                agora = self._proxima
            self._proxima = agora + self.intervalo

    def sucesso(self):
        self.sucessos += 1
        if self.sucessos < RITMO_SUCESSOS:
            return
        self.sucessos = 0
        if time.monotonic() - self.ultimo_429 > RITMO_PISO_DURACAO:
            self.piso = RITMO_INTERVALO_MIN
        self.intervalo = min(self.intervalo, max(self.piso, self.intervalo * 0.9))

    def recebeu_429(self, retry_after: float):
        agora = time.monotonic()
        self.sucessos = 0
        # As exclusões em voo junto costumam levar 429 juntas: conta uma só vez.
        if agora - self.ultimo_429 >= max(1.0, retry_after):
            self.piso = min(RITMO_INTERVALO_MAX, max(self.piso, self.intervalo / 0.9))
            self.intervalo = min(RITMO_INTERVALO_MAX, max(self.piso, self.intervalo * 2))
            print(f"Discord pediu para ir mais devagar ao apagar; ritmo ajustado para "
                  f"{self.por_segundo():.1f} exclusões/s.")
        self.ultimo_429 = agora
        # Ninguém começa uma nova exclusão antes do Discord liberar.
        self._proxima = max(self._proxima, agora + retry_after)


class FiltroRateLimit(logging.Filter):
    """O discord.py espera e repete sozinho quando recebe 429, só registrando um
    aviso. Este filtro pega esses avisos das exclusões de mensagem (DELETE
    .../messages/...), avisa o Ritmo e esconde o aviso repetido do discord.py
    (o Ritmo já imprime uma linha própria quando muda a velocidade)."""

    def __init__(self, ritmo: Ritmo):
        super().__init__()
        self.ritmo = ritmo

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (isinstance(record.msg, str)
                and record.msg.startswith("We are being rate limited")
                and isinstance(args, tuple) and len(args) >= 3
                and args[0] == "DELETE" and "/messages/" in str(args[1])):
            try:
                self.ritmo.recebeu_429(float(args[2]))
            except (TypeError, ValueError):
                return True
            return False
        return True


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
            # O modo completo foi removido: limpezas pausadas nele recomeçam pela
            # busca, nos canais que ainda faltavam.
            if job.pop("modo", "busca") != "busca":
                job["busca"] = {}
            for velho in ("progress", "limit", "before", "scanned"):
                job.pop(velho, None)
            busca = job.setdefault("busca", {})
            # Versão anterior tinha uma 2ª fase só para bots, com checkpoint
            # próprio; a busca por autor já cobre isso, então recomeça.
            if busca.pop("fase", "usuario") != "usuario":
                busca.pop("before", None)
            # Versões anteriores buscavam da mais nova para a mais antiga e
            # salvavam "before": tudo mais novo que ele já foi apagado. Agora a
            # busca vai da mais antiga para a mais nova, e esse ponto vira o
            # limite de cima ("ate"), para não repassar o que já foi feito.
            if "before" in busca:
                busca["ate"] = busca.pop("before")
            busca.setdefault("after", None)
            busca.setdefault("ate", None)
            job.setdefault("total_bots", 0)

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


def acionada_por(m: dict) -> Optional[str]:
    """ID de quem usou o comando que gerou esta mensagem (ou None se ela não
    veio de um comando/botão/modal). Lê o campo novo, interaction_metadata, e,
    para mensagens antigas, o campo descontinuado interaction."""
    meta = m.get("interaction_metadata") or m.get("interaction") or {}
    return (meta.get("user") or {}).get("id")


def eh_do_alvo(m: dict, alvo: str) -> bool:
    """A busca por autor (o "de:" do aplicativo) devolve as mensagens da pessoa
    E as respostas de bots aos comandos que ela usou. Conferimos de novo cada
    resultado: nunca apagar mensagem de outra pessoa nem resposta a comando
    de outra pessoa."""
    return m["author"]["id"] == alvo or acionada_por(m) == alvo


class PurgeBot(discord.Client):
    def __init__(self):
        # max_messages=None: o bot não usa o cache de mensagens do gateway,
        # então não gasta memória/CPU guardando as últimas 1000 mensagens.
        super().__init__(intents=discord.Intents.default(), max_messages=None)
        self.tree = app_commands.CommandTree(self)
        self.state = State(STATE_FILE)
        self.tasks: dict[str, asyncio.Task] = {}
        # Vagas de exclusão individual, compartilhadas pelo bot inteiro
        self.delete_slots = asyncio.Semaphore(EXCLUSOES_SIMULTANEAS)
        # Ritmo das exclusões individuais, ajustado pelos 429 do discord.py
        self.ritmo = Ritmo()
        # Para imprimir cada mensagem apagada: id -> resumo, e horários das
        # últimas exclusões (velocidade dos últimos 10 s)
        self.resumos: dict[int, str] = {}
        self.apagadas_recentes: deque[float] = deque()
        logging.getLogger("discord.http").addFilter(FiltroRateLimit(self.ritmo))
        # Progresso em memória: job -> info (ver search_job)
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
                "tempo_estimado": self.tempo_estimado(key),
            }
        dados = {"online": online, "atualizado": time.time(), "limpezas": limpezas}
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(dados, indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, STATUS_FILE)

    def tempo_estimado(self, key: str) -> Optional[str]:
        if not self.is_running(key):
            return None
        info = self.live_busca.get(key)
        eta = estimar_busca(info)[1] if info else None
        return formatar_duracao(eta) if eta is not None else None

    async def on_ready(self):
        print(f"Logado como {self.user} ({self.user.id})")
        # on_ready pode disparar de novo em reconexões; só retoma uma vez.
        # Limpezas que estavam salvas (o bot caiu ou foi fechado no meio)
        # continuam sozinhas do checkpoint. Como não há comando para responder,
        # o aviso de conclusão vai por DM para quem pediu.
        if not self._resumed:
            self._resumed = True
            for key, job in list(self.state.jobs.items()):
                guild = self.get_guild(job["guild_id"])
                nome = guild.name if guild else job["guild_id"]
                print(
                    f"Retomando limpeza em '{nome}': usuário {job['user_id']}, "
                    f"{job['total']} já apagadas."
                )
                self.start_job(key)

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

            await self.search_job(guild, job, key)

            if self.state.jobs.pop(key, None) is None:  # cancelado no meio
                return
            self.state.save()
            await self.notify(job, interaction)
        finally:
            if self.tasks.get(key) is asyncio.current_task():
                self.tasks.pop(key, None)
                self.live_busca.pop(key, None)

    async def search_job(self, guild: discord.Guild, job: dict, key: str):
        """Usa a busca do Discord (como o "de:" do aplicativo) para ir direto
        nas mensagens, sem ler o histórico de cada canal. Também encontra
        mensagens em tópicos e fóruns.

        A busca por author_id traz as mensagens da pessoa e também as respostas
        de bots aos comandos de barra que ela usou (as que aparecem como
        "fulano usou /skip"), igual ao "de:" do aplicativo.

        Os resultados vêm da mais ANTIGA para a mais nova (sort_order=asc), 25
        por vez. Depois de processar uma página, a próxima busca pede só
        mensagens mais novas que a última vista (min_id), então mensagens
        apagadas que o índice ainda não esqueceu não voltam a aparecer. Esse
        min_id ("after") é o checkpoint salvo. "ate" (max_id) só existe em
        limpezas migradas de versões antigas, que iam de trás para frente.
        """
        alvo = str(job["user_id"])
        prog = job["busca"]
        info = novo_info()
        self.live_busca[key] = info
        com_erro: set[int] = set()  # canais/tópicos onde apagar falhou

        while key in self.state.jobs:
            params = [("author_id", alvo), ("include_nsfw", "true"), ("limit", "25"),
                      ("sort_by", "timestamp"), ("sort_order", "asc")]
            params += [("channel_id", str(c)) for c in job["channels"]]
            if prog["after"]:
                params.append(("min_id", str(prog["after"])))
            if prog["ate"]:
                params.append(("max_id", str(prog["ate"])))
            try:
                data = await self.buscar(guild.id, params)
            except discord.Forbidden:
                job["erro"] = (
                    "O Discord recusou a busca. Confira se o **Message Content Intent** está "
                    "ligado no Developer Portal."
                )
                return

            msgs = [m for grupo in data.get("messages", []) for m in grupo]
            if not msgs:
                break  # acabaram os resultados
            info["restantes"] = data.get("total_results")
            info["vistas_na_busca"] = info["vistas"]

            # (canal, id, é resposta de bot?) de cada resultado que é do alvo
            por_canal: dict[int, list[int]] = {}
            de_bot: set[int] = set()
            for m in msgs:
                if eh_do_alvo(m, alvo):
                    msg_id = int(m["id"])
                    por_canal.setdefault(int(m["channel_id"]), []).append(msg_id)
                    self.resumos[msg_id] = resumir(m)
                    if m["author"]["id"] != alvo:
                        de_bot.add(msg_id)

            try:
                job["total"] += await self.apagar_por_canal(por_canal, job, com_erro)
            finally:
                for ids in por_canal.values():  # descarta as que não foram impressas
                    for i in ids:
                        self.resumos.pop(i, None)
            # aproximado: conta as respostas de bots dos canais que não falharam
            job["total_bots"] += sum(
                1 for ch_id, ids in por_canal.items() if ch_id not in com_erro
                for i in ids if i in de_bot
            )

            info["vistas"] += len(msgs)
            info["velocidade"].registrar(info["vistas"])

            if key not in self.state.jobs:  # cancelado no meio
                return
            prog["after"] = max(int(m["id"]) for m in msgs)
            self.state.save(force=False)

    async def apagar_por_canal(self, por_canal: dict[int, list[int]], job: dict,
                               com_erro: set[int]) -> int:
        """Apaga os IDs de cada canal: recentes em lote, antigas uma a uma.
        Devolve quantas foram de fato apagadas."""
        total = 0
        corte = discord.utils.time_snowflake(discord.utils.utcnow() - BULK_MAX_AGE)
        for ch_id, ids in por_canal.items():
            if ch_id in com_erro:
                continue
            recentes = [i for i in ids if i > corte]
            antigas = [i for i in ids if i <= corte]
            try:
                if recentes:
                    total += await self.bulk_delete_ids(ch_id, recentes)
                if antigas:
                    total += await self.delete_ids(ch_id, antigas)
            except discord.HTTPException as e:
                # ex.: tópico arquivado ou sem permissão; segue com os outros
                com_erro.add(ch_id)
                job["skipped"].append(f"<#{ch_id}> ({motivo_erro(e)})")
        return total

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

    def mostrar_apagada(self, ch_id: int, msg_id: int, em_lote: bool):
        """Imprime no terminal a mensagem que acabou de ser apagada, com a hora
        (em milissegundos) e quantas foram apagadas nos últimos 10 s, para
        acompanhar a velocidade."""
        agora = time.monotonic()
        self.apagadas_recentes.append(agora)
        while agora - self.apagadas_recentes[0] > 10:
            self.apagadas_recentes.popleft()
        por_seg = len(self.apagadas_recentes) / 10
        canal = self.get_channel(ch_id)
        onde = f"#{canal.name}" if canal is not None and hasattr(canal, "name") else str(ch_id)
        tipo = "lote" if em_lote else "uma "
        resumo = self.resumos.pop(msg_id, f"id {msg_id}")
        print(f"[{datetime.now():%H:%M:%S.%f}"[:-3] + f"] {por_seg:4.1f}/s · {tipo} · "
              f"{onde} · {resumo}")

    async def bulk_delete_ids(self, ch_id: int, ids: list[int]) -> int:
        if len(ids) == 1:  # o bulk delete exige de 2 a 100 mensagens
            return await self.delete_ids(ch_id, ids)
        try:
            await com_retry(lambda: self.http.delete_messages(ch_id, ids))
            for i in ids:
                self.mostrar_apagada(ch_id, i, em_lote=True)
            return len(ids)
        except discord.Forbidden:
            raise
        except discord.HTTPException:
            # ex.: alguma passou dos 14 dias ou já foi apagada; tenta uma a uma.
            # (429 nunca chega aqui: o com_retry insiste no próprio lote.)
            return await self.delete_ids(ch_id, ids)

    async def delete_ids(self, ch_id: int, ids: list[int]) -> int:
        """Apaga uma a uma, no ritmo do self.ritmo. Vagas e ritmo são do bot
        inteiro, porque o limite do Discord para apagar mensagens antigas não é
        só por canal."""

        async def uma(msg_id: int) -> int:
            async with self.delete_slots:
                await self.ritmo.aguardar_vez()
                try:
                    await com_retry(lambda: self.http.delete_message(ch_id, msg_id))
                    self.mostrar_apagada(ch_id, msg_id, em_lote=False)
                    return 1
                except discord.NotFound:
                    return 0  # já tinha sido apagada
                finally:
                    self.ritmo.sucesso()

        resultados = await asyncio.gather(*(uma(i) for i in ids), return_exceptions=True)
        for r in resultados:
            if isinstance(r, BaseException):
                raise r
        return sum(resultados)

    async def notify(self, job: dict, interaction: Optional[discord.Interaction]):
        bots = job.get("total_bots", 0)
        detalhe = f" ({bots} delas eram respostas de bots a comandos seus)" if bots else ""
        if job.get("erro"):
            msg = (f"Limpeza interrompida depois de apagar **{job['total']}** "
                   f"mensagens{detalhe}.\n⚠️ {job['erro']}")
        else:
            msg = (f"Limpeza concluída: apaguei **{job['total']}** mensagens{detalhe}.\n"
                   "A busca do Discord pode deixar passar algumas; se sobrar alguma, "
                   "rode `/limpar` de novo.")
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


def resumir(m: dict) -> str:
    """Data, autor e começo do texto de uma mensagem da busca, numa linha."""
    data = discord.utils.snowflake_time(int(m["id"])).astimezone()
    texto = m.get("content") or ""
    if not texto and m.get("embeds"):  # respostas de bots costumam vir em embed
        e = m["embeds"][0]
        texto = e.get("description") or e.get("title") or "[embed]"
    if not texto and m.get("attachments"):
        texto = f"[anexo: {m['attachments'][0].get('filename', '?')}]"
    texto = " ".join(texto.split()) or "[sem texto]"
    if len(texto) > 80:
        texto = texto[:77] + "..."
    return f"{data:%d/%m/%Y %H:%M} · {m['author'].get('username', '?')}: {texto}"


def job_key(guild_id: int, user_id: int) -> str:
    return f"{guild_id}:{user_id}"


def novo_info() -> dict:
    # restantes = total que a última busca disse faltar; vistas_na_busca =
    # quantos resultados já tinham sido processados naquela hora (para descontar)
    return {"restantes": None, "vistas": 0, "vistas_na_busca": 0,
            "velocidade": Velocidade()}


def motivo_erro(e: discord.HTTPException) -> str:
    if isinstance(e, discord.Forbidden):
        return "sem permissão"
    if e.code == 50083:  # operação em tópico arquivado
        return "tópico arquivado"
    return f"erro {e.status}"


def estimar_busca(info: dict) -> tuple[Optional[int], Optional[float]]:
    """(mensagens que faltam, segundos até terminar)."""
    if info["restantes"] is None:
        return None, None
    # A última busca disse quantos faltavam; desconta o que já foi visto desde então
    falta = max(0, info["restantes"] - (info["vistas"] - info["vistas_na_busca"]))
    v = info["velocidade"].por_segundo()
    if not v or v <= 0:
        return falta, None
    return falta, falta / v


# ---------- comandos ----------
# Qualquer pessoa pode usar os comandos, mas cada um só age sobre as
# mensagens (e a limpeza) de quem o executou.


@bot.tree.command(name="limpar", description="Apaga as suas mensagens neste servidor")
@app_commands.describe(canal="Canal específico (vazio = o servidor todo)")
@app_commands.guild_only()
async def limpar(interaction: discord.Interaction, canal: Optional[discord.TextChannel] = None):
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

    onde = f"em {canal.mention}" if canal else "no servidor todo"
    # Responde ANTES de salvar: se a resposta falhar (interação expirada),
    # nada fica gravado para começar sozinho depois.
    await interaction.response.send_message(
        f"Comecei a procurar e apagar as suas mensagens {onde}, incluindo as respostas "
        "de bots aos comandos que você usou. Aviso quando terminar. Se o bot cair, a "
        "limpeza continua sozinha de onde parou quando ele voltar.",
        ephemeral=True,
    )
    bot.state.jobs[key] = {
        "guild_id": interaction.guild_id,
        "user_id": interaction.user.id,
        "requested_by": interaction.user.id,
        "user_nome": interaction.user.name,       # só para o status.py
        "guild_nome": interaction.guild.name,     # só para o status.py
        # filtro da busca (vazio = servidor todo, com tópicos e fóruns)
        "channels": [canal.id] if canal else [],
        "busca": {"after": None, "ate": None},  # checkpoint (ver search_job)
        "total": 0,
        "total_bots": 0,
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
        text = f"Retomando a sua limpeza: {job['total']} já apagadas."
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
    linhas = [f"**{j['total']} apagadas** · {situacao}"]
    if j.get("total_bots"):
        linhas.append(f"{j['total_bots']} delas eram respostas de bots a comandos seus")
    after = j["busca"]["after"]
    linhas.append(
        f"já apagou das mais antigas até {discord.utils.snowflake_time(after):%d/%m/%Y}"
        if after else "começando pelas mais antigas"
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
    # Mensagens com emoji ou acentos não podem derrubar o print no terminal do Windows
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    bot.run(TOKEN)
