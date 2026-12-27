"""
Monitor de interrupciones LUMA -> alerta via GitHub Issue.

QUE MIDE ESTE SCRIPT
--------------------
El endpoint de MiLUMA devuelve 7 REGIONES operativas (no municipios,
no sectores) con conteos de clientes:

    totalClientsWithoutService          <- todos los que no tienen luz
    totalClientsAffectedByPlannedOutage <- de esos, cuantos son mantenimiento

La resta es lo que nos importa:

    AVERIA REAL = sin servicio - planificados

Un apagon planificado lo anunciaron con semanas de anticipacion.
No es noticia, no mueve a nadie, y si alertas por el te ahogas en ruido.
Un apagon INESPERADO si es un evento.

Este script solo te avisa por averias reales de 50,000 clientes o mas.
"""

import json
import os
import pathlib
import subprocess
import sys
import time
import unicodedata
import urllib.request

# ---------------------------------------------------------------
# CONFIGURACION -- esto es lo unico que editas
# ---------------------------------------------------------------

API_URL = "https://api.miluma.lumapr.com/miluma-outage-api/outage/regionsWithoutService"

# Las 7 regiones de LUMA. Comenta con # las que no te interesen.
# OJO: son regiones operativas, NO municipios. La region "San Juan"
# cubre mucho mas que el municipio de San Juan.
REGIONES_TARGET = [
    "ARECIBO",
    "BAYAMON",
    "CAROLINA",
    "CAGUAS",
    "MAYAGUEZ",
    "PONCE",
    "SAN JUAN",
]

# Solo se avisa por apagones GRANDES: total de clientes con averia real en
# toda la isla. Los pequenos quedan en el dashboard y el historico.
# (clientes para avisar, clientes para dar el nivel por terminado, nombre)
# La distancia entre los dos numeros evita avisos repetidos si el total
# sube y baja cerca de la marca.
NIVELES = [
    (50_000, 40_000, "Apagón mayor"),
    (100_000, 80_000, "Apagón masivo"),
]

# Lecturas seguidas de LUMA para confirmar (evita avisar por un dato erroneo).
LECTURAS_CONFIRMAR = 2

# --- Modo continuo ---
# El cron de GitHub es impuntual: */10 en la practica corre cada 20-45 min.
# Solucion: un solo arranque por hora, y el script se queda vivo revisando.
# 55 min para terminar antes de que el proximo cron lo relance.
DURACION_MIN = 55
INTERVALO_SEG = 120

TIMEOUT = 30
DIR = pathlib.Path(__file__).parent
ARCHIVO_ESTADO = DIR / "estado.json"
ARCHIVO_HISTORICO = DIR / "historico.csv"
ARCHIVO_EVENTO = DIR / "evento.json"

# ---------------------------------------------------------------


def normalizar(texto):
    """MAYUSCULAS sin acentos, para comparar nombres de regiones."""
    texto = unicodedata.normalize("NFKD", str(texto))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.upper().split())


def llamar_api():
    peticion = urllib.request.Request(
        API_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (monitor personal de interrupciones)",
        },
    )
    with urllib.request.urlopen(peticion, timeout=TIMEOUT) as respuesta:
        return json.loads(respuesta.read().decode("utf-8"))


def extraer(data):
    """
    Saca la averia real por region.
    Devuelve: {"SAN JUAN": {"averia": 157, "planificados": 4402, "total": 4559}, ...}
    """
    objetivo = {normalizar(r) for r in REGIONES_TARGET}
    resultado = {}

    for region in data.get("regions", []):
        nombre = normalizar(region.get("name", ""))
        if objetivo and nombre not in objetivo:
            continue

        sin_servicio = int(region.get("totalClientsWithoutService", 0))
        planificados = int(region.get("totalClientsAffectedByPlannedOutage", 0))
        averia = max(0, sin_servicio - planificados)

        resultado[nombre] = {
            "averia": averia,
            "planificados": planificados,
            "total": sin_servicio,
        }

    return resultado


