#!/usr/bin/env python3
"""Troca o ``code`` de autorização do Bling por tokens (uso único).

Feito para o workflow ``autorizar-bling.yml`` (fluxo só pelo celular):
o André autoriza no navegador do celular, a página ``autorizar.html``
mostra o ``code``, ele dispara o workflow com esse code, e este script
faz a troca no endpoint de token do Bling e grava o ``state.json`` que
o ``poller.py`` usa dali em diante. Nenhum token é impresso.

ATENÇÃO ao relógio: segundo a documentação oficial do Bling, o ``code``
expira em **30 segundos**. Por isso o workflow chama este script o mais
cedo possível (logo após o checkout, sem setup de Python) e a página
tem um botão para disparar o workflow direto, sem copiar/colar.

Entradas (só por variáveis de ambiente — nunca por argumento, para o
code não aparecer na linha de comando):
  BLING_CLIENT_ID      client_id do aplicativo no Bling
  BLING_CLIENT_SECRET  client_secret do aplicativo no Bling
  BLING_AUTH_CODE      code recebido no redirect (uso único, ~30s)
  BLING_REDIRECT_URI   opcional; padrão é a página do GitHub Pages
  BLING_TOKEN_URL      opcional; existe para o teste simulado
  STATE_PATH           opcional; padrão state.json ao lado do script

O estado gravado leva o refresh_token inicial e NENHUM access_token
válido de propósito: assim a rodada de validação do poller.py é
obrigada a renovar (rotacionando o refresh_token) e o workflow grava
no segredo BLING_REFRESH_TOKEN o token final, já rotacionado — o
caminho inteiro fica testado enquanto o André está olhando.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Reusa a troca e a escrita atômica do autorizar.py (mesma pasta).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from autorizar import (  # noqa: E402
    DEFAULT_TOKEN_URL,
    atomic_write_json,
    exchange_code,
    now_iso,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_REDIRECT_URI = (
    "https://devandrelopes.github.io/vyps-live-data/autorizar.html")


def mask(value: str) -> None:
    """Registra o valor como segredo no log do GitHub Actions.

    Fora do Actions isto é só uma linha inofensiva no stdout — mas ela
    contém o valor! Por isso só emitimos dentro do Actions, onde o
    runner processa o comando e mascara o valor em todo o log."""
    if value and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{value}", flush=True)


def main() -> int:
    client_id = os.environ.get("BLING_CLIENT_ID")
    client_secret = os.environ.get("BLING_CLIENT_SECRET")
    code = (os.environ.get("BLING_AUTH_CODE") or "").strip()
    faltando = [nome for nome, valor in (
        ("BLING_CLIENT_ID", client_id),
        ("BLING_CLIENT_SECRET", client_secret),
        ("BLING_AUTH_CODE", code),
    ) if not valor]
    if faltando:
        print("Erro: faltam variáveis de ambiente: "
              + ", ".join(faltando)
              + ". Confira os segredos do repositório "
                "(Settings > Secrets and variables > Actions).",
              file=sys.stderr)
        return 2

    redirect_uri = (os.environ.get("BLING_REDIRECT_URI")
                    or DEFAULT_REDIRECT_URI)
    token_url = os.environ.get("BLING_TOKEN_URL", DEFAULT_TOKEN_URL)
    state_path = Path(os.environ.get("STATE_PATH")
                      or os.environ.get("VYPS_STATE_PATH")
                      or SCRIPT_DIR / "state.json")

    mask(code)
    try:
        tokens = exchange_code(token_url, client_id, client_secret,
                               code, redirect_uri)
    except RuntimeError as exc:
        # Nunca ecoar o code de volta, mesmo se ele vier no detalhe.
        detalhe = str(exc).replace(code, "***")
        print("Erro: não consegui trocar o código de autorização "
              "pelos tokens do Bling.", file=sys.stderr)
        print("O motivo mais comum é o código ter expirado: ele vale "
              "só ~30 segundos e é de uso único. Gere um código novo "
              "repetindo a autorização na página autorizar.html e "
              "rode este workflow de novo, sem demora.",
              file=sys.stderr)
        print(f"Detalhe técnico: {detalhe}", file=sys.stderr)
        return 1

    refresh_token = tokens.get("refresh_token")
    access_token = tokens.get("access_token")
    if not refresh_token or not access_token:
        print("Erro: resposta do Bling sem access_token/refresh_token. "
              "Gere um código novo repetindo a autorização e tente "
              "de novo.", file=sys.stderr)
        return 1

    mask(refresh_token)
    mask(access_token)

    state = {
        "refresh_token": refresh_token,
        # Sem access_token válido de propósito (ver docstring): o
        # poller renova e rotaciona já na rodada de validação.
        "access_token": None,
        "access_token_expires_at": 0,
        "poll_count": 0,
        "seen_orders": {},
        "updated_at": now_iso(),
    }
    atomic_write_json(state_path, state, mode=0o600)
    print("Código trocado com sucesso. O refresh_token inicial foi "
          "gravado no estado temporário do runner (nenhum token "
          "impresso); os próximos passos gravam o segredo "
          "BLING_REFRESH_TOKEN e validam com uma rodada do poller.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
