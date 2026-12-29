"""Un Binance y un Ripio de mentira, a nivel HTTP.

Los conectores son los verdaderos: arman, firman e interpretan los pedidos igual que
en producción. Sólo se reemplaza el viaje por la red. `Mundo` une las dos cuentas:
lo que sale de una llega a la otra cuando la prueba dice `entregar`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import aiohttp
import ccxt.async_support as ccxt

from src.api.binance import Binance, crear_binance
from src.api.ripio import PUBLICA, MercadoRipio, Ripio

CVU = "0000003100010000000001"
DIR_RIPIO, DIR_BINANCE = "0xRipioDeposito", "0xBinanceDeposito"
VIVAS = ("NEW", "PARTIALLY_FILLED")


class Cuenta(dict):
    def mover(self, moneda, monto):
        self[moneda] = round(self.get(moneda, 0.0) + monto, 10)
        assert self[moneda] > -1e-6, f"la cuenta quedó en negativo: {moneda} {self[moneda]}"


class Mundo:
    def __init__(self, usdt=100.0, con_bnb=False, **k):
        self.t = time.time()
        self.envios: list[dict] = []
        self.fallas: list = []  # funciones (exchange, metodo, ruta) -> "antes" | "despues" | None
        self.binance, self.ripio = BinanceFalso(self, usdt, con_bnb), RipioFalso(self)
        self.casa = Binance(self.binance, 0.001, "BSC", CVU)
        self.descuento_oculto = 0.0

    def ahora(self):
        return self.t

    def falla(self, exchange, metodo, ruta):
        return next((r for f in list(self.fallas) if (r := f(exchange, metodo, ruta))), None)

    def cortar(self, exchange, metodo, ruta, cuando):
        """Corta la conexión una sola vez, en el primer pedido que coincida."""

        def f(e, m, r):
            if e == exchange and m == metodo and ruta in r:
                self.fallas.remove(f)
                return cuando

        self.fallas.append(f)

    def salir(self, origen, moneda, neto, destino, **extra):
        destinos = {(DIR_RIPIO, "USDT"): self.ripio.cuenta, (DIR_BINANCE, "USDT"): self.binance.cuenta, (CVU, "ARS"): self.binance.cuenta}
        v = {"de": origen, "moneda": moneda, "neto": neto, "cuenta": destinos[destino, moneda], "estado": "viajando", **extra}
        self.envios.append(v)
        return v

    def entregar(self):
        for v in self.envios:
            if v["estado"] == "viajando":
                v["estado"] = "hecho"
                v["cuenta"].mover(v["moneda"], v["neto"] * (1 - self.descuento_oculto))

    def total(self, moneda):
        return self.binance.cuenta.get(moneda, 0) + self.ripio.cuenta.get(moneda, 0)


def _cruzar(niveles, compra, limite, cantidad):
    """Toma del libro. Devuelve [(cantidad, precio)] y lo descuenta de los niveles."""
    tomas = []
    for n in list(niveles):
        if cantidad <= 1e-9 or (n[0] > limite if compra else n[0] < limite):
            break
        q = min(cantidad, n[1])
        n[1], cantidad = n[1] - q, cantidad - q
        if n[1] <= 1e-9:
            niveles.remove(n)
        tomas.append((q, n[0]))
    return tomas


class BinanceFalso(ccxt.binance):
    def __init__(self, mundo, usdt, con_bnb):
        super().__init__({"apiKey": "clave", "secret": "secreto", "options": crear_binance("clave", "secreto").options})
        self.enableRateLimit = False
        self.mundo, self.con_bnb = mundo, con_bnb
        self.cuenta = Cuenta({"USDT": usdt, **({"BNB": 1.0} if con_bnb else {})})
        self.libro = {"bids": [[1700.0, 50000.0]], "asks": [[1700.5, 50000.0]]}
        self.ordenes, self.mias, self.retiros = [], [], []
        self.pedidos: list[tuple[str, str, dict]] = []
        self.permisos = {"enableSpotAndMarginTrading": True, "enableWithdrawals": True, "ipRestrict": True}
        self.rechazo_retiro = None
        self.pais = "NIL"

    async def fetch(self, url, method="GET", headers=None, body=None):
        u = urlparse(url)
        p = {k: v[0] for k, v in parse_qs(u.query).items()}
        if body:
            p.update({k: v[0] for k, v in parse_qs(body).items()})
        ruta = u.path.split("/v3/")[-1].split("/v1/")[-1]
        self.pedidos.append((method, ruta, p))
        falla = self.mundo.falla("binance", method, ruta)
        if falla == "antes":
            raise ccxt.RequestTimeout("corte antes de llegar")
        respuesta = self._atender(method, ruta, p)
        if falla == "despues":
            raise ccxt.RequestTimeout("corte después de llegar")
        if falla == "basura":
            return {}
        texto = json.dumps(respuesta)
        codigo = 400 if isinstance(respuesta, dict) and "code" in respuesta else 200
        self.handle_errors(codigo, "", url, method, {}, texto, json.loads(texto), headers, body)
        return json.loads(texto)

    def _atender(self, metodo, ruta, p):
        ms = int(time.time() * 1000)
        if ruta == "time":
            return {"serverTime": ms}
        if ruta == "exchangeInfo":
            return {"symbols": [self._simbolo("USDT", "ARS", "0.1", "1", "2000"), self._simbolo("BNB", "USDT", "0.01", "0.001", "5")]}
        if ruta == "ticker/24hr":
            return {"symbol": p["symbol"], "lastPrice": "600", "bidPrice": "600", "askPrice": "600", "closeTime": ms}
        if ruta == "depth":
            return {"lastUpdateId": 1, **{k: [[str(a), str(b)] for a, b in v] for k, v in self.libro.items()}}
        if ruta == "account":
            return {"balances": [{"asset": m, "free": str(v), "locked": "0"} for m, v in self.cuenta.items()]}
        if ruta == "account/commission":
            t = "0.00133333333" if self.con_bnb else "0.001"
            return {"symbol": "USDTARS", "standardCommission": {"maker": t, "taker": t, "buyer": "0", "seller": "0"},
                    "taxCommission": {"maker": "0", "taker": "0", "buyer": "0", "seller": "0"},
                    "discount": {"enabledForAccount": self.con_bnb, "enabledForSymbol": True, "discountAsset": "BNB", "discount": "0.75"}}  # fmt: skip
        if ruta == "account/apiRestrictions":
            return self.permisos
        if ruta == "localentity/questionnaire-requirements":
            return {"questionnaireCountryCode": self.pais}
        if ruta == "order" and metodo == "POST":
            return self._crear(p)
        if ruta == "order":
            o = next((o for o in self.ordenes if o["clientOrderId"] == p.get("origClientOrderId")), None)
            return o or {"code": -2013, "msg": "Order does not exist."}
        if ruta == "myTrades":
            return [t for t in self.mias if t["orderId"] == int(p["orderId"])]
        if ruta == "capital/config/getall":
            red = {"network": "BSC", "withdrawEnable": True, "withdrawFee": "0.01", "withdrawMin": "5", "withdrawMax": "20000000", "withdrawIntegerMultiple": "0.00000001"}
            return [{"coin": "USDT", "networkList": [{**red, "network": "TRX", "withdrawFee": "2"}, red]}]
        if ruta == "capital/deposit/address":
            assert (p["coin"], p["network"]) == ("USDT", "BSC")
            return {"address": DIR_BINANCE, "coin": "USDT", "tag": "", "url": ""}
        if ruta == "capital/withdraw/apply":
            return self._retirar(p)
        if ruta == "capital/withdraw/history":
            estados = {"viajando": 4, "hecho": 6, "cancelado": 1}
            return [{"id": "x", "coin": "USDT", "withdrawOrderId": c, "status": estados[v["estado"]]} for c, v in self.retiros if c == p["withdrawOrderId"]]
        raise AssertionError(f"pedido no previsto: {metodo} {ruta}")

    def _simbolo(self, base, cot, pp, pq, minimo):
        return {
            "symbol": base + cot, "status": "TRADING", "baseAsset": base, "quoteAsset": cot, "baseAssetPrecision": 8, "quotePrecision": 8,
            "quoteAssetPrecision": 8, "orderTypes": ["LIMIT", "LIMIT_MAKER", "MARKET"], "isSpotTradingAllowed": True,
            "isMarginTradingAllowed": False, "permissions": ["SPOT"], "permissionSets": [["SPOT"]],
            "filters": [
                {"filterType": "PRICE_FILTER", "minPrice": pp, "maxPrice": "1000000000", "tickSize": pp},
                {"filterType": "LOT_SIZE", "minQty": pq, "maxQty": "9000000", "stepSize": pq},
                {"filterType": "NOTIONAL", "minNotional": minimo, "maxNotional": "9000000000"},
            ],
        }  # fmt: skip

    def _crear(self, p):
        q, precio = float(p["quantity"]), float(p["price"])
        assert p["side"] == "BUY" and p["timeInForce"] == "IOC", "en Binance el bot sólo recompra, al instante"
        if abs(q - round(q)) > 1e-9 or abs(precio * 10 - round(precio * 10)) > 1e-6 or q * precio < 2000:
            return {"code": -1013, "msg": "Filter failure"}
        if q * precio > self.cuenta.get("ARS", 0) + 1e-6:
            return {"code": -2010, "msg": "Account has insufficient balance for requested action."}
        assert all(o["clientOrderId"] != p["newClientOrderId"] for o in self.ordenes), "orden repetida"
        n = len(self.ordenes) + 1
        hecho = 0.0
        for toma, pr in _cruzar(self.libro["asks"], True, precio, q):
            self.cuenta.mover("ARS", -toma * pr)
            self.cuenta.mover("USDT", toma)
            moneda, comision = ("BNB", toma * 0.001 / 600) if self.con_bnb else ("USDT", toma * 0.001)
            self.cuenta.mover(moneda, -comision)
            hecho += toma
            self.mias.append({"symbol": "USDTARS", "id": len(self.mias) + 1, "orderId": n, "price": repr(pr), "qty": repr(toma), "quoteQty": repr(toma * pr),
                              "commission": f"{comision:.12f}", "commissionAsset": moneda, "time": int(time.time() * 1000), "isBuyer": True, "isMaker": False})  # fmt: skip
        o = {"symbol": "USDTARS", "orderId": n, "clientOrderId": p["newClientOrderId"], "price": p["price"], "origQty": p["quantity"],
             "executedQty": repr(hecho), "cummulativeQuoteQty": "0", "status": "FILLED" if hecho >= q - 1e-9 else "EXPIRED",
             "timeInForce": "IOC", "type": "LIMIT", "side": "BUY", "time": int(time.time() * 1000)}  # fmt: skip
        self.ordenes.append(o)
        return o

    def _retirar(self, p):
        if self.rechazo_retiro:
            return self.rechazo_retiro
        monto = float(p["amount"])
        assert p["address"] == DIR_RIPIO and p["network"] == "BSC" and p["coin"] == "USDT"
        assert p["walletType"] == "0" and p["withdrawOrderId"].isalnum()
        assert all(c != p["withdrawOrderId"] for c, _ in self.retiros), "retiro repetido"
        if monto < 5 or monto > self.cuenta["USDT"] + 1e-9:
            return {"code": -4026, "msg": "User has insufficient balance"}
        self.cuenta.mover("USDT", -monto)
        self.retiros.append((p["withdrawOrderId"], self.mundo.salir("binance", "USDT", monto - 0.01, p["address"], monto=monto)))
        return {"id": f"r{len(self.retiros)}"}


class RipioPublico(MercadoRipio):
    """El conector sin claves, contra el mismo Ripio de mentira."""

    def __init__(self, falso, maker, taker):
        super().__init__(maker, taker, pausa=0.0)
        self._http = falso._http


class RipioFalso(Ripio):
    firma_con_prefijo = True

    def __init__(self, mundo):
        super().__init__("clave-ripio", "secreto-ripio", "bsc", 0.0099, 0.0099, pausa=0.0)  # las comisiones buenas se leen de la cuenta
        self.mundo = mundo
        self.cuenta = Cuenta()
        self.libro_ajeno = {"bids": [[1690.0, 1000.0]], "asks": [[1700.0, 1000.0]]}
        self.publicas, self.ordenes, self.usdt, self.pesos = [], [], [], []
        self.pedidos: list[tuple[str, str, dict]] = []
        self.quedan, self.quedan_pesos = 5, 9_000_000
        self.impuestos: list[dict] = []
        self.comision_pesos = "0.00"
        for _ in range(3):
            self.publicar(1700.0, 50, hace=600)

    async def _http(self, metodo, url, params, cuerpo, cabeceras):
        ruta = urlparse(url).path
        datos = json.loads(cuerpo) if cuerpo else dict(params or {})
        self.pedidos.append((metodo, ruta, datos))
        falla = self.mundo.falla("ripio", metodo, ruta)
        if falla == "antes":
            raise aiohttp.ServerDisconnectedError()
        if not url.startswith(PUBLICA) and not self._firma_correcta(metodo, ruta, cuerpo, cabeceras):
            return 401, json.dumps({"error_code": 40100, "message": "Not authorized", "data": None})
        r = self._atender(metodo, ruta, datos)
        if falla == "despues":
            raise aiohttp.ServerDisconnectedError()
        if falla == "basura":
            return 200, json.dumps({"data": {"otra": "cosa"}})
        if isinstance(r, tuple):
            return r[0], json.dumps({"error_code": r[1], "message": "rechazado", "data": None})
        return 200, json.dumps({"error_code": None, "message": None, "data": r})

    def _firma_correcta(self, metodo, ruta, cuerpo, h):
        firmada = ruta if self.firma_con_prefijo else "/" + ruta.split("/", 2)[2]
        m = f"{h['Timestamp']}{metodo}{firmada}{cuerpo}"
        esperada = base64.b64encode(hmac.new(b"secreto-ripio", m.encode(), hashlib.sha256).digest()).decode()
        return h["Authorization"] == "clave-ripio" and h["Signature"] == esperada and abs(int(h["Timestamp"]) / 1000 - time.time()) < 5

    def _fecha(self, t):
        return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")

    def _atender(self, metodo, ruta, p):
        if ruta.endswith("/public/pairs"):
            return [{"symbol": "USDT_ARS", "enabled": True, "price_tick": 0.1, "amount_tick": 0.01, "min_amount": 0.85, "min_value": 1500}]
        if ruta.endswith("/public/currencies"):
            return [{"code": "USDT", "min_withdraw_amount": 5, "can_withdraw": True}]
        if ruta.endswith("/public/trades"):
            return {"trades": self.publicas[-200:][::-1]}
        if ruta == "/trade/user/trading-fees":
            return [{"side": s, "pair": "USDT_ARS", "maker": 0.25, "taker": 0.5} for s in ("buy", "sell")]
        if ruta.endswith("/orders/level-2"):
            asks = [list(n) for n in self.libro_ajeno["asks"]]
            for o in self.abiertas():
                propia = next((n for n in asks if n[0] == o["precio"]), None)
                if propia:
                    propia[1] += o["pide"] - o["hecho"]
                else:
                    asks.append([o["precio"], o["pide"] - o["hecho"]])
            return {k: [{"price": a, "amount": b} for a, b in v] for k, v in (("asks", asks), ("bids", self.libro_ajeno["bids"]))}
        if ruta == "/trade/user/balances":
            presos = sum(o["pide"] - o["hecho"] for o in self.abiertas())
            return [{"currency_code": m, "available_amount": v - (presos if m == "USDT" else 0), "locked_amount": 0} for m, v in self.cuenta.items()]
        if ruta == "/trade/orders":
            return self._crear(p)
        if ruta == "/trade/orders/cancel-by-external-id":
            o = self._orden(p["external_id"])
            if not o:
                return 404, 40400
            if o["estado"] in ("canceled", "executed_completely"):
                return 400, 40020
            o["estado"] = "canceled"
            return {}
        if ruta.startswith("/trade/orders/by-external-id/"):
            o = self._orden(ruta.rsplit("/", 1)[1])
            return self._mostrar(o) if o else (404, 40400)
        if ruta == "/trade/wallets/USDT/bsc":
            return {"address": DIR_RIPIO, "network": "bsc"}
        if ruta == "/trade/withdrawals/estimate-fee/USDT":
            return {"amount": 0.02, "currency_code": "USDT", "network": "bsc"}
        if ruta == "/trade/withdrawals":
            return self._retirar_usdt(p)
        if ruta == "/trade/withdrawals/withdrawal":
            v = next((v for c, v in self.usdt if c == p["external_id"]), None)
            return {"status": {"viajando": "pending", "hecho": "confirmed", "cancelado": "canceled"}[v["estado"]]} if v else (404, 40400)
        if ruta == "/wallet/transactions/rails/":
            return [{"rail": "bank", "transaction_types": [{"transaction_type": "withdrawal", "currency": "ARS", "enabled": True, "blocked": False,
                                                            "fee": self.comision_pesos, "fixed_fee": "0.00", "taxes": self.impuestos}]}]  # fmt: skip
        if ruta == "/wallet/transactions/limits/":
            return [{"rail": "bank", "transaction_types": [{"transaction_type": "withdrawal", "currency": "ARS", "limits": {"min_amount": "500", "max_amount": "50000000"},
                                                            "remaining": {"daily_qty": self.quedan, "monthly_qty": 30, "daily_amount": self.quedan_pesos, "annual_amount": None}}]}]  # fmt: skip
        if ruta == "/wallet/transactions/bank/withdrawal/":
            return self._retirar_pesos(p)
        if ruta == "/wallet/transactions/":
            estados = {"viajando": "PEN", "hecho": "COM", "cancelado": "REJ"}
            return {"results": [{"amount_from": f"{v['monto']:.2f}", "status": estados[v["estado"]], "created_at": self._fecha(v["t"])} for v in self.pesos]}
        raise AssertionError(f"pedido no previsto: {metodo} {ruta}")

    def abiertas(self):
        return [o for o in self.ordenes if o["estado"] in ("open", "executed_partially")]

    def _orden(self, cid):
        return next((o for o in self.ordenes if o["cid"] == cid), None)

    def _mostrar(self, o):
        return {"external_id": o["cid"], "side": "sell", "status": o["estado"], "executed_amount": round(o["hecho"], 8),
                "transactions": [{"amount": q, "price": pr, "total_value": q * pr, "fee": q * pr * t, "fee_currency": "ARS"} for q, pr, t in o["tomas"]]}  # fmt: skip

    def _crear(self, p):
        q, precio, bid = float(p["amount"]), float(p["price"]), (self.libro_ajeno["bids"] or [[0]])[0][0]
        assert p["side"] == "sell" and p["pair"] == "USDT_ARS" and p["type"] == "limit"
        assert not self._orden(p["external_id"]), "orden repetida"
        assert not self.abiertas(), "dos ventas a la vez"
        if q > self.cuenta.get("USDT", 0) + 1e-9:
            return 400, 40011
        if abs(q * 100 - round(q * 100)) > 1e-6 or abs(precio * 10 - round(precio * 10)) > 1e-6 or q * precio < 1500:
            return 400, 40010
        if p.get("post_only") and precio <= bid:
            return 400, 40000
        o = {"cid": p["external_id"], "precio": precio, "pide": q, "hecho": 0.0, "tomas": [], "estado": "open"}
        self.ordenes.append(o)
        if p.get("immediate_or_cancel"):
            for toma, pr in _cruzar(self.libro_ajeno["bids"], False, precio, q):
                self._ejecutar(o, toma, pr, 0.005)
            if o["estado"] != "executed_completely":
                o["estado"] = "canceled"
        return {"id": "interno", "external_id": o["cid"]}

    def _ejecutar(self, o, q, precio, tasa):
        self.cuenta.mover("USDT", -q)
        self.cuenta.mover("ARS", q * precio * (1 - tasa))
        o["hecho"] += q
        o["tomas"].append((q, precio, tasa))
        o["estado"] = "executed_completely" if o["pide"] - o["hecho"] < 1e-6 else "executed_partially"

    def _retirar_usdt(self, p):
        monto = float(p["amount"])
        assert p["destination"] == DIR_BINANCE and p["fee_included"] is True and p["currency_code"] == "USDT"
        assert all(c != p["external_id"] for c, _ in self.usdt), "retiro repetido"
        if monto < 5 or monto > self.cuenta["USDT"] + 1e-9:
            return 400, 40031
        self.cuenta.mover("USDT", -monto)
        self.usdt.append((p["external_id"], self.mundo.salir("ripio", "USDT", monto - 0.02, DIR_BINANCE, monto=monto)))
        return {"id": "interno"}

    def _retirar_pesos(self, p):
        monto = float(p["amount"])
        assert p["currency"] == "ARS" and p["source"] == "trade" and p["amount"] == f"{monto:.2f}"
        if monto < 500 or monto > self.cuenta["ARS"] + 1e-6 or self.quedan <= 0 or monto > self.quedan_pesos:
            return 400, 40030
        self.quedan, self.quedan_pesos = self.quedan - 1, self.quedan_pesos - monto
        self.cuenta.mover("ARS", -monto)
        neto = monto * (1 - float(self.comision_pesos) / 100)
        self.pesos.append(self.mundo.salir("ripio", "ARS", neto, p["gateway_data"]["bank_account"], monto=monto, t=self.mundo.t))
        return {"id": 12345, "status": "PEN"}

    # -- lo que hacen los demás participantes ------------------------------------------

    def publicar(self, precio, cantidad, compra=True, hace=0.0):
        self.publicas.append({"id": f"op{len(self.publicas)}", "date": self._fecha(self.mundo.t - hace), "price": precio, "amount": cantidad,
                              "taker_side": "buy" if compra else "sell"})  # fmt: skip

    def otro_compra(self, cantidad, techo):
        """Alguien compra hasta `techo`: primero lo más barato, sea nuestro o ajeno."""
        while cantidad > 1e-6:
            propia = min(self.abiertas(), key=lambda o: o["precio"], default=None)
            ajena = min(self.libro_ajeno["asks"], default=None)
            if propia and propia["precio"] <= techo and (not ajena or propia["precio"] < ajena[0]):
                q = min(cantidad, round(propia["pide"] - propia["hecho"], 8))
                self._ejecutar(propia, q, propia["precio"], 0.0025)
                self.publicar(propia["precio"], q)
            elif ajena and ajena[0] <= techo:
                q = min(cantidad, ajena[1])
                self.publicar(ajena[0], q)
                ajena[1] -= q
                if ajena[1] <= 1e-9:
                    self.libro_ajeno["asks"].remove(ajena)
            else:
                return
            cantidad -= q
