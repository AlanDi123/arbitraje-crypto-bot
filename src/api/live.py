"""Broker real: manda órdenes a Binance con dinero de verdad.

Reglas de seguridad:
- cada orden lleva un identificador propio; si la conexión falla al enviarla, se
  pregunta por ese identificador en lugar de mandarla de nuevo;
- sólo se contabiliza lo que Binance informa como ejecutado, con su comisión real;
- las órdenes abiertas se guardan en disco: tras un corte se recuperan y cancelan.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import ccxt.async_support as ccxt

from ..arbitrage.model import COMPRA, Libro, Llenado, Orden
from ..utils.logger import obtener
from .market import Mercado

PREFIJO = "arb"
CERRADAS = ("closed", "canceled", "expired", "rejected")
VENTANA = 12.0  # segundos: Binance rechaza lo que tarda más de 10 (recvWindow)


class OrdenIncierta(RuntimeError):
    """No se pudo confirmar qué pasó con una orden: hay que frenar."""


@dataclass
class _Abierta:
    cid: str
    par: str
    lado: str
    cantidad: float
    precio: float
    ejecutado: float = 0.0
    creada: float = 0.0
    confirmada: bool = False  # Binance ya respondió que la recibió
    vistos: set[str] = field(default_factory=set)


class BrokerReal:
    real = True

    def __init__(self, mercado: Mercado, guardado: dict | None = None):
        self.m, self.x = mercado, mercado.x
        self._n = 0
        self.al_cambiar = lambda: None  # el motor guarda el estado cada vez que cambia una orden
        guardado = guardado or {}
        # ejecuciones que Binance informó y el motor todavía no contabilizó
        self._pendientes = [Llenado(**d) for d in guardado.get("pendientes", [])]
        self._abiertas: dict[str, _Abierta] = {
            n: _Abierta(**{**d, "vistos": set(d["vistos"])}) for n, d in guardado.get("abiertas", {}).items()
        }

    async def iniciar(self) -> list[Llenado]:
        """Recupera lo que pasó con las órdenes que quedaron abiertas y las cancela."""
        for nombre, a in list(self._abiertas.items()):
            if not a.confirmada:  # el corte fue justo al enviarla: podría estar llegando
                await asyncio.sleep(max(0.0, VENTANA - (time.time() - a.creada)))
            await self.cancelar(nombre)
        return self._tomar_pendientes()

    def vigente(self, nombre: str) -> Orden | None:
        a = self._abiertas.get(nombre)
        return Orden(a.par, a.lado, a.cantidad - a.ejecutado, a.precio) if a else None

    def libro_ajeno(self, par: str, libro: Libro) -> Libro:
        bids, asks = dict(libro.bids), dict(libro.asks)
        for a in self._abiertas.values():
            lado = bids if a.lado == COMPRA else asks
            if a.par == par and a.precio in lado:
                lado[a.precio] -= a.cantidad - a.ejecutado
        limpio = lambda d: tuple((p, q) for p, q in d.items() if q > 1e-12)  # noqa: E731
        return Libro(limpio(bids), limpio(asks))

    async def cotizar(self, nombre: str, orden: Orden) -> bool:
        if nombre in self._abiertas:
            await self.cancelar(nombre)
            if self._pendientes:
                return False  # la ejecutaron mientras se cancelaba: primero hay que cubrirse
        a = _Abierta(self._nuevo_id(), orden.par, orden.lado, orden.cantidad, orden.precio, creada=time.time())
        self._abiertas[nombre] = a  # se registra ANTES de enviarla
        self.al_cambiar()
        try:
            r = await self._enviar(a, "GTC")
        except ccxt.BaseError:
            del self._abiertas[nombre]
            self.al_cambiar()
            raise
        await self._actualizar(nombre, r)
        return True

    async def cancelar(self, nombre: str) -> None:
        a = self._abiertas.get(nombre)
        if not a:
            return
        try:
            await self.x.cancel_order(None, a.par, {"origClientOrderId": a.cid})
        except ccxt.OrderNotFound:
            pass  # ya se había ejecutado o cancelado
        r = await self._consultar(a)
        if r is not None and r.get("status") not in CERRADAS:
            raise OrdenIncierta(f"La orden {a.cid} de {a.par} sigue abierta después de cancelarla")
        await self._actualizar(nombre, r)
        self._abiertas.pop(nombre, None)
        self.al_cambiar()

    async def cancelar_todo(self) -> None:
        for nombre in list(self._abiertas):
            await self.cancelar(nombre)

    async def revisar(self, libros: dict[str, Libro]) -> list[Llenado]:
        for nombre in list(self._abiertas):
            await self._actualizar(nombre, await self._consultar(self._abiertas[nombre]))
        return self._tomar_pendientes()

    async def inmediata(self, orden: Orden) -> Llenado | None:
        a = _Abierta(self._nuevo_id(), orden.par, orden.lado, orden.cantidad, orden.precio, creada=time.time())
        clave = f"cobertura-{a.cid}"
        self._abiertas[clave] = a
        self.al_cambiar()
        try:
            r = await self._enviar(a, "IOC")
        except ccxt.BaseError:
            del self._abiertas[clave]
            self.al_cambiar()
            raise
        if r.get("status") not in CERRADAS:
            await asyncio.sleep(0.3)
            r = await self._consultar(a)
        antes = len(self._pendientes)
        await self._actualizar(clave, r)
        self._abiertas.pop(clave, None)
        nuevos, self._pendientes = self._pendientes[antes:], self._pendientes[:antes]
        return _sumar(nuevos)

    # -- detalles -----------------------------------------------------------

    def _nuevo_id(self) -> str:
        self._n += 1
        return f"{PREFIJO}{int(time.time() * 1000)}x{self._n}"

    async def _enviar(self, a: _Abierta, vigencia: str) -> dict:
        try:
            r = await self.x.create_order(
                a.par, "limit", a.lado, a.cantidad, a.precio, {"newClientOrderId": a.cid, "timeInForce": vigencia}
            )
        except ccxt.NetworkError as e:
            # Puede haber llegado o no. Nunca se reenvía a ciegas.
            obtener().warning("Conexión cortada al enviar %s (%s): consulto si llegó", a.cid, type(e).__name__)
            r = None
            for espera in (0.5, 1, 2, 4, 5):  # más que VENTANA: después ya no puede aparecer
                await asyncio.sleep(espera)
                r = await self._consultar(a)  # si tampoco se puede consultar: OrdenIncierta
                if r is not None:
                    break
            if r is None:
                raise ccxt.InvalidOrder(f"La orden {a.cid} no llegó a Binance") from e
        a.confirmada = True
        return r

    async def _consultar(self, a: _Abierta) -> dict | None:
        """Estado de la orden, o None si nunca llegó a Binance.

        Binance puede tardar un instante en mostrar una orden que ya aceptó. Si la
        orden está confirmada, «no existe» se trata como duda y no como respuesta.
        """
        ultimo: Exception | None = None
        for espera in (0, 0.5, 1.5, 3):
            await asyncio.sleep(espera)
            try:
                return await self.x.fetch_order(None, a.par, {"origClientOrderId": a.cid})
            except ccxt.OrderNotFound as e:
                if not a.confirmada:
                    return None
                ultimo = e
            except ccxt.NetworkError as e:
                ultimo = e
        raise OrdenIncierta(f"No pude consultar la orden {a.cid} de {a.par}") from ultimo

    async def _actualizar(self, nombre: str, r: dict | None) -> None:
        a = self._abiertas[nombre]
        if r is None:
            self._abiertas.pop(nombre, None)
            self.al_cambiar()
            return
        ejecutado = float(r.get("filled") or 0)
        if ejecutado > a.ejecutado + 1e-12:
            operaciones = await self._operaciones(a, r, ejecutado)
            reglas = self.m.reglas[a.par]
            for t in operaciones:
                a.vistos.add(str(t["id"]))
                comisiones: dict[str, float] = {}
                for c in t.get("fees") or ([t["fee"]] if t.get("fee") else []):
                    if c and c.get("cost"):
                        comisiones[c["currency"]] = comisiones.get(c["currency"], 0.0) + float(c["cost"])
                q, p = float(t["amount"]), float(t["price"])
                self._pendientes.append(
                    Llenado(a.par, reglas.base, reglas.cotizada, a.lado, q, q * p, comisiones, (t.get("timestamp") or 0) / 1000, str(t["id"]))
                )
            a.ejecutado = ejecutado
        if r.get("status") in CERRADAS:
            self._abiertas.pop(nombre, None)
        self.al_cambiar()

    async def _operaciones(self, a: _Abierta, r: dict, ejecutado: float) -> list[dict]:
        """Operaciones nuevas de la orden, que son las que traen la comisión exacta."""
        falta = ejecutado - a.ejecutado
        for espera in (0, 0.5, 1, 2, 4):
            await asyncio.sleep(espera)
            try:
                todas = await self.x.fetch_my_trades(a.par, None, None, {"orderId": r["id"]})
            except ccxt.NetworkError:
                continue
            nuevas = [t for t in todas if str(t["id"]) not in a.vistos]
            if abs(sum(float(t["amount"]) for t in nuevas) - falta) <= max(1e-9, falta * 1e-6):
                return nuevas
        raise OrdenIncierta(f"No coinciden las operaciones de la orden {a.cid} con lo ejecutado ({ejecutado})")

    def _tomar_pendientes(self) -> list[Llenado]:
        r, self._pendientes = self._pendientes, []
        return r

    def exportar(self) -> dict:
        return {
            "abiertas": {n: {**a.__dict__, "vistos": sorted(a.vistos)} for n, a in self._abiertas.items()},
            "pendientes": [dict(f.__dict__) for f in self._pendientes],
        }


def _sumar(partes: list[Llenado]) -> Llenado | None:
    if not partes:
        return None
    total = partes[0]
    for f in partes[1:]:
        total.cantidad += f.cantidad
        total.costo += f.costo
        for m, c in f.comisiones.items():
            total.comisiones[m] = total.comisiones.get(m, 0.0) + c
    return total
