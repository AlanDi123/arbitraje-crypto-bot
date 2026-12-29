"""El modo real contra dos exchanges de mentira, con cortes, rechazos y reinicios."""

import random

import pytest
import pytest_asyncio
from falsos import Mundo

from src.api.plaza import VENTANA, Rechazo, SinConexion
from src.arbitrage.engine import CapitalInsuficiente, Motor
from src.utils.state import Almacen, Estado

pytestmark = pytest.mark.asyncio


class Prueba:
    """Un motor real conectado al mundo falso, con el reloj en la mano."""

    def __init__(self, cfg, capital=100.0, **k):
        self.cfg, self.m, self.avisos = cfg, Mundo(**k), []
        cfg.capital = capital
        self.almacen = Almacen(cfg.datos, "real")
        self.motor = self.armar(Estado("real", saldos={"binance": {"USDT": capital}}))

    def armar(self, estado):
        motor = Motor(self.cfg, self.m.casa, self.m.ripio, self.almacen, estado, self.avisos.append)
        motor.ahora = self.m.ahora
        return motor

    async def iniciar(self):
        await self.m.casa.iniciar()
        await self.m.ripio.iniciar()
        await self.motor.iniciar()
        return self

    def reiniciar(self):
        """Como si se hubiera cortado la luz: sólo queda lo que está en el disco."""
        self.motor = self.armar(self.almacen.leer())

    async def paso(self, segundos=10, tolerar=False):
        self.m.t += segundos
        try:
            await self.motor.paso()
        except (SinConexion, Rechazo):
            if not tolerar:
                raise

    async def hasta(self, condicion, pasos=60, cada=None, **k):
        for _ in range(pasos):
            if condicion():
                return
            await self.paso(**k)
            if cada:
                cada()
        raise AssertionError(f"no llegó: {self.motor.haciendo} {self.motor.e}")

    def cuadra(self):
        """Lo que el bot cree que tiene es exactamente lo que hay en las cuentas."""
        s, v = self.motor.e.saldos, self.motor.e.envio
        llego = bool(v and v["visto"] and self.m.envios[-1]["estado"] == "hecho")  # acreditado, pero el bot no volvió a mirar
        for lugar, cuenta in (("binance", self.m.binance.cuenta), ("ripio", self.m.ripio.cuenta)):
            for moneda in ("USDT", "ARS"):
                extra = v["neto"] if llego and (v["destino"], v["moneda"]) == (lugar, moneda) else 0.0
                assert s[lugar][moneda] + extra == pytest.approx(cuenta.get(moneda, 0.0), abs=0.011), (lugar, moneda, s, dict(cuenta))

    def premio(self, precio=1720.0):
        """Ripio pasa a valer más que Binance."""
        self.m.ripio.libro_ajeno["asks"] = [[precio, 1000.0]]
        self.m.ripio.libro_ajeno["bids"] = [[precio - 15, 1000.0]]
        for _ in range(3):
            self.m.ripio.publicar(precio, 50)

    def calma(self):
        """Ripio vuelve a valer lo mismo que Binance."""
        self.m.ripio.libro_ajeno = {"bids": [[1690.0, 1000.0]], "asks": [[1700.0, 1000.0]]}
        for _ in range(3):
            self.m.ripio.publicar(1700.0, 50)

    async def a_vender(self):
        """Avanza hasta tener la venta puesta en Ripio."""
        self.premio()
        await self.hasta(lambda: self.motor.e.envio, tolerar=True)
        self.m.entregar()
        await self.hasta(lambda: self.m.ripio.abiertas(), tolerar=True)


@pytest_asyncio.fixture
async def p(cfg, sin_esperas):
    x = await Prueba(cfg).iniciar()
    yield x
    await x.m.casa.cerrar()


