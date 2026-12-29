"""Bot de arbitraje de USDT entre Binance y Ripio.

    python main.py                     simulado: precios reales, dinero ficticio
    python main.py --backtest          ganancia por capital con datos históricos
    python main.py --backtest --capital 100 --ciclos    detalle de cada ciclo
    python main.py --verificar         revisa claves, permisos, comisiones y límites
    python main.py --real              opera con dinero de verdad

Códigos de salida: 0 normal, 1 --verificar encontró problemas, 2 no puede arrancar
con esta configuración, 3 error de conexión o inesperado (run_bot.sh reinicia).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import signal
import sys
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from itertools import product

from rich.console import Console
from rich.table import Table

from src.utils.config import REDES, Config, ErrorDeConfiguracion
from src.utils.logger import obtener

consola = Console()
CAPITALES = [5, 10, 15, 25, 50, 100, 250, 500, 1000]


def leer_argumentos(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bot de arbitraje de USDT entre Binance y Ripio")
    modo = p.add_mutually_exclusive_group()
    modo.add_argument("--simulado", "--simulation", "--test", action="store_true", help="precios reales, dinero ficticio (por defecto)")
    modo.add_argument("--real", action="store_true", help="opera con dinero de verdad")
    accion = p.add_mutually_exclusive_group()
    accion.add_argument("--backtest", action="store_true", help="simula con datos históricos reales")
    accion.add_argument("--verificar", action="store_true", help="revisa claves, permisos, comisiones, límites y capital mínimo")
    accion.add_argument("--resumen", action="store_true", help="muestra lo ganado hasta ahora")
    accion.add_argument("--comparar", action="store_true", help="compara USDT/ARS entre plataformas argentinas")
    accion.add_argument("--liquidar", action="store_true", help="cancela las ventas, trae todo a Binance y termina")
    accion.add_argument("--reanudar", action="store_true", help="vuelve a habilitar el bot después de una parada definitiva")
    accion.add_argument("--reiniciar", action="store_true", help="archiva el estado y empieza de cero")
    accion.add_argument("--actualizar-datos", type=int, metavar="DIAS", help="descarga datos históricos nuevos para el backtest")
    p.add_argument("--capital", type=float, help="capital en USDT (reemplaza a INITIAL_CAPITAL_USDT)")
    p.add_argument("--ciclos", action="store_true", help="con --backtest: muestra cada ciclo")
    p.add_argument("--sin-panel", action="store_true", help="escribe líneas de registro en lugar del panel")
    p.add_argument("--config", default=".env", help="archivo de configuración (por defecto .env)")
    return p.parse_args(argv)


# -- órdenes que no necesitan conexión -------------------------------------------


def hacer_backtest(cfg: Config, capital: float | None, ver_ciclos: bool) -> None:
    from src.arbitrage.backtester import ESCENARIOS, simular
    from src.arbitrage.historical import Datos
    from src.tui.dashboard import tabla_capitales, tabla_ciclos
    from src.utils.state import CAMPOS_CICLO

    datos = Datos.leer()
    casos = list(product([capital] if capital else CAPITALES, ESCENARIOS))
    with ProcessPoolExecutor(min(len(casos), os.cpu_count() or 1)) as procesos:
        corridas = list(procesos.map(partial(simular, datos, cfg), *zip(*casos)))
    resultados: dict[float, dict] = {}
    for (c, e), r in zip(casos, corridas):
        resultados.setdefault(c, {})[e.nombre] = r
    consola.print(
        f"Margen mínimo {cfg.margen:.2%}. Comisiones: Ripio {cfg.ripio_maker:.2%}, Binance {cfg.comision:.2%}, retiro de USDT {cfg.retiro_usdt:g}, "
        f"retiro de pesos {cfg.retiro_pesos:.2%}. Límites de Ripio: {cfg.retiros_por_dia} retiros de pesos por día, {cfg.retiros_por_mes} por mes "
        + (f"y {cfg.pesos_por_ano:,.0f} pesos por año." if cfg.pesos_por_ano < float("inf") else "y sin tope anual.")
    )
    tabla_capitales(resultados, consola, cfg.pesos_por_ano)
    if capital:
        for nombre, r in resultados[capital].items():
            ganados = sum(c["ganancia_usdt"] > 0 for c in r.ciclos)
            consola.print(
                f"{nombre}: {r.capital:.2f} → {r.final:.2f} USDT en {r.dias:.0f} días "
                f"({len(r.ciclos)} ciclos, {ganados} con ganancia, {r.intentos} viajes sin venta)"
            )
            if r.detenido:
                consola.print(f"  [red]Se detuvo antes del final: {r.detenido}[/red]")
        central = resultados[capital]["Central"]
        ruta = cfg.datos / "logs" / f"backtest_{capital:g}.csv"
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with open(ruta, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, CAMPOS_CICLO)
            w.writeheader()
            w.writerows(central.ciclos)
        if ver_ciclos:
            tabla_ciclos(central, consola)
        consola.print(f"Detalle del escenario central: {ruta}")
    consola.print("[yellow]Son resultados pasados: no garantizan ganancias. Lea «Riesgos» en README.md.[/yellow]")


def mostrar_resumen(cfg: Config) -> int:
    from src.utils.state import Almacen

    almacen = Almacen(cfg.datos, cfg.modo)
    e = almacen.leer()
    if not e:
        consola.print(f"Todavía no hay operaciones en modo {cfg.modo}.")
        return 0
    consola.print(f"Modo {e.modo} desde {e.inicio}: {e.ciclos} ciclos, {e.ganadores} con ganancia, {e.intentos} viajes sin venta.")
    consola.print(f"Ganado: {e.ganancia:+.4f} USDT sobre {e.volumen:.2f} USDT vendidos.")
    mostrar_saldos(e)
    if e.ciclo:
        consola.print("Hay un ciclo a medias: encienda el bot para terminarlo.")
    if e.detenido:
        consola.print(f"[red]Detenido: {e.detenido}[/red] Use --reanudar para volver a operar.")
    for f in almacen.leer_ciclos()[-20:]:
        consola.print(
            f"  #{f['numero']}  {f['fin'][:16]}  vendió {f['vendido_usdt']} a {f['precio_venta']}, recompró a {f['precio_compra']}  "
            f"{float(f['ganancia_usdt']):+.4f} USDT  capital {f['capital_usdt']}"
        )
    return 0


def mostrar_saldos(e) -> None:
    for lugar, saldo in e.saldos.items():
        if any(v > 0.005 for v in saldo.values()):
            consola.print(f"  {lugar.title()}: " + ", ".join(f"{v:,.2f} {m}" for m, v in saldo.items() if v > 0.005))


async def comparar(cfg: Config) -> int:
    from src.api.comparador import consultar, rutas

    monto, costo = cfg.capital, 0.02
    precios = await consultar(monto)
    if not precios:
        consola.print("CriptoYa no devolvió precios recientes.")
        return 1
    t = Table(title=f"USDT/ARS con {monto:g} USDT, comisiones de compra y venta incluidas")
    for c in ("Comprar en", "Vender en", "Diferencia", f"Menos {costo:g} USDT de envíos"):
        t.add_column(c, justify="left" if c.endswith(" en") else "right")
    for r in rutas(precios, monto, costo)[:15]:
        t.add_row(r.comprar_en, r.vender_en, f"{r.bruto:+.2%}", f"{r.neto:+.2%}")
    consola.print(t)
    consola.print("Sólo informativo. Las plataformas P2P no se pueden automatizar y las diferencias enormes casi nunca se pueden ejecutar.")
    return 0


def cambiar_estado(cfg: Config, reanudar: bool) -> int:
    from src.utils.state import Almacen, EstadoIlegible

    almacen = Almacen(cfg.datos, cfg.modo)
    try:
        e = almacen.leer()
    except EstadoIlegible as error:
        if reanudar:
            raise
        consola.print(f"[yellow]{error}[/yellow]")
        if cfg.modo == "real":
            consola.print("[yellow]Mire en Binance y en Ripio que no haya quedado dinero en camino ni órdenes abiertas.[/yellow]")
        almacen.archivar()
        consola.print("Archivado en data/. El próximo arranque empieza de cero.")
        return 0
    if not e:
        consola.print(f"No hay estado guardado en modo {cfg.modo}.")
        return 0
    if reanudar:
        # la pérdida ya asumida deja de contar: el límite se mide desde ahora
        e.detenido, e.capital_inicial, e.dia = "", 0.0, ""
        almacen.guardar(e)
        consola.print("Rehabilitado. El límite de pérdida se mide desde el capital actual.")
        return 0
    if cfg.modo == "real" and (e.ciclo or e.envio or e.orden):
        consola.print("Hay un ciclo a medias. Ejecute antes: python main.py --real --liquidar")
        mostrar_saldos(e)
        return 1
    almacen.archivar()
    consola.print("Listo: el próximo arranque empieza de cero. Lo anterior quedó archivado en data/.")
    return 0


# -- órdenes que se conectan a los exchanges -----------------------------------------


def cuentas_reales(cfg: Config) -> list:
    from src.api.binance import Binance, crear_binance
    from src.api.ripio import Ripio

    return [
        Binance(crear_binance(cfg.api_key, cfg.api_secret), cfg.comision, cfg.red, cfg.cvu),
        Ripio(cfg.ripio_key, cfg.ripio_secret, REDES[cfg.red], cfg.ripio_maker, cfg.ripio_taker),
    ]


def mercados_publicos(cfg: Config) -> list:
    from src.api.binance import MercadoBinance, crear_binance
    from src.api.ripio import MercadoRipio

    return [MercadoBinance(crear_binance(), cfg.comision), MercadoRipio(cfg.ripio_maker, cfg.ripio_taker)]


async def verificar(cfg: Config) -> int:
    from src.api.plaza import Rechazo, SinConexion

    con_claves = cfg.modo == "real" or any((cfg.api_key, cfg.api_secret, cfg.ripio_key, cfg.ripio_secret))
    if con_claves:
        cfg.exigir_credenciales()
    plazas = cuentas_reales(cfg) if con_claves else mercados_publicos(cfg)
    problemas = 0

    async def revisar(texto: str, tarea, formato=lambda x: ""):
        nonlocal problemas
        try:
            r = await tarea
            consola.print(f"[green]✔[/green] {texto}{formato(r)}")
            return r
        except (Rechazo, SinConexion, RuntimeError, KeyError, ValueError) as e:
            problemas += 1
            consola.print(f"[red]✘[/red] {texto}: {type(e).__name__} {str(e)[:220]}")
            return None

    try:
        for p in plazas:
            consola.print(f"[bold]{p.nombre.title()}[/bold]")
            await revisar("Conexión y par USDT/ARS", p.iniciar())
            await revisar("Precios", p.libro(), lambda lib: f": pagan {lib.bids[0][0]:,.1f}, cobran {lib.asks[0][0]:,.1f}")
            if hasattr(p, "reglas"):
                consola.print(f"  Comisión: {p.reglas.comision_maker:.3%} con orden en espera, {p.reglas.comision_taker:.3%} inmediata")
            if con_claves:
                for moneda in ("USDT", "ARS"):
                    await revisar(f"Saldo de {moneda}", p.saldo(moneda), lambda s: f": {s:,.2f}")
        if not con_claves:
            consola.print("[yellow]•[/yellow] Sin claves en .env: alcanza para simular, no para operar en real")
            return 1 if problemas else 0
        casa, alla = plazas
        problemas += await revisar_permisos(casa)
        costo = lambda t: f": {t.fijo:g} + {t.proporcion:.2%}, mínimo {t.minimo:g}"  # noqa: E731
        await revisar(f"Retiro de USDT de Binance por {cfg.red}", casa.tarifa("USDT"), costo)
        await revisar(f"Retiro de USDT de Ripio por {REDES[cfg.red]}", alla.tarifa("USDT"), costo)
        await revisar("Retiro de pesos de Ripio", alla.tarifa("ARS"), costo)
        await revisar("Límite de retiro de pesos", alla.cupo(), lambda c: f": quedan {c.envios:g} retiros por hasta {c.pesos:,.0f} pesos")
        consola.print("Direcciones que deben estar autorizadas para retirar:")
        await revisar("  En Binance, su dirección de Ripio", alla.destino("USDT"), lambda d: f": {d}")
        await revisar("  En Ripio, su dirección de Binance", casa.destino("USDT"), lambda d: f": {d}")
        consola.print(f"  En Ripio, su CVU de Binance: {cfg.cvu}")
        return 1 if problemas else 0
    finally:
        await asyncio.gather(*(p.cerrar() for p in plazas))


async def revisar_permisos(binance) -> int:
    """Permisos de la clave de Binance. Devuelve la cantidad de problemas que impiden operar."""
    p = await binance.permisos()
    faltan = [n for n, ok in (("operar Spot", p["spot"]), ("retirar", p["retiros"])) if not ok]
    for f in faltan:
        consola.print(f"[red]✘[/red] La clave de Binance no permite {f}: actívelo en Binance → Gestión de API")
    if not p["ip"]:
        consola.print("[red]✘[/red] La clave de Binance puede retirar desde cualquier lugar: limítela a su IP antes de usarla")
    if not p["sin_formulario"]:
        consola.print("[red]✘[/red] Binance exige a su cuenta un formulario en cada retiro (travel rule): el bot no puede retirar")
    return len(faltan) + (not p["ip"]) + (not p["sin_formulario"])


def confirmar_real(cfg: Config) -> bool:
    if os.environ.get("CONFIRMAR_REAL", "").strip().upper() == "SI":
        return True
    if not sys.stdin.isatty():
        consola.print("Para usar --real sin teclado defina CONFIRMAR_REAL=SI.")
        return False
    consola.print(
        f"[bold red]Va a operar con DINERO REAL[/bold red]: hasta {cfg.capital:g} USDT de su cuenta de Binance, "
        "que el bot va a enviar a su cuenta de Ripio y traer de vuelta."
    )
    return input("Escriba OPERAR para continuar: ").strip() == "OPERAR"


async def preparar(cfg: Config, plazas: list, avisar):
    """Conecta las cuentas y arma el motor con el estado guardado."""
    from src.api.simulado import simular_cuentas
    from src.arbitrage.engine import Motor
    from src.utils.state import Almacen, Estado

    almacen = Almacen(cfg.datos, cfg.modo)
    estado = almacen.leer()
    if estado and cfg.modo == "simulado" and abs(estado.capital_inicial - cfg.capital) > max(0.01, cfg.capital * 0.01):
        consola.print(f"[yellow]Sigo la simulación guardada, que empezó con {estado.capital_inicial:.2f} USDT. Use --reiniciar para cambiar el capital.[/yellow]")
    if not estado:
        estado = Estado(cfg.modo, saldos={"binance": {"USDT": cfg.capital}})
        if cfg.modo == "simulado":
            estado.banco = {"cuentas": {"binance": {"USDT": cfg.capital}}}
    if cfg.modo == "simulado":
        plazas = simular_cuentas(cfg, plazas, estado.banco)
    await asyncio.gather(*(p.iniciar() for p in plazas))
    if cfg.modo == "real":
        if await revisar_permisos(plazas[0]):
            raise ErrorDeConfiguracion("La clave de Binance no está bien configurada")
        await exigir_fondos(plazas[0], estado)
    return Motor(cfg, *plazas, almacen, estado, avisar)


async def exigir_fondos(binance, estado) -> None:
    """La cuenta tiene que tener al menos los USDT que el bot cree que administra."""
    if estado.orden or estado.envio:
        return  # hay algo por resolver: el motor pregunta primero qué pasó
    debe, hay = estado.saldos["binance"].get("USDT", 0.0), await binance.saldo("USDT")
    if hay < debe * 0.999:
        raise ErrorDeConfiguracion(
            f"El bot administra {debe:.2f} USDT en Binance pero hay {hay:.2f} libres en Spot. "
            "Deposite la diferencia, baje INITIAL_CAPITAL_USDT o use --reiniciar."
        )


async def operar(cfg: Config, con_panel: bool, liquidar: bool) -> int:
    from src.arbitrage.engine import CapitalInsuficiente
    from src.news.analyzer import Noticias
    from src.tui.dashboard import mostrar
    from src.utils.bloqueo import UnaSolaInstancia
    from src.utils.logger import configurar
    from src.utils.telegram import Telegram

    secretos = [cfg.api_key, cfg.api_secret, cfg.ripio_key, cfg.ripio_secret, cfg.telegram_token]
    log = configurar(cfg.log_archivo, cfg.log_nivel, not con_panel, secretos)
    telegram = Telegram(cfg.telegram_token, cfg.telegram_chat)
    with UnaSolaInstancia(cfg.datos / f".{cfg.modo}.lock"):
        plazas = cuentas_reales(cfg) if cfg.modo == "real" else mercados_publicos(cfg)
        fondo: list[asyncio.Task] = []
        motor = None
        try:
            motor = await preparar(cfg, plazas, telegram.avisar)
            motor.volviendo = liquidar
            await motor.iniciar()
            _atender_senales(motor)
            log.info("Bot iniciado en modo %s con %.2f USDT", cfg.modo, motor.capital)
            telegram.avisar(f"🤖 Bot iniciado en modo {cfg.modo} con {motor.capital:.2f} USDT")
            noticias = None
            if cfg.noticias and not liquidar:
                noticias = Noticias(cfg.noticias_fuentes, cfg.noticias_pausan, cfg.noticias_intervalo, avisar=telegram.avisar)
                motor.noticias_en_pausa = noticias.pausa
                fondo.append(asyncio.create_task(noticias.correr()))
            if con_panel:
                fondo.append(asyncio.create_task(mostrar(motor, noticias)))
            await motor.correr()
            return 0
        except CapitalInsuficiente as e:
            consola.print(f"[red]{e}[/red]")
            return 2
        finally:
            for t in fondo:
                t.cancel()
            await asyncio.gather(*fondo, return_exceptions=True)
            if motor:
                await motor.cerrar()
                log.info("Bot detenido. Capital %.2f USDT, ganado %+.4f", motor.capital, motor.e.ganancia)
                telegram.avisar(f"🛑 Bot detenido. Capital {motor.capital:.2f} USDT, ganado {motor.e.ganancia:+.4f} USDT")
                if liquidar:
                    consola.print("Todo está en Binance." if motor.en_casa() else "Quedó un movimiento sin terminar: repita la orden.")
                    mostrar_saldos(motor.e)
            await telegram.cerrar()
            await asyncio.gather(*(p.cerrar() for p in plazas))


def _atender_senales(motor) -> None:
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, motor.pedir_parada)
        except NotImplementedError:  # Windows
            signal.signal(s, lambda *_: loop.call_soon_threadsafe(motor.pedir_parada))


def main(argv: list[str] | None = None) -> int:
    a = leer_argumentos(argv)
    try:
        cfg = Config.cargar(a.config)
        if a.real or a.simulado:
            cfg.modo = "real" if a.real else "simulado"
        if a.capital is not None:
            if a.capital <= 0:
                raise ErrorDeConfiguracion("--capital debe ser mayor que cero")
            cfg.capital = a.capital
        if a.backtest:
            hacer_backtest(cfg, a.capital, a.ciclos)
            return 0
        if a.actualizar_datos:
            from src.arbitrage.historical import actualizar

            actualizar(a.actualizar_datos)
            return 0
        if a.resumen:
            return mostrar_resumen(cfg)
        if a.reanudar or a.reiniciar:
            return cambiar_estado(cfg, a.reanudar)
        if a.comparar:
            return asyncio.run(comparar(cfg))
        if a.verificar:
            return asyncio.run(verificar(cfg))
        if cfg.modo == "real":
            cfg.exigir_credenciales()
            if not confirmar_real(cfg):
                consola.print("Cancelado: no se envió ninguna orden.")
                return 2
        return asyncio.run(operar(cfg, not a.sin_panel and sys.stdout.isatty(), a.liquidar))
    except ErrorDeConfiguracion as e:
        consola.print(f"[red]Configuración:[/red] {e}")
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # último recurso: queda en el registro y run_bot.sh reinicia
        obtener().exception("El bot se detuvo por un error")
        consola.print(f"[red]{type(e).__name__}:[/red] {str(e)[:300]}")
        if "restricted location" in str(e):
            consola.print("Binance no atiende desde la ubicación de esta conexión. Ejecútelo desde su país.")
        return 3


if __name__ == "__main__":
    sys.exit(main())
