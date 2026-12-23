"""Falhas da carga de 14/12/2026 reproduzidas sem rede nem BigQuery de verdade.

- poddi / yampi: a Dooki derrubou a conexão na página 34 e a loja inteira foi perdida.
- pod_kombucha e source_of / pedidos, pod_kombucha / yampi: o 403 do BigQuery virava
  "BigQuery não gravou", sem o motivo.
- pod_kombucha / shopify_clientes: o aviso cortava a mensagem em 150 caracteres e a URL
  do 403 ocupava tudo, sem o motivo.
"""
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date
from pathlib import Path
from unittest import mock

import pytest
from google.api_core.exceptions import Forbidden
from google.cloud.bigquery import SchemaField

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dooki import sync as dooki  # noqa: E402
from db import bq_writer  # noqa: E402
from db.sync_alerts import _sem_url  # noqa: E402

URL_403 = ("GET https://bigquery.googleapis.com/bigquery/v2/projects/guara-db/queries/"
           "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0?maxResults=0&location=US&prettyPrint=false: ")
MOTIVO = "Access Denied: Table guara-db:guara_performance.pedidos_diario"


def _pedido(i, dia):
    return {"id": i, "created_at": {"date": f"{dia} 10:00:00.000000"}}


def test_dooki_queda_de_conexao_no_meio_da_paginacao_repete_so_a_pagina():
    paginas = {1: [_pedido(1, "2026-12-10"), _pedido(2, "2026-12-09")],
               2: [_pedido(3, "2026-12-08"), _pedido(4, "2026-11-01")]}
    pedidos_por_pagina = {}

    class Dooki(BaseHTTPRequestHandler):
        def do_GET(self):
            pagina = int(self.path.split("page=")[1].split("&")[0])
            pedidos_por_pagina[pagina] = pedidos_por_pagina.get(pagina, 0) + 1
            if pagina == 2 and pedidos_por_pagina[2] == 1:
                self.connection.shutdown(socket.SHUT_RDWR)  # derruba a conexão, sem resposta
                return
            corpo = __import__("json").dumps({"data": paginas.get(pagina, [])}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Dooki)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with mock.patch.object(dooki.time, "sleep"):
            pedidos = dooki.buscar_pedidos(f"http://127.0.0.1:{srv.server_port}", "t", "s",
                                           date(2026, 12, 1), date(2026, 12, 14))
    finally:
        srv.shutdown()
    assert [p["id"] for p in pedidos] == [1, 2, 3]
    assert pedidos_por_pagina[2] == 2  # a página que caiu foi pedida de novo


def test_dooki_sem_chegar_ao_inicio_do_periodo_falha_em_vez_de_gravar_metade():
    sessao = mock.Mock()
    sessao.get.return_value.status_code = 200
    sessao.get.return_value.json.return_value = {"data": [_pedido(i, "2026-12-10") for i in range(3)]}
    with mock.patch.object(dooki, "_sessao", return_value=sessao), \
         mock.patch.object(dooki, "MAX_PAGINAS", 3), mock.patch.object(dooki.time, "sleep"):
        with pytest.raises(RuntimeError, match="período incompleto"):
            dooki.buscar_pedidos("http://x", "t", "s", date(2026, 12, 1), date(2026, 12, 14))


def test_dooki_erro_do_bigquery_sobe_com_o_motivo():
    client = mock.Mock()
    client.query.return_value.result.side_effect = Forbidden(URL_403 + MOTIVO)
    with mock.patch.object(dooki, "_ensure_table"):
        with pytest.raises(Forbidden, match="Access Denied"):
            dooki.salvar_bigquery(client, [{"loja": "pod_kombucha", "order_id": 1}], "pod_kombucha")


def test_pedidos_erro_do_bigquery_sobe_com_o_motivo(tmp_path):
    cred = tmp_path / "sa.json"
    cred.write_text("{}")
    client = mock.MagicMock()
    client.query.return_value.result.side_effect = Forbidden(URL_403 + MOTIVO)
    client.load_table_from_json.return_value.errors = None
    client.get_table.return_value.schema = [SchemaField("cliente", "STRING")]
    with mock.patch.dict("os.environ", {"GOOGLE_APPLICATION_CREDENTIALS": str(cred)}), \
         mock.patch.object(bq_writer, "_client", return_value=client):
        assert bq_writer._insert("pedidos_diario", [{"cliente": "x"}], "d") == -1  # demais chamadores: igual a antes
        with pytest.raises(Forbidden, match="Access Denied"):
            bq_writer._insert("pedidos_diario", [{"cliente": "x"}], "d", levantar=True)


def test_aviso_mostra_o_motivo_do_403_e_nao_a_url():
    erro = str(Forbidden(URL_403 + MOTIVO))
    assert "Access" not in erro[:150]  # o bug: o corte do aviso só tinha a URL
    assert _sem_url(erro) == f"403 {MOTIVO}"
    assert _sem_url("timeout") == "timeout"


def test_aviso_do_403_da_shopify_traz_o_corpo_e_nao_a_url():
    # 18/12/2026: pod_kombucha e botica com a API da loja desativada; o aviso só tinha a URL
    import requests
    from db.sync_alerts import _motivo
    resp = requests.Response()
    resp.status_code, resp.reason = 403, "Forbidden"
    resp.url = "https://d5bead-1b.myshopify.com/admin/api/2024-01/orders.json?limit=250&status=any"
    resp._content = b'{"errors":"[API] API Access has been disabled"}'
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        motivo = _motivo(exc)
    assert motivo == '403 Client Error: Forbidden — {"errors":"[API] API Access has been disabled"}'
    assert _motivo(Forbidden(URL_403 + MOTIVO)) == f"403 {MOTIVO}"  # erro do BigQuery: sem corpo repetido
