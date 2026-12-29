"""Backtest: el mismo motor que opera de verdad, con el reloj y los precios del pasado.

No hay una segunda versión de la estrategia que pueda decir otra cosa. Lo único
inventado es el libro de Ripio, que nadie guarda: se reconstruye con las últimas
operaciones reales. En Binance se usa siempre el peor precio de cada minuto.

Lo que no se puede saber es cuánta competencia habría habido. Por eso hay tres
escenarios, que cambian qué parte de cada compra nos toca y cuánto tardan los envíos.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from ..api.plaza import Plaza, Rechazo
from ..api.simulado import simular_cuentas
from ..utils.config import Config
from ..utils.state import Almacen, Estado
from .engine import ALLA, CASA, CapitalInsuficiente, Motor
from .historical import Datos
from .model import Libro, Operacion, Reglas

# Publicadas por cada exchange al 29/12/2026. En vivo se leen por API.
REGLAS = {
    CASA: dict(paso_precio=0.1, paso_cantidad=1.0, minimo_cantidad=1.0, minimo_nocional=2000.0),
    ALLA: dict(paso_precio=0.1, paso_cantidad=0.01, minimo_cantidad=0.85, minimo_nocional=1500.0),
}


# Días en los que Binance no dejó retirar USDT, en UTC: nadie habría podido empezar un ciclo.
# Del robo del 29/10/2026 hasta que reabrió los retiros de USDT, el 1/11.
SIN_RETIROS = (("2026-10-29", "2026-11-02"),)


@dataclass(frozen=True)
class Escenario:
    nombre: str
    participacion: float  # parte de cada compra ajena que nos toca
    minutos_usdt: float
    minutos_pesos: float


ESCENARIOS = (
    Escenario("Pesimista", 0.10, 20, 60),
    Escenario("Central", 0.30, 6, 5),
    Escenario("Optimista", 0.60, 3, 2),
)


@dataclass
class Resultado:
    capital: float
    final: float
    dias: float
    ciclos: list[dict] = field(default_factory=list)
    intentos: int = 0
    detenido: str = ""
    sin_capital: bool = False

    @property
    def ganancia(self) -> float:
        return self.final - self.capital

    @property
    def al_mes(self) -> float:
        return self.ganancia / self.dias * 30 if self.dias else 0.0


class Reloj:
    t = 0.0

    def __call__(self) -> float:
        return self.t


class _Pasado:
    """Índices para saber qué se veía en cada momento."""

    def __init__(self, d: Datos):
        self.d = d
        self.i_compras, self.i_ventas = np.flatnonzero(d.compra), np.flatnonzero(~d.compra)
        self.t_compras, self.t_ventas = d.t[self.i_compras], d.t[self.i_ventas]

    def ultimas(self, t: float, compras: bool) -> np.ndarray:
        ts, i = (self.t_compras, self.i_compras) if compras else (self.t_ventas, self.i_ventas)
        k = np.searchsorted(ts, t, "right")
        return i[max(0, k - 3) : k]


class BinanceHistorico(Plaza):
    nombre = CASA

    def __init__(self, d: Datos, reloj: Reloj, comision: float):
        self.d, self.reloj = d, reloj
        self.reglas = Reglas(**REGLAS[CASA], comision_maker=comision, comision_taker=comision)

    async def libro(self) -> Libro:
        m = min(len(self.d.alto) - 1, int(self.reloj.t - self.d.inicio) // 60)
        return Libro(((float(self.d.bajo[m]), 1e9),), ((float(self.d.alto[m]), 1e9),))


class RipioHistorico(Plaza):
    nombre = ALLA

    def __init__(self, pasado: _Pasado, reloj: Reloj, maker: float, taker: float, participacion: float):
        self.p, self.reloj, self.participacion = pasado, reloj, participacion
        self.reglas = Reglas(**REGLAS[ALLA], comision_maker=maker, comision_taker=taker)

    async def libro(self) -> Libro:
        d, compras, ventas = self.p.d, self.p.ultimas(self.reloj.t, True), self.p.ultimas(self.reloj.t, False)
        asks = ((float(np.median(d.precio[compras])), 1e9),) if len(compras) else ()
        # alguien compraba a ese precio, pero quizá por poco: se cuenta sólo una parte
        bids = ((float(d.precio[ventas].min()), float(d.cantidad[ventas].sum()) * self.participacion),) if len(ventas) else ()
        if asks and bids and bids[0][0] >= asks[0][0]:
            bids = ()
        return Libro(bids, asks)

    async def operaciones(self, desde: float) -> list[Operacion]:
        d = self.p.d
        a, b = np.searchsorted(d.t, desde, "left"), np.searchsorted(d.t, self.reloj.t, "right")
        return [Operacion(str(i), float(d.t[i]), float(d.precio[i]), float(d.cantidad[i]), bool(d.compra[i])) for i in range(a, b)]


class _EnMemoria(Almacen):
    def __init__(self):
        self.ciclos: list[dict] = []

    def guardar(self, e: Estado) -> None:
        pass

    def anotar_ciclo(self, fila: dict) -> None:
        self.ciclos.append(fila)


def candidatos(p: _Pasado, cfg: Config) -> np.ndarray:
    """Minutos en los que un ciclo podría convenir. Es un filtro generoso: decide el motor."""
    d = p.d
    minutos = d.inicio + 60 * np.arange(len(d.alto)) + 59
    neto = (1 - cfg.comision) * (1 - cfg.retiro_pesos) / d.alto
    mejor = np.zeros(len(minutos))
    for ts, indices, comision in ((p.t_compras, p.i_compras, cfg.ripio_maker), (p.t_ventas, p.i_ventas, cfg.ripio_taker)):
        k = np.searchsorted(ts, minutos, "right")
        ok = k >= 3
        maximo = np.max([d.precio[indices[k[ok] - j]] for j in (1, 2, 3)], axis=0)
        mejor[ok] = np.maximum(mejor[ok], maximo * (1 - comision) * neto[ok])
    sirve = mejor - 1 >= cfg.margen
    for desde, hasta in SIN_RETIROS:
        a, b = (np.datetime64(x, "s").astype(int) for x in (desde, hasta))
        sirve &= (minutos < a) | (minutos >= b)
    return minutos[sirve]


async def _correr(datos: Datos, cfg: Config) -> Resultado:
    reloj, pasado, banco = Reloj(), _Pasado(datos), {}
    reloj.t = datos.inicio + 59
    mercados = [
        BinanceHistorico(datos, reloj, cfg.comision),
        RipioHistorico(pasado, reloj, cfg.ripio_maker, cfg.ripio_taker, cfg.participacion),
    ]
    plazas = simular_cuentas(cfg, mercados, banco)
    for p in plazas:
        p.ahora = reloj
        await p.iniciar()
    banco["cuentas"][CASA]["USDT"] = cfg.capital
    almacen, estado = _EnMemoria(), Estado("simulado", saldos={CASA: {"USDT": cfg.capital}})
    motor = Motor(cfg, *plazas, almacen, estado)
    motor.ahora, motor.log = reloj, logging.getLogger("backtest")
    motor.log.setLevel(logging.CRITICAL)
    try:
        await motor.iniciar()
    except CapitalInsuficiente:
        return Resultado(cfg.capital, cfg.capital, datos.dias, sin_capital=True)
    entradas = candidatos(pasado, cfg)
    while reloj.t < datos.fin - 60:
        if motor.en_casa():
            k = np.searchsorted(entradas, reloj.t, "right")
            if k == len(entradas) or estado.detenido:
                break
            reloj.t = float(entradas[k])
        elif estado.envio:
            reloj.t = max(reloj.t + 60, banco["viajes"][estado.envio["cid"]]["llega"])
        else:
            reloj.t += 60
        try:
            await motor.paso()
        except Rechazo:
            pass  # el motor lo vuelve a intentar en la vuelta siguiente
    return Resultado(cfg.capital, motor.valor(), datos.dias, almacen.ciclos, estado.intentos, estado.detenido)


def simular(datos: Datos, cfg: Config, capital: float, escenario: Escenario) -> Resultado:
    cfg = replace(cfg, modo="simulado", capital=capital, participacion=escenario.participacion, minutos_usdt=escenario.minutos_usdt,
                  minutos_pesos=escenario.minutos_pesos, datos=Path("no-existe"))  # fmt: skip
    return asyncio.run(_correr(datos, cfg))
