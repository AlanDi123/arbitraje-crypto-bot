"""Ripio: donde se vende el USDT cuando vale más que en Binance.

Documentación oficial: https://apidocs.ripio.com (Ripio Trade para operar y Ripio
Wallet para retirar los pesos por CVU). La clave se crea en app.ripio.com, perfil, API.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import aiohttp

from ..arbitrage.model import VENTA, Ejecucion, Libro, Operacion, Reglas, Tarifa, redondear
from .plaza import EN_CURSO, HECHO, RECHAZADO, Cupo, Plaza, Rechazo, SinConexion, sin_sorpresas

PUBLICA = "https://api.ripiotrade.co/v4/public"  # sin clave; puede tener hasta 30 s de demora
TRADE = "https://api.ripio.com/trade"
WALLET = "https://api.ripio.com/wallet"
PAR_RIPIO = "USDT_ARS"
NO_EXISTE = {"40400", "404"}
YA_CERRADA = {"40020", "40021"}
BANCO_RECHAZADO = {"CAN", "EXP", "ERR", "REF", "REJ"}


def firmar(secreto: str, marca: str, metodo: str, ruta: str, cuerpo: str) -> str:
    """Base64(HMAC-SHA256(marca + método + ruta sin parámetros + cuerpo))."""
    mensaje = f"{marca}{metodo}{ruta}{cuerpo}".encode()
    return base64.b64encode(hmac.new(secreto.encode(), mensaje, hashlib.sha256).digest()).decode()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _ts(fecha: str) -> float:
    return datetime.fromisoformat(fecha.replace("Z", "+00:00")).timestamp()


def _numero(x: float) -> str:
    """Como texto y sin ceros de más: con 1.0 en lugar de 1 Ripio rechaza la firma."""
    return f"{x:.8f}".rstrip("0").rstrip(".")


class ErrorRipio(Rechazo):
    def __init__(self, codigo: str, mensaje: str):
        super().__init__(f"Ripio: {mensaje} (código {codigo})")
        self.codigo = codigo


class MercadoRipio(Plaza):
    """Datos públicos: no necesita clave."""

    nombre = "ripio"

    def __init__(self, comision_maker: float, comision_taker: float, pausa: float = 1.05):
        self.maker, self.taker = comision_maker, comision_taker
        self.pausa = pausa  # Ripio acepta 1 pedido por segundo
        self._sesion: aiohttp.ClientSession | None = None
        self._turno = asyncio.Lock()
        self._ultimo = 0.0

    @sin_sorpresas
    async def iniciar(self) -> None:
        d = await self._pedir("GET", f"{PUBLICA}/pairs")
        p = next((p for p in d if p["symbol"] == PAR_RIPIO), None)
        if not p or not p.get("enabled", True):
            raise RuntimeError(f"Ripio Trade no tiene habilitado el par {PAR_RIPIO}")
        self.reglas = Reglas(
            paso_precio=float(p["price_tick"]),
            paso_cantidad=float(p["amount_tick"]),
            minimo_cantidad=float(p.get("min_amount") or 0),
            minimo_nocional=float(p.get("min_value") or 0),
            comision_maker=self.maker,
            comision_taker=self.taker,
        )

    @sin_sorpresas
    async def libro(self) -> Libro:
        return self._libro(await self._pedir("GET", f"{PUBLICA}/orders/level-2", {"pair": PAR_RIPIO, "limit": 50}))

    def _libro(self, d: dict) -> Libro:
        lado = lambda k, s: tuple(sorted(((float(n["price"]), float(n["amount"])) for n in d[k]), key=lambda n: s * n[0]))  # noqa: E731
        return Libro(lado("bids", -1), lado("asks", 1))

    @sin_sorpresas
    async def operaciones(self, desde: float) -> list[Operacion]:
        # la hora final va adelantada: si no, el cierre de Ripio deja afuera lo recién hecho
        ahora = time.time()
        d = await self._pedir(
            "GET",
            f"{PUBLICA}/trades",
            {"pair": PAR_RIPIO, "start_time": _iso(max(desde, ahora - 5 * 86400)), "end_time": _iso(ahora + 60), "page_size": 200},
        )
        # lo recién hecho aparece unos segundos sin `taker_side`: se lo toma cuando esté completo
        ops = [
            Operacion(t["id"], _ts(t["date"]), float(t["price"]), float(t["amount"]), t["taker_side"] == "buy")
            for t in d["trades"]
            if t.get("taker_side")
        ]
        return sorted((o for o in ops if o.ts >= desde), key=lambda o: o.ts)

    # -- transporte ---------------------------------------------------------------

    async def _http(self, metodo: str, url: str, params: dict | None, cuerpo: str, cabeceras: dict) -> tuple[int, str]:
        if self._sesion is None:
            self._sesion = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=True)
        async with self._sesion.request(metodo, url, params=params, data=cuerpo or None, headers=cabeceras) as r:
            return r.status, await r.text()

    def _cabeceras(self, metodo: str, url: str, cuerpo: str) -> dict:
        return {"Content-Type": "application/json", "User-Agent": "arbitraje-bot/2"}

    async def _pedir(self, metodo: str, url: str, params: dict | None = None, cuerpo: dict | None = None):
        async with self._turno:
            await asyncio.sleep(max(0.0, self._ultimo + self.pausa - time.monotonic()))
            self._ultimo = time.monotonic()
            texto = json.dumps(cuerpo, separators=(",", ":")) if cuerpo is not None else ""
            try:
                codigo, respuesta = await self._http(metodo, url, params, texto, self._cabeceras(metodo, url, texto))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                raise SinConexion(f"Ripio: {type(e).__name__}: {str(e)[:200]}") from e
        try:
            d = json.loads(respuesta)
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {"data": d}
        if codigo == 429 or codigo >= 500:  # con un 500 el pedido pudo haberse procesado
            raise SinConexion(f"Ripio respondió {codigo}: {str(d.get('message') or respuesta)[:200]}")
        if codigo >= 400 or d.get("error_code"):
            raise ErrorRipio(str(d.get("error_code") or codigo), str(d.get("message") or respuesta)[:200])
        return d.get("data")

    async def cerrar(self) -> None:
        if self._sesion:
            await self._sesion.close()
            self._sesion = None


class Ripio(MercadoRipio):
    """La cuenta real."""

    def __init__(self, clave: str, secreto: str, red: str, comision_maker: float, comision_taker: float, pausa: float = 1.05):
        super().__init__(comision_maker, comision_taker, pausa)
        self.clave, self.secreto, self.red = clave, secreto, red
        self._tarifas: dict[str, tuple[float, Tarifa]] = {}
        self._con_prefijo = True

    def _cabeceras(self, metodo: str, url: str, cuerpo: str) -> dict:
        h = super()._cabeceras(metodo, url, cuerpo)
        if not url.startswith(PUBLICA):
            marca = str(int(time.time() * 1000))
            ruta = urlsplit(url).path
            if not self._con_prefijo:
                ruta = "/" + ruta.split("/", 2)[2]
            h |= {"Authorization": self.clave, "Timestamp": marca, "Signature": firmar(self.secreto, marca, metodo, ruta, cuerpo)}
        return h

    @sin_sorpresas
    async def iniciar(self) -> None:
        await super().iniciar()
        try:
            filas = await self._pedir("GET", f"{TRADE}/user/trading-fees", {"pair": PAR_RIPIO})
        except ErrorRipio as e:
            if not e.codigo.startswith("401"):
                raise
            # la documentación no aclara si la ruta firmada incluye /trade y /wallet
            self._con_prefijo = False
            filas = await self._pedir("GET", f"{TRADE}/user/trading-fees", {"pair": PAR_RIPIO})
        tasas = {t["side"]: t for t in filas}
        venta = tasas[VENTA]  # viene en porcentaje: 0.25 es 0,25 %
        self.reglas = Reglas(
            **{**self.reglas.__dict__, "comision_maker": float(venta["maker"]) / 100, "comision_taker": float(venta["taker"]) / 100}
        )

    @sin_sorpresas
    async def libro(self) -> Libro:
        """El libro privado: sin los 30 segundos de demora del público."""
        return self._libro(await self._pedir("GET", f"{TRADE}/book/orders/level-2", {"pair": PAR_RIPIO, "limit": 50}))

    @sin_sorpresas
    async def saldo(self, moneda: str) -> float:
        for b in await self._pedir("GET", f"{TRADE}/user/balances"):
            if b["currency_code"] == moneda:
                return float(b["available_amount"])
        return 0.0

    @staticmethod
    def _aceptado(r) -> None:
        """Un «200 OK» sin número de operación no confirma nada: el motor tiene que preguntar."""
        if not isinstance(r, dict) or not r.get("id"):
            raise SinConexion("Ripio contestó sin número de operación")

    # -- órdenes ------------------------------------------------------------------

    async def ordenar(self, cid: str, lado: str, cantidad: float, precio: float, pasiva: bool) -> None:
        cuerpo = {"external_id": cid, "pair": PAR_RIPIO, "side": lado, "type": "limit", "amount": _numero(cantidad), "price": _numero(precio)}
        cuerpo |= {"post_only": True} if pasiva else {"immediate_or_cancel": True}
        self._aceptado(await self._pedir("POST", f"{TRADE}/orders", cuerpo=cuerpo))

    @sin_sorpresas
    async def orden(self, cid: str) -> Ejecucion | None:
        try:
            r = await self._pedir("GET", f"{TRADE}/orders/by-external-id/{cid}")
        except ErrorRipio as e:
            if e.codigo in NO_EXISTE:
                return None
            raise
        abierta, cantidad = r["status"] in ("open", "executed_partially"), float(r.get("executed_amount") or 0)
        if not cantidad:
            return Ejecucion(abierta)
        ops = r.get("transactions") or []
        if abs(sum(float(t["amount"]) for t in ops) - cantidad) > cantidad * 1e-6:
            raise SinConexion(f"Ripio todavía no muestra todas las operaciones de la orden {cid}")
        costo = sum(float(t.get("total_value") or float(t["amount"]) * float(t["price"])) for t in ops)
        comision = {"USDT": 0.0, "ARS": 0.0}
        for t in ops:
            moneda = t.get("fee_currency") or ("ARS" if r["side"] == VENTA else "USDT")
            comision[moneda] = comision.get(moneda, 0.0) + float(t.get("fee") or 0)
        return Ejecucion(abierta, cantidad, costo, comision["USDT"], comision["ARS"])

    async def cancelar(self, cid: str) -> None:
        try:
            await self._pedir("POST", f"{TRADE}/orders/cancel-by-external-id", cuerpo={"external_id": cid})
        except ErrorRipio as e:
            if e.codigo not in NO_EXISTE | YA_CERRADA:
                raise

    # -- movimientos ----------------------------------------------------------------

    @sin_sorpresas
    async def tarifa(self, moneda: str) -> Tarifa:
        previa = self._tarifas.get(moneda)
        if previa and time.monotonic() - previa[0] < 1800:
            return previa[1]
        if moneda == "ARS":
            t = await self._tarifa_pesos()
        else:
            costo = float((await self._pedir("GET", f"{TRADE}/withdrawals/estimate-fee/{moneda}", {"network": self.red}))["amount"])
            datos = next(c for c in await self._pedir("GET", f"{PUBLICA}/currencies") if c["code"] == moneda)
            if not datos.get("can_withdraw", True):
                raise Rechazo(f"Ripio tiene suspendidos los retiros de {moneda}")
            t = Tarifa(fijo=costo, minimo=float(datos.get("min_withdraw_amount") or 0), paso=0.01)
        self._tarifas[moneda] = (time.monotonic(), t)
        return t

    async def _tarifa_pesos(self) -> Tarifa:
        filtro = {"rail": "bank", "transaction_type": "withdrawal"}
        r = self._tipo(await self._pedir("GET", f"{WALLET}/transactions/rails/", filtro))
        if not r or not r.get("enabled", True) or not r.get("account_enabled", True) or r.get("blocked"):
            raise Rechazo("Ripio no tiene habilitado el retiro de pesos para esta cuenta")
        lim = (self._tipo(await self._pedir("GET", f"{WALLET}/transactions/limits/", filtro)) or {}).get("limits") or {}
        iva = otros = 0.0  # el IVA se calcula sobre la comisión; los demás, sobre el monto
        for i in r.get("taxes") or []:
            if str(i.get("tax_name")).upper().startswith("IVA"):
                iva += float(i.get("tax_ratio") or 0)
            elif not i.get("only_thirdpart"):  # el destino siempre es una cuenta propia
                otros += float(i.get("tax_ratio") or 0)
        return Tarifa(
            fijo=float(r.get("fixed_fee") or 0) * (1 + iva),
            proporcion=float(r.get("fee") or 0) / 100 * (1 + iva) + otros,
            minimo=max(500.0, float(lim.get("min_amount") or 0)),
            maximo=float(lim.get("max_amount") or "inf"),
            paso=0.01,
        )

    @staticmethod
    def _tipo(filas: list | None) -> dict | None:
        """La entrada de retiro bancario en pesos, dentro de una respuesta agrupada por vía."""
        for via in filas or []:
            if via.get("rail") == "bank":
                for t in via["transaction_types"]:
                    if t["transaction_type"] == "withdrawal" and t.get("currency", "ARS") == "ARS":
                        return t
        return None

    @sin_sorpresas
    async def cupo(self) -> Cupo:
        t = self._tipo(await self._pedir("GET", f"{WALLET}/transactions/limits/", {"rail": "bank", "transaction_type": "withdrawal"}))
        quedan = (t or {}).get("remaining") or {}
        # un período sin límite viene en null
        menor = lambda fin: min((float(v) for k, v in quedan.items() if k.endswith(fin) and v is not None), default=float("inf"))  # noqa: E731
        return Cupo(menor("_qty"), menor("_amount"))

    @sin_sorpresas
    async def destino(self, moneda: str) -> str:
        if moneda != "USDT":
            raise Rechazo("El bot no envía pesos a Ripio")
        return (await self._pedir("GET", f"{TRADE}/wallets/{moneda}/{self.red}"))["address"]

    async def retirar(self, cid: str, moneda: str, monto: float, destino: str) -> None:
        if moneda == "ARS":
            cuerpo = {"amount": f"{redondear(monto, 0.01):.2f}", "currency": "ARS", "gateway_data": {"bank_account": destino}, "source": "trade"}
            r = await self._pedir("POST", f"{WALLET}/transactions/bank/withdrawal/", cuerpo=cuerpo)
        else:
            cuerpo = {"fee_included": True, "external_id": cid, "network": self.red, "amount": _numero(monto), "destination": destino, "currency_code": moneda}
            r = await self._pedir("POST", f"{TRADE}/withdrawals", cuerpo=cuerpo)
        self._aceptado(r)

    @sin_sorpresas
    async def retiro(self, cid: str, moneda: str, monto: float, pedido: float) -> str | None:
        if moneda == "ARS":
            return await self._retiro_pesos(monto, pedido)
        try:
            r = await self._pedir("GET", f"{TRADE}/withdrawals/withdrawal", {"external_id": cid})
        except ErrorRipio as e:
            if e.codigo in NO_EXISTE:
                return None
            raise
        return {"confirmed": HECHO, "canceled": RECHAZADO}.get(r["status"], EN_CURSO) if r else None

    async def _retiro_pesos(self, monto: float, pedido: float) -> str | None:
        """Ripio no acepta un identificador propio en este retiro: se reconoce por monto y hora."""
        d = await self._pedir("GET", f"{WALLET}/transactions/", {"rail": "bank", "transaction_type": "withdrawal", "currency": "ARS"})
        for t in d["results"]:
            montos = [float(t[k]) for k in ("amount_from", "amount_to") if t.get(k)]
            if _ts(t["created_at"]) >= pedido - 60 and any(abs(m - redondear(monto, 0.01)) < 0.02 for m in montos):
                return HECHO if t["status"] == "COM" else RECHAZADO if t["status"] in BANCO_RECHAZADO else EN_CURSO
        return None
