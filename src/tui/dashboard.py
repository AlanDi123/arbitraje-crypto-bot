"""Panel en la terminal y tablas de resultados."""

from __future__ import annotations

import asyncio
import time

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..arbitrage.backtester import ESCENARIOS, Resultado
from ..arbitrage.engine import Motor
from ..arbitrage.pricing import USDT_ARS


def color(x: float, formato: str = "{:+.2f}") -> Text:
    return Text(formato.format(x), style="green" if x > 0 else "red" if x < 0 else "white")


def panel(motor: Motor, noticias=None, desde: float = 0.0) -> Panel:
    e, real = motor.e, motor.broker.real
    segundos = int(time.monotonic() - desde) if desde else 0
    cabeza = Text()
    cabeza.append(" DINERO REAL " if real else " SIMULADO ", style="bold white on red" if real else "bold black on green")
    cabeza.append(f"  encendido {segundos // 3600:02d}:{segundos % 3600 // 60:02d}:{segundos % 60:02d}   ")
    if motor.decision.motivo:
        cabeza.append(f"FRENO: {motor.decision.motivo}", style="bold yellow")
    elif motor.errores:
        cabeza.append(f"Reintentando conexión ({motor.errores})", style="yellow")
    else:
        cabeza.append("Operando", style="green")

    total = motor.capital - e.capital_inicial
    resumen = Table.grid(padding=(0, 3))
    resumen.add_row("Capital inicial", f"{e.capital_inicial:.2f} USDT", "Ciclos", f"{e.ciclos} ({e.ganadores} con ganancia)")
    resumen.add_row("Capital ahora", f"{motor.capital:.2f} USDT", "Ganado en ciclos", color(e.ganancia_ciclos, "{:+.4f} USDT"))
    resumen.add_row(
        "Resultado total", color(total, "{:+.4f} USDT"), "Cambio por tener pesos", color(total - e.ganancia_ciclos, "{:+.4f} USDT")
    )

    saldos = Table(title="Saldos del bot", expand=True)
    saldos.add_column("Moneda")
    saldos.add_column("Cantidad", justify="right")
    for moneda, monto in sorted(motor.saldos.items()):
        if abs(monto) > 1e-9:
            saldos.add_row(moneda, f"{monto:,.8g}" if moneda not in ("ARS", "USDT") else f"{monto:,.2f}")

    ordenes = Table(title="Órdenes puestas", expand=True)
    for c in ("Par", "Lado", "Cantidad", "Precio", "Distancia al valor justo"):
        ordenes.add_column(c, justify="left" if c in ("Par", "Lado") else "right")
    for c in motor.cfg.cotizaciones:
        o = motor.broker.vigente(c.nombre)
        if o and motor.puntas:
            justo = motor.puntas[c.par_usdt].medio * motor.puntas[USDT_ARS].medio
            ordenes.add_row(c.par, "compra" if o.lado == "buy" else "venta", f"{o.cantidad:.8g}", f"{o.precio:,.8g}", f"{o.precio / justo - 1:+.2%}")

    ciclos = Table(title="Últimos ciclos", expand=True)
    for c in ("Hora (UTC)", "Operación", "Monto", "Ganancia", "Capital"):
        ciclos.add_column(c, justify="left" if c in ("Hora (UTC)", "Operación") else "right")
    for f in motor.ultimos[-6:]:
        ciclos.add_row(f["fecha"][11:19], f["operacion"], f"{f['monto_usdt']:.2f}", color(f["ganancia_usdt"], "{:+.4f}"), f"{f['capital_usdt']:.2f}")
    if not motor.ultimos:
        ciclos.add_row("—", "Esperando la primera oportunidad (puede tardar días)", "", "", "")

    partes = [cabeza, Text(), resumen, saldos, ordenes, ciclos]
    if noticias and noticias.ultimas:
        titulares = Table(title="Noticias", expand=True, show_header=False)
        for n in noticias.ultimas[:4]:
            titulares.add_row(Text(f"{'⚠ ' if n.alarma else ''}{n.titulo[:110]}", style="yellow" if n.alarma else ""), n.fuente)
        partes.append(titulares)
    return Panel(Group(*partes), title="Arbitraje ARS en Binance", subtitle="Ctrl+C para salir")


async def mostrar(motor: Motor, noticias=None) -> None:
    inicio = time.monotonic()
    with Live(panel(motor, noticias, inicio), refresh_per_second=2, screen=True) as live:
        while True:
            live.update(panel(motor, noticias, inicio))
            await asyncio.sleep(0.5)


def tabla_capitales(resultados: dict[float, dict[str, Resultado]], dias: int, consola: Console) -> None:
    t = Table(title=f"Ganancia neta por mes según el capital, en USDT\n({dias} días de operaciones reales de Binance)")
    for c in ("Capital", "En uso", "Ciclos/mes", "Por ciclo*", *(e.nombre for e in ESCENARIOS)):
        t.add_column(c, justify="right", no_wrap=True)
    insuficientes = []
    for capital, r in resultados.items():
        central = r["Central"]
        if central.sin_capital and not central.ciclos:
            insuficientes.append(f"{capital:g}")
            continue
        por_ciclo = central.por_ciclos / len(central.ciclos) if central.ciclos else 0.0
        t.add_row(
            f"{capital:g}",
            f"{central.en_uso:.0f}",
            f"{central.al_mes(len(central.ciclos)):.0f}",
            color(por_ciclo, "{:+.3f}"),
            *(color(r[e.nombre].al_mes(r[e.nombre].neto)) for e in ESCENARIOS),
        )
    if t.row_count:
        consola.print(t)
        consola.print("* Promedio del escenario Central, antes de descontar la devaluación del peso.")
    if insuficientes:
        consola.print(f"Con {', '.join(insuficientes)} USDT no se llega al mínimo por orden de Binance.")


def tabla_ciclos(r: Resultado, consola: Console, maximo: int | None = None) -> None:
    t = Table(title=f"Ciclo por ciclo, empezando con {r.capital_inicial:g} USDT")
    for c in ("#", "Fecha (UTC)", "Operación", "Monto", "Ganancia", "%", "Capital"):
        t.add_column(c, justify="left" if c in ("Fecha (UTC)", "Operación") else "right")
    lista = list(enumerate(r.ciclos, 1))
    for n, c in lista if maximo is None else lista[:maximo]:
        t.add_row(str(n), c.fecha, c.operacion, f"{c.monto:.2f}", color(c.ganancia, "{:+.4f}"), f"{c.ganancia / c.monto:+.2%}", f"{c.capital:.2f}")
    consola.print(t)
    if maximo is not None and len(lista) > maximo:
        consola.print(f"… y {len(lista) - maximo} ciclos más (vea el CSV).")
