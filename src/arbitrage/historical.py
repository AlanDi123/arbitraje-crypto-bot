"""Datos históricos reales para el backtest: operaciones de USDT/ARS en Ripio Trade
y precio máximo y mínimo de cada minuto en Binance. Los dos son públicos."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import numpy as np

DATOS = Path(__file__).resolve().parents[2] / "data" / "historico" / "usdt_ars.npz"
VELAS = "https://data-api.binance.vision/api/v3/klines"
OPERACIONES = "https://api.ripiotrade.co/v4/public/trades"
DIA = 86400
TICK = 0.1  # paso de precio en los dos exchanges


@dataclass
class Datos:
    # Ripio, una fila por operación
    t: np.ndarray
    precio: np.ndarray
    cantidad: np.ndarray
    compra: np.ndarray  # quien tomó la punta compraba
    # Binance, una fila por minuto desde `inicio`
    inicio: int
    alto: np.ndarray
    bajo: np.ndarray

    @classmethod
    def leer(cls, ruta: Path = DATOS) -> "Datos":
        with np.load(ruta, allow_pickle=False) as z:
            return cls(z["t"].astype(np.int64), z["precio"] * TICK, z["cantidad"].astype(float), z["compra"],
                       int(z["inicio"]), z["alto"] * TICK, z["bajo"] * TICK)  # fmt: skip

    def guardar(self, ruta: Path = DATOS) -> None:
        ticks = lambda x: np.rint(x / TICK).astype(np.int32)  # noqa: E731
        ruta.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(ruta, t=self.t.astype(np.uint32), precio=ticks(self.precio), cantidad=self.cantidad.astype(np.float32),
                            compra=self.compra, inicio=self.inicio, alto=ticks(self.alto), bajo=ticks(self.bajo))  # fmt: skip

    @property
    def fin(self) -> int:
        return self.inicio + 60 * len(self.alto)

    @property
    def dias(self) -> float:
        return (self.fin - self.inicio) / DIA

    def recortar(self, desde: int, hasta: int | None = None) -> "Datos":
        desde = max(self.inicio, desde - desde % 60)
        hasta = min(self.fin, hasta or self.fin)
        a, b = (desde - self.inicio) // 60, (hasta - self.inicio) // 60
        s = (self.t >= desde) & (self.t < hasta)
        return Datos(self.t[s], self.precio[s], self.cantidad[s], self.compra[s], desde, self.alto[a:b], self.bajo[a:b])


def armar(operaciones: list[tuple], velas: list[tuple], inicio: int, fin: int) -> Datos:
    """`operaciones`: (segundo, precio, cantidad, compra). `velas`: (segundo, máximo, mínimo)."""
    ops = sorted(o for o in operaciones if inicio <= o[0] < fin)
    n = (fin - inicio) // 60
    alto, bajo = np.full(n, np.nan), np.full(n, np.nan)
    for t, a, b in velas:
        if inicio <= t < fin:
            alto[(t - inicio) // 60], bajo[(t - inicio) // 60] = a, b
    # un minuto sin operaciones conserva el precio del anterior
    validos = np.flatnonzero(~np.isnan(alto))
    if not len(validos):
        raise RuntimeError("Binance no devolvió precios para ese período")
    ultimo = validos[np.maximum(np.searchsorted(validos, np.arange(n), "right") - 1, 0)]
    columnas = [np.array([o[i] for o in ops], dtype=tipo) for i, tipo in enumerate((np.int64, float, float, bool))]
    return Datos(*columnas, inicio, alto[ultimo], bajo[ultimo])


def actualizar(dias: int, ruta: Path = DATOS, avisar=print) -> None:
    """Descarga sólo lo que falta. Ripio permite un pedido por segundo: unos 15 segundos por día de datos."""
    fin = int(time.time()) // DIA * DIA
    inicio = fin - dias * DIA
    previos = Datos.leer(ruta) if ruta.exists() else None
    if previos is not None and previos.inicio <= inicio < previos.fin:
        desde = previos.fin
    else:
        previos, desde = None, inicio
    if desde < fin:
        avisar(f"Descargando {(fin - desde) // DIA} días. Tarda alrededor de {(fin - desde) / DIA / 4:.0f} minutos.")
        nuevos = armar(*asyncio.run(_bajar(desde, fin, avisar)), desde, fin)
        if previos is not None:
            juntar = lambda c: np.concatenate([getattr(previos, c), getattr(nuevos, c)])  # noqa: E731
            nuevos = Datos(*(juntar(c) for c in ("t", "precio", "cantidad", "compra")), previos.inicio, juntar("alto"), juntar("bajo"))
    else:
        nuevos = previos
    nuevos.recortar(inicio).guardar(ruta)
    avisar(f"Listo: {ruta}")


async def _bajar(desde: int, hasta: int, avisar) -> tuple[list, list]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), trust_env=True) as s:
        return tuple(await asyncio.gather(_operaciones(s, desde, hasta, avisar), _velas(s, desde, hasta)))


async def _json(s: aiohttp.ClientSession, url: str, params: dict):
    for intento in range(8):
        try:
            async with s.get(url, params=params) as r:
                r.raise_for_status()
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            error = e
            await asyncio.sleep(3 * (intento + 1))
    raise RuntimeError(f"No pude descargar {url}: {error}")


async def _velas(s: aiohttp.ClientSession, desde: int, hasta: int) -> list[tuple]:
    filas: list[tuple] = []
    while desde < hasta:
        d = await _json(s, VELAS, {"symbol": "USDTARS", "interval": "1m", "startTime": desde * 1000, "endTime": hasta * 1000 - 1, "limit": 1000})
        if not d:
            break
        filas += [(int(v[0]) // 1000, float(v[2]), float(v[3])) for v in d]
        desde = filas[-1][0] + 60
        await asyncio.sleep(0.1)
    return filas


async def _operaciones(s: aiohttp.ClientSession, desde: int, hasta: int, avisar) -> list[tuple]:
    """Va hacia atrás con el cursor de Ripio, que ignora el número de página."""
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
    segundos = lambda f: datetime.fromisoformat(f.replace("Z", "+00:00")).timestamp()  # noqa: E731
    vistas: dict[str, tuple] = {}
    cursor, paginas = iso(hasta), 0
    while segundos(cursor) > desde:
        inicio = time.monotonic()
        tope = max(desde, segundos(cursor) - 5 * DIA)  # Ripio rechaza períodos muy largos
        d = (await _json(s, OPERACIONES, {"pair": "USDT_ARS", "start_time": iso(tope), "end_time": cursor, "page_size": 200}))["data"]
        for x in d["trades"]:
            if not x.get("taker_side"):
                continue  # Ripio publica alguna sin decir quién la inició: no se puede usar
            vistas[x["id"]] = (int(segundos(x["date"])), float(x["price"]), float(x["amount"]), x["taker_side"] == "buy")
        siguiente = d.get("nc")
        cursor = siguiente if len(d["trades"]) == 200 and siguiente and siguiente < cursor else iso(tope)
        paginas += 1
        if paginas % 100 == 0:
            avisar(f"  Ripio: ya llegué al {cursor[:10]}")
        await asyncio.sleep(max(0.0, 1.05 - (time.monotonic() - inicio)))
    return list(vistas.values())
