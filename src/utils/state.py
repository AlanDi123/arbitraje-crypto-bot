"""Estado persistente: cuánto tiene el bot, dónde, y qué estaba haciendo."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

CAMPOS_CICLO = ["numero", "inicio", "fin", "minutos", "vendido_usdt", "precio_venta", "precio_compra",
                "comisiones_usdt", "ganancia_usdt", "ganancia_pct", "capital_usdt"]  # fmt: skip
VERSION = 2  # la 1 era la estrategia con ETH: su estado no sirve acá


@dataclass
class Estado:
    modo: str
    version: int = VERSION
    # lo que administra el bot, separado del resto de sus cuentas
    saldos: dict[str, dict[str, float]] = field(default_factory=dict)
    orden: dict | None = None  # orden propia vigente
    envio: dict | None = None  # retiro que todavía no se acreditó
    ciclo: dict | None = None
    capital_inicial: float = 0.0
    ciclos: int = 0
    ganadores: int = 0
    intentos: int = 0  # viajes que volvieron sin vender
    ganancia: float = 0.0
    volumen: float = 0.0
    cierres: list[float] = field(default_factory=list)  # hora de los últimos envíos de pesos
    dia: str = ""
    capital_dia: float = 0.0
    detenido: str = ""  # motivo de una parada definitiva; se limpia con --reanudar
    banco: dict = field(default_factory=dict)  # sólo en modo simulado
    inicio: str = ""


class EstadoIlegible(RuntimeError):
    """El archivo existe pero no sirve. Nunca se descarta en silencio: podría haber dinero en camino."""


class Almacen:
    def __init__(self, carpeta: Path, modo: str):
        self.ruta = carpeta / f"estado_{modo}.json"
        self.diario = carpeta / "logs" / f"ciclos_{modo}.csv"
        self.modo = modo

    def leer(self) -> Estado | None:
        if not self.ruta.exists():
            return None
        try:
            datos = json.loads(self.ruta.read_text(encoding="utf-8"))
            version = datos.get("version", 1)
            e = Estado(**{k: v for k, v in datos.items() if k in Estado.__dataclass_fields__})
        except (ValueError, TypeError, AttributeError) as e:
            raise EstadoIlegible(f"El archivo {self.ruta} está dañado ({e}). Revíselo antes de continuar.") from e
        if version != VERSION:
            raise EstadoIlegible(f"{self.ruta} es de la estrategia anterior. Use --reiniciar: lo archiva y empieza de cero.")
        return e

    def guardar(self, e: Estado) -> None:
        """Escritura atómica: un corte de luz no deja el archivo a medias."""
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ruta.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(e), f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.ruta)

    def archivar(self) -> None:
        """Guarda aparte el estado anterior para empezar de cero."""
        marca = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        for r in (self.ruta, self.diario):
            if r.exists():
                r.rename(r.with_name(f"{r.stem}_{marca}{r.suffix}"))

    def anotar_ciclo(self, fila: dict) -> None:
        self.diario.parent.mkdir(parents=True, exist_ok=True)
        nuevo = not self.diario.exists()
        with open(self.diario, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, CAMPOS_CICLO)
            if nuevo:
                w.writeheader()
            w.writerow(fila)

    def leer_ciclos(self) -> list[dict]:
        if not self.diario.exists():
            return []
        with open(self.diario, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
