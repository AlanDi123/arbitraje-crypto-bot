"""Bot de arbitraje en pesos argentinos dentro de Binance.

    python main.py                     simulado: precios reales, dinero ficticio
    python main.py --backtest          ganancia por capital con datos históricos
    python main.py --backtest --capital 100 --ciclos    detalle de cada ciclo
    python main.py --verificar         revisa claves, permisos y comisiones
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

import ccxt
from rich.console import Console
from rich.table import Table

from src.utils.config import Config, ErrorDeConfiguracion
from src.utils.logger import obtener

consola = Console()


def leer_argumentos(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bot de arbitraje en pesos argentinos dentro de Binance")
    modo = p.add_mutually_exclusive_group()
    modo.add_argument("--simulado", "--simulation", "--test", action="store_true", help="precios reales, dinero ficticio (por defecto)")
    modo.add_argument("--real", action="store_true", help="opera con dinero de verdad")
    accion = p.add_mutually_exclusive_group()
    accion.add_argument("--backtest", action="store_true", help="simula con datos históricos reales")
    accion.add_argument("--verificar", action="store_true", help="revisa claves, permisos, comisiones y capital mínimo")
    accion.add_argument("--resumen", action="store_true", help="muestra lo ganado hasta ahora")
    accion.add_argument("--comparar", action="store_true", help="compara USDT/ARS entre plataformas argentinas")
    accion.add_argument("--liquidar", action="store_true", help="retira las órdenes y pasa todo a USDT")
    accion.add_argument("--reanudar", action="store_true", help="vuelve a habilitar el bot después de una parada por pérdida")
    accion.add_argument("--reiniciar", action="store_true", help="archiva el estado y empieza de cero")
    accion.add_argument("--actualizar-datos", type=int, metavar="DIAS", help="descarga datos históricos nuevos para el backtest")
    p.add_argument("--capital", type=float, help="capital en USDT (reemplaza a INITIAL_CAPITAL_USDT)")
    p.add_argument("--ciclos", action="store_true", help="con --backtest: muestra cada ciclo")
    p.add_argument("--sin-panel", action="store_true", help="escribe líneas de registro en lugar del panel")
    p.add_argument("--config", default=".env", help="archivo de configuración (por defecto .env)")
    return p.parse_args(argv)


# -- órdenes que no necesitan conexión -------------------------------------------


def hacer_backtest(cfg: Config, capital: float | None, ver_ciclos: bool) -> None:
    from src.arbitrage.backtester import ESCENARIOS, Datos, simular
    from src.tui.dashboard import tabla_capitales, tabla_ciclos

    datos = Datos.leer()
    capitales = [capital] if capital else [5, 7, 10, 15, 25, 50, 100, 150, 250, 500, 1000, 5000]
    ajustes = {
        "cotizaciones": cfg.cotizaciones, "pesos": cfg.pesos, "margen": cfg.margen, "comision": cfg.comision,
        "tope": cfg.tope_cotizacion, "perdida_diaria": cfg.perdida_diaria, "perdida_total": cfg.perdida_total,
    }  # fmt: skip
    casos = [(c, e) for c in capitales for e in ESCENARIOS]
    with ProcessPoolExecutor(min(len(casos), os.cpu_count() or 1)) as procesos:
        corridas = list(procesos.map(partial(simular, datos, **ajustes), *zip(*casos), chunksize=3))
    resultados = {c: {} for c in capitales}
    for (c, e), r in zip(casos, corridas):
        resultados[c][e.nombre] = r
    consola.print(f"Datos: {datos.dias[0]} a {datos.dias[-1]}. Margen mínimo {cfg.margen:.2%}, comisión {cfg.comision:.3%} por paso.")
    tabla_capitales(resultados, len(datos.dias), consola)
    if capital:
        for e in ESCENARIOS:
            r = resultados[capital][e.nombre]
            consola.print(
                f"{e.nombre}: {r.capital_inicial:.2f} → {r.capital_final:.2f} USDT en {r.dias} días "
                f"(ciclos {r.por_ciclos:+.2f}, pesos {r.inventario:+.2f}, peor caída {r.peor_caida:.1%}, aciertos {r.aciertos:.0%}, pausas de un día {r.pausas})"
            )
            if r.detenido:
                consola.print(f"  [red]Se detuvo antes del final: {r.detenido}[/red]")
        central = resultados[capital]["Central"]
        ruta = cfg.datos / "logs" / f"backtest_{capital:g}.csv"
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with open(ruta, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["numero", "fecha_utc", "operacion", "monto_usdt", "ganancia_usdt", "capital_usdt"])
            for n, c in enumerate(central.ciclos, 1):
                w.writerow([n, c.fecha, c.operacion, round(c.monto, 4), round(c.ganancia, 6), round(c.capital, 4)])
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
    consola.print(f"Modo {e.modo} desde {e.inicio}: {e.ciclos} ciclos, {e.ganadores} con ganancia.")
    consola.print(f"Ganado en ciclos: {e.ganancia_ciclos:+.4f} USDT sobre {e.volumen:.2f} USDT operados.")
    consola.print(f"Saldos: { {m: round(v, 8) for m, v in e.saldos.items() if abs(v) > 1e-9} }")
    if e.detenido:
        consola.print(f"[red]Detenido: {e.detenido}[/red] Use --reanudar para volver a operar.")
    for f in almacen.leer_ciclos()[-20:]:
        consola.print(f"  {f['fecha']}  #{f['numero']}  {f['operacion']}  {float(f['ganancia_usdt']):+.4f} USDT  capital {f['capital_usdt']}")
    return 0


async def comparar(cfg: Config) -> int:
    from src.api.comparador import consultar, rutas

    monto, costo = cfg.capital, 1.0
    precios = await consultar(monto)
    if not precios:
        consola.print("CriptoYa no devolvió precios recientes.")
        return 1
    t = Table(title=f"USDT/ARS con {monto:g} USDT, comisiones incluidas")
    for c in ("Comprar en", "Vender en", "Diferencia", f"Menos {costo:g} USDT de retiro"):
        t.add_column(c, justify="left" if "en" in c.split()[-1] else "right")
    for r in rutas(precios, monto, costo)[:15]:
        t.add_row(r.comprar_en, r.vender_en, f"{r.bruto:+.2%}", f"{r.neto:+.2%}")
    consola.print(t)
    consola.print("Sólo informativo. Los precios P2P y las diferencias enormes casi nunca se pueden ejecutar.")
    return 0


# -- órdenes que se conectan a Binance --------------------------------------------


async def verificar(cfg: Config) -> int:
    from src.api.market import Mercado, crear_binance

    con_clave = bool(cfg.api_key and cfg.api_secret)
    mercado = Mercado(crear_binance(cfg.api_key, cfg.api_secret), cfg.cotizaciones, cfg.comision)
    try:
        await mercado.iniciar()
        consola.print("[green]✔[/green] Conexión con Binance y pares habilitados")
        problemas = 0
        if con_clave:
            problemas = await revisar_clave(mercado)
            await mercado.leer_comisiones()
        else:
            consola.print("[yellow]•[/yellow] Sin claves en .env: alcanza para simular, no para operar en real")
        for par, r in mercado.reglas.items():
            consola.print(f"  {par}: comisión maker {r.comision_maker:.4%}, taker {r.comision_taker:.4%}, orden mínima {r.minimo_nocional:g} {r.cotizada}")
        puntas = await mercado.puntas()
        for par, p in puntas.items():
            consola.print(f"  {par}: compra {p.bid:,.8g} / venta {p.ask:,.8g}")
        if con_clave:
            for par in mercado.pares:
                try:
                    await mercado.probar_orden(par, puntas[par].bid)
                    consola.print(f"[green]✔[/green] Binance aceptaría una orden en {par} (validada sin ejecutarla)")
                except ccxt.ExchangeError as e:
                    consola.print(f"[red]✘[/red] Binance rechazaría una orden en {par}: {str(e)[:160]}")
                    problemas += 1
        return 1 if problemas else 0
    finally:
        await mercado.cerrar()


async def revisar_clave(mercado) -> int:
    """Permisos de la clave. Devuelve la cantidad de problemas que impiden operar."""
    d = await mercado.x.sapiGetAccountApiRestrictions()
    si = lambda k: str(d.get(k)).lower() == "true"  # noqa: E731
    problemas = 0
    if not si("enableSpotAndMarginTrading"):
        consola.print("[red]✘[/red] La clave no permite operar Spot: actívelo en Binance → Gestión de API")
        problemas += 1
    else:
        consola.print("[green]✔[/green] La clave permite operar Spot")
    if si("enableWithdrawals"):
        consola.print("[red]![/red] La clave permite RETIROS y el bot no los necesita: desactívelos, si se filtra pueden vaciar la cuenta")
    if not si("ipRestrict"):
        consola.print("[yellow]![/yellow] La clave no está limitada a su IP: conviene limitarla")
    return problemas


def confirmar_real(cfg: Config) -> bool:
    if os.environ.get("CONFIRMAR_REAL", "").strip().upper() == "SI":
        return True
    if not sys.stdin.isatty():
        consola.print("Para usar --real sin teclado defina CONFIRMAR_REAL=SI.")
        return False
    consola.print(f"[bold red]Va a operar con DINERO REAL[/bold red]: hasta {cfg.capital:g} USDT de su cuenta de Binance.")
    return input("Escriba OPERAR para continuar: ").strip() == "OPERAR"


async def preparar(cfg: Config, avisar):
    """Arma mercado, broker y motor según el modo."""
    from src.api.live import BrokerReal
    from src.api.market import Mercado, crear_binance
    from src.api.paper import BrokerSimulado
    from src.arbitrage.engine import Motor
    from src.utils.state import Almacen, Estado

    real = cfg.modo == "real"
    almacen = Almacen(cfg.datos, cfg.modo)
    estado = almacen.leer()
    mercado = Mercado(crear_binance(*((cfg.api_key, cfg.api_secret) if real else ("", ""))), cfg.cotizaciones, cfg.comision)
    try:
        await mercado.iniciar()
        nuevo = estado is None
        estado = estado or Estado(cfg.modo, saldos={"USDT": cfg.capital})
        if real:
            await mercado.leer_comisiones()
            if await revisar_clave(mercado):
                raise ErrorDeConfiguracion("La clave de Binance no tiene los permisos necesarios")
        elif not nuevo and abs(estado.capital_inicial - cfg.capital) > max(0.01, cfg.capital * 0.01):
            consola.print(f"[yellow]Sigo la simulación guardada, que empezó con {estado.capital_inicial:.2f} USDT. Use --reiniciar para cambiar el capital.[/yellow]")
        broker = BrokerReal(mercado, estado.ordenes) if real else BrokerSimulado(mercado, cfg.latencia)
        return mercado, Motor(cfg, mercado, broker, almacen, estado, avisar)
    except BaseException:
        await mercado.cerrar()
        raise


async def exigir_fondos(mercado, estado) -> None:
    """La cuenta tiene que tener al menos lo que el bot cree que administra.

    Se llama después de recuperar las órdenes: lo ejecutado con el bot apagado ya está contado.
    """
    cuenta = (await mercado.x.fetch_balance())["free"]
    for moneda, monto in estado.saldos.items():
        if moneda != "BNB" and monto > 1e-9 and float(cuenta.get(moneda) or 0) < monto * 0.999:
            raise ErrorDeConfiguracion(
                f"El bot administra {monto:.8g} {moneda} pero en la cuenta hay {float(cuenta.get(moneda) or 0):.8g} libres. "
                "Deposite la diferencia, cancele sus otras órdenes, baje INITIAL_CAPITAL_USDT o use --reiniciar."
            )


async def operar(cfg: Config, con_panel: bool, liquidar: bool) -> int:
    from src.arbitrage.engine import CapitalInsuficiente
    from src.news.analyzer import Noticias
    from src.tui.dashboard import mostrar
    from src.utils.bloqueo import UnaSolaInstancia
    from src.utils.logger import configurar
    from src.utils.telegram import Telegram

    log = configurar(cfg.log_archivo, cfg.log_nivel, not con_panel, [cfg.api_key, cfg.api_secret, cfg.telegram_token])
    telegram = Telegram(cfg.telegram_token, cfg.telegram_chat)
    with UnaSolaInstancia(cfg.datos / f".{cfg.modo}.lock"):
        mercado, motor = await preparar(cfg, telegram.avisar)
        fondo: list[asyncio.Task] = []
        try:
            if liquidar:
                await motor.recuperar()
                await motor.cerrar(liquidar=True)
                consola.print(f"Listo. Saldos del bot: { {m: round(v, 8) for m, v in motor.saldos.items() if abs(v) > 1e-9} }")
                return 0
            await motor.iniciar()
            if cfg.modo == "real":
                await exigir_fondos(mercado, motor.e)
            _atender_senales(motor)
            log.info("Bot iniciado en modo %s con %.2f USDT", cfg.modo, motor.capital)
            telegram.avisar(f"🤖 Bot iniciado en modo {cfg.modo} con {motor.capital:.2f} USDT")
            noticias = None
            if cfg.noticias:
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
            if not liquidar:
                await motor.cerrar()
                log.info("Bot detenido. Capital %.2f USDT, ganado en ciclos %+.4f", motor.capital, motor.e.ganancia_ciclos)
                telegram.avisar(f"🛑 Bot detenido. Capital {motor.capital:.2f} USDT, ciclos {motor.e.ganancia_ciclos:+.4f} USDT")
            await telegram.cerrar()
            await mercado.cerrar()


def _atender_senales(motor) -> None:
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, motor.pedir_parada)
        except NotImplementedError:  # Windows
            signal.signal(s, lambda *_: loop.call_soon_threadsafe(motor.pedir_parada))


def cambiar_estado(cfg: Config, reanudar: bool) -> int:
    from src.utils.state import Almacen

    almacen = Almacen(cfg.datos, cfg.modo)
    e = almacen.leer()
    if not e:
        consola.print(f"No hay estado guardado en modo {cfg.modo}.")
        return 0
    if reanudar:
        # la pérdida ya asumida deja de contar: el límite se mide desde ahora
        e.detenido, e.capital_inicial, e.dia = "", 0.0, ""
        almacen.guardar(e)
        consola.print("Rehabilitado. El límite de pérdida se mide desde el capital actual.")
        return 0
    abiertas = (e.ordenes or {}).get("abiertas")
    if cfg.modo == "real" and (abiertas or any(m not in ("USDT", "BNB") and v > 1e-9 for m, v in e.saldos.items())):
        consola.print("Todavía hay órdenes o monedas del bot. Ejecute antes: python main.py --real --liquidar")
        consola.print("Si sólo quedan restos por debajo del mínimo de Binance, borre el archivo " + str(almacen.ruta))
        return 1
    almacen.archivar()
    consola.print("Listo: el próximo arranque empieza de cero. Lo anterior quedó archivado en data/.")
    return 0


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
        elif isinstance(e, ccxt.NetworkError):
            consola.print("No pude hablar con Binance. Revise la conexión.")
        return 3


if __name__ == "__main__":
    sys.exit(main())
