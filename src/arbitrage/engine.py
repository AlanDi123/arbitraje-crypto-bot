"""Motor: en cada vuelta mira cuánto hay y dónde, y da el paso que sigue.

No hay una lista de etapas que se pueda perder. El próximo paso sale siempre de los
saldos propios (Binance, Ripio y lo que está en camino), así que después de un corte
el bot retoma exactamente donde estaba.

Reglas para no mover dinero dos veces:
- cada orden y cada retiro se anotan en el disco ANTES de enviarse;
- si no hubo respuesta, se pregunta qué pasó; nunca se repite a ciegas;
- un retiro sólo se da por perdido si el exchange no lo conoce y el saldo no bajó.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from statistics import median

from ..api.plaza import EN_CURSO, HECHO, RECHAZADO, VENTANA, Cupo, Plaza, Rechazo, SinConexion
from ..utils.config import Config
from ..utils.logger import obtener
from ..utils.state import Almacen, Estado
from .model import COMPRA, VENTA, Libro, redondear
from .pricing import Costos, ganancia, precio_medio, precio_minimo, precio_pasivo
from .risk import OPERAR, VOLVER, Decision, Riesgo

CASA, ALLA = "binance", "ripio"
RECUPERABLES = (SinConexion, Rechazo, asyncio.TimeoutError, OSError, RuntimeError)


class CapitalInsuficiente(RuntimeError):
    pass


def _fecha(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class Motor:
    def __init__(self, cfg: Config, casa: Plaza, alla: Plaza, almacen: Almacen, estado: Estado, avisar=lambda t: None):
        self.cfg, self.casa, self.alla = cfg, casa, alla
        self.plazas = {CASA: casa, ALLA: alla}
        self.almacen, self.e, self.avisar = almacen, estado, avisar
        for lugar in (CASA, ALLA, "camino"):
            estado.saldos.setdefault(lugar, {}).setdefault("USDT", 0.0)
            estado.saldos[lugar].setdefault("ARS", 0.0)
        self.riesgo = Riesgo(cfg.archivo_parar, cfg.perdida_diaria, cfg.perdida_total, 0.02)
        self.noticias_en_pausa = lambda: ""
        self.log = obtener()
        self.libros: dict[str, Libro] = {}
        self.capital = 0.0
        self.decision = Decision(OPERAR)
        self.oportunidad: float | None = None  # ganancia neta que dejaría un ciclo ahora
        self.haciendo = "Arrancando"
        self.ultimos: list[dict] = []
        self.errores = 0
        self.volviendo = False
        self._parar = asyncio.Event()

    ahora = staticmethod(time.time)

    # -- ciclo de vida --------------------------------------------------------

    async def iniciar(self) -> None:
        self.libros[CASA] = await self.casa.libro()
        self.capital = self.valor()
        if not self.e.capital_inicial:
            self.e.capital_inicial, self.e.inicio = self.capital, _fecha(self.ahora())
        minimo = await self.minimo()
        if self.capital < minimo and not self.e.ciclo and not self.volviendo:
            raise CapitalInsuficiente(f"Con {self.capital:.2f} USDT no alcanza: hoy el mínimo técnico es {minimo:.2f} USDT")
        self.guardar()

    async def minimo(self) -> float:
        """Menor capital que supera los mínimos de cada paso, con un 10 % de aire."""
        t, ask = await self.casa.tarifa("USDT"), self.libros[CASA].asks[0][0]
        pesos = max((await self.alla.tarifa("ARS")).minimo, self.casa.reglas.minimo_nocional, self.alla.reglas.minimo_nocional)
        vuelta = (await self.alla.tarifa("USDT")).minimo  # si no se vende, tiene que poder volver
        return 1.1 * max(t.minimo, t.fijo + pesos / ask, t.fijo + vuelta, t.fijo + self.casa.reglas.minimo_cantidad + 1)

    async def correr(self) -> None:
        """Repite `paso` hasta que se pida parar."""
        while not self._parar.is_set():
            inicio, espera = time.monotonic(), self.cfg.intervalo
            try:
                await self.paso()
                if self.errores >= 3:
                    self.avisar("✅ Problema superado, sigo operando")
                self.errores = 0
                if self.volviendo and self.en_casa():
                    return
            except RECUPERABLES as e:
                self.errores += 1
                espera = min(120.0, 2.0**self.errores)
                self.log.error("Vuelta fallida (%d seguidas): %s: %s", self.errores, type(e).__name__, e)
                if self.errores in (3, 30):
                    self.avisar(f"⚠️ {self.errores} errores seguidos: {str(e)[:200]}. Sigo intentando; no se repite ningún envío.")
            try:
                await asyncio.wait_for(self._parar.wait(), max(0.01, espera - (time.monotonic() - inicio)))
            except asyncio.TimeoutError:
                pass

    def pedir_parada(self) -> None:
        self._parar.set()

    async def cerrar(self) -> None:
        """Al apagarse no deja ventas puestas. Lo que está en camino sigue anotado en el disco."""
        for intento in range(3):
            try:
                if self.e.orden:
                    await self._cancelar_orden()
                break
            except RECUPERABLES as e:
                self.log.error("No pude cancelar la orden al cerrar (intento %d): %s", intento + 1, e)
                await asyncio.sleep(2)
        else:
            self.avisar(f"🚨 No pude confirmar la cancelación de una orden en {self.e.orden['plaza']}. Revísela.")
        self.guardar()
        if self.e.ciclo:
            self.avisar("⏸️ Me apago con un ciclo a medias. Enciéndame otra vez para terminarlo, o use --liquidar.")

    # -- una vuelta -----------------------------------------------------------

    async def paso(self) -> None:
        casa, alla = await asyncio.gather(self.casa.libro(), self.alla.libro())
        self.libros = {CASA: casa, ALLA: alla}
        if self.e.orden:
            await self._revisar_orden()
        self.capital = self.valor()
        self._decidir()
        try:
            await self._avanzar()
        finally:
            self.guardar()

    def _decidir(self) -> None:
        previa = self.decision
        self.decision = self.riesgo.evaluar(self.e, self.capital, self.libros[CASA].asks[0][0], self.ahora())
        if self.volviendo:
            self.decision = Decision(VOLVER, "Trayendo todo a Binance")
        elif self.decision.accion == OPERAR and (motivo := self.noticias_en_pausa()):
            self.decision = Decision("esperar", motivo)
        if self.decision != previa and self.decision.motivo:
            self.log.warning("Freno: %s", self.decision.motivo)
            if not self.volviendo:
                self.avisar(f"🛑 {self.decision.motivo}")

    async def _avanzar(self) -> None:
        e, casa, alla = self.e, self.e.saldos[CASA], self.e.saldos[ALLA]
        if e.envio:
            return await self._seguir_envio()
        # 1) pesos en Binance: se recompra enseguida, son lo único que pierde valor
        compra = redondear(casa["ARS"] / self._techo_compra(), self.casa.reglas.paso_cantidad)
        if e.ciclo and self.casa.reglas.operable(compra, self._techo_compra()):
            hay = await self.casa.saldo("ARS")
            if hay < casa["ARS"]:
                self._corregir(CASA, "ARS", casa["ARS"], hay)
                compra = redondear(hay / self._techo_compra(), self.casa.reglas.paso_cantidad)
            if e.orden:  # queda parte sin vender en Ripio: primero lo urgente
                await self._cancelar_orden()
            self.haciendo = "Recomprando USDT en Binance"
            await self._ordenar(CASA, COMPRA, compra, self._techo_compra(), pasiva=False)
            return await self._revisar_orden()
        # 2) pesos en Ripio: vuelven a Binance cuando se vendió todo o ya se esperó bastante
        if await self._toca_enviar_pesos():
            if e.orden:
                await self._cancelar_orden()
            self.haciendo = "Enviando los pesos a Binance"
            return await self._enviar(ALLA, CASA, "ARS", alla["ARS"])
        # 3) USDT en Ripio: venderlos bien, o traerlos de vuelta
        if self.alla.reglas.operable(redondear(alla["USDT"], self.alla.reglas.paso_cantidad), self.libros[CASA].bids[0][0]):
            if e.ciclo:
                return await self._vender()
        if e.orden:
            await self._cancelar_orden()
        # 4) todo en casa
        if e.ciclo:
            self._cerrar_ciclo()
        await self._buscar_oportunidad()

    def en_casa(self) -> bool:
        return not (self.e.ciclo or self.e.envio or self.e.orden)

    def _techo_compra(self) -> float:
        return redondear(self.libros[CASA].asks[0][0] * (1 + self.cfg.tolerancia), self.casa.reglas.paso_precio, arriba=True)

    # -- 4) en casa: esperar la diferencia -------------------------------------

    async def _costos(self, pasiva: bool) -> Costos:
        r = self.alla.reglas
        return Costos(
            envio=await self.casa.tarifa("USDT"),
            venta=r.comision_maker if pasiva else r.comision_taker,
            pesos=await self.alla.tarifa("ARS"),
            compra=self.casa.reglas.comision_taker,
        )

    async def evaluar(self, monto: float) -> float:
        """Ganancia neta esperada de un ciclo que empezara ahora."""
        libro, compra = self.libros[ALLA], precio_medio(self.libros[CASA].asks, monto)
        inmediata = ganancia(monto, self._venta_inmediata(monto), compra, await self._costos(False))
        # la pasiva exige que alguien esté comprando a ese precio, no sólo que lo pidan
        compras = [o.precio for o in await self.alla.operaciones(self.ahora() - 6 * 3600) if o.compra][-3:]
        if len(compras) < 3 or not libro.asks:
            return inmediata
        paso = self.alla.reglas.paso_precio
        venta = min(precio_pasivo(0.0, libro, monto, paso), median(compras) - paso)
        return max(inmediata, ganancia(monto, venta, compra, await self._costos(True)))

    def _venta_inmediata(self, cantidad: float) -> float:
        medio = precio_medio(self.libros[ALLA].bids, cantidad)
        return 0.0 if medio == float("inf") else medio

    async def _buscar_oportunidad(self) -> None:
        monto = min(self.e.saldos[CASA]["USDT"], self.cfg.tope_ciclo)
        if monto < (minimo := await self.minimo()):
            self.haciendo = f"En Binance hay {monto:.2f} USDT del bot y hoy hacen falta {minimo:.2f} para un ciclo"
            return
        self.oportunidad = await self.evaluar(monto)
        self.haciendo = f"Esperando en Binance (un ciclo ahora dejaría {self.oportunidad:+.2%}; pido {self.cfg.margen:.2%})"
        if self.decision.accion != OPERAR or self.oportunidad < self.cfg.margen:
            return
        # lo que se venda tiene que poder salir de Ripio: si el límite es bajo, el ciclo se achica
        cupo, por_envio = await self._cupo(), (await self.alla.tarifa("ARS")).maximo
        monto = min(monto, min(cupo.pesos, cupo.envios * por_envio) / (self.libros[CASA].asks[0][0] * 1.05))
        if cupo.envios < 1 or monto < minimo:
            self.haciendo = "Esperando en Binance: ya se usaron los retiros de pesos permitidos"
            return
        self.log.info("Oportunidad: %+.2f%% neto con %.2f USDT", self.oportunidad * 100, monto)
        self.e.ciclo = {"inicio": self.ahora(), "valor": self.capital, "vendido": 0.0, "pesos": 0.0, "comprado": 0.0,
                        "gastado": 0.0, "comisiones": 0.0, "llegada": 0.0, "primera_venta": 0.0}  # fmt: skip
        try:
            await self._enviar(CASA, ALLA, "USDT", monto)
        except Rechazo:
            self.e.ciclo = None  # no salió nada
            raise

    async def _cupo(self) -> Cupo:
        """Lo que permite Ripio y lo que permite la configuración, lo que sea menor."""
        ahora = self.ahora()
        self.e.cierres = [t for t in self.e.cierres if t > ahora - 30 * 86400]
        hoy = sum(t > ahora - 86400 for t in self.e.cierres)
        propios = min(self.cfg.ciclos_por_dia - hoy, self.cfg.ciclos_por_mes - len(self.e.cierres))
        if propios < 1:
            return Cupo(0, 0)
        cupo = await self.alla.cupo()
        return Cupo(min(propios, cupo.envios), cupo.pesos)

    # -- 3) en Ripio: vender ------------------------------------------------------

    async def _vender(self) -> None:
        c, reglas = self.e.ciclo, self.alla.reglas
        cantidad = redondear(self.e.saldos[ALLA]["USDT"], reglas.paso_cantidad)
        c["llegada"] = c["llegada"] or self.ahora()
        compra = precio_medio(self.libros[CASA].asks, cantidad)
        piso = {p: precio_minimo(cantidad, compra, await self._costos(p), self.cfg.margen) for p in (True, False)}
        libro = self._libro_ajeno()
        minutos = (self.ahora() - c["llegada"]) / 60
        tarifa = await self.alla.tarifa("USDT")
        se_fue = bool(libro.asks) and libro.asks[0][0] < piso[True] and minutos > self.cfg.paciencia / 4
        if self.decision.accion == VOLVER or minutos > self.cfg.paciencia or se_fue:
            if self.e.orden:
                await self._cancelar_orden()
                cantidad = redondear(self.e.saldos[ALLA]["USDT"], 0.01)
            if cantidad >= tarifa.minimo:
                self.haciendo = "La diferencia desapareció: traigo los USDT de vuelta"
                return await self._enviar(ALLA, CASA, "USDT", cantidad)
            # no llega al mínimo de retiro: se vende al mejor precio que haya
            piso = {True: 0.0, False: 0.0}
        if self._venta_inmediata(cantidad) >= piso[False] and self.libros[ALLA].bids:
            if self.e.orden:
                return await self._cancelar_orden()  # en la próxima vuelta se vende con el libro fresco
            self.haciendo = "Vendiendo en Ripio"
            limite = redondear(max(piso[False], self.libros[ALLA].bids[0][0] * (1 - self.cfg.tolerancia)), reglas.paso_precio, arriba=True)
            await self._ordenar(ALLA, VENTA, cantidad, limite, pasiva=False)
            return await self._revisar_orden()
        precio = precio_pasivo(piso[True], libro, cantidad, reglas.paso_precio)
        orden = self.e.orden
        self.haciendo = f"Vendiendo {cantidad:.2f} USDT en Ripio a {precio:.1f}"
        if orden:
            if orden["precio"] >= piso[True] and abs(orden["precio"] / precio - 1) < 0.0002 and not self._superada(orden, precio, libro):
                return
            return await self._cancelar_orden()  # se repone en la próxima vuelta, ya contado lo que se haya vendido
        await self._ordenar(ALLA, VENTA, cantidad, precio, pasiva=True)

    def _superada(self, orden: dict, precio: float, libro: Libro) -> bool:
        """Otro se puso adelante y todavía conviene mejorar."""
        return bool(libro.asks) and libro.asks[0][0] <= orden["precio"] and precio < orden["precio"]

    def _libro_ajeno(self) -> Libro:
        """El libro de Ripio sin la orden propia, para no competir contra uno mismo."""
        o, lib = self.e.orden, self.libros[ALLA]
        if not o or self.cfg.modo != "real":
            return lib
        resta = o["cantidad"] - o["contado"]["cantidad"]
        asks = tuple((p, q - resta if abs(p - o["precio"]) < 1e-9 else q) for p, q in lib.asks)
        return Libro(lib.bids, tuple(n for n in asks if n[1] > 1e-6))

    async def _toca_enviar_pesos(self) -> bool:
        pesos, c = self.e.saldos[ALLA]["ARS"], self.e.ciclo
        if not c or pesos < max((await self.alla.tarifa("ARS")).minimo, self.casa.reglas.minimo_nocional * 1.02):
            return False
        queda = redondear(self.e.saldos[ALLA]["USDT"], self.alla.reglas.paso_cantidad)
        if not self.alla.reglas.operable(queda, self.libros[CASA].bids[0][0]):
            return True
        if self.decision.accion == VOLVER:
            return True
        # mandar una parte gasta un retiro: tiene que quedar otro para el resto
        return self.ahora() - c["primera_venta"] > self.cfg.espera_parcial * 60 and (await self._cupo()).envios >= 2

    # -- órdenes ------------------------------------------------------------------

    async def _ordenar(self, plaza: str, lado: str, cantidad: float, precio: float, pasiva: bool) -> None:
        cero = {"cantidad": 0.0, "costo": 0.0, "usdt": 0.0, "ars": 0.0, "aparte": 0.0}
        self.e.orden = {"cid": str(uuid.uuid4()), "plaza": plaza, "lado": lado, "cantidad": cantidad, "precio": precio,
                        "creada": self.ahora(), "vista": False, "contado": cero}  # fmt: skip
        self.guardar()  # queda anotada antes de enviarla
        try:
            await self.plazas[plaza].ordenar(self.e.orden["cid"], lado, cantidad, precio, pasiva)
            self.e.orden["vista"] = True
        except Rechazo:
            self.e.orden = None
            self.guardar()
            raise
        self.guardar()

    async def _revisar_orden(self) -> bool:
        """Contabiliza lo ejecutado. Devuelve si la orden sigue abierta."""
        o = self.e.orden
        r = await self.plazas[o["plaza"]].orden(o["cid"])
        if r is None:
            if o["vista"]:
                raise SinConexion(f"{o['plaza']} todavía no muestra la orden {o['cid']}, que ya había aceptado")
            if self.ahora() - o["creada"] < VENTANA:
                raise SinConexion(f"No sé si la orden {o['cid']} llegó a {o['plaza']}: vuelvo a preguntar")
            self.log.warning("La orden %s nunca llegó a %s", o["cid"], o["plaza"])
            self.e.orden = None
            self.guardar()
            return False
        o["vista"] = True
        previo = o["contado"]
        nuevo = {"cantidad": r.cantidad, "costo": r.costo, "usdt": r.comision_usdt, "ars": r.comision_ars, "aparte": r.comision_aparte}
        d = {k: nuevo[k] - previo[k] for k in nuevo}
        if d["cantidad"] > 1e-9:
            self._contabilizar(o, d)
        o["contado"] = nuevo
        if not r.abierta:
            self.e.orden = None
        self.guardar()
        return r.abierta

    def _contabilizar(self, o: dict, d: dict) -> None:
        s, c, vende = self.e.saldos[o["plaza"]], self.e.ciclo, o["lado"] == VENTA
        signo = -1 if vende else 1
        s["USDT"] += signo * d["cantidad"] - d["usdt"]
        s["ARS"] += -signo * d["costo"] - d["ars"]
        # lo pagado con BNB sale de otro bolsillo del usuario, pero es un costo del ciclo
        self.e.saldos[CASA]["USDT"] -= d["aparte"]
        precio = d["costo"] / d["cantidad"]
        if c:
            c["comisiones"] += d["usdt"] + d["ars"] / precio + d["aparte"]
            c["vendido" if vende else "comprado"] += d["cantidad"]
            c["pesos" if vende else "gastado"] += d["costo"]
            if vende:
                c["primera_venta"] = c["primera_venta"] or self.ahora()
        self.log.info("%s %.2f USDT a %.2f en %s", "Vendí" if vende else "Compré", d["cantidad"], precio, o["plaza"])

    async def _cancelar_orden(self) -> None:
        o = self.e.orden
        await self.plazas[o["plaza"]].cancelar(o["cid"])
        if await self._revisar_orden():
            raise SinConexion(f"La orden {o['cid']} sigue abierta después de cancelarla")

    # -- movimientos de dinero ------------------------------------------------------

    async def _enviar(self, origen: str, destino: str, moneda: str, monto: float) -> None:
        o, d = self.plazas[origen], self.plazas[destino]
        t = await o.tarifa(moneda)
        habia = await o.saldo(moneda)
        if habia < monto:
            self._corregir(origen, moneda, monto, habia)
            monto = habia
        monto = redondear(min(monto, t.maximo), t.paso)
        if monto < t.minimo:
            raise Rechazo(f"{monto:.2f} {moneda} no llega al mínimo de retiro de {origen} ({t.minimo:g})")
        direccion = await d.destino(moneda)
        self.e.envio = {"cid": str(uuid.uuid4()), "origen": origen, "destino": destino, "moneda": moneda, "monto": monto,
                        "neto": t.neto(monto), "habia_origen": habia, "habia_destino": await d.saldo(moneda),
                        "creado": self.ahora(), "visto": False, "avisado": 0.0}  # fmt: skip
        self.guardar()  # queda anotado antes de pedirlo
        try:
            await o.retirar(self.e.envio["cid"], moneda, monto, direccion)
        except Rechazo:
            self.e.envio = None
            self.guardar()
            raise
        except SinConexion as e:
            self.log.warning("Sin respuesta al pedir el retiro: pregunto qué pasó antes de hacer nada más (%s)", e)
            return
        self._salio()
        self.log.info("Envié %.2f %s de %s a %s", monto, moneda, origen, destino)

    def _corregir(self, lugar: str, moneda: str, esperado: float, real: float) -> None:
        """Los exchanges redondean las comisiones: se acepta su número si la diferencia es mínima."""
        if real < esperado * 0.995:
            raise Rechazo(
                f"El bot administra {esperado:.2f} {moneda} en {lugar.title()} pero hay {real:.2f} disponibles. "
                "Si movió ese dinero, devuélvalo o use --reiniciar"
            )
        self.e.saldos[lugar][moneda] -= esperado - real

    def _salio(self) -> None:
        """El retiro existe: el dinero pasa a estar en camino."""
        v, s = self.e.envio, self.e.saldos
        v["visto"] = True
        s[v["origen"]][v["moneda"]] -= v["monto"]
        s["camino"][v["moneda"]] += v["neto"]
        if self.e.ciclo:
            costo = v["monto"] - v["neto"]
            self.e.ciclo["comisiones"] += costo if v["moneda"] == "USDT" else costo / self.libros[CASA].asks[0][0]
        if v["moneda"] == "ARS":
            self.e.cierres.append(self.ahora())
        self.guardar()

    async def _seguir_envio(self) -> None:
        v, s = self.e.envio, self.e.saldos
        o, d, moneda = self.plazas[v["origen"]], self.plazas[v["destino"]], v["moneda"]
        self.haciendo = f"{'USDT' if moneda == 'USDT' else 'Pesos'} en camino de {v['origen'].title()} a {v['destino'].title()}"
        # Binance limita mucho esta consulta: ya aceptado, alcanza con mirarlo cada medio minuto
        estado = EN_CURSO
        if not v["visto"] or self.ahora() - v.get("consultado", 0) >= 30:
            estado, v["consultado"] = await o.retiro(v["cid"], moneda, v["monto"], v["creado"]), self.ahora()
        if not v["visto"]:
            if estado is None:
                if self.ahora() - v["creado"] < VENTANA * 5:
                    return  # todavía puede aparecer
                if await o.saldo(moneda) < v["habia_origen"] - v["monto"] * 0.5:
                    raise SinConexion(f"{v['origen']} descontó el saldo pero no muestra el retiro: espero a que lo muestre")
                self.log.warning("El retiro nunca llegó a %s: se puede volver a pedir", v["origen"])
                self.e.envio = None
                return
            self._salio()
        minutos = (self.ahora() - v["creado"]) / 60
        if estado == RECHAZADO:
            s["camino"][moneda] -= v["neto"]
            s[v["origen"]][moneda] += v["monto"]
            self.e.envio = None
            self.avisar(f"⚠️ {v['origen'].title()} rechazó el retiro de {v['monto']:.2f} {moneda}. El dinero sigue ahí.")
            raise Rechazo(f"{v['origen']} rechazó el retiro de {v['monto']:.2f} {moneda}")
        hay = await d.saldo(moneda)
        llego = hay - v["habia_destino"]
        # Lo normal es ver la diferencia justa. Lo demás son casos en los que usted movió dinero
        # en el medio, o en los que el envío pagó una comisión que el exchange no informa.
        acreditado = 0.0
        if llego >= v["neto"] * 0.995:
            acreditado = llego if llego < v["neto"] * 1.005 else v["neto"]
        elif estado == HECHO and minutos > 15 and llego >= v["neto"] * 0.9:
            acreditado = llego
            self.e.detenido = (
                f"De {v['origen'].title()} a {v['destino'].title()} llegaron {llego:.2f} {moneda} y se esperaban {v['neto']:.2f}: "
                "hay una comisión que la cuenta no incluye. Revísela antes de usar --reanudar"
            )
        elif estado == HECHO and minutos > 60 and hay >= v["neto"]:
            acreditado = v["neto"]
        if acreditado:
            s["camino"][moneda] -= v["neto"]
            s[v["destino"]][moneda] += acreditado
            self.log.info("Llegaron %.2f %s a %s en %.0f minutos", acreditado, moneda, v["destino"], minutos)
            self.e.envio = None
        elif minutos > 60 and self.ahora() - v["avisado"] > 3600:
            v["avisado"] = self.ahora()
            self.avisar(
                f"⏳ {v['neto']:.2f} {moneda} enviados de {v['origen'].title()} a {v['destino'].title()} hace {minutos:.0f} minutos "
                "todavía no figuran acreditados. Mire el retiro en el exchange de origen."
            )

    # -- contabilidad ---------------------------------------------------------------

    def valor(self) -> float:
        """Todo lo del bot, en USDT, a precio de recompra."""
        ask = self.libros[CASA].asks[0][0]
        return sum(s["USDT"] + s["ARS"] / ask for s in self.e.saldos.values())

    def _cerrar_ciclo(self) -> None:
        c, e = self.e.ciclo, self.e
        e.ciclo = None
        self.capital = self.valor()
        gano = self.capital - c["valor"]
        e.ganancia += gano
        if not c["vendido"]:
            e.intentos += 1
            self.log.info("La diferencia desapareció antes de vender: volvió todo, costo %.4f USDT", -gano)
            return
        e.ciclos += 1
        e.ganadores += gano > 0
        e.volumen += c["vendido"]
        fila = {
            "numero": e.ciclos,
            "inicio": _fecha(c["inicio"]),
            "fin": _fecha(self.ahora()),
            "minutos": round((self.ahora() - c["inicio"]) / 60, 1),
            "vendido_usdt": round(c["vendido"], 4),
            "precio_venta": round(c["pesos"] / c["vendido"], 2),
            "precio_compra": round(c["gastado"] / c["comprado"], 2) if c["comprado"] else 0,
            "comisiones_usdt": round(c["comisiones"], 4),
            "ganancia_usdt": round(gano, 4),
            "ganancia_pct": round(gano / c["valor"] * 100, 3),
            "capital_usdt": round(self.capital, 4),
        }
        self.almacen.anotar_ciclo(fila)
        self.ultimos = [*self.ultimos, fila][-10:]
        texto = (
            f"Ciclo {e.ciclos}: vendí {c['vendido']:.2f} USDT a {fila['precio_venta']} y recompré a {fila['precio_compra']} "
            f"→ {gano:+.4f} USDT, comisiones {c['comisiones']:.4f} | capital {self.capital:.2f}"
        )
        self.log.info(texto)
        self.avisar(f"{'🟢' if gano > 0 else '🔴'} [{self.cfg.modo}] {texto}")
        for p in self.plazas.values():
            if hasattr(p, "olvidar_lo_terminado"):
                p.olvidar_lo_terminado()

    def guardar(self) -> None:
        self.almacen.guardar(self.e)
