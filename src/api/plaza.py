"""Lo que el motor necesita de un exchange, sea el real o el simulado."""

from __future__ import annotations

from dataclasses import dataclass
from functools import wraps

from ..arbitrage.model import Ejecucion, Libro, Operacion, Reglas, Tarifa

# Pasado este tiempo, un pedido que no llegó ya no puede llegar: los dos exchanges
# rechazan los que tienen la hora vencida (10 s en Binance, 5 s en Ripio).
VENTANA = 12.0

EN_CURSO, HECHO, RECHAZADO = "en_curso", "hecho", "rechazado"


class SinConexion(RuntimeError):
    """No hubo respuesta. El pedido pudo haber llegado o no: hay que preguntar."""


class Rechazo(RuntimeError):
    """El exchange contestó que no. No pasó nada."""


def sin_sorpresas(f):
    """Una respuesta incompleta o con otro formato no dice qué pasó: se vuelve a preguntar."""

    @wraps(f)
    async def envuelta(self, *a, **k):
        try:
            return await f(self, *a, **k)
        except (LookupError, TypeError, ValueError, AttributeError) as e:
            raise SinConexion(f"Respuesta inesperada de {self.nombre.title()} en {f.__name__}: {type(e).__name__} {str(e)[:100]}") from e

    return envuelta


@dataclass(frozen=True)
class Cupo:
    """Lo que queda de los límites de retiro de pesos."""

    envios: float = float("inf")
    pesos: float = float("inf")


class Plaza:
    nombre: str
    reglas: Reglas

    async def iniciar(self) -> None:
        """Lee reglas y comisiones."""

    async def libro(self) -> Libro:
        raise NotImplementedError

    async def operaciones(self, desde: float) -> list[Operacion]:
        """Operaciones públicas desde `desde`, de la más vieja a la más nueva."""
        raise NotImplementedError

    async def saldo(self, moneda: str) -> float:
        raise NotImplementedError

    async def ordenar(self, cid: str, lado: str, cantidad: float, precio: float, pasiva: bool) -> None:
        """Envía una orden límite. Pasiva: nunca toma la punta. Si no: ejecuta lo que haya y cancela el resto."""
        raise NotImplementedError

    async def orden(self, cid: str) -> Ejecucion | None:
        """Estado de una orden propia, o None si el exchange no la conoce."""
        raise NotImplementedError

    async def cancelar(self, cid: str) -> None:
        """Pide la cancelación. Si ya no estaba abierta no es un error."""
        raise NotImplementedError

    async def tarifa(self, moneda: str) -> Tarifa:
        """Costo y límites de retirar `moneda`."""
        raise NotImplementedError

    async def destino(self, moneda: str) -> str:
        """Dirección (o CVU) propia para recibir `moneda` acá."""
        raise NotImplementedError

    async def retirar(self, cid: str, moneda: str, monto: float, destino: str) -> None:
        """Pide un retiro. `monto` es lo que se descuenta del saldo, comisión incluida."""
        raise NotImplementedError

    async def retiro(self, cid: str, moneda: str, monto: float, pedido: float) -> str | None:
        """EN_CURSO, HECHO, RECHAZADO, o None si el exchange no lo conoce."""
        raise NotImplementedError

    async def cupo(self) -> Cupo:
        """Cuántos pesos deja retirar todavía. Sin datos: sin límite."""
        return Cupo()

    async def cerrar(self) -> None:
        pass
