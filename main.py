"""
main.py – Microservicio FastAPI para generación de horarios (OR-Tools)
=========================================================================
Endpoints:
  POST /generar-horario   →  resuelve el horario con CP-SAT
  GET  /horarios/{job_id} →  consulta un resultado ya generado (opcional)
"""

import json
import pathlib
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from common import TMP_DIR
from solver import resolver_horario

app = FastAPI(title="Generador de Horarios (OR-Tools)", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,  # sin cookies -> más seguro combinado con "*"
    allow_methods=["*"],
    allow_headers=["*"],
)


def build_subjects(payload: dict) -> dict:
    """
    Misma lógica de transformación que ya usabas: payload del frontend
    (grupos, materias, profesores, salones) -> formato SUBJECTS.
    """
    grupos: list[dict] = payload.get("grupos") or []
    materias: list[dict] = payload.get("materias") or []
    profesores: list[dict] = payload.get("profesores") or []
    salones_globales: list[str] = payload.get("salones") or []

    if not grupos or not materias:
        return {}

    profs_por_materia: dict[str, list[dict]] = {}
    for prof in profesores:
        nombre = (prof.get("nombre") or "").strip()
        if not nombre:
            continue
        disponibilidad = prof.get("disponibilidad") or []
        for mat in prof.get("materias") or []:
            key = mat.strip().lower()
            if not key:
                continue
            profs_por_materia.setdefault(key, []).append({
                "nombre": nombre,
                "disponibilidad": disponibilidad,
            })

    materias_con_grado: dict[int, list[dict]] = {}
    materias_sin_grado: list[dict] = []
    for m in materias:
        g = m.get("grado")
        if g is None:
            materias_sin_grado.append(m)
        else:
            materias_con_grado.setdefault(g, []).append(m)

    subjects: dict[str, list[dict]] = {}

    for grupo in grupos:
        nombre_grupo = (grupo.get("nombre") or "").strip()
        if not nombre_grupo:
            continue

        grado_grupo = grupo.get("grado")
        materias_grupo = (materias_con_grado.get(grado_grupo) or []) + materias_sin_grado

        items = []
        for m in materias_grupo:
            materia_nombre = (m.get("nombre") or "").strip()
            if not materia_nombre:
                continue

            horas = m.get("horas_semana", m.get("horas", m.get("H", 3)))
            try:
                horas = int(horas)
            except Exception:
                horas = 3

            rooms = [r.strip() for r in (m.get("salones") or []) if r and r.strip()]
            if not rooms:
                rooms = [s.strip() for s in salones_globales if s and s.strip()]
            if not rooms:
                rooms = ["Salon por definir"]

            profs = profs_por_materia.get(materia_nombre.lower(), [])
            if not profs:
                profs = [{"nombre": "Profesor por definir", "disponibilidad": []}]

            items.append({
                "id": materia_nombre,
                "H": horas,
                "rooms": rooms,
                "profs": profs,
            })

        if items:
            subjects[nombre_grupo] = items

    return subjects


def extraer_rango_horario(payload: dict) -> dict:
    rango = payload.get("rango_horario") or {}
    hora_inicio = rango.get("hora_inicio")
    hora_fin = rango.get("hora_fin")
    if not isinstance(hora_inicio, int) or not isinstance(hora_fin, int):
        raise ValueError("Se requiere 'rango_horario' con 'hora_inicio' y 'hora_fin' como enteros.")
    return {"hora_inicio": hora_inicio, "hora_fin": hora_fin}


@app.post("/generar-horario")
async def generar_horario(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON inválido en el body."}, status_code=400)

    if not payload:
        return JSONResponse({"error": "Payload vacío."}, status_code=400)

    try:
        rango = extraer_rango_horario(payload)
    except ValueError as e:
        return JSONResponse({"error": "rango_horario inválido", "details": str(e)}, status_code=400)

    subjects = build_subjects(payload)
    if not subjects:
        return JSONResponse(
            {
                "error": "Payload inválido o vacío.",
                "details": "Se requieren 'grupos' y 'materias' en el body.",
            },
            status_code=400,
        )

    # Directorio único por request -> nunca se pisa con otra petición concurrente
    job_id = str(uuid.uuid4())
    job_dir = TMP_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    (job_dir / "subjects.json").write_text(
        json.dumps(subjects, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (job_dir / "horario_config.json").write_text(
        json.dumps(rango, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # CP-SAT es CPU-bound y bloqueante -> lo corremos en threadpool para no
    # congelar el event loop de FastAPI mientras resuelve.
    try:
        assignments, materias_fuera, meta = await run_in_threadpool(
            resolver_horario, subjects, rango["hora_inicio"], rango["hora_fin"]
        )
    except Exception as e:
        return JSONResponse(
            {"error": "Error al resolver el horario.", "details": str(e)},
            status_code=500,
        )

    (job_dir / "horario_resultado.json").write_text(
        json.dumps(assignments, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (job_dir / "materias_fuera.json").write_text(
        json.dumps(materias_fuera, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return {
        "job_id": job_id,
        "horario": assignments,
        "perfecto": meta["perfecto"],
        "materias_fuera": materias_fuera,
        "meta": meta,
    }


@app.get("/horarios/{job_id}")
async def obtener_horario(job_id: str):
    job_dir = TMP_DIR / job_id
    resultado_path = job_dir / "horario_resultado.json"
    fuera_path = job_dir / "materias_fuera.json"

    if not resultado_path.exists():
        return JSONResponse({"error": "job_id no encontrado."}, status_code=404)

    horario = json.loads(resultado_path.read_text(encoding="utf-8"))
    materias_fuera = (
        json.loads(fuera_path.read_text(encoding="utf-8")) if fuera_path.exists() else []
    )

    return {
        "job_id": job_id,
        "horario": horario,
        "materias_fuera": materias_fuera,
        "perfecto": len(materias_fuera) == 0,
    }


if __name__ == "__main__":
    import uvicorn
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)