"""
scripts/sync_pedidos_diario.py

Sync de pedidos pagos Shopify → BigQuery.
Gera pedidos_diario com UTMs para cruzamento com ads_diario.

Cruzamento Meta:   utm_campaign = campaign.id  |  utm_content = ad.id
Cruzamento Google: utm_campaign = campaign name (nome da campanha)

UTMs — por cliente:
  POD: vêm de note_attributes [{name: utm_*, value: ...}]
  SO:  vêm de landing_site (query string: ?utm_source=...&utm_campaign=...)

tipo_cliente (Source Of): 'novo' se o customer.orders_count da Shopify é 1, senão 'recorrente';
             o mesmo critério do resumo diário oficial (shopify/sync.py), então a soma dos
             'novo' por dia bate com shopify_diario.novos_clientes. Pedido sem customer fica nulo.
             Chave para CAC por campanha/adset (correlacao.fato_cac_campanha_adset).

novo_cliente: True se é o primeiro order_id do cliente no histórico completo do BQ
             (calculado post-load via UPDATE, independente do orders_count atual)

frete: coluna separada de total_price (valor_pago = total_price, frete = shipping_lines soma)

Uso:
    python scripts/sync_pedidos_diario.py
    python scripts/sync_pedidos_diario.py --cliente pod_kombucha --dias 30
    python scripts/sync_pedidos_diario.py --data-inicio 2026-10-01 --data-fim 2026-10-18
"""
import argparse
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qs

BASE_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv
load_dotenv(BASE_DIR / ".env")

import os
import requests

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger(__name__)

BRT = timezone(timedelta(hours=-3))
API_VERSION = "2025-01"

_CLIENT_CFG = {
    "source_of": {
        "store_env":    "SHOPIFY_STORE",
        "token_env":    "SHOPIFY_TOKEN",
        "utm_source":   "landing_site",   # UTMs no query string do landing_site
        "tipo_cliente": True,             # grava novo/recorrente (critério oficial)
    },
    "pod_kombucha": {
        "store_env":    "SHOPIFY_POD_STORE",
        "token_env":    "SHOPIFY_POD_TOKEN",
        "utm_source":   "note_attributes", # UTMs em note_attributes
    },
}

_FIELDS = (
    "id,name,created_at,total_price,current_subtotal_price,total_discounts,shipping_lines,"
    "financial_status,customer,email,source_name,note_attributes,landing_site,"
    "shipping_address,line_items"
)


def _get_headers(token: str) -> dict:
    return {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}


def _paginar_pedidos(store: str, token: str,
                     date_start: date, date_end: date,
                     financial_status: str | None = "paid",
                     fields: str = _FIELDS) -> list[dict]:
    """Busca os pedidos do período com cursor pagination (por padrão só os pagos)."""
    url = f"https://{store}.myshopify.com/admin/api/{API_VERSION}/orders.json"
    headers = _get_headers(token)
    params = {
        "limit":            250,
        "status":           "any",
        "created_at_min":   f"{date_start.isoformat()}T00:00:00-03:00",
        "created_at_max":   f"{date_end.isoformat()}T23:59:59-03:00",
        "fields":           fields,
    }
    if financial_status:
        params["financial_status"] = financial_status
    pedidos = []
    while True:
        r = requests.get(url, headers=headers, params=params, timeout=30)
        if r.status_code == 429:
            import time; time.sleep(float(r.headers.get("Retry-After", 2)))
            continue
        r.raise_for_status()
        batch = r.json().get("orders", [])
        pedidos.extend(batch)
        if not batch or len(batch) < 250:
            break
        link = r.headers.get("Link", "")
        next_url = None
        for part in link.split(","):
            if 'rel="next"' in part:
                next_url = part.split(";")[0].strip().strip("<>")
                break
        if not next_url:
            break
        url = next_url
        params = {}
    return pedidos