async def test_ciclo_completo(p):
    await p.paso()
    assert p.motor.en_casa() and not p.m.envios, "sin diferencia no se mueve nada"
    assert p.motor.oportunidad < 0

    await p.a_vender()
    orden = p.m.ripio.abiertas()[0]
    assert orden["precio"] == 1719.9 and orden["pide"] == pytest.approx(99.99)
    p.cuadra()
    p.m.ripio.otro_compra(500, 1725)
    await p.hasta(lambda: p.m.ripio.pesos)
    p.calma()
    p.m.entregar()
    await p.hasta(p.motor.en_casa)
    p.cuadra()

    e = p.motor.e
    assert e.ciclos == e.ganadores == 1
    total = p.m.binance.cuenta["USDT"] + p.m.binance.cuenta["ARS"] / 1700.5
    esperado = 99.99 * 1719.9 * 0.9975 / 1700.5
    assert total == pytest.approx(esperado - 0.1, abs=0.002), "paga envío, venta en espera y recompra"
    assert e.ganancia == pytest.approx(total - 100, abs=1e-4)
    fila = p.almacen.leer_ciclos()[0]
    assert float(fila["ganancia_usdt"]) == pytest.approx(total - 100, abs=1e-3)
    assert float(fila["comisiones_usdt"]) == pytest.approx(0.01 + 99.99 * 0.0025 + 0.1, abs=0.002)
    assert sum(p.m.ripio.cuenta.values()) < 0.01, "en Ripio no queda nada"
    assert "🟢" in p.avisos[-1]


async def test_vende_al_instante_si_ya_pagan_lo_suficiente(p):
    p.premio()
    p.m.ripio.libro_ajeno["bids"] = [[1719.0, 1000.0]]
    await p.hasta(lambda: p.motor.e.envio)
    p.m.entregar()
    await p.hasta(lambda: p.m.ripio.pesos)
    assert p.m.ripio.ordenes[0]["tomas"][0][1] == 1719.0
    p.calma()
    p.m.entregar()
    await p.hasta(p.motor.en_casa)
    assert p.motor.e.ganancia > 0
    p.cuadra()


async def test_si_la_diferencia_desaparece_los_usdt_vuelven(p):
    await p.a_vender()
    p.calma()
    await p.paso()
    await p.paso()
    orden = p.m.ripio.abiertas()[0]
    assert orden["precio"] >= 1709, "nunca vende por debajo del precio que cubre los costos"
    await p.hasta(lambda: p.m.ripio.usdt, segundos=1200)
    assert not p.m.ripio.abiertas()
    p.m.entregar()
    await p.hasta(p.motor.en_casa)
    p.cuadra()
    assert p.motor.e.intentos == 1 and p.motor.e.ciclos == 0
    assert p.m.binance.cuenta["USDT"] == pytest.approx(100 - 0.01 - 0.02)


async def test_sigue_a_la_competencia_sin_competir_contra_si_mismo(p):
    await p.a_vender()
    pedidos = len(p.m.ripio.ordenes)
    for _ in range(3):
        await p.paso()
    assert len(p.m.ripio.ordenes) == pedidos, "si nadie se adelanta la orden no se toca"
    p.m.ripio.libro_ajeno["asks"].insert(0, [1718.0, 50.0])
    await p.paso()
    await p.paso()
    assert p.m.ripio.abiertas()[0]["precio"] == 1717.9
    p.m.ripio.libro_ajeno["asks"].insert(0, [1712.0, 0.5])
    for _ in range(3):
        await p.paso()
    assert p.m.ripio.abiertas()[0]["precio"] == 1717.9, "una orden diminuta no obliga a bajar"


async def test_si_binance_sube_la_venta_se_encarece(p):
    await p.a_vender()
    p.m.binance.libro = {"bids": [[1719.0, 50000.0]], "asks": [[1719.5, 50000.0]]}
    await p.paso()
    await p.paso()
    precio = p.m.ripio.abiertas()[0]["precio"]
    assert 99.99 * precio * 0.9975 * 0.999 / 1719.5 >= 100 * 1.002 - 1e-6


async def test_venta_en_partes_manda_primero_lo_vendido(p):
    await p.a_vender()
    p.m.ripio.otro_compra(40, 1719.9)
    await p.paso()
    assert not p.m.ripio.pesos, "espera un rato por el resto"
    await p.hasta(lambda: p.m.ripio.pesos, segundos=600)
    p.m.entregar()
    await p.hasta(lambda: p.m.binance.cuenta["USDT"] > 39 and p.m.ripio.abiertas())
    p.cuadra()
    p.m.ripio.otro_compra(500, 1719.9)
    await p.hasta(lambda: len(p.m.ripio.pesos) == 2)
    p.calma()
    p.m.entregar()
    await p.hasta(p.motor.en_casa)
    p.cuadra()
    assert p.motor.e.ciclos == 1 and p.motor.e.ganancia > 0.2


