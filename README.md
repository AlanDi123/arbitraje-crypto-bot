# Bot de arbitraje en pesos argentinos (Binance)

Mantiene una orden de compra de ETH en pesos por debajo del precio justo. Cuando alguien
apurado se la vende, el bot deshace la posición en segundos en los dos pares con mucha
liquidez y se queda con la diferencia. Todo ocurre **dentro de Binance**: no hay retiros,
transferencias ni otra plataforma.

```
ARS ──compra barata──▶ ETH ──venta inmediata──▶ USDT ──venta inmediata──▶ ARS
      (ETH/ARS, el bot espera)      (ETH/USDT)              (USDT/ARS)
```

**Por defecto simula**: usa precios reales de Binance y dinero ficticio, sin claves.

> No es consejo financiero. Puede perder dinero. Lea [Riesgos](#riesgos) antes del modo real.

## Instalación

Necesita Python 3.11 o superior.

```bash
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # si ya tenía un .env, cópielo de nuevo: cambiaron las variables
```

## Uso

| Comando | Qué hace |
|---|---|
| `python main.py` | Simula en vivo, con panel |
| `python main.py --backtest` | Ganancia histórica según el capital |
| `python main.py --backtest --capital 100 --ciclos` | Detalle de cada ciclo, también en CSV |
| `python main.py --verificar` | Revisa conexión, clave, comisiones y mínimos |
| `python main.py --real` | Opera con dinero real (pide confirmación) |
| `python main.py --resumen` | Lo ganado hasta ahora |
| `python main.py --liquidar` | Retira las órdenes y pasa todo a USDT |
| `python main.py --reanudar` | Vuelve a habilitar el bot después de una parada por pérdida |
| `python main.py --reiniciar` | Archiva lo anterior y empieza de cero |
| `python main.py --comparar` | Compara USDT/ARS entre plataformas argentinas (sólo informa) |
| `python main.py --actualizar-datos 90` | Descarga datos nuevos para el backtest |
| `./run_bot.sh --daemon` | Lo deja encendido en segundo plano y lo reinicia si falla |
| `./run_bot.sh --stop` | Lo detiene y retira las órdenes |

Agregue `--real` a `--resumen`, `--liquidar`, `--reanudar` o `--reiniciar` para que actúen sobre la
cuenta real; sin eso, actúan sobre la simulación.

Para frenar todo sin tocar el proceso, cree el archivo `data/PARAR`: el bot retira las órdenes
y pasa a USDT. Al borrarlo, sigue.

### Pasar a dinero real

1. Déjelo simulando al menos dos semanas y mire `--resumen`.
2. Cree una clave de API en Binance con lectura y Spot. **No habilite retiros** y limítela a su IP.
3. Póngala en `.env` y ejecute `python main.py --verificar`.
4. Tenga en Spot los USDT de `INITIAL_CAPITAL_USDT`. El bot compra los pesos solo.
5. `python main.py --real`. En segundo plano: `CONFIRMAR_REAL=SI ./run_bot.sh --daemon --real`.

## Cuánto puede ganar

Simulación sobre 270 días de operaciones reales de Binance (3 de abril a 28 de diciembre de
2026), reinvirtiendo lo ganado. USDT **netos por mes**, descontados comisiones, deslizamiento,
mínimos de orden y devaluación del peso:

| Capital | Pesimista | Central | Optimista | Ganancia media por ciclo* |
|--:|--:|--:|--:|--:|
| 5 | no alcanza | no alcanza | no alcanza | |
| 7 | +0,6 | +2,9 | +11,3 | +0,13 |
| 10 | +1,6 | +3,7 | +13,7 | +0,17 |
| 25 | +3,0 | +6,8 | +20,5 | +0,31 |
| 50 | +4,6 | +9,5 | +26,1 | +0,45 |
| **100** | **+6,1** | **+12,0** | **+31,7** | **+0,61** |
| 250 | +7,5 | +14,8 | +37,3 | +0,79 |
| 500 o más | +7,5 | +14,8 | +37,3 | +0,79 |

\* Escenario Central, antes de la devaluación. Reproducible con `python main.py --backtest`.
Pesimista es un promedio de seis corridas; el comando muestra una sola y puede variar unas décimas.

- **Pesimista:** otro bot se lleva la mitad de las oportunidades y la reacción tarda 3 segundos.
- **Central:** se llega a todas, pero cobrando sólo el margen mínimo.
- **Optimista:** se cobra casi todo el descuento. Supone que nadie compite: no cuente con esto.

Con 100 USDT hubo 223 ciclos, el 99 % con ganancia, repartidos en 98 de los 270 días. **El hueco
más largo sin operar fue de 17 días.** El mejor mes tuvo 72 ciclos y el peor, 7.

**Poner más de 250 USDT no gana más**: el par ETH/ARS tiene poca liquidez. El excedente queda
quieto en USDT (`MAX_POR_COTIZACION_USDT`).

### Capital mínimo

- **Técnico: 6,4 USDT.** Sale del mínimo de 5 USDT por orden que Binance exige en ETH/USDT. El bot
  recalcula el valor al arrancar. Con tan poco, una pérdida del 10 % ya lo deja sin poder operar.
- **Recomendado: 50 USDT.** La venta típica que aprovecha es de 32 USDT: con menos capital se
  pierde parte de cada oportunidad, y los redondeos de Binance (1 USDT entero) pesan mucho.
- **Mejor aprovechado: 100 a 250 USDT.**

### Cómo se eligió la estrategia

- Se probaron seis tipos de orden (comprar y vender ETH, BTC y USDC). Sólo comprar ETH dio
  ganancia neta sin depender de que suba una moneda.
- El margen de 1,2 % es el mejor de los últimos 90 días. En los 180 anteriores, con 100 USDT, dio
  +5,4 / +9,5 / +29,3 por mes. Entre 0,8 % y 2,5 % los tres escenarios también ganaron.
- Competir en velocidad con otros bots (arbitraje triangular clásico) dio cero o pérdida.

## Riesgos

- **Devaluación.** Casi todo el capital trabajando está en pesos. En los 270 días el dólar subió
  19 % y eso ya está descontado. Un salto de golpe **no lo frena ningún límite**: si el dólar sube
  30 % en un día, el bot pierde cerca de un 23 %.
- **Competencia.** Si otros bots reaccionan a sus órdenes, habrá menos ciclos. No se puede medir con
  datos históricos.
- **Corte de luz o de internet.** La orden abierta queda en Binance hasta que el bot vuelva. Si se
  ejecuta mientras tanto, tendrá ETH sin cubrir. Al arrancar, el bot lo detecta y lo vende.
- **Binance.** Los fondos están en la plataforma y sus reglas o comisiones pueden cambiar.
- **Impuestos.** No están incluidos.

## Protecciones

- Cada orden real lleva un identificador propio. Si se corta la conexión, el bot pregunta por ella
  en lugar de mandarla de nuevo.
- Lleva su propia cuenta, separada del resto de su dinero en Binance, y la guarda en disco.
- Frenos: 3 % de pérdida diaria, 10 % total, salto brusco de precios y noticias fuertes contra el peso.
- Las claves no se escriben en los registros. `.env` no se sube a git, pero **no está cifrado**.

## Configuración

Todo está en `.env`, explicado en [.env.example](.env.example).

## Estructura

```
main.py                    línea de comandos
run_bot.sh                 lo mantiene encendido
src/arbitrage/pricing.py   estrategia: precio, tamaño y cobertura
src/arbitrage/engine.py    ciclo del bot
src/arbitrage/risk.py      frenos
src/arbitrage/backtester.py, historical.py   simulación con datos reales
src/api/market.py          precios y reglas de Binance
src/api/live.py, paper.py  órdenes reales y simuladas
src/news/, src/tui/, src/utils/
tests/                     incluye un Binance falso a nivel HTTP
```

Pruebas: `pip install -r requirements-dev.txt && pytest`
