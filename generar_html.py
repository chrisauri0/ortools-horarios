"""
generar_html.py – Genera una vista HTML visual del horario resuelto.
======================================================================
Uso:
    python generar_html.py horario_greedy.json horario_config.json [materias_fuera.json]

Escribe:
    horario_visual.html   (ábrelo directo en el navegador)
"""

import json
import pathlib
import sys

from common import DIAS, build_slots_hora

# Paleta simple para diferenciar materias por color (se repite si hay más
# materias que colores, no pasa nada, solo pierde variedad).
PALETA = [
    "#e3f2fd", "#e8f5e9", "#fff3e0", "#f3e5f5", "#fce4ec",
    "#e0f7fa", "#fff9c4", "#ede7f6", "#e1f5fe", "#f1f8e9",
]


def color_para_materia(materia: str, mapa_colores: dict) -> str:
    if materia not in mapa_colores:
        mapa_colores[materia] = PALETA[len(mapa_colores) % len(PALETA)]
    return mapa_colores[materia]


def generar_html(assignments: list[dict], slots_hora: list[tuple], materias_fuera: list[dict]) -> str:
    grupos = sorted({a["grupo"] for a in assignments})
    mapa_colores: dict[str, str] = {}

    # horario[grupo][dia][slot] = entry
    horario: dict[str, dict[str, dict[int, dict]]] = {
        g: {d: {} for d in DIAS} for g in grupos
    }
    for a in assignments:
        horario[a["grupo"]][a["dia"]][a["slot"]] = a

    bloques_html = []
    for grupo in grupos:
        filas = []
        for slot_idx, (label, _, _) in enumerate(slots_hora):
            celdas = [f'<td class="hora-label">{label}</td>']
            for dia in DIAS:
                entry = horario[grupo][dia].get(slot_idx)
                if entry:
                    color = color_para_materia(entry["materia"], mapa_colores)
                    celdas.append(
                        f'<td class="clase" style="background:{color}">'
                        f'<div class="materia">{entry["materia"]}</div>'
                        f'<div class="detalle">👤 {entry["profesor"]}</div>'
                        f'<div class="detalle">🏫 {entry["salon"]}</div>'
                        f'</td>'
                    )
                else:
                    celdas.append('<td class="vacio">—</td>')
            filas.append(f"<tr>{''.join(celdas)}</tr>")

        encabezado_dias = "".join(f"<th>{d}</th>" for d in DIAS)
        bloques_html.append(f"""
        <div class="grupo-bloque">
            <h2>Grupo: {grupo}</h2>
            <table>
                <thead><tr><th>Hora</th>{encabezado_dias}</tr></thead>
                <tbody>{''.join(filas)}</tbody>
            </table>
        </div>
        """)

    fuera_html = ""
    if materias_fuera:
        filas_fuera = "".join(
            f"<tr><td>{it['grupo']}</td><td>{it['materia']}</td>"
            f"<td>{it['horas_faltantes']}h</td><td>{it.get('motivo','')}</td></tr>"
            for it in materias_fuera
        )
        fuera_html = f"""
        <div class="fuera-bloque">
            <h2>⚠️ Materias con horas sin colocar</h2>
            <table>
                <thead><tr><th>Grupo</th><th>Materia</th><th>Horas faltantes</th><th>Motivo</th></tr></thead>
                <tbody>{filas_fuera}</tbody>
            </table>
        </div>
        """
    else:
        fuera_html = '<div class="perfecto">🎉 Horario perfecto: todas las horas fueron colocadas.</div>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<title>Vista de Horario</title>
<style>
    body {{
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
        background: #f5f5f7;
        margin: 0;
        padding: 24px;
        color: #1a1a1a;
    }}
    h1 {{ text-align: center; margin-bottom: 4px; }}
    .subtitulo {{ text-align: center; color: #666; margin-bottom: 24px; }}
    .grupo-bloque {{
        background: white;
        border-radius: 12px;
        padding: 20px;
        margin-bottom: 32px;
        box-shadow: 0 1px 4px rgba(0,0,0,0.08);
    }}
    .grupo-bloque h2 {{ margin-top: 0; }}
    table {{
        width: 100%;
        border-collapse: collapse;
        font-size: 13px;
    }}
    th, td {{
        border: 1px solid #e0e0e0;
        padding: 8px;
        text-align: center;
        vertical-align: top;
    }}
    th {{ background: #fafafa; font-weight: 600; }}
    .hora-label {{ font-weight: 600; background: #fafafa; white-space: nowrap; }}
    .clase {{ border-radius: 6px; }}
    .materia {{ font-weight: 600; margin-bottom: 4px; }}
    .detalle {{ font-size: 11px; color: #444; }}
    .vacio {{ color: #ccc; }}
    .fuera-bloque {{
        background: #fff3f3;
        border: 1px solid #ffcdd2;
        border-radius: 12px;
        padding: 20px;
        margin-top: 16px;
    }}
    .fuera-bloque table {{ margin-top: 12px; }}
    .fuera-bloque th {{ background: #ffebee; }}
    .perfecto {{
        text-align: center;
        background: #e8f5e9;
        border: 1px solid #a5d6a7;
        border-radius: 12px;
        padding: 20px;
        font-size: 16px;
        font-weight: 600;
    }}
</style>
</head>
<body>
<h1>📅 Vista de Horario Generado</h1>
<p class="subtitulo">{len(grupos)} grupo(s) · Generado con OR-Tools CP-SAT</p>
{''.join(bloques_html)}
{fuera_html}
</body>
</html>
"""


def main():
    if len(sys.argv) < 3:
        print("Uso: python generar_html.py horario_greedy.json horario_config.json [materias_fuera.json]")
        sys.exit(1)

    horario_path = pathlib.Path(sys.argv[1])
    config_path = pathlib.Path(sys.argv[2])
    fuera_path = pathlib.Path(sys.argv[3]) if len(sys.argv) > 3 else None

    assignments = json.loads(horario_path.read_text(encoding="utf-8"))
    config = json.loads(config_path.read_text(encoding="utf-8"))
    slots_hora = build_slots_hora(config["hora_inicio"], config["hora_fin"])

    materias_fuera = []
    if fuera_path and fuera_path.exists():
        materias_fuera = json.loads(fuera_path.read_text(encoding="utf-8"))

    html = generar_html(assignments, slots_hora, materias_fuera)

    out_path = pathlib.Path("horario_visual.html")
    out_path.write_text(html, encoding="utf-8")
    print(f"✅ HTML generado: {out_path.resolve()}")
    print("   Ábrelo directo en tu navegador (doble clic o 'open horario_visual.html').")


if __name__ == "__main__":
    main()