@pytest.mark.parametrize("cuando", ["antes", "despues", "basura"])
@pytest.mark.parametrize(
    "exchange, metodo, ruta",
    [
        ("binance", "POST", "withdraw/apply"),
        ("binance", "GET", "withdraw/history"),
        ("ripio", "POST", "/trade/orders"),
        ("ripio", "GET", "by-external-id"),
        ("ripio", "POST", "/bank/withdrawal"),
        ("ripio", "GET", "/wallet/transactions/"),
        ("binance", "POST", "order"),
        ("binance", "GET", "myTrades"),
        ("binance", "GET", "depth"),
        ("binance", "GET", "account"),
        ("ripio", "GET", "level-2"),
        ("ripio", "GET", "/public/trades"),
        ("ripio", "GET", "/user/balances"),
    ],
)
async def test_un_corte_en_cualquier_pedido_no_repite_ni_pierde_nada(p, exchange, metodo, ruta, cuando):
    """Los exchanges falsos fallan la prueba si reciben dos veces la misma orden."""
    p.m.cortar(exchange, metodo, ruta, cuando)
    p.premio()

    def mundo():
        p.m.entregar()
        p.m.ripio.otro_compra(500, 1721)
        p.premio()

    await p.hasta(lambda: p.motor.e.ciclos == 1, cada=mundo, tolerar=True)
    assert not p.m.fallas, "el corte ocurrió"
    p.cuadra()
    assert p.motor.e.ganancia > 0.5
    assert len(p.m.ripio.pesos) == 1 and len([v for v in p.m.envios if v["de"] == "binance"]) <= 2


@pytest.mark.parametrize("cuando", ["antes", "despues", "basura"])
@pytest.mark.parametrize("ruta", ["cancel-by-external-id", "/trade/withdrawals"])
async def test_un_corte_al_volver_sin_vender(p, ruta, cuando):
    await p.a_vender()
    p.m.cortar("ripio", "POST", ruta, cuando)
    p.cfg.archivo_parar.touch()
    await p.hasta(p.motor.en_casa, cada=p.m.entregar, tolerar=True)
    assert not p.m.fallas and len(p.m.ripio.usdt) == 1
    p.cuadra()
    assert p.m.binance.cuenta["USDT"] == pytest.approx(99.97)


async def test_apagones_en_cada_paso(p):
    """Se corta la luz después de cada paso y el ciclo termina igual."""
    p.premio()

    def mundo():
        p.reiniciar()
        p.m.entregar()
        p.m.ripio.otro_compra(30, 1721)
        p.premio()

    await p.hasta(lambda: p.motor.e.ciclos == 1, cada=mundo, tolerar=True, segundos=100, pasos=120)
    p.cuadra()
    assert p.motor.e.ganancia > 0.5


async def test_apagon_entre_anotar_y_enviar(p, monkeypatch):
    """Se apaga con el retiro anotado pero sin pedir: se da cuenta de que nunca salió."""
    p.premio()
    p.m.cortar("binance", "POST", "withdraw/apply", "antes")
    await p.paso()
    assert p.motor.e.envio and not p.m.envios
    p.reiniciar()
    await p.paso()
    assert p.motor.e.envio, "todavía no está seguro"
    await p.paso(segundos=VENTANA * 5)
    assert not p.motor.e.envio
    p.cuadra()


async def test_si_el_saldo_bajo_pero_el_retiro_no_figura_no_lo_repite(p, monkeypatch):
    p.premio()
    p.m.cortar("binance", "POST", "withdraw/apply", "despues")
    retiros, p.m.binance.retiros = p.m.binance.retiros, []
    await p.paso()
    guardados, p.m.binance.retiros = p.m.binance.retiros, []
    with pytest.raises(SinConexion, match="descontó el saldo"):
        await p.paso(segundos=600)
    assert len(p.m.envios) == 1
    p.m.binance.retiros = guardados
    p.m.entregar()
    await p.hasta(lambda: p.m.ripio.abiertas())
    p.cuadra()


async def test_retiro_rechazado_al_pedirlo(p):
    p.premio()
    p.m.binance.rechazo_retiro = {"code": -4019, "msg": "Withdrawals are suspended"}
    with pytest.raises(Rechazo):
        await p.paso()
    assert p.motor.en_casa() and p.m.binance.cuenta["USDT"] == 100
    p.cuadra()


