# Bot de arbitraje de USDT entre Binance y Ripio

Cuando el USDT vale más en Ripio que en Binance, el bot lo vende allá y lo vuelve a comprar más
barato en Binance. Sólo toca USDT y pesos. Entre ciclos, todo el dinero queda en USDT en Binance.

```
Binance                          Ripio                         Binance
USDT ──retiro por BSC──▶ vende USDT por pesos ──retiro a su CVU──▶ recompra USDT y espera
      0,01 USDT                 0,25 %                 0 %*              0,10 %
```

Antes de mover un peso calcula lo que queda **después de todas las comisiones**, y sólo empieza si
es 0,2 % o más. Si la diferencia desaparece en el camino, trae los USDT de vuelta.

**Por defecto simula**: usa precios reales y dinero ficticio, sin claves.

> No es consejo financiero. Puede perder dinero. Lea [Cuánto puede ganar](#cuánto-puede-ganar) y
> [Riesgos](#riesgos) antes del modo real.

\* Lo que publica Ripio. En modo real, el bot lee las comisiones y los límites de su cuenta.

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
| `python main.py --verificar` | Revisa claves, permisos, comisiones y límites, sin mover dinero |
| `python main.py --real` | Opera con dinero real (pide confirmación) |
| `python main.py --resumen` | Lo ganado hasta ahora |
| `python main.py --liquidar` | Cancela las ventas, trae todo a Binance y termina |
| `python main.py --reanudar` | Vuelve a habilitar el bot después de una parada definitiva |
| `python main.py --reiniciar` | Archiva lo anterior y empieza de cero |
| `python main.py --comparar` | Compara USDT/ARS entre plataformas argentinas (sólo informa) |
| `python main.py --actualizar-datos 270` | Baja los días que falten y deja los últimos 270 para el backtest |
| `./run_bot.sh --daemon` | Lo deja encendido en segundo plano y lo reinicia si falla |
| `./run_bot.sh --status`, `./run_bot.sh --stop` | Estado y apagado |

Agregue `--real` a `--resumen`, `--liquidar`, `--reanudar` o `--reiniciar` para que actúen sobre la
cuenta real; sin eso, actúan sobre la simulación.

Para frenar todo sin tocar el proceso, cree el archivo `data/PARAR`: el bot trae todo a Binance y
espera. Al borrarlo, sigue.

### Pasar a dinero real

1. Déjelo simulando al menos un mes y mire `--resumen`.
2. **Binance:** cree una clave con lectura, Spot y retiros, **limitada a su IP**. Con permiso de
   retiros y sin ese límite, quien robe la clave puede vaciar la cuenta. El bot no arranca sin él.
   Elija la billetera Spot como destino de sus depósitos.
3. **Ripio:** cree la clave en app.ripio.com → Perfil → API, con permiso para operar y retirar.
4. Copie en `.env` las claves y su CVU de Binance (Depositar → ARS → Transferencia).
5. Ejecute `python main.py --verificar`. Muestra sus comisiones, **sus límites de retiro de pesos** y
   las tres direcciones que debe autorizar para retirar.
6. Haga el primer ciclo chico: `python main.py --real --capital 15`. Sirve para confirmar lo que
   figura en [Sin comprobar](#sin-comprobar-con-una-cuenta-real).
7. En segundo plano: `CONFIRMAR_REAL=SI ./run_bot.sh --daemon --real`.

## Cuánto puede ganar

Simulación con las operaciones reales de los dos exchanges en 270 días (3 de abril a 28 de
diciembre de 2026), con el mismo motor que opera de verdad. USDT netos **en total, no por mes**:

| Capital | Pesimista | Central | Optimista | Ciclos | Por ciclo | Central, sin el tope anual de Ripio |
|--:|--:|--:|--:|--:|--:|--:|
| 5 | no alcanza | no alcanza | no alcanza | | | no alcanza |
| 10 | −0,38 | −0,07 | +0,80 | 22 | +0,01 | −0,07 |
| 25 | +0,02 | +1,55 | +2,23 | 27 | +0,07 | +1,55 |
| 50 | +0,85 | +3,34 | +5,97 | 26 | +0,15 | +3,34 |
| **100** | **+2,33** | **+6,49** | **+6,65** | **19** | **+0,37** | **+8,53** |
| 250 | +2,99 | +4,69 | +6,76 | 10 | +0,51 | +18,90 |
| 500 o más | +1,09 | +1,98 | +1,78 | 8 | +0,29 | +24,99 |

«Ciclos» y «Por ciclo» son del escenario Central. Los escenarios cambian qué parte de cada compra
ajena le toca al bot (10, 30 o 60 %) y cuánto tardan los envíos. El total descuenta también los
viajes que volvieron sin vender. Se reproduce con `python main.py --backtest`, que tarda un par de
minutos.

**Es poco.** En el escenario Central, con 100 USDT o más, el tope anual de Ripio se agota: la cifra
es la ganancia de **todo un año**. Con más capital el cupo se gasta antes, en oportunidades peores, y
por eso gana menos.

**Y llega de golpe.** Con 100 USDT, los 19 ciclos cayeron en 7 fechas: 6 de abril, 4 de mayo, 15 de
julio, 2, 23 y 30 de noviembre, y 25 de diciembre. Son muy pocos casos para prometer que se repita, y
el margen mínimo se eligió mirando parte de estos mismos días.

Qué lo limita:

- **Los retiros de pesos de Ripio.** Su centro de ayuda publica un tope de **3.000.000 de pesos por
  año**, unos 1.700 USDT vendidos en total. Se amplía presentando documentación de ingresos. Mientras
  no lo haga, poner más de 100 USDT no sirve.
- **Las comisiones.** Si Ripio le cobra 0,5 % por retirar pesos, los 6,49 USDT de la tabla bajan a 1,07.
  Con 1 % no hay ganancia.
- **El robo a Binance del 29 de octubre.** Hasta el 1 de noviembre no dejó retirar USDT. Esos días
  Ripio pagó mucho más, pero nadie podía aprovecharlo: están excluidos de la tabla.

### Capital mínimo

- **Técnico: 5,5 USDT.** Sale de los 5 USDT que exigen los dos exchanges para retirar. El bot lo
  recalcula al arrancar.
- **Recomendado: 100 USDT.** Con menos de 25, los redondeos de Binance (compra de a 1 USDT entero) se
  llevan casi todo.
- **Máximo útil: 100 USDT** con el tope anual de Ripio; 500 si se lo amplían.

### Qué otras rutas se midieron

- **MEXC:** su USDT en pesos fue más barato que en Binance (1,6 % en promedio, en 30 días) y entrar con pesos cuesta
  cerca de 4 %. No hay ciclo que deje ganancia. Aparece en `--comparar`, sólo para informar.
- **La ruta inversa** (vender en Binance y recomprar en Ripio, que casi siempre está 0,5 % más barato):
  depende de lo que Binance cobre por **retirar pesos**, que no está publicado. Con 1 % pierde. Con
  0,5 % o menos convendría agregarla. Mírelo en la aplicación: Retirar → ARS.
- **USDT contra USDC y otras monedas estables:** las diferencias son menores que las comisiones.
- **P2P:** no se puede automatizar de forma confiable.

## Riesgos

- **Quedarse en pesos.** Entre la venta y la recompra el dinero está en pesos. Si el dólar salta en
  ese rato, el ciclo pierde. La simulación supone que Binance acredita los pesos en 5 minutos. Si
  tarda entre una hora y un día, la ganancia baja a la mitad o menos y aparecen ciclos con
  pérdida; con dos días, casi desaparece.
- **Los exchanges.** Pueden frenar retiros, como hizo Binance en octubre, pedir documentación por el
  movimiento repetido de pesos o cambiar sus comisiones. El dinero en camino queda esperando.
- **Impuestos.** No están incluidos. Consulte cómo declarar las ventas.
- **Las claves permiten retirar.** Límite por IP, direcciones autorizadas y nada de compartir `.env`.

### Sin comprobar con una cuenta real

- Que Binance acredite transferencias que salen de un CVU de Ripio, y en cuánto tiempo.
- La comisión y el límite de retiro de pesos de su cuenta en Ripio (los muestra `--verificar`).
- La API privada de Ripio: se probó contra una copia hecha con su documentación.

## Protecciones

- Cada orden y cada retiro se anotan en el disco **antes** de enviarse. Si se corta la conexión, el
  bot pregunta qué pasó; nunca repite un envío a ciegas.
- Después de un corte de luz sigue desde donde estaba, mirando los saldos.
- Si llega menos dinero del esperado, se detiene y avisa: hay una comisión que no conocía.
- Lleva su propia cuenta: no toca el resto de su dinero en Binance ni en Ripio.
- Frenos: 3 % de pérdida diaria, 10 % total, salto del dólar de 2 % y noticias fuertes contra el peso.
- Las claves no se escriben en los registros. `.env` no se sube a git, pero **no está cifrado**.

## Configuración

Todo está en `.env`, explicado en [.env.example](.env.example).

## Estructura

```
main.py                    línea de comandos
run_bot.sh                 lo mantiene encendido
src/arbitrage/pricing.py   la cuenta de cada ciclo
src/arbitrage/engine.py    motor: decide el próximo paso
src/arbitrage/risk.py      frenos
src/arbitrage/backtester.py, historical.py   simulación con datos reales
src/api/binance.py, ripio.py                 cuentas reales
src/api/simulado.py        cuentas simuladas con precios reales
src/news/, src/tui/, src/utils/
tests/                     incluye un Binance y un Ripio falsos a nivel HTTP
```

Pruebas: `pip install -r requirements-dev.txt && pytest`
