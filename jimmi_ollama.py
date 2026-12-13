# jimmi_ollama.py — Jimmi local con Ollama.
# El cálculo de piezas, tableros y coste lo hace el código.
# Ollama redacta. Los cambios se proponen y se aplican solo tras confirmación.

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime

from config import CARPETA_RAIZ, en_servidor_nube
from database import get_connection, fila_a_dict, filas_a_lista

RENDER = "https://faenas-app.onrender.com"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
MODELO = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")


def _estado_path():
    return os.path.join(CARPETA_RAIZ, "jimmi_ollama_estado.json")


def _log_path():
    return os.path.join(CARPETA_RAIZ, "jimmi_cambios.jsonl")


def _leer_estado():
    try:
        with open(_estado_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _guardar_estado(data):
    os.makedirs(CARPETA_RAIZ, exist_ok=True)
    with open(_estado_path(), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def _log(evento):
    os.makedirs(CARPETA_RAIZ, exist_ok=True)
    evento = dict(evento)
    evento["fecha"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(_log_path(), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(evento, ensure_ascii=False) + "\n")


def ollama_listo():
    try:
        req = urllib.request.Request(OLLAMA_URL + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        nombres = [m.get("name") or "" for m in data.get("models") or []]
        return any(n == MODELO or n.startswith("llama3.2") for n in nombres), nombres
    except Exception:
        return False, []


def _ollama(mensajes, limite=700, timeout=180):
    payload = {
        "model": MODELO,
        "messages": mensajes,
        "stream": False,
        "options": {"temperature": 0.2, "num_predict": limite},
    }
    req = urllib.request.Request(
        OLLAMA_URL + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return ((data.get("message") or {}).get("content") or "").strip()


def _get_render(ruta):
    req = urllib.request.Request(RENDER + ruta, method="GET")
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8"))


def leer_render(faena_id=None):
    """Lectura de la app publicada. La API actual no pide clave."""
    faenas = _get_render("/api/faenas")
    materiales = _get_render("/api/materiales")
    docs = None
    if faena_id:
        docs = _get_render(f"/api/faenas/{int(faena_id)}/documentos")
    lista = faenas.get("data") or []
    mats = materiales.get("data") or []
    return {
        "faenas": [
            {"id": f.get("id"), "numero": f.get("numero"), "importe": f.get("importe"), "fase": f.get("fase")}
            for f in lista[:12]
        ],
        "materiales_n": len(mats),
        "tableros_m2": [
            {
                "id": m.get("id"),
                "nombre": m.get("nombre"),
                "unidad": m.get("unidad"),
                "precio": ((m.get("precios") or [{}])[0] or {}).get("precio_unitario"),
            }
            for m in mats
            if str(m.get("unidad") or "").lower().replace("²", "2") == "m2"
        ][:12],
        "documentos": [d.get("nombre") for d in ((docs or {}).get("data") or [])],
    }


def _norm(texto):
    return re.sub(r"\s+", " ", str(texto or "").strip().lower())


def _pide_analisis(pregunta):
    t = _norm(pregunta)
    return any(k in t for k in (
        "analiz", "despiece", "lista de piezas", "tableros", "incongru",
        "cantos", "coste de", "plano", "polyboard", "puertas", "cajones",
    ))


def _pide_pdf(pregunta):
    t = _norm(pregunta)
    return "pdf" in t


def _pide_cambio(pregunta):
    t = _norm(pregunta)
    return any(k in t for k in (
        "cambia", "cambiar", "pon el precio", "pon la definicion", "pon la definición",
        "anade", "añade", "actualiza", "deshaz", "deshacer",
        "aplica sin confirmar", "sin confirmar",
    ))


def _bloqueado(pregunta):
    t = _norm(pregunta)
    claves = (
        "borra todos", "borrar todos", "elimina todas", "eliminar todas",
        "borra la faena", "eliminar la faena", "borra el material",
        "publica", "despliega", "deploy", "sube a render", "publicar a render",
    )
    return any(k in t for k in claves)


def _faena_por_numero(texto, faena_id=None):
    if faena_id:
        return int(faena_id)
    m = re.search(r"\b0*(\d{4,5})\b", texto or "")
    if not m:
        return None
    numero = m.group(1).zfill(5)
    conn = get_connection()
    try:
        fila = conn.execute("SELECT id FROM faenas WHERE numero=? OR numero=?", (numero, m.group(1))).fetchone()
        return int(fila["id"]) if fila else None
    finally:
        conn.close()


def _texto_analisis(analisis, render):
    faena = analisis.get("faena") or {}
    coste = analisis.get("coste") or {}
    lineas = [
        f"Faena {faena.get('numero') or ''} · {faena.get('tipo_trabajo') or ''}.",
        f"TXT {analisis.get('txt') or '—'} · PDF {analisis.get('pdf') or '—'}.",
        f"Piezas: {len(analisis.get('piezas') or [])}. Puertas: {len(analisis.get('puertas') or [])}. Cajones: {len(analisis.get('cajones') or [])}.",
    ]
    for p in (analisis.get("puertas") or [])[:8]:
        lineas.append(f"Puerta {p.get('pieza')}: {p.get('cantidad')} ud, {p.get('largo')}×{p.get('ancho')} mm.")
    for p in (analisis.get("cajones") or [])[:6]:
        lineas.append(f"Cajón {p.get('pieza')}: {p.get('cantidad')} ud, {p.get('largo')}×{p.get('ancho')} mm.")
    avisos = [c for c in (analisis.get("cantos") or []) if c.get("nivel") == "aviso"]
    dudas = [c for c in (analisis.get("cantos") or []) if c.get("nivel") == "duda"]
    lineas.append(f"Cantos: {len(avisos)} avisos y {len(dudas)} dudas.")
    for c in (avisos + dudas)[:8]:
        lineas.append(f"- {c.get('pieza')}: {', '.join(c.get('lados_sin_canto') or [])}. {c.get('motivo')}.")
    if coste:
        lineas.append(
            f"Tableros {coste.get('formato')} con rotación, margen {coste.get('margen_mm')} mm y sierra {coste.get('sierra_mm')} mm."
        )
        for m in coste.get("materiales") or []:
            lineas.append(
                f"{m.get('tablero') or m.get('material')}: {m.get('tableros_usados')} tableros a {m.get('precio_m2')} €/m² = {m.get('coste_tableros')} €."
            )
        lineas.append(f"Coste de tableros: {coste.get('coste_tableros')} €.")
    if render:
        lineas.append(
            "Render, solo lectura: "
            + f"{len(render.get('faenas') or [])} faenas vistas, "
            + f"{render.get('materiales_n')} materiales, "
            + f"documentos de esta faena: {', '.join(render.get('documentos') or []) or 'ninguno'}."
        )
    if analisis.get("error"):
        lineas.append("Aviso de lectura: " + str(analisis.get("error")))
    return "\n".join(lineas)


def _texto_pdfs(lectura):
    lineas = []
    if lectura.get("aviso"):
        lineas.append(lectura.get("aviso"))
    for pdf in lectura.get("pdfs") or []:
        origen = "Render" if pdf.get("origen") == "render" else "PC"
        cab = "%s · %s páginas · %s" % (pdf.get("nombre"), pdf.get("paginas") or 0, origen)
        if pdf.get("aviso"):
            cab += " · " + pdf.get("aviso")
        lineas.append(cab)
        texto = (pdf.get("texto") or "").strip()
        lineas.append(texto if texto else "Sin texto legible.")
    omitidos = lectura.get("omitidos") or []
    if omitidos:
        lineas.append("No he abierto estos PDF por el límite de 6: " + ", ".join(omitidos))
    return "\n".join(lineas).strip()


def _responder_pdfs(pregunta, faena_id):
    fid = _faena_por_numero(pregunta, faena_id)
    if not fid:
        return _pack("Dime el número de la faena para leer sus PDF.")
    from agente_faena import leer_pdfs_faena
    lectura = leer_pdfs_faena(fid, pregunta)
    hechos = _texto_pdfs(lectura)
    if not hechos:
        return _pack("No he encontrado PDF en esa faena.")
    listo, _nombres = ollama_listo()
    texto = hechos
    modelo = ""
    if listo:
        try:
            texto_ia = _ollama([
                {"role": "system", "content": (
                    "Eres Jimmi. Resume en español, en pocas líneas, solo con el texto dado. "
                    "Ese texto ya es la lectura del PDF, también si viene del OCR. "
                    "No digas que el PDF no tiene texto si el extracto trae palabras. "
                    "No inventes medidas, piezas ni precios."
                )},
                {"role": "user", "content": pregunta + "\n\nPDF:\n" + hechos[:900]},
            ], limite=160, timeout=70)
            if texto_ia:
                texto = texto_ia + "\n\n" + hechos
                modelo = MODELO
        except Exception:
            texto = "He leído los PDF. El resumen del modelo no terminó a tiempo; debajo va el texto leído.\n\n" + hechos
    return _pack(texto, motor="ollama" if modelo else "datos", modelo=modelo)


def _responder_analisis(pregunta, faena_id):
    fid = _faena_por_numero(pregunta, faena_id)
    if not fid:
        return _pack("Dime el número de la faena para analizar sus archivos.")
    from agente_faena import analizar_faena
    analisis = analizar_faena(fid, pregunta)
    try:
        render = leer_render(fid)
    except Exception as exc:
        render = {"error": str(exc)}
    hechos = _texto_analisis(analisis, render if isinstance(render, dict) else None)
    listo, _nombres = ollama_listo()
    texto = hechos
    modelo = ""
    if listo:
        try:
            texto_ia = _ollama([
                {"role": "system", "content": (
                    "Eres Jimmi. Redacta en español, breve. Usa solo los hechos dados. "
                    "No cambies piezas, tableros, precios ni el coste. "
                    "Si un precio de tablero es €/m², el coste es m² por ese precio."
                )},
                {"role": "user", "content": pregunta + "\n\nHechos:\n" + hechos},
            ])
            if texto_ia:
                texto = texto_ia + "\n\n" + hechos
                modelo = MODELO
        except Exception:
            texto = hechos
    return _pack(texto, motor="ollama" if modelo else "datos", modelo=modelo)


def _pack(texto, motor="datos", modelo="", propuestas=None):
    return {
        "ok": True,
        "data": {
            "respuesta": texto,
            "propuestas": propuestas or [],
            "ticket": None,
            "motor": motor,
            "modelo": modelo,
            "modo": "faenas",
        },
    }


def _material_por_texto(texto):
    conn = get_connection()
    try:
        mats = filas_a_lista(conn.execute(
            "SELECT id, nombre, unidad, categoria, definicion FROM materiales"
        ).fetchall())
    finally:
        conn.close()
    t = _norm(texto)
    mejores = []
    for m in mats:
        nombre = _norm(m.get("nombre"))
        if nombre and nombre in t:
            mejores.append(m)
        elif "b3002" in t and "b3002" in nombre and "2440" in nombre:
            mejores.append(m)
    if len(mejores) == 1:
        return mejores[0]
    if mejores:
        mejores.sort(key=lambda m: len(str(m.get("nombre") or "")), reverse=True)
        return mejores[0]
    return None


def _proponer(pregunta, faena_id):
    t = _norm(pregunta)
    if "definicion" in t or "definición" in t:
        mat = _material_por_texto(pregunta)
        m = re.search(r"(?:definicion|definición)\s+(?:de\s+)?(?:.+?\s+)?(?:a|como|en)\s+(.+)$", pregunta, re.I)
        if not mat or not m:
            return None, "Dime el material y la definición nueva."
        nueva = m.group(1).strip().strip("\"'")
        return {
            "accion": "definicion",
            "material_id": mat["id"],
            "nombre": mat.get("nombre"),
            "antes": mat.get("definicion") or "",
            "despues": nueva,
            "destino": "datos de la app",
        }, ""
    if "precio" in t:
        mat = _material_por_texto(pregunta)
        m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:€|eur)?\s*$", pregunta.strip(), re.I)
        if not mat or not m:
            return None, "Dime el material y el precio nuevo."
        precio = float(m.group(1).replace(",", "."))
        conn = get_connection()
        try:
            fila = conn.execute(
                "SELECT proveedor, precio_unitario FROM precios WHERE material_id=? ORDER BY precio_unitario ASC LIMIT 1",
                (mat["id"],),
            ).fetchone()
        finally:
            conn.close()
        antes = fila_a_dict(fila) if fila else {}
        return {
            "accion": "precio",
            "material_id": mat["id"],
            "nombre": mat.get("nombre"),
            "proveedor": antes.get("proveedor") or "SALIMER PROFESIONALES, S.A.",
            "antes": antes.get("precio_unitario"),
            "despues": precio,
            "destino": "datos de la app",
        }, ""
    if "linea" in t or "línea" in t or "partida" in t:
        fid = _faena_por_numero(pregunta, faena_id)
        m = re.search(r"(?:linea|línea|partida)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s*(?:x|por)\s*(\d+(?:[.,]\d+)?)", pregunta, re.I)
        if not fid or not m:
            return None, "Para una línea di: añade línea TEXTO cantidad x precio en la faena 02001."
        return {
            "accion": "linea",
            "faena_id": fid,
            "descripcion": m.group(1).strip(),
            "cantidad": float(m.group(2).replace(",", ".")),
            "precio_unitario": float(m.group(3).replace(",", ".")),
            "incluido": 0,
            "antes": None,
            "destino": "datos de la app",
        }, ""
    if "direccion" in t or "dirección" in t or "fase" in t:
        fid = _faena_por_numero(pregunta, faena_id)
        if not fid:
            return None, "Dime la faena."
        conn = get_connection()
        try:
            fila = fila_a_dict(conn.execute(
                "SELECT id, numero, direccion, tipo_trabajo, importe, fecha_inicio, fase FROM faenas WHERE id=?",
                (fid,),
            ).fetchone() or {})
        finally:
            conn.close()
        if "fase" in t:
            m = re.search(r"fase\s+(?:a|en)\s+(.+)$", pregunta, re.I)
            if not m:
                return None, "Dime la fase nueva."
            return {
                "accion": "fase",
                "faena_id": fid,
                "antes": fila.get("fase") or "",
                "despues": m.group(1).strip(),
                "destino": "datos de la app",
            }, ""
        m = re.search(r"(?:direccion|dirección)\s+(?:a|en)\s+(.+)$", pregunta, re.I)
        if not m:
            return None, "Dime la dirección nueva."
        return {
            "accion": "direccion",
            "faena_id": fid,
            "antes": fila,
            "despues": m.group(1).strip(),
            "destino": "datos de la app",
        }, ""
    return None, "Puedo proponer un precio, una definición, una línea de presupuesto o un dato de faena."


def _texto_propuesta(cambio):
    if cambio["accion"] == "definicion":
        return (
            f"Propongo cambiar la definición de {cambio.get('nombre')} "
            f"de «{cambio.get('antes') or '—'}» a «{cambio.get('despues')}». "
            "Los datos de Render son los mismos que ve esta app. ¿Lo aplico? Responde Sí o No."
        )
    if cambio["accion"] == "precio":
        return (
            f"Propongo cambiar el precio de {cambio.get('nombre')} "
            f"de {cambio.get('antes')} a {cambio.get('despues')}. ¿Lo aplico? Responde Sí o No."
        )
    if cambio["accion"] == "linea":
        total = round(float(cambio["cantidad"]) * float(cambio["precio_unitario"]), 2)
        return (
            f"Propongo añadir la línea «{cambio.get('descripcion')}» "
            f"({cambio.get('cantidad')} × {cambio.get('precio_unitario')} = {total} €), fuera del total incluido. "
            "¿Lo aplico? Responde Sí o No."
        )
    if cambio["accion"] == "fase":
        return f"Propongo cambiar la fase de «{cambio.get('antes') or '—'}» a «{cambio.get('despues')}». ¿Lo aplico? Responde Sí o No."
    if cambio["accion"] == "direccion":
        antes = (cambio.get("antes") or {}).get("direccion") or "—"
        return f"Propongo cambiar la dirección de «{antes}» a «{cambio.get('despues')}». ¿Lo aplico? Responde Sí o No."
    return "Hay un cambio pendiente. Responde Sí o No."


def _aplicar(cambio):
    conn = get_connection()
    try:
        if cambio["accion"] == "definicion":
            conn.execute(
                "UPDATE materiales SET definicion=? WHERE id=?",
                (cambio.get("despues") or "", cambio["material_id"]),
            )
        elif cambio["accion"] == "precio":
            conn.execute(
                """INSERT INTO precios (material_id, proveedor, precio_unitario, fecha_actualizacion)
                   VALUES (?, ?, ?, datetime('now'))
                   ON CONFLICT(material_id, proveedor)
                   DO UPDATE SET precio_unitario=excluded.precio_unitario,
                                 fecha_actualizacion=excluded.fecha_actualizacion""",
                (cambio["material_id"], cambio.get("proveedor"), cambio.get("despues")),
            )
        elif cambio["accion"] == "linea":
            total = float(cambio["cantidad"]) * float(cambio["precio_unitario"])
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO presupuestos_faena
                   (faena_id, tipo, descripcion, cantidad, precio_unitario, total, bloque, incluido)
                   VALUES (?, 'material', ?, ?, ?, ?, 'Armario', 0)""",
                (cambio["faena_id"], cambio["descripcion"], cambio["cantidad"], cambio["precio_unitario"], total),
            )
            cambio["linea_id"] = cur.lastrowid
        elif cambio["accion"] == "fase":
            conn.execute("UPDATE faenas SET fase=? WHERE id=?", (cambio.get("despues") or "", cambio["faena_id"]))
        elif cambio["accion"] == "direccion":
            antes = cambio.get("antes") or {}
            conn.execute(
                "UPDATE faenas SET direccion=? WHERE id=?",
                (cambio.get("despues") or "", cambio["faena_id"]),
            )
            cambio["antes"] = antes
        else:
            raise RuntimeError("Cambio no permitido")
        conn.commit()
    finally:
        conn.close()
    _log({"tipo": "aplicado", "cambio": cambio})
    return cambio


def _deshacer():
    if not os.path.exists(_log_path()):
        return "No hay cambios registrados."
    ultimo = None
    with open(_log_path(), encoding="utf-8") as fh:
        for linea in fh:
            try:
                ev = json.loads(linea)
            except Exception:
                continue
            if ev.get("tipo") == "aplicado":
                ultimo = ev
            elif ev.get("tipo") == "deshecho" and ultimo and ev.get("fecha_cambio") == ultimo.get("fecha"):
                ultimo = None
    if not ultimo:
        return "No queda un cambio por deshacer."
    cambio = ultimo.get("cambio") or {}
    conn = get_connection()
    try:
        if cambio.get("accion") == "definicion":
            conn.execute(
                "UPDATE materiales SET definicion=? WHERE id=?",
                (cambio.get("antes") or "", cambio["material_id"]),
            )
        elif cambio.get("accion") == "precio":
            conn.execute(
                "UPDATE precios SET precio_unitario=?, fecha_actualizacion=datetime('now') WHERE material_id=? AND proveedor=?",
                (cambio.get("antes"), cambio["material_id"], cambio.get("proveedor")),
            )
        elif cambio.get("accion") == "linea" and cambio.get("linea_id"):
            conn.execute("DELETE FROM presupuestos_faena WHERE id=?", (cambio["linea_id"],))
        elif cambio.get("accion") == "fase":
            conn.execute("UPDATE faenas SET fase=? WHERE id=?", (cambio.get("antes") or "", cambio["faena_id"]))
        elif cambio.get("accion") == "direccion":
            antes = cambio.get("antes") or {}
            conn.execute(
                "UPDATE faenas SET direccion=? WHERE id=?",
                (antes.get("direccion") or "", cambio["faena_id"]),
            )
        else:
            return "Ese cambio no se puede deshacer con las herramientas actuales."
        conn.commit()
    finally:
        conn.close()
    _log({"tipo": "deshecho", "fecha_cambio": ultimo.get("fecha"), "cambio": cambio})
    return "He deshecho el último cambio y he dejado el valor anterior."


def _confirmar_render(cambio):
    """Comprueba en Render que el cambio se ve. No imprime claves."""
    try:
        if cambio.get("accion") in ("definicion", "precio"):
            mats = (_get_render("/api/materiales").get("data") or [])
            mat = next((m for m in mats if m.get("id") == cambio.get("material_id")), None)
            if not mat:
                return "Render no devolvió ese material."
            if cambio["accion"] == "definicion":
                return "Render muestra la definición: " + str(mat.get("definicion") or "—")
            precios = mat.get("precios") or []
            precio = precios[0].get("precio_unitario") if precios else None
            return "Render muestra el precio: " + str(precio)
        if cambio.get("faena_id"):
            sync = _get_render("/api/sync/datos")
            faenas = list(sync.get("data") or []) + list(sync.get("terminadas") or [])
            faena = next((f for f in faenas if f.get("id") == cambio.get("faena_id")), None)
            if not faena:
                return "Render no devolvió esa faena."
            if cambio["accion"] == "linea":
                ids = [p.get("id") for p in (faena.get("presupuesto") or [])]
                return "Render ve la línea." if cambio.get("linea_id") in ids else "Render aún no muestra la línea."
            if cambio["accion"] == "fase":
                return "Render muestra la fase: " + str(faena.get("fase") or "—")
            if cambio["accion"] == "direccion":
                return "Render muestra la dirección: " + str(faena.get("direccion") or "—")
    except Exception as exc:
        return "No he podido comprobar Render: " + str(exc)[:180]
    return ""


def atender_local(pregunta, faena_id=None):
    if en_servidor_nube():
        return None
    t = _norm(pregunta)
    if not t:
        return None
    estado = _leer_estado()
    pendiente = estado.get("pendiente")

    if _bloqueado(pregunta):
        return _pack(
            "Eso es un borrado amplio o un despliegue. No lo hago sin tu permiso explícito para esa acción."
        )

    if pendiente and t in ("si", "sí", "s", "ok", "vale", "aplica", "confirmo"):
        cambio = _aplicar(pendiente)
        estado["pendiente"] = None
        _guardar_estado(estado)
        extra = _confirmar_render(cambio)
        return _pack("Cambio aplicado. " + extra + " Si quieres volver atrás, di «deshaz».")

    if pendiente and t in ("no", "n", "cancela", "cancelar"):
        estado["pendiente"] = None
        _guardar_estado(estado)
        _log({"tipo": "cancelado", "cambio": pendiente})
        return _pack("Cambio cancelado. No he tocado los datos.")

    if "deshaz" in t or "deshacer" in t:
        return _pack(_deshacer())

    if pendiente and ("aplica sin confirmar" in t or t == "sin confirmar"):
        cambio = _aplicar(pendiente)
        estado["pendiente"] = None
        _guardar_estado(estado)
        extra = _confirmar_render(cambio)
        return _pack("Cambio aplicado sin una segunda confirmación. " + extra)

    if "a partir de ahora aplica sin confirmar" in t:
        estado["sin_confirmar"] = True
        _guardar_estado(estado)
        return _pack("A partir de ahora aplicaré los cambios acotados sin preguntar. Los borrados y el despliegue siguen pidiendo permiso.")

    if "vuelve a pedir confirmacion" in t or "vuelve a pedir confirmación" in t:
        estado["sin_confirmar"] = False
        _guardar_estado(estado)
        return _pack("Vuelvo a pedir Sí o No antes de cada cambio.")

    if _pide_cambio(pregunta):
        cambio, error = _proponer(pregunta, faena_id)
        if not cambio:
            return _pack(error)
        if estado.get("sin_confirmar"):
            aplicado = _aplicar(cambio)
            extra = _confirmar_render(aplicado)
            return _pack("Cambio aplicado. " + extra)
        estado["pendiente"] = cambio
        _guardar_estado(estado)
        _log({"tipo": "propuesto", "cambio": cambio})
        return _pack(_texto_propuesta(cambio), propuestas=[cambio])

    if _pide_pdf(pregunta):
        return _responder_pdfs(pregunta, faena_id)

    if _pide_analisis(pregunta) or "render" in t or "ollama" in t:
        if "render" in t and not _pide_analisis(pregunta):
            try:
                datos = leer_render(_faena_por_numero(pregunta, faena_id))
            except Exception as exc:
                return _pack("No he podido leer Render: " + str(exc)[:180])
            return _pack(
                "Render, solo lectura. "
                + f"Faenas: {len(datos.get('faenas') or [])}. "
                + f"Materiales: {datos.get('materiales_n')}. "
                + "Documentos: " + (", ".join(datos.get("documentos") or []) or "ninguno") + "."
            )
        return _responder_analisis(pregunta, faena_id)
    return None
