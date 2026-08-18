"""
main.py – Microservicio FastAPI para generación de horarios (OR-Tools)
=========================================================================
Endpoints:
  POST /generar-horario   →  resuelve el horario con CP-SAT
  GET  /horarios/{job_id} →  consulta un resultado ya generado (opcional)
"""

import json
import logging
import pathlib
import time
import traceback
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from common import TMP_DIR
from solver import resolver_horario

# ──────────────────────────────────────────────────────────────────────────
# Configuración de logging
# ──────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("horarios")

app = FastAPI(title="Generador de Horarios (OR-Tools)", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _dedup_materias_por_id(items: list[dict], nombre_grupo: str) -> list[dict]:
    """
    Si la misma materia (por id) aparece más de una vez para el mismo grupo
    (dato duplicado en el payload), las fusiona en una sola entrada en vez
    de dejar 2 objetos con el mismo id compitiendo en el modelo del solver
    — eso es lo que puede romper las llaves de room_choice/prof_choice.
    """
    vistos: dict[str, dict] = {}
    orden: list[str] = []

    for it in items:
        mid = it["id"]
        if mid not in vistos:
            vistos[mid] = it
            orden.append(mid)
        else:
            logger.warning(
                "⚠️  Materia duplicada '%s' en grupo '%s' — fusionando salones/profesores.",
                mid, nombre_grupo,
            )
            existente = vistos[mid]
            existente["rooms"] = list(dict.fromkeys(existente["rooms"] + it["rooms"]))
            nombres_existentes = {p["nombre"] for p in existente["profs"]}
            existente["profs"] = existente["profs"] + [
                p for p in it["profs"] if p["nombre"] not in nombres_existentes
            ]
            existente["H"] = max(existente["H"], it["H"])

    return [vistos[mid] for mid in orden]

def build_subjects(payload: dict) -> dict:
    grupos: list[dict] = payload.get("grupos") or []
    materias: list[dict] = payload.get("materias") or []
    profesores: list[dict] = payload.get("profesores") or []
    salones_globales: list[str] = payload.get("salones") or []

    logger.info(
        "📥 Payload recibido: %d grupos, %d materias, %d profesores, %d salones",
        len(grupos), len(materias), len(profesores), len(salones_globales),
    )

    if not grupos or not materias:
        logger.warning("⚠️  Payload sin 'grupos' o sin 'materias' — no se puede construir subjects.")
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
                logger.warning(
                    "⚠️  Materia '%s' (grupo %s) sin profesor real asignado — usando placeholder.",
                    materia_nombre, nombre_grupo,
                )
                profs = [{"nombre": "Profesor por definir", "disponibilidad": []}]

            items.append({
                "id": materia_nombre,
                "H": horas,
                "rooms": rooms,
                "profs": profs,
            })
        if items:
            items = _dedup_materias_por_id(items, nombre_grupo)
            subjects[nombre_grupo] = items
            logger.info("   · Grupo '%s': %d materias construidas.", nombre_grupo, len(items))
        else:
            logger.warning("⚠️  Grupo '%s' quedó sin materias aplicables.", nombre_grupo)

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
    job_id = str(uuid.uuid4())[:8]  # id corto solo para rastrear en logs
    inicio = time.monotonic()
    logger.info("=" * 60)
    logger.info("🚀 [%s] Nueva petición /generar-horario", job_id)

    try:
        payload = await request.json()
    except Exception:
        logger.error("❌ [%s] JSON inválido en el body.", job_id, exc_info=True)
        return JSONResponse({"error": "JSON inválido en el body."}, status_code=400)

    if not payload:
        logger.warning("⚠️  [%s] Payload vacío.", job_id)
        return JSONResponse({"error": "Payload vacío."}, status_code=400)

    try:
        rango = extraer_rango_horario(payload)
        logger.info("🕐 [%s] Rango horario: %s a %s", job_id, rango["hora_inicio"], rango["hora_fin"])
    except ValueError as e:
        logger.error("❌ [%s] rango_horario inválido: %s", job_id, e)
        return JSONResponse({"error": "rango_horario inválido", "details": str(e)}, status_code=400)

    try:
        subjects = build_subjects(payload)
    except Exception:
        logger.error("❌ [%s] Error construyendo subjects desde el payload.", job_id, exc_info=True)
        return JSONResponse(
            {"error": "Error interno al procesar el payload.", "details": traceback.format_exc()},
            status_code=500,
        )

    if not subjects:
        logger.warning("⚠️  [%s] subjects vacío tras build_subjects — payload insuficiente.", job_id)
        return JSONResponse(
            {
                "error": "Payload inválido o vacío.",
                "details": "Se requieren 'grupos' y 'materias' en el body.",
            },
            status_code=400,
        )

    real_job_dir = TMP_DIR / job_id
    real_job_dir.mkdir(parents=True, exist_ok=True)

    (real_job_dir / "subjects.json").write_text(
        json.dumps(subjects, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (real_job_dir / "horario_config.json").write_text(
        json.dumps(rango, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info("💾 [%s] subjects.json y horario_config.json guardados en %s", job_id, real_job_dir)

    try:
        logger.info("🧮 [%s] Enviando al solver CP-SAT...", job_id)
        assignments, materias_fuera, meta = await run_in_threadpool(
            resolver_horario, subjects, rango["hora_inicio"], rango["hora_fin"]
        )
        logger.info(
            "✅ [%s] Solver terminó: estado=%s tiempo=%ss slots=%d fuera=%d",
            job_id, meta.get("estado"), meta.get("tiempo_segundos"),
            len(assignments), len(materias_fuera),
        )
    except Exception:
        logger.error("❌ [%s] EXCEPCIÓN dentro del solver:\n%s", job_id, traceback.format_exc())
        return JSONResponse(
            {"error": "Error al resolver el horario.", "details": traceback.format_exc()},
            status_code=500,
        )

    (real_job_dir / "horario_resultado.json").write_text(
        json.dumps(assignments, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (real_job_dir / "materias_fuera.json").write_text(
        json.dumps(materias_fuera, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    duracion = time.monotonic() - inicio
    logger.info("🏁 [%s] Petición completa en %.2fs", job_id, duracion)
    logger.info("=" * 60)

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
        logger.warning("⚠️  job_id '%s' no encontrado.", job_id)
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


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)