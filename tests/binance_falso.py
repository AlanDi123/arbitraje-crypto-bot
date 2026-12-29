"""Un Binance de mentira a nivel HTTP.

El conector ccxt es el verdadero: arma, firma e interpreta los pedidos igual que
en producción. Sólo se reemplaza el viaje por la red.
"""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlparse

import ccxt.async_support as ccxt

from src.api.market import opciones

SIMBOLOS = {
    # símbolo: (base, cotizada, paso de precio, paso de cantidad, mínimo por orden)
    "USDTARS": ("USDT", "ARS", "0.1", "1", "2000"),
    "ETHARS": ("ETH", "ARS", "1", "0.00001", "2000"),
    "ETHUSDT": ("ETH", "USDT", "0.01", "0.0001", "5"),
    "BNBUSDT": ("BNB", "USDT", "0.01", "0.001", "5"),
}


class Cuenta(dict):
    def mover(self, moneda, monto):
        self[moneda] = self.get(moneda, 0.0) + monto
        assert self[moneda] > -1e-9, f"la cuenta quedó en negativo: {moneda} {self[moneda]}"


class BinanceFalso(ccxt.binance):
    def __init__(self, saldos=None, comision=0.001, con_bnb=False):
        super().__init__({**opciones("clave-de-prueba", "secreto-de-prueba"), "enableRateLimit": False})
        self.cuenta = Cuenta(saldos or {"USDT": 1000.0})
        self.tasa, self.con_bnb = comision, con_bnb
        self.libros = {
            "USDTARS": {"bids": [[1700.0, 50000]], "asks": [[1700.5, 50000]]},
            "ETHUSDT": {"bids": [[2000.0, 500]], "asks": [[2000.1, 500]]},
            "ETHARS": {"bids": [[3000000.0, 1]], "asks": [[3600000.0, 1]]},
            "BNBUSDT": {"bids": [[600.0, 100]], "asks": [[600.1, 100]]},
        }  # fmt: skip
        self.ordenes, self.mias, self.publicas = {}, [], {s: [] for s in SIMBOLOS}
        self.pedidos: list[tuple[str, str, dict]] = []
        self.fallas: list = []  # funciones (metodo, ruta, parametros) -> "antes" | "despues" | None
        self.permisos = {"enableSpotAndMarginTrading": True, "enableWithdrawals": False, "ipRestrict": True}
        self.rechazo = None  # respuesta de error para cualquier orden
        self.demora_en_mostrar = 0  # consultas que responden «no existe» aunque la orden exista
        self._id = 0

    # -- transporte -----------------------------------------------------------

    async def fetch(self, url, method="GET", headers=None, body=None):
        u = urlparse(url)
        p = {k: v[0] for k, v in parse_qs(u.query).items()}
        if body:
            p.update({k: v[0] for k, v in parse_qs(body).items()})
        ruta = u.path.split("/v3/")[-1].split("/v1/")[-1]
        self.pedidos.append((method, ruta, p))
        falla = next((r for f in list(self.fallas) if (r := f(method, ruta, p))), None)
        if falla == "antes":
            raise ccxt.RequestTimeout("corte antes de llegar")
        respuesta = self._atender(method, ruta, p)
        if falla == "despues":
            raise ccxt.RequestTimeout("corte después de llegar")
        texto = json.dumps(respuesta)
        codigo = 400 if isinstance(respuesta, dict) and "code" in respuesta else 200
        self.handle_errors(codigo, "", url, method, {}, texto, json.loads(texto), headers, body)
        return json.loads(texto)

    def _atender(self, metodo, ruta, p):
        if ruta == "time":
            return {"serverTime": int(time.time() * 1000)}
        if ruta == "exchangeInfo":
            return {"symbols": [self._simbolo(s, *d) for s, d in SIMBOLOS.items()]}
        if ruta == "ticker/bookTicker":
            pedidos = json.loads(p["symbols"]) if "symbols" in p else list(SIMBOLOS)
            return [self._bookticker(s) for s in pedidos]
        if ruta == "depth":
            libro = self._libro(p["symbol"])
            return {"lastUpdateId": 1, **{k: [[str(a), str(b)] for a, b in v] for k, v in libro.items()}}
        if ruta == "aggTrades":
            desde, hasta = int(p.get("startTime", 0)), int(p.get("endTime", 10**15))
            en_rango = [t for t in self.publicas[p["symbol"]] if desde <= t["T"] <= hasta]
            n = int(p.get("limit", 500))
            return en_rango[:n] if "startTime" in p else en_rango[-n:]  # como Binance
        if ruta == "order/test":
            return self._validar(p) or {}
        if ruta == "order":
            return {"POST": self._crear, "GET": self._ver, "DELETE": self._cancelar}[metodo](p)
        if ruta == "myTrades":
            return [t for t in self.mias if t["orderId"] == int(p["orderId"])]
        if ruta == "account":
            presas = {}
            for o in self.ordenes.values():
                if o["status"] in ("NEW", "PARTIALLY_FILLED"):
                    presas[self._gasta(o)] = presas.get(self._gasta(o), 0) + self._bloqueado(o)
            return {"balances": [{"asset": m, "free": str(v - presas.get(m, 0)), "locked": str(presas.get(m, 0))} for m, v in self.cuenta.items()]}
        if ruta == "account/commission":
            t = str(self.tasa / (0.75 if self.con_bnb else 1))
            return {"symbol": p["symbol"], "standardCommission": {"maker": t, "taker": t, "buyer": "0", "seller": "0"},
                    "taxCommission": {"maker": "0", "taker": "0", "buyer": "0", "seller": "0"},
                    "discount": {"enabledForAccount": self.con_bnb, "enabledForSymbol": True, "discountAsset": "BNB", "discount": "0.75"}}  # fmt: skip
        if ruta == "asset/tradeFee":
            return [{"symbol": p["symbol"], "makerCommission": str(self.tasa), "takerCommission": str(self.tasa)}]
        if ruta == "account/apiRestrictions":
            return self.permisos
        raise AssertionError(f"pedido no previsto: {metodo} {ruta}")

    def _simbolo(self, s, base, cot, pp, pq, minimo):
        return {
            "symbol": s, "status": "TRADING", "baseAsset": base, "quoteAsset": cot, "baseAssetPrecision": 8, "quotePrecision": 8,
            "quoteAssetPrecision": 8, "orderTypes": ["LIMIT", "LIMIT_MAKER", "MARKET"], "isSpotTradingAllowed": True,
            "isMarginTradingAllowed": False, "permissions": ["SPOT"], "permissionSets": [["SPOT"]],
            "filters": [
                {"filterType": "PRICE_FILTER", "minPrice": pp, "maxPrice": "1000000000", "tickSize": pp},
                {"filterType": "LOT_SIZE", "minQty": pq, "maxQty": "9000000", "stepSize": pq},
                {"filterType": "NOTIONAL", "minNotional": minimo, "maxNotional": "9000000000"},
            ],
        }  # fmt: skip

    # -- libro y motor de cruce ------------------------------------------------

    def _abiertas(self, s):
        return [o for o in self.ordenes.values() if o["symbol"] == s and o["status"] in ("NEW", "PARTIALLY_FILLED")]

    def _libro(self, s):
        libro = {k: [list(n) for n in v] for k, v in self.libros[s].items()}
        for o in self._abiertas(s):
            libro["bids" if o["side"] == "BUY" else "asks"].append([float(o["price"]), float(o["origQty"]) - float(o["executedQty"])])
        juntar = lambda ns: [[p, sum(q for a, q in ns if a == p)] for p in {a for a, _ in ns}]  # noqa: E731
        return {"bids": sorted(juntar(libro["bids"]), reverse=True), "asks": sorted(juntar(libro["asks"]))}

    def _bookticker(self, s):
        lib = self._libro(s)
        b, a = (lib["bids"] or [[0, 0]])[0], (lib["asks"] or [[0, 0]])[0]
        return {"symbol": s, "bidPrice": str(b[0]), "bidQty": str(b[1]), "askPrice": str(a[0]), "askQty": str(a[1])}

    def _gasta(self, o):
        base, cot = SIMBOLOS[o["symbol"]][:2]
        return cot if o["side"] == "BUY" else base

    def _bloqueado(self, o):
        q = float(o["origQty"]) - float(o["executedQty"])
        return q * float(o["price"]) if o["side"] == "BUY" else q

    def _validar(self, p):
        """Los filtros que Binance aplica antes de aceptar una orden."""
        q, precio = float(p["quantity"]), float(p["price"])
        _, _, pp, pq, minimo = SIMBOLOS[p["symbol"]]
        for valor, paso in ((precio, float(pp)), (q, float(pq))):
            if abs(valor / paso - round(valor / paso)) > 1e-6 or valor <= 0:
                return {"code": -1013, "msg": "Filter failure: LOT_SIZE"}
        if q * precio < float(minimo):
            return {"code": -1013, "msg": "Filter failure: NOTIONAL"}
        return self.rechazo

    def _crear(self, p):
        s, q, precio = p["symbol"], float(p["quantity"]), float(p["price"])
        if error := self._validar(p):
            return error
        if any(o["clientOrderId"] == p["newClientOrderId"] for o in self.ordenes.values()):
            return {"code": -2010, "msg": "Duplicate order sent."}
        self._id += 1
        o = {"symbol": s, "orderId": self._id, "clientOrderId": p["newClientOrderId"], "price": p["price"], "origQty": p["quantity"],
             "executedQty": "0", "cummulativeQuoteQty": "0", "status": "NEW", "timeInForce": p["timeInForce"], "type": p["type"],
             "side": p["side"], "transactTime": int(time.time() * 1000), "time": int(time.time() * 1000)}  # fmt: skip
        gasta = self._gasta(o)
        libre = self.cuenta.get(gasta, 0) - sum(self._bloqueado(x) for x in self.ordenes.values() if self._gasta(x) == gasta and x["status"] in ("NEW", "PARTIALLY_FILLED"))
        if self._bloqueado(o) > libre + 1e-9:
            return {"code": -2010, "msg": "Account has insufficient balance for requested action."}
        self.ordenes[self._id] = o
        lado = self.libros[s]["asks" if o["side"] == "BUY" else "bids"]
        for nivel in list(lado):
            falta = q - float(o["executedQty"])
            conviene = nivel[0] <= precio if o["side"] == "BUY" else nivel[0] >= precio
            if falta <= 1e-12 or not conviene:
                break
            toma = min(falta, nivel[1])
            nivel[1] -= toma
            if nivel[1] <= 1e-12:
                lado.remove(nivel)
            self._ejecutar(o, toma, nivel[0])
        if o["status"] != "FILLED" and o["timeInForce"] == "IOC":
            o["status"] = "EXPIRED"
        return {**o, "fills": [{"price": t["price"], "qty": t["qty"], "commission": t["commission"], "commissionAsset": t["commissionAsset"], "tradeId": t["id"]} for t in self.mias if t["orderId"] == self._id]}

    def _ejecutar(self, o, q, precio):
        base, cot = SIMBOLOS[o["symbol"]][:2]
        compra = o["side"] == "BUY"
        self.cuenta.mover(cot if compra else base, -(q * precio if compra else q))
        recibe, monto = (base, q) if compra else (cot, q * precio)
        self.cuenta.mover(recibe, monto)
        moneda, comision = recibe, monto * self.tasa
        if self.con_bnb:
            en_usdt = {"USDT": 1.0, "ARS": 1 / 1700.0, "ETH": 2000.0}[recibe] * comision
            moneda, comision = "BNB", en_usdt / 600.0
        self.cuenta.mover(moneda, -comision)
        o["executedQty"] = repr(round(float(o["executedQty"]) + q, 10))
        o["cummulativeQuoteQty"] = repr(float(o["cummulativeQuoteQty"]) + q * precio)
        o["status"] = "FILLED" if float(o["origQty"]) - float(o["executedQty"]) <= 1e-10 else "PARTIALLY_FILLED"
        self.mias.append({"symbol": o["symbol"], "id": len(self.mias) + 1, "orderId": o["orderId"], "price": repr(precio), "qty": repr(round(q, 10)),
                          "quoteQty": repr(q * precio), "commission": f"{comision:.12f}", "commissionAsset": moneda,
                          "time": int(time.time() * 1000), "isBuyer": compra, "isMaker": False})  # fmt: skip

    def _buscar(self, p):
        return next((o for o in self.ordenes.values() if o["clientOrderId"] == p.get("origClientOrderId")), None)

    def _ver(self, p):
        if self.demora_en_mostrar > 0:
            self.demora_en_mostrar -= 1
            return {"code": -2013, "msg": "Order does not exist."}
        return self._buscar(p) or {"code": -2013, "msg": "Order does not exist."}

    def _cancelar(self, p):
        o = self._buscar(p)
        if not o or o["status"] not in ("NEW", "PARTIALLY_FILLED"):
            return {"code": -2011, "msg": "Unknown order sent."}
        o["status"] = "CANCELED"
        return o

    # -- lo que hacen los demás participantes ------------------------------------

    def otro_vende(self, s, cantidad, piso):
        """Alguien vende `cantidad` contra las compras, hasta el precio `piso`."""
        queda = cantidad
        while queda > 1e-12:
            propias = sorted(self._abiertas(s), key=lambda o: -float(o["price"]))
            propias = [o for o in propias if o["side"] == "BUY"]
            ajena = (self.libros[s]["bids"] or [[0, 0]])[0]
            if propias and float(propias[0]["price"]) >= max(ajena[0], piso):
                o = propias[0]
                q = min(queda, round(float(o["origQty"]) - float(o["executedQty"]), 10))
                precio = float(o["price"])
                self._ejecutar(o, q, precio)
            elif ajena[0] >= piso and ajena[1] > 0:
                q, precio = min(queda, ajena[1]), ajena[0]
                ajena[1] -= q
                if ajena[1] <= 1e-12:
                    self.libros[s]["bids"].remove(ajena)
            else:
                return
            queda -= q
            self.publicar(s, precio, q)

    def publicar(self, s, precio, cantidad, ts=None):
        lista = self.publicas[s]
        ts = ts or time.time() + 0.01  # Binance informa milisegundos enteros: evita empatar con la orden recién puesta
        lista.append({"a": len(lista) + 1, "p": str(precio), "q": str(cantidad), "f": 1, "l": 1, "T": int(ts * 1000), "m": True, "M": True})