def cargar_estado():
    if not ARCHIVO_ESTADO.exists():
        return {}
    try:
        return json.loads(ARCHIVO_ESTADO.read_text()).get("regiones", {})
    except (json.JSONDecodeError, AttributeError):
        return {}


def guardar_estado(regiones, timestamp):
    ARCHIVO_ESTADO.write_text(
        json.dumps(
            {"timestamp": timestamp, "regiones": regiones},
            indent=2,
            ensure_ascii=False,
        )
    )


def cargar_evento():
    """nivel: 0 = nada, 1 = 50,000 o mas, 2 = 100,000 o mas."""
    base = {"nivel": 0, "suben": 0, "bajan": 0, "timestamp": ""}
    try:
        guardado = json.loads(ARCHIVO_EVENTO.read_text())
        base.update({k: guardado[k] for k in base if k in guardado})
    except (OSError, ValueError, TypeError):
        pass
    return base


def guardar_evento(evento):
    ARCHIVO_EVENTO.write_text(json.dumps(evento, indent=2))


def evaluar_evento(evento, isla, timestamp):
    """
    Decide si hay que avisar. Devuelve (evento nuevo, nivel a avisar o 0).
    Avisa una vez al llegar a cada nivel. No repite un nivel hasta que el
    total baje de su marca de cierre y vuelva a subir.
    """
    if timestamp == evento["timestamp"]:
        return evento, 0  # LUMA no ha publicado data nueva

    nivel = evento["nivel"]
    alcanza = sum(isla >= avisa for avisa, _, _ in NIVELES)
    sostiene = sum(isla >= cierra for _, cierra, _ in NIVELES)
    suben = evento["suben"] + 1 if alcanza > nivel else 0
    bajan = evento["bajan"] + 1 if sostiene < nivel else 0
    avisar = 0
    if suben >= LECTURAS_CONFIRMAR:
        nivel = avisar = alcanza
        suben = 0
    elif bajan >= LECTURAS_CONFIRMAR:
        nivel = sostiene
        bajan = 0
    return {"nivel": nivel, "suben": suben, "bajan": bajan,
            "timestamp": timestamp}, avisar


def guardar_historico(regiones, timestamp):
    """Una linea por corrida. Con esto afinas los umbrales con data real."""
    nuevo = not ARCHIVO_HISTORICO.exists()
    with open(ARCHIVO_HISTORICO, "a") as f:
        if nuevo:
            f.write("timestamp,region,averia_real,planificados,total\n")
        for nombre, d in sorted(regiones.items()):
            f.write(
                f'"{timestamp}","{nombre}",{d["averia"]},'
                f'{d["planificados"]},{d["total"]}\n'
            )


def escribir_salida(clave, valor):
    ruta = os.environ.get("GITHUB_OUTPUT")
    if not ruta:
        print(f"[salida local] {clave}={valor}")
        return
    with open(ruta, "a") as f:
        if "\n" in str(valor):
            f.write(f"{clave}<<FIN\n{valor}\nFIN\n")
        else:
            f.write(f"{clave}={valor}\n")


def sh(cmd, check=False):
    """Corre un comando. Devuelve (codigo, salida)."""
    p = subprocess.run(cmd, cwd=str(DIR), capture_output=True, text=True)
    if check and p.returncode:
        print(f"  ! {' '.join(cmd)} -> {p.stderr.strip()[:200]}")
    return p.returncode, (p.stdout + p.stderr).strip()


def git_guardar():
    """Commitea el estado. Reintenta rebaseando si el push choca."""
    sh(["git", "add", "estado.json", "historico.csv", "evento.json"])
    if sh(["git", "diff", "--staged", "--quiet"])[0] == 0:
        return  # nada cambio
    sh(["git", "commit", "-m", "Actualizar estado [skip ci]"])
    for _ in range(3):
        if sh(["git", "push"])[0] == 0:
            return
        sh(["git", "pull", "--rebase", "origin", "main"])
        time.sleep(2)
    print("  ! no se pudo hacer push")