async def test_retiro_cancelado_despues_de_aceptado(p):
    p.premio()
    await p.hasta(lambda: p.motor.e.envio)
    p.m.envios[0]["estado"] = "cancelado"
    p.m.binance.cuenta.mover("USDT", p.m.envios[0]["monto"])
    p.calma()
    with pytest.raises(Rechazo, match="rechazó"):
        await p.paso()
    assert "rechazó" in p.avisos[-1]
    await p.paso()
    assert p.motor.en_casa()
    p.cuadra()


async def test_comision_oculta_frena_el_bot(p):
    """Si llega menos plata que la calculada, termina el ciclo y no abre otro."""
    await p.a_vender()
    p.m.ripio.otro_compra(500, 1725)
    await p.hasta(lambda: p.m.ripio.pesos)
    p.calma()
    p.m.descuento_oculto = 0.01
    p.m.entregar()
    await p.hasta(p.motor.en_casa, segundos=300)
    p.cuadra()
    assert "comisión que la cuenta no incluye" in p.motor.e.detenido
    p.premio()
    await p.paso()
    assert p.motor.en_casa(), "no vuelve a empezar"


async def test_comision_informada_se_cuenta_antes_de_empezar(p):
    p.m.ripio.comision_pesos = "1.00"
    p.m.ripio._tarifas.clear()
    p.premio()
    await p.paso()
    assert p.motor.en_casa() and p.motor.oportunidad < 0, "con 1 % de retiro ya no conviene"


async def test_impuestos_del_retiro(p):
    p.m.ripio.comision_pesos = "1.00"
    p.m.ripio.impuestos = [{"tax_name": "IVA", "tax_ratio": "0.21"}, {"tax_name": "IDCB", "tax_ratio": "0.006"},
                           {"tax_name": "X", "tax_ratio": "0.5", "only_thirdpart": True}]  # fmt: skip
    p.m.ripio._tarifas.clear()
    t = await p.m.ripio.tarifa("ARS")
    assert t.proporcion == pytest.approx(0.01 * 1.21 + 0.006)


async def test_el_usuario_mueve_dinero_en_el_medio(p):
    """Un depósito propio que llega a la vez no se confunde con dinero del bot."""
    await p.a_vender()
    p.m.ripio.otro_compra(500, 1725)
    await p.hasta(lambda: p.m.ripio.pesos)
    p.calma()
    p.m.entregar()
    p.m.binance.cuenta.mover("ARS", 900_000)
    await p.hasta(p.motor.en_casa)
    assert p.motor.e.ganancia < 2
    assert p.m.binance.cuenta["ARS"] >= 900_000, "los pesos del usuario siguen ahí"


async def test_sin_cupo_de_retiros_no_empieza(p):
    p.m.ripio.quedan = 0
    p.premio()
    await p.paso()
    assert p.motor.en_casa() and "permitidos" in p.motor.haciendo
    p.m.ripio.quedan = 1
    await p.paso()
    assert p.motor.e.envio


async def test_si_el_limite_de_pesos_es_bajo_achica_el_ciclo(p):
    p.m.ripio.quedan_pesos = 50 * 1700
    p.premio()
    await p.paso()
    assert 40 < p.motor.e.envio["monto"] < 50
    p.m.entregar()
    await p.hasta(lambda: p.motor.e.ciclos == 1, cada=lambda: (p.m.entregar(), p.m.ripio.otro_compra(500, 1721)))
    p.cuadra()
    p.premio()
    await p.paso()
    assert p.motor.en_casa() and "permitidos" in p.motor.haciendo


async def test_operacion_recien_hecha_todavia_incompleta(p):
    """Visto en Ripio el 29/12/2026: por unos segundos publica operaciones sin `taker_side`."""
    p.premio()
    p.m.ripio.publicar(1720, 5)
    ultima = p.m.ripio.publicas[-1]
    del ultima["taker_side"]
    ops = await p.m.ripio.operaciones(0)
    assert len(ops) == len(p.m.ripio.publicas) - 1
    ultima["taker_side"] = "buy"
    assert len(await p.m.ripio.operaciones(0)) == len(ops) + 1


async def test_no_abusa_de_la_consulta_de_retiros(p):
    p.premio()
    await p.hasta(lambda: p.motor.e.envio)
    for _ in range(24):  # dos minutos
        await p.paso(segundos=5)
    assert sum(r == "capital/withdraw/history" for _, r, _ in p.m.binance.pedidos) <= 5


