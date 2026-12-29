"""Motor: cada vuelta mira precios, contabiliza, se cubre y vuelve a cotizar.

El estado es simplemente «cuánto tengo de cada moneda» comparado con «cuánto
quiero tener». Por eso se recupera solo: si una cobertura falla o el proceso se
corta, en la vuelta siguiente la diferencia sigue ahí y se vuelve a intentar.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import ccxt.async_support as ccxt

from ..api.live import OrdenIncierta
from ..api.market import Mercado
from ..utils.config import Config
from ..utils.logger import obtener
from ..utils.state import Almacen, Estado
from .model import COMPRA, Libro, Llenado, Orden, Punta, Saldos
from .pricing import (
    USDT_ARS,
    asignar_capital,
    limitar_a_saldo,
    objetivos,
    ordenes_de_cobertura,
    precio_cotizacion,
    precio_limite,
    tamano,
)
from .risk import A_USDT, OPERAR, Decision, Riesgo

RECUPERABLES = (ccxt.BaseError, OrdenIncierta, asyncio.TimeoutError, OSError, RuntimeError)


class CapitalInsuficiente(RuntimeError):
    pass


class Motor:
    def __init__(self, cfg: Config, mercado: Mercado, broker, almacen: Almacen, estado: Estado, avisar=lambda t: None):
        self.cfg, self.m, self.broker = cfg, mercado, broker
        self.almacen, self.e, self.avisar = almacen, estado, avisar
        self.saldos = Saldos(estado.saldos)
        self.e.saldos = self.saldos
        self.riesgo = Riesgo(cfg.archivo_parar, cfg.perdida_diaria, cfg.perdida_total, cfg.margen / 2)
        self.noticias_en_pausa = lambda: ""
        self.log = obtener()
        self.puntas: dict[str, Punta] = {}
        self.capital = 0.0
        self.reparto: dict[str, float] = {}
        self.decision = Decision(OPERAR)
        self.ultimos: list[dict] = []
        self.errores = 0
        self._activo = False
        self._parar = asyncio.Event()
        if broker.real:
            broker.al_cambiar = self.guardar

    # -- ciclo de vida --------------------------------------------------------

    async def recuperar(self) -> None:
        """Cancela las órdenes de la sesión anterior y contabiliza lo que se ejecutó."""
        self._contabilizar(await self.broker.iniciar())

    async def iniciar(self) -> None:
        await self.recuperar()
        self.puntas = await self.m.puntas(self._extra())
        self.capital = self._valor(self.puntas)
        if not self.e.capital_inicial:
            self.e.capital_inicial = self.capital
            self.e.inicio = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._repartir(exigir=True)
        self.guardar()

    async def correr(self) -> None:
        """Repite `paso` hasta que se pida parar."""
        while not self._parar.is_set():
            inicio = time.monotonic()
            espera = self.cfg.intervalo
            try:
                await self.paso()
                if self.errores >= 3:
                    self.avisar("✅ Conexión recuperada")
                self.errores = 0
            except RECUPERABLES as e:
                self.errores += 1
                espera = min(60.0, 2.0**self.errores)
                self.log.error("Vuelta fallida (%d seguidas): %s: %s", self.errores, type(e).__name__, e)
                if self.errores == 3:
                    self.avisar(f"⚠️ Tres errores seguidos: {type(e).__name__}. Retiro las órdenes y sigo intentando.")
                if self.errores >= 3:
                    await self._retirar_sin_fallar()
            try:
                await asyncio.wait_for(self._parar.wait(), max(0.05, espera - (time.monotonic() - inicio)))
            except asyncio.TimeoutError:
                pass

    def pedir_parada(self) -> None:
        self._parar.set()

    async def cerrar(self, liquidar: bool = False) -> None:
        """Retira las órdenes; con `liquidar`, además convierte todo a USDT."""
        for intento in range(3):
            try:
                await self.broker.cancelar_todo()
                self._contabilizar(await self.broker.revisar({}))
                if liquidar:
                    self.puntas = await self.m.puntas(self._extra())
                    await self._cubrir({m: 0.0 for m in objetivos({}, self.cfg.cotizaciones)})
                break
            except RECUPERABLES as e:
                self.log.error("No pude cerrar limpio (intento %d): %s", intento + 1, e)
                await asyncio.sleep(2)
        else:
            self.avisar("🚨 No pude confirmar el retiro de las órdenes. Revíselas en Binance.")
        self.guardar()

    async def _retirar_sin_fallar(self) -> None:
        try:
            await self.broker.cancelar_todo()
        except RECUPERABLES as e:
            self.log.warning("Todavía no pude retirar las órdenes: %s", e)

    # -- una vuelta -----------------------------------------------------------

    async def paso(self) -> None:
        pares = list(dict.fromkeys(c.par for c in self.cfg.cotizaciones))
        puntas, *libros = await asyncio.gather(self.m.puntas(self._extra()), *(self.m.libro(p) for p in pares))
        self.puntas = puntas
        libros = dict(zip(pares, libros))

        antes = Saldos(self.saldos)
        llenados = await self.broker.revisar(libros)
        self._contabilizar(llenados)
        self.capital = self._valor(puntas)

        previa = self.decision
        self.decision = self.riesgo.evaluar(self.e, self.capital, puntas, self.m.ahora())
        if self.decision.accion == OPERAR and (motivo := self.noticias_en_pausa()):
            self.decision = Decision("no_cotizar", motivo)
        if self.decision != previa and self.decision.motivo:
            self.log.warning("Freno: %s", self.decision.motivo)
            if self.decision.accion == A_USDT:
                self.avisar(f"🛑 {self.decision.motivo}. Paso todo a USDT.")
        if self.decision.accion != OPERAR:
            await self.broker.cancelar_todo()

        self._repartir()
        reparto = {} if self.decision.accion == A_USDT else self.reparto
        await self._cubrir(objetivos(reparto, self.cfg.cotizaciones))
        if llenados:
            self._cerrar_ciclo(antes, llenados)
        if self.decision.accion == OPERAR:
            await self._cotizar(libros)
        self.guardar()

    def _repartir(self, exigir: bool = False) -> None:
        minimo = self.minimo_por_orden()
        self.reparto = asignar_capital(
            self.capital, self.cfg.cotizaciones, self.cfg.pesos, minimo, self.cfg.tope_cotizacion
        )
        if not self.reparto:
            texto = f"Capital de {self.capital:.2f} USDT: no alcanza. El mínimo técnico hoy es {minimo / 0.98:.2f} USDT"
            if exigir:
                raise CapitalInsuficiente(texto)
            self.e.detenido = self.e.detenido or texto

    def minimo_por_orden(self) -> float:
        """Menor orden (USDT) que Binance acepta en los tres pasos, con 25 % de aire."""
        usdt = self.puntas[USDT_ARS]
        minimos = [self.m.reglas[USDT_ARS].minimo_nocional / usdt.bid, self.m.reglas[USDT_ARS].minimo_cantidad]
        for c in self.cfg.cotizaciones:
            x = self.puntas[c.par_usdt]
            r, ru = self.m.reglas[c.par], self.m.reglas[c.par_usdt]
            minimos += [r.minimo_nocional / usdt.bid, r.minimo_cantidad * x.ask, ru.minimo_nocional, ru.minimo_cantidad * x.ask]
        return 1.25 * max(minimos)

    async def _cubrir(self, meta: dict[str, float]) -> None:
        """Lleva el inventario al objetivo con órdenes inmediatas."""
        for orden in ordenes_de_cobertura(self.saldos, meta, self.puntas, self.m.reglas, self.cfg.tolerancia_cobertura):
            recortada = limitar_a_saldo(orden, self.saldos, self.m.reglas[orden.par])
            if not recortada:
                continue
            f = await self.broker.inmediata(recortada)
            if f:
                self._contabilizar([f])
            if not f or f.cantidad < recortada.cantidad * 0.999:
                self.log.warning("Cobertura incompleta en %s: reintento en la próxima vuelta", orden.par)

    async def _cotizar(self, libros) -> None:
        usdt = self.puntas[USDT_ARS]
        for c in self.cfg.cotizaciones:
            monto = self.reparto.get(c.nombre, 0.0)
            actual = self.broker.vigente(c.nombre)
            if monto <= 0:
                if actual:
                    await self.broker.cancelar(c.nombre)
                continue
            reglas = self.m.reglas[c.par]
            limite = precio_limite(c, self.puntas[c.par_usdt], usdt, self.m.reglas, self.cfg.margen)
            ajeno = self.broker.libro_ajeno(c.par, libros[c.par])
            precio = precio_cotizacion(c, limite, ajeno, reglas.paso_precio)
            cantidad = tamano(c, monto, precio, usdt, self.saldos, reglas)
            if actual and self._sirve(c.lado, actual, limite, precio, cantidad, ajeno):
                continue
            if cantidad > 0:
                await self.broker.cotizar(c.nombre, Orden(c.par, c.lado, cantidad, precio))
            elif actual:
                await self.broker.cancelar(c.nombre)

    def _sirve(self, lado: str, actual: Orden, limite: float, precio: float, cantidad: float, ajeno: Libro) -> bool:
        """¿Conviene dejar la orden donde está? Evita reponerla por cambios mínimos."""
        signo = 1 if lado == COMPRA else -1
        exceso = signo * (actual.precio / limite - 1)
        if exceso > self.cfg.margen / 4:  # quedó demasiado generosa: cede hasta un cuarto del margen
            return False
        punta = ajeno.bids if lado == COMPRA else ajeno.asks
        superada = bool(punta) and signo * (punta[0][0] - actual.precio) >= 0
        if superada and signo * (precio - actual.precio) > 0:  # otro se puso adelante y todavía conviene mejorar
            return False
        if signo * (actual.precio - precio) / precio > 0.001:  # se puede cobrar más con un precio mejor
            return False
        return actual.cantidad >= cantidad * 0.8

    # -- contabilidad ---------------------------------------------------------

    def _extra(self) -> tuple[str, ...]:
        return ("BNB/USDT",) if self.saldos.de("BNB") else ()

    def _precios(self, puntas: dict[str, Punta]) -> dict[str, float]:
        precios = {"ARS": 1 / puntas[USDT_ARS].medio}
        for par, p in puntas.items():
            if par.endswith("/USDT") and p.valida():
                precios[par.split("/")[0]] = p.medio
        return precios

    def _valor(self, puntas: dict[str, Punta], saldos: Saldos | None = None) -> float:
        saldos = self.saldos if saldos is None else saldos
        precios = self._precios(puntas)
        # si recién se empezó a pagar con BNB, su precio llega en la próxima vuelta
        return Saldos({m: v for m, v in saldos.items() if m != "BNB" or "BNB" in precios}).valor(precios)

    def _contabilizar(self, llenados: list[Llenado]) -> None:
        for f in llenados:
            self.saldos.aplicar(f)
            self.log.info("Ejecutada %s %s %.8g a %.8g", "compra" if f.lado == COMPRA else "venta", f.par, f.cantidad, f.precio)
        if llenados:
            self.guardar()

    def _cerrar_ciclo(self, antes: Saldos, llenados: list[Llenado]) -> None:
        """Ganancia del ciclo: cambio de saldos valuado con UN mismo juego de precios.

        Así no se mezcla con la suba o la baja del inventario, que va aparte.
        """
        ganancia = self._valor(self.puntas) - self._valor(self.puntas, antes)
        a_usdt = 1 / self.puntas[USDT_ARS].medio
        monto = sum(f.costo * (a_usdt if f.cotizada == "ARS" else 1) for f in llenados)
        nombres = sorted({f"{f.base}_{'COMPRA' if f.lado == COMPRA else 'VENTA'}" for f in llenados})
        self.capital = self._valor(self.puntas)
        self.e.ciclos += 1
        self.e.ganadores += ganancia > 0
        self.e.ganancia_ciclos += ganancia
        self.e.volumen += monto
        fila = {
            "fecha": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "numero": self.e.ciclos,
            "operacion": "+".join(nombres),
            "monto_usdt": round(monto, 4),
            "ganancia_usdt": round(ganancia, 6),
            "ganancia_pct": round(ganancia / monto * 100, 4) if monto else 0,
            "capital_usdt": round(self.capital, 4),
            "detalle": " | ".join(f"{f.par} {f.cantidad:.8g} a {f.precio:.8g}" for f in llenados),
        }
        self.almacen.anotar_ciclo(fila)
        self.ultimos = [*self.ultimos, fila][-10:]
        texto = f"Ciclo {self.e.ciclos} {fila['operacion']}: {ganancia:+.4f} USDT sobre {monto:.2f} | capital {self.capital:.2f}"
        self.log.info(texto)
        self.avisar(f"{'🟢' if ganancia > 0 else '🔴'} [{self.cfg.modo}] {texto}")

    def guardar(self) -> None:
        self.e.ordenes = self.broker.exportar()
        self.almacen.guardar(self.e)
