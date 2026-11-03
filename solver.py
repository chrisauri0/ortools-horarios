"""
solver.py – Generador de horarios con Google OR-Tools CP-SAT (v4)
=================================================================
Cambios vs v3:
  - Los placeholders ("Profesor por definir" / "Salon por definir") ahora son
    ÚNICOS por (grupo, materia) dentro del modelo. Antes todos compartían el
    mismo "profesor" y el mismo "salón", así que competían entre sí y dejaban
    horas sin colocar aunque no hubiera ningún conflicto real.
  - Cada materia no colocada trae un motivo concreto y un mensaje legible.
  - meta incluye cobertura, horas requeridas/asignadas y si la solución es óptima.
  - La disponibilidad del profesor tolera datos sucios (strings, días con
    acento o en formato largo: "Lunes" == "Lun").

Uso como script:
    python solver.py subjects.json horario_config.json

Uso como módulo (FastAPI):
    from solver import resolver_horario
    assignments, materias_fuera, meta = resolver_horario(subjects, hora_inicio, hora_fin)
"""

import json
import logging
import pathlib
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import time

from ortools.sat.python import cp_model

from common import DIAS, build_slots_hora

MAX_HORAS_DIA = 2
MAX_BLOQUE_CONSEC = 2
KEYWORDS_HORA_FIJA = ["ingles", "english", "idioma"]
SOLVER_TIME_LIMIT = 30.0

PROF_PLACEHOLDER = "Profesor por definir"
SALON_PLACEHOLDER = "Salon por definir"

logger = logging.getLogger("horarios")


