"""
main.py – Microservicio FastAPI para generación de horarios (OR-Tools)
=========================================================================
Endpoints:
  POST /generar-horario   →  resuelve el horario con CP-SAT
  GET  /horarios/{job_id} →  consulta un resultado ya generado
  GET  /health            →  ping (sirve también para despertar el servicio)

Formato de respuesta
--------------------
Éxito (200):
  {
    "job_id", "nivel": "ok" | "warning", "mensaje": "texto listo para mostrar",
    "horario": [...], "perfecto": bool,
    "materias_fuera": [{grupo, materia, horas_faltantes, motivo, mensaje}],
    "advertencias":   [{tipo, mensaje, ...}],
    "meta": {estado, optimo, tiempo_segundos, cobertura_pct, ...}
  }

Error (4xx/5xx):
  { "error": "texto listo para mostrar", "codigo": "SIN_SOLUCION", "job_id",
    "detalle": "info técnica corta (opcional)", ...extras }

Códigos: JSON_INVALIDO, PAYLOAD_VACIO, RANGO_INVALIDO, PAYLOAD_ERROR,
         SIN_MATERIAS, SOLVER_ERROR, SIN_SOLUCION, JOB_INVALIDO, JOB_NO_ENCONTRADO
El traceback completo solo queda en los logs, nunca viaja al cliente.
"""

import json
import logging
import re
import shutil
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from common import TMP_DIR
from solver import PROF_PLACEHOLDER, SALON_PLACEHOLDER, norm, resolver_horario

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("horarios")

app = FastAPI(title="Generador de Horarios (OR-Tools)", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # TODO prod: reemplazar por el dominio del front
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

JOB_ID_RE = re.compile(r"^[a-f0-9]{8}$")
JOBS_MAX_EDAD_SEG = 3600


# ──────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────
def error_response(msg: str, status: int, codigo: str, job_id: str | None = None,
                   detalle: str | None = None, **extra) -> JSONResponse:
    return JSONResponse(
        {"error": msg, "codigo": codigo, "job_id": job_id, "detalle": detalle, **extra},
        status_code=status,
    )


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def limpiar_jobs_viejos() -> None:
    """Borra carpetas de jobs con más de 1 h para que el disco no crezca."""
    try:
        limite = time.time() - JOBS_MAX_EDAD_SEG
        for d in TMP_DIR.iterdir():
            if d.is_dir() and JOB_ID_RE.match(d.name) and d.stat().st_mtime < limite:
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        logger.warning("No se pudo limpiar jobs viejos.", exc_info=True)


def _dedup_materias_por_id(items: list[dict], nombre_grupo: str) -> list[dict]:
    """Fusiona materias repetidas (mismo id) del mismo grupo en una sola entrada."""
    vistos: dict[str, dict] = {}
    orden: list[str] = []

    for it in items:
        mid = it["id"]
        if mid not in vistos:
            vistos[mid] = it
            orden.append(mid)
        else:
            logger.warning("⚠️  Materia duplicada '%s' en grupo '%s' — fusionando.", mid, nombre_grupo)
            existente = vistos[mid]
            existente["rooms"] = list(dict.fromkeys(existente["rooms"] + it["rooms"]))
            nombres_existentes = {p["nombre"] for p in existente["profs"]}
            existente["profs"] = existente["profs"] + [
                p for p in it["profs"] if p["nombre"] not in nombres_existentes
            ]
            existente["H"] = max(existente["H"], it["H"])

    return [vistos[mid] for mid in orden]


# ──────────────────────────────────────────────────────────────────────────
# Construcción de subjects (+ advertencias con datos reales)
# ──────────────────────────────────────────────────────────────────────────
def build_subjects(payload: dict) -> tuple[dict, list[dict]]:
    advertencias: list[dict] = []

    def warn(tipo: str, mensaje: str, **extra):
        logger.warning("⚠️  %s", mensaje)
        advertencias.append({"tipo": tipo, "mensaje": mensaje, **extra})

    grupos: list[dict] = payload.get("grupos") or []
    materias: list[dict] = payload.get("materias") or []
    profesores: list[dict] = payload.get("profesores") or []
    salones_globales: list[str] = payload.get("salones") or []

    logger.info(
        "📥 Payload recibido: %d grupos, %d materias, %d profesores, %d salones",
        len(grupos), len(materias), len(profesores), len(salones_globales),
    )

    if not grupos or not materias:
        return {}, advertencias

    # profesores por materia (nombre normalizado: sin acentos ni mayúsculas)
    profs_por_materia: dict[str, list[dict]] = {}
    for prof in profesores:
        nombre = (prof.get("nombre") or "").strip()
        if not nombre:
            continue
        disponibilidad = prof.get("disponibilidad") or []
        for mat in prof.get("materias") or []:
            key = norm(mat)
            if not key:
                continue
            lista = profs_por_materia.setdefault(key, [])
            if all(p["nombre"] != nombre for p in lista):
                lista.append({"nombre": nombre, "disponibilidad": disponibilidad})

    materias_con_grado: dict[int, list[dict]] = {}
    materias_sin_grado: list[dict] = []
    for m in materias:
        g = to_int(m.get("grado"))
        if g is None:
            materias_sin_grado.append(m)
        else:
            materias_con_grado.setdefault(g, []).append(m)

    subjects: dict[str, list[dict]] = {}

    for grupo in grupos:
        nombre_grupo = (grupo.get("nombre") or "").strip()
        if not nombre_grupo:
            continue

        grado_grupo = to_int(grupo.get("grado"))
        if grado_grupo is None:
            warn("grupo_sin_grado",
                 f"El grupo {nombre_grupo} no tiene grado: solo se le asignaron materias sin grado.",
                 grupo=nombre_grupo)
        materias_grupo = (materias_con_grado.get(grado_grupo) or []) + materias_sin_grado

        items = []
        for m in materias_grupo:
            materia_nombre = (m.get("nombre") or "").strip()
            if not materia_nombre:
                continue

            horas_raw = m.get("horas_semana", m.get("horas", m.get("H", 3)))
            horas = to_int(horas_raw)
            if horas is None or horas < 0:
                warn("horas_invalidas",
                     f"La materia '{materia_nombre}' tiene horas inválidas ({horas_raw!r}); se usaron 3.",
                     materia=materia_nombre, grupo=nombre_grupo)
                horas = 3

            rooms = [r.strip() for r in (m.get("salones") or []) if r and r.strip()]
            if not rooms:
                rooms = [s.strip() for s in salones_globales if s and s.strip()]
            if not rooms:
                warn("sin_salon",
                     f"La materia '{materia_nombre}' del grupo {nombre_grupo} no tiene salón disponible.",
                     materia=materia_nombre, grupo=nombre_grupo)
                rooms = [SALON_PLACEHOLDER]

            profs = profs_por_materia.get(norm(materia_nombre), [])
            if not profs:
                warn("sin_profesor",
                     f"La materia '{materia_nombre}' del grupo {nombre_grupo} no tiene profesor asignado.",
                     materia=materia_nombre, grupo=nombre_grupo)
                profs = [{"nombre": PROF_PLACEHOLDER, "disponibilidad": []}]

            items.append({"id": materia_nombre, "H": horas, "rooms": rooms, "profs": profs})

        if items:
            subjects[nombre_grupo] = _dedup_materias_por_id(items, nombre_grupo)
            logger.info("   · Grupo '%s': %d materias construidas.", nombre_grupo, len(subjects[nombre_grupo]))
        else:
            warn("grupo_sin_materias",
                 f"El grupo {nombre_grupo} no tiene materias para su grado y no se programó.",
                 grupo=nombre_grupo)

    return subjects, advertencias


def extraer_rango_horario(payload: dict) -> dict:
    rango = payload.get("rango_horario") or {}
    hora_inicio = rango.get("hora_inicio")
    hora_fin = rango.get("hora_fin")
    if not isinstance(hora_inicio, int) or not isinstance(hora_fin, int):
        raise ValueError("Se requiere 'rango_horario' con 'hora_inicio' y 'hora_fin' como enteros.")
    if not (0 <= hora_inicio < hora_fin <= 24):
        raise ValueError("'hora_inicio' debe ser menor que 'hora_fin' (entre 0 y 24).")
    return {"hora_inicio": hora_inicio, "hora_fin": hora_fin}


def construir_mensaje(horario: list, materias_fuera: list, advertencias: list, meta: dict) -> tuple[str, str]:
    """Devuelve (nivel, mensaje) para mostrar al usuario."""
    grupos = meta.get("grupos", 0)
    if not materias_fuera and not advertencias:
        return "ok", f"Horario generado: {len(horario)} clases para {grupos} grupo(s)."

    partes = []
    if materias_fuera:
        faltan = sum(m.get("horas_faltantes", 0) for m in materias_fuera)
        partes.append(
            f"{len(materias_fuera)} materia(s) quedaron incompletas ({faltan} h sin colocar, "
            f"cobertura {meta.get('cobertura_pct', 0)}%)"
        )
    if advertencias:
        partes.append(f"{len(advertencias)} aviso(s) sobre los datos")
    texto = "Horario generado con observaciones: " + "; ".join(partes) + "."
    if meta.get("estado") == "FACTIBLE":
        texto += " Es la mejor solución encontrada dentro del tiempo límite."
    return "warning", texto


# ──────────────────────────────────────────────────────────────────────────
# Endpoints
# ──────────────────────────────────────────────────────────────────────────
@app.post("/generar-horario")
async def generar_horario(request: Request):
    job_id = str(uuid.uuid4())[:8]
    inicio = time.monotonic()
    logger.info("=" * 60)
    logger.info("🚀 [%s] Nueva petición /generar-horario", job_id)

    try:
        payload = await request.json()
    except Exception:
        logger.error("❌ [%s] JSON inválido en el body.", job_id, exc_info=True)
        return error_response("La petición no trae un JSON válido.", 400, "JSON_INVALIDO", job_id)

    if not payload or not isinstance(payload, dict):
        return error_response("La petición llegó vacía.", 400, "PAYLOAD_VACIO", job_id)

    try:
        rango = extraer_rango_horario(payload)
        logger.info("🕐 [%s] Rango horario: %s a %s", job_id, rango["hora_inicio"], rango["hora_fin"])
    except ValueError as e:
        logger.error("❌ [%s] rango_horario inválido: %s", job_id, e)
        return error_response("El rango de horas es inválido.", 400, "RANGO_INVALIDO", job_id, str(e))

    try:
        subjects, advertencias = build_subjects(payload)
    except Exception as e:
        logger.exception("❌ [%s] Error construyendo subjects", job_id)
        return error_response("No se pudieron procesar los datos enviados.", 500,
                              "PAYLOAD_ERROR", job_id, str(e)[:200])

    if not subjects:
        return error_response(
            "No hay materias que asignar: revisa que los grupos seleccionados tengan materias de su grado.",
            422, "SIN_MATERIAS", job_id, advertencias=advertencias,
        )

    limpiar_jobs_viejos()
    real_job_dir = TMP_DIR / job_id
    real_job_dir.mkdir(parents=True, exist_ok=True)
    (real_job_dir / "subjects.json").write_text(
        json.dumps(subjects, ensure_ascii=False, indent=2), encoding="utf-8")
    (real_job_dir / "horario_config.json").write_text(
        json.dumps(rango, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        logger.info("🧮 [%s] Enviando al solver CP-SAT...", job_id)
        assignments, materias_fuera, meta = await run_in_threadpool(
            resolver_horario, subjects, rango["hora_inicio"], rango["hora_fin"]
        )
        logger.info(
            "✅ [%s] Solver: estado=%s tiempo=%ss slots=%d fuera=%d",
            job_id, meta.get("estado"), meta.get("tiempo_segundos"),
            len(assignments), len(materias_fuera),
        )
    except Exception as e:
        logger.exception("❌ [%s] Excepción dentro del solver", job_id)
        return error_response("El generador falló al resolver el horario.", 500,
                              "SOLVER_ERROR", job_id, str(e)[:200])

    # Sin ninguna clase colocada: no tiene caso guardar algo vacío.
    if not assignments:
        if meta.get("estado") == "INFACTIBLE":
            msg = "El generador no encontró ninguna combinación válida con los datos seleccionados."
        else:
            msg = (f"El generador no encontró solución en {int(meta.get('limite_segundos', 0))} s. "
                   "Intenta con menos grupos a la vez.")
        return error_response(msg, 422, "SIN_SOLUCION", job_id,
                              materias_fuera=materias_fuera, advertencias=advertencias, meta=meta)

    (real_job_dir / "horario_resultado.json").write_text(
        json.dumps(assignments, ensure_ascii=False, indent=2), encoding="utf-8")
    (real_job_dir / "materias_fuera.json").write_text(
        json.dumps(materias_fuera, ensure_ascii=False, indent=2), encoding="utf-8")

    nivel, mensaje = construir_mensaje(assignments, materias_fuera, advertencias, meta)

    logger.info("🏁 [%s] Petición completa en %.2fs (nivel=%s)", job_id, time.monotonic() - inicio, nivel)
    logger.info("=" * 60)

    return {
        "job_id": job_id,
        "nivel": nivel,
        "mensaje": mensaje,
        "horario": assignments,
        "perfecto": meta["perfecto"],
        "materias_fuera": materias_fuera,
        "advertencias": advertencias,
        "meta": meta,
    }


@app.get("/horarios/{job_id}")
async def obtener_horario(job_id: str):
    if not JOB_ID_RE.match(job_id):
        return error_response("El identificador del horario no es válido.", 400, "JOB_INVALIDO", job_id)

    job_dir = TMP_DIR / job_id
    resultado_path = job_dir / "horario_resultado.json"
    fuera_path = job_dir / "materias_fuera.json"

    if not resultado_path.exists():
        return error_response("No se encontró ese horario (pudo expirar).", 404, "JOB_NO_ENCONTRADO", job_id)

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
    import os

    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