async def test_paga_con_bnb(cfg, sin_esperas):
    p = await Prueba(cfg, con_bnb=True).iniciar()
    assert p.m.casa.reglas.comision_taker == pytest.approx(0.001)
    await p.a_vender()
    p.m.ripio.otro_compra(500, 1725)
    p.calma()
    await p.hasta(p.motor.en_casa, cada=p.m.entregar)
    gastado = (1 - p.m.binance.cuenta["BNB"]) * 600
    assert gastado == pytest.approx(0.1, abs=0.005)
    total = p.m.binance.cuenta["USDT"] + p.m.binance.cuenta["ARS"] / 1700.5
    assert p.motor.e.ganancia == pytest.approx(total - gastado - 100, abs=1e-4), "el BNB también es un costo"
    await p.m.casa.cerrar()


async def test_firma_sin_prefijo(cfg, sin_esperas):
    p = Prueba(cfg)
    p.m.ripio.firma_con_prefijo = False
    await p.iniciar()
    assert p.m.ripio.reglas.comision_maker == pytest.approx(0.0025), "la comisión sale de la cuenta"
    await p.m.casa.cerrar()


async def test_capital_insuficiente(cfg, sin_esperas):
    p = Prueba(cfg, capital=5.0, usdt=5.0)
    with pytest.raises(CapitalInsuficiente, match="mínimo técnico"):
        await p.iniciar()
    await p.m.casa.cerrar()


async def test_capital_chico_da_la_vuelta(cfg, sin_esperas):
    p = await Prueba(cfg, capital=7.0, usdt=7.0).iniciar()
    p.premio()
    await p.hasta(lambda: p.motor.e.ciclos == 1, cada=lambda: (p.m.entregar(), p.m.ripio.otro_compra(500, 1721)))
    p.cuadra()
    await p.m.casa.cerrar()


async def test_cerrar_cancela_la_venta_y_liquidar_trae_todo(p):
    await p.a_vender()
    await p.motor.cerrar()
    assert not p.m.ripio.abiertas() and "ciclo a medias" in p.avisos[-1]
    p.reiniciar()
    p.motor.volviendo = True
    await p.motor.iniciar()
    await p.hasta(p.motor.en_casa, cada=p.m.entregar)
    assert p.m.binance.cuenta["USDT"] == pytest.approx(99.97)
    p.cuadra()


@pytest.mark.parametrize("semilla", range(12))
async def test_azar(cfg, sin_esperas, semilla):
    """Cortes, apagones, ventas parciales y precios al azar: la contabilidad siempre cuadra."""
    azar = random.Random(semilla)
    p = await Prueba(cfg, capital=60.0, usdt=60.0).iniciar()
    p.m.ripio.quedan = p.m.ripio.quedan_pesos = 10**12
    cfg.perdida_diaria = cfg.perdida_total = 1.0
    p.m.fallas.append(lambda e, m, r: azar.choice(["antes", "despues", "basura"]) if azar.random() < 0.06 else None)
    for n in range(400):
        await p.paso(segundos=azar.choice([5, 60, 900]), tolerar=True)
        base = round(1700.5 * azar.uniform(0.999, 1.001), 1)
        p.m.binance.libro = {"bids": [[base - 0.5, 50000.0]], "asks": [[base, azar.choice([5.0, 50000.0])], [base + 1, 50000.0]]}
        if azar.random() < 0.5:
            p.premio(round(base * azar.uniform(0.995, 1.015), 1))
        if azar.random() < 0.5:
            p.m.ripio.otro_compra(azar.uniform(0.5, 80), base * azar.uniform(1, 1.02))
        if azar.random() < 0.5:
            p.m.entregar()
        if azar.random() < 0.05:
            p.reiniciar()
    p.m.fallas.clear()
    p.motor.volviendo = True
    await p.hasta(p.motor.en_casa, cada=p.m.entregar, tolerar=True, segundos=30, pasos=80)
    p.cuadra()
    e = p.motor.e
    assert e.ciclos > 3
    assert e.saldos["camino"]["USDT"] == pytest.approx(0, abs=1e-6) and e.saldos["camino"]["ARS"] == pytest.approx(0, abs=1e-6)
    await p.m.casa.cerrar()
