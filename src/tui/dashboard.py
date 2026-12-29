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
from ..arbitrage.engine import ALLA, CASA, Motor


def color(x: float, formato: str = "{:+.2f}") -> Text:
    return Text(formato.format(x), style="green" if x > 0 else "red" if x < 0 else "white")


def _punta(niveles) -> str:
    return f"{niveles[0][0]:,.1f}" if niveles else "—"


def panel(motor: Motor, noticias=None, desde: float = 0.0) -> Panel:
    e, real = motor.e, motor.cfg.modo == "real"
    segundos = int(time.monotonic() - desde) if desde else 0
    cabeza = Text()
    cabeza.append(" DINERO REAL " if real else " SIMULADO ", style="bold white on red" if real else "bold black on green")
    cabeza.append(f"  encendido {segundos // 3600:02d}:{segundos % 3600 // 60:02d}:{segundos % 60:02d}   ")
    if motor.decision.motivo:
        cabeza.append(f"FRENO: {motor.decision.motivo}", style="bold yellow")
    elif motor.errores:
        cabeza.append(f"Reintentando ({motor.errores})", style="yellow")
    haciendo = Text(f"{motor.haciendo}", style="bold cyan")

    resumen = Table.grid(padding=(0, 3))
    resumen.add_row("Capital inicial", f"{e.capital_inicial:.2f} USDT", "Ciclos", f"{e.ciclos} ({e.ganadores} con ganancia)")
    resumen.add_row("Capital ahora", f"{motor.capital:.2f} USDT", "Viajes sin venta", str(e.intentos))
    resumen.add_row("Resultado", color(motor.capital - e.capital_inicial, "{:+.4f} USDT"), "Vendido", f"{e.volumen:.2f} USDT")

    lugares = Table(title="Dónde está el dinero", expand=True)
    for c in ("", "USDT", "Pesos", "Nos pagan por USDT", "Nos cobran por USDT"):
        lugares.add_column(c, justify="right" if c else "left")
    for clave, nombre in ((CASA, "Binance"), (ALLA, "Ripio"), ("camino", "En camino")):
        s, libro = e.saldos[clave], motor.libros.get(clave)
        precios = (_punta(libro.bids), _punta(libro.asks)) if libro else ("", "")
        lugares.add_row(nombre, f"{s['USDT']:,.2f}", f"{s['ARS']:,.2f}", *precios)

    ciclos = Table(title="Últimos ciclos", expand=True)
    for c in ("Fin (UTC)", "Vendido", "Venta", "Recompra", "Comisiones", "Ganancia", "Capital"):
        ciclos.add_column(c, justify="right" if c != "Fin (UTC)" else "left")
    for f in motor.ultimos[-6:]:
        ciclos.add_row(f["fin"][5:16].replace("T", " "), f"{f['vendido_usdt']:.2f}", f"{f['precio_venta']:.1f}", f"{f['precio_compra']:.1f}",
                       f"{f['comisiones_usdt']:.3f}", color(f["ganancia_usdt"], "{:+.4f}"), f"{f['capital_usdt']:.2f}")  # fmt: skip

    partes = [cabeza, haciendo, Text(), resumen, lugares]
    if motor.ultimos:
        partes.append(ciclos)
    if noticias and noticias.ultimas:
        titulares = Table(title="Noticias", expand=True, show_header=False)
        for n in noticias.ultimas[:4]:
            titulares.add_row(Text(f"{'⚠ ' if n.alarma else ''}{n.titulo[:110]}", style="yellow" if n.alarma else ""), n.fuente)
        partes.append(titulares)
    return Panel(Group(*partes), title="Arbitraje USDT/ARS: Binance ⇄ Ripio", subtitle="Ctrl+C para salir")


async def mostrar(motor: Motor, noticias=None) -> None:
    inicio = time.monotonic()
    with Live(panel(motor, noticias, inicio), refresh_per_second=2, screen=True) as live:
        while True:
            live.update(panel(motor, noticias, inicio))
            await asyncio.sleep(0.5)


def tabla_capitales(resultados: dict[float, dict[str, Resultado]], consola: Console, tope_anual: float = float("inf")) -> None:
    dias = next(iter(resultados.values()))["Central"].dias
    t = Table(title=f"Ganancia neta total en {dias:.0f} días según el capital, en USDT\n(operaciones reales de Ripio y Binance)")
    for c in ("Capital", "Ciclos", "Por ciclo", *(e.nombre for e in ESCENARIOS)):
        t.add_column(c, justify="right", no_wrap=True)
    insuficientes, agotados = [], []
    for capital, r in resultados.items():
        central = r["Central"]
        if central.sin_capital:
            insuficientes.append(f"{capital:g}")
            continue
        n = len(central.ciclos)
        if sum(c["vendido_usdt"] * c["precio_venta"] for c in central.ciclos) > 0.9 * tope_anual:
            agotados.append(f"{capital:g}")
        t.add_row(f"{capital:g}", f"{n}", color(sum(c["ganancia_usdt"] for c in central.ciclos) / n if n else 0.0, "{:+.3f}"),
                  *(color(r[e.nombre].ganancia) for e in ESCENARIOS))  # fmt: skip
    if t.row_count:
        consola.print(t)
        consola.print("Ciclos y ganancia por ciclo son del escenario Central.")
    if agotados:
        consola.print(f"Con {', '.join(agotados)} USDT se agota el tope anual de pesos de Ripio: esa ganancia es la de todo un año, no se repite.")
    if insuficientes:
        consola.print(f"Con {', '.join(insuficientes)} USDT no se llega a los mínimos de retiro.")


def tabla_ciclos(r: Resultado, consola: Console) -> None:
    t = Table(title=f"Ciclo por ciclo, empezando con {r.capital:g} USDT")
    for c in ("#", "Inicio (UTC)", "Minutos", "Vendido", "Venta", "Recompra", "Comisiones", "Ganancia", "%", "Capital"):
        t.add_column(c, justify="right" if c != "Inicio (UTC)" else "left")
    for f in r.ciclos:
        t.add_row(str(f["numero"]), f["inicio"][:16].replace("T", " "), f"{f['minutos']:.0f}", f"{f['vendido_usdt']:.2f}", f"{f['precio_venta']:.1f}",
                  f"{f['precio_compra']:.1f}", f"{f['comisiones_usdt']:.3f}", color(f["ganancia_usdt"], "{:+.4f}"), f"{f['ganancia_pct']:+.2f}",
                  f"{f['capital_usdt']:.2f}")  # fmt: skip
    consola.print(t)