# ──────────────────────────────────────────────────────────────────────────
# Utilidades
# ──────────────────────────────────────────────────────────────────────────
def norm(x: str) -> str:
    x = unicodedata.normalize("NFKD", str(x))
    x = "".join(c for c in x if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", x).strip().lower()


def visible(nombre: str) -> str:
    """Quita el sufijo interno '#grupo#materia' de los placeholders."""
    return nombre.split("#", 1)[0]


def es_hora_fija(materia_id: str) -> bool:
    n = norm(materia_id)
    return any(kw in n for kw in KEYWORDS_HORA_FIJA)


def parse_time(t: str) -> time:
    h, m = map(int, str(t).strip().split(":"))
    return time(h, m)


def prof_disponible_en_slot(prof: dict, dia: str, slot_idx: int, slots_hora: list) -> bool:
    disponibilidad = prof.get("disponibilidad") or []
    # Solo cuentan los bloques bien formados (dict). Si no hay ninguno
    # utilizable, se asume sin restricción en lugar de bloquear al profesor.
    bloques = [b for b in disponibilidad if isinstance(b, dict)]
    if not bloques:
        return True

    _, slot_ini, slot_fin = slots_hora[slot_idx]
    dia_n = norm(dia)[:3]
    for bloque in bloques:
        dias_disp = {norm(d)[:3] for d in (bloque.get("dias") or [])}
        if dia_n not in dias_disp:
            continue
        try:
            h_ini = parse_time(bloque.get("hora_inicio", "00:00"))
            h_fin = parse_time(bloque.get("hora_fin", "23:59"))
        except Exception:
            continue
        if h_ini <= slot_ini and slot_fin <= h_fin:
            return True
    return False


def _slots_disponibles(prof: dict, slots_hora: list) -> int:
    return sum(
        1
        for d in DIAS
        for s in range(len(slots_hora))
        if prof_disponible_en_slot(prof, d, s, slots_hora)
    )


def _preparar_subjects(subjects: dict) -> dict:
    """
    Copia los subjects y vuelve únicos los placeholders por (grupo, materia).
    El nombre visible se recupera con visible().
    """
    prep: dict[str, list[dict]] = {}
    for g, materias in subjects.items():
        nuevas = []
        for m in materias:
            mid = m["id"]
            rooms = [
                f"{r}#{g}#{mid}" if r == SALON_PLACEHOLDER else r
                for r in (m.get("rooms") or [])
            ]
            profs = []
            for p in m.get("profs") or []:
                p2 = dict(p)
                if p2.get("nombre") == PROF_PLACEHOLDER:
                    p2["nombre"] = f"{PROF_PLACEHOLDER}#{g}#{mid}"
                profs.append(p2)
            nuevas.append({**m, "rooms": rooms, "profs": profs})
        prep[g] = nuevas
    return prep


# ──────────────────────────────────────────────────────────────────────────
# Modelo
# ──────────────────────────────────────────────────────────────────────────
def construir_y_resolver(subjects: dict, slots_hora: list, n_slots: int):
    model = cp_model.CpModel()
    materias_grupo = subjects

    assign = {}
    slot_choice = {}
    room_choice = {}
    prof_choice = {}
    prof_session = {}
    x_room = {}
    teaches = {}
    unmet = {}

    for g, materias in materias_grupo.items():
        for materia in materias:
            mid = materia["id"]
            H = materia.get("H", 0)
            rooms = list(dict.fromkeys(materia.get("rooms") or []))
            profs_raw = materia.get("profs") or []
            profs_vistos: dict[str, dict] = {}
            for p in profs_raw:
                nombre = p.get("nombre")
                if nombre and nombre not in profs_vistos:
                    profs_vistos[nombre] = p
            profs = list(profs_vistos.values())

            hora_fija = es_hora_fija(mid)

            if hora_fija:
                for s in range(n_slots):
                    slot_choice[(g, mid, s)] = model.NewBoolVar(f"slotc_{g}_{mid}_{s}")
                if H > 0:
                    model.Add(sum(slot_choice[(g, mid, s)] for s in range(n_slots)) == 1)
                else:
                    model.Add(sum(slot_choice[(g, mid, s)] for s in range(n_slots)) <= 1)

            # R8: mismo salón toda la semana
            for r in rooms:
                room_choice[(g, mid, r)] = model.NewBoolVar(f"roomc_{g}_{mid}_{r}")
            if rooms and H > 0:
                model.Add(sum(room_choice[(g, mid, r)] for r in rooms) == 1)
            elif rooms:
                model.Add(sum(room_choice[(g, mid, r)] for r in rooms) <= 1)

            # R11: mismo profesor toda la semana para esta materia+grupo
            for prof in profs:
                p_nombre = prof["nombre"]
                prof_choice[(g, mid, p_nombre)] = model.NewBoolVar(f"profc_{g}_{mid}_{p_nombre}")
            if profs and H > 0:
                model.Add(sum(prof_choice[(g, mid, p["nombre"])] for p in profs) == 1)
            elif profs:
                model.Add(sum(prof_choice[(g, mid, p["nombre"])] for p in profs) <= 1)

            for d in DIAS:
                for s in range(n_slots):
                    a = model.NewBoolVar(f"assign_{g}_{mid}_{d}_{s}")
                    assign[(g, mid, d, s)] = a

                    if hora_fija:
                        model.Add(a <= slot_choice[(g, mid, s)])

                    profs_disponibles_aqui = [
                        p for p in profs if prof_disponible_en_slot(p, d, s, slots_hora)
                    ]
                    sesiones_slot = []
                    for prof in profs_disponibles_aqui:
                        p_nombre = prof["nombre"]
                        ps = model.NewBoolVar(f"ps_{g}_{mid}_{d}_{s}_{p_nombre}")
                        prof_session[(g, mid, d, s, p_nombre)] = ps
                        sesiones_slot.append(ps)
                        model.Add(ps <= prof_choice[(g, mid, p_nombre)])

                    if sesiones_slot:
                        model.Add(sum(sesiones_slot) == a)
                    else:
                        model.Add(a == 0)

                    # x_room = assign AND room_choice
                    for r in rooms:
                        rc = room_choice.get((g, mid, r))
                        if rc is None:
                            logger.error(
                                "room_choice faltante para (%s, %s, %s) — se omite.", g, mid, r
                            )
                            continue
                        xr = model.NewBoolVar(f"xroom_{g}_{mid}_{d}_{s}_{r}")
                        x_room[(g, mid, d, s, r)] = xr
                        model.Add(xr <= a)
                        model.Add(xr <= rc)
                        model.Add(xr >= a + rc - 1)

            for d in DIAS:
                model.Add(
                    sum(assign[(g, mid, d, s)] for s in range(n_slots)) <= MAX_HORAS_DIA
                )

            ventana = MAX_BLOQUE_CONSEC + 1
            if n_slots >= ventana:
                for d in DIAS:
                    for inicio in range(n_slots - ventana + 1):
                        model.Add(
                            sum(assign[(g, mid, d, inicio + k)] for k in range(ventana))
                            <= MAX_BLOQUE_CONSEC
                        )

            # Anti-huecos: si hay 2+ horas el mismo día, deben ser consecutivas
            for d in DIAS:
                for slot_a in range(n_slots):
                    for slot_b in range(slot_a + 2, n_slots):
                        for slot_hueco in range(slot_a + 1, slot_b):
                            model.Add(
                                assign[(g, mid, d, slot_hueco)]
                                >= assign[(g, mid, d, slot_a)] + assign[(g, mid, d, slot_b)] - 1
                            )

            total_asignado = sum(
                assign[(g, mid, d, s)] for d in DIAS for s in range(n_slots)
            )
            u = model.NewIntVar(0, H, f"unmet_{g}_{mid}")
            unmet[(g, mid)] = u
            model.Add(total_asignado + u == H)

    # Un grupo no puede tener 2 materias a la misma hora
    for g, materias in materias_grupo.items():
        for d in DIAS:
            for s in range(n_slots):
                model.Add(sum(assign[(g, m["id"], d, s)] for m in materias) <= 1)

    # R3: un salón no se usa 2 veces al mismo tiempo
    ocupacion_salon: dict[tuple, list] = defaultdict(list)
    for g, materias in materias_grupo.items():
        for materia in materias:
            mid = materia["id"]
            for r in dict.fromkeys(materia.get("rooms") or []):
                for d in DIAS:
                    for s in range(n_slots):
                        xr = x_room.get((g, mid, d, s, r))
                        if xr is not None:
                            ocupacion_salon[(d, s, r)].append(xr)
    for vars_lista in ocupacion_salon.values():
        model.Add(sum(vars_lista) <= 1)

    # Un profesor no puede estar en 2 lugares a la vez
    ocupacion_prof: dict[tuple, list] = defaultdict(list)
    for (g, mid, d, s, p_nombre), var in prof_session.items():
        ocupacion_prof[(d, s, p_nombre)].append(var)
    for vars_lista in ocupacion_prof.values():
        model.Add(sum(vars_lista) <= 1)

    # Un profesor imparte máximo 1 materia por grupo
    for g, materias in materias_grupo.items():
        profs_del_grupo = set()
        for materia in materias:
            for p in materia.get("profs") or []:
                profs_del_grupo.add(p["nombre"])

        for p_nombre in profs_del_grupo:
            materias_de_este_prof = []
            for materia in materias:
                mid = materia["id"]
                sesiones = [
                    prof_session[(g, mid, d, s, p_nombre)]
                    for d in DIAS for s in range(n_slots)
                    if (g, mid, d, s, p_nombre) in prof_session
                ]
                if not sesiones:
                    continue
                t = model.NewBoolVar(f"teaches_{g}_{p_nombre}_{mid}")
                teaches[(g, p_nombre, mid)] = t
                model.Add(sum(sesiones) <= len(DIAS) * n_slots * t)
                materias_de_este_prof.append(t)

            if materias_de_este_prof:
                model.Add(sum(materias_de_este_prof) <= 1)

    # Diversidad: evitar que materias de hora fija (inglés) coincidan entre grupos
    penalizaciones_diversidad = []
    materias_fijas_por_id: dict[str, list[str]] = defaultdict(list)
    for g, materias in materias_grupo.items():
        for materia in materias:
            if es_hora_fija(materia["id"]):
                materias_fijas_por_id[materia["id"]].append(g)

    for mid, grupos_con_esta_materia in materias_fijas_por_id.items():
        if len(grupos_con_esta_materia) <= 1:
            continue
        for s in range(n_slots):
            vars_slot = [
                slot_choice[(g, mid, s)]
                for g in grupos_con_esta_materia
                if (g, mid, s) in slot_choice
            ]
            if len(vars_slot) <= 1:
                continue
            overflow = model.NewIntVar(0, len(vars_slot), f"overflow_{mid}_{s}")
            model.Add(overflow >= sum(vars_slot) - 1)
            penalizaciones_diversidad.append(overflow)

    peso_unmet = 1000
    peso_diversidad = 1
    model.Minimize(
        peso_unmet * sum(unmet.values())
        + peso_diversidad * sum(penalizaciones_diversidad)
    )

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = SOLVER_TIME_LIMIT
    solver.parameters.num_search_workers = 8
    status = solver.Solve(model)

    return solver, status, assign, prof_session, x_room, unmet, materias_grupo


# ──────────────────────────────────────────────────────────────────────────
# Diagnóstico y extracción
# ──────────────────────────────────────────────────────────────────────────
def _motivo_no_cubierto(materia: dict, materias_del_grupo: list, slots_hora: list,
                        n_slots: int) -> tuple[str, str]:
    """Devuelve (codigo, mensaje legible) de por qué quedaron horas sin colocar."""
    H = materia.get("H", 0)
    tope = MAX_HORAS_DIA * len(DIAS)
    if H > tope:
        return (
            "horas_excedidas",
            f"Pide {H} h/semana y el máximo por materia es {tope} ({MAX_HORAS_DIA} por día).",
        )

    reales = [p for p in (materia.get("profs") or []) if visible(p["nombre"]) != PROF_PLACEHOLDER]
    if reales and all(_slots_disponibles(p, slots_hora) == 0 for p in reales):
        return (
            "profesor_sin_disponibilidad",
            "Ningún profesor asignado tiene disponibilidad dentro del horario.",
        )

    capacidad = len(DIAS) * n_slots
    total = sum(m.get("H", 0) for m in materias_del_grupo)
    if total > capacidad:
        return (
            "grupo_saturado",
            f"El grupo necesita {total} h/semana y solo hay {capacidad} espacios.",
        )

    return (
        "conflicto_de_recursos",
        "No hubo espacio sin choques: profesor o salón ocupados en otros grupos, "
        "o un mismo profesor asignado a varias materias del grupo.",
    )


def extraer_resultado(solver, status, assign, prof_session, x_room, unmet,
                      materias_grupo, slots_hora: list, n_slots: int):
    assignments = []
    materias_fuera = []

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        if status == cp_model.INFEASIBLE:
            motivo = "infactible"
            mensaje = "Las restricciones son imposibles de cumplir con los datos seleccionados."
        else:
            motivo = "tiempo_agotado"
            mensaje = (f"El generador no encontró solución en {int(SOLVER_TIME_LIMIT)} s. "
                       "Prueba con menos grupos a la vez.")
        for g, materias in materias_grupo.items():
            for materia in materias:
                materias_fuera.append({
                    "grupo": g,
                    "materia": materia["id"],
                    "horas_faltantes": materia.get("H", 0),
                    "motivo": motivo,
                    "mensaje": mensaje,
                })
        return assignments, materias_fuera

    for g, materias in materias_grupo.items():
        for materia in materias:
            mid = materia["id"]
            for d in DIAS:
                for s in range(n_slots):
                    key = (g, mid, d, s)
                    if key not in assign or solver.Value(assign[key]) != 1:
                        continue

                    prof_asignado = None
                    for p in materia.get("profs") or []:
                        pk = (g, mid, d, s, p["nombre"])
                        if pk in prof_session and solver.Value(prof_session[pk]) == 1:
                            prof_asignado = visible(p["nombre"])
                            break

                    salon_asignado = None
                    for r in materia.get("rooms") or []:
                        rk = (g, mid, d, s, r)
                        if rk in x_room and solver.Value(x_room[rk]) == 1:
                            salon_asignado = visible(r)
                            break

                    assignments.append({
                        "grupo": g,
                        "dia": d,
                        "slot": s,
                        "hora": slots_hora[s][0],
                        "materia": mid,
                        "salon": salon_asignado or SALON_PLACEHOLDER,
                        "profesor": prof_asignado or PROF_PLACEHOLDER,
                    })

            faltan = solver.Value(unmet[(g, mid)])
            if faltan > 0:
                codigo, mensaje = _motivo_no_cubierto(materia, materias, slots_hora, n_slots)
                materias_fuera.append({
                    "grupo": g,
                    "materia": mid,
                    "horas_faltantes": faltan,
                    "motivo": codigo,
                    "mensaje": mensaje,
                })

    return assignments, materias_fuera


def resolver_horario(subjects: dict, hora_inicio: int, hora_fin: int):
    """
    Punto de entrada para FastAPI. Sin estado global -> seguro con concurrencia.
    Retorna: (assignments, materias_fuera, meta)
    """
    slots_hora = build_slots_hora(hora_inicio, hora_fin)
    n_slots = len(slots_hora)

    prep = _preparar_subjects(subjects)

    solver, status, assign, prof_session, x_room, unmet, materias_grupo = construir_y_resolver(
        prep, slots_hora, n_slots
    )

    assignments, materias_fuera = extraer_resultado(
        solver, status, assign, prof_session, x_room, unmet, materias_grupo, slots_hora, n_slots
    )

    estado_txt = {
        cp_model.OPTIMAL: "ÓPTIMO",
        cp_model.FEASIBLE: "FACTIBLE",
        cp_model.INFEASIBLE: "INFACTIBLE",
        cp_model.UNKNOWN: "DESCONOCIDO",
        cp_model.MODEL_INVALID: "MODELO_INVÁLIDO",
    }.get(status, str(status))

    horas_requeridas = sum(m.get("H", 0) for ms in prep.values() for m in ms)
    horas_asignadas = len(assignments)

    meta = {
        "estado": estado_txt,
        "optimo": status == cp_model.OPTIMAL,
        "tiempo_segundos": round(solver.WallTime(), 2),
        "limite_segundos": SOLVER_TIME_LIMIT,
        "perfecto": len(materias_fuera) == 0,
        "grupos": len(prep),
        "horas_requeridas": horas_requeridas,
        "horas_asignadas": horas_asignadas,
        "cobertura_pct": round(100 * horas_asignadas / horas_requeridas, 1) if horas_requeridas else 100.0,
    }

    return assignments, materias_fuera, meta


# ──────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────
def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")

    if len(sys.argv) < 3:
        print("Uso: python solver.py <subjects.json> <horario_config.json>")
        sys.exit(1)

    subjects_path = pathlib.Path(sys.argv[1])
    config_path = pathlib.Path(sys.argv[2])
    if not subjects_path.exists() or not config_path.exists():
        print("Archivo no encontrado.")
        sys.exit(1)

    config = json.loads(config_path.read_text(encoding="utf-8"))
    subjects = json.loads(subjects_path.read_text(encoding="utf-8"))

    print("🔎 Construyendo modelo CP-SAT y resolviendo...")
    assignments, materias_fuera, meta = resolver_horario(
        subjects, config["hora_inicio"], config["hora_fin"]
    )

    print(f"📌 Estado del solver: {meta['estado']}")
    print(f"⏱️  Tiempo de resolución: {meta['tiempo_segundos']}s")
    print(f"📊 Cobertura: {meta['cobertura_pct']}% ({meta['horas_asignadas']}/{meta['horas_requeridas']} h)")

    out_dir = pathlib.Path("/tmp/horarios_ortools")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "horario_resultado.json").write_text(
        json.dumps(assignments, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "materias_fuera.json").write_text(
        json.dumps(materias_fuera, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"✅ {len(assignments)} slots asignados.")
    if materias_fuera:
        print(f"⚠️  {len(materias_fuera)} materias con horas sin colocar:")
        for item in materias_fuera:
            print(f"   · {item['grupo']} | {item['materia']} ({item['horas_faltantes']}h) "
                  f"[{item['motivo']}] {item['mensaje']}")
    else:
        print("🎉 Horario perfecto.")


if __name__ == "__main__":
    main()
