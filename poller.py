#!/usr/bin/env python3
"""Poller externo de vendas/estoque da VYPS no Bling.

Roda fora do Muse: usa somente a biblioteca padrão do Python 3 e a API
REST v3 do Bling com OAuth2. Gera um ``live.json`` com o mesmo formato
(campos e digest) produzido pelo backend interno atual, para o painel, o
app e o APK continuarem consumindo o arquivo sem alteração.

Credenciais (variáveis de ambiente):
    BLING_CLIENT_ID       client_id do aplicativo criado no Bling
    BLING_CLIENT_SECRET   client_secret do aplicativo
    BLING_REFRESH_TOKEN   refresh_token inicial (só é usado enquanto o
                          arquivo de estado ainda não tem um token)

O refresh_token do Bling ROTACIONA a cada renovação: o token novo
invalida o anterior. Por isso este script grava o estado (state.json)
imediatamente após cada renovação, antes de qualquer outra chamada.
Depois da primeira rodada, o estado é a fonte da verdade — não volte a
usar um BLING_REFRESH_TOKEN antigo.

Uso:
    python3 poller.py           uma rodada completa e sai (cron/Actions)
    python3 poller.py --loop    servidor próprio: poll completo a cada
                                15 min + checagem leve de vendas a cada
                                1 min, que dispara um poll imediato

Caminhos configuráveis por ambiente ou argumento:
    STATE_PATH / --state        padrão: state.json ao lado do script
    LIVE_JSON_PATH / --output   padrão: live.json ao lado do script

Privacidade: o live.json contém números de pedido, totais, situações,
loja e itens. Nunca contém nome, documento, telefone ou e-mail de
cliente.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python muito antigo
    ZoneInfo = None

SCRIPT_DIR = Path(__file__).resolve().parent

DEFAULT_API_BASE = "https://api.bling.com.br/Api/v3"
DEFAULT_TOKEN_URL = "https://www.bling.com.br/Api/v3/oauth/token"

POLL_INTERVAL_SECONDS = 900   # poll completo a cada 15 minutos
FAST_CHECK_SECONDS = 60       # checagem leve a cada minuto entre polls
MAX_DETAIL_ORDERS = 10        # pedidos recentes com itens detalhados
MAX_FEED_ORDERS = 50          # pedidos de hoje no feed ao vivo
PAGE_SIZE = 100               # máximo da API do Bling
MAX_PAGES = 1000              # trava de segurança da paginação
MIN_REQUEST_INTERVAL = 0.34   # respeita o limite de 3 req/s do Bling
HTTP_TIMEOUT_SECONDS = 45
TOKEN_EXPIRY_MARGIN = 120     # renova o access_token 2 min antes de vencer

TZ_NAME = "America/Sao_Paulo"
if ZoneInfo is not None:
    try:
        TZ = ZoneInfo(TZ_NAME)
    except Exception:
        TZ = None
else:
    TZ = None

LOJA_NAMES = {
    204133522: "Shopee",
    204594146: "Mercado Livre — conta VYPS",
    205467236: "Mercado Livre — 2ª conta",
    206278648: "TikTok Shop",
    0: "Venda direta",
}
SITUACAO_NAMES = {
    6: "Em aberto",
    9: "Atendido",
    12: "Cancelado",
    15: "Em andamento",
    18: "Venda Agenciada",
    21: "Em digitação",
    24: "Verificado",
    895533: "Aguardando Envio",
    895534: "Aguardando Coleta",
    895535: "Enviado",
    895536: "Entregue",
    895537: "Completado",
}
CAMERAS_CATEGORY_ID = 6051314  # subcategoria "Cameras" (a pai CFTV retorna 0)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
    stream=sys.stderr,
)
log = logging.getLogger("vyps-bling-poller")

STOP = threading.Event()


# ------------------------------------------------------------------ tempo
def now_local() -> datetime:
    if TZ is not None:
        return datetime.now(TZ)
    return datetime.now(timezone(timedelta(hours=-3)))


def money(value) -> float:
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def nested_id(value):
    """Extrai o id de campos como {"id": 9}, 9 ou None."""
    if isinstance(value, dict):
        return value.get("id")
    return value


# ------------------------------------------------------- escrita atômica
def atomic_write_json(path: Path, payload: dict, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ---------------------------------------------------------------- estado
class State:
    """Estado local persistido: tokens, contador de polls e pedidos vistos.

    O arquivo contém o refresh_token vigente — trate como segredo
    (permissão 0600, nunca commitar)."""

    def __init__(self, path: Path):
        self.path = path
        data = load_json_file(path)
        self.refresh_token = data.get("refresh_token") or None
        self.access_token = data.get("access_token") or None
        self.access_token_expires_at = data.get("access_token_expires_at") or 0
        self.poll_count = int(data.get("poll_count") or 0)
        seen = data.get("seen_orders")
        self.seen_orders = seen if isinstance(seen, dict) else {}

    def save(self) -> None:
        payload = {
            "refresh_token": self.refresh_token,
            "access_token": self.access_token,
            "access_token_expires_at": self.access_token_expires_at,
            "poll_count": self.poll_count,
            "seen_orders": self.seen_orders,
            "updated_at": now_local().isoformat(),
        }
        atomic_write_json(self.path, payload, mode=0o600)

    def access_token_valid(self) -> bool:
        return bool(self.access_token) and (
            time.time() < float(self.access_token_expires_at or 0) - TOKEN_EXPIRY_MARGIN
        )

    def stamp_seen(self, numeros) -> dict:
        """Registra quando cada pedido foi visto pela primeira vez.

        A lista do Bling traz só a data, então o feed mostra o horário
        em que este poller detectou a venda."""
        now_iso = now_local().isoformat()
        changed = False
        for numero in numeros:
            if numero and str(numero) not in self.seen_orders:
                self.seen_orders[str(numero)] = now_iso
                changed = True
        if changed:
            keep = sorted(self.seen_orders, key=lambda k: int(k))[-300:]
            self.seen_orders = {k: self.seen_orders[k] for k in keep}
        return self.seen_orders


# ------------------------------------------------------------- cliente API
class BlingError(RuntimeError):
    pass


class BlingClient:
    def __init__(self, client_id: str, client_secret: str, state: State,
                 api_base: str, token_url: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.state = state
        self.api_base = api_base.rstrip("/")
        self.token_url = token_url
        self._last_request_at = 0.0
        self._throttle_lock = threading.Lock()

    # -- throttle: no máximo ~3 requisições por segundo
    def _throttle(self) -> None:
        with self._throttle_lock:
            wait = self._last_request_at + MIN_REQUEST_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()

    def _raw_request(self, method: str, url: str, headers: dict,
                     body: bytes | None = None) -> tuple[int, dict, dict]:
        self._throttle()
        request = urllib.request.Request(url, data=body, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request,
                                        timeout=HTTP_TIMEOUT_SECONDS) as resp:
                payload = resp.read().decode("utf-8", "replace")
                return resp.status, _parse_json(payload, url), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", "replace")
            try:
                data = json.loads(payload) if payload.strip() else {}
            except ValueError:
                data = {"raw": payload[:300]}
            return exc.code, data if isinstance(data, dict) else {}, dict(exc.headers or {})
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BlingError(f"falha de rede em {method} {url}: {exc}") from exc

    # -- OAuth2: renovação com rotação do refresh_token
    def refresh_access_token(self) -> None:
        refresh_token = self.state.refresh_token or os.environ.get(
            "BLING_REFRESH_TOKEN")
        if not refresh_token:
            raise BlingError(
                "sem refresh_token: faça a autorização inicial "
                "(workflow 'Autorizar Bling (uma vez)' pelo celular, "
                "ou autorizar.py no computador) ou defina "
                "BLING_REFRESH_TOKEN com o token inicial")
        basic = base64.b64encode(
            f"{self.client_id}:{self.client_secret}".encode()).decode()
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }).encode()
        # Sem retry aqui: se a resposta se perder depois da rotação,
        # repetir com o token antigo só gera invalid_grant. Uma tentativa.
        status, data, _ = self._raw_request("POST", self.token_url, {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "vyps-bling-poller/1.0",
        }, body)
        if status != 200 or not data.get("access_token"):
            detail = _error_detail(data)
            raise BlingError(
                f"renovação de token falhou (HTTP {status}){detail}. "
                "Se for invalid_grant, o refresh_token venceu ou foi "
                "rotacionado por outra instância: reautorize pelo "
                "workflow 'Autorizar Bling (uma vez)' (celular) ou "
                "pelo autorizar.py (computador).")
        self.state.access_token = data["access_token"]
        # O Bling devolve um refresh_token NOVO e invalida o anterior.
        if data.get("refresh_token"):
            self.state.refresh_token = data["refresh_token"]
        else:
            self.state.refresh_token = refresh_token
        expires_in = float(data.get("expires_in") or 21600)
        self.state.access_token_expires_at = time.time() + expires_in
        # CRÍTICO: persistir o token rotacionado ANTES de qualquer outra
        # chamada. Se o processo morrer depois daqui, o estado já tem o
        # token vigente.
        self.state.save()
        log.info("access_token renovado; refresh_token rotacionado e salvo")

    def ensure_access_token(self) -> None:
        if not self.state.access_token_valid():
            self.refresh_access_token()

    # -- GET autenticado com retry curto para 429/5xx e um refresh em 401
    def get_json(self, path: str, params: dict | None = None) -> dict:
        self.ensure_access_token()
        url = self.api_base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        refreshed_after_401 = False
        attempt = 0
        while True:
            attempt += 1
            status, data, headers = self._raw_request("GET", url, {
                "Authorization": f"Bearer {self.state.access_token}",
                "Accept": "application/json",
                "User-Agent": "vyps-bling-poller/1.0",
            })
            if status == 200:
                return data
            if status == 401 and not refreshed_after_401:
                refreshed_after_401 = True
                log.warning("HTTP 401 em %s; renovando token e tentando de novo",
                            path)
                self.state.access_token = None
                self.state.access_token_expires_at = 0
                self.refresh_access_token()
                continue
            if status in (429, 500, 502, 503, 504) and attempt < 3:
                delay = _retry_delay(headers, attempt)
                log.warning("HTTP %s em %s; nova tentativa em %.1fs",
                            status, path, delay)
                time.sleep(delay)
                continue
            raise BlingError(
                f"GET {path} falhou (HTTP {status}){_error_detail(data)}")

    def list_paginated(self, path: str, params: dict | None = None) -> list:
        params = dict(params or {})
        records: list = []
        for page in range(1, MAX_PAGES + 1):
            params["pagina"] = page
            params["limite"] = PAGE_SIZE
            data = self.get_json(path, params).get("data") or []
            if not isinstance(data, list):
                raise BlingError(f"GET {path}: campo data não é uma lista")
            records.extend(data)
            if len(data) < PAGE_SIZE:
                return records
        raise BlingError(f"GET {path}: paginação excedeu {MAX_PAGES} páginas")


def _parse_json(payload: str, url: str) -> dict:
    if not payload.strip():
        return {}
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise BlingError(f"resposta não-JSON de {url}: {payload[:200]!r}") from exc
    return data if isinstance(data, dict) else {"data": data}


def _error_detail(data: dict) -> str:
    error = data.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("description") or ""
        code = error.get("type") or error.get("code") or ""
        text = " ".join(str(x) for x in (code, message) if x).strip()
        return f": {text}" if text else ""
    if isinstance(error, str) and error:
        description = data.get("error_description") or ""
        return f": {error} {description}".strip()
    return ""


def _retry_delay(headers: dict, attempt: int) -> float:
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    try:
        return min(max(float(retry_after), 0.5), 15.0)
    except (TypeError, ValueError):
        return min(1.5 * attempt, 10.0)


# --------------------------------------------------------- consultas Bling
def list_sales(client: BlingClient, start: str, end: str) -> list:
    return client.list_paginated("/pedidos/vendas", {
        "dataInicial": start,
        "dataFinal": end,
    })


def get_order_items(client: BlingClient, order_id) -> list:
    data = client.get_json(f"/pedidos/vendas/{int(order_id)}").get("data") or {}
    items = []
    for item in data.get("itens") or []:
        product = item.get("produto") or {}
        items.append({
            "descricao": item.get("descricao") or product.get("nome"),
            "codigo": item.get("codigo") or product.get("codigo"),
            "quantidade": item.get("quantidade") or 0,
            "valor": money(item.get("valor")),
        })
    return items


def list_cameras(client: BlingClient) -> list:
    products = client.list_paginated("/produtos", {
        "idCategoria": CAMERAS_CATEGORY_ID,
    })
    _fill_missing_stock(client, products)
    return products


def _fill_missing_stock(client: BlingClient, products: list) -> None:
    """Completa saldoVirtualTotal via /estoques/saldos quando a listagem
    de produtos não trouxer o estoque embutido."""
    missing = [p for p in products
               if not (isinstance(p.get("estoque"), dict)
                       and p["estoque"].get("saldoVirtualTotal") is not None)]
    ids = [p.get("id") for p in missing if p.get("id")]
    if not ids:
        return
    balances = {}
    for start in range(0, len(ids), PAGE_SIZE):
        chunk = ids[start:start + PAGE_SIZE]
        data = client.get_json("/estoques/saldos", {
            "idsProdutos": ",".join(str(i) for i in chunk),
        }).get("data") or []
        for entry in data if isinstance(data, list) else []:
            product_id = _balance_product_id(entry)
            if product_id is not None:
                balances[product_id] = _balance_value(entry)
    for product in missing:
        if product.get("id") in balances:
            estoque = product.get("estoque")
            if not isinstance(estoque, dict):
                estoque = {}
                product["estoque"] = estoque
            estoque["saldoVirtualTotal"] = balances[product["id"]]


def _balance_product_id(entry: dict):
    if not isinstance(entry, dict):
        return None
    product = entry.get("produto")
    if isinstance(product, dict) and product.get("id") is not None:
        return product["id"]
    for key in ("idProduto", "produtoId", "id"):
        if entry.get(key) is not None:
            return entry[key]
    return None


def _balance_value(entry: dict):
    for key in ("saldoVirtualTotal", "saldoVirtual"):
        if entry.get(key) is not None:
            return entry[key]
    estoque = entry.get("estoque")
    if isinstance(estoque, dict) and estoque.get("saldoVirtualTotal") is not None:
        return estoque["saldoVirtualTotal"]
    depositos = entry.get("depositos")
    if isinstance(depositos, list) and depositos:
        total = 0
        found = False
        for deposito in depositos:
            if isinstance(deposito, dict) and deposito.get("saldoVirtual") is not None:
                total += deposito["saldoVirtual"]
                found = True
        if found:
            return total
    return None


def count_zero_stock_all(client: BlingClient) -> int:
    products = client.list_paginated("/produtos", {"filtroSaldoEstoque": "0"})
    return len(products)


# ------------------------------------------------------------- agregações
def aggregate(orders: list) -> dict:
    total = money(sum(money(o.get("total")) for o in orders))
    by_situacao: dict[str, dict] = {}
    by_loja: dict[str, dict] = {}
    for order in orders:
        sid = nested_id(order.get("situacao"))
        sname = SITUACAO_NAMES.get(sid, f"Situação {sid}")
        bucket = by_situacao.setdefault(sname, {"orders": 0, "total": 0.0})
        bucket["orders"] += 1
        bucket["total"] = money(bucket["total"] + money(order.get("total")))
        lid = nested_id(order.get("loja"))
        lname = LOJA_NAMES.get(lid, f"Loja {lid}")
        bucket = by_loja.setdefault(lname, {"orders": 0, "total": 0.0})
        bucket["orders"] += 1
        bucket["total"] = money(bucket["total"] + money(order.get("total")))
    attended = by_situacao.get("Atendido", {"orders": 0, "total": 0.0})
    return {
        "orders": len(orders),
        "total": total,
        "ticket_medio": money(total / len(orders)) if orders else None,
        "atendido": attended,
        "by_situacao": by_situacao,
        "by_loja": by_loja,
    }


def summarize_stock(products: list) -> dict:
    zero, low, in_stock = [], [], []
    for product in products:
        saldo = ((product.get("estoque") or {}).get("saldoVirtualTotal")
                 if isinstance(product.get("estoque"), dict) else None)
        entry = {
            "nome": product.get("nome"),
            "codigo": product.get("codigo"),
            "preco": money(product.get("preco")),
            "saldo": saldo,
        }
        if saldo is None:
            continue
        if saldo == 0:
            zero.append(entry)
        elif saldo <= 5:
            low.append(entry)
        else:
            in_stock.append(entry)
    return {
        "category": "Câmeras (CFTV)",
        "category_id": CAMERAS_CATEGORY_ID,
        "total": len(products),
        "zero_stock": len(zero),
        "low_stock_1_5": len(low),
        "in_stock": len(in_stock),
        "zero_stock_items": zero,
        "low_stock_items": low,
    }


def order_summary(order: dict, items: list, seen: dict) -> dict:
    lid = nested_id(order.get("loja"))
    return {
        "numero": order.get("numero"),
        "numeroLoja": order.get("numeroLoja"),
        "data": order.get("data"),
        "total": money(order.get("total")),
        "situacao": SITUACAO_NAMES.get(nested_id(order.get("situacao")), "Outra"),
        "loja": LOJA_NAMES.get(lid, f"Loja {lid}"),
        "visto_em": seen.get(str(order.get("numero"))),
        "itens": items,
    }


def today_signature(orders: list) -> tuple:
    return tuple(sorted(
        (o.get("numero") or 0, nested_id(o.get("situacao")),
         money(o.get("total")))
        for o in orders
    ))


# ------------------------------------------------------------------ poll
class Poller:
    def __init__(self, client: BlingClient, state: State, output_path: Path):
        self.client = client
        self.state = state
        self.output_path = output_path
        self.previous = load_json_file(output_path) or None
        self.today_signature_value: tuple | None = None
        self.signature_date: str | None = None
        # Retoma contador e "vistos" do live.json anterior quando o estado
        # é efêmero (ex.: GitHub Actions, onde só o live.json é commitado).
        if self.previous:
            self.state.poll_count = max(
                self.state.poll_count,
                int(self.previous.get("poll_count") or 0))
            for entry in (self.previous.get("feed") or []) + \
                    (self.previous.get("last_orders") or []):
                numero = entry.get("numero")
                visto = entry.get("visto_em")
                if numero and visto and str(numero) not in self.state.seen_orders:
                    self.state.seen_orders[str(numero)] = visto

    def poll_once(self) -> dict:
        fetched = now_local()
        today = fetched.date()
        yesterday = today - timedelta(days=1)
        month_start = today.replace(day=1)

        log.info("consultando Bling: hoje=%s ontem=%s mês=%s..%s",
                 today, yesterday, month_start, today)
        orders_today = list_sales(self.client, today.isoformat(),
                                  today.isoformat())
        orders_yesterday = list_sales(self.client, yesterday.isoformat(),
                                      yesterday.isoformat())
        orders_month = list_sales(self.client, month_start.isoformat(),
                                  today.isoformat())
        cameras = list_cameras(self.client)
        zero_all = count_zero_stock_all(self.client)

        seen = self.state.stamp_seen([o.get("numero") for o in orders_month])
        self.today_signature_value = today_signature(orders_today)
        self.signature_date = today.isoformat()

        recent = sorted(orders_month, key=lambda o: o.get("numero") or 0,
                        reverse=True)[:MAX_DETAIL_ORDERS]
        last_orders = []
        for order in recent:
            try:
                items = get_order_items(self.client, order["id"])
            except Exception as exc:  # um detalhe ruim não mata o poll
                log.warning("detalhe do pedido %s falhou: %s",
                            order.get("numero"), exc)
                items = []
            last_orders.append(order_summary(order, items, seen))

        items_by_numero = {o["numero"]: o["itens"] for o in last_orders}
        feed = []
        for order in sorted(orders_today, key=lambda o: o.get("numero") or 0,
                            reverse=True)[:MAX_FEED_ORDERS]:
            numero = order.get("numero")
            items = items_by_numero.get(numero)
            if items is None:
                try:
                    items = get_order_items(self.client, order["id"])
                except Exception as exc:
                    log.warning("detalhe do pedido %s (feed) falhou: %s",
                                numero, exc)
                    items = []
            feed.append(order_summary(order, items, seen))

        top_by_qty: dict[str, dict] = {}
        top_by_value: dict[str, dict] = {}
        today_numbers = {o.get("numero") for o in orders_today}
        for order in last_orders:
            if order["numero"] not in today_numbers:
                continue
            for item in order["itens"]:
                key = item.get("codigo") or item.get("descricao") or "?"
                for table in (top_by_qty, top_by_value):
                    entry = table.setdefault(key, {
                        "descricao": item.get("descricao"),
                        "codigo": item.get("codigo"),
                        "quantidade": 0, "valor": 0.0,
                    })
                    entry["quantidade"] += item["quantidade"]
                    entry["valor"] = money(
                        entry["valor"] + item["quantidade"] * item["valor"])
        top_qty = sorted(top_by_qty.values(),
                         key=lambda e: (-e["quantidade"], -e["valor"]))[:5]
        top_val = sorted(top_by_value.values(),
                         key=lambda e: (-e["valor"], -e["quantidade"]))[:5]

        today_agg = aggregate(orders_today)
        yesterday_agg = aggregate(orders_yesterday)
        month_agg = aggregate(orders_month)
        stock = summarize_stock(cameras)
        stock["zero_stock_all_products"] = zero_all
        max_numero = max((o.get("numero") or 0 for o in orders_month),
                         default=0)

        snapshot = {
            "schema_version": 1,
            "source": "Bling API v3 (OAuth2, somente leitura)",
            "fetched_at": fetched.isoformat(),
            "poll_interval_seconds": POLL_INTERVAL_SECONDS,
            "today": {"date": today.isoformat(), **today_agg},
            "yesterday": {"date": yesterday.isoformat(), **yesterday_agg},
            "month_to_date": {
                "period": f"{month_start.isoformat()}..{today.isoformat()}",
                **month_agg,
            },
            "last_orders": last_orders,
            "feed": feed,
            "top_products_today": {"by_quantity": top_qty, "by_value": top_val},
            "stock": stock,
            "max_numero": max_numero,
            "last_error": None,
        }
        digest_src = json.dumps({
            "today": today_agg, "yesterday": yesterday_agg, "month": month_agg,
            "max_numero": max_numero,
            "feed": [[f["numero"], f["situacao"], f["total"]] for f in feed],
            "stock_zero": stock["zero_stock"],
            "stock_low": stock["low_stock_1_5"],
        }, sort_keys=True, ensure_ascii=False)
        snapshot["digest"] = hashlib.sha256(digest_src.encode()).hexdigest()[:16]
        return snapshot

    def do_poll(self) -> bool:
        self.state.poll_count += 1
        try:
            snapshot = self.poll_once()
        except Exception as exc:
            log.error("poll #%d ERRO %s: %s (live.json anterior mantido)",
                      self.state.poll_count, type(exc).__name__, exc)
            try:
                self.state.save()
            except Exception as save_exc:
                log.error("não consegui salvar o estado: %s", save_exc)
            return False
        snapshot["poll_count"] = self.state.poll_count
        snapshot["changed"] = (
            self.previous is None
            or snapshot["digest"] != self.previous.get("digest"))
        snapshot["changed_since"] = (
            self.previous.get("fetched_at")
            if self.previous and snapshot["changed"] else None)
        atomic_write_json(self.output_path, snapshot, mode=0o644)
        self.previous = snapshot
        try:
            self.state.save()
        except Exception as exc:
            log.warning("live.json gravado, mas salvar o estado falhou: %s", exc)
        today = snapshot["today"]
        month = snapshot["month_to_date"]
        log.info("poll #%d OK hoje=%d pedidos R$ %.2f mês=%d pedidos "
                 "R$ %.2f câmeras_zeradas=%d mudou=%s",
                 snapshot["poll_count"], today["orders"], today["total"],
                 month["orders"], month["total"],
                 snapshot["stock"]["zero_stock"], snapshot["changed"])
        return True

    def fast_check(self) -> bool:
        """Checagem leve (1 consulta) dos pedidos de hoje. True se algo
        mudou: venda nova, situação, total ou virada do dia."""
        today = now_local().date()
        if self.signature_date != today.isoformat():
            return True
        orders = list_sales(self.client, today.isoformat(), today.isoformat())
        self.state.stamp_seen([o.get("numero") for o in orders])
        return today_signature(orders) != self.today_signature_value

    def loop(self) -> int:
        while not STOP.is_set():
            self.do_poll()
            deadline = time.monotonic() + POLL_INTERVAL_SECONDS
            while not STOP.is_set() and time.monotonic() < deadline:
                STOP.wait(FAST_CHECK_SECONDS)
                if STOP.is_set() or time.monotonic() >= deadline:
                    break
                try:
                    if self.fast_check():
                        log.info("checagem leve: vendas mudaram, poll agora")
                        break
                except Exception as exc:
                    log.warning("checagem leve falhou (tento de novo): %s", exc)
        log.info("poller encerrado")
        return 0


# ------------------------------------------------------------------- main
def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Poller externo VYPS -> Bling API v3 -> live.json")
    parser.add_argument("--loop", action="store_true",
                        help="roda continuamente (poll 15 min + checagem 1 min)")
    parser.add_argument("--state", default=None,
                        help="arquivo de estado (padrão: $STATE_PATH ou "
                             "state.json ao lado do script)")
    parser.add_argument("--output", default=None,
                        help="arquivo live.json (padrão: $LIVE_JSON_PATH ou "
                             "live.json ao lado do script)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    client_id = os.environ.get("BLING_CLIENT_ID")
    client_secret = os.environ.get("BLING_CLIENT_SECRET")
    if not client_id or not client_secret:
        log.error("defina BLING_CLIENT_ID e BLING_CLIENT_SECRET no ambiente")
        return 2
    state_path = Path(args.state or os.environ.get("STATE_PATH")
                      or os.environ.get("VYPS_STATE_PATH")
                      or SCRIPT_DIR / "state.json")
    output_path = Path(args.output or os.environ.get("LIVE_JSON_PATH")
                       or os.environ.get("VYPS_LIVE_PATH")
                       or SCRIPT_DIR / "live.json")
    api_base = os.environ.get("BLING_API_BASE_URL", DEFAULT_API_BASE)
    token_url = os.environ.get("BLING_TOKEN_URL", DEFAULT_TOKEN_URL)

    state = State(state_path)
    client = BlingClient(client_id, client_secret, state, api_base, token_url)
    poller = Poller(client, state, output_path)

    if not args.loop:
        return 0 if poller.do_poll() else 1

    def _stop(signum, _frame):
        log.info("sinal %s recebido, encerrando", signum)
        STOP.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("poller em loop: poll a cada %ds, checagem a cada %ds",
             POLL_INTERVAL_SECONDS, FAST_CHECK_SECONDS)
    return poller.loop()


if __name__ == "__main__":
    raise SystemExit(main())
