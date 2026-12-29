"""Cuentas simuladas: precios reales, dinero ficticio y supuestos prudentes.

Para no mostrar ganancias que no existirían:
- los retiros tardan y pagan su comisión, igual que los reales;
- una venta pasiva sólo se ejecuta cuando alguien compró de verdad a un precio PEOR
  que el nuestro (al mismo precio se supone que había otros antes), y sólo por una
  parte de esa operación, porque también hay competencia;
- lo que se compra al instante paga la profundidad del libro.
"""

from __future__ import annotations

import time

from ..arbitrage.model import COMPRA, VENTA, Ejecucion, Libro, Operacion, Tarifa
from ..utils.config import Config
from .plaza import EN_CURSO, HECHO, Cupo, Plaza, Rechazo

# mínimos de retiro publicados al 29/12/2026: 5 USDT en los dos exchanges y 500 pesos en Ripio
MINIMOS = {"USDT": 5.0, "ARS": 500.0}


def simular_cuentas(cfg: Config, mercados: list[Plaza], banco: dict) -> list["PlazaSimulada"]:
    tarifas = {
        "USDT": Tarifa(fijo=cfg.retiro_usdt, minimo=MINIMOS["USDT"]),
        "ARS": Tarifa(proporcion=cfg.retiro_pesos, minimo=MINIMOS["ARS"]),
    }
    demoras = {"USDT": cfg.minutos_usdt * 60, "ARS": cfg.minutos_pesos * 60}
    limites = {1: cfg.retiros_por_dia, 30: cfg.retiros_por_mes}
    return [PlazaSimulada(m, banco, tarifas, demoras, cfg.participacion, limites, cfg.pesos_por_ano) for m in mercados]


