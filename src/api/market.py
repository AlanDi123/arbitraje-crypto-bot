"""Datos de mercado de Binance a través de ccxt (no requieren credenciales)."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace

import ccxt.async_support as ccxt

from ..arbitrage.model import Libro, Punta, Reglas, redondear
from ..arbitrage.pricing import USDT_ARS, Cotizacion
from ..utils.logger import obtener


@dataclass(frozen=True)
class Operacion:
    """Una operación pública de otros participantes."""

    id: int
    ts: float
    precio: float
    cantidad: float


# Sitio oficial de Binance sólo para datos de mercado: no opera ni necesita clave
DATOS_PUBLICOS = "https://data-api.binance.vision/api/v3"


def opciones(api_key: str = "", api_secret: str = "") -> dict:
    return {
        "apiKey": api_key,
        "secret": api_secret,
        "enableRateLimit": True,
        "timeout": 10_000,
        "aiohttp_trust_env": True,
        "options": {
            "defaultType": "spot",
            "fetchMarkets": {"types": ["spot"]},
            "fetchMargins": False,  # sin esto ccxt consulta también los pares de margen
            "fetchCurrencies": False,
            "adjustForTimeDifference": True,
        },
    }


def crear_binance(api_key: str = "", api_secret: str = ""):
    x = ccxt.binance(opciones(api_key, api_secret))
    if not api_key:
        x.urls["api"]["public"] = DATOS_PUBLICOS
    return x


def pares_necesarios(cotizaciones: list[Cotizacion]) -> list[str]:
    pares = [USDT_ARS]
    for c in cotizaciones:
        pares += [p for p in (c.par, c.par_usdt) if p not in pares]
    return pares


class Mercado:
    def __init__(self, exchange, cotizaciones: list[Cotizacion], comision: float):
        self.x = exchange
        self.pares = pares_necesarios(cotizaciones)
        self.comision = comision
        self.reglas: dict[str, Reglas] = {}

    async def iniciar(self) -> None:
        mercados = await self.x.load_markets()
        for par in self.pares:
            m = mercados.get(par)
            if not m or not m.get("active", True):
                raise RuntimeError(f"Binance no tiene habilitado el par {par}. Quite esa moneda de COTIZACIONES.")
            limites = m.get("limits") or {}
            self.reglas[par] = Reglas(
                par=par,
                base=m["base"],
                cotizada=m["quote"],
                paso_precio=float(m["precision"]["price"]),
                paso_cantidad=float(m["precision"]["amount"]),
                minimo_cantidad=float((limites.get("amount") or {}).get("min") or 0),
                minimo_nocional=float((limites.get("cost") or {}).get("min") or 0),
                comision_maker=self.comision,
                comision_taker=self.comision,
            )

    def ahora(self) -> float:
        """Hora del exchange, corrigiendo el reloj de esta computadora."""
        return time.time() - (self.x.options.get("timeDifference") or 0) / 1000

    async def puntas(self, extra: tuple[str, ...] = ()) -> dict[str, Punta]:
        datos = await self.x.fetch_bids_asks([*self.pares, *extra])
        r = {p: Punta(float(t["bid"] or 0), float(t["ask"] or 0)) for p, t in datos.items()}
        for par in self.pares:
            # en X/ARS puede faltar una punta por falta de participantes; en los líquidos no
            if (par == USDT_ARS or par.endswith("/USDT")) and not (par in r and r[par].valida()):
                raise RuntimeError(f"Binance no devolvió un precio válido para {par}")
        return r

    async def libro(self, par: str, niveles: int = 20) -> Libro:
        d = await self.x.fetch_order_book(par, niveles)
        return Libro(
            tuple((float(n[0]), float(n[1])) for n in d["bids"]), tuple((float(n[0]), float(n[1])) for n in d["asks"])
        )

    async def operaciones(self, par: str, desde: float) -> list[Operacion]:
        # Se piden las últimas y se filtra acá: con fecha de inicio, ccxt limita la
        # ventana a una hora y X/ARS puede pasar varias horas sin operaciones.
        datos = await self.x.fetch_trades(par, None, 200)
        ops = [Operacion(int(t["id"]), t["timestamp"] / 1000, float(t["price"]), float(t["amount"])) for t in datos]
        return [o for o in ops if o.ts >= desde]

    async def probar_orden(self, par: str, precio: float) -> None:
        """Pide a Binance que valide una orden sin ejecutarla (order/test). Falla si la rechazaría."""
        r = self.reglas[par]
        precio = redondear(precio * 0.98, r.paso_precio)
        cantidad = redondear(max(r.minimo_nocional * 1.2 / precio, r.minimo_cantidad) + r.paso_cantidad, r.paso_cantidad)
        await self.x.create_order(par, "limit", "buy", cantidad, precio, {"timeInForce": "GTC", "test": True})

    async def leer_comisiones(self) -> None:
        """Comisiones reales de la cuenta (con impuestos y descuento por BNB)."""
        for par in self.pares:
            maker, taker = await self._comision(par)
            self.reglas[par] = replace(self.reglas[par], comision_maker=maker, comision_taker=taker)

    async def _comision(self, par: str) -> tuple[float, float]:
        try:
            d = await self.x.privateGetAccountCommission({"symbol": self.x.market(par)["id"]})
            desc = d.get("discount") or {}
            factor = float(desc.get("discount") or 1) if desc.get("enabledForAccount") and desc.get("enabledForSymbol") else 1.0
            maker = taker = 0.0
            for clave, parte in d.items():
                if not clave.endswith("Commission") or not isinstance(parte, dict):
                    continue
                f = factor if clave == "standardCommission" else 1.0
                lado = max(float(parte.get("buyer") or 0), float(parte.get("seller") or 0))
                maker += f * (float(parte.get("maker") or 0) + lado)
                taker += f * (float(parte.get("taker") or 0) + lado)
            return maker, taker
        except ccxt.BaseError as e:
            obtener().warning("Sin comisiones exactas para %s (%s); uso la tabla general", par, type(e).__name__)
            t = await self.x.fetch_trading_fee(par)
            return float(t["maker"]), float(t["taker"])

    async def cerrar(self) -> None:
        await self.x.close()
