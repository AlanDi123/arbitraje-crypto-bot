"""Broker simulado: precios reales, dinero ficticio y supuestos pesimistas.

Para no mostrar ganancias que no existirían:
- las órdenes tardan en entrar y en salir (LATENCIA_SIMULADA_SEGUNDOS);
- una orden propia sólo se ejecuta si alguien operó a un precio PEOR que el
  nuestro (al mismo precio se supone que estaban antes que nosotros);
- la cobertura vuelve a leer el libro después de la demora y paga su profundidad;
- la liquidez ya usada no se puede usar dos veces.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass

from ..arbitrage.model import COMPRA, Libro, Llenado, Orden, Reglas, redondear
from .market import Mercado


@dataclass
class _Viva:
    nombre: str
    orden: Orden
    resta: float
    desde: float
    hasta: float = math.inf


class BrokerSimulado:
    real = False

    def __init__(self, mercado: Mercado, latencia: float):
        self.m, self.latencia = mercado, latencia
        self._vivas: list[_Viva] = []
        self._usado: dict[tuple[str, str, float], float] = {}
        self._visto: dict[str, int] = {}
        self._desde: dict[str, float] = {}

    async def iniciar(self) -> list[Llenado]:
        return []

    def vigente(self, nombre: str) -> Orden | None:
        v = next((v for v in self._vivas if v.nombre == nombre and v.hasta == math.inf), None)
        return Orden(v.orden.par, v.orden.lado, v.resta, v.orden.precio) if v else None

    async def cotizar(self, nombre: str, orden: Orden) -> bool:
        await self.cancelar(nombre)
        ahora = self.m.ahora()
        self._vivas.append(_Viva(nombre, orden, orden.cantidad, ahora + self.latencia))
        self._desde.setdefault(orden.par, ahora)
        return True

    async def cancelar(self, nombre: str) -> None:
        for v in self._vivas:
            if v.nombre == nombre and v.hasta == math.inf:
                v.hasta = self.m.ahora() + self.latencia  # mientras tanto todavía la pueden ejecutar

    async def cancelar_todo(self) -> None:
        for v in list(self._vivas):
            await self.cancelar(v.nombre)

    def libro_ajeno(self, par: str, libro: Libro) -> Libro:
        """El libro real menos la liquidez que esta simulación ya consumió."""
        lados = {}
        for lado, niveles in (("bids", libro.bids), ("asks", libro.asks)):
            presentes = {p for p, _ in niveles}
            for clave in [k for k in self._usado if k[0] == par and k[1] == lado and k[2] not in presentes]:
                del self._usado[clave]
            lados[lado] = tuple((p, q - self._usado.get((par, lado, p), 0.0)) for p, q in niveles)
        return Libro(*(tuple(n for n in lados[k] if n[1] > 1e-12) for k in ("bids", "asks")))

    async def revisar(self, libros: dict[str, Libro]) -> list[Llenado]:
        """Ejecuciones de las órdenes que estaban esperando."""
        ahora = self.m.ahora()
        salida: list[Llenado] = []
        for par in {v.orden.par for v in self._vivas}:
            vivas = [v for v in self._vivas if v.orden.par == par]
            # 1) había alguien del otro lado cuando la orden entró
            if par in libros:
                for v in vivas:
                    if v.desde <= ahora < v.hasta and v.resta > 0:
                        salida += self._cruzar(v, libros[par], ahora)
            # 2) alguien vino después y operó a un precio peor que el nuestro
            margen = 2.0  # repasa un par de segundos por si alguna operación llegó tarde
            ops = await self.m.operaciones(par, self._desde.get(par, ahora) - margen)
            for op in sorted(ops, key=lambda o: o.id):
                if op.id <= self._visto.get(par, -1):
                    continue
                self._visto[par] = op.id
                self._desde[par] = max(self._desde.get(par, 0.0), op.ts)
                queda = op.cantidad
                for v in vivas:
                    if queda <= 0:
                        break
                    if not (v.desde <= op.ts < v.hasta) or v.resta <= 0:
                        continue
                    pasa = op.precio < v.orden.precio if v.orden.lado == COMPRA else op.precio > v.orden.precio
                    if pasa:
                        q = min(v.resta, queda)
                        queda -= q
                        v.resta = self._restar(v.resta, q)
                        salida.append(self._llenado(v.orden, q, q * v.orden.precio, op.ts, f"{par}-{op.id}", maker=True))
        self._vivas = [v for v in self._vivas if v.resta > 0 and ahora < v.hasta + 5]
        return salida

    def _cruzar(self, v: _Viva, libro: Libro, ts: float) -> list[Llenado]:
        q, costo = self._barrer(v.orden, v.resta, libro)
        if q <= 0:
            return []
        v.resta = self._restar(v.resta, q)
        return [self._llenado(v.orden, q, costo, ts, "libro", maker=False)]

    def _barrer(self, orden: Orden, cantidad: float, libro: Libro) -> tuple[float, float]:
        """Toma niveles del libro hasta el precio límite y los marca como usados."""
        lado = "asks" if orden.lado == COMPRA else "bids"
        lleno = costo = 0.0
        for precio, disponible in getattr(self.libro_ajeno(orden.par, libro), lado):
            conviene = precio <= orden.precio if orden.lado == COMPRA else precio >= orden.precio
            if not conviene or lleno >= cantidad:
                break
            q = redondear(min(disponible, cantidad - lleno), self.m.reglas[orden.par].paso_cantidad)
            if q <= 0:
                continue
            clave = (orden.par, lado, precio)
            self._usado[clave] = self._usado.get(clave, 0.0) + q
            lleno, costo = lleno + q, costo + q * precio
        return lleno, costo

    async def inmediata(self, orden: Orden) -> Llenado | None:
        """Orden IOC: ejecuta lo que haya hasta el precio límite y cancela el resto."""
        await asyncio.sleep(self.latencia)
        q, costo = self._barrer(orden, orden.cantidad, await self.m.libro(orden.par, 100))
        return self._llenado(orden, q, costo, self.m.ahora(), "ioc", maker=False) if q > 0 else None

    def _restar(self, resta: float, q: float) -> float:
        return 0.0 if resta - q < 1e-12 else resta - q

    def _llenado(self, o: Orden, q: float, costo: float, ts: float, id_: str, maker: bool) -> Llenado:
        r: Reglas = self.m.reglas[o.par]
        tasa = r.comision_maker if maker else r.comision_taker
        comision = {r.base: q * tasa} if o.lado == COMPRA else {r.cotizada: costo * tasa}
        return Llenado(o.par, r.base, r.cotizada, o.lado, q, costo, comision, ts, id_)

    def exportar(self) -> dict:
        return {}