class PlazaSimulada(Plaza):
    """Usa los datos públicos de `mercado` y guarda todo en `banco`, que va al disco."""

    def __init__(
        self,
        mercado: Plaza,
        banco: dict,
        tarifas: dict[str, Tarifa],
        demoras: dict[str, float],
        participacion: float,
        limites: dict[int, int],
        pesos_por_ano: float,
    ):
        self.m, self.nombre = mercado, mercado.nombre
        self.tarifas, self.demoras, self.participacion = tarifas, demoras, participacion
        self.limites = limites  # días → retiros de pesos permitidos
        self.pesos_por_ano = pesos_por_ano
        self.salidas: list[list[float]] = banco.setdefault("salidas", [])  # hora y monto de cada retiro de pesos
        for clave in ("cuentas", "ordenes", "viajes"):
            banco.setdefault(clave, {})
        self.cuenta: dict[str, float] = banco["cuentas"].setdefault(self.nombre, {})
        self.ordenes: dict[str, dict] = banco["ordenes"]
        self.viajes: dict[str, dict] = banco["viajes"]

    ahora = staticmethod(time.time)

    async def iniciar(self) -> None:
        await self.m.iniciar()
        self.reglas = self.m.reglas

    async def libro(self) -> Libro:
        return await self.m.libro()

    async def operaciones(self, desde: float) -> list[Operacion]:
        return await self.m.operaciones(desde)

    async def saldo(self, moneda: str) -> float:
        for v in self.viajes.values():
            if v["a"] == self.nombre and not v["llego"] and self.ahora() >= v["llega"]:
                v["llego"] = True
                self._mover(v["moneda"], v["neto"])
        return self.cuenta.get(moneda, 0.0)

    def _mover(self, moneda: str, monto: float) -> None:
        self.cuenta[moneda] = self.cuenta.get(moneda, 0.0) + monto

    # -- órdenes ------------------------------------------------------------------

    async def ordenar(self, cid: str, lado: str, cantidad: float, precio: float, pasiva: bool) -> None:
        gasta, monto = ("USDT", cantidad) if lado == VENTA else ("ARS", cantidad * precio)
        if self.cuenta.get(gasta, 0.0) < monto - 1e-6:
            raise Rechazo(f"{self.nombre}: saldo insuficiente")
        if not self.reglas.operable(cantidad, precio):
            raise Rechazo(f"{self.nombre}: la orden no llega al mínimo")
        libro = await self.m.libro()
        o = {"plaza": self.nombre, "lado": lado, "precio": precio, "pide": cantidad, "hecho": 0.0, "costo": 0.0, "comision": 0.0,
             "abierta": pasiva, "desde": self.ahora(), "vistas": []}  # fmt: skip
        if pasiva and lado == VENTA and libro.bids and precio <= libro.bids[0][0]:
            raise Rechazo(f"{self.nombre}: una orden pasiva no puede tomar la punta")
        if not pasiva:
            for p, q in libro.asks if lado == COMPRA else libro.bids:
                falta = cantidad - o["hecho"]
                if falta <= 1e-9 or (p > precio if lado == COMPRA else p < precio):
                    break
                self._ejecutar(o, min(q, falta), p, self.reglas.comision_taker)
        self.ordenes[cid] = o

    def _ejecutar(self, o: dict, q: float, precio: float, tasa: float) -> None:
        o["hecho"] += q
        o["costo"] += q * precio
        if o["lado"] == VENTA:
            comision = q * precio * tasa
            self._mover("USDT", -q)
            self._mover("ARS", q * precio - comision)
        else:
            comision = q * tasa
            self._mover("ARS", -q * precio)
            self._mover("USDT", q - comision)
        o["comision"] += comision

    async def orden(self, cid: str) -> Ejecucion | None:
        o = self.ordenes.get(cid)
        if not o:
            return None
        if o["abierta"]:
            # se repasa un rato hacia atrás porque Ripio publica con demora
            for op in await self.m.operaciones(o["desde"] - 60):
                if op.ts <= o["desde"] or op.id in o["vistas"] or not op.compra or op.precio <= o["precio"]:
                    continue
                o["vistas"].append(op.id)
                q = min(o["pide"] - o["hecho"], op.cantidad * self.participacion)
                if q > 1e-9:
                    self._ejecutar(o, q, o["precio"], self.reglas.comision_maker)
            o["abierta"] = o["pide"] - o["hecho"] > 1e-9
        en_usdt = o["lado"] == COMPRA
        return Ejecucion(o["abierta"], o["hecho"], o["costo"], o["comision"] if en_usdt else 0.0, 0.0 if en_usdt else o["comision"])

    async def cancelar(self, cid: str) -> None:
        if await self.orden(cid):
            self.ordenes[cid]["abierta"] = False

    # -- movimientos ----------------------------------------------------------------

    async def tarifa(self, moneda: str) -> Tarifa:
        return self.tarifas[moneda]

    async def destino(self, moneda: str) -> str:
        return self.nombre

    async def retirar(self, cid: str, moneda: str, monto: float, destino: str) -> None:
        t = self.tarifas[moneda]
        if not t.minimo <= monto <= self.cuenta.get(moneda, 0.0) + 1e-6:
            raise Rechazo(f"{self.nombre}: no se pueden retirar {monto:.2f} {moneda}")
        if moneda == "ARS":
            cupo = await self.cupo()
            if cupo.envios < 1 or cupo.pesos < monto:
                raise Rechazo(f"{self.nombre}: límite de retiros de pesos")
            self.salidas.append([self.ahora(), monto])
        self._mover(moneda, -monto)
        self.viajes[cid] = {"a": destino, "moneda": moneda, "neto": t.neto(monto), "llega": self.ahora() + self.demoras[moneda], "llego": False}

    async def retiro(self, cid: str, moneda: str, monto: float, pedido: float) -> str | None:
        v = self.viajes.get(cid)
        return None if not v else HECHO if self.ahora() >= v["llega"] else EN_CURSO

    async def cupo(self) -> Cupo:
        self.salidas[:] = [s for s in self.salidas if s[0] > self.ahora() - 365 * 86400]
        envios = min(n - sum(t > self.ahora() - dias * 86400 for t, _ in self.salidas) for dias, n in self.limites.items())
        return Cupo(envios, self.pesos_por_ano - sum(monto for _, monto in self.salidas))

    def olvidar_lo_terminado(self) -> None:
        """Entre ciclos, para que el archivo de estado no crezca."""
        for registro, vivo in ((self.ordenes, lambda o: o["abierta"]), (self.viajes, lambda v: not v["llego"])):
            for cid in [c for c, x in registro.items() if not vivo(x)]:
                del registro[cid]

    async def cerrar(self) -> None:
        await self.m.cerrar()
