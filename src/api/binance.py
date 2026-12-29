"""Binance a través de ccxt: la casa, donde el dinero descansa entre ciclos."""

from __future__ import annotations

import time
from functools import wraps

import ccxt.async_support as ccxt

from ..arbitrage.model import COMPRA, PAR, Ejecucion, Libro, Operacion, Reglas, Tarifa, redondear
from ..utils.logger import obtener
from .plaza import EN_CURSO, HECHO, RECHAZADO, Plaza, Rechazo, SinConexion, sin_sorpresas

# Sitio oficial de Binance sólo para datos de mercado: no opera ni necesita clave
DATOS_PUBLICOS = "https://data-api.binance.vision/api/v3"
ABIERTAS = ("NEW", "PENDING_NEW", "PARTIALLY_FILLED")


def crear_binance(api_key: str = "", api_secret: str = ""):
    x = ccxt.binance(
        {
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
            "timeout": 10_000,
            "aiohttp_trust_env": True,
            "options": {
                "defaultType": "spot",
                "fetchMarkets": {"types": ["spot"]},
                "fetchMargins": False,  # sin esto ccxt consulta también los pares de margen
                "fetchCurrencies": False,
                "adjustForTimeDifference": True,
            },
        }
    )
    if not api_key:
        x.urls["api"]["public"] = DATOS_PUBLICOS
    return x


def _traducir(f):
    """Los errores de ccxt, en los dos que distingue el motor."""

    @sin_sorpresas
    @wraps(f)
    async def envuelta(*a, **k):
        try:
            return await f(*a, **k)
        except ccxt.NetworkError as e:
            raise SinConexion(f"Binance: {type(e).__name__}: {str(e)[:200]}") from e
        except ccxt.BaseError as e:
            raise Rechazo(f"Binance: {type(e).__name__}: {str(e)[:200]}") from e

    return envuelta


def _id_retiro(cid: str) -> str:
    """Sólo letras y números: Binance no documenta qué otros caracteres acepta en un retiro."""
    return cid.replace("-", "")


class MercadoBinance(Plaza):
    """Datos públicos: no necesita clave."""

    nombre = "binance"

    def __init__(self, exchange, comision: float):
        self.x, self.comision = exchange, comision

    @_traducir
    async def iniciar(self) -> None:
        m = (await self.x.load_markets()).get(PAR)
        if not m or not m.get("active", True):
            raise RuntimeError(f"Binance no tiene habilitado el par {PAR}")
        limites = m.get("limits") or {}
        self.reglas = Reglas(
            paso_precio=float(m["precision"]["price"]),
            paso_cantidad=float(m["precision"]["amount"]),
            minimo_cantidad=float((limites.get("amount") or {}).get("min") or 0),
            minimo_nocional=float((limites.get("cost") or {}).get("min") or 0),
            comision_maker=self.comision,
            comision_taker=self.comision,
        )

    @_traducir
    async def libro(self) -> Libro:
        d = await self.x.fetch_order_book(PAR, 50)
        lib = Libro(*(tuple((float(n[0]), float(n[1])) for n in d[k]) for k in ("bids", "asks")))
        if not lib.bids or not lib.asks or lib.bids[0][0] > lib.asks[0][0]:
            raise SinConexion("Binance devolvió un libro de órdenes inválido")
        return lib

    @_traducir
    async def operaciones(self, desde: float) -> list[Operacion]:
        datos = await self.x.fetch_trades(PAR, None, 500)
        ops = [Operacion(str(t["id"]), t["timestamp"] / 1000, float(t["price"]), float(t["amount"]), t["side"] == COMPRA) for t in datos]
        return [o for o in ops if o.ts >= desde]

    async def cerrar(self) -> None:
        await self.x.close()


