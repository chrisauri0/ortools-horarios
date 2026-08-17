"""
common.py – Constantes y utilidades compartidas.
"""
import pathlib
from datetime import time

DIAS = ["Lunes", "Martes", "Miercoles", "Jueves", "Viernes"]
TMP_DIR = pathlib.Path("/tmp/horarios_ortools")
TMP_DIR.mkdir(parents=True, exist_ok=True)


def build_slots_hora(hora_inicio: int, hora_fin: int) -> list[tuple[str, time, time]]:
    if not isinstance(hora_inicio, int) or not isinstance(hora_fin, int):
        raise ValueError("hora_inicio y hora_fin deben ser enteros")
    if not (0 <= hora_inicio <= 22):
        raise ValueError("hora_inicio fuera de rango (0-22)")
    if not (hora_inicio + 1 <= hora_fin <= 23):
        raise ValueError("hora_fin fuera de rango o menor/igual a hora_inicio (max 23)")

    slots = []
    for h in range(hora_inicio, hora_fin):
        label = f"{h:02d}:00-{h+1:02d}:00"
        slots.append((label, time(h, 0), time(h + 1, 0)))
    return slots