"""Comparador de USDT/ARS entre plataformas argentinas (CriptoYa). Sólo informa.

El bot opera entre Binance y Ripio Trade, las que permiten mover USDT y pesos por API.
Esto sirve para mirar el resto: las P2P y las billeteras sin API no se automatizan.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import aiohttp

URL = "https://criptoya.com/api/USDT/ARS/{monto}"


@dataclass(frozen=True)
class Cotiza:
    plataforma: str
    compra: float  # lo que se paga por 1 USDT, con comisiones
    venta: float  # lo que se recibe por 1 USDT, con comisiones


@dataclass(frozen=True)
class Ruta:
    comprar_en: str
    vender_en: str
    bruto: float
    neto: float  # después de `costo_fijo`


def interpretar(datos: dict, ahora: float, antiguedad_maxima: float = 600) -> list[Cotiza]:
    salida = []
    for nombre, d in datos.items():
        if not isinstance(d, dict):
            continue
        compra = float(d.get("totalAsk") or d.get("ask") or 0)
        venta = float(d.get("totalBid") or d.get("bid") or 0)
        if compra > 0 and venta > 0 and ahora - float(d.get("time") or 0) <= antiguedad_maxima:
            salida.append(Cotiza(nombre, compra, venta))
    return salida


def rutas(precios: list[Cotiza], monto: float, costo_fijo: float) -> list[Ruta]:
    """Todas las direcciones posibles, de mejor a peor."""
    r = []
    for a in precios:
        for b in precios:
            if a.plataforma != b.plataforma:
                bruto = b.venta / a.compra - 1
                r.append(Ruta(a.plataforma, b.plataforma, bruto, bruto - costo_fijo / monto))
    return sorted(r, key=lambda x: -x.neto)


async def consultar(monto: float) -> list[Cotiza]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=True) as s:
        async with s.get(URL.format(monto=f"{monto:g}")) as r:
            r.raise_for_status()
            return interpretar(await r.json(content_type=None), time.time())