def abrir_issue(titulo, cuerpo):
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or not os.environ.get("GH_TOKEN"):
        print(f"  [local] Issue que se abriria: {titulo}")
        return True
    cod, out = sh(["gh", "issue", "create", "--title", titulo,
                   "--body", cuerpo, "--repo", repo], check=True)
    print(f"  Issue abierto: {out.splitlines()[-1] if out else 'ok'}" if not cod
          else "  ! fallo el Issue")
    return not cod


def ciclo(anteriores):
    """Una revision. Devuelve el estado nuevo (o el anterior si fallo)."""
    try:
        data = llamar_api()
    except Exception as error:
        print(f"  ! fallo la llamada al API: {error}")
        return anteriores

    timestamp = data.get("timestamp", "sin fecha")
    actuales = extraer(data)

    if not actuales:
        print("  ! no se extrajo ninguna region -- el API pudo cambiar de forma")
        return anteriores

    isla_averia = sum(d["averia"] for d in actuales.values())
    isla_antes = sum(
        anteriores.get(n, actuales[n])["averia"] for n in actuales
    ) if anteriores else isla_averia

    salto_isla = isla_averia - isla_antes
    detalle = "  ".join(
        f"{n[:3]}={actuales[n]['averia']}" for n in sorted(actuales)
    )
    print(f"  {timestamp}  isla={isla_averia:<5} ({salto_isla:+})  {detalle}")

    previo = cargar_evento()
    evento, avisar = evaluar_evento(previo, isla_averia, timestamp)
    if avisar and not avisar_apagon(avisar, actuales, isla_averia, timestamp):
        # No se pudo crear el aviso: se reintenta en la proxima lectura.
        evento = {"nivel": previo["nivel"], "suben": LECTURAS_CONFIRMAR - 1,
                  "bajan": 0, "timestamp": timestamp}

    guardar_evento(evento)
    guardar_estado(actuales, timestamp)
    guardar_historico(actuales, timestamp)
    git_guardar()
    return actuales


def avisar_apagon(nivel, actuales, isla_averia, timestamp):
    nombres = {"BAYAMON": "Bayamón", "MAYAGUEZ": "Mayagüez"}
    # OJO: la regla de Outlook que reenvia al equipo busca en el asunto la
    # frase "clientes sin luz en la isla". Si la cambias, cambia la regla.
    titulo = (f"{NIVELES[nivel - 1][2]}: {isla_averia:,} "
              "clientes sin luz en la isla")
    lineas = [
        f"**Clientes sin servicio por avería en la isla:** {isla_averia:,}",
        "",
        "| Región | Clientes sin servicio por avería |",
        "|---|---:|",
    ]
    for n, d in sorted(actuales.items(), key=lambda x: -x[1]["averia"]):
        lineas.append(f"| {nombres.get(n, n.title())} | {d['averia']:,} |")
    lineas += [
        "",
        f"**Data de LUMA:** {timestamp}. Excluye mantenimiento programado.",
    ]
    print(f"  >> ALERTA: {titulo}")
    return abrir_issue(titulo, "\n".join(lineas))


def main():
    # Una sola pasada:  python monitor.py --once
    una_vez = "--once" in sys.argv

    sh(["git", "config", "user.name", "monitor-bot"])
    sh(["git", "config", "user.email", "monitor-bot@users.noreply.github.com"])

    estado = cargar_estado()
    if una_vez:
        ciclo(estado)
        return

    fin = time.time() + DURACION_MIN * 60
    n = 0
    print(f"Modo continuo: revisando cada {INTERVALO_SEG}s por {DURACION_MIN} min")
    print("-" * 60)

    while time.time() < fin:
        n += 1
        print(f"[{n:>2}]", end="")
        estado = ciclo(estado)
        if time.time() + INTERVALO_SEG >= fin:
            break
        time.sleep(INTERVALO_SEG)

    print("-" * 60)
    print(f"Fin. {n} revisiones. El proximo cron relanza en la hora.")


if __name__ == "__main__":
    main()
