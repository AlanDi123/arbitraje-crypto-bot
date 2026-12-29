"""Backtest con operaciones reales de Binance, usando las funciones del bot.

Qué supone: el bot tenía una orden puesta y alguien operó a un precio peor que el
suyo, así que se la ejecutaron a él primero. Qué NO puede saber: cómo habrían
reaccionado otros bots. Por eso se muestran tres escenarios y no un número único.

Descuenta comisiones, deslizamiento, redondeos, mínimos de orden y la
devaluación de los pesos que hay que tener para poder cotizar. También aplica los
frenos por pérdida del bot, revisados una vez por hora.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from ..utils.state import Estado
from .historical import DATOS
from .model import COMPRA, Libro, Llenado, Punta, Reglas, Saldos, redondear
from .pricing import (
    USDT_ARS,
    Cotizacion,
    asignar_capital,
    limitar_a_saldo,
    objetivos,
    ordenes_de_cobertura,
    precio_cotizacion,
    precio_limite,
    tamano,
)
from .risk import OPERAR, Riesgo

# paso de precio, paso de cantidad, mínimo por orden (en la moneda cotizada).
# Los pasos salen de los propios datos; en vivo todo se lee de la API.
_REGLAS = {
    "USDT/ARS": (0.1, 1.0, 10_000),
    "ETH/ARS": (1.0, 0.00001, 10_000),
    "USDC/ARS": (0.1, 1.0, 10_000),
    "BTC/ARS": (1.0, 0.00001, 10_000),
    "ETH/USDT": (0.01, 0.0001, 5),
    "USDC/USDT": (0.00001, 1.0, 5),
    "BTC/USDT": (0.01, 0.00001, 5),
}


def reglas_historicas(comision: float) -> dict[str, Reglas]:
    return {
        par: Reglas(par, *par.split("/"), pp, pq, pq, mn, comision, comision) for par, (pp, pq, mn) in _REGLAS.items()
    }


@dataclass(frozen=True)
class Escenario:
    nombre: str
    retraso: int  # segundos entre mirar, cotizar y cubrirse (1 o 3)
    captura: float  # parte de las oportunidades que no se lleva otro bot
    mejora_punta: bool  # True: cobra casi el precio que pagó el otro; False: sólo su límite
    deslizamiento: float = 0.0005


ESCENARIOS = (
    Escenario("Pesimista", 3, 0.5, False),
    Escenario("Central", 3, 1.0, False),
    Escenario("Optimista", 1, 1.0, True),
)


@dataclass
class Ciclo:
    ts: float
    operacion: str
    monto: float
    ganancia: float
    capital: float

    @property
    def fecha(self) -> str:
        return datetime.fromtimestamp(self.ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Resultado:
    capital_inicial: float
    capital_final: float = 0.0
    dias: int = 0
    ciclos: list[Ciclo] = field(default_factory=list)
    peor_caida: float = 0.0
    sin_capital: bool = False
    detenido: str = ""  # motivo, si saltó el freno por pérdida total
    pausas: int = 0  # veces que saltó el freno diario
    en_uso: float = 0.0
    curva: list[tuple[float, float]] = field(default_factory=list)

    @property
    def por_ciclos(self) -> float:
        return sum(c.ganancia for c in self.ciclos)

    @property
    def neto(self) -> float:
        return self.capital_final - self.capital_inicial

    @property
    def inventario(self) -> float:
        """Costo de tener pesos: devaluación, compra inicial y venta final."""
        return self.neto - self.por_ciclos

    def al_mes(self, x: float) -> float:
        return x / self.dias * 30 if self.dias else 0.0

    @property
    def aciertos(self) -> float:
        return sum(c.ganancia > 0 for c in self.ciclos) / len(self.ciclos) if self.ciclos else 0.0


@dataclass
class Datos:
    candidatas: np.ndarray
    precios: np.ndarray  # hora, USDT/ARS y una columna X/USDT por moneda
    monedas: tuple[str, ...]
    columnas: dict[str, int]
    dias: list[str]

    @classmethod
    def leer(cls, ruta: Path = DATOS) -> "Datos":
        with np.load(ruta, allow_pickle=False) as z:
            return cls(
                z["candidatas"],
                z["precios"],
                tuple(str(m) for m in z["monedas"]),
                {str(c): i for i, c in enumerate(z["columnas"])},
                [str(d) for d in z["dias"]],
            )


def simular(
    datos: Datos,
    capital: float,
    escenario: Escenario,
    cotizaciones: list[Cotizacion],
    pesos: dict[str, float],
    margen: float = 0.012,
    comision: float = 0.001,
    tope: float = 250.0,
    semilla: int = 1,
    perdida_diaria: float = 0.03,
    perdida_total: float = 0.10,
) -> Resultado:
    azar = random.Random(semilla)
    reglas = reglas_historicas(comision)
    por_clave = {(datos.monedas.index(c.moneda), 0 if c.lado == COMPRA else 1): c for c in cotizaciones}
    k = datos.columnas
    r = f"_{escenario.retraso}s"
    i_x0, i_u0, i_edad, i_x1, i_u1 = (k[n + r] for n in ("x_ref", "u_ref", "edad_ref", "x_cob", "u_cob"))
    precios = datos.precios
    res = Resultado(capital, dias=len(datos.dias))
    saldos = Saldos(USDT=capital)

    def puntas_de_hora(i: int) -> dict[str, Punta]:
        p = {USDT_ARS: _punta(precios[i, 1], escenario.deslizamiento)}
        for n, m in enumerate(datos.monedas):
            p[f"{m}/USDT"] = _punta(precios[i, 2 + n], escenario.deslizamiento)
        return p

    def valor(p: dict[str, Punta]) -> float:
        en_usdt = {par.split("/")[0]: q.medio for par, q in p.items() if par.endswith("/USDT")}
        return saldos.valor({**en_usdt, "ARS": 1 / p[USDT_ARS].medio})

    def cubrir(meta: dict[str, float], p: dict[str, Punta]) -> None:
        for o in ordenes_de_cobertura(saldos, meta, p, reglas, 0.003):
            o = limitar_a_saldo(o, saldos, reglas[o.par])
            if o:
                precio = p[o.par].ask if o.lado == COMPRA else p[o.par].bid
                saldos.aplicar(_llenado(reglas[o.par], o.lado, o.cantidad, precio))

    def repartir(total: float, p: dict[str, Punta]) -> dict[str, float]:
        minimo = 1.25 * max(
            max(reglas[c.par].minimo_nocional / p[USDT_ARS].bid, reglas[c.par_usdt].minimo_nocional) for c in cotizaciones
        )
        return asignar_capital(total, cotizaciones, pesos, minimo, tope)

    hora = 0
    p = puntas_de_hora(0)
    reparto = repartir(capital, p)
    if not reparto:
        res.sin_capital, res.capital_final = True, capital
        return res
    res.en_uso = sum(reparto.values())
    cubrir(objetivos(reparto, cotizaciones), p)
    maximo, libre = capital, {}
    estado = Estado("backtest", capital_inicial=capital)
    riesgo = Riesgo(Path("no-existe/PARAR"), perdida_diaria, perdida_total, float("inf"))
    operando = True

    for fila in datos.candidatas:
        ts = fila[0]
        while hora + 1 < len(precios) and precios[hora + 1, 0] <= ts:
            hora += 1
            p = puntas_de_hora(hora)
            total = valor(p)
            maximo = max(maximo, total)
            antes_operando, operando = operando, riesgo.evaluar(estado, total, p, precios[hora, 0]).accion == OPERAR
            res.pausas += antes_operando and not operando and not estado.detenido
            cubrir(objetivos(reparto if operando else {}, cotizaciones), p)
            res.peor_caida = max(res.peor_caida, 1 - total / maximo)
            if hora % 24 == 0:
                res.curva.append((precios[hora, 0], total))
        c = por_clave.get((int(fila[1]), int(fila[2])))
        if not operando or c is None or reparto.get(c.nombre, 0) <= 0 or ts < libre.get(c.nombre, 0) or not fila[i_edad] <= 60:
            continue
        x, usdt = Punta(fila[i_x0], fila[i_x0]), Punta(fila[i_u0], fila[i_u0])
        limite = precio_limite(c, x, usdt, reglas, margen)
        visto = fila[3]
        if not (visto < limite if c.lado == COMPRA else visto > limite):
            continue
        precio = limite
        if escenario.mejora_punta:  # la mejor punta ajena era la que se terminó ejecutando
            nivel = ((visto, fila[4]),)
            libro = Libro(bids=nivel) if c.lado == COMPRA else Libro(asks=nivel)
            precio = precio_cotizacion(c, limite, libro, reglas[c.par].paso_precio)
        cantidad = min(tamano(c, reparto[c.nombre], precio, usdt, saldos, reglas[c.par]), fila[4])
        cantidad = redondear(cantidad, reglas[c.par].paso_cantidad)
        if cantidad <= 0 or azar.random() >= escenario.captura:
            continue
        libre[c.nombre] = ts + 5
        p = puntas_de_hora(hora)  # las demás monedas; las dos que importan, al instante de cubrirse
        p[c.par_usdt] = _punta(fila[i_x1], escenario.deslizamiento)
        p[USDT_ARS] = _punta(fila[i_u1], escenario.deslizamiento)
        antes = valor(p)
        saldos.aplicar(_llenado(reglas[c.par], c.lado, cantidad, precio))
        cubrir(objetivos(reparto, cotizaciones), p)
        total = valor(p)
        res.ciclos.append(Ciclo(ts, c.nombre, cantidad * precio / usdt.bid, total - antes, total))
        reparto = repartir(total, p)
        if not reparto:
            res.sin_capital = True
            break
    p = puntas_de_hora(len(precios) - 1 if not res.sin_capital else hora)
    cubrir({m: 0.0 for m in objetivos({}, cotizaciones)}, p)
    res.capital_final, res.detenido = valor(p), estado.detenido
    return res


def _punta(medio: float, deslizamiento: float) -> Punta:
    return Punta(medio * (1 - deslizamiento), medio * (1 + deslizamiento))


def _llenado(r: Reglas, lado: str, cantidad: float, precio: float) -> Llenado:
    costo = cantidad * precio
    comision = {r.base: cantidad * r.comision_taker} if lado == COMPRA else {r.cotizada: costo * r.comision_taker}
    return Llenado(r.par, r.base, r.cotizada, lado, cantidad, costo, comision)

