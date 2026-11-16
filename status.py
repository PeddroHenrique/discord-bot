"""Mostra no terminal quem está usando o bot de limpeza e quem está pausado.

Uso (na pasta do projeto):
    .venv\\Scripts\\python.exe status.py

Só lê arquivos locais (estado.json e status.json, gravados pelo bot); não
conecta ao Discord. Por isso só funciona no computador onde o bot roda.
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

PASTA = Path(__file__).parent
ESTADO = PASTA / "estado.json"
STATUS = PASTA / "status.json"

# O bot regrava o status.json a cada 5 s. Se ele estiver mais velho que isso,
# o bot caiu ou foi fechado sem conseguir avisar.
STATUS_VELHO = 20


def ler(caminho: Path):
    try:
        return json.loads(caminho.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    jobs = (ler(ESTADO) or {}).get("jobs", {})
    status = ler(STATUS)
    extras = (status or {}).get("limpezas", {})

    if status is None:
        online = False
        print("Bot: desligado (ainda não gravou nenhum status)")
    else:
        idade = time.time() - status.get("atualizado", 0)
        online = status.get("online", False) and idade < STATUS_VELHO
        if online:
            print("Bot: ONLINE")
        else:
            visto = datetime.fromtimestamp(status.get("atualizado", 0))
            print(f"Bot: desligado (visto pela última vez em {visto:%d/%m/%Y %H:%M:%S})")
    print()

    rodando, pausadas = [], []
    for key, job in jobs.items():
        extra = extras.get(key, {})
        nome = extra.get("usuario") or job.get("user_nome") or "(nome desconhecido)"
        servidor = extra.get("servidor") or job.get("guild_nome") or f"servidor {job['guild_id']}"
        modo = "rápido" if job.get("modo") == "busca" else "completo"
        linha = (f"  - {nome} ({job['user_id']}) em {servidor} · modo {modo} · "
                 f"{job['total']} apagadas")
        if online and extra.get("rodando"):
            eta = extra.get("tempo_estimado")
            if eta:
                linha += f" · falta {eta}" + (" (aprox.)" if modo == "completo" else "")
            else:
                linha += " · calculando tempo"
            rodando.append(linha)
        else:
            pausadas.append(linha)

    print(f"Limpando agora ({len(rodando)}):")
    print("\n".join(rodando) if rodando else "  ninguém")
    print()
    print(f"Pausadas ({len(pausadas)}):")
    print("\n".join(pausadas) if pausadas else "  nenhuma")
    if pausadas:
        print("\n  (pausadas só voltam quando a própria pessoa usa /limpar_retomar)")


if __name__ == "__main__":
    main()