def _orders_count_por_cliente(store: str, token: str, customer_ids: list[str]) -> dict[str, int]:
    """
    {customer_id: orders_count} atual na Shopify. Mesma chamada do resumo oficial
    (shopify/client.py): customers.json?ids=, 250 por vez. Cliente não devolvido pela API
    conta 1 (igual ao oficial); lote que falha fica fora do mapa, e o pedido sai sem tipo.
    """
    url = f"https://{store}.myshopify.com/admin/api/{API_VERSION}/customers.json"
    headers = _get_headers(token)
    contagem: dict[str, int] = {}
    for i in range(0, len(customer_ids), 250):
        lote = customer_ids[i:i + 250]
        try:
            for _ in range(3):
                r = requests.get(url, headers=headers, timeout=30,
                                 params={"ids": ",".join(lote), "fields": "id,orders_count", "limit": 250})
                if r.status_code == 429:
                    import time; time.sleep(float(r.headers.get("Retry-After", 2)))
                    continue
                r.raise_for_status()
                break
            else:
                raise RuntimeError("rate limit persistente")
            achados = {str(c["id"]): int(c.get("orders_count") or 1) for c in r.json().get("customers", [])}
            contagem.update({cid: achados.get(cid, 1) for cid in lote})
        except Exception as exc:
            logger.warning("customers.json lote %d falhou: %s", i // 250 + 1, exc)
    return contagem


def _utms_from_note_attributes(note_attributes: list) -> dict:
    """Extrai UTMs de note_attributes [{name, value}] — POD."""
    utms = {}
    for attr in (note_attributes or []):
        k = attr.get("name", "").lower()
        v = attr.get("value") or None
        if k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"):
            utms[k] = v
    return utms


def _utms_from_landing_site(landing_site: str) -> dict:
    """Extrai UTMs do query string de landing_site — SO."""
    if not landing_site:
        return {}
    try:
        qs = parse_qs(urlparse(landing_site).query)
        return {
            k: qs[k][0] or None
            for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
            if k in qs and qs[k]
        }
    except Exception:
        return {}


def _normalizar(pedido: dict, cliente: str, utm_source_type: str, agora_iso: str,
                orders_count: dict[str, int] | None = None) -> dict:
    """Converte pedido Shopify para schema pedidos_diario."""
    created_raw = pedido.get("created_at", "")
    try:
        dt_utc  = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        dt_brt  = dt_utc.astimezone(BRT)
        data_brt    = dt_brt.date().isoformat()
        created_utc = dt_utc.isoformat()
    except Exception:
        data_brt    = created_raw[:10]
        created_utc = created_raw

    # UTMs: fonte depende do cliente
    if utm_source_type == "note_attributes":
        utms = _utms_from_note_attributes(pedido.get("note_attributes", []))
    else:
        utms = _utms_from_landing_site(pedido.get("landing_site"))

    # Frete: soma de shipping_lines
    frete = sum(float(s.get("price", 0)) for s in (pedido.get("shipping_lines") or []))

    # novo_cliente: None aqui — será calculado em batch após insert via BQ UPDATE
    customer = pedido.get("customer") or {}

    email = (customer.get("email") or pedido.get("email") or "").strip().lower() or None
    subtotal = pedido.get("current_subtotal_price")
    customer_id = str(customer.get("id", "")) or None
    oc = (orders_count or {}).get(customer_id)

    return {
        "cliente":        cliente,
        "order_id":       str(pedido["id"]),
        "order_name":     pedido.get("name"),
        "customer_id":    customer_id,
        "customer_email": email,
        "current_subtotal_price": float(subtotal) if subtotal is not None else None,
        "data_brt":       data_brt,
        "created_at_utc": created_utc,
        "status":         pedido.get("financial_status"),
        "valor_pago":     float(pedido.get("total_price") or 0),
        "frete":          round(frete, 2),
        "desconto":       float(pedido.get("total_discounts") or 0),
        "novo_cliente":   None,   # calculado em _atualizar_novo_cliente_bq
        "tipo_cliente":   None if oc is None else ("novo" if oc == 1 else "recorrente"),
        "customer_orders_count": oc,
        "utm_source":     utms.get("utm_source"),
        "utm_medium":     utms.get("utm_medium"),
        "utm_campaign":   utms.get("utm_campaign"),
        "utm_content":    utms.get("utm_content"),
        "utm_term":       utms.get("utm_term"),
        "source_name":    pedido.get("source_name"),
        "criado_em":      agora_iso,
        # só a UF do endereço de entrega: o endereço completo não é guardado
        "estado":         (pedido.get("shipping_address") or {}).get("province_code"),
    }


def _normalizar_itens(pedido: dict, cliente: str, data_brt: str, agora_iso: str) -> list[dict]:
    """Uma linha por item do pedido (SKU, produto, quantidade, receita do item após desconto)."""
    itens = []
    for it in pedido.get("line_items") or []:
        qtd = int(it.get("quantity") or 0)
        bruto = float(it.get("price") or 0) * qtd
        itens.append({
            "cliente":      cliente,
            "order_id":     str(pedido["id"]),
            "line_item_id": str(it["id"]),
            "data_brt":     data_brt,
            "sku":          (it.get("sku") or "").strip() or None,
            "produto":      it.get("title"),
            "variacao":     it.get("variant_title") or None,
            "quantidade":   qtd,
            "receita_item": round(bruto - float(it.get("total_discount") or 0), 2),
            "criado_em":    agora_iso,
        })
    return itens


def _sem_endereco(pedido: dict) -> dict:
    """Cópia do pedido para o raw, com o endereço de entrega reduzido à UF."""
    p = dict(pedido)
    if p.get("shipping_address"):
        p["shipping_address"] = {"province_code": p["shipping_address"].get("province_code")}
    return p


def _atualizar_novo_cliente_bq(cliente: str) -> int:
    """
    Recalcula novo_cliente no BQ após o MERGE.
    Critério: True se é o PRIMEIRO order_id do customer_id no histórico completo.
    Independente de orders_count atual — não regride com recompras futuras.
    """
    try:
        from db.bq_writer import enabled, _client as bq_client
        if not enabled():
            return 0
        import os as _os
        bq = bq_client()
        project = _os.environ.get("BQ_PROJECT", bq.project)
        dataset = _os.environ.get("BQ_DATASET", "guara_performance")
        p = f"{project}.{dataset}"

        sql = f"""
        UPDATE `{p}.pedidos_diario` T
        SET novo_cliente = (
          T.order_id = (
            SELECT MIN(order_id)
            FROM `{p}.pedidos_diario`
            WHERE cliente = T.cliente
              AND customer_id = T.customer_id
              AND customer_id IS NOT NULL
          )
        )
        WHERE cliente = '{cliente}'
          AND customer_id IS NOT NULL
        """
        job = bq.query(sql)
        job.result()
        return job.num_dml_affected_rows or 0
    except Exception as exc:
        logger.warning("[%s] _atualizar_novo_cliente_bq falha: %s", cliente, exc)
        return 0


def sync_cliente(cliente_key: str, date_start: date, date_end: date) -> int:
    cfg            = _CLIENT_CFG[cliente_key]
    store          = os.environ.get(cfg["store_env"], "").strip()
    token          = os.environ.get(cfg["token_env"], "").strip()
    utm_source_type = cfg["utm_source"]

    if not store or not token:
        raise RuntimeError("store/token não configurados")

    logger.info("[%s] Buscando pedidos %s → %s (utm via %s)",
                cliente_key, date_start, date_end, utm_source_type)
    pedidos_raw = _paginar_pedidos(store, token, date_start, date_end)
    logger.info("[%s] %d pedidos recebidos", cliente_key, len(pedidos_raw))

    agora = datetime.now(timezone.utc).isoformat()
    orders_count = None
    if cfg.get("tipo_cliente"):
        ids = sorted({str(p["customer"]["id"]) for p in pedidos_raw if (p.get("customer") or {}).get("id")})
        orders_count = _orders_count_por_cliente(store, token, ids)
        logger.info("[%s] orders_count de %d/%d clientes", cliente_key, len(orders_count), len(ids))
    rows  = [_normalizar(p, cliente_key, utm_source_type, agora, orders_count) for p in pedidos_raw]
    itens = [i for p, r in zip(pedidos_raw, rows) for i in _normalizar_itens(p, cliente_key, r["data_brt"], agora)]

    # Resposta da Shopify como veio (só os campos pedidos em _FIELDS: sem endereço nem telefone)
    from db.raw_writer import salvar_raw
    salvar_raw("raw_shopify_pedidos", ["cliente", "order_id"],
               [{"cliente": cliente_key, "order_id": p["id"], "payload": _sem_endereco(p)} for p in pedidos_raw])

    # _insert devolve 0 se gravou; erro aqui antes só virava warning e a etapa saía OK
    from db.bq_writer import enabled, _insert
    if enabled():
        for tabela, linhas in (("pedidos_diario", rows), ("pedido_itens", itens)):
            if _insert(tabela, linhas, f"{tabela}/{cliente_key}") != 0:
                raise RuntimeError(f"BigQuery não gravou {tabela}")

    # Recalcula novo_cliente para todo o histórico do cliente
    n_updated = _atualizar_novo_cliente_bq(cliente_key)
    logger.info("[%s] %d itens de pedido", cliente_key, len(itens))
    logger.info("[%s] ✅ %d pedidos | novo_cliente recalculado: %d linhas",
                cliente_key, len(rows), n_updated)
    return len(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cliente",     type=str, default=None)
    parser.add_argument("--dias",        type=int, default=8)
    parser.add_argument("--data-inicio", type=str, default=None)
    parser.add_argument("--data-fim",    type=str, default=None)
    args = parser.parse_args()

    from agent.tz import hoje_brt
    # Inclui o dia corrente (parcial): cada carga de 3h regrava a janela pelo order_id, como o shopify_diario.
    date_end   = date.fromisoformat(args.data_fim)   if args.data_fim   else hoje_brt()
    date_start = date.fromisoformat(args.data_inicio) if args.data_inicio else \
                 date_end - timedelta(days=args.dias - 1)

    from db.sync_alerts import registrar_resultado
    from utils.pausa import shopify_pausada
    clientes = [args.cliente] if args.cliente else list(_CLIENT_CFG)
    clientes = [k for k in clientes if not shopify_pausada(k)]  # SHOPIFY_PAUSADAS
    total = erros = 0
    for key in clientes:
        try:
            total += sync_cliente(key, date_start, date_end)
            registrar_resultado(key, "pedidos", sucesso=True)
        except Exception as exc:
            erros += 1
            logger.error("[%s] ❌ Sync pedidos falhou: %s", key, exc)
            registrar_resultado(key, "pedidos", sucesso=False, erro=str(exc))

    logger.info("Sync pedidos concluído: %d pedidos processados, %d cliente(s) com erro", total, erros)
    sys.exit(1 if erros else 0)


if __name__ == "__main__":
    main()