class Binance(MercadoBinance):
    """La cuenta real. Necesita permiso de Spot y de retiros, con la IP limitada."""

    def __init__(self, exchange, comision: float, red: str, cvu: str):
        super().__init__(exchange, comision)
        self.red, self.cvu = red, cvu
        self._tarifa: tuple[float, Tarifa] | None = None

    @_traducir
    async def iniciar(self) -> None:
        await super().iniciar()
        t = await self._comision()
        self.reglas = Reglas(**{**self.reglas.__dict__, "comision_maker": t, "comision_taker": t})

    async def _comision(self) -> float:
        """La comisión real de la cuenta, con impuestos y descuento por BNB."""
        d = await self.x.privateGetAccountCommission({"symbol": self.x.market(PAR)["id"]})
        desc = d.get("discount") or {}
        activo = str(desc.get("enabledForAccount")).lower() == str(desc.get("enabledForSymbol")).lower() == "true"
        factor = float(desc.get("discount") or 1) if activo else 1.0
        total = 0.0
        for clave, parte in d.items():
            if clave.endswith("Commission") and isinstance(parte, dict):
                lado = max(float(parte.get("buyer") or 0), float(parte.get("seller") or 0))
                total += (factor if clave == "standardCommission" else 1.0) * (float(parte.get("taker") or 0) + lado)
        return total

    @_traducir
    async def permisos(self) -> dict[str, bool]:
        d = await self.x.sapiGetAccountApiRestrictions()
        si = lambda k: str(d.get(k)).lower() == "true"  # noqa: E731
        # en algunos países Binance exige un formulario por cada retiro y rechaza el retiro común
        pais = (await self.x.request("localentity/questionnaire-requirements", ["sapi"], "GET")).get("questionnaireCountryCode")
        return {
            "spot": si("enableSpotAndMarginTrading"),
            "retiros": si("enableWithdrawals"),
            "ip": si("ipRestrict"),
            "sin_formulario": pais in (None, "", "NIL"),
        }

    @_traducir
    async def saldo(self, moneda: str) -> float:
        return float((await self.x.fetch_balance())["free"].get(moneda) or 0)

    # -- órdenes ----------------------------------------------------------------

    @_traducir
    async def ordenar(self, cid: str, lado: str, cantidad: float, precio: float, pasiva: bool) -> None:
        params = {"newClientOrderId": cid}
        params |= {"postOnly": True} if pasiva else {"timeInForce": "IOC"}
        r = await self.x.create_order(PAR, "limit", lado, cantidad, precio, params)
        if not r.get("id"):
            raise SinConexion("Binance contestó sin número de orden")

    @_traducir
    async def orden(self, cid: str) -> Ejecucion | None:
        try:
            r = await self.x.fetch_order(None, PAR, {"origClientOrderId": cid})
        except ccxt.OrderNotFound:
            return None
        cantidad, abierta = float(r.get("filled") or 0), r["info"]["status"] in ABIERTAS
        if not cantidad:
            return Ejecucion(abierta)
        ops = await self.x.fetch_my_trades(PAR, None, None, {"orderId": r["id"]})
        if abs(sum(float(t["amount"]) for t in ops) - cantidad) > cantidad * 1e-6:
            raise SinConexion(f"Binance todavía no muestra todas las operaciones de la orden {cid}")
        comision = {"USDT": 0.0, "ARS": 0.0}
        for t in ops:
            for c in t.get("fees") or ([t["fee"]] if t.get("fee") else []):
                if c and c.get("cost"):
                    comision[c["currency"]] = comision.get(c["currency"], 0.0) + float(c["cost"])
        aparte = 0.0
        for moneda in comision.keys() - {"USDT", "ARS"}:
            aparte += comision[moneda] * float((await self.x.fetch_ticker(f"{moneda}/USDT"))["last"])
        costo = sum(float(t["amount"]) * float(t["price"]) for t in ops)
        return Ejecucion(abierta, cantidad, costo, comision["USDT"], comision["ARS"], aparte)

    @_traducir
    async def cancelar(self, cid: str) -> None:
        try:
            await self.x.cancel_order(None, PAR, {"origClientOrderId": cid})
        except ccxt.OrderNotFound:
            pass  # ya se había ejecutado o cancelado

    # -- movimientos ------------------------------------------------------------

    async def _red(self) -> dict:
        for m in await self.x.sapiGetCapitalConfigGetall():
            if m["coin"] == "USDT":
                for r in m["networkList"]:
                    if r["network"].upper() == self.red.upper():
                        return r
        raise Rechazo(f"Binance no ofrece la red {self.red} para USDT")

    @_traducir
    async def tarifa(self, moneda: str) -> Tarifa:
        if moneda != "USDT":
            raise Rechazo("El bot no retira pesos de Binance")
        if not self._tarifa or time.monotonic() - self._tarifa[0] > 1800:
            r = await self._red()
            if str(r.get("withdrawEnable")).lower() != "true":
                raise Rechazo(f"Binance tiene suspendidos los retiros de USDT por {self.red}")
            t = Tarifa(
                fijo=float(r["withdrawFee"]),
                minimo=float(r["withdrawMin"]),
                maximo=float(r.get("withdrawMax") or "inf"),
                paso=max(float(r.get("withdrawIntegerMultiple") or 0), 0.000001),
            )
            self._tarifa = (time.monotonic(), t)
        return self._tarifa[1]

    @_traducir
    async def destino(self, moneda: str) -> str:
        if moneda == "ARS":
            return self.cvu
        d = await self.x.sapiGetCapitalDepositAddress({"coin": "USDT", "network": self.red})
        return d["address"]

    @_traducir
    async def retirar(self, cid: str, moneda: str, monto: float, destino: str) -> None:
        t = await self.tarifa(moneda)
        r = await self.x.sapiPostCapitalWithdrawApply(
            {
                "coin": moneda,
                "network": self.red,
                "address": destino,
                "amount": f"{redondear(monto, t.paso):f}",
                "withdrawOrderId": _id_retiro(cid),
                "walletType": 0,  # Spot. Si no se indica, Binance usa la billetera elegida en su página
            }
        )
        if not r.get("id"):
            raise SinConexion("Binance contestó sin número de retiro")
        obtener().info("Binance aceptó el retiro %s", r["id"])

    @_traducir
    async def retiro(self, cid: str, moneda: str, monto: float, pedido: float) -> str | None:
        filas = await self.x.sapiGetCapitalWithdrawHistory({"coin": moneda, "withdrawOrderId": _id_retiro(cid)})
        if not filas:
            return None
        # 0 correo enviado, 1 cancelado, 2 espera aprobación, 3 rechazado, 4 procesando, 5 falló, 6 completado
        estado = int(filas[0]["status"])
        return HECHO if estado == 6 else RECHAZADO if estado in (1, 3, 5) else EN_CURSO
