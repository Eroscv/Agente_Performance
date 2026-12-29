"""
Lojas Shopify pausadas: SHOPIFY_PAUSADAS no .env, chaves separadas por vírgula
(ex.: "pod_kombucha,botica"). Usado quando a loja desativa a API do app: os syncs
pulam a loja, sem falhar nem alertar, até a pausa sair do .env.
"""
import os
from pathlib import Path

FONTES_SHOPIFY = {"shopify", "pedidos", "shopify_clientes"}
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def lojas_pausadas() -> set[str]:
    valor = os.environ.get("SHOPIFY_PAUSADAS")
    if valor is None and ENV_FILE.exists():  # scripts que não carregam o .env no ambiente
        for linha in ENV_FILE.read_text().splitlines():
            if linha.startswith("SHOPIFY_PAUSADAS="):
                valor = linha.split("=", 1)[1].strip().strip("\"'")
    return {k.strip() for k in (valor or "").split(",") if k.strip()}


def shopify_pausada(cliente: str) -> bool:
    return cliente in lojas_pausadas()
