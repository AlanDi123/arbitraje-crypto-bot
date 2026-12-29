#!/usr/bin/env bash
# Mantiene el bot encendido y lo reinicia si falla.
#
#   ./run_bot.sh                     simulado, con panel
#   ./run_bot.sh --daemon            simulado, en segundo plano
#   CONFIRMAR_REAL=SI ./run_bot.sh --daemon --real     dinero real, en segundo plano
#   ./run_bot.sh --stop | --status | --help
#
# Lo que no sea --daemon, --stop, --status o --help se pasa a main.py.
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
YO="$DIR/$(basename "${BASH_SOURCE[0]}")"
PID_FILE="$DIR/data/.bot.pid"
FRENO="$DIR/data/.detener"
LOG="$DIR/data/logs/bot_runner.log"
ESPERA_INICIAL="${ESPERA_INICIAL:-5}"
ESPERA_MAXIMA=300
mkdir -p "$DIR/data/logs"

avisar() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

python_del_bot() {
    local p
    for p in "$DIR/venv/bin/python" "$DIR/.venv/bin/python" "$DIR/env/bin/python"; do
        [ -x "$p" ] && { echo "$p"; return; }
    done
    command -v python3 || command -v python
}

pid_activo() {  # imprime el PID sólo si sigue siendo este script
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null)" || return 1
    [ -n "$pid" ] && ps -p "$pid" -o args= 2>/dev/null | grep -q "$(basename "$YO")" && echo "$pid"
}

correr() {
    local py espera="$ESPERA_INICIAL" inicio codigo
    if pid_activo >/dev/null; then echo "El bot ya está corriendo (PID $(pid_activo))"; return 1; fi
    py="$(python_del_bot)" || { echo "No encuentro Python 3.11 o superior"; return 1; }
    rm -f "$FRENO"
    echo $$ > "$PID_FILE"
    trap 'rm -f "$PID_FILE" "$FRENO"' EXIT
    trap 'touch "$FRENO"' INT TERM
    cd "$DIR" || return 1
    while [ ! -e "$FRENO" ]; do
        inicio=$SECONDS
        # sin tuberías: así el código de salida es el del bot
        "$py" "$DIR/main.py" "$@"
        codigo=$?
        case $codigo in
            0 | 130) avisar "Bot detenido normalmente"; return 0 ;;
            1) return 1 ;;  # una consulta (por ejemplo --verificar) que encontró problemas
            2) avisar "El bot no puede arrancar así (configuración, capital o confirmación). No reinicio."; return 2 ;;
        esac
        [ -e "$FRENO" ] && break
        (( SECONDS - inicio > 600 )) && espera="$ESPERA_INICIAL"
        avisar "El bot falló (código $codigo). Reinicio en $espera segundos"
        sleep "$espera"
        espera=$(( espera * 2 > ESPERA_MAXIMA ? ESPERA_MAXIMA : espera * 2 ))
    done
    avisar "Detenido"
}

detener() {
    local pid
    pid="$(pid_activo)" || { echo "El bot no está corriendo"; return 0; }
    touch "$FRENO"
    pkill -TERM -P "$pid" 2>/dev/null || true
    echo "Pidiendo al bot que retire sus órdenes y se cierre..."
    for _ in $(seq 60); do
        pid_activo >/dev/null || { echo "Detenido"; return 0; }
        sleep 1
    done
    echo "Sigue cerrándose después de 60 s. No lo fuerzo: podrían quedar órdenes abiertas."
    echo "Mire $LOG y sus órdenes abiertas en Binance."
    return 1
}

case "${1:-}" in
    --daemon)
        shift
        if pid_activo >/dev/null; then echo "El bot ya está corriendo (PID $(pid_activo))"; exit 1; fi
        nohup "$YO" --sin-panel "$@" >> "$LOG" 2>&1 < /dev/null &
        sleep 3
        if pid_activo >/dev/null; then
            echo "Encendido en segundo plano (PID $(pid_activo)). Registro: $LOG"
        else
            echo "No arrancó. Últimas líneas de $LOG:"; tail -5 "$LOG"; exit 1
        fi ;;
    --stop) detener ;;
    --status)
        if pid_activo >/dev/null; then echo "CORRIENDO (PID $(pid_activo))"; else echo "DETENIDO"; fi
        tail -5 "$LOG" 2>/dev/null || true ;;
    --help | -h) sed -n '2,9p' "$YO" | sed 's/^# \{0,1\}//' ;;
    *) correr "$@" ;;
esac
