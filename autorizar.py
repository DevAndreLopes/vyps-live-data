#!/usr/bin/env python3
"""Autorização inicial (uso único) do poller externo da VYPS no Bling.

Sobe um servidor local temporário, mostra/abre a URL de autorização do
Bling, recebe o ``code`` no callback, troca por access_token +
refresh_token e grava o ``state.json`` que o poller.py usa dali em
diante. Nenhum token é impresso na tela.

Pré-requisitos:
  * aplicativo criado no Bling (Central de Extensões > Área do
    Integrador) com o redirect URI igual ao usado aqui
    (padrão: http://localhost:8787/callback);
  * variáveis BLING_CLIENT_ID e BLING_CLIENT_SECRET no ambiente
    (ou --client-id; o secret só pelo ambiente, nunca por argumento).

Uso:
    BLING_CLIENT_ID=... BLING_CLIENT_SECRET=... python3 autorizar.py

Opções: --redirect-uri, --state, --no-open, --timeout.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_AUTHORIZE_URL = "https://www.bling.com.br/Api/v3/oauth/authorize"
DEFAULT_TOKEN_URL = "https://www.bling.com.br/Api/v3/oauth/token"
DEFAULT_REDIRECT_URI = "http://localhost:8787/callback"


def now_iso() -> str:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("America/Sao_Paulo")).isoformat()
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=-3))).isoformat()


def atomic_write_json(path: Path, payload: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class CallbackHandler(BaseHTTPRequestHandler):
    result: dict = {}
    expected_path = "/callback"
    expected_state = ""

    def log_message(self, fmt, *args):  # silêncio no terminal
        pass

    def do_GET(self):  # noqa: N802 - nome da stdlib
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != self.expected_path:
            self._reply(404, "Caminho não encontrado.")
            return
        params = dict(urllib.parse.parse_qsl(parsed.query))
        if params.get("state") != self.expected_state:
            CallbackHandler.result = {"error": "state divergente (possível "
                                               "requisição forjada); abortando"}
            self._reply(400, "Estado de segurança divergente. Feche esta "
                             "aba e rode o autorizar.py de novo.")
            return
        if params.get("error"):
            CallbackHandler.result = {
                "error": f"Bling retornou erro: {params['error']} "
                         f"{params.get('error_description', '')}".strip()}
            self._reply(400, "Autorização negada ou com erro. Feche esta "
                             "aba e confira o terminal.")
            return
        code = params.get("code")
        if not code:
            CallbackHandler.result = {"error": "callback sem code"}
            self._reply(400, "Callback sem código de autorização.")
            return
        CallbackHandler.result = {"code": code}
        self._reply(200, "Autorização recebida. Pode fechar esta aba e "
                         "voltar ao terminal.")

    def _reply(self, status: int, message: str) -> None:
        body = (f"<!doctype html><html lang='pt-BR'><head>"
                f"<meta charset='utf-8'><title>VYPS — autorização Bling"
                f"</title></head><body><p>{message}</p></body></html>"
                ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def exchange_code(token_url: str, client_id: str, client_secret: str,
                  code: str, redirect_uri: str) -> dict:
    basic = base64.b64encode(
        f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    }).encode()
    request = urllib.request.Request(token_url, data=body, method="POST",
                                     headers={
        "Authorization": f"Basic {basic}",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": "vyps-bling-poller/1.0",
    })
    try:
        with urllib.request.urlopen(request, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(
            f"troca do code falhou (HTTP {exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"falha de rede na troca do code: {exc}") from exc


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Autorização inicial do poller VYPS no Bling (uso único)")
    parser.add_argument("--client-id", default=None,
                        help="padrão: $BLING_CLIENT_ID")
    parser.add_argument("--redirect-uri", default=None,
                        help=f"padrão: $BLING_REDIRECT_URI ou "
                             f"{DEFAULT_REDIRECT_URI}")
    parser.add_argument("--state", default=None,
                        help="arquivo de estado (padrão: $STATE_PATH ou "
                             "state.json ao lado do script)")
    parser.add_argument("--no-open", action="store_true",
                        help="não tentar abrir o navegador; só mostrar a URL")
    parser.add_argument("--timeout", type=int, default=300,
                        help="segundos aguardando o callback (padrão: 300)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    client_id = args.client_id or os.environ.get("BLING_CLIENT_ID")
    client_secret = os.environ.get("BLING_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("Erro: defina BLING_CLIENT_ID e BLING_CLIENT_SECRET no "
              "ambiente.", file=sys.stderr)
        return 2
    redirect_uri = (args.redirect_uri or os.environ.get("BLING_REDIRECT_URI")
                    or DEFAULT_REDIRECT_URI)
    state_path = Path(args.state or os.environ.get("STATE_PATH")
                      or os.environ.get("VYPS_STATE_PATH")
                      or SCRIPT_DIR / "state.json")
    authorize_url = os.environ.get("BLING_AUTHORIZE_URL", DEFAULT_AUTHORIZE_URL)
    token_url = os.environ.get("BLING_TOKEN_URL", DEFAULT_TOKEN_URL)

    parsed_redirect = urllib.parse.urlsplit(redirect_uri)
    host = parsed_redirect.hostname or "localhost"
    port = parsed_redirect.port or (443 if parsed_redirect.scheme == "https"
                                     else 80)
    if host not in ("localhost", "127.0.0.1", "::1"):
        print(f"Aviso: o redirect URI aponta para {host}, mas este helper "
              "escuta localmente. Rode-o na máquina que recebe o callback "
              "ou use um túnel SSH para a porta.", file=sys.stderr)

    state_value = secrets.token_urlsafe(24)
    CallbackHandler.result = {}
    CallbackHandler.expected_path = parsed_redirect.path or "/callback"
    CallbackHandler.expected_state = state_value

    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state_value,
    }
    scopes = os.environ.get("BLING_SCOPES")
    if scopes:
        query["scope"] = scopes
    url = authorize_url + "?" + urllib.parse.urlencode(query)

    try:
        server = HTTPServer((host if host in ("localhost", "127.0.0.1")
                             else "127.0.0.1", port), CallbackHandler)
    except OSError as exc:
        print(f"Erro: não consegui escutar em {host}:{port} ({exc}). "
              "A porta está em uso? Feche o outro processo ou troque o "
              "redirect URI (e cadastre o mesmo no app do Bling).",
              file=sys.stderr)
        return 1
    server.timeout = 1

    print("Abra esta URL no navegador, entre na conta VYPS do Bling e "
          "autorize o aplicativo:\n")
    print(url, flush=True)
    print(f"\nAguardando o callback em {redirect_uri} "
          f"(até {args.timeout}s)...", flush=True)
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    deadline = time.monotonic() + args.timeout
    while not CallbackHandler.result and time.monotonic() < deadline:
        server.handle_request()
    server.server_close()

    result = CallbackHandler.result
    if not result:
        print("Erro: tempo esgotado aguardando a autorização.",
              file=sys.stderr)
        return 1
    if result.get("error"):
        print(f"Erro: {result['error']}", file=sys.stderr)
        return 1

    # O code do Bling expira em ~30 segundos: trocar imediatamente.
    try:
        tokens = exchange_code(token_url, client_id, client_secret,
                               result["code"], redirect_uri)
    except RuntimeError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        print("Erro: resposta do Bling sem access_token/refresh_token.",
              file=sys.stderr)
        return 1

    expires_in = float(tokens.get("expires_in") or 21600)
    state = {
        "refresh_token": tokens["refresh_token"],
        "access_token": tokens["access_token"],
        "access_token_expires_at": time.time() + expires_in,
        "poll_count": 0,
        "seen_orders": {},
        "updated_at": now_iso(),
    }
    atomic_write_json(state_path, state, mode=0o600)
    print(f"\nAutorização concluída. Estado gravado em {state_path} "
          "(permissão 0600).")
    print("Guarde esse arquivo como segredo: ele contém o refresh_token "
          "vigente. Agora rode: python3 poller.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
