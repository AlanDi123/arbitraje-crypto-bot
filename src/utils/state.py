"""Estado persistente: lo que el bot tiene y lo que hizo, a prueba de cortes."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

CAMPOS_CICLO = ["fecha", "numero", "operacion", "monto_usdt", "ganancia_usdt", "ganancia_pct", "capital_usdt", "detalle"]


@dataclass
class Estado:
    modo: str
    capital_inicial: float = 0.0
    saldos: dict[str, float] = field(default_factory=dict)
    ciclos: int = 0
    ganadores: int = 0
    ganancia_ciclos: float = 0.0
    volumen: float = 0.0
    dia: str = ""
    capital_dia: float = 0.0
    detenido: str = ""  # motivo de una parada definitiva; se limpia con --reanudar
    ordenes: dict[str, dict] = field(default_factory=dict)  # órdenes reales abiertas
    inicio: str = ""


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
            return Estado(**{k: v for k, v in datos.items() if k in Estado.__dataclass_fields__})
        except (ValueError, TypeError) as e:
            # nunca se descarta en silencio: podría haber inventario real
            raise RuntimeError(f"El archivo {self.ruta} está dañado ({e}). Revíselo antes de continuar.") from e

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
