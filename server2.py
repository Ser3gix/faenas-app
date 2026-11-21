import socket
import os
import subprocess
import time
import threading
import ssl
import re
import unicodedata
import json
import base64
import io
import urllib.request
import urllib.error
from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context, render_template, redirect, send_file, make_response
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
from datetime import datetime

import shutil
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from config import HOST, PORT, PUBLIC_BASE_URL, CURSOR_PATH, CARPETA_RAIZ, APP_DIR, OBJECT_STORAGE_BUCKET, raices_datos, en_servidor_nube, escribir_env_r2
from database import (
    inicializar_db, get_connection, get_sqlite_local, get_db_status,
    generar_numero_faena, crear_carpeta_faena,
    fila_a_dict, filas_a_lista, listar_anotaciones_faena, insertar_anotacion_faena,
    CATEGORIAS_MATERIAL_DEFECTO,
    _completar_datos_faenas_en_clientes, _usar_mysql,
)
from object_storage import r2_activo, r2_listo, r2_error, subir_bytes, borrar_objeto, descargar_bytes, clave_objeto, url_publica, probar_conexion, reiniciar_cliente
from secretario import (
    chat_jimmi, cruzar_articulos, anotar_contexto, leer_contexto_detalle,
    escribir_contexto, borrar_linea_contexto, guardar_extraccion_compra, extraer_referencia_faena,
    cerrar_conversacion,
)

try:
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    from PIL import Image, ImageFilter, ImageOps, ImageEnhance
except Exception:
    Image = None
    ImageFilter = None
    ImageOps = None
    ImageEnhance = None

try:
    import pytesseract
except Exception:
    pytesseract = None

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "180"))
IA_API_KEY = (os.environ.get("CLAVE_API") or os.environ.get("IA_API_KEY") or "").strip()
TICKET_IA_API_KEY = (os.environ.get("TICKET_CLAVE_API") or "").strip()
IA_PROVIDER = (os.environ.get("IA_PROVIDER") or "gemini").strip().lower()
IA_API_URL = os.environ.get("IA_API_URL", "").strip()
IA_MODEL = (os.environ.get("IA_MODEL") or "").strip()
_GEMINI_MODELO_POR_DEFECTO = "gemini-3.5-flash-lite"
# Tickets/fotos de recibo: flash-lite falla mucho en OCR; usar un flash completo.
_TICKET_MODELO_POR_DEFECTO = "gemini-3.5-flash"
TICKET_IA_MODEL = (os.environ.get("TICKET_IA_MODEL") or _TICKET_MODELO_POR_DEFECTO).strip()
IA_MODO = (os.environ.get("IA_MODO") or "local").strip().lower()
_GEMINI_MODEL_CACHE = {}
_GEMINI_ULTIMO_MODELO = ""
_GEMINI_MODELOS_CANDIDATOS = [
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
    "gemini-pro-latest",
]
# Preferir flash completo; si hay 429 de cuota, probar lite/otro (a veces el cupo es por modelo).
_TICKET_MODELOS_CANDIDATOS = [
    "gemini-3.5-flash",
    "gemini-flash-latest",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
]

if pytesseract is not None:
    posibles_tesseract = [
        shutil.which("tesseract"),
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]
    for ruta_tesseract in posibles_tesseract:
        if ruta_tesseract and os.path.exists(ruta_tesseract):
            pytesseract.pytesseract.tesseract_cmd = ruta_tesseract
            break

app = Flask(
    __name__,
    static_folder=os.path.join(APP_DIR, "static"),
    template_folder=os.path.join(APP_DIR, "templates")
)
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True
CORS(app, origins="*", allow_headers=["Content-Type"], supports_credentials=False)

@app.after_request
def after_request(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    if (response.mimetype or "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


# #region agent log
_DBG_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cursor", "debug-c268e0.log")


def _dbg_escribir(rec):
    try:
        os.makedirs(os.path.dirname(_DBG_LOG_PATH), exist_ok=True)
        with open(_DBG_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _dbg_cuerpo_corto():
    datos = request.get_json(silent=True) or {}
    if not isinstance(datos, dict):
        return {}
    ops = datos.get("operaciones")
    return {
        "tipo": datos.get("tipo"),
        "desc": str(datos.get("descripcion") or "")[:24],
        "op": datos.get("op"),
        "nops": len(ops) if isinstance(ops, list) else None,
    }


@app.before_request
def _dbg_sync_begin():
    path = request.path or ""
    method = request.method or ""
    if method == "OPTIONS" or path.startswith("/api/_dbg"):
        return
    if not (
        path.startswith("/api/sync")
        or "/gasto" in path
        or "presupuesto" in path
        or (method in ("POST", "PUT", "DELETE") and path.startswith("/api/faenas"))
    ):
        return
    _dbg_escribir({
        "sessionId": "c268e0",
        "runId": "pre",
        "hypothesisId": "C",
        "location": "server2.py:before_request",
        "message": "api-begin",
        "data": {"m": method, "p": path[:120], **_dbg_cuerpo_corto()},
        "timestamp": int(time.time() * 1000),
    })


@app.route("/api/_dbg", methods=["POST", "OPTIONS"])
def api_dbg_sync():
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    if isinstance(body, dict):
        body.setdefault("sessionId", "c268e0")
        body.setdefault("timestamp", int(time.time() * 1000))
        _dbg_escribir(body)
    return jsonify({"ok": True})
# #endregion


@app.errorhandler(413)
def archivo_demasiado_grande(_e):
    return jsonify({"ok": False, "error": "La foto es demasiado grande (máx. 25 MB)"}), 413


@app.errorhandler(Exception)
def error_api(e):
    if isinstance(e, HTTPException):
        return e
    if request.path.startswith("/api/"):
        print("api error:", e)
        return jsonify({"ok": False, "error": str(e) or "Error interno"}), 500
    raise e


def limpiar_data_b64(data_b64):
    if not data_b64:
        return ""
    if "," in data_b64:
        return data_b64.split(",", 1)[1]
    return data_b64


_EXTS_FOTO = {".jpg", ".jpeg", ".png", ".webp"}
_EXTS_PDF = {".pdf"}


def _extension(nombre):
    return os.path.splitext(nombre or "")[1].lower()


def _mime_archivo(nombre):
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
    }.get(_extension(nombre), "application/octet-stream")


def _es_foto_nombre(nombre):
    return _extension(nombre) in _EXTS_FOTO


def _es_pdf_nombre(nombre):
    return _extension(nombre) in _EXTS_PDF


def _resolver_carpeta_local(faena):
    carpeta = (faena.get("carpeta") or "").strip() if faena else ""
    if carpeta and os.path.isdir(carpeta):
        return carpeta
    nombre_carpeta = os.path.basename(carpeta.replace("\\", "/").rstrip("/")) if carpeta else ""
    numero = str((faena or {}).get("numero") or "").strip()
    for raiz in raices_datos() or [CARPETA_RAIZ]:
        if nombre_carpeta:
            candidato = os.path.join(raiz, nombre_carpeta)
            if os.path.isdir(candidato):
                return candidato
        if not numero or not os.path.isdir(raiz):
            continue
        try:
            for nombre in os.listdir(raiz):
                ruta = os.path.join(raiz, nombre)
                if os.path.isdir(ruta) and (nombre == numero or nombre.startswith(numero + "_")):
                    return ruta
        except Exception:
            pass
    return ""


def _nombres_ya_registrados(conn, faena_id):
    nombres = set()
    for fila in filas_a_lista(conn.execute("SELECT nombre FROM fotos_faena WHERE faena_id=?", (faena_id,)).fetchall()):
        if fila.get("nombre"):
            nombres.add(fila["nombre"])
    try:
        for fila in filas_a_lista(conn.execute("SELECT nombre FROM archivos_faena WHERE faena_id=?", (faena_id,)).fetchall()):
            if fila.get("nombre"):
                nombres.add(fila["nombre"])
    except Exception:
        pass
    return nombres


def sincronizar_archivos_desde_pc():
    """Registra (y sube a R2 si está configurado) fotos, PDFs y documentos que hay en las carpetas del PC."""
    conn = get_connection()
    faenas = filas_a_lista(conn.execute("SELECT id, numero, carpeta FROM faenas").fetchall())
    subidos = 0
    omitidos = 0
    errores = []
    faenas_con_carpeta = 0
    for faena in faenas:
        carpeta = _resolver_carpeta_local(faena)
        if not carpeta:
            continue
        faenas_con_carpeta += 1
        registrados = _nombres_ya_registrados(conn, faena["id"])
        recorridos = [
            ("fotos", "fotos", "foto"),
            ("Documentos", "documentos", "documento"),
            ("tickets", "tickets", "ticket"),
        ]
        for subcarpeta, carpeta_rel, tipo in recorridos:
            origen = os.path.join(carpeta, subcarpeta)
            if not os.path.isdir(origen):
                continue
            for nombre in sorted(os.listdir(origen)):
                ruta = os.path.join(origen, nombre)
                if not os.path.isfile(ruta):
                    continue
                if nombre in registrados:
                    omitidos += 1
                    continue
                try:
                    with open(ruta, "rb") as fh:
                        data = fh.read()
                except Exception as exc:
                    errores.append(f"{nombre}: {exc}")
                    continue
                mime = _mime_archivo(nombre)
                tipo_fila = tipo
                rel = carpeta_rel
                if _es_foto_nombre(nombre):
                    tipo_fila = "foto"
                    rel = "fotos"
                elif _es_pdf_nombre(nombre):
                    tipo_fila = "pdf"
                    rel = "pdf"
                try:
                    if r2_activo():
                        _url, object_key, public_url, backend = _guardar_binario(faena, rel, nombre, data, mime)
                    else:
                        object_key, public_url, backend = "", "", "pc"
                except Exception as exc:
                    errores.append(f"{nombre}: {exc}")
                    continue
                if tipo_fila == "foto":
                    conn.execute(
                        "INSERT INTO fotos_faena (faena_id, nombre, ruta_foto, data_base64, fecha) VALUES (?, ?, ?, ?, datetime('now'))",
                        (faena["id"], nombre, object_key or ruta, ""),
                    )
                _registrar_archivo(conn, faena["id"], tipo_fila, nombre, backend, object_key or ruta, public_url, mime, len(data))
                registrados.add(nombre)
                subidos += 1
    conn.commit()
    conn.close()
    return {
        "subidos": subidos,
        "omitidos": omitidos,
        "errores": errores,
        "faenas": len(faenas),
        "faenas_con_carpeta": faenas_con_carpeta,
        "raices": raices_datos(),
    }


def _guardar_binario(faena, carpeta_rel, nombre, data, content_type):
    numero = str(faena.get("numero") or faena.get("id") or "faena").strip()
    if r2_activo():
        key = clave_objeto(numero, carpeta_rel, nombre)
        res = subir_bytes(key, data, content_type)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "No se pudo subir a Cloudflare")
        return res.get("url") or key, key, res.get("url") or "", "r2"
    carpeta = faena.get("carpeta") or ""
    if not carpeta:
        raise RuntimeError("Configura Cloudflare R2; el disco de Render no guarda archivos")
    destino_dir = os.path.join(carpeta, carpeta_rel)
    os.makedirs(destino_dir, exist_ok=True)
    ruta = os.path.join(destino_dir, nombre)
    with open(ruta, "wb") as fh:
        fh.write(data)
    return ruta, "", "", "local"


def _payload_foto(fila):
    ruta = (fila.get("ruta_foto") or "").strip()
    contenido = (fila.get("data_base64") or "").strip()
    if contenido:
        data = f"data:{_mime_por_extension(fila.get('nombre'))};base64,{contenido}"
    else:
        data = _url_desde_ruta(ruta)
        if not data and ruta and os.path.exists(ruta):
            try:
                with open(ruta, "rb") as f:
                    data = f"data:{_mime_por_extension(fila.get('nombre'))};base64," + base64.b64encode(f.read()).decode()
            except Exception:
                data = ""
    return {
        "id": fila.get("id"),
        "nombre": fila.get("nombre"),
        "ruta": ruta,
        "data": data,
    }


def _url_desde_ruta(ruta):
    ruta = (ruta or "").strip()
    if not ruta:
        return ""
    if ruta.startswith("http://") or ruta.startswith("https://"):
        return ruta
    if os.path.exists(ruta):
        return ""
    if r2_activo():
        return url_publica(ruta)
    return ""


def _parece_imagen(data):
    if not data or len(data) < 12:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def _claves_r2_desde_ruta(ruta):
    ruta_n = (ruta or "").strip().replace("\\", "/")
    if not ruta_n:
        return []
    claves = []
    if ruta_n.startswith("http://") or ruta_n.startswith("https://"):
        from urllib.parse import urlparse
        from config import OBJECT_STORAGE_PUBLIC_BASE_URL
        base = (OBJECT_STORAGE_PUBLIC_BASE_URL or "").rstrip("/")
        if base and ruta_n.startswith(base):
            claves.append(ruta_n[len(base):].lstrip("/"))
        path = urlparse(ruta_n).path.lstrip("/")
        if path:
            claves.append(path)
    else:
        if ":" in ruta_n[:3]:
            ruta_n = ruta_n.split(":", 1)[-1].lstrip("/")
        partes = [p for p in ruta_n.split("/") if p]
        nombre = partes[-1] if partes else ""
        numero = ""
        tipo = "fotos"
        for i, parte in enumerate(partes):
            if re.match(r"^\d{4,8}_", parte):
                numero = parte.split("_")[0]
                if i + 1 < len(partes) and partes[i + 1].lower() in {"fotos", "documentos", "tickets", "pdf"}:
                    tipo = partes[i + 1].lower()
                break
        if numero and nombre:
            claves.append(clave_objeto(numero, tipo, nombre))
        if nombre:
            claves.append(clave_objeto("_book", nombre))
            claves.append(nombre)
        posix = "/".join(partes)
        if "datos/" in posix:
            posix = posix.split("datos/", 1)[-1]
        if posix and posix not in claves:
            claves.append(posix)
    vistas = []
    for k in claves:
        k = (k or "").replace("\\", "/").lstrip("/")
        if k and k not in vistas:
            vistas.append(k)
    return vistas


def _http_imagen(url):
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "faenas-app"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        return data if _parece_imagen(data) else None
    except Exception:
        return None


def _bytes_desde_ruta_foto(ruta, faena_id=None):
    ruta = (ruta or "").strip()
    if not ruta:
        return None
    if os.path.exists(ruta):
        with open(ruta, "rb") as fh:
            data = fh.read()
        if _parece_imagen(data):
            return data
    nombre = os.path.basename(ruta.replace("\\", "/"))
    local_book = os.path.join(CARPETA_RAIZ, "_book", nombre) if nombre else ""
    if local_book and os.path.exists(local_book):
        with open(local_book, "rb") as fh:
            data = fh.read()
        if _parece_imagen(data):
            return data
    if ruta.startswith("http://") or ruta.startswith("https://"):
        data = _http_imagen(ruta)
        if data:
            return data
    for clave in _claves_r2_desde_ruta(ruta):
        data = descargar_bytes(clave)
        if _parece_imagen(data):
            return data
        pub = url_publica(clave)
        data = _http_imagen(pub)
        if data:
            return data
    if faena_id:
        data = _bytes_fotos_de_faena(faena_id, nombre)
        if data:
            return data
    return None


def _bytes_fotos_de_faena(faena_id, nombre_pista=""):
    if not faena_id:
        return None
    conn = get_connection()
    try:
        filas = filas_a_lista(conn.execute(
            "SELECT nombre, ruta_foto FROM fotos_faena WHERE faena_id=? ORDER BY id",
            (faena_id,),
        ).fetchall())
        archivos = []
        try:
            archivos = filas_a_lista(conn.execute(
                "SELECT nombre, object_key, public_url FROM archivos_faena WHERE faena_id=? ORDER BY id",
                (faena_id,),
            ).fetchall())
        except Exception:
            pass
    finally:
        conn.close()
    pista = (nombre_pista or "").lower()
    candidatos = []
    for fila in filas:
        candidatos.append((fila.get("ruta_foto") or "", fila.get("nombre") or ""))
    for fila in archivos:
        candidatos.append((fila.get("object_key") or fila.get("public_url") or "", fila.get("nombre") or ""))
    if pista:
        candidatos.sort(key=lambda x: 0 if pista in (x[1] or "").lower() else 1)
    vistos = set()
    for ruta, nombre in candidatos:
        for clave in [ruta, nombre] + _claves_r2_desde_ruta(ruta):
            if not clave or clave in vistos:
                continue
            vistos.add(clave)
            if clave.startswith("http"):
                data = _http_imagen(clave)
            else:
                data = descargar_bytes(clave) or _http_imagen(url_publica(clave))
            if _parece_imagen(data):
                return data
    return None


def _borrar_binario(ruta, object_key=""):
    clave = (object_key or "").strip() or ((ruta or "").strip() if not os.path.exists(ruta or "") else "")
    if clave and not os.path.exists(clave):
        borrar_objeto(clave)
    if ruta and os.path.exists(ruta):
        try:
            os.remove(ruta)
        except Exception:
            pass


def _registrar_archivo(conn, faena_id, tipo, nombre, backend, object_key, public_url, mime, tamano):
    conn.execute(
        """INSERT INTO archivos_faena
        (faena_id, tipo, nombre, storage_backend, bucket, object_key, public_url, mime_type, tamaño)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            faena_id,
            tipo,
            nombre,
            backend,
            OBJECT_STORAGE_BUCKET if backend == "r2" else "",
            object_key or "",
            public_url or "",
            mime or "",
            int(tamano or 0),
        ),
    )



def _ia_provider_activo():
    if IA_PROVIDER in {"gemini", "google", "google_gemini"}:
        return "gemini"
    return "gemini" if "generativelanguage.googleapis.com" in (IA_API_URL or "") else "gemini"


def _prompt_ticket_base():
    return """Analiza la imagen del ticket/recibo de compra (caja TPV, papel térmico) y extrae TODAS las líneas de producto.

Devuelve SOLO un JSON con: proveedor, fecha (si aparece), total_ticket, tipo_documento, iva_incluido, iva_porcentaje, articulos.
tipo_documento: "ticket" | "factura" | "albaran" | "otro".
iva_incluido: true en tickets de caja/TPV (precios finales con IVA); false en facturas/albaranes (base).
iva_porcentaje: % IVA principal del documento (21, 10, 4 o 0). Si no aparece, 21.
tipo_iva: "general" (21), "reducido" (10), "superreducido" (4), "exento" (0) o "mixto" si hay varios.
Cada artículo: nombre, cantidad, precio_unitario, descuento_porcentaje, descuento_importe, total, iva_porcentaje, tipo_iva, unidad, categoria (Tableros, Molduras-Maderas, Herrajes, Otros, Pintura), definicion (referencia/EAN si se lee).

REGLAS DE LECTURA (importante):
- Lee el nombre comercial COMPLETO de cada línea (p. ej. \"TABLERO MEL BCO...\", \"CANTO PREEN...\", \"CAJA 24 BISAGRAS...\").
- Ignora códigos de barras/EAN numéricos largos y secciones (MADERA, FERRETERIA, PINTURA) como si fueran productos.
- cantidad = uds/packs/m2/ml comprados. precio_unitario = precio de tarifa por unidad o pack (ANTES de descuento).
- Si hay descuento % (Dto 10%, -15%…): descuento_porcentaje=10 (o 15). Si hay descuento en €: descuento_importe.
- total = importe FINAL de esa línea tal como se cobra (tras descuento; en ticket ya con IVA). NO pongas cantidad×precio sin descuento si el ticket muestra otro importe.
- Si una línea pone \"2 x 6,60\" o \"2 X 8,50\": cantidad=2, precio_unitario=6.60; total=13.20 solo si no hay dto; si hay dto usa el importe final impreso.
- Si solo hay un importe a la derecha: cantidad=1, total=ese importe, precio_unitario=ese importe.
- Importes con coma → números JSON con punto.
- No mezcles el EAN dentro del nombre. No inventes líneas. No omitas productos visibles.
- total_ticket = TOTAL a pagar del ticket (no el efectivo ni el cambio).
- Si no ves líneas, articulos es []."""


def _prompt_documento_base(nombre="documento"):
    return f"""Analiza el documento '{nombre}' (factura, albarán, ticket o PDF impreso) y extrae las líneas de compra reales.

Devuelve SOLO JSON con proveedor, fecha, total_ticket, tipo_documento, iva_incluido, iva_porcentaje, tipo_iva y articulos
(nombre, cantidad, precio_unitario, descuento_porcentaje, descuento_importe, total, iva_porcentaje, tipo_iva, unidad, categoria, definicion).
tipo_documento: "ticket" | "factura" | "albaran" | "otro".
tipo_iva del documento/línea: "general" (21%), "reducido" (10%), "superreducido" (4%), "exento" (0%) o "mixto".
iva_porcentaje: el % real que aparece (21/10/4/0). Obligatorio si el PDF lo muestra.
En facturas/albaranes: iva_incluido=false (líneas en base imponible). En tickets TPV: iva_incluido=true.
cantidad = uds, packs, m² o ml. precio_unitario = precio de tarifa por unidad/pack ANTES de descuento.
descuento_porcentaje = % dto de la línea (0 si no hay). descuento_importe = € descontados en la línea (0 si no hay).
total = importe FINAL de la línea tras descuento (tal como aparece; sin sumar IVA aparte si el documento ya lo incluye en el total de línea).
NO inventes total = cantidad×precio si el PDF muestra otro importe tras dto.
TABLEROS: si hay columna M2 o el precio es por m², unidad=\"m2\", cantidad=m² y precio_unitario=€/m² (no por pieza).
CANTOS / CANTEADO / CORTE / SECCIONADORA: unidad=\"ml\", cantidad=metros lineales y precio_unitario=€/ml.
Ignora portes sueltos, teléfonos y textos legales. Si no hay líneas, articulos es []. No uses nombres de ejemplo."""


def _gemini_nombre_modelo(nombre):
    return (nombre or "").split("/")[-1].strip()


def _gemini_modelo_retirado(nombre):
    n = _gemini_nombre_modelo(nombre).lower()
    if not n:
        return True
    if n.startswith("gemini-1.5-") or n.startswith("gemini-2.0-") or n.startswith("gemini-2.5-"):
        return True
    if n == "gemini-pro":
        return True
    return False


def _gemini_modelo_sugerido(detalle):
    hallado = re.search(r"use models/([a-zA-Z0-9._-]+)", detalle or "", re.I)
    if not hallado:
        return ""
    sugerido = _gemini_nombre_modelo(hallado.group(1))
    if _gemini_modelo_retirado(sugerido):
        return ""
    return sugerido


def _gemini_hay_que_cambiar_modelo(code, detalle):
    txt = (detalle or "").lower()
    if int(code or 0) == 404:
        return True
    if "no longer available" in txt:
        return True
    if "not_found" in txt and "model" in txt:
        return True
    return False


def _gemini_candidatos(modelo_preferido=None):
    vistos = []
    for nombre in (
        modelo_preferido,
        TICKET_IA_MODEL,
        IA_MODEL,
        _GEMINI_MODELO_POR_DEFECTO,
        *_GEMINI_MODELOS_CANDIDATOS,
    ):
        n = _gemini_nombre_modelo(nombre)
        if not n or n in vistos or _gemini_modelo_retirado(n):
            continue
        vistos.append(n)
    return vistos or [_GEMINI_MODELO_POR_DEFECTO]


def _gemini_endpoint(model=None, api_key=None):
    modelo = (model or _gemini_model_activo(api_key=api_key, modelo_preferido=IA_MODEL or None) or _GEMINI_MODELO_POR_DEFECTO).strip()
    clave = (api_key or IA_API_KEY).strip()
    return f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent?key={clave}"


def _gemini_model_activo(api_key=None, modelo_preferido=None):
    clave = (api_key or IA_API_KEY or "").strip()
    cache_key = clave or "default"
    cacheado = _GEMINI_MODEL_CACHE.get(cache_key) or ""
    if cacheado and not _gemini_modelo_retirado(cacheado):
        return cacheado
    if cacheado:
        _GEMINI_MODEL_CACHE.pop(cache_key, None)
    preferidos = _gemini_candidatos(modelo_preferido)
    if not clave:
        return preferidos[0]
    try:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={clave}",
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = json.loads(resp.read().decode("utf-8", "ignore"))
        modelos = raw.get("models") if isinstance(raw, dict) else []
        disponibles = []
        for modelo in modelos or []:
            nombre = _gemini_nombre_modelo(modelo.get("name") or "")
            metodos = modelo.get("supportedGenerationMethods") or []
            if nombre and not _gemini_modelo_retirado(nombre) and ("generateContent" in metodos or not metodos):
                disponibles.append(nombre)
        for candidato in preferidos:
            if candidato in disponibles:
                _GEMINI_MODEL_CACHE[cache_key] = candidato
                return candidato
        if disponibles:
            _GEMINI_MODEL_CACHE[cache_key] = disponibles[0]
            return disponibles[0]
    except Exception:
        pass
    return preferidos[0]


def _gemini_extraer_texto(raw):
    candidates = raw.get("candidates") if isinstance(raw, dict) else None
    if not candidates:
        raise RuntimeError("Respuesta IA sin candidates")
    content = (candidates[0] or {}).get("content") or {}
    parts = content.get("parts") or []
    texto = "".join((p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
    if not texto:
        raise RuntimeError("Respuesta IA vacia")
    return texto


def _gemini_uris_grounding(raw):
    """URLs reales de Google Search grounding (preferibles a URLs inventadas)."""
    urls = []
    vistos = set()
    candidates = (raw or {}).get("candidates") if isinstance(raw, dict) else None
    for cand in candidates or []:
        if not isinstance(cand, dict):
            continue
        meta = cand.get("groundingMetadata") or cand.get("grounding_metadata") or {}
        for chunk in meta.get("groundingChunks") or meta.get("grounding_chunks") or []:
            web = (chunk or {}).get("web") or {}
            uri = (web.get("uri") or web.get("url") or "").strip()
            if uri and uri not in vistos:
                vistos.add(uri)
                urls.append(uri)
        for atr in meta.get("groundingSupports") or meta.get("grounding_supports") or []:
            for idx in (atr or {}).get("groundingChunkIndices") or (atr or {}).get("grounding_chunk_indices") or []:
                try:
                    chunk = (meta.get("groundingChunks") or meta.get("grounding_chunks") or [])[int(idx)]
                    web = (chunk or {}).get("web") or {}
                    uri = (web.get("uri") or web.get("url") or "").strip()
                    if uri and uri not in vistos:
                        vistos.add(uri)
                        urls.append(uri)
                except Exception:
                    continue
    return urls


def _es_url_redirect_busqueda(url):
    """True si es redirect de Google / grounding (suelen bloquearse al abrir)."""
    u = (url or "").strip().lower()
    if not u:
        return False
    return (
        "grounding-api-redirect" in u
        or "vertexaisearch.cloud.google.com" in u
        or "google.com/url?" in u
        or "google.es/url?" in u
        or "googleapis.com/grounding" in u
    )


def _desenredar_url_producto(url, timeout=8):
    """Convierte redirects de Google/grounding a la URL final de la tienda."""
    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return ""
    try:
        from urllib.parse import urlparse, parse_qs, unquote
        p = urlparse(u)
        host = (p.netloc or "").lower()
        # google.com/url?q=https://tienda...
        if ("google." in host) and (p.path or "").startswith("/url"):
            qs = parse_qs(p.query or "")
            for key in ("q", "url", "u"):
                vals = qs.get(key) or []
                if vals and str(vals[0]).strip().lower().startswith("http"):
                    return unquote(str(vals[0]).strip())
    except Exception:
        pass
    if not _es_url_redirect_busqueda(u):
        return u
    try:
        import urllib.request
        req = urllib.request.Request(
            u,
            method="GET",
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final = (resp.geturl() or u).strip()
            if final and not _es_url_redirect_busqueda(final):
                return final
            return final or u
    except Exception:
        return u


def _url_parece_ficha_producto(url):
    """True si la URL parece ficha de producto (no home ni buscador de tienda)."""
    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return False
    if _es_url_redirect_busqueda(u):
        # Los redirects de grounding no son fichas; hay que resolverlos antes.
        return False
    try:
        from urllib.parse import urlparse, unquote
        p = urlparse(u)
    except Exception:
        return False
    path = unquote((p.path or "/")).rstrip("/") or "/"
    baja = path.lower()
    if baja in {"/", "/es", "/es-es", "/en", "/home", "/inicio", "/shop", "/tienda"}:
        return False
    if any(x in baja for x in ("/search", "/buscar", "/busqueda", "/catalogue", "/catalogo", "/category", "/categoria", "/c/")):
        return False
    q = (p.query or "").lower()
    if q.startswith("q=") or "search=" in q or q.startswith("s="):
        return False
    partes = [x for x in path.split("/") if x]
    if len(partes) >= 2:
        return True
    if any(k in baja for k in ("/p/", "/product", "/producto", "/articulo", "/item/", "/dp/", ".html")):
        return True
    return False


def _enriquecer_urls_productos(articulos, grounding_urls=None):
    """Prioriza enlaces de ficha de producto; completa con URLs de grounding si hace falta."""
    pool = []
    vistos_pool = set()
    for raw_u in grounding_urls or []:
        final = _desenredar_url_producto(raw_u)
        if final and _url_parece_ficha_producto(final) and final not in vistos_pool:
            vistos_pool.add(final)
            pool.append(final)
    usados = set()
    out = []
    for art in articulos or []:
        if not isinstance(art, dict):
            continue
        a = dict(art)
        url = _desenredar_url_producto(str(a.get("url") or "").strip())
        if url and _url_parece_ficha_producto(url):
            usados.add(url)
            a["url"] = url
        else:
            url = ""
            for cand in pool:
                if cand not in usados:
                    url = cand
                    usados.add(cand)
                    break
            a["url"] = url
        # Búsqueda en tienda: más fiable que la ficha (muchas cadenas bloquean deep-links).
        consulta = " ".join(
            x for x in (
                str(a.get("nombre") or "").strip(),
                str(a.get("definicion") or "").strip(),
            ) if x
        )
        a["url_buscar"] = _url_busqueda_tienda(a.get("proveedor") or "", consulta) or ""
        out.append(a)
    return out


def _norm_tienda_clave(txt):
    t = unicodedata.normalize("NFKD", str(txt or "").lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def _url_busqueda_tienda(proveedor, texto):
    """URL de búsqueda en la tienda (o Google site:) — suele abrirse sin bloqueos."""
    from urllib.parse import quote_plus
    prov = _norm_tienda_clave(proveedor)
    q = " ".join(str(texto or "").split()).strip()
    if not q and not prov:
        return ""
    # Dominios conocidos
    dominio = ""
    if "obramat" in prov or "obrama" in prov:
        dominio = "obramat.es"
        if q:
            return f"https://www.obramat.es/search?text={quote_plus(q)}"
    elif "leroy" in prov:
        dominio = "leroymerlin.es"
        if q:
            return f"https://www.leroymerlin.es/search?q={quote_plus(q)}"
    elif "brico" in prov and "depot" in prov:
        dominio = "bricodepot.es"
        if q:
            return f"https://www.bricodepot.es/catalogsearch/result/?q={quote_plus(q)}"
    elif "manomano" in prov or "mano mano" in prov:
        dominio = "manomano.es"
        if q:
            return f"https://www.manomano.es/busqueda/{quote_plus(q)}"
    elif "bauhaus" in prov:
        dominio = "bauhaus.es"
        if q:
            return f"https://www.bauhaus.es/search?query={quote_plus(q)}"
    elif "hornbach" in prov:
        dominio = "hornbach.es"
        if q:
            return f"https://www.hornbach.es/shop/busqueda/sortiment/?q={quote_plus(q)}"
    elif "amazon" in prov:
        dominio = "amazon.es"
        if q:
            return f"https://www.amazon.es/s?k={quote_plus(q)}"
    elif "aki" in prov:
        dominio = "aki.es"
    elif "bigmat" in prov:
        dominio = "bigmat.es"

    # Fallback robusto: Google con site:tienda (casi nunca lo bloquean)
    if dominio and q:
        return f"https://www.google.es/search?q={quote_plus('site:' + dominio + ' ' + q)}"
    partes = []
    if proveedor:
        partes.append(str(proveedor).strip())
    if q:
        partes.append(q)
    return f"https://www.google.es/search?q={quote_plus(' '.join(partes))}" if partes else ""


@app.route("/api/ir", methods=["GET"])
def ir_a_enlace():
    """Resuelve redirects y redirige al destino (navegación limpia en el navegador)."""
    from flask import redirect
    raw = (request.args.get("u") or request.args.get("url") or "").strip()
    buscar = (request.args.get("buscar") or "").strip()
    proveedor = (request.args.get("proveedor") or "").strip()
    if buscar:
        dest = _url_busqueda_tienda(proveedor, buscar)
    else:
        dest = _desenredar_url_producto(raw)
    if not dest or not dest.lower().startswith(("http://", "https://")):
        return jsonify({"ok": False, "error": "Enlace no válido"}), 400
    return redirect(dest, code=302)


@app.route("/api/abrir-url", methods=["POST"])
def abrir_url_sistema():
    """Abre la URL en el navegador del sistema (solo desde el PC local)."""
    remoto = (request.remote_addr or "").strip()
    if remoto not in {"127.0.0.1", "::1", "localhost"}:
        return jsonify({"ok": False, "error": "Solo disponible en el PC local"}), 403
    datos = request.json or {}
    raw = str(datos.get("url") or "").strip()
    buscar = str(datos.get("buscar") or "").strip()
    proveedor = str(datos.get("proveedor") or "").strip()
    if buscar:
        dest = _url_busqueda_tienda(proveedor, buscar)
    else:
        dest = _desenredar_url_producto(raw)
    if not dest or not dest.lower().startswith(("http://", "https://")):
        return jsonify({"ok": False, "error": "Enlace no válido"}), 400
    try:
        import webbrowser
        webbrowser.open(dest, new=2)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "data": {"url": dest}})


def _gemini_imagen_part(data_url):
    data = limpiar_data_b64(data_url)
    if not data:
        return None
    mime_type = "image/jpeg"
    if isinstance(data_url, str) and data_url.startswith("data:") and ";base64," in data_url:
        mime_type = data_url[5:data_url.index(";base64,")] or "image/jpeg"
    return {"inline_data": {"mime_type": mime_type, "data": data}}


def _gemini_pdf_part(bruto):
    if not bruto:
        return None
    if len(bruto) > 18 * 1024 * 1024:
        return None
    return {"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(bruto).decode("ascii")}}


def _es_nombre_articulo_ejemplo(nombre):
    n = unicodedata.normalize("NFKD", str(nombre or "").strip().lower())
    n = "".join(c for c in n if unicodedata.category(c) != "Mn")
    if not n:
        return True
    if n in {"nombre del articulo", "articulo", "string", "nombre"}:
        return True
    return n.startswith("nombre del articulo") or n.startswith("nombre del establecimiento")


def _parse_bool_json(valor):
    if isinstance(valor, bool):
        return valor
    if valor is None:
        return None
    txt = str(valor).strip().lower()
    if txt in {"1", "true", "si", "sí", "yes", "y", "on"}:
        return True
    if txt in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _num_seguro_local(valor, defecto=0.0):
    try:
        if valor is None or valor == "":
            return float(defecto)
        if isinstance(valor, (int, float)):
            return float(valor)
        txt = str(valor).strip().replace("€", "").replace("%", "").replace(" ", "")
        if "," in txt and "." in txt:
            txt = txt.replace(".", "").replace(",", ".")
        elif "," in txt:
            txt = txt.replace(",", ".")
        return float(txt)
    except Exception:
        return float(defecto)


def _iva_porcentaje_de_data(data, defecto=21.0):
    pct = _num_seguro_local((data or {}).get("iva_porcentaje"), 0.0)
    if pct < 0 or pct > 40:
        return float(defecto)
    if pct == 0 and str((data or {}).get("tipo_iva") or "").strip().lower() in {"exento", "no sujeto", "nosujeto"}:
        return 0.0
    if pct <= 0:
        return float(defecto)
    return pct


def _tipo_iva_desde_porcentaje(pct, tipo_hint=None):
    hint = unicodedata.normalize("NFKD", str(tipo_hint or ""))
    hint = "".join(c for c in hint if unicodedata.category(c) != "Mn").lower().strip()
    if hint in {"mixto", "varios"}:
        return "mixto"
    if hint in {"exento", "no sujeto", "nosujeto"} or (pct is not None and float(pct) == 0):
        return "exento"
    if hint in {"superreducido", "super reducido", "super-reducido"} or (pct is not None and abs(float(pct) - 4) < 0.2):
        return "superreducido"
    if hint in {"reducido"} or (pct is not None and abs(float(pct) - 10) < 0.2):
        return "reducido"
    if hint in {"general", "ordinario"} or (pct is not None and abs(float(pct) - 21) < 0.2):
        return "general"
    if pct is None:
        return "general"
    return f"{float(pct):g}%"


def _etiqueta_tipo_iva(pct, tipo=None):
    t = _tipo_iva_desde_porcentaje(pct, tipo)
    nombres = {
        "general": "General 21%",
        "reducido": "Reducido 10%",
        "superreducido": "Superreducido 4%",
        "exento": "Exento 0%",
        "mixto": "Mixto",
    }
    if t in nombres:
        return nombres[t]
    try:
        return f"IVA {float(pct):g}%"
    except Exception:
        return f"IVA {t}"


def _inferir_documento_sin_iva(data, origen_tipo="ticket"):
    """True si los importes de línea parecen sin IVA (hay que sumarlo)."""
    if not isinstance(data, dict):
        return origen_tipo in {"documento", "texto"}
    marcado = _parse_bool_json(data.get("iva_incluido"))
    if marcado is True:
        return False
    if marcado is False:
        return True
    tipo = unicodedata.normalize("NFKD", str(data.get("tipo_documento") or ""))
    tipo = "".join(c for c in tipo if unicodedata.category(c) != "Mn").lower()
    if any(x in tipo for x in ("factura", "albaran", "presupuesto", "pedido")):
        return True
    if any(x in tipo for x in ("ticket", "tiquet", "recibo", "tpv", "caja")):
        return False
    return origen_tipo in {"documento", "texto"}


def _descuento_linea(art):
    """Devuelve (descuento_porcentaje, descuento_importe) normalizados."""
    if not isinstance(art, dict):
        return 0.0, 0.0
    dto_pct = _num_seguro_local(
        art.get("descuento_porcentaje", art.get("dto_porcentaje", art.get("dto_%"))),
        0.0,
    )
    dto_imp = _num_seguro_local(
        art.get("descuento_importe", art.get("dto_importe", art.get("dto_euros"))),
        0.0,
    )
    # Campo genérico "descuento": si ≤100 suele ser %; si es mayor, importe en €
    if dto_pct <= 0 and dto_imp <= 0 and art.get("descuento") is not None:
        d = _num_seguro_local(art.get("descuento"), 0.0)
        if d > 0:
            if d <= 100:
                dto_pct = d
            else:
                dto_imp = d
    if dto_pct < 0:
        dto_pct = 0.0
    if dto_pct > 100:
        # p.ej. 1000 como “10,00 %” mal leído → no aplicar como % absurdo
        if dto_imp <= 0:
            dto_imp = dto_pct
        dto_pct = 0.0
    if dto_imp < 0:
        dto_imp = 0.0
    return dto_pct, dto_imp


def _base_linea_tras_descuento(cantidad, precio_lista, art):
    """Importe de línea tras dto, aún sin tocar IVA."""
    cantidad = cantidad if cantidad > 0 else 1.0
    precio_lista = max(0.0, precio_lista)
    bruto = cantidad * precio_lista
    dto_pct, dto_imp = _descuento_linea(art)
    base = bruto
    if dto_pct > 0:
        base = base * (1.0 - (dto_pct / 100.0))
    if dto_imp > 0:
        # dto en €: a veces es por unidad, a veces sobre la línea
        if dto_imp <= precio_lista * 1.05 and cantidad > 1 and dto_imp * cantidad <= bruto + 0.05:
            base = max(0.0, base - (dto_imp * cantidad))
        else:
            base = max(0.0, base - dto_imp)
    return round(base, 4), dto_pct, dto_imp, bruto


def _resolver_importes_articulo(art, factor_iva=1.0):
    """
    Unifica cantidad / tarifa / descuento / IVA.
    - total: coste final de la línea CON IVA (para gastos).
    - precio_unitario: coste unitario efectivo CON IVA (para materiales) = total/cantidad.
    """
    art = dict(art or {})
    cantidad = _num_seguro_local(art.get("cantidad"), 0.0)
    if cantidad <= 0:
        cantidad = 1.0
    precio_lista = _num_seguro_local(
        art.get("precio_lista", art.get("precio_tarifa", art.get("precio_unitario"))),
        0.0,
    )
    total_leido = _num_seguro_local(
        art.get("total", art.get("importe", art.get("importe_linea"))),
        0.0,
    )
    base_calc, dto_pct, dto_imp, bruto = _base_linea_tras_descuento(cantidad, precio_lista, art)

    # Elegir base imponible / importe de línea antes de IVA
    if total_leido > 0:
        base = total_leido
        # Si el modelo puso total = bruto sin dto pero hay descuento, preferir el cálculo
        if bruto > 0 and (dto_pct > 0 or dto_imp > 0):
            if abs(total_leido - bruto) <= 0.05 and abs(base_calc - bruto) > 0.05:
                base = base_calc
        # Si total ≈ base_calc*factor ya trae IVA → no volver a multiplicar
        if factor_iva > 1.0 and base_calc > 0:
            con_iva_calc = base_calc * factor_iva
            if abs(total_leido - con_iva_calc) / max(con_iva_calc, 0.01) < 0.04:
                total = round(total_leido, 2)
                precio_unit = round(total / cantidad, 4)
                art.update({
                    "cantidad": cantidad,
                    "precio_lista": round(precio_lista, 4) if precio_lista > 0 else round(precio_unit / factor_iva, 4),
                    "descuento_porcentaje": dto_pct,
                    "descuento_importe": dto_imp,
                    "precio_unitario": precio_unit,
                    "total": total,
                })
                return art
    elif base_calc > 0:
        base = base_calc
    elif precio_lista > 0:
        base = cantidad * precio_lista
    else:
        base = 0.0

    total = round(base * factor_iva, 2) if factor_iva != 1.0 else round(base, 2)
    if total <= 0 and total_leido > 0:
        total = round(total_leido * (factor_iva if factor_iva != 1.0 else 1.0), 2)
    precio_unit = round(total / cantidad, 4) if cantidad else round(total, 4)
    art["cantidad"] = cantidad
    if precio_lista > 0:
        art["precio_lista"] = round(precio_lista, 4)
    art["descuento_porcentaje"] = dto_pct
    art["descuento_importe"] = dto_imp
    art["precio_unitario"] = precio_unit
    art["total"] = total
    return art


def _asegurar_precios_con_iva(data, origen_tipo="ticket"):
    """Garantiza total (gasto) y precio_unitario efectivo (material) con IVA incluido."""
    if not isinstance(data, dict):
        return data
    out = dict(data)
    pct = _iva_porcentaje_de_data(out, 21.0)
    out["iva_porcentaje"] = pct
    hay_que_sumar = _inferir_documento_sin_iva(out, origen_tipo=origen_tipo)
    factor = (1.0 + (pct / 100.0)) if hay_que_sumar else 1.0
    arts = []
    suma_antes = 0.0
    suma = 0.0
    for a in out.get("articulos") or []:
        if not isinstance(a, dict):
            continue
        cant0 = _num_seguro_local(a.get("cantidad"), 1.0) or 1.0
        precio0 = _num_seguro_local(a.get("precio_unitario"), 0.0)
        total0 = _num_seguro_local(a.get("total"), 0.0)
        base0, _, _, _ = _base_linea_tras_descuento(cant0, precio0, a)
        if total0 > 0:
            suma_antes += total0
        elif base0 > 0:
            suma_antes += base0
        elif precio0 > 0:
            suma_antes += cant0 * precio0
        art = _resolver_importes_articulo(a, factor_iva=factor)
        suma += _num_seguro_local(art.get("total"), 0.0)
        arts.append(art)
    out["articulos"] = arts
    total_ticket = _num_seguro_local(out.get("total_ticket"), 0.0)
    if hay_que_sumar and suma > 0:
        if total_ticket > 0:
            if abs(total_ticket - suma_antes) / max(suma_antes, 0.01) < 0.08:
                total_ticket = round(total_ticket * factor, 2)
            elif abs(total_ticket - suma) / max(suma, 0.01) < 0.12:
                total_ticket = round(total_ticket, 2)
            else:
                total_ticket = round(suma, 2)
        else:
            total_ticket = round(suma, 2)
    elif suma > 0 and (total_ticket <= 0 or abs(total_ticket - suma) / max(suma, 0.01) > 0.35):
        total_ticket = round(suma, 2)
    elif total_ticket > 0:
        total_ticket = round(total_ticket, 2)
    elif suma > 0:
        total_ticket = round(suma, 2)
    out["total_ticket"] = total_ticket if total_ticket > 0 else out.get("total_ticket")
    out["iva_incluido"] = True
    out["iva_aplicado"] = bool(hay_que_sumar)
    # Tipo de IVA del documento (+ por línea si venía)
    pct_doc = pct
    tipos_linea = []
    for art in arts:
        pct_l = _num_seguro_local(art.get("iva_porcentaje"), -1)
        if pct_l < 0:
            art["iva_porcentaje"] = pct_doc
            art["tipo_iva"] = _tipo_iva_desde_porcentaje(pct_doc, art.get("tipo_iva") or out.get("tipo_iva"))
        else:
            art["tipo_iva"] = _tipo_iva_desde_porcentaje(pct_l, art.get("tipo_iva"))
        art["iva_etiqueta"] = _etiqueta_tipo_iva(art.get("iva_porcentaje"), art.get("tipo_iva"))
        tipos_linea.append(art["tipo_iva"])
    tipos_unicos = sorted({t for t in tipos_linea if t})
    if len(tipos_unicos) > 1:
        out["tipo_iva"] = "mixto"
    else:
        out["tipo_iva"] = _tipo_iva_desde_porcentaje(pct_doc, out.get("tipo_iva") or (tipos_unicos[0] if tipos_unicos else None))
    out["iva_etiqueta"] = _etiqueta_tipo_iva(pct_doc if out["tipo_iva"] != "mixto" else None, out["tipo_iva"])
    if not out.get("tipo_documento"):
        out["tipo_documento"] = "factura" if origen_tipo in {"documento", "texto"} else "ticket"
    return out


def _limpiar_resultado_ia(data, origen_tipo="ticket"):
    if not isinstance(data, dict):
        return data
    arts = []
    for a in data.get("articulos") or []:
        if not isinstance(a, dict):
            continue
        if _es_nombre_articulo_ejemplo(a.get("nombre")):
            continue
        arts.append(a)
    out = dict(data)
    out["articulos"] = arts
    prov = str(out.get("proveedor") or "").strip().lower()
    if prov in {"nombre del establecimiento", "string", "null", "none"}:
        out["proveedor"] = None
    return _asegurar_precios_con_iva(out, origen_tipo=origen_tipo)


def _peticion_gemini(contents, system_instruction=None, response_mime_type=None, max_tokens=1200, temperature=0.2, api_key=None, model=None, timeout=90, tools=None):
    clave = (api_key or IA_API_KEY or "").strip()
    if not clave:
        raise RuntimeError("No hay API key configurada")
    global _GEMINI_ULTIMO_MODELO
    modelo_solicitado = (model or "").strip() or _gemini_model_activo(api_key=clave, modelo_preferido=IA_MODEL or None)
    if _gemini_modelo_retirado(modelo_solicitado):
        modelo_solicitado = _gemini_model_activo(api_key=clave, modelo_preferido=None) or _GEMINI_MODELO_POR_DEFECTO
    payload = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        },
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    if response_mime_type:
        payload["generationConfig"]["responseMimeType"] = response_mime_type
    if tools:
        payload["tools"] = tools

    def _enviar(modelo_en_uso):
        global _GEMINI_ULTIMO_MODELO
        req = urllib.request.Request(
            _gemini_endpoint(model=modelo_en_uso, api_key=clave),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            datos = json.loads(resp.read().decode("utf-8", "ignore"))
            _GEMINI_ULTIMO_MODELO = modelo_en_uso
            if not _gemini_modelo_retirado(modelo_en_uso):
                _GEMINI_MODEL_CACHE[clave or "default"] = modelo_en_uso
            return datos

    def _reintentar_modelos(modelo_inicial, detalle_inicial, solo_503=False):
        cache_key = clave or "default"
        _GEMINI_MODEL_CACHE.pop(cache_key, None)
        candidatos = []
        sugerido = _gemini_modelo_sugerido(detalle_inicial)
        if sugerido:
            candidatos.append(sugerido)
        for m in _gemini_candidatos(None):
            if m not in candidatos:
                candidatos.append(m)
        ultimo_detalle = detalle_inicial
        ultimo_reason = ""
        for alt in candidatos:
            if not alt or alt == modelo_inicial or _gemini_modelo_retirado(alt):
                continue
            try:
                return _enviar(alt)
            except urllib.error.HTTPError as e_alt:
                detalle_alt = e_alt.read().decode("utf-8", "ignore") if hasattr(e_alt, "read") else ""
                ultimo_detalle = detalle_alt or ultimo_detalle
                ultimo_reason = e_alt.reason or str(e_alt)
                if solo_503 and e_alt.code == 503:
                    continue
                if _gemini_hay_que_cambiar_modelo(e_alt.code, detalle_alt):
                    continue
                raise RuntimeError(f"Error de Gemini: {ultimo_reason} {detalle_alt}".strip())
        if solo_503:
            raise RuntimeError(f"Gemini no disponible temporalmente (503). {ultimo_detalle}".strip())
        raise RuntimeError(f"Error de Gemini: modelo no disponible ({modelo_inicial}). {ultimo_detalle}".strip())

    try:
        raw = _enviar(modelo_solicitado)
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", "ignore") if hasattr(e, "read") else ""
        if e.code == 401:
            raise RuntimeError(f"La API key de .env fue rechazada por Gemini (401). Revisa TICKET_CLAVE_API. {detalle}".strip())
        if e.code == 429:
            retry_delay = 0
            try:
                payload_error = json.loads(detalle or "{}")
                retry_info = (payload_error.get("error") or {}).get("details") or []
                for item in retry_info:
                    if isinstance(item, dict) and item.get("@type", "").endswith("RetryInfo"):
                        retry_delay = item.get("retryDelay", "0s")
                        break
            except Exception:
                pass
            raise RuntimeError(f"Gemini sin cuota temporal (429). Reintenta en {retry_delay or 'unos segundos'}. {detalle}".strip())
        if e.code == 503:
            return _reintentar_modelos(modelo_solicitado, detalle, solo_503=True)
        if _gemini_hay_que_cambiar_modelo(e.code, detalle):
            return _reintentar_modelos(modelo_solicitado, detalle)
        raise RuntimeError(f"Error de Gemini: {e.reason or str(e)} {detalle}".strip())
    return raw


def _parse_numero(texto):
    if texto is None:
        return 0.0
    valor = str(texto).strip().replace(" ", "")
    if not valor:
        return 0.0
    if valor.count(",") and valor.count("."):
        if valor.rfind(",") > valor.rfind("."):
            valor = valor.replace(".", "").replace(",", ".")
        else:
            valor = valor.replace(",", "")
    else:
        valor = valor.replace(",", ".")
    try:
        return float(valor)
    except Exception:
        return 0.0
def ollama_disponible():
    try:
        req = urllib.request.Request(f"{OLLAMA_URL}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status < 400
    except Exception:
        return False


def ollama_model_preferido():
    try:
        req = urllib.request.Request(f"{OLLAMA_URL}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=4) as resp:
            datos = json.loads(resp.read().decode("utf-8"))
        modelos = [m.get("name") or m.get("model") for m in datos.get("models", []) if m.get("name") or m.get("model")]
        candidatos = [OLLAMA_MODEL, "llama3.2:3b", "carpintero:latest", "llama3.2:latest", "TinyLlama:latest"]
        for candidato in candidatos:
            if candidato in modelos:
                return candidato
        return modelos[0] if modelos else OLLAMA_MODEL
    except Exception:
        return OLLAMA_MODEL


def ollama_chat(messages, model=None, format_schema=None):
    payload = {
        "model": model or ollama_model_preferido(),
        "messages": messages,
        "stream": False,
        "options": {
            "num_predict": 128,
            "temperature": 0.2,
        },
    }
    if format_schema is not None:
        payload["format"] = format_schema

    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def prompt_contexto_faena(faena_id):
    if not faena_id:
        return None
    conn = get_connection()
    try:
        faena = conn.execute(
            """
            SELECT f.*, c.nombre AS cliente_nombre, c.telefono AS cliente_telefono,
                   i.nombre AS intermediario_nombre
            FROM faenas f
            LEFT JOIN clientes c ON f.cliente_id = c.id
            LEFT JOIN intermediarios i ON f.intermediario_id = i.id
            WHERE f.id = ?
            """,
            (faena_id,)
        ).fetchone()
        if not faena:
            return None
        anotaciones = conn.execute(
            "SELECT * FROM anotaciones WHERE faena_id=? ORDER BY fecha DESC",
            (faena_id,)
        ).fetchall()
        gastos = conn.execute(
            "SELECT * FROM gastos_faena WHERE faena_id=? ORDER BY fecha DESC, id DESC",
            (faena_id,)
        ).fetchall()
    finally:
        conn.close()

    return {
        "faena": fila_a_dict(faena),
        "anotaciones": filas_a_lista(anotaciones),
        "gastos": filas_a_lista(gastos),
    }


def buscar_materiales_catalogo(descripcion):
    texto = (descripcion or "").strip().lower()
    if not texto:
        return [], []

    palabras = [p for p in re.split(r"[^\wáéíóúüñÁÉÍÓÚÜÑ]+", texto) if len(p) > 2]
    conn = get_connection()
    try:
        materiales = conn.execute(
            """
            SELECT m.id, m.nombre, m.unidad, m.categoria,
                   MIN(p.precio_unitario) AS precio_min,
                   (
                       SELECT p2.proveedor
                       FROM precios p2
                       WHERE p2.material_id = m.id
                       ORDER BY p2.precio_unitario ASC
                       LIMIT 1
                   ) AS proveedor_min
            FROM materiales m
            LEFT JOIN precios p ON p.material_id = m.id
            GROUP BY m.id
            ORDER BY m.categoria, m.nombre
            """
        ).fetchall()
    finally:
        conn.close()

    resultados = []
    vistos = set()
    for fila in materiales:
        nombre = (fila["nombre"] or "").strip()
        hay_match = any(p in nombre.lower() for p in palabras) or any(p in (fila["categoria"] or "").lower() for p in palabras)
        if hay_match:
            item = fila_a_dict(fila)
            item["cantidad_sugerida"] = 1
            resultados.append(item)
            vistos.add(nombre.lower())

    no_encontrados = [p for p in palabras if not any(p in nombre.lower() for nombre in vistos)]
    return resultados[:20], no_encontrados[:12]


# -------------------- RUTAS PRINCIPALES --------------------
@app.route("/static/<path:filename>")
def static_files(filename):
    return send_from_directory(os.path.join(APP_DIR, "static"), filename)

@app.route("/")
@app.route("/index.html")
def index():
    # En el PC: API local (misma MySQL). En la nube: PUBLIC_BASE_URL.
    api_base = _url_api_publica() if en_servidor_nube() else ""
    resp = make_response(render_template("index.html", faenas_api_base=api_base))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp

def _url_api_publica():
    base = (PUBLIC_BASE_URL or "").rstrip("/")
    return f"{base}/api" if base else ""

_CLIENTES_BACKFILL_HECHO = False

@app.route("/movil2")
def movil2():
    # En el PC: API local (tickets/Jimmi más fiables). En la nube: PUBLIC_BASE_URL.
    api_base = _url_api_publica() if en_servidor_nube() else ""
    resp = make_response(render_template("movil2.html", faenas_api_base=api_base))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp

@app.route("/movil")
@app.route("/movil4")
def movil_obsoleto():
    return redirect("/movil2", code=301)

@app.route("/api/info/ip", methods=["GET"])
def get_ip():
    ips = []
    try:
        hostname = socket.gethostname()
        infos = socket.getaddrinfo(hostname, None)
        for info in infos:
            ip = info[4][0]
            if ":" not in ip and not ip.startswith("127.") and not ip.startswith("172."):
                ips.append(ip)
    except Exception:
        pass
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith("172."):
                ips.append(ip)
        except Exception:
            pass
    ip_final = ips[0] if ips else "127.0.0.1"
    url_local = f"http://{ip_final}:{PORT}/movil2"
    url_publica = f"{PUBLIC_BASE_URL}/movil2" if PUBLIC_BASE_URL else url_local
    return jsonify({"ok": True, "data": {"ip": ip_final, "url": url_publica, "url_local": url_local, "url_publica": PUBLIC_BASE_URL, "todas": ips}})


@app.route("/api/info/ocr", methods=["GET"])
def get_ocr_info():
    ruta = ""
    if pytesseract is not None:
        ruta = str(getattr(pytesseract.pytesseract, "tesseract_cmd", "") or "")
        if ruta and not os.path.exists(ruta):
            ruta = ""
        if not ruta:
            ruta = shutil.which("tesseract") or ""
        if not ruta:
            for cand in (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            ):
                if os.path.exists(cand):
                    ruta = cand
                    break
    return jsonify({
        "ok": True,
        "data": {
            "tesseract": bool(ruta and os.path.exists(ruta)),
            "ruta": ruta or "",
            "nube": bool(en_servidor_nube()),
            "cola_pc": _url_cola_ocr_pc() if not en_servidor_nube() else "",
            "colas_pc": _urls_cola_ocr_pc() if not en_servidor_nube() else [],
        },
    })


@app.route("/api/info/db", methods=["GET"])
def get_db_info():
    return jsonify({"ok": True, "data": get_db_status()})

@app.route("/api/info/storage", methods=["GET"])
def get_storage_info():
    from config import OBJECT_STORAGE_BUCKET, OBJECT_STORAGE_ENDPOINT, OBJECT_STORAGE_PUBLIC_BASE_URL
    ok, err = (False, r2_error())
    if r2_activo():
        ok, err = probar_conexion()
    return jsonify({"ok": True, "data": {
        "r2_activo": r2_activo(),
        "r2_conectado": ok,
        "error": err,
        "bucket": OBJECT_STORAGE_BUCKET or "",
        "endpoint": OBJECT_STORAGE_ENDPOINT or "",
        "public_url": OBJECT_STORAGE_PUBLIC_BASE_URL or "",
        "configurable": not en_servidor_nube(),
    }})

@app.route("/api/config/r2", methods=["POST"])
def guardar_config_r2():
    if en_servidor_nube():
        return jsonify({"ok": False, "error": "En Render las claves van en Environment. En el PC abre http://127.0.0.1:5000"}), 400
    datos = request.json or {}
    endpoint = (datos.get("endpoint") or "").strip().rstrip("/")
    bucket = (datos.get("bucket") or "").strip()
    access = (datos.get("access_key") or "").strip()
    secret = (datos.get("secret_key") or "").strip()
    public_url = (datos.get("public_url") or "").strip().rstrip("/")
    if not endpoint or not bucket:
        return jsonify({"ok": False, "error": "Faltan endpoint y bucket"}), 400
    if not access or not secret:
        from config import OBJECT_STORAGE_ACCESS_KEY, OBJECT_STORAGE_SECRET_KEY
        access = access or OBJECT_STORAGE_ACCESS_KEY
        secret = secret or OBJECT_STORAGE_SECRET_KEY
    if not access or not secret:
        return jsonify({"ok": False, "error": "Faltan access key y secret key"}), 400
    claves = [
        "OBJECT_STORAGE_BACKEND", "OBJECT_STORAGE_ENDPOINT", "OBJECT_STORAGE_BUCKET",
        "OBJECT_STORAGE_PUBLIC_BASE_URL", "OBJECT_STORAGE_ACCESS_KEY", "OBJECT_STORAGE_SECRET_KEY",
    ]
    anteriores = {k: os.environ.get(k) for k in claves}
    os.environ["OBJECT_STORAGE_BACKEND"] = "r2"
    os.environ["OBJECT_STORAGE_ENDPOINT"] = endpoint
    os.environ["OBJECT_STORAGE_BUCKET"] = bucket
    os.environ["OBJECT_STORAGE_PUBLIC_BASE_URL"] = public_url
    os.environ["OBJECT_STORAGE_ACCESS_KEY"] = access
    os.environ["OBJECT_STORAGE_SECRET_KEY"] = secret
    from config import recargar_almacenamiento
    recargar_almacenamiento()
    reiniciar_cliente()
    ok, err = probar_conexion()
    if not ok:
        for k, v in anteriores.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        recargar_almacenamiento()
        reiniciar_cliente()
        return jsonify({"ok": False, "error": err or "No se pudo conectar a Cloudflare"}), 400
    escribir_env_r2({
        "OBJECT_STORAGE_BACKEND": "r2",
        "OBJECT_STORAGE_ENDPOINT": endpoint,
        "OBJECT_STORAGE_BUCKET": bucket,
        "OBJECT_STORAGE_PUBLIC_BASE_URL": public_url,
        "OBJECT_STORAGE_ACCESS_KEY": access,
        "OBJECT_STORAGE_SECRET_KEY": secret,
    })
    return jsonify({"ok": True, "data": {"r2_conectado": True, "bucket": bucket}})

# -------------------- INTERMEDIARIOS --------------------
@app.route("/api/intermediarios", methods=["GET"])
def get_intermediarios():
    conn = get_connection()
    filas = conn.execute("SELECT * FROM intermediarios ORDER BY id").fetchall()
    conn.close()
    return jsonify({"ok": True, "data": filas_a_lista(filas)})

@app.route("/api/intermediarios", methods=["POST"])
def crear_intermediario():
    datos = request.json
    nombre = datos.get("nombre", "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO intermediarios (nombre, telefono, email) VALUES (?, ?, ?)",
        (nombre, datos.get("telefono", ""), datos.get("email", ""))
    )
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": nuevo_id, "nombre": nombre}})

@app.route("/api/intermediarios/<int:id>", methods=["PUT"])
def editar_intermediario(id):
    if id == 0:
        return jsonify({"ok": False, "error": "El intermediario 0 no se puede editar"}), 400
    datos = request.json
    conn = get_connection()
    conn.execute(
        "UPDATE intermediarios SET nombre=?, telefono=?, email=? WHERE id=?",
        (datos.get("nombre"), datos.get("telefono", ""), datos.get("email", ""), id)
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# -------------------- CLIENTES --------------------
@app.route("/api/clientes", methods=["GET"])
def get_clientes():
    global _CLIENTES_BACKFILL_HECHO
    conn = get_connection()
    if not _CLIENTES_BACKFILL_HECHO:
        try:
            _completar_datos_faenas_en_clientes(conn.cursor(), mysql=_usar_mysql())
            conn.commit()
            _CLIENTES_BACKFILL_HECHO = True
        except Exception:
            pass
    filas = conn.execute("""
        SELECT c.*, i.nombre AS intermediario_nombre
        FROM clientes c
        LEFT JOIN intermediarios i ON c.intermediario_id = i.id
        ORDER BY c.nombre
    """).fetchall()
    conn.close()
    return jsonify({"ok": True, "data": filas_a_lista(filas)})

@app.route("/api/clientes", methods=["POST"])
def crear_cliente():
    datos = request.json
    nombre = datos.get("nombre", "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO clientes (nombre, telefono, direccion, email, intermediario_id, notas) VALUES (?, ?, ?, ?, ?, ?)",
        (
            nombre,
            datos.get("telefono", ""),
            datos.get("direccion", ""),
            datos.get("email", ""),
            datos.get("intermediario_id", 0),
            datos.get("notas", "")
        )
    )
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": nuevo_id, "nombre": nombre}})

@app.route("/api/clientes/<int:id>", methods=["PUT"])
def editar_cliente(id):
    datos = request.json or {}
    conn = get_connection()
    fila = conn.execute("SELECT * FROM clientes WHERE id=?", (id,)).fetchone()
    if not fila:
        conn.close()
        return jsonify({"ok": False, "error": "Cliente no encontrado"}), 404
    actual = fila_a_dict(fila)
    # Solo sobrescribe campos enviados; evita borrar dirección/teléfono si el cliente no los manda
    nombre = datos["nombre"] if "nombre" in datos else (actual.get("nombre") or "")
    if not str(nombre or "").strip():
        conn.close()
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    telefono = datos["telefono"] if "telefono" in datos else (actual.get("telefono") or "")
    direccion = datos["direccion"] if "direccion" in datos else (actual.get("direccion") or "")
    email = datos["email"] if "email" in datos else (actual.get("email") or "")
    intermediario_id = datos["intermediario_id"] if "intermediario_id" in datos else (actual.get("intermediario_id") or 0)
    notas = datos["notas"] if "notas" in datos else (actual.get("notas") or "")
    conn.execute("""
        UPDATE clientes
        SET nombre=?, telefono=?, direccion=?, email=?, intermediario_id=?, notas=?
        WHERE id=?
    """, (nombre, telefono or "", direccion or "", email or "", intermediario_id or 0, notas or "", id))
    # Propagar dirección a faenas del cliente que la tengan vacía
    dir_limpia = (direccion or "").strip()
    if dir_limpia:
        try:
            conn.execute(
                """
                UPDATE faenas
                SET direccion=?
                WHERE cliente_id=? AND TRIM(COALESCE(direccion, '')) = ''
                """,
                (dir_limpia, id),
            )
        except Exception:
            pass
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/clientes/<int:id>", methods=["DELETE"])
def eliminar_cliente(id):
    conn = get_connection()
    fila = conn.execute("SELECT id, nombre FROM clientes WHERE id=?", (id,)).fetchone()
    if not fila:
        conn.close()
        return jsonify({"ok": False, "error": "Cliente no encontrado"}), 404
    try:
        n_faenas = int(conn.execute(
            "SELECT COUNT(*) AS n FROM faenas WHERE cliente_id=?", (id,)
        ).fetchone()["n"] or 0)
    except Exception:
        n_faenas = 0
    if n_faenas > 0:
        conn.close()
        return jsonify({
            "ok": False,
            "error": f"No se puede eliminar: tiene {n_faenas} faena{'s' if n_faenas != 1 else ''} asociada{'s' if n_faenas != 1 else ''}. Reasigna o termina esas faenas primero."
        }), 400
    conn.execute("DELETE FROM clientes WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# -------------------- FAENAS --------------------

def _conn_para_faena(faena_id):
    """Devuelve la conexión donde vive la faena (nube activa o SQLite archivado)."""
    conn = get_connection()
    existe = conn.execute("SELECT id FROM faenas WHERE id=?", (faena_id,)).fetchone()
    if existe:
        return conn
    conn.close()
    return get_sqlite_local()


def _omitir_sync_faena(faena_id):
    """Motivo para no sincronizar a una faena (archivada o ya no existe)."""
    if not faena_id:
        return "no_encontrada"
    conn = get_connection()
    fila = conn.execute("SELECT id, archivada FROM faenas WHERE id=?", (faena_id,)).fetchone()
    conn.close()
    if not fila:
        conn2 = get_sqlite_local()
        fila = conn2.execute("SELECT id, archivada FROM faenas WHERE id=?", (faena_id,)).fetchone()
        conn2.close()
    if not fila:
        return "no_encontrada"
    try:
        if int(fila["archivada"] or 0) == 1:
            return "archivada"
    except (TypeError, ValueError):
        pass
    return None

def _totales_presupuesto_incluido(conn, ids):
    """Suma de partidas incluidas por faena (mismo criterio que sync/datos)."""
    if not ids:
        return {}
    placeholders = ",".join(["?"] * len(ids))
    try:
        filas = conn.execute(
            f"""
            SELECT faena_id, COALESCE(SUM(total), 0) AS total
            FROM presupuestos_faena
            WHERE faena_id IN ({placeholders}) AND COALESCE(incluido, 1) <> 0
            GROUP BY faena_id
            """,
            list(ids),
        ).fetchall()
    except Exception:
        try:
            filas = conn.execute(
                f"""
                SELECT faena_id, COALESCE(SUM(total), 0) AS total
                FROM presupuestos_faena
                WHERE faena_id IN ({placeholders})
                GROUP BY faena_id
                """,
                list(ids),
            ).fetchall()
        except Exception:
            return {}
    out = {}
    for fila in filas:
        try:
            out[fila["faena_id"]] = float(fila["total"] or 0)
        except (TypeError, ValueError, KeyError):
            continue
    return out


def _enriquecer_faenas_con_total_presupuesto(conn, lista):
    ids = [f.get("id") for f in lista if f.get("id") is not None]
    totales = _totales_presupuesto_incluido(conn, ids)
    for f in lista:
        fid = f.get("id")
        if fid in totales:
            total = totales[fid]
            f["total_incluido"] = total
            f["importe"] = total
        else:
            try:
                f["total_incluido"] = float(f.get("importe") or 0)
            except (TypeError, ValueError):
                f["total_incluido"] = 0.0
    return lista


@app.route("/api/faenas", methods=["GET"])
def get_faenas():
    conn = get_connection()
    filas = conn.execute("""
        SELECT f.*, c.nombre AS cliente_nombre, c.telefono AS cliente_telefono, c.direccion AS cliente_direccion, i.nombre AS intermediario_nombre
        FROM faenas f
        LEFT JOIN clientes c ON f.cliente_id = c.id
        LEFT JOIN intermediarios i ON f.intermediario_id = i.id
        WHERE f.archivada = 0
        ORDER BY f.id DESC
    """).fetchall()
    lista = filas_a_lista(filas)
    _enriquecer_faenas_con_total_presupuesto(conn, lista)
    conn.close()
    return jsonify({"ok": True, "data": lista})

@app.route("/api/faenas/archivadas", methods=["GET"])
def get_faenas_archivadas():
    conn = get_connection()
    filas = conn.execute("""
        SELECT f.*, c.nombre AS cliente_nombre, c.telefono AS cliente_telefono, c.direccion AS cliente_direccion, i.nombre AS intermediario_nombre
        FROM faenas f
        LEFT JOIN clientes c ON f.cliente_id = c.id
        LEFT JOIN intermediarios i ON f.intermediario_id = i.id
        WHERE f.archivada = 1
        ORDER BY f.id DESC
    """).fetchall()
    lista = filas_a_lista(filas)
    _enriquecer_faenas_con_total_presupuesto(conn, lista)
    conn.close()
    return jsonify({"ok": True, "data": lista})

@app.route("/api/faenas/<int:id>", methods=["GET"])
def get_faena(id):
    _SQL = """
        SELECT f.*, c.nombre AS cliente_nombre, c.telefono AS cliente_telefono, c.direccion AS cliente_direccion, i.nombre AS intermediario_nombre
        FROM faenas f
        LEFT JOIN clientes c ON f.cliente_id = c.id
        LEFT JOIN intermediarios i ON f.intermediario_id = i.id
        WHERE f.id = ?
    """
    conn = get_connection()
    fila = conn.execute(_SQL, (id,)).fetchone()
    conn.close()
    if not fila:
        conn2 = get_sqlite_local()
        fila = conn2.execute(_SQL, (id,)).fetchone()
        conn2.close()
    if not fila:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    return jsonify({"ok": True, "data": fila_a_dict(fila)})

@app.route("/api/faenas", methods=["POST"])
def crear_faena():
    datos = request.json
    cliente_id = datos.get("cliente_id")
    if not cliente_id:
        return jsonify({"ok": False, "error": "El cliente es obligatorio"}), 400
    conn = get_connection()
    cliente = conn.execute(
        "SELECT nombre, intermediario_id, direccion FROM clientes WHERE id=?",
        (cliente_id,),
    ).fetchone()
    if not cliente:
        conn.close()
        return jsonify({"ok": False, "error": "Cliente no encontrado"}), 404
    intermediario_id = cliente["intermediario_id"]
    if intermediario_id is None or intermediario_id == "":
        intermediario_id = 0
    numero = generar_numero_faena(intermediario_id, cliente_id, conn)
    carpeta = crear_carpeta_faena(numero, cliente["nombre"])
    carpeta = crear_carpeta_faena(numero, cliente["nombre"])
    direccion = (datos.get("direccion") or "").strip() or (cliente["direccion"] or "").strip()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO faenas
            (numero, cliente_id, intermediario_id, direccion, tipo_trabajo, importe, fecha_inicio, carpeta, fase)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        numero,
        cliente_id,
        intermediario_id,
        direccion,
        datos.get("tipo_trabajo", ""),
        datos.get("importe", 0),
        datos.get("fecha_inicio", ""),
        carpeta,
        datos.get("fase") or "medicion",
    ))
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": nuevo_id, "numero": numero, "carpeta": carpeta}})

@app.route("/api/faenas/<int:id>", methods=["PUT"])
def editar_faena(id):
    datos = request.json or {}
    conn = get_connection()
    fila = conn.execute("SELECT id, cliente_id FROM faenas WHERE id=?", (id,)).fetchone()
    if not fila:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    direccion = datos.get("direccion", "")
    conn.execute("""
        UPDATE faenas
        SET direccion=?, tipo_trabajo=?, importe=?, fecha_inicio=?
        WHERE id=?
    """, (
        direccion,
        datos.get("tipo_trabajo", ""),
        datos.get("importe", 0),
        datos.get("fecha_inicio", ""),
        id
    ))
    # Si el cliente no tiene dirección, rellenarla con la de la faena
    dir_limpia = (direccion or "").strip()
    cliente_id = fila["cliente_id"]
    if cliente_id and dir_limpia:
        try:
            cli = conn.execute(
                "SELECT direccion FROM clientes WHERE id=?", (cliente_id,)
            ).fetchone()
            if cli and not str(cli["direccion"] or "").strip():
                conn.execute(
                    "UPDATE clientes SET direccion=? WHERE id=?",
                    (dir_limpia, cliente_id),
                )
        except Exception:
            pass
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/faenas/<int:id>", methods=["DELETE"])
def eliminar_faena(id):
    conn = get_connection()
    faena = conn.execute("SELECT * FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    faena = fila_a_dict(faena)
    carpetas = []
    resuelta = _resolver_carpeta_local(faena)
    if resuelta:
        carpetas.append(resuelta)
    raw = (faena.get("carpeta") or "").strip()
    if raw and raw not in carpetas:
        carpetas.append(raw)
    for sql in (
        "DELETE FROM anotaciones WHERE faena_id=?",
        "DELETE FROM gastos_faena WHERE faena_id=?",
        "DELETE FROM fotos_faena WHERE faena_id=?",
        "DELETE FROM presupuestos_faena WHERE faena_id=?",
        "DELETE FROM book_fotos WHERE faena_id=?",
        "DELETE FROM archivos_faena WHERE faena_id=?",
        "DELETE FROM tiempos_faena WHERE faena_id=?",
        "DELETE FROM cobros_faena WHERE faena_id=?",
    ):
        try:
            conn.execute(sql, (id,))
        except Exception:
            pass
    conn.execute("DELETE FROM faenas WHERE id=?", (id,))
    conn.commit()
    conn.close()
    for carpeta in carpetas:
        if carpeta and os.path.isdir(carpeta):
            try:
                shutil.rmtree(carpeta, ignore_errors=False)
            except Exception:
                try:
                    shutil.rmtree(carpeta, ignore_errors=True)
                except Exception:
                    pass
    return jsonify({"ok": True})

FASES_ACTIVAS = ("medicion", "presupuestada", "aplazada", "en_proceso")
FASES_ARCHIVO = ("terminada", "no_aceptada")
FASES_VALIDAS = FASES_ACTIVAS + FASES_ARCHIVO


def _importe_para_terminar(conn, faena_id, importe_actual):
    try:
        actual = float(importe_actual or 0)
    except (TypeError, ValueError):
        actual = 0
    if actual > 0:
        return actual
    total = 0
    try:
        total = float(conn.execute(
            "SELECT COALESCE(SUM(total),0) AS t FROM presupuestos_faena WHERE faena_id=? AND COALESCE(incluido,1)<>0",
            (faena_id,),
        ).fetchone()["t"] or 0)
    except Exception:
        total = 0
    if not total:
        try:
            total = float(conn.execute(
                "SELECT COALESCE(SUM(total),0) AS t FROM gastos_faena WHERE faena_id=? AND LOWER(COALESCE(tipo,''))='presupuesto'",
                (faena_id,),
            ).fetchone()["t"] or 0)
        except Exception:
            total = 0
    return total


def _terminar_faena(id, fase_archivo="terminada"):
    if fase_archivo not in FASES_ARCHIVO:
        fase_archivo = "terminada"
    conn = get_connection()
    faena = conn.execute("SELECT * FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    faena = fila_a_dict(faena)
    importe = _importe_para_terminar(conn, id, faena.get("importe"))
    try:
        conn.execute(
            "UPDATE faenas SET archivada=1, fase=?, importe=? WHERE id=?",
            (fase_archivo, importe, id),
        )
    except Exception:
        conn.execute("UPDATE faenas SET archivada=1 WHERE id=?", (id,))
    conn.commit()
    conn.close()
    try:
        extraer_referencia_faena(id)
    except Exception:
        pass
    zip_local = ""
    zip_error = ""
    try:
        zip_local = _guardar_zip_faena_en_datos(id) or ""
    except Exception as exc:
        zip_error = str(exc)
    data = {
        "zip": f"/api/faenas/{id}/archivo-zip",
        "zip_local": zip_local,
        "importe": importe,
        "fase": fase_archivo,
    }
    if zip_error and not zip_local:
        data["zip_error"] = zip_error
    return jsonify({"ok": True, "data": data})


@app.route("/api/faenas/<int:id>/archivar", methods=["POST"])
def archivar_faena(id):
    body = request.json or {}
    fase = (body.get("fase") or "terminada").strip()
    if fase not in FASES_ARCHIVO:
        fase = "terminada"
    return _terminar_faena(id, fase)


@app.route("/api/faenas/<int:id>/fase", methods=["PUT"])
def cambiar_fase_faena(id):
    fase = ((request.json or {}).get("fase") or "").strip()
    if fase not in FASES_VALIDAS:
        return jsonify({"ok": False, "error": "Fase no válida"}), 400
    if fase in FASES_ARCHIVO:
        return _terminar_faena(id, fase)
    conn = get_connection()
    faena = conn.execute("SELECT id FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    try:
        conn.execute("UPDATE faenas SET fase=?, archivada=0 WHERE id=?", (fase, id))
    except Exception:
        conn.close()
        return jsonify({"ok": False, "error": "No se pudo guardar la fase"}), 500
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"fase": fase}})


CATEGORIAS_TIEMPO = ("medicion_diseno", "compras_gestion", "trabajo")


def _fila_tiempo(fila):
    if not fila:
        return None
    d = fila_a_dict(fila)
    return d


def _tiempo_activo(conn, faena_id=None):
    try:
        if faena_id:
            return conn.execute(
                "SELECT * FROM tiempos_faena WHERE faena_id=? AND COALESCE(fin,'')='' ORDER BY id DESC LIMIT 1",
                (faena_id,),
            ).fetchone()
        return conn.execute(
            "SELECT * FROM tiempos_faena WHERE COALESCE(fin,'')='' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except Exception:
        return None


def _clave_sesion_tiempo(faena_id, categoria, inicio, fin):
    return (
        int(faena_id or 0),
        str(categoria or "").strip(),
        str(inicio or "").strip(),
        str(fin or "").strip(),
    )


def _existe_sesion_tiempo(conn, faena_id, categoria, inicio, fin):
    fila = conn.execute(
        "SELECT id FROM tiempos_faena WHERE faena_id=? AND categoria=? AND inicio=? AND fin=? LIMIT 1",
        (faena_id, categoria, inicio, fin),
    ).fetchone()
    return fila is not None


def _deduplicar_tiempos(conn, faena_id=None):
    """Deja una sola fila por (faena_id, categoria, inicio, fin); conserva el id más bajo."""
    if faena_id:
        filas = filas_a_lista(conn.execute(
            "SELECT id, faena_id, categoria, inicio, fin FROM tiempos_faena WHERE faena_id=? ORDER BY id ASC",
            (faena_id,),
        ).fetchall())
    else:
        filas = filas_a_lista(conn.execute(
            "SELECT id, faena_id, categoria, inicio, fin FROM tiempos_faena ORDER BY id ASC"
        ).fetchall())
    vistos = set()
    borrar = []
    for f in filas:
        clave = _clave_sesion_tiempo(f.get("faena_id"), f.get("categoria"), f.get("inicio"), f.get("fin"))
        if clave in vistos:
            borrar.append(int(f.get("id")))
        else:
            vistos.add(clave)
    for tid in borrar:
        conn.execute("DELETE FROM tiempos_faena WHERE id=?", (tid,))
    return {"conservados": len(vistos), "eliminados": len(borrar)}


@app.route("/api/tiempos/activo", methods=["GET"])
def tiempos_activo():
    conn = get_connection()
    try:
        fila = _tiempo_activo(conn)
        return jsonify({"ok": True, "data": _fila_tiempo(fila)})
    finally:
        conn.close()


@app.route("/api/tiempos/limpiar-duplicados", methods=["POST"])
def limpiar_duplicados_tiempos():
    datos = request.json or {}
    faena_id = _parse_faena_id_seguro(datos.get("faena_id")) if datos.get("faena_id") is not None else None
    conn = get_connection()
    try:
        resumen = _deduplicar_tiempos(conn, faena_id)
        conn.commit()
        return jsonify({"ok": True, "data": resumen})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/faenas/<int:id>/tiempos", methods=["GET"])
def listar_tiempos(id):
    conn = get_connection()
    try:
        sesiones = filas_a_lista(conn.execute(
            "SELECT * FROM tiempos_faena WHERE faena_id=? ORDER BY id DESC LIMIT 80",
            (id,),
        ).fetchall())
        totales = filas_a_lista(conn.execute(
            "SELECT categoria, SUM(minutos) AS minutos FROM tiempos_faena WHERE faena_id=? AND COALESCE(fin,'')<>'' GROUP BY categoria",
            (id,),
        ).fetchall())
        activo = _fila_tiempo(_tiempo_activo(conn, id))
        return jsonify({"ok": True, "data": {"sesiones": sesiones, "totales": totales, "activo": activo}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/faenas/<int:faena_id>/tiempos/<int:tid>", methods=["DELETE"])
def eliminar_tiempo(faena_id, tid):
    conn = get_connection()
    try:
        fila = conn.execute(
            "SELECT id, faena_id FROM tiempos_faena WHERE id=? AND faena_id=?",
            (tid, faena_id),
        ).fetchone()
        if not fila:
            return jsonify({"ok": False, "error": "Tiempo no encontrado"}), 404
        conn.execute("DELETE FROM tiempos_faena WHERE id=? AND faena_id=?", (tid, faena_id))
        conn.commit()
        return jsonify({"ok": True, "data": {"id": tid, "faena_id": faena_id}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/faenas/<int:id>/tiempos/iniciar", methods=["POST"])
def iniciar_tiempo(id):
    datos = request.json or {}
    categoria = (datos.get("categoria") or "").strip()
    if categoria not in CATEGORIAS_TIEMPO:
        return jsonify({"ok": False, "error": "Categoría no válida"}), 400
    conn = get_connection()
    try:
        faena = conn.execute("SELECT id FROM faenas WHERE id=?", (id,)).fetchone()
        if not faena:
            return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
        activo = _tiempo_activo(conn)
        if activo:
            act = fila_a_dict(activo)
            if int(act.get("faena_id") or 0) != id:
                return jsonify({"ok": False, "error": "Ya hay un cronómetro en marcha en otra faena", "data": act}), 409
            if act.get("categoria") == categoria:
                return jsonify({"ok": True, "data": act})
            return jsonify({"ok": False, "error": "Para el cronómetro actual antes de cambiar de categoría", "data": act}), 409
        from datetime import datetime, timezone
        inicio = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO tiempos_faena (faena_id, categoria, inicio, fin, minutos, origen) VALUES (?, ?, ?, '', 0, ?)",
            (id, categoria, inicio, (datos.get("origen") or "movil")),
        )
        conn.commit()
        tid = cur.lastrowid
        fila = conn.execute("SELECT * FROM tiempos_faena WHERE id=?", (tid,)).fetchone()
        return jsonify({"ok": True, "data": _fila_tiempo(fila)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/faenas/<int:id>/tiempos/parar", methods=["POST"])
def parar_tiempo(id):
    conn = get_connection()
    try:
        activo = _tiempo_activo(conn, id) or _tiempo_activo(conn)
        if not activo:
            return jsonify({"ok": False, "error": "No hay cronómetro en marcha"}), 400
        act = fila_a_dict(activo)
        if int(act.get("faena_id") or 0) != id:
            return jsonify({"ok": False, "error": "El cronómetro activo es de otra faena"}), 409
        from datetime import datetime, timezone
        fin = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        minutos = 0
        try:
            ini = datetime.fromisoformat(str(act.get("inicio") or "").replace("Z", "+00:00"))
            minutos = max(0, (datetime.now(timezone.utc) - ini).total_seconds() / 60.0)
        except Exception:
            minutos = 0
        conn.execute(
            "UPDATE tiempos_faena SET fin=?, minutos=? WHERE id=?",
            (fin, round(minutos, 2), act.get("id")),
        )
        conn.commit()
        fila = conn.execute("SELECT * FROM tiempos_faena WHERE id=?", (act.get("id"),)).fetchone()
        return jsonify({"ok": True, "data": _fila_tiempo(fila)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/sync/tiempos", methods=["POST"])
def sync_tiempos():
    datos = request.json or {}
    items = datos.get("sesiones") or datos.get("tiempos") or []
    if not isinstance(items, list):
        return jsonify({"ok": False, "error": "Faltan sesiones"}), 400
    conn = get_connection()
    creados = 0
    omitidos = 0
    try:
        for it in items:
            if not isinstance(it, dict):
                continue
            faena_id = _parse_faena_id_seguro(it.get("faena_id"))
            categoria = (it.get("categoria") or "").strip()
            if not faena_id or categoria not in CATEGORIAS_TIEMPO:
                continue
            inicio = str(it.get("inicio") or "")
            fin = str(it.get("fin") or "")
            if not inicio or not fin:
                continue
            if _existe_sesion_tiempo(conn, faena_id, categoria, inicio, fin):
                omitidos += 1
                continue
            minutos = _to_float_seguro(it.get("minutos"))
            conn.execute(
                "INSERT INTO tiempos_faena (faena_id, categoria, inicio, fin, minutos, origen) VALUES (?, ?, ?, ?, ?, ?)",
                (faena_id, categoria, inicio, fin, minutos, it.get("origen") or "movil"),
            )
            creados += 1
        conn.commit()
        return jsonify({"ok": True, "data": {"creados": creados, "omitidos": omitidos}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


def _nombre_zip_faena(faena, faena_id):
    numero = str((faena or {}).get("numero") or faena_id).replace("/", "-").replace("\\", "-")
    numero = "".join(c for c in numero if c.isalnum() or c in "-_.") or str(faena_id)
    return f"faena_{numero}.zip"


def _construir_zip_faena(faena_id):
    """Genera el ZIP de una faena. Devuelve (bytes, nombre_archivo) o (None, error)."""
    import zipfile
    conn = _conn_para_faena(faena_id)
    fila = conn.execute("SELECT * FROM faenas WHERE id=?", (faena_id,)).fetchone()
    if not fila:
        conn.close()
        return None, "Faena no encontrada"
    faena = fila_a_dict(fila)
    cli = {}
    try:
        if faena.get("cliente_id") is not None:
            cli_fila = conn.execute(
                "SELECT nombre, telefono, direccion FROM clientes WHERE id=?",
                (faena.get("cliente_id"),),
            ).fetchone()
            cli = fila_a_dict(cli_fila) if cli_fila else {}
    except Exception:
        cli = {}
    try:
        pres = filas_a_lista(conn.execute(
            "SELECT * FROM presupuestos_faena WHERE faena_id=?", (faena_id,)
        ).fetchall())
    except Exception:
        pres = []
    aceptadas = [p for p in pres if _partida_incluida(p)]
    bloques, total_inc = agrupar_bloques_presupuesto(aceptadas)
    meta = {
        "version": 1,
        "numero": faena.get("numero") or "",
        "numero_original": faena.get("numero") or "",
        "cliente_nombre": cli.get("nombre") or "",
        "cliente_telefono": cli.get("telefono") or "",
        "direccion": faena.get("direccion") or cli.get("direccion") or "",
        "tipo_trabajo": faena.get("tipo_trabajo") or "",
        "importe": total_inc,
        "bloques": [
            {
                "nombre": b.get("nombre_db") or "",
                "partidas": [
                    {
                        "tipo": p.get("tipo") or "material",
                        "descripcion": p.get("descripcion") or "",
                        "cantidad": p.get("cantidad") or 1,
                        "precio_unitario": p.get("precio_unitario") or 0,
                        "total": p.get("total") or 0,
                    }
                    for p in (b.get("partidas") or [])
                ],
            }
            for b in bloques
        ],
    }
    fotos = filas_a_lista(conn.execute("SELECT * FROM fotos_faena WHERE faena_id=?", (faena_id,)).fetchall())
    archivos = []
    try:
        archivos = filas_a_lista(conn.execute("SELECT * FROM archivos_faena WHERE faena_id=?", (faena_id,)).fetchall())
    except Exception:
        archivos = []
    conn.close()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        lista_docs = []
        for foto in fotos:
            nombre = foto.get("nombre") or "foto.jpg"
            contenido = None
            ruta = foto.get("ruta_foto") or ""
            if ruta and os.path.exists(ruta):
                with open(ruta, "rb") as fh:
                    contenido = fh.read()
            elif foto.get("data_base64"):
                contenido = base64.b64decode(limpiar_data_b64(foto["data_base64"]))
            else:
                contenido = descargar_bytes(ruta)
            if contenido:
                zf.writestr(f"fotos/{nombre}", contenido)
        for arch in archivos:
            nombre = arch.get("nombre") or "documento"
            lista_docs.append(nombre)
            if _es_pdf_nombre(nombre) or (arch.get("storage_backend") == "r2" and arch.get("object_key")):
                contenido = descargar_bytes(arch.get("object_key") or "")
                if contenido:
                    carpeta = "pdf" if _es_pdf_nombre(nombre) else "documentos"
                    zf.writestr(f"{carpeta}/{nombre}", contenido)
            elif faena.get("carpeta"):
                local = os.path.join(faena["carpeta"], "Documentos", nombre)
                if os.path.exists(local):
                    with open(local, "rb") as fh:
                        zf.writestr(f"documentos/{nombre}", fh.read())
        if lista_docs:
            zf.writestr("documentos/lista.txt", "\n".join(lista_docs) + "\n")
        zf.writestr("faena.txt", f"{faena.get('numero') or faena_id}\n{faena.get('direccion') or ''}\n")
        zf.writestr("faena.json", json.dumps(meta, ensure_ascii=False, indent=2))
    buf.seek(0)
    return buf.getvalue(), _nombre_zip_faena(faena, faena_id)


def _guardar_zip_faena_en_datos(faena_id):
    """Guarda el ZIP en la carpeta datos/ del PC. Devuelve la ruta absoluta."""
    contenido, nombre = _construir_zip_faena(faena_id)
    if contenido is None:
        raise RuntimeError(nombre or "No se pudo generar el ZIP")
    os.makedirs(CARPETA_RAIZ, exist_ok=True)
    destino = os.path.join(CARPETA_RAIZ, nombre)
    with open(destino, "wb") as fh:
        fh.write(contenido)
    # Copia también dentro de la carpeta de la faena si existe
    try:
        conn = _conn_para_faena(faena_id)
        fila = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (faena_id,)).fetchone()
        conn.close()
        carpeta = (fila_a_dict(fila) or {}).get("carpeta") if fila else ""
        if carpeta and os.path.isdir(carpeta):
            copia = os.path.join(carpeta, nombre)
            if os.path.abspath(copia) != os.path.abspath(destino):
                with open(copia, "wb") as fh:
                    fh.write(contenido)
    except Exception:
        pass
    return os.path.abspath(destino)


@app.route("/api/faenas/<int:id>/archivo-zip", methods=["GET"])
def descargar_zip_faena(id):
    contenido, nombre = _construir_zip_faena(id)
    if contenido is None:
        return jsonify({"ok": False, "error": nombre or "Faena no encontrada"}), 404
    buf = io.BytesIO(contenido)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=nombre, mimetype="application/zip")


@app.route("/api/faenas/desde-zip", methods=["POST"])
def faena_desde_zip():
    import zipfile
    f = request.files.get("archivo") or request.files.get("file") or request.files.get("zip")
    if not f:
        return jsonify({"ok": False, "error": "Selecciona el ZIP de la faena"}), 400
    try:
        zf = zipfile.ZipFile(io.BytesIO(f.read()))
    except Exception:
        return jsonify({"ok": False, "error": "El archivo no es un ZIP válido"}), 400
    nombres = zf.namelist()
    meta_name = None
    for n in nombres:
        base = n.replace("\\", "/").split("/")[-1]
        if base == "faena.json":
            meta_name = n
            break
    if not meta_name:
        return jsonify({"ok": False, "error": "Este ZIP no se puede rescatar: falta faena.json"}), 400
    try:
        meta = json.loads(zf.read(meta_name).decode("utf-8"))
    except Exception:
        return jsonify({"ok": False, "error": "faena.json no es válido"}), 400
    if not isinstance(meta, dict):
        return jsonify({"ok": False, "error": "faena.json no es válido"}), 400
    cliente_nombre = (meta.get("cliente_nombre") or "Cliente").strip() or "Cliente"
    direccion = (meta.get("direccion") or "").strip()
    tipo_trabajo = (meta.get("tipo_trabajo") or "").strip()
    numero_orig = (meta.get("numero") or meta.get("numero_original") or "").strip()
    conn = get_connection()
    try:
        cli = conn.execute(
            "SELECT id, intermediario_id, direccion FROM clientes WHERE LOWER(nombre)=LOWER(?)",
            (cliente_nombre,),
        ).fetchone()
        if cli:
            cli = fila_a_dict(cli)
            cliente_id = cli["id"]
            intermediario_id = cli.get("intermediario_id") or 0
            if not direccion:
                direccion = (cli.get("direccion") or "").strip()
        else:
            cursor = conn.execute(
                "INSERT INTO clientes (nombre, telefono, direccion) VALUES (?, ?, ?)",
                (cliente_nombre, meta.get("cliente_telefono") or "", direccion),
            )
            cliente_id = cursor.lastrowid
            intermediario_id = 0
        numero = numero_orig
        if numero:
            ocupado = conn.execute("SELECT id FROM faenas WHERE numero=?", (numero,)).fetchone()
            if ocupado:
                numero = generar_numero_faena(intermediario_id, cliente_id, conn)
        else:
            numero = generar_numero_faena(intermediario_id, cliente_id, conn)
        carpeta = crear_carpeta_faena(numero, cliente_nombre)
        cursor = conn.execute("""
            INSERT INTO faenas
                (numero, cliente_id, intermediario_id, direccion, tipo_trabajo, importe, fecha_inicio, carpeta, fase)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            numero,
            cliente_id,
            intermediario_id,
            direccion,
            tipo_trabajo,
            float(meta.get("importe") or 0),
            "",
            carpeta,
            "medicion",
        ))
        nuevo_id = cursor.lastrowid
        faena = fila_a_dict(conn.execute("SELECT * FROM faenas WHERE id=?", (nuevo_id,)).fetchone())
        for bloque in meta.get("bloques") or []:
            nom_b = _nombre_bloque(bloque.get("nombre"))
            for p in bloque.get("partidas") or []:
                cant = float(p.get("cantidad") or 1)
                precio = float(p.get("precio_unitario") or 0)
                total = float(p.get("total") or (cant * precio))
                _insertar_partida_presupuesto(
                    conn, nuevo_id, p.get("tipo") or "material", p.get("descripcion") or "",
                    cant, precio, total, nom_b, 1,
                )
        sincronizar_importe_faena(conn, nuevo_id)
        conn.commit()
    except Exception as e:
        conn.close()
        return jsonify({"ok": False, "error": str(e)}), 500
    fotos_ok = 0
    docs_ok = 0
    try:
        for n in nombres:
            ruta_n = n.replace("\\", "/")
            if ruta_n.endswith("/"):
                continue
            partes = ruta_n.split("/")
            carpeta_zip = partes[-2].lower() if len(partes) >= 2 else ""
            nombre = partes[-1]
            if nombre in {"faena.json", "faena.txt", "lista.txt"}:
                continue
            data = zf.read(n)
            if not data:
                continue
            if carpeta_zip == "fotos" or _es_foto_nombre(nombre):
                try:
                    ruta, key, url, backend = _guardar_binario(faena, "fotos", nombre, data, _mime_archivo(nombre))
                    conn.execute(
                        "INSERT INTO fotos_faena (faena_id, nombre, ruta_foto, data_base64, fecha) VALUES (?, ?, ?, ?, datetime('now'))",
                        (nuevo_id, nombre, key or ruta, ""),
                    )
                    fotos_ok += 1
                except Exception:
                    pass
            elif carpeta_zip in {"documentos", "pdf", "docs"}:
                try:
                    tipo = "pdf" if _es_pdf_nombre(nombre) else "documento"
                    ruta, key, url, backend = _guardar_binario(faena, "documentos", nombre, data, _mime_archivo(nombre))
                    _registrar_archivo(conn, nuevo_id, tipo, nombre, backend or "r2", key or ruta, url, _mime_archivo(nombre), len(data))
                    docs_ok += 1
                except Exception:
                    pass
        conn.commit()
    except Exception:
        pass
    conn.close()
    return jsonify({"ok": True, "data": {
        "id": nuevo_id,
        "numero": numero,
        "numero_original": numero_orig,
        "fotos": fotos_ok,
        "documentos": docs_ok,
    }})


# -------------------- ANOTACIONES --------------------
@app.route("/api/faenas/<int:id>/anotaciones", methods=["GET"])
def get_anotaciones(id):
    numero = None
    conn = _conn_para_faena(id)
    fila = conn.execute("SELECT numero FROM faenas WHERE id=?", (id,)).fetchone()
    if fila:
        numero = fila["numero"] if isinstance(fila, dict) else fila[0]
    conn.close()
    return jsonify({"ok": True, "data": listar_anotaciones_faena(id, numero)})

@app.route("/api/faenas/<int:id>/anotaciones", methods=["POST"])
def crear_anotacion(id):
    datos = request.json or {}
    numero = None
    conn = _conn_para_faena(id)
    fila = conn.execute("SELECT numero FROM faenas WHERE id=?", (id,)).fetchone()
    if fila:
        numero = fila["numero"] if isinstance(fila, dict) else fila[0]
    conn.close()
    nuevo_id = insertar_anotacion_faena(
        id,
        tipo=datos.get("tipo", "texto"),
        contenido=datos.get("contenido", ""),
        fecha=datos.get("fecha"),
        numero=numero,
    )
    if not nuevo_id:
        return jsonify({"ok": False, "error": "No se pudo guardar la anotación"}), 500
    return jsonify({"ok": True, "data": {"id": nuevo_id}})

@app.route("/api/anotaciones/<int:id>", methods=["DELETE"])
def eliminar_anotacion(id):
    conn = get_connection()
    conn.execute("DELETE FROM anotaciones WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/anotaciones/<int:id>", methods=["PUT"])
def editar_anotacion(id):
    datos = request.json
    conn = get_connection()
    conn.execute(
        "UPDATE anotaciones SET tipo=?, contenido=? WHERE id=?",
        (datos.get("tipo", "texto"), datos.get("contenido", ""), id)
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# -------------------- MATERIALES Y PRECIOS --------------------
@app.route("/api/materiales", methods=["GET"])
def get_materiales():
    conn = get_connection()
    materiales = conn.execute(
        "SELECT * FROM materiales ORDER BY categoria, nombre"
    ).fetchall()
    precios_filas = conn.execute(
        "SELECT * FROM precios ORDER BY material_id, precio_unitario, id"
    ).fetchall()
    por_mat = {}
    for p in precios_filas:
        d = fila_a_dict(p)
        try:
            clave = int(d.get("material_id"))
        except (TypeError, ValueError):
            clave = d.get("material_id")
        por_mat.setdefault(clave, []).append(d)
    resultado = []
    for m in materiales:
        mat = fila_a_dict(m)
        try:
            clave = int(mat.get("id"))
        except (TypeError, ValueError):
            clave = mat.get("id")
        mat["precios"] = por_mat.get(clave, [])
        resultado.append(mat)
    conn.close()
    return jsonify({"ok": True, "data": resultado})

@app.route("/api/materiales", methods=["POST"])
def crear_material():
    datos = request.json
    nombre = datos.get("nombre", "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO materiales (nombre, unidad, categoria) VALUES (?, ?, ?)",
        (nombre, datos.get("unidad", "ud"), datos.get("categoria", "Otros"))
    )
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": nuevo_id}})

@app.route("/api/materiales/<int:id>", methods=["PUT"])
def editar_material(id):
    datos = request.json or {}
    nombre = str(datos.get("nombre", "")).strip()
    unidad = str(datos.get("unidad", "ud")).strip() or "ud"
    categoria = str(datos.get("categoria", "Otros")).strip() or "Otros"
    definicion = str(datos.get("definicion", "")).strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    conn = get_connection()
    existente = conn.execute("SELECT id FROM materiales WHERE id=?", (id,)).fetchone()
    if not existente:
        conn.close()
        return jsonify({"ok": False, "error": "Material no encontrado"}), 404
    conn.execute(
        "UPDATE materiales SET nombre=?, unidad=?, categoria=?, definicion=? WHERE id=?",
        (nombre, unidad, categoria, definicion, id)
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/materiales/<int:id>", methods=["DELETE"])
def eliminar_material(id):
    conn = get_connection()
    existente = conn.execute("SELECT id FROM materiales WHERE id=?", (id,)).fetchone()
    if not existente:
        conn.close()
        return jsonify({"ok": False, "error": "Material no encontrado"}), 404
    conn.execute("DELETE FROM precios WHERE material_id=?", (id,))
    conn.execute("DELETE FROM materiales WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


def _listar_categorias_material(conn):
    filas = filas_a_lista(conn.execute(
        "SELECT id, nombre, orden FROM categorias_material ORDER BY orden, nombre"
    ).fetchall())
    if filas:
        return filas
    return [{"id": 0, "nombre": n, "orden": o} for n, o in CATEGORIAS_MATERIAL_DEFECTO]


@app.route("/api/categorias-material", methods=["GET"])
def get_categorias_material():
    conn = get_connection()
    try:
        return jsonify({"ok": True, "data": _listar_categorias_material(conn)})
    finally:
        conn.close()


@app.route("/api/categorias-material", methods=["POST"])
def crear_categoria_material():
    datos = request.json or {}
    nombre = str(datos.get("nombre") or "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    conn = get_connection()
    try:
        existe = conn.execute("SELECT id FROM categorias_material WHERE nombre=?", (nombre,)).fetchone()
        if existe:
            return jsonify({"ok": False, "error": "Esa categoría ya existe"}), 400
        fila = conn.execute("SELECT MAX(orden) AS m FROM categorias_material").fetchone()
        orden = int((fila_a_dict(fila) or {}).get("m") or 0) + 1
        cur = conn.cursor()
        cur.execute("INSERT INTO categorias_material (nombre, orden) VALUES (?, ?)", (nombre, orden))
        conn.commit()
        return jsonify({"ok": True, "data": {"id": cur.lastrowid, "nombre": nombre, "orden": orden}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/categorias-material/<int:id>", methods=["PUT"])
def editar_categoria_material(id):
    datos = request.json or {}
    nombre = str(datos.get("nombre") or "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio"}), 400
    conn = get_connection()
    try:
        actual = fila_a_dict(conn.execute("SELECT * FROM categorias_material WHERE id=?", (id,)).fetchone())
        if not actual:
            return jsonify({"ok": False, "error": "Categoría no encontrada"}), 404
        otro = conn.execute(
            "SELECT id FROM categorias_material WHERE nombre=? AND id<>?",
            (nombre, id),
        ).fetchone()
        if otro:
            return jsonify({"ok": False, "error": "Esa categoría ya existe"}), 400
        viejo = actual.get("nombre") or ""
        conn.execute("UPDATE categorias_material SET nombre=? WHERE id=?", (nombre, id))
        if viejo and viejo != nombre:
            conn.execute("UPDATE materiales SET categoria=? WHERE categoria=?", (nombre, viejo))
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/categorias-material/<int:id>", methods=["DELETE"])
def eliminar_categoria_material(id):
    conn = get_connection()
    try:
        actual = fila_a_dict(conn.execute("SELECT * FROM categorias_material WHERE id=?", (id,)).fetchone())
        if not actual:
            return jsonify({"ok": False, "error": "Categoría no encontrada"}), 404
        n = conn.execute("SELECT COUNT(*) AS n FROM categorias_material").fetchone()
        total = int((fila_a_dict(n) or {}).get("n") or 0)
        if total <= 1:
            return jsonify({"ok": False, "error": "Tiene que quedar al menos una categoría"}), 400
        destino = "Otros"
        if actual.get("nombre") == destino:
            otra = fila_a_dict(conn.execute(
                "SELECT nombre FROM categorias_material WHERE id<>? ORDER BY orden LIMIT 1",
                (id,),
            ).fetchone())
            destino = (otra or {}).get("nombre") or "Otros"
        conn.execute(
            "UPDATE materiales SET categoria=? WHERE categoria=?",
            (destino, actual.get("nombre")),
        )
        conn.execute("DELETE FROM categorias_material WHERE id=?", (id,))
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()

@app.route("/api/materiales/<int:id>/definicion", methods=["PUT"])
def editar_definicion_material(id):
    datos = request.json or {}
    definicion = str(datos.get("definicion", "")).strip()
    conn = get_connection()
    existente = conn.execute("SELECT id FROM materiales WHERE id=?", (id,)).fetchone()
    if not existente:
        conn.close()
        return jsonify({"ok": False, "error": "Material no encontrado"}), 404
    conn.execute("UPDATE materiales SET definicion=? WHERE id=?", (definicion, id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/materiales/<int:id>/precio", methods=["POST"])
def actualizar_precio(id):
    datos = request.json
    proveedor = datos.get("proveedor", "").strip()
    precio = datos.get("precio_unitario")
    if not proveedor or precio is None:
        return jsonify({"ok": False, "error": "Proveedor y precio son obligatorios"}), 400
    conn = get_connection()
    conn.execute("""
        INSERT INTO precios (material_id, proveedor, precio_unitario, fecha_actualizacion)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT(material_id, proveedor)
        DO UPDATE SET precio_unitario=excluded.precio_unitario,
                      fecha_actualizacion=excluded.fecha_actualizacion
    """, (id, proveedor, precio))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/materiales/<int:id>/precios", methods=["PUT"])
def reemplazar_precios_material(id):
    datos = request.json or {}
    precios = datos.get("precios") if isinstance(datos.get("precios"), list) else []
    conn = get_connection()
    existente = conn.execute("SELECT id FROM materiales WHERE id=?", (id,)).fetchone()
    if not existente:
        conn.close()
        return jsonify({"ok": False, "error": "Material no encontrado"}), 404
    conn.execute("DELETE FROM precios WHERE material_id=?", (id,))
    for precio in precios:
        proveedor = str(precio.get("proveedor", "")).strip()
        valor = precio.get("precio_unitario")
        if not proveedor or valor is None:
            continue
        conn.execute(
            "INSERT INTO precios (material_id, proveedor, precio_unitario, fecha_actualizacion) VALUES (?, ?, ?, datetime('now'))",
            (id, proveedor, valor)
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# -------------------- GASTOS --------------------
def separar_conceptos_faena(filas):
    presupuesto = []
    gastos = []
    for fila in filas:
        concepto = fila_a_dict(fila)
        if str(concepto.get("tipo", "")).strip().lower() == "presupuesto":
            presupuesto.append(concepto)
        else:
            gastos.append(concepto)
    return presupuesto, gastos

@app.route("/api/faenas/<int:id>/gastos", methods=["GET"])
def get_gastos(id):
    conn = _conn_para_faena(id)
    filas = conn.execute(
        "SELECT * FROM gastos_faena WHERE faena_id=? ORDER BY fecha DESC", (id,)
    ).fetchall()
    conn.close()
    return jsonify({"ok": True, "data": filas_a_lista(filas)})


def _fecha_cobro_norm(valor):
    s = str(valor or "").strip()
    return s[:10] if len(s) >= 10 else s


def _existe_cobro_faena(conn, faena_id, importe, fecha, nota):
    fecha_n = _fecha_cobro_norm(fecha)
    nota_n = str(nota or "").strip()
    importe_n = round(_to_float_seguro(importe), 2)
    try:
        fila = conn.execute(
            "SELECT id, fecha, importe, nota FROM cobros_faena WHERE faena_id=?",
            (faena_id,),
        ).fetchall()
        for row in filas_a_lista(fila):
            if (
                _fecha_cobro_norm(row.get("fecha")) == fecha_n
                and round(_to_float_seguro(row.get("importe")), 2) == importe_n
                and str(row.get("nota") or "").strip() == nota_n
            ):
                return row
    except Exception:
        return None
    return None


def _listar_cobros_faena(conn, faena_id):
    try:
        brutos = filas_a_lista(conn.execute(
            "SELECT * FROM cobros_faena WHERE faena_id=? ORDER BY fecha DESC, id DESC",
            (faena_id,),
        ).fetchall())
    except Exception:
        brutos = []
    # Evita mostrar duplicados históricos (misma fecha/importe/nota)
    vistos = set()
    filas = []
    for c in brutos:
        clave = (
            _fecha_cobro_norm(c.get("fecha")),
            round(_to_float_seguro(c.get("importe")), 2),
            str(c.get("nota") or "").strip(),
        )
        if clave in vistos:
            continue
        vistos.add(clave)
        filas.append(c)
    total = 0.0
    for c in filas:
        total += _to_float_seguro(c.get("importe"))
    return filas, round(total, 2)


@app.route("/api/faenas/<int:id>/cobros", methods=["GET"])
def listar_cobros(id):
    conn = get_connection()
    try:
        cobros, total = _listar_cobros_faena(conn, id)
        return jsonify({"ok": True, "data": {"cobros": cobros, "total_cobrado": total}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/faenas/<int:id>/cobros", methods=["POST"])
def crear_cobro(id):
    datos = request.json or {}
    importe = _to_float_seguro(datos.get("importe"))
    if importe <= 0:
        return jsonify({"ok": False, "error": "Importe no válido"}), 400
    fecha = _fecha_cobro_norm(datos.get("fecha"))
    nota = str(datos.get("nota") or "").strip()
    origen = str(datos.get("origen") or "movil").strip() or "movil"
    conn = get_connection()
    try:
        faena = conn.execute("SELECT id FROM faenas WHERE id=?", (id,)).fetchone()
        if not faena:
            return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
        if not fecha:
            from datetime import datetime, timezone
            fecha = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ya = _existe_cobro_faena(conn, id, importe, fecha, nota)
        if ya:
            return jsonify({"ok": True, "data": ya, "duplicado": True})
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO cobros_faena (faena_id, importe, fecha, nota, origen) VALUES (?, ?, ?, ?, ?)",
            (id, round(importe, 2), fecha, nota, origen),
        )
        conn.commit()
        cid = cur.lastrowid
        fila = conn.execute("SELECT * FROM cobros_faena WHERE id=?", (cid,)).fetchone()
        return jsonify({"ok": True, "data": fila_a_dict(fila)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/faenas/<int:faena_id>/cobros/<int:cid>", methods=["DELETE"])
def eliminar_cobro(faena_id, cid):
    conn = get_connection()
    try:
        fila = conn.execute(
            "SELECT id FROM cobros_faena WHERE id=? AND faena_id=?",
            (cid, faena_id),
        ).fetchone()
        if not fila:
            return jsonify({"ok": False, "error": "Cobro no encontrado"}), 404
        conn.execute("DELETE FROM cobros_faena WHERE id=? AND faena_id=?", (cid, faena_id))
        conn.commit()
        return jsonify({"ok": True, "data": {"id": cid, "faena_id": faena_id}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()

@app.route("/api/faenas/<int:id>/conceptos", methods=["GET"])
def get_conceptos_faena(id):
    conn = get_connection()
    faena = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    presupuesto = asegurar_presupuesto_editable(conn, id, faena["carpeta"] if faena else None)
    bloques, total_incluido = agrupar_bloques_presupuesto(presupuesto)
    try:
        gastos = conn.execute(
            "SELECT * FROM gastos_faena WHERE faena_id=? AND LOWER(COALESCE(tipo,''))<>'presupuesto' ORDER BY fecha DESC, id DESC", (id,)
        ).fetchall()
    except Exception:
        gastos = []
    conn.close()
    return jsonify({"ok": True, "data": {
        "presupuesto": presupuesto,
        "gastos": filas_a_lista(gastos),
        "bloques": bloques,
        "total_incluido": total_incluido,
    }})

@app.route("/api/faenas/<int:id>/gastos", methods=["POST"])
def crear_gasto(id):
    datos = request.json
    cantidad = datos.get("cantidad", 1)
    precio_unitario = datos.get("precio_unitario", 0)
    total = cantidad * precio_unitario
    ticket_foto = datos.get("ticket_foto", "")
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO gastos_faena
            (faena_id, tipo, descripcion, cantidad, precio_unitario, total, ticket_foto)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        id,
        datos.get("tipo", "otro"),
        datos.get("descripcion", ""),
        cantidad,
        precio_unitario,
        total,
        ticket_foto
    ))
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": nuevo_id, "total": total}})

@app.route("/api/gastos/<int:id>", methods=["DELETE"])
def eliminar_gasto(id):
    conn = get_connection()
    conn.execute("DELETE FROM gastos_faena WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/gastos/<int:id>", methods=["PUT"])
def editar_gasto(id):
    datos = request.json
    cantidad = datos.get("cantidad", 1)
    precio_unitario = datos.get("precio_unitario", 0)
    total = cantidad * precio_unitario
    conn = get_connection()
    conn.execute("""
        UPDATE gastos_faena
        SET tipo=?, descripcion=?, cantidad=?, precio_unitario=?, total=?
        WHERE id=?
    """, (
        datos.get("tipo", "otro"),
        datos.get("descripcion", ""),
        cantidad,
        precio_unitario,
        total,
        id
    ))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"id": id, "total": total}})

def _nombre_bloque(valor):
    return (valor or "").strip()


def _partida_incluida(fila):
    v = fila.get("incluido") if isinstance(fila, dict) else None
    if v is None or v == "":
        return 1
    try:
        return 1 if int(v) else 0
    except (TypeError, ValueError):
        return 1


def agrupar_bloques_presupuesto(filas):
    grupos = {}
    orden = []
    for raw in filas or []:
        p = dict(raw)
        nom = _nombre_bloque(p.get("bloque"))
        p["bloque"] = nom
        p["incluido"] = _partida_incluida(p)
        if nom not in grupos:
            grupos[nom] = {
                "nombre": nom or "General",
                "nombre_db": nom,
                "incluido": 1,
                "partidas": [],
                "total": 0.0,
                "total_incluido": 0.0,
            }
            orden.append(nom)
        g = grupos[nom]
        tot = float(p.get("total") or 0)
        g["partidas"].append(p)
        g["total"] += tot
        if p["incluido"]:
            g["total_incluido"] += tot
    for g in grupos.values():
        g["incluido"] = 1 if g["partidas"] and all(_partida_incluida(p) for p in g["partidas"]) else 0
    total_incluido = sum(g["total_incluido"] for g in grupos.values())
    return [grupos[k] for k in orden], total_incluido


def _insertar_partida_presupuesto(conn, faena_id, tipo, descripcion, cantidad, precio_unitario, total, bloque="", incluido=1):
    bloque = _nombre_bloque(bloque)
    incluido = 1 if incluido else 0
    try:
        cursor = conn.execute(
            """INSERT INTO presupuestos_faena
                (faena_id, tipo, descripcion, cantidad, precio_unitario, total, bloque, incluido)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (faena_id, tipo, descripcion, cantidad, precio_unitario, total, bloque, incluido),
        )
        return cursor
    except Exception:
        return conn.execute(
            """INSERT INTO presupuestos_faena
                (faena_id, tipo, descripcion, cantidad, precio_unitario, total)
                VALUES (?, ?, ?, ?, ?, ?)""",
            (faena_id, tipo, descripcion, cantidad, precio_unitario, total),
        )


def sincronizar_importe_faena(conn, faena_id):
    total = 0.0
    try:
        fila = conn.execute(
            "SELECT COALESCE(SUM(total), 0) AS total FROM presupuestos_faena WHERE faena_id=? AND COALESCE(incluido,1)<>0",
            (faena_id,),
        ).fetchone()
        total = float(fila["total"] or 0)
    except Exception:
        fila = conn.execute(
            "SELECT COALESCE(SUM(total), 0) AS total FROM presupuestos_faena WHERE faena_id=?",
            (faena_id,),
        ).fetchone()
        total = float(fila["total"] or 0)
    conn.execute("UPDATE faenas SET importe=? WHERE id=?", (total, faena_id))
    return total

@app.route("/api/faenas/<int:id>/presupuesto/item", methods=["POST"])
def crear_presupuesto_item(id):
    datos = request.json or {}
    cantidad = float(datos.get("cantidad", 1) or 1)
    precio_unitario = float(datos.get("precio_unitario", 0) or 0)
    total = cantidad * precio_unitario
    # Si viene "bloque" (aunque sea ""), respetarlo. Solo usar descripcion si no se envió bloque.
    if "bloque" in datos:
        bloque = datos.get("bloque") or ""
    else:
        bloque = datos.get("descripcion") or ""
    conn = get_connection()
    cursor = _insertar_partida_presupuesto(
        conn,
        id,
        datos.get("tipo", "material"),
        datos.get("descripcion", ""),
        cantidad,
        precio_unitario,
        total,
        bloque,
        1 if datos.get("incluido", 1) not in (0, "0", False, "false") else 0,
    )
    total_faena = sincronizar_importe_faena(conn, id)
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": nuevo_id, "total": total, "importe": total_faena}})

@app.route("/api/presupuestos/<int:id>", methods=["PUT"])
def editar_presupuesto_item(id):
    datos = request.json
    cantidad = float(datos.get("cantidad", 1) or 1)
    precio_unitario = float(datos.get("precio_unitario", 0) or 0)
    total = cantidad * precio_unitario
    conn = get_connection()
    fila = conn.execute("SELECT faena_id FROM presupuestos_faena WHERE id=?", (id,)).fetchone()
    bloque = datos.get("bloque")
    incluido = datos.get("incluido")
    try:
        if bloque is not None or incluido is not None:
            if incluido is None:
                incluido_val = 1
            else:
                incluido_val = 0 if incluido in (0, "0", False, "false") else 1
            cursor = conn.execute("""
                UPDATE presupuestos_faena
                SET tipo=?, descripcion=?, cantidad=?, precio_unitario=?, total=?, bloque=?, incluido=?
                WHERE id=?
            """, (
                datos.get("tipo", "material"),
                datos.get("descripcion", ""),
                cantidad,
                precio_unitario,
                total,
                _nombre_bloque(bloque) if bloque is not None else "",
                incluido_val,
                id,
            ))
        else:
            raise Exception("sin columnas nuevas")
    except Exception:
        cursor = conn.execute("""
            UPDATE presupuestos_faena
            SET tipo=?, descripcion=?, cantidad=?, precio_unitario=?, total=?
            WHERE id=?
        """, (
            datos.get("tipo", "material"),
            datos.get("descripcion", ""),
            cantidad,
            precio_unitario,
            total,
            id,
        ))
    total_faena = sincronizar_importe_faena(conn, fila["faena_id"]) if fila else 0
    conn.commit()
    conn.close()
    if cursor.rowcount == 0:
        return jsonify({"ok": False, "error": "Partida de presupuesto no encontrada"}), 404
    return jsonify({"ok": True, "data": {"id": id, "total": total, "importe": total_faena}})

@app.route("/api/presupuestos/<int:id>", methods=["DELETE"])
def eliminar_presupuesto_item(id):
    conn = get_connection()
    fila = conn.execute("SELECT faena_id FROM presupuestos_faena WHERE id=?", (id,)).fetchone()
    cursor = conn.execute("DELETE FROM presupuestos_faena WHERE id=?", (id,))
    total_faena = sincronizar_importe_faena(conn, fila["faena_id"]) if fila else 0
    conn.commit()
    conn.close()
    if cursor.rowcount == 0:
        return jsonify({"ok": False, "error": "Partida de presupuesto no encontrada"}), 404
    return jsonify({"ok": True, "data": {"importe": total_faena}})


@app.route("/api/faenas/<int:id>/presupuesto/bloque", methods=["PUT"])
def gestionar_bloque_presupuesto(id):
    datos = request.json or {}
    nombre = _nombre_bloque(datos.get("nombre"))
    nuevo = datos.get("nuevo_nombre")
    borrar = bool(datos.get("borrar"))
    conn = get_connection()
    filas = filas_a_lista(conn.execute(
        "SELECT * FROM presupuestos_faena WHERE faena_id=? ORDER BY id", (id,)
    ).fetchall())
    ids = [p["id"] for p in filas if _nombre_bloque(p.get("bloque")) == nombre]
    if borrar:
        if not ids and not nombre:
            conn.close()
            return jsonify({"ok": False, "error": "No hay partidas en General"}), 404
        for pid in ids:
            conn.execute("DELETE FROM presupuestos_faena WHERE id=?", (pid,))
        total_faena = sincronizar_importe_faena(conn, id)
        conn.commit()
        conn.close()
        return jsonify({"ok": True, "data": {"importe": total_faena}})
    if nuevo is not None:
        nuevo_n = _nombre_bloque(nuevo)
        try:
            conn.execute(
                "UPDATE presupuestos_faena SET bloque=? WHERE faena_id=? AND TRIM(COALESCE(bloque,''))=?",
                (nuevo_n, id, nombre),
            )
        except Exception:
            conn.close()
            return jsonify({"ok": False, "error": "No se pudo renombrar"}), 400
    if "incluido" in datos:
        inc = 0 if datos.get("incluido") in (0, "0", False, "false") else 1
        try:
            conn.execute(
                "UPDATE presupuestos_faena SET incluido=? WHERE faena_id=? AND TRIM(COALESCE(bloque,''))=?",
                (inc, id, nombre),
            )
        except Exception:
            conn.close()
            return jsonify({"ok": False, "error": "No se pudo cambiar la inclusión"}), 400
    total_faena = sincronizar_importe_faena(conn, id)
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"importe": total_faena}})


def _faena_id_sync_ok(valor):
    try:
        n = int(valor)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


@app.route("/api/sync/presupuestos", methods=["POST"])
def sync_presupuestos():
    """Aplica en lote la cola de presupuestos del móvil."""
    datos = request.json or {}
    operaciones = datos.get("operaciones") or datos.get("presupuestos") or []
    if not isinstance(operaciones, list):
        return jsonify({"ok": False, "error": "operaciones inválidas"}), 400

    aplicados = []
    pendientes = []
    errores = []
    mapa_presup = {}

    for idx, op in enumerate(operaciones):
        if not isinstance(op, dict):
            pendientes.append(op)
            errores.append({"i": idx, "error": "op inválida"})
            continue
        tipo = str(op.get("tipo") or "")
        faena_id = _faena_id_sync_ok(op.get("faena_id"))
        if not faena_id:
            pendientes.append(op)
            errores.append({"i": idx, "tipo": tipo, "error": "faena_id temporal o inválido"})
            continue
        try:
            if tipo == "item_crear":
                body = op.get("body") or {}
                cantidad = float(body.get("cantidad", 1) or 1)
                precio_unitario = float(body.get("precio_unitario", 0) or 0)
                total = cantidad * precio_unitario
                if "bloque" in body:
                    bloque = body.get("bloque") or ""
                else:
                    bloque = body.get("descripcion") or ""
                conn = get_connection()
                cursor = _insertar_partida_presupuesto(
                    conn,
                    faena_id,
                    body.get("tipo", "material"),
                    body.get("descripcion", ""),
                    cantidad,
                    precio_unitario,
                    total,
                    bloque,
                    1 if body.get("incluido", 1) not in (0, "0", False, "false") else 0,
                )
                sincronizar_importe_faena(conn, faena_id)
                conn.commit()
                nuevo_id = cursor.lastrowid
                conn.close()
                temp_id = op.get("temp_id")
                if temp_id:
                    mapa_presup[str(temp_id)] = nuevo_id
                aplicados.append({"i": idx, "tipo": tipo, "id": nuevo_id, "temp_id": temp_id})
            elif tipo == "item_editar":
                body = op.get("body") or {}
                raw_id = mapa_presup.get(str(op.get("id")), op.get("id"))
                if str(raw_id).startswith("TEMP-P-"):
                    # aún no existe en nube: crear
                    cantidad = float(body.get("cantidad", 1) or 1)
                    precio_unitario = float(body.get("precio_unitario", 0) or 0)
                    total = cantidad * precio_unitario
                    if "bloque" in body:
                        bloque = body.get("bloque") or ""
                    else:
                        bloque = body.get("descripcion") or ""
                    conn = get_connection()
                    cursor = _insertar_partida_presupuesto(
                        conn,
                        faena_id,
                        body.get("tipo", "material"),
                        body.get("descripcion", ""),
                        cantidad,
                        precio_unitario,
                        total,
                        bloque,
                        1 if body.get("incluido", 1) not in (0, "0", False, "false") else 0,
                    )
                    sincronizar_importe_faena(conn, faena_id)
                    conn.commit()
                    nuevo_id = cursor.lastrowid
                    conn.close()
                    mapa_presup[str(op.get("id"))] = nuevo_id
                    aplicados.append({"i": idx, "tipo": tipo, "id": nuevo_id})
                else:
                    pid = int(raw_id)
                    cantidad = float(body.get("cantidad", 1) or 1)
                    precio_unitario = float(body.get("precio_unitario", 0) or 0)
                    total = cantidad * precio_unitario
                    conn = get_connection()
                    fila = conn.execute("SELECT faena_id FROM presupuestos_faena WHERE id=?", (pid,)).fetchone()
                    if not fila:
                        conn.close()
                        pendientes.append(op)
                        errores.append({"i": idx, "tipo": tipo, "error": "partida no encontrada"})
                        continue
                    bloque = body.get("bloque")
                    incluido = body.get("incluido")
                    try:
                        if bloque is not None or incluido is not None:
                            incluido_val = 1 if incluido is None else (0 if incluido in (0, "0", False, "false") else 1)
                            cursor = conn.execute(
                                """UPDATE presupuestos_faena
                                   SET tipo=?, descripcion=?, cantidad=?, precio_unitario=?, total=?, bloque=?, incluido=?
                                   WHERE id=?""",
                                (
                                    body.get("tipo", "material"),
                                    body.get("descripcion", ""),
                                    cantidad,
                                    precio_unitario,
                                    total,
                                    _nombre_bloque(bloque) if bloque is not None else "",
                                    incluido_val,
                                    pid,
                                ),
                            )
                        else:
                            raise Exception("sin columnas")
                    except Exception:
                        cursor = conn.execute(
                            """UPDATE presupuestos_faena
                               SET tipo=?, descripcion=?, cantidad=?, precio_unitario=?, total=?
                               WHERE id=?""",
                            (
                                body.get("tipo", "material"),
                                body.get("descripcion", ""),
                                cantidad,
                                precio_unitario,
                                total,
                                pid,
                            ),
                        )
                    sincronizar_importe_faena(conn, fila["faena_id"])
                    conn.commit()
                    conn.close()
                    if cursor.rowcount == 0:
                        pendientes.append(op)
                        errores.append({"i": idx, "tipo": tipo, "error": "sin cambios"})
                        continue
                    aplicados.append({"i": idx, "tipo": tipo, "id": pid})
            elif tipo == "item_eliminar":
                raw_id = mapa_presup.get(str(op.get("id")), op.get("id"))
                if str(raw_id).startswith("TEMP-P-"):
                    aplicados.append({"i": idx, "tipo": tipo, "id": raw_id, "omitido": True})
                    continue
                pid = int(raw_id)
                conn = get_connection()
                fila = conn.execute("SELECT faena_id FROM presupuestos_faena WHERE id=?", (pid,)).fetchone()
                cursor = conn.execute("DELETE FROM presupuestos_faena WHERE id=?", (pid,))
                if fila:
                    sincronizar_importe_faena(conn, fila["faena_id"])
                conn.commit()
                conn.close()
                if cursor.rowcount == 0:
                    # ya no existe: consideramos OK (idempotente)
                    aplicados.append({"i": idx, "tipo": tipo, "id": pid, "ya_borrado": True})
                else:
                    aplicados.append({"i": idx, "tipo": tipo, "id": pid})
            elif tipo in ("bloque_toggle", "bloque_borrar"):
                body = op.get("body") or {}
                nombre = _nombre_bloque(body.get("nombre"))
                borrar = bool(body.get("borrar")) or tipo == "bloque_borrar"
                conn = get_connection()
                filas = filas_a_lista(conn.execute(
                    "SELECT * FROM presupuestos_faena WHERE faena_id=? ORDER BY id", (faena_id,)
                ).fetchall())
                ids = [p["id"] for p in filas if _nombre_bloque(p.get("bloque")) == nombre]
                if borrar:
                    for pid in ids:
                        conn.execute("DELETE FROM presupuestos_faena WHERE id=?", (pid,))
                elif "incluido" in body:
                    inc = 0 if body.get("incluido") in (0, "0", False, "false") else 1
                    try:
                        conn.execute(
                            "UPDATE presupuestos_faena SET incluido=? WHERE faena_id=? AND TRIM(COALESCE(bloque,''))=?",
                            (inc, faena_id, nombre),
                        )
                    except Exception as e:
                        conn.close()
                        pendientes.append(op)
                        errores.append({"i": idx, "tipo": tipo, "error": str(e)})
                        continue
                sincronizar_importe_faena(conn, faena_id)
                conn.commit()
                conn.close()
                aplicados.append({"i": idx, "tipo": tipo, "nombre": nombre})
            else:
                pendientes.append(op)
                errores.append({"i": idx, "tipo": tipo, "error": "tipo desconocido"})
        except Exception as e:
            pendientes.append(op)
            errores.append({"i": idx, "tipo": tipo, "error": str(e)})

    return jsonify({
        "ok": True,
        "data": {
            "aplicados": len(aplicados),
            "pendientes": pendientes,
            "detalle": aplicados,
            "errores": errores,
            "mapa": mapa_presup,
        },
    })


# -------------------- PROMPTS --------------------
@app.route("/api/prompts/ticket", methods=["GET"])
def prompt_ticket():
        return jsonify({"ok": True, "data": {"prompt": _prompt_ticket_base()}})


@app.route("/api/prompts/materiales", methods=["GET"])
def prompt_materiales():
    conn = get_connection()
    try:
        materiales = conn.execute(
            """
            SELECT m.nombre, m.unidad, m.categoria,
                   COALESCE(MIN(p.precio_unitario), 0) AS precio_min,
                   COALESCE(MAX(p.precio_unitario), 0) AS precio_max
            FROM materiales m
            LEFT JOIN precios p ON p.material_id = m.id
            GROUP BY m.id
            ORDER BY m.categoria, m.nombre
            """
        ).fetchall()
    finally:
        conn.close()

    lineas = []
    for fila in materiales[:200]:
        lineas.append(
            f"- {fila['nombre']} | unidad: {fila['unidad']} | categoria: {fila['categoria']} | precio_min: {float(fila['precio_min'] or 0):.2f} | precio_max: {float(fila['precio_max'] or 0):.2f}"
        )

    catalogo = "\n".join(lineas) or "Sin materiales guardados todavía."
    prompt = f"""Actualiza los precios de estos materiales de carpintería usando el JSON que te pegue el usuario.
Devuelve SOLO JSON válido con esta estructura:

{{
    "actualizaciones": [
        {{
            "nombre": "Nombre del material",
            "proveedor": "Nombre del proveedor",
            "precio_unitario": 0.00,
            "unidad": "ud"
        }}
    ]
}}

Catálogo actual:
---
{catalogo}
---"""

    return jsonify({"ok": True, "data": {"prompt": prompt}})


@app.route("/api/prompts/faena/<int:id>", methods=["GET"])
def prompt_faena(id):
    contexto = prompt_contexto_faena(id)
    if not contexto:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404

    faena = contexto["faena"]
    anotaciones = contexto["anotaciones"]
    gastos = contexto["gastos"]

    prompt = f"""Resume y analiza esta faena de carpintería.
Devuélveme una respuesta clara, práctica y en español.

Datos de la faena:
- Número: {faena.get('numero', '')}
- Cliente: {faena.get('cliente_nombre', '')}
- Intermediario: {faena.get('intermediario_nombre', '')}
- Dirección: {faena.get('direccion', '')}
- Tipo de trabajo: {faena.get('tipo_trabajo', '')}
- Importe: {float(faena.get('importe') or 0):.2f} €

Anotaciones:
{json.dumps(anotaciones, ensure_ascii=False, indent=2)}

Gastos:
{json.dumps(gastos, ensure_ascii=False, indent=2)}"""

    return jsonify({"ok": True, "data": {"prompt": prompt}})


@app.route("/api/ollama/estado", methods=["GET"])
def ollama_estado():
    return jsonify({"ok": True, "data": {"disponible": ollama_disponible(), "modelo": ollama_model_preferido(), "url": OLLAMA_URL}})


@app.route("/api/ollama/buscar-materiales", methods=["POST"])
def ollama_buscar_materiales():
    datos = request.json or {}
    descripcion = (datos.get("descripcion") or "").strip()
    if not descripcion:
        return jsonify({"ok": False, "error": "Falta la descripción"}), 400

    resultados, no_encontrados = buscar_materiales_catalogo(descripcion)
    return jsonify({"ok": True, "data": {"materiales": resultados, "no_encontrados": no_encontrados}})


def _prompt_buscar_web_materiales(query, max_resultados=8, modo="comparar"):
    q = (query or "").strip()
    n = max(4, min(int(max_resultados or 8), 12))
    if modo == "catalogo_tienda":
        tiendas = _tiendas_en_consulta(q)
        tienda_txt = tiendas[0].title() if tiendas else "esa tienda"
        if tiendas and tiendas[0] == "leroy merlin":
            tienda_txt = "Leroy Merlin"
        elif tiendas and tiendas[0] == "obramat":
            tienda_txt = "Obramat"
        return f"""Busca en internet el surtido / catálogo de productos SOLO en {tienda_txt} según: "{q}".

La consulta pide el listado de productos o variedades EN ESA TIENDA (y ciudad/centro si se indica, p. ej. Obramat Valencia).
NO compares con otras tiendas. NO devuelvas un producto de Leroy, Amazon, ManoMano, etc.

OBLIGATORIO:
- TODOS los artículos deben ser de {tienda_txt} (proveedor = "{tienda_txt}" o "{tienda_txt} Valencia" si aplica).
- Lista entre {max(6, min(n, 8))} y {n} productos/variantes DISTINTOS (medidas, secciones, maderas, referencias).
- Si piden pino Y abeto (u otras maderas), incluye AMBOS grupos con varias medidas de cada uno.
- url = enlace DIRECTO a la ficha del PRODUCTO en el dominio de {tienda_txt} (nunca la home ni solo /search).
- precio_unitario CON IVA incluido. unidad típica (ud, ml, m, pack).
- No inventes productos ni URLs: solo lo encontrado en la búsqueda web.

Devuelve SOLO un objeto JSON (sin markdown) con:
proveedor (nombre de la tienda),
fecha (AAAA-MM-DD de hoy si puedes),
total_ticket (suma),
tipo_documento: "web",
iva_incluido: true,
iva_porcentaje: 21,
modo_busqueda: "catalogo_tienda",
articulos: [{{
  nombre, cantidad: 1, precio_unitario, total, unidad, categoria
  (Trabajo|Tableros|Molduras-Maderas|Herrajes|Otros),
  definicion (medida/ref/madera breve),
  proveedor (misma tienda),
  fuente: "web",
  url (https ficha producto)
}}]

Si no hay resultados, articulos=[]."""

    if modo == "cruzada":
        return f"""Haz una búsqueda CRUZADA: varios productos/variantes distintos en VARIAS tiendas de España según: "{q}".

OBLIGATORIO:
- Identifica al menos 2 productos o variantes distintos (ej. listón de pino y listón de abeto; o varias medidas).
- Busca cada uno en varias tiendas (Leroy Merlin, Obramat, Amazon, ManoMano, Brico Depôt, Bauhaus, etc.).
- Devuelve entre {max(6, min(n, 8))} y {n} líneas en total.
- Cada línea = UN producto concreto en UNA tienda (no mezcles tiendas en la misma línea).
- Idealmente cada producto aparece en 2 o más tiendas para poder comparar.
- url = ficha DIRECTA del producto (nunca home ni buscador).
- precio_unitario CON IVA. No inventes URLs ni precios.

Devuelve SOLO un objeto JSON (sin markdown) con:
proveedor: null,
fecha (AAAA-MM-DD de hoy si puedes),
total_ticket (suma),
tipo_documento: "web",
iva_incluido: true,
iva_porcentaje: 21,
modo_busqueda: "cruzada",
articulos: [{{
  nombre, cantidad: 1, precio_unitario, total, unidad, categoria
  (Trabajo|Tableros|Molduras-Maderas|Herrajes|Otros),
  definicion (medida/ref/madera breve),
  proveedor (nombre de esa tienda),
  fuente: "web",
  url (https ficha producto)
}}]

Ordena por producto y luego por precio. Si no hay resultados, articulos=[]."""

    return f"""Busca en internet el mismo producto (o equivalente) en VARIAS tiendas distintas de España para comparar precios: "{q}".

OBLIGATORIO:
- Devuelve entre {max(4, min(n, 6))} y {n} resultados.
- Cada resultado debe ser de una TIENDA DISTINTA (proveedor distinto): p. ej. Leroy Merlin, Amazon, ManoMano, Brico Depôt, Bauhaus, Hornbach, Obramat, ferretería online, etc.
- url = enlace DIRECTO a la ficha del PRODUCTO (no la home de la tienda ni la página de búsqueda).
- precio_unitario CON IVA incluido (precio final de venta).
- No inventes URLs: solo enlaces reales encontrados en la búsqueda.

Devuelve SOLO un objeto JSON (sin markdown) con:
proveedor: null,
fecha (AAAA-MM-DD de hoy si puedes),
total_ticket (suma),
tipo_documento: "web",
iva_incluido: true,
iva_porcentaje: 21,
modo_busqueda: "comparar",
articulos: [{{
  nombre, cantidad: 1, precio_unitario, total, unidad, categoria
  (Trabajo|Tableros|Molduras-Maderas|Herrajes|Otros),
  definicion (medida/ref breve),
  proveedor (nombre de esa tienda),
  fuente: "web",
  url (https ficha producto)
}}]

Si no hay suficientes tiendas, devuelve las que encuentres (nunca una sola si hay más). Si no hay nada, articulos=[]."""


def _norm_busqueda_txt(query):
    txt = unicodedata.normalize("NFKD", str(query or "").lower())
    return "".join(c for c in txt if unicodedata.category(c) != "Mn")


# alias → nombre canónico (acepta typos cortos tipo "obrama")
_TIENDAS_WEB = (
    ("obramat", ("obramat", "obrama", "obra mat")),
    ("leroy merlin", ("leroy merlin", "leroymerlin", "leroy")),
    ("brico depot", ("brico depot", "bricodepot", "brico depôt")),
    ("manomano", ("manomano", "mano mano")),
    ("bauhaus", ("bauhaus",)),
    ("hornbach", ("hornbach",)),
    ("amazon", ("amazon",)),
    ("aki", ("aki",)),
    ("bricoman", ("bricoman",)),
    ("bigmat", ("bigmat", "big mat")),
    ("point p", ("point p", "pointp")),
    ("disetron", ("disetron",)),
)


def _tiendas_en_consulta(query):
    """Devuelve nombres canónicos de tiendas citadas en la consulta."""
    txt = _norm_busqueda_txt(query)
    halladas = []
    for canon, aliases in _TIENDAS_WEB:
        if any(a in txt for a in aliases):
            halladas.append(canon)
    return halladas


def _detectar_modo_busqueda_web(query):
    """comparar | catalogo_tienda | cruzada (varios productos x varias tiendas)."""
    txt = _norm_busqueda_txt(query)
    tiendas_hit = _tiendas_en_consulta(txt)
    n_tiendas = len(tiendas_hit)
    tiene_tienda = n_tiendas >= 1
    productos = (
        "liston", "tablero", "bisagra", "tornillo", "canto", "melamina", "mdf",
        "pino", "abeto", "roble", "herraje", "barniz", "cola", "dm", "osb",
        "guias", "corredera", "cazoleta", "varnish", "moldura", "listones",
    )
    catalogo = any(k in txt for k in (
        "que hay", "qué hay", "hay en", "tienen", "vende", "venden", "disponib",
        "catalogo", "catálogo", "listado", "surtido", "variedades", "tipos de",
        "medidas de", "que listones", "qué listones", "que tableros", "qué tableros",
        "que venden", "qué venden", "de esa tienda", "en esa tienda",
    ))
    varias_variantes = (" y " in f" {txt} ") or (" o " in f" {txt} ")
    n_productos = sum(1 for p in productos if p in txt)
    varios_productos = varias_variantes or n_productos >= 2 or any(k in txt for k in (
        "varios productos", "varias medidas", "distintos productos", "diferentes productos",
    )) or catalogo
    varias_tiendas = n_tiendas >= 2 or any(k in txt for k in (
        "varias tiendas", "distintas tiendas", "cruzad", "cruzar", "comparar en",
        "entre tiendas", "en varias", "multi tienda", "multitienda",
    ))

    # Una sola tienda citada → SIEMPRE catálogo de esa tienda (no comparar 1×tienda).
    if tiene_tienda and n_tiendas == 1 and not varias_tiendas:
        return "catalogo_tienda"

    # Varios productos y (varias tiendas o sin tienda fija) → cruzada
    if varios_productos and (varias_tiendas or not tiene_tienda):
        return "cruzada"
    if varias_tiendas and varios_productos:
        return "cruzada"
    if any(k in txt for k in ("cruzad", "cruzar busqueda", "cruzar búsqueda")):
        return "cruzada"

    return "comparar"


def _filtrar_articulos_tienda(articulos, query):
    """En modo catálogo, deja solo líneas de la tienda pedida (si se puede reconocer)."""
    tiendas = _tiendas_en_consulta(query)
    if len(tiendas) != 1:
        return articulos
    canon = tiendas[0]
    aliases = next((a for c, a in _TIENDAS_WEB if c == canon), (canon,))
    out = []
    for a in articulos or []:
        if not isinstance(a, dict):
            continue
        prov = _norm_busqueda_txt(a.get("proveedor") or "")
        url = _norm_busqueda_txt(a.get("url") or "")
        if any(x in prov or x in url for x in aliases):
            a = dict(a)
            a["proveedor"] = (a.get("proveedor") or canon).strip() or canon.title()
            out.append(a)
    # Si el modelo mezcló tiendas y tras filtrar queda vacío, no descartamos todo:
    # reetiquetamos con la tienda pedida (mejor que devolver otras cadenas).
    if not out and articulos:
        for a in articulos:
            if not isinstance(a, dict):
                continue
            a = dict(a)
            a["proveedor"] = canon.title() if canon != "leroy merlin" else "Leroy Merlin"
            if canon == "obramat":
                a["proveedor"] = "Obramat"
            out.append(a)
    return out


def _buscar_materiales_en_web(query, max_resultados=8, modo=None):
    """Búsqueda web: comparar, catálogo de una tienda o cruzada productos×tiendas."""
    q = (query or "").strip()
    if not q:
        raise ValueError("Falta la búsqueda")
    modo = modo or _detectar_modo_busqueda_web(q)
    try:
        n = max(4, min(int(max_resultados or 8), 14))
    except Exception:
        n = 8
    if modo == "catalogo_tienda":
        n = max(n, 8)
    elif modo == "cruzada":
        n = max(n, 10)
    ticket_key = TICKET_IA_API_KEY or IA_API_KEY
    ticket_model = TICKET_IA_MODEL or IA_MODEL
    if not ticket_key:
        raise RuntimeError("No hay API key de IA configurada")
    prompt = _prompt_buscar_web_materiales(q, n, modo=modo)
    if modo == "catalogo_tienda":
        tiendas = _tiendas_en_consulta(q)
        tienda_txt = (tiendas[0] if tiendas else "la tienda pedida").title()
        if tiendas and tiendas[0] == "obramat":
            tienda_txt = "Obramat"
        elif tiendas and tiendas[0] == "leroy merlin":
            tienda_txt = "Leroy Merlin"
        system = (
            f"Eres un asistente de carpintería que consulta el surtido SOLO de {tienda_txt}. "
            "Usa la búsqueda web. Devuelve SOLO JSON válido. "
            f"Lista muchos productos/variantes distintos de {tienda_txt} (no de otras cadenas). "
            "Cada url = ficha de producto de esa tienda. Precios con IVA. No inventes URLs."
        )
    elif modo == "cruzada":
        system = (
            "Eres un comparador cruzado: varios productos de carpintería en varias tiendas de España. "
            "Usa la búsqueda web. Devuelve SOLO JSON válido. "
            "Cada línea es un producto concreto en una tienda, con url de ficha. "
            "Precios con IVA. No inventes URLs."
        )
    else:
        system = (
            "Eres un comparador de precios de materiales de carpintería en España. "
            "Usa la búsqueda web. Devuelve SOLO JSON válido. "
            "Incluye varias tiendas distintas. Cada url debe ser la ficha del producto, nunca la home. "
            "Precios con IVA. No inventes URLs."
        )
    contents = [{"role": "user", "parts": [{"text": prompt}]}]
    raw = None
    try:
        raw = _peticion_gemini(
            contents=contents,
            system_instruction=system,
            max_tokens=4000 if modo == "cruzada" else 3500,
            temperature=0.15,
            api_key=ticket_key,
            model=ticket_model,
            timeout=110,
            tools=[{"googleSearch": {}}],
        )
    except Exception:
        raw = _peticion_gemini(
            contents=contents,
            system_instruction=system,
            response_mime_type="application/json",
            max_tokens=4000 if modo == "cruzada" else 3500,
            temperature=0.15,
            api_key=ticket_key,
            model=ticket_model,
            timeout=110,
        )
    texto = _gemini_extraer_texto(raw)
    grounding = _gemini_uris_grounding(raw)
    data = _extraer_json_de_texto(texto)
    if not isinstance(data, dict):
        data = _normalizar_json_materiales_con_ia(texto, tipo="web", api_key=ticket_key, model=ticket_model)
    if not isinstance(data, dict):
        data = {"proveedor": None, "fecha": None, "total_ticket": None, "articulos": []}
    data["tipo_documento"] = data.get("tipo_documento") or "web"
    data["iva_incluido"] = True
    data["modo_busqueda"] = modo
    data = _limpiar_resultado_ia(data, origen_tipo="ticket")
    arts = []
    vistos_tienda = set()
    for a in data.get("articulos") or []:
        if not isinstance(a, dict):
            continue
        nrm = _normalizar_articulo(a)
        nrm["fuente"] = str(a.get("fuente") or "web").strip() or "web"
        nrm["url"] = str(a.get("url") or "").strip()
        if not nrm.get("proveedor"):
            nrm["proveedor"] = str(data.get("proveedor") or "").strip()
        nrm["faena_id"] = None
        nrm["_solo_materiales"] = True
        if modo == "comparar":
            clave = (nrm.get("proveedor") or "").strip().lower()
            if clave and clave in vistos_tienda and len(vistos_tienda) >= 4:
                continue
            if clave:
                vistos_tienda.add(clave)
        arts.append(nrm)
    if modo == "catalogo_tienda":
        arts = _filtrar_articulos_tienda(arts, q)
    arts = _enriquecer_urls_productos(arts, grounding)
    # En cruzada, ordenar por nombre y precio para leer mejor
    if modo == "cruzada":
        arts.sort(key=lambda x: (
            str(x.get("nombre") or "").lower(),
            float(x.get("precio_unitario") or 0),
            str(x.get("proveedor") or "").lower(),
        ))
    data["articulos"] = arts[:n]
    data["query"] = q
    data["tipo_fuente"] = "web"
    if modo == "catalogo_tienda":
        tiendas = _tiendas_en_consulta(q)
        if tiendas:
            canon = tiendas[0]
            data["proveedor"] = (
                "Obramat" if canon == "obramat"
                else ("Leroy Merlin" if canon == "leroy merlin" else canon.title())
            )
        elif not data.get("proveedor") and arts:
            data["proveedor"] = arts[0].get("proveedor") or None
    else:
        data["proveedor"] = None
    if arts:
        try:
            from secretario import guardar_extraccion_compra
            data["ficha"] = guardar_extraccion_compra("web", data, None)
        except Exception:
            pass
    return data


@app.route("/api/materiales/buscar-web", methods=["POST"])
def materiales_buscar_web():
    datos = request.json or {}
    query = (datos.get("query") or datos.get("busqueda") or datos.get("descripcion") or "").strip()
    if not query:
        return jsonify({"ok": False, "error": "Escribe qué material quieres buscar"}), 400
    max_resultados = datos.get("max_resultados", 8)
    try:
        data = _buscar_materiales_en_web(query, max_resultados=max_resultados)
        if not (data.get("articulos") or []):
            return jsonify({"ok": True, "data": data, "aviso": "No se encontraron productos"})
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error buscando en la web: {str(e)}"}), 502


def _extraer_json_de_texto(texto):
    bruto = (texto or "").strip()
    if not bruto:
        return None

    # Quita fences tipo ```json ... ``` si vienen en la respuesta.
    bruto = re.sub(r"^```(?:json)?\s*", "", bruto, flags=re.IGNORECASE)
    bruto = re.sub(r"\s*```$", "", bruto).strip()

    try:
        return json.loads(bruto)
    except Exception:
        pass

    # A veces el modelo devuelve un JSON serializado como string.
    if (bruto.startswith('"') and bruto.endswith('"')) or (bruto.startswith("'") and bruto.endswith("'")):
        try:
            desescapado = json.loads(bruto)
            if isinstance(desescapado, str):
                try:
                    return json.loads(desescapado)
                except Exception:
                    pass
        except Exception:
            pass

    m = re.search(r"\{[\s\S]*\}", bruto)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _normalizar_json_materiales_con_ia(texto_crudo, tipo="ticket", api_key=None, model=None):
    txt = (texto_crudo or "").strip()
    if not txt:
        return None
    system = (
        f"Convierte la salida de un extractor de {tipo} a JSON estricto. "
        "Devuelve SOLO un objeto JSON con: proveedor, fecha, total_ticket, tipo_documento, iva_incluido, iva_porcentaje, "
        "articulos:[{nombre,cantidad,precio_unitario,total,unidad}]. "
        "Copia importes tal cual; marca iva_incluido según ticket (true) o factura (false). Si faltan campos, usa null. No añadas explicaciones."
    )
    raw = _peticion_gemini(
        contents=[{"role": "user", "parts": [{"text": txt}]}],
        system_instruction=system,
        response_mime_type="application/json",
        max_tokens=1200,
        temperature=0,
        api_key=api_key,
        model=model,
    )
    salida = _gemini_extraer_texto(raw)
    return _extraer_json_de_texto(salida)


def _normalizar_articulo(art):
    raw_faena = art.get("faena_id") if isinstance(art, dict) else None
    solo_materiales = False
    faena_item = None
    if isinstance(art, dict) and "faena_id" in art:
        s = str(raw_faena if raw_faena is not None else "").strip().lower()
        if s in {"", "materiales", "almacen", "almacén", "none", "null"}:
            solo_materiales = True
            faena_item = None
        else:
            faena_item = _parse_faena_id_seguro(raw_faena)
    # Recalcular dto + total; si ya viene con IVA (flujo ticket limpio), factor=1
    resuelto = _resolver_importes_articulo(art if isinstance(art, dict) else {}, factor_iva=1.0)
    cantidad = _to_float_seguro(resuelto.get("cantidad"))
    if cantidad <= 0:
        cantidad = 1.0
    total = _to_float_seguro(resuelto.get("total"))
    precio = _to_float_seguro(resuelto.get("precio_unitario"))
    if total <= 0 and precio > 0:
        total = round(cantidad * precio, 2)
    if precio <= 0 and total > 0:
        precio = round(total / cantidad, 4)
    # Precio unitario efectivo = total/cantidad (materiales); total = coste línea (gastos)
    if total > 0 and cantidad > 0:
        precio = round(total / cantidad, 4)
    return {
        "nombre": str((art or {}).get("nombre") or "").strip(),
        "cantidad": cantidad,
        "precio_unitario": precio,
        "total": round(total, 2),
        "descuento_porcentaje": _to_float_seguro(resuelto.get("descuento_porcentaje")),
        "descuento_importe": _to_float_seguro(resuelto.get("descuento_importe")),
        "precio_lista": _to_float_seguro(resuelto.get("precio_lista")),
        "unidad": str((art or {}).get("unidad") or "ud").strip() or "ud",
        "categoria": str((art or {}).get("categoria") or "").strip(),
        "definicion": str((art or {}).get("definicion") or "").strip(),
        "proveedor": str((art or {}).get("proveedor") or "").strip(),
        "fuente": str((art or {}).get("fuente") or "").strip(),
        "url": str((art or {}).get("url") or "").strip(),
        "faena_id": faena_item,
        "_solo_materiales": solo_materiales,
    }


def _parse_faena_id_seguro(valor):
    try:
        if isinstance(valor, str) and valor.strip().lower() in {
            "", "materiales", "almacen", "almacén", "none", "null"
        }:
            return None
        faena_id = int(valor or 0)
        return faena_id if faena_id > 0 else None
    except Exception:
        return None


def _faena_gasto_de_articulo(art_norm, faena_global):
    """Destino de gasto por línea: faena concreta, o None = solo lista de materiales."""
    if not isinstance(art_norm, dict):
        return faena_global
    if art_norm.get("_solo_materiales"):
        return None
    if art_norm.get("faena_id"):
        return art_norm.get("faena_id")
    return faena_global


def _parse_bool_seguro(valor, por_defecto=True):
    if valor is None:
        return por_defecto
    if isinstance(valor, bool):
        return valor
    txt = str(valor).strip().lower()
    if txt in ("1", "true", "si", "sí", "yes", "y", "on"):
        return True
    if txt in ("0", "false", "no", "n", "off"):
        return False
    return por_defecto


def _persistir_resultado_ia_en_nube(faena_id, origen, data):
    faena_id_ok = _parse_faena_id_seguro(faena_id)
    proveedor_global = str((data or {}).get("proveedor") or "").strip()
    articulos = (data or {}).get("articulos") or []
    resumen = {
        "origen": (origen or "ticket").strip().lower(),
        "faena_id": faena_id_ok,
        "materiales_creados": 0,
        "materiales_actualizados": 0,
        "precios_actualizados": 0,
        "gastos_creados": 0,
        "errores": [],
    }
    if not isinstance(articulos, list):
        return resumen

    conn = get_connection()
    try:
        mats = filas_a_lista(conn.execute("SELECT id, nombre, unidad, categoria, definicion FROM materiales").fetchall())
        idx_mat = {}
        for m in mats:
            nombre = (m.get("nombre") or "").strip()
            if nombre:
                idx_mat[_normalizar_texto_busqueda(nombre)] = m

        for i, art in enumerate(articulos):
            if not isinstance(art, dict):
                continue
            try:
                a = _normalizar_articulo(art)
                nombre = (a.get("nombre") or "").strip()
                if not nombre:
                    continue

                norm = _normalizar_texto_busqueda(nombre)
                mat = idx_mat.get(norm)
                mat_id = None
                if mat:
                    mat_id = mat.get("id")
                    unidad = a.get("unidad") or mat.get("unidad") or "ud"
                    categoria = a.get("categoria") or mat.get("categoria") or "Otro"
                    definicion = a.get("definicion")
                    if not definicion:
                        definicion = mat.get("definicion") or ""
                    conn.execute(
                        "UPDATE materiales SET unidad=?, categoria=?, definicion=? WHERE id=?",
                        (unidad, categoria, definicion, mat_id),
                    )
                    resumen["materiales_actualizados"] += 1
                else:
                    cur = conn.cursor()
                    cur.execute(
                        "INSERT INTO materiales (nombre, unidad, categoria, definicion) VALUES (?, ?, ?, ?)",
                        (nombre, a.get("unidad") or "ud", a.get("categoria") or "Otro", a.get("definicion") or ""),
                    )
                    mat_id = cur.lastrowid
                    idx_mat[norm] = {"id": mat_id, "nombre": nombre}
                    resumen["materiales_creados"] += 1

                precio = _to_float_seguro(a.get("precio_unitario"))
                proveedor_linea = str(a.get("proveedor") or proveedor_global or "").strip()
                if mat_id and proveedor_linea and precio > 0:
                    ex = conn.execute(
                        "SELECT id FROM precios WHERE material_id=? AND proveedor=?",
                        (mat_id, proveedor_linea),
                    ).fetchone()
                    if ex:
                        conn.execute(
                            "UPDATE precios SET precio_unitario=?, fecha_actualizacion=datetime('now') WHERE id=?",
                            (precio, ex["id"]),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO precios (material_id, proveedor, precio_unitario, fecha_actualizacion) VALUES (?, ?, ?, datetime('now'))",
                            (mat_id, proveedor_linea, precio),
                        )
                    resumen["precios_actualizados"] += 1

                faena_linea = _faena_gasto_de_articulo(a, faena_id_ok)
                if faena_linea:
                    cant_g = _to_float_seguro(a.get("cantidad") or 1) or 1.0
                    total_g = _to_float_seguro(a.get("total") or 0)
                    if total_g <= 0:
                        total_g = round(cant_g * _to_float_seguro(a.get("precio_unitario") or 0), 2)
                    # Gasto = coste total de línea; precio_unitario coherente = total/cantidad
                    precio_g = round(total_g / cant_g, 4) if cant_g else total_g
                    conn.execute(
                        "INSERT INTO gastos_faena (faena_id, tipo, descripcion, cantidad, precio_unitario, total, ticket_foto) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            faena_linea,
                            resumen["origen"],
                            nombre,
                            cant_g,
                            precio_g,
                            round(total_g, 2),
                            "",
                        ),
                    )
                    resumen["gastos_creados"] += 1
            except Exception as e:
                resumen["errores"].append(f"articulo[{i}]: {str(e)}")

        conn.commit()
        return resumen
    finally:
        conn.close()


def _to_float_seguro(valor):
    try:
        if isinstance(valor, str):
            valor = valor.replace("€", "").replace(" ", "").replace(",", ".")
        return float(valor or 0)
    except Exception:
        return 0.0


def _normalizar_texto_busqueda(texto):
    txt = (texto or "").lower()
    txt = txt.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    txt = txt.replace("ü", "u").replace("ñ", "n")
    txt = re.sub(r"[^a-z0-9\s]", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _tokens_memoria(texto):
    stop = {
        "que", "quien", "cual", "cuales", "cuanto", "cuanta", "cuantos", "cuantas", "de", "del", "la", "el", "los", "las",
        "es", "son", "tiene", "tienen", "hay", "para", "una", "un", "y", "o", "me", "dime", "quiero", "ver",
        "por", "favor", "puedo", "podrias", "podrias", "podria", "ser", "al", "en", "con", "sin", "sobre"
    }
    return [t for t in _normalizar_texto_busqueda(texto).split() if len(t) > 1 and t not in stop]


def _guardar_memoria_ia(pregunta, respuesta, contexto_tipo="general", alcance="general", faena_id=0, fuente="local"):
    try:
        conn = get_connection()
        try:
            tokens = " ".join(_tokens_memoria(pregunta))[:2000]
            conn.execute(
                """
                INSERT INTO ia_memoria (pregunta, respuesta, contexto_tipo, alcance, faena_id, tokens, fuente)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (pregunta[:5000], respuesta[:15000], contexto_tipo or "general", alcance or "general", int(faena_id or 0), tokens, fuente or "local"),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[AVISO] No se pudo guardar memoria IA: {e}")


def _buscar_memoria_ia(pregunta, contexto_tipo="general", alcance="general", faena_id=0):
    tokens = _tokens_memoria(pregunta)
    if not tokens:
        return None
    pregunta_normalizada = _normalizar_texto_busqueda(pregunta)
    conn = get_connection()
    try:
        filas = conn.execute(
            """
            SELECT pregunta, respuesta, contexto_tipo, alcance, faena_id, tokens
            FROM ia_memoria
            ORDER BY id DESC
            LIMIT 200
            """
        ).fetchall()
    finally:
        conn.close()

    mejor = None
    for fila in filas_a_lista(filas):
        misma_pregunta = _normalizar_texto_busqueda(fila.get("pregunta") or "") == pregunta_normalizada
        mismo_contexto = str(fila.get("contexto_tipo") or "") == str(contexto_tipo or "")
        mismo_alcance = str(fila.get("alcance") or "") == str(alcance or "")
        misma_faena = int(fila.get("faena_id") or 0) == int(faena_id or 0)
        if misma_pregunta and mismo_contexto and mismo_alcance and misma_faena:
            return fila
    return mejor


def _tokens_pregunta(texto):
    stop = {
        "cual", "cuales", "cuanto", "cuanta", "cuantos", "cuantas", "de", "del", "la", "el", "los", "las",
        "es", "son", "tiene", "hay", "para", "una", "un", "y", "o", "me", "dime", "quiero", "ver",
        "presupuesto", "importe", "direccion", "cliente", "faena", "trabajo", "armario"
    }
    return [t for t in _normalizar_texto_busqueda(texto).split() if len(t) > 1 and t not in stop]


def _buscar_faenas_db():
    conn = get_connection()
    try:
        filas = conn.execute(
            """
            SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.archivada, f.direccion,
                   c.nombre AS cliente_nombre
            FROM faenas f
            LEFT JOIN clientes c ON c.id = f.cliente_id
            ORDER BY f.id DESC
            """
        ).fetchall()
        return filas_a_lista(filas)
    finally:
        conn.close()


def _mejor_faena_para_tokens(faenas, tokens, exigir_tipo=False):
    mejor = None
    mejor_score = -1
    for faena in faenas:
        cliente = _normalizar_texto_busqueda(faena.get("cliente_nombre") or "")
        trabajo = _normalizar_texto_busqueda(faena.get("tipo_trabajo") or "")
        score = 0
        for tk in tokens:
            if tk in cliente:
                score += 3
            if tk in trabajo:
                score += 2
        if exigir_tipo and not any(tk in trabajo for tk in tokens):
            score -= 2
        if score > mejor_score:
            mejor = faena
            mejor_score = score
    return mejor if mejor_score > 0 else None


def _respuesta_ia_local(pregunta, contexto, faena_id=None):
    txt = (pregunta or "").strip().lower()
    ctx = contexto if isinstance(contexto, dict) else {}
    contexto_tipo = (ctx.get("contexto_tipo") or ctx.get("tipo") or "general") if isinstance(ctx, dict) else "general"
    alcance = (ctx.get("alcance") or "general") if isinstance(ctx, dict) else "general"

    faenas = ctx.get("faenas") if isinstance(ctx.get("faenas"), list) else []
    materiales = ctx.get("materiales") if isinstance(ctx.get("materiales"), list) else []

    memoria = _buscar_memoria_ia(pregunta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
    consulta_precio_material = any(k in txt for k in ["material", "materiales", "precio", "precios", "coste", "costo", "bisagra", "bisagras"])
    respuesta_memoria = (memoria.get("respuesta") or "").strip() if memoria else ""
    if memoria and respuesta_memoria and not (consulta_precio_material and respuesta_memoria.startswith("Puedo ayudarte")):
        return memoria.get("respuesta")

    if not faenas:
        conn = get_connection()
        try:
            filas = conn.execute(
                """
                SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.archivada,
                       c.nombre AS cliente_nombre
                FROM faenas f
                LEFT JOIN clientes c ON c.id = f.cliente_id
                ORDER BY f.id DESC
                """
            ).fetchall()
            faenas = filas_a_lista(filas)
        finally:
            conn.close()

    if not materiales:
        conn = get_connection()
        try:
            filas = conn.execute(
                """
                SELECT m.nombre, m.categoria, m.definicion, p.proveedor, p.precio_unitario
                FROM materiales m
                LEFT JOIN precios p ON p.material_id = m.id
                """
            ).fetchall()
            tmp = {}
            for fila in filas_a_lista(filas):
                clave = (fila.get("nombre") or "").strip()
                if not clave:
                    continue
                if clave not in tmp:
                    tmp[clave] = {
                        "nombre": clave,
                        "categoria": fila.get("categoria") or "",
                        "definicion": fila.get("definicion") or "",
                        "precios": []
                    }
                if fila.get("precio_unitario") is not None:
                    tmp[clave]["precios"].append({
                        "proveedor": fila.get("proveedor") or "",
                        "precio": _to_float_seguro(fila.get("precio_unitario")),
                    })
            materiales = list(tmp.values())
        finally:
            conn.close()

    faenas_activas = [f for f in faenas if int(_to_float_seguro(f.get("archivada"))) == 0]
    total_activas = sum(_to_float_seguro(f.get("importe")) for f in faenas_activas)
    total_global = sum(_to_float_seguro(f.get("importe")) for f in faenas)
    faena_seleccionada = next((f for f in faenas if str(f.get("id")) == str(faena_id)), None) if faena_id else None

    if faena_seleccionada and any(k in txt for k in ["presupuesto", "importe", "cuanto cuesta", "cuanto es"]):
        return (
            f"El presupuesto de la faena {faena_seleccionada.get('numero', '')}"
            f" de {faena_seleccionada.get('cliente_nombre', 'sin cliente')}"
            f" ({faena_seleccionada.get('tipo_trabajo', faena_seleccionada.get('trabajo', 'sin tipo'))})"
            f" es de {_to_float_seguro(faena_seleccionada.get('importe')):.2f} EUR."
        )

    if faena_seleccionada and any(k in txt for k in ["direccion", "dirección", "donde", "dónde"]):
        direccion_sel = (faena_seleccionada.get("direccion") or "").strip()
        if direccion_sel:
            return f"La dirección de {faena_seleccionada.get('cliente_nombre', 'esa faena')} es: {direccion_sel}."
        return f"No tengo dirección guardada para {faena_seleccionada.get('cliente_nombre', 'esa faena')}."

    if any(k in txt for k in ["presupuesto", "importe", "cuanto cuesta", "cuanto es"]) and any(k in txt for k in ["puri", "armario", "maria", "jose", "susana"]):
        faenas_db = _buscar_faenas_db()
        tokens = _tokens_pregunta(pregunta)
        match = _mejor_faena_para_tokens(faenas_db, tokens, exigir_tipo=("armario" in _normalizar_texto_busqueda(pregunta)))
        if match:
            return (
                f"El presupuesto de la faena {match.get('numero', '')}"
                f" de {match.get('cliente_nombre', 'sin cliente')}"
                f" ({match.get('tipo_trabajo', 'sin tipo')}) es de {_to_float_seguro(match.get('importe')):.2f} EUR."
            )

    if any(k in txt for k in ["direccion", "dirección", "donde", "dónde"]):
        faenas_db = _buscar_faenas_db()
        tokens = _tokens_pregunta(pregunta)
        match = _mejor_faena_para_tokens(faenas_db, tokens)
        if match:
            direccion = (match.get("direccion") or "").strip()
            if direccion:
                return f"La dirección de {match.get('cliente_nombre', 'ese cliente')} es: {direccion}."
            return f"No tengo dirección guardada para {match.get('cliente_nombre', 'ese cliente')}."

    if any(k in txt for k in ["cuánto he cobrado", "cuanto he cobrado", "total cobrado", "importe total", "he cobrado en total"]):
        respuesta = (
            f"Total cobrado en faenas activas: {total_activas:.2f} EUR.\n"
            f"Total acumulado (activas + archivadas): {total_global:.2f} EUR.\n"
            f"Faenas activas: {len(faenas_activas)} de {len(faenas)} en total."
        )
        _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
        return respuesta

    if ("faena" in txt or "faenas" in txt) and any(k in txt for k in ["tiene", "tengo", "de", "del"]):
        tokens = _tokens_pregunta(pregunta)
        candidatas = []
        for faena in faenas:
            cliente = _normalizar_texto_busqueda(faena.get("cliente_nombre") or faena.get("cliente") or "")
            trabajo = _normalizar_texto_busqueda(faena.get("tipo_trabajo") or faena.get("trabajo") or "")
            numero = _normalizar_texto_busqueda(faena.get("numero") or "")
            score = 0
            for tk in tokens:
                if tk in cliente:
                    score += 3
                if tk in trabajo:
                    score += 1
                if tk in numero:
                    score += 1
            if score > 0:
                candidatas.append((score, faena))

        if candidatas:
            candidatas.sort(key=lambda item: (-item[0], -(item[1].get("id") or 0)))
            mejor_score = candidatas[0][0]
            faenas_cliente = [f for score, f in candidatas if score == mejor_score]
            nombre_cliente = faenas_cliente[0].get("cliente_nombre") or faenas_cliente[0].get("cliente") or "ese cliente"
            lineas = [
                f"- {f.get('numero', '')} | {f.get('tipo_trabajo', f.get('trabajo', 'Sin descripción'))} | {_to_float_seguro(f.get('importe')):.2f} EUR"
                for f in faenas_cliente[:10]
            ]
            extra = "" if len(faenas_cliente) <= 10 else f"\nY {len(faenas_cliente) - 10} más."
            respuesta = f"{nombre_cliente} tiene {len(faenas_cliente)} faena(s):\n" + "\n".join(lineas) + extra
            _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
            return respuesta

    if ("faena" in txt or "faenas" in txt) and any(k in txt for k in ["activ", "pendient", "no archiv", "abierta"]):
        if not faenas_activas:
            return "No hay faenas activas ahora mismo."
        top = faenas_activas[:8]
        lineas = [f"- {f.get('numero', '')} | {f.get('cliente_nombre', '')} | {f.get('tipo_trabajo', '')}" for f in top]
        extra = "" if len(faenas_activas) <= len(top) else f"\nY {len(faenas_activas) - len(top)} más."
        respuesta = "Faenas activas:\n" + "\n".join(lineas) + extra
        _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
        return respuesta

    if any(k in txt for k in ["cliente con más faenas", "cliente con mas faenas", "mejor cliente", "cliente más activo", "cliente mas activo"]):
        conteo = {}
        for f in faenas_activas or faenas:
            nombre = (f.get("cliente_nombre") or f.get("cliente") or "Sin cliente").strip() or "Sin cliente"
            conteo[nombre] = conteo.get(nombre, 0) + 1
        if not conteo:
            return "No hay datos de clientes suficientes para calcularlo."
        cliente, cantidad = sorted(conteo.items(), key=lambda x: x[1], reverse=True)[0]
        respuesta = f"El cliente con más faenas es {cliente} con {cantidad} faena(s)."
        _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
        return respuesta

    tokens_material = [
        tk for tk in _tokens_pregunta(pregunta)
        if tk not in {"material", "materiales", "precio", "precios", "coste", "costo", "cuanto", "cuanta", "cuantos", "cuantas", "tiene", "tienen", "hay", "proveedor", "proveedores"}
    ]
    if (contexto_tipo == "materiales" or any(k in txt for k in ["material", "materiales", "precio", "precios", "proveedor", "proveedores"])) and tokens_material:
        coincidencias = []
        for material in materiales:
            precios_material = material.get("precios") or []
            campos = [material.get("nombre"), material.get("categoria"), material.get("definicion")]
            for precio in precios_material:
                campos.extend([precio.get("proveedor"), precio.get("precio"), precio.get("precio_unitario"), precio.get("fecha_actualizacion")])
            texto_material = _normalizar_texto_busqueda(" ".join(str(c or "") for c in campos))
            coincidencias_material = 0
            for token in tokens_material:
                variantes = [token]
                if len(token) > 4 and token.endswith("s"):
                    variantes.append(token[:-1])
                if any(variante in texto_material for variante in variantes):
                    coincidencias_material += 1
            if coincidencias_material:
                coincidencias.append((material, coincidencias_material))
        if coincidencias:
            coincidencias.sort(key=lambda item: (-item[1], str(item[0].get("nombre") or "").lower()))
            lineas = []
            for material, _ in coincidencias[:15]:
                precios = material.get("precios") or []
                detalle = ", ".join(
                    f"{p.get('proveedor') or 'sin proveedor'}: {_to_float_seguro(p.get('precio') if 'precio' in p else p.get('precio_unitario')):.2f} EUR"
                    for p in precios
                ) or "sin precio registrado"
                lineas.append(f"- {material.get('nombre') or 'Sin nombre'} | {material.get('categoria') or 'Sin categoría'} | {detalle}")
            respuesta = "Materiales encontrados:\n" + "\n".join(lineas)
            _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
            return respuesta

    if any(k in txt for k in ["material", "materiales"]) and any(k in txt for k in ["caro", "caros", "más caro", "mas caro", "precio"]):
        ranking = []
        for m in materiales:
            nombre = (m.get("nombre") or "").strip()
            if not nombre:
                continue
            for p in (m.get("precios") or []):
                precio = _to_float_seguro(p.get("precio") if "precio" in p else p.get("precio_unitario"))
                if precio > 0:
                    ranking.append((precio, nombre, p.get("proveedor") or ""))
        if not ranking:
            return "No hay precios registrados para calcular materiales más caros."
        ranking.sort(reverse=True, key=lambda x: x[0])
        top = ranking[:5]
        lineas = [f"- {nombre}: {precio:.2f} EUR ({proveedor or 'sin proveedor'})" for precio, nombre, proveedor in top]
        respuesta = "Materiales más caros registrados:\n" + "\n".join(lineas)
        _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
        return respuesta

    tokens_trabajo = [
        tk for tk in _tokens_pregunta(pregunta)
        if tk not in {"trabajo", "trabajos", "faena", "faenas", "datos", "general"}
    ]
    if contexto_tipo in {"general", "trabajos"} and tokens_trabajo:
        coincidencias_trabajo = []
        for faena in faenas:
            texto_faena = _normalizar_texto_busqueda(json.dumps(faena, ensure_ascii=False))
            coincidencias = sum(1 for token in tokens_trabajo if token in texto_faena or (token.endswith("s") and token[:-1] in texto_faena))
            if coincidencias:
                coincidencias_trabajo.append((faena, coincidencias))
        if coincidencias_trabajo:
            coincidencias_trabajo.sort(key=lambda item: (-item[1], -(int(item[0].get("id") or 0))))
            lineas = []
            for faena, _ in coincidencias_trabajo[:10]:
                lineas.append(
                    f"- {faena.get('numero') or faena.get('id') or ''} | "
                    f"{faena.get('cliente_nombre') or 'Sin cliente'} | "
                    f"{faena.get('tipo_trabajo') or faena.get('trabajo') or 'Sin trabajo'} | "
                    f"Importe: {_to_float_seguro(faena.get('importe')):.2f} EUR"
                )
            respuesta = "Trabajos encontrados:\n" + "\n".join(lineas)
            _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
            return respuesta

    if faena_id:
        faena = next((f for f in faenas if str(f.get("id")) == str(faena_id)), None)
        if faena:
            respuesta = (
                "Resumen de la faena seleccionada:\n"
                f"- Número: {faena.get('numero', '')}\n"
                f"- Cliente: {faena.get('cliente_nombre', '')}\n"
                f"- Trabajo: {faena.get('tipo_trabajo', '')}\n"
                f"- Importe: {_to_float_seguro(faena.get('importe')):.2f} EUR"
            )
            _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
            return respuesta

    respuesta = (
        "Puedo ayudarte con estas consultas:\n"
        "- Cuánto has cobrado (activas y total).\n"
        "- Qué faenas siguen activas.\n"
        "- Qué cliente tiene más faenas.\n"
        "- Materiales más caros según precios registrados."
    )
    _guardar_memoria_ia(pregunta, respuesta, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
    return respuesta


def _respuesta_ia_cloud(pregunta, contexto, faena_id=None):
    if not IA_API_KEY:
        raise RuntimeError("No hay API key configurada")
    if _ia_provider_activo() == "gemini":
        raw = _peticion_gemini(
            contents=[
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "pregunta": pregunta,
                                    "faena_id": faena_id,
                                    "contexto": contexto,
                                },
                                ensure_ascii=False,
                            )
                        }
                    ],
                }
            ],
            system_instruction=(
                "Eres un asistente general para gestionar faenas de carpinteria. "
                "Responde en espanol, de forma concreta pero flexible, entendiendo preguntas nuevas sin depender de frases prefijadas. "
                "Usa SOLO los datos del contexto aportado. El contexto seleccionado puede ser general, materiales o trabajos. "
                "Si preguntan por materiales o precios, cita material, proveedor y precio. Si preguntan por trabajos, cita faena, cliente, estado, importes y datos relevantes. "
                "Si no hay datos suficientes, dilo claramente y no inventes información."
            ),
            max_tokens=500,
            temperature=0.2,
        )
        return _gemini_extraer_texto(raw)

    raise RuntimeError("Proveedor IA no soportado")


def _leer_texto_documento_para_ia(ruta):
    if not ruta or not os.path.exists(ruta):
        return ""
    ext = os.path.splitext(ruta)[1].lower()
    try:
        if ext in [".txt", ".md", ".csv", ".log"]:
            with open(ruta, "r", encoding="utf-8", errors="ignore") as f:
                return f.read().strip()
        if ext == ".pdf":
            try:
                import fitz
            except Exception:
                return ""
            doc = fitz.open(ruta)
            texto = []
            for page in doc:
                try:
                    texto.append(page.get_text())
                except Exception:
                    pass
            doc.close()
            return "\n".join(texto).strip()
    except Exception:
        return ""
    return ""


def _leer_texto_documento_base64_para_ia(archivo_base64, nombre="", mime_type=""):
    if not archivo_base64:
        return ""
    try:
        bruto = base64.b64decode(limpiar_data_b64(archivo_base64))
    except Exception:
        return ""

    ext = os.path.splitext((nombre or "").strip())[1].lower()
    mime = (mime_type or "").lower().strip()

    if ext == ".pdf" or "pdf" in mime:
        try:
            import fitz
            doc = fitz.open(stream=bruto, filetype="pdf")
            texto = []
            for page in doc:
                try:
                    texto.append(page.get_text())
                except Exception:
                    pass
            doc.close()
            texto_extraido = "\n".join(texto).strip()
            if texto_extraido:
                return texto_extraido

            # Algunos tickets son PDFs escaneados y no tienen capa de texto.
            # Renderizamos solo las primeras paginas para mantener el tiempo bajo control.
            if pytesseract is None or Image is None:
                return ""
            doc = fitz.open(stream=bruto, filetype="pdf")
            paginas_ocr = []
            for indice, page in enumerate(doc):
                if indice >= 3:
                    break
                try:
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    imagen = Image.open(io.BytesIO(pixmap.tobytes("png")))
                    ocr = _texto_ocr_desde_imagen_base64(
                        "data:image/png;base64," + base64.b64encode(pixmap.tobytes("png")).decode("ascii")
                    )
                    if ocr:
                        paginas_ocr.append(ocr)
                except Exception:
                    continue
            doc.close()
            return "\n\n".join(paginas_ocr).strip()
        except Exception:
            return ""

    for enc in ("utf-8", "latin-1"):
        try:
            return bruto.decode(enc, errors="ignore").strip()
        except Exception:
            continue
    return ""


def _imagenes_de_pdf_bytes(bruto, max_paginas=4):
    imagenes = []
    if not bruto:
        return imagenes
    try:
        import fitz
        doc = fitz.open(stream=bruto, filetype="pdf")
    except Exception:
        return imagenes
    try:
        tope = min(len(doc), max_paginas)
        for i in range(tope):
            try:
                pix = doc[i].get_pixmap(matrix=fitz.Matrix(2.2, 2.2), alpha=False)
                png = pix.tobytes("png")
                data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                if len(png) > 3_500_000:
                    data_url = _comprimir_imagen_data_url(data_url, max_lado=1800, calidad=88)
                imagenes.append(data_url)
            except Exception:
                continue
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return imagenes


def _ocr_pdf_bytes(bruto, max_paginas=4):
    if not bruto or pytesseract is None or Image is None:
        return ""
    try:
        import fitz
        doc = fitz.open(stream=bruto, filetype="pdf")
    except Exception:
        return ""
    paginas = []
    try:
        tope = min(len(doc), max_paginas)
        for i in range(tope):
            try:
                pix = doc[i].get_pixmap(matrix=fitz.Matrix(2.2, 2.2), alpha=False)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                txt = ""
                for lang in ["spa", "spa+eng", "eng"]:
                    try:
                        cand = pytesseract.image_to_string(img, lang=lang, config="--psm 6", timeout=15)
                    except Exception:
                        cand = ""
                    if cand and len(cand) > len(txt):
                        txt = cand
                if txt.strip():
                    paginas.append(txt.strip())
            except Exception:
                continue
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return "\n".join(paginas).strip()


def _primera_pagina_pdf_base64(archivo_base64, nombre="", mime_type=""):
    if not archivo_base64:
        return ""
    try:
        bruto = base64.b64decode(limpiar_data_b64(archivo_base64))
    except Exception:
        return ""
    if not (bruto[:5] == b"%PDF-" or _es_pdf_nombre(nombre) or "pdf" in (mime_type or "").lower()):
        return ""
    imgs = _imagenes_de_pdf_bytes(bruto, max_paginas=1)
    return imgs[0] if imgs else ""


def _comprimir_imagen_data_url(data_url, max_lado=1280, calidad=72):
    if not data_url or Image is None:
        return data_url
    try:
        bruto = base64.b64decode(limpiar_data_b64(data_url))
        img = Image.open(io.BytesIO(bruto)).convert("RGB")
        w, h = img.size
        lado = max(w, h) or 1
        if lado > max_lado:
            escala = max_lado / float(lado)
            img = img.resize((max(1, int(w * escala)), max(1, int(h * escala))), getattr(Image, "LANCZOS", 1))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=calidad, optimize=True)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return data_url


def _texto_ocr_desde_imagen_base64(data_b64):
    if not data_b64 or pytesseract is None or Image is None:
        return ""
    try:
        bruto = limpiar_data_b64(data_b64)
        img_bytes = base64.b64decode(bruto)
        img = Image.open(io.BytesIO(img_bytes))
        variantes = [img]
        try:
            gris = ImageOps.grayscale(img) if ImageOps is not None else img
            if ImageEnhance is not None:
                gris = ImageEnhance.Contrast(gris).enhance(1.8)
            variantes.append(gris)
        except Exception:
            pass

        mejor = ""
        for v in variantes:
            for lang in ["spa", "spa+eng", "eng"]:
                try:
                    txt = pytesseract.image_to_string(v, lang=lang, config="--psm 6", timeout=12)
                    if txt and len(txt) > len(mejor):
                        mejor = txt
                except Exception:
                    continue
        return (mejor or "").strip()
    except Exception:
        return ""


def _linea_ocr_es_ruido(linea):
    baja = unicodedata.normalize("NFKD", (linea or "").strip().lower())
    baja = "".join(c for c in baja if unicodedata.category(c) != "Mn")
    if not baja:
        return True
    if re.fullmatch(r"[\d\s.,€%$/-]+", baja):
        return True
    frases = (
        "base imponible", "total factura", "importe total", "total pedido",
        "cuota iva", "aviso importante", "forma de pago", "datos de envio",
        "observaciones al presupuesto", "su referencia",
    )
    if any(p in baja for p in frases):
        return True
    if any(p in baja for p in ("www.", "http://", "https://", "gracias", "albaran")):
        return True
    if re.search(r"\b(iva|cif|nif)\b", baja) and not re.search(r"[a-z]{4,}", re.sub(r"\b(iva|cif|nif|eur|total|cuota)\b", " ", baja)):
        return True
    if re.search(r"\b(delegacion|tel|fax|avda)\b", baja) and "cant" not in baja:
        return True
    if re.match(r"^fecha\b", baja) and not re.search(r"\d+[.,]\d{2}", baja):
        return True
    if re.match(r"^(total|portes)\b", baja):
        return True
    return False


def _parse_fila_compra_ocr(linea):
    if _linea_ocr_es_ruido(linea):
        return None
    partes = (linea or "").strip().split()
    if len(partes) < 2:
        return None
    if not re.fullmatch(r"\d+[.,]\d{1,2}", partes[-1]):
        return None
    total = _parse_numero(partes[-1])
    i = len(partes) - 2
    if i >= 0 and re.fullmatch(r"\d{1,2}", partes[i]):
        dto = int(partes[i])
        if 0 <= dto <= 90:
            i -= 1
    precio = total
    if i >= 0 and re.fullmatch(r"\d+[.,]\d{1,2}", partes[i]):
        precio = _parse_numero(partes[i])
        i -= 1
    if i >= 0 and re.fullmatch(r"\d+[.,]\d{3,4}", partes[i]):
        i -= 1
    qty = 1.0
    if i >= 0 and re.fullmatch(r"\d+(?:[.,]\d+)?", partes[i]):
        qty = _parse_numero(partes[i]) or 1
        i -= 1
    nombre_parts = partes[: i + 1]
    if len(nombre_parts) >= 2 and re.fullmatch(r"\d+(?:[.,]\d+)?", nombre_parts[0]) and nombre_parts[1].lower() in {"x", "×"}:
        qty = _parse_numero(nombre_parts[0]) or qty
        nombre_parts = nombre_parts[2:]
    elif nombre_parts and re.fullmatch(r"\d+(?:[.,]\d+)?x", nombre_parts[0], re.I):
        qty = _parse_numero(nombre_parts[0][:-1]) or qty
        nombre_parts = nombre_parts[1:]
    nombre = " ".join(nombre_parts).strip(" -:;·'\t")
    if len(nombre) < 3:
        return None
    if re.match(r"^(total|portes|dto|descuento)\b", nombre, re.I):
        return None
    return {
        "nombre": nombre,
        "cantidad": qty or 1,
        "precio_unitario": precio,
        "total": total,
        "unidad": "ud",
    }


def _json_ticket_desde_ocr(texto):
    if not texto:
        return None
    lineas = [re.sub(r"\s+", " ", l).strip() for l in (texto or "").splitlines()]
    lineas = [l for l in lineas if l]
    if not lineas:
        return None

    proveedor = None
    for l in lineas:
        if len(l) > 90:
            continue
        if re.search(r"profesionales|\bS\.A\.\s*$|\bS\.L\.\s*$", l, re.I):
            proveedor = re.sub(r"\s+", " ", l).strip()[:120]
            break
    if not proveedor:
        for l in lineas[:16]:
            if any(ch.isalpha() for ch in l) and not re.search(r"\d+[.,]\d{2}", l) and not _linea_ocr_es_ruido(l) and len(l) < 80:
                proveedor = l[:120]
                break
    if not proveedor:
        proveedor = lineas[0][:120]

    fecha = None
    m_fecha = re.search(r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b", texto)
    if m_fecha:
        fecha = m_fecha.group(1)

    total_ticket = None
    for l in lineas:
        if "total pedido" in l.lower() or "total factura" in l.lower() or re.search(r"\btotal\b", l.lower()):
            if "base imponible" in l.lower():
                continue
            nums = re.findall(r"\d+[.,]\d{2}", l)
            if nums:
                total_ticket = _parse_numero(nums[-1])
                break
    base_imponible = None
    for l in lineas:
        if "base imponible" in l.lower():
            nums = re.findall(r"\d+[.,]\d{2}", l)
            if nums:
                base_imponible = _parse_numero(nums[-1])
                break
    if total_ticket is None and base_imponible is not None:
        total_ticket = base_imponible

    iva_pct = 21.0
    m_iva = re.search(r"\biva\b[^\d%]{0,12}(\d{1,2})(?:[.,](\d{1,2}))?\s*%?", texto, re.I)
    if m_iva:
        iva_pct = float(m_iva.group(1) + ("." + m_iva.group(2) if m_iva.group(2) else ""))
    texto_l = (texto or "").lower()
    es_factura = bool(
        "base imponible" in texto_l
        or "cuota iva" in texto_l
        or re.search(r"\bfactura\b", texto_l)
        or re.search(r"\balbaran\b|\balbarán\b", texto_l)
    )
    fusionadas = []
    pendiente = ""
    for l in lineas:
        if re.search(r"\d+[.,]\d{2}\s*$", l) and not _linea_ocr_es_ruido(l):
            if pendiente and len(pendiente) <= 90:
                fusionadas.append((pendiente + " " + l).strip())
            else:
                fusionadas.append(l)
            pendiente = ""
        elif not _linea_ocr_es_ruido(l) and len(l) <= 90:
            if re.search(r"\bS\.A\.|\bS\.L\.|\bfecha\b", l, re.I) and not re.search(r"\d+[.,]\d{2}\s*$", l):
                pendiente = ""
            else:
                pendiente = l
        else:
            pendiente = ""

    articulos = []
    vistos = set()
    for l in fusionadas:
        fila = _parse_fila_compra_ocr(l)
        if not fila:
            continue
        clave = (fila.get("nombre") or "").lower()
        if clave in vistos:
            continue
        vistos.add(clave)
        articulos.append(fila)
    if not articulos:
        # Facturas con descripción y importes en líneas distintas (p. ej. SALIMER)
        return _json_factura_lineas_sueltas(texto)
    return {
        "proveedor": proveedor,
        "fecha": fecha,
        "total_ticket": total_ticket,
        "tipo_documento": "factura" if es_factura else "ticket",
        "iva_incluido": (not es_factura),
        "iva_porcentaje": iva_pct,
        "articulos": articulos,
    }


def _json_factura_lineas_sueltas(texto):
    """Parser para facturas donde ref/descripcion/cantidades van en líneas separadas."""
    if not texto:
        return None
    lineas = [re.sub(r"\s+", " ", l).strip() for l in (texto or "").splitlines()]
    lineas = [l for l in lineas if l]
    if not lineas:
        return None
    proveedor = None
    for l in lineas:
        if re.search(r"profesionales|\bS\.A\.\s*$|\bS\.L\.\s*$", l, re.I) and len(l) < 100:
            proveedor = l[:120]
            break
    fecha = None
    m_fecha = re.search(r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b", texto)
    if m_fecha:
        fecha = m_fecha.group(1)
    total_ticket = None
    for l in lineas:
        if "total factura" in l.lower() or "total pedido" in l.lower():
            nums = re.findall(r"\d+[.,]\d{2}", l)
            if nums:
                total_ticket = _parse_numero(nums[-1])
                break
    if total_ticket is None:
        # TOTAL FACTURA suele ir seguido de importes en líneas posteriores
        for i, l in enumerate(lineas):
            if "total factura" in l.lower():
                for j in range(i + 1, min(i + 12, len(lineas))):
                    nums = re.findall(r"\d+[.,]\d{2}", lineas[j])
                    if nums and "iva" not in lineas[j].lower():
                        total_ticket = _parse_numero(nums[-1])
                break

    ruido = re.compile(
        r"albar[aá]n|referencia|descripci[oó]n|cantidad|precio|importe|base imponible|"
        r"cuota iva|total factura|suma importes|delegacion|registro mercantil|"
        r"datos de pago|agente:|mostrador|proveedor:|n\.?i\.?f|fax:|tel:",
        re.I,
    )
    articulos = []
    i = 0
    while i < len(lineas):
        l = lineas[i]
        # Bloque típico: Albarán nº → ref → descripción → números
        if re.match(r"^albar[aá]n\s*n", l, re.I) or (
            re.match(r"^[A-Z0-9]{6,}$", l) and i + 1 < len(lineas)
        ):
            # saltar "Albarán nº" y número
            j = i
            if re.match(r"^albar[aá]n\s*n", l, re.I):
                j = i + 1
                if j < len(lineas) and re.match(r"^\d+$", lineas[j]):
                    j += 1
            ref = ""
            if j < len(lineas) and re.match(r"^[A-Z0-9]{5,}$", lineas[j]) and not re.search(r"[.,]", lineas[j]):
                ref = lineas[j]
                j += 1
            if j >= len(lineas):
                i += 1
                continue
            nombre = lineas[j]
            if ruido.search(nombre) or re.match(r"^[\d.,]+$", nombre) or len(nombre) < 3:
                i += 1
                continue
            j += 1
            nums = []
            while j < len(lineas) and len(nums) < 6:
                if re.match(r"^albar[aá]n\s*n", lineas[j], re.I):
                    break
                if ruido.search(lineas[j]) and not re.search(r"\d", lineas[j]):
                    break
                encontrados = re.findall(r"\d+[.,]\d{1,4}|\d+", lineas[j])
                if encontrados and re.match(r"^[\d.,\s]+$", lineas[j].replace(" ", "")):
                    # Evitar partir "25,2" en 25 y 2: preferir un solo decimal por línea
                    if re.fullmatch(r"\d+[.,]\d{1,4}", lineas[j].replace(" ", "")):
                        nums.append(_parse_numero(lineas[j]))
                    else:
                        for n in encontrados:
                            nums.append(_parse_numero(n))
                    j += 1
                else:
                    break
            if nombre and nums:
                # Cabecera SALIMER/similar: Cantidad | M2/ml | Precio | %Dto | Importe
                # Tableros: precio €/m² y cantidad = m². Cantos/canteado: €/ml y cantidad = ml.
                total = nums[-1] if nums else None
                precio = None
                cantidad = nums[0] if nums else 1
                unidad = "ud"
                es_canto = bool(re.search(r"\bcanto\b|\bcanteado\b|canto pvc|canto abs", nombre, re.I))
                es_corte = bool(re.search(r"\bcorte\b|seccionadora", nombre, re.I))
                es_tablero = bool(re.search(
                    r"tablero|agplast|mdf|melamina|osb|\bdm\b|hazel|oak|roble|pino|abeto|mm\.?",
                    nombre, re.I,
                )) and not es_canto and not es_corte
                if len(nums) >= 5:
                    medida = nums[1]
                    precio = nums[2]
                    if medida and medida > 0:
                        cantidad = medida
                    if es_canto or es_corte:
                        unidad = "ml"
                    elif es_tablero:
                        unidad = "m2"
                    elif medida and medida > 0 and medida != nums[0]:
                        unidad = "m2"
                elif len(nums) >= 3:
                    precio = nums[-3] if len(nums) >= 4 else nums[1]
                    if es_canto or es_corte:
                        unidad = "ml"
                    elif es_tablero:
                        unidad = "m2"
                if precio is None and total is not None and cantidad:
                    try:
                        precio = round(float(total) / float(cantidad), 4)
                    except Exception:
                        precio = total
                if es_canto or es_corte:
                    cat = "Molduras-Maderas" if es_canto else "Trabajo"
                elif es_tablero:
                    cat = "Tableros"
                else:
                    cat = "Otros"
                defi_parts = []
                if ref:
                    defi_parts.append(ref)
                if unidad == "m2":
                    defi_parts.append("€/m²")
                elif unidad == "ml":
                    defi_parts.append("€/ml")
                articulos.append({
                    "nombre": nombre[:180],
                    "cantidad": cantidad or 1,
                    "precio_unitario": precio if precio is not None else 0,
                    "total": total if total is not None else precio,
                    "unidad": unidad,
                    "categoria": cat,
                    "definicion": " · ".join(defi_parts),
                    "fuente": "pdf",
                })
                i = j
                continue
        i += 1

    if not articulos:
        return None
    return {
        "proveedor": proveedor,
        "fecha": fecha,
        "total_ticket": total_ticket,
        "tipo_documento": "factura",
        "iva_incluido": False,
        "iva_porcentaje": 21,
        "articulos": articulos,
    }


def _extraer_materiales_json_con_ia(prompt, texto=None, imagen=None, imagenes=None, tipo="ticket", pdf_bytes=None):
    instrucciones = prompt or ""
    imgs = []
    if imagen:
        imgs.append(imagen)
    if imagenes:
        imgs.extend([x for x in imagenes if x])
    imagen = imgs[0] if imgs else None
    esquema = {
        "type": "object",
        "properties": {
            "proveedor": {"type": ["string", "null"]},
            "fecha": {"type": ["string", "null"]},
            "total_ticket": {"type": ["number", "integer", "null"]},
            "tipo_documento": {"type": ["string", "null"]},
            "iva_incluido": {"type": ["boolean", "null"]},
            "iva_porcentaje": {"type": ["number", "integer", "null"]},
            "articulos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "nombre": {"type": "string"},
                        "cantidad": {"type": ["number", "integer", "null"]},
                        "precio_unitario": {"type": ["number", "integer", "null"]},
                        "total": {"type": ["number", "integer", "null"]},
                        "unidad": {"type": ["string", "null"]},
                        "categoria": {"type": ["string", "null"]},
                        "definicion": {"type": ["string", "null"]},
                        "fuente": {"type": ["string", "null"]},
                        "url": {"type": ["string", "null"]},
                    },
                    "required": ["nombre"],
                },
            },
        },
        "required": ["articulos"],
    }

    system = (
        f"Eres un extractor de materiales desde {tipo}. Devuelve SOLO JSON válido, sin texto extra. "
        "Usa este formato: {proveedor, fecha, total_ticket, tipo_documento, iva_incluido, iva_porcentaje, "
        "articulos:[{nombre,cantidad,precio_unitario,total,unidad,categoria,definicion}]}. "
        "Copia los importes de línea tal como aparecen en el documento. "
        "Marca iva_incluido=true en tickets TPV (precio final) y false en facturas/albaranes (base imponible). "
        "Si un campo no existe, usa null. No copies textos de ejemplo. Si no hay artículos, articulos debe ser []."
    )
    user_txt = instrucciones.strip()
    if texto:
        user_txt += "\n\nTEXTO:\n" + texto.strip()
    if imgs:
        user_content = [{"type": "text", "text": user_txt or "Extrae los materiales del ticket."}]
        for img in imgs[:4]:
            user_content.append({"type": "image_url", "image_url": {"url": img, "detail": "high"}})
    else:
        user_content = user_txt or "Extrae los materiales y devuelve JSON válido."

    ticket_key = TICKET_IA_API_KEY or IA_API_KEY
    ticket_model = TICKET_IA_MODEL or IA_MODEL
    if ticket_key and _ia_provider_activo() == "gemini":
        # Comprimir en servidor: menos latencia/memoria (Render free corta ~30s).
        if tipo in {"ticket", "documento"} and imgs:
            imgs = [_comprimir_imagen_data_url(x, max_lado=1280, calidad=75) or x for x in imgs[:2]]
        parts_pdf = [_gemini_pdf_part(pdf_bytes)] if pdf_bytes else []
        parts_img = [_gemini_imagen_part(img) for img in imgs[:2]]
        contents = [
            {
                "role": "user",
                "parts": [
                    {"text": user_txt or "Extrae los materiales y devuelve JSON válido."},
                ] + [p for p in parts_pdf if p] + [p for p in parts_img if p],
            }
        ]
        contents[0]["parts"] = [p for p in contents[0]["parts"] if p]
        modelos_ticket = []
        for m in [ticket_model] + list(_TICKET_MODELOS_CANDIDATOS):
            n = _gemini_nombre_modelo(m)
            if n and n not in modelos_ticket and not _gemini_modelo_retirado(n):
                modelos_ticket.append(n)
        if not modelos_ticket:
            modelos_ticket = [_TICKET_MODELO_POR_DEFECTO]
        ultimo_error = None
        # En tickets: como mucho 2 modelos para no pasarnos del corte ~30s de Render.
        if tipo == "ticket":
            modelos_ticket = modelos_ticket[:2]
        for modelo_intento in modelos_ticket:
            try:
                raw = _peticion_gemini(
                    contents=contents,
                    system_instruction=system,
                    response_mime_type="application/json",
                    max_tokens=2500 if tipo in {"ticket", "documento"} else 1200,
                    temperature=0,
                    api_key=ticket_key,
                    model=modelo_intento,
                    timeout=20 if tipo == "ticket" else (70 if tipo == "documento" else 90),
                )
                contenido = _gemini_extraer_texto(raw)
                data = _extraer_json_de_texto(contenido)
                if not isinstance(data, dict) and tipo != "ticket":
                    data = _normalizar_json_materiales_con_ia(
                        contenido, tipo=tipo, api_key=ticket_key, model=modelo_intento
                    )
                data = _limpiar_resultado_ia(data, origen_tipo=tipo)
                if isinstance(data, dict) and (data.get("articulos") or tipo not in {"ticket", "documento"}):
                    data["_modelo"] = modelo_intento
                    return data
                ultimo_error = RuntimeError(f"Sin artículos con modelo {modelo_intento}")
            except Exception as e:
                ultimo_error = e
                mensaje = str(e).lower()
                is_quota = any(k in mensaje for k in ["429", "quota", "rate limit", "too many requests"])
                # Si un modelo se queda sin cuota, probar el siguiente (lite a veces aún responde).
                if is_quota:
                    continue
                if tipo == "ticket":
                    continue
                continue
        try:
            # Fallback OCR solo si Gemini no aportó líneas (rápido, 1 imagen).
            for img in imgs[:1]:
                texto_ocr = _texto_ocr_desde_imagen_base64(img)
                data = _json_ticket_desde_ocr(texto_ocr)
                if isinstance(data, dict) and data.get("articulos"):
                    return data
            if texto:
                data = _json_ticket_desde_ocr(texto)
                if isinstance(data, dict) and data.get("articulos"):
                    return data
            data = _extraer_json_de_texto(texto or user_txt or "")
            if isinstance(data, dict) and data.get("articulos"):
                return data
        except Exception:
            pass
        if tipo in {"ticket", "documento"}:
            detalle = str(ultimo_error or "sin detalle")[:240]
            raise RuntimeError(
                "No se pudieron leer las líneas del ticket. "
                "Prueba otra foto más nítida y de frente. "
                f"({detalle})"
            )
        raise RuntimeError(f"La IA no devolvió JSON válido. {ultimo_error}")

    # Fallback local con Ollama
    for img in imgs:
        texto_ocr = _texto_ocr_desde_imagen_base64(img)
        data = _json_ticket_desde_ocr(texto_ocr)
        if isinstance(data, dict) and data.get("articulos"):
            return data
    if texto:
        data = _json_ticket_desde_ocr(texto)
        if isinstance(data, dict):
            return data
    mensajes = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_txt or "Extrae los materiales y devuelve JSON válido."},
    ]
    if imagen:
        mensajes[-1]["images"] = [imagen]
    try:
        respuesta = ollama_chat(mensajes, format_schema=esquema)
        contenido = ((respuesta.get("message") or {}).get("content") or "").strip()
        data = _extraer_json_de_texto(contenido)
        if isinstance(data, dict):
            return data
    except Exception:
        if tipo in {"ticket", "documento"}:
            return {"proveedor": None, "fecha": None, "total_ticket": None, "articulos": [], "fallback_local": True}
        raise
    if tipo in {"ticket", "documento"}:
        return {"proveedor": None, "fecha": None, "total_ticket": None, "articulos": [], "fallback_local": True}
    raise RuntimeError("La IA no devolvió JSON válido")


# -------------------- JIMMI --------------------
@app.route("/api/secretario/contexto", methods=["GET"])
def secretario_contexto_get():
    return jsonify({"ok": True, "data": leer_contexto_detalle()})


@app.route("/api/secretario/contexto", methods=["PUT"])
def secretario_contexto_put():
    datos = request.json or {}
    escribir_contexto(datos.get("resumen") or "")
    return jsonify({"ok": True, "data": leer_contexto_detalle()})


@app.route("/api/secretario/contexto", methods=["POST"])
def secretario_contexto_post():
    datos = request.json or {}
    texto = (datos.get("texto") or datos.get("nota") or "").strip()
    if not texto:
        return jsonify({"ok": False, "error": "Escribe el contexto a añadir"}), 400
    anotar_contexto(texto, modo=datos.get("modo") or datos.get("contexto"))
    return jsonify({"ok": True, "data": leer_contexto_detalle()})


@app.route("/api/secretario/contexto", methods=["DELETE"])
def secretario_contexto_borrar_todo():
    escribir_contexto("")
    return jsonify({"ok": True, "data": leer_contexto_detalle()})


@app.route("/api/secretario/contexto/<int:idx>", methods=["DELETE"])
def secretario_contexto_borrar_linea(idx):
    if not borrar_linea_contexto(idx):
        return jsonify({"ok": False, "error": "No se encontró esa línea"}), 404
    return jsonify({"ok": True, "data": leer_contexto_detalle()})


def _miniatura_jpeg(raw, max_lado=420, calidad=52):
    if not raw or Image is None:
        return ""
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = img.size
        lado = max(w, h) or 1
        if lado > max_lado:
            escala = max_lado / float(lado)
            img = img.resize((max(1, int(w * escala)), max(1, int(h * escala))), getattr(Image, "LANCZOS", 1))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=calidad, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        if len(b64) > 140000:
            return ""
        return "data:image/jpeg;base64," + b64
    except Exception:
        return ""


def _bytes_para_imagen_jimmi(im):
    if not isinstance(im, dict):
        return None
    origen = str(im.get("origen") or "").strip()
    if origen == "book":
        try:
            bid = int(im.get("id"))
        except Exception:
            return None
        conn = get_connection()
        try:
            fila = conn.execute("SELECT ruta_foto, faena_id FROM book_fotos WHERE id=?", (bid,)).fetchone()
        finally:
            conn.close()
        if not fila:
            return None
        fila = fila_a_dict(fila)
        return _bytes_desde_ruta_foto(fila.get("ruta_foto"), fila.get("faena_id"))
    nombre = im.get("nombre") or ""
    try:
        fid = int(im.get("faena_id")) if im.get("faena_id") not in (None, "") else None
    except Exception:
        fid = None
    if not fid or not nombre:
        return None
    raw = _bytes_fotos_de_faena(fid, nombre)
    if raw:
        return raw
    conn = _conn_para_faena(fid)
    try:
        fila = conn.execute(
            "SELECT ruta_foto, data_base64 FROM fotos_faena WHERE faena_id=? AND nombre=?",
            (fid, nombre),
        ).fetchone()
    finally:
        conn.close()
    if not fila:
        return None
    fila = fila_a_dict(fila)
    b64 = (fila.get("data_base64") or "").strip()
    if b64:
        if "," in b64:
            b64 = b64.split(",", 1)[1]
        try:
            return base64.b64decode(b64)
        except Exception:
            pass
    return _bytes_desde_ruta_foto(fila.get("ruta_foto"), fid)


def _enriquecer_imagenes_jimmi(imagenes):
    out = []
    for im in (imagenes or [])[:12]:
        if not isinstance(im, dict):
            continue
        item = dict(im)
        if not item.get("data"):
            raw = _bytes_para_imagen_jimmi(item)
            data = _miniatura_jpeg(raw) if raw else ""
            if data:
                item["data"] = data
        out.append(item)
    return out


@app.route("/api/secretario/chat", methods=["POST"])
def secretario_chat():
    datos = request.json or {}
    pregunta = (datos.get("pregunta") or datos.get("mensaje") or "").strip()
    historial = datos.get("historial") if isinstance(datos.get("historial"), list) else []
    faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
    modo = datos.get("modo") or datos.get("contexto") or datos.get("contexto_tipo")
    try:
        res = chat_jimmi(pregunta, historial=historial, faena_id=faena_id, modo=modo)
        if not res.get("ok"):
            return jsonify(res), 400
        data = res.get("data") or {}
        if data.get("imagenes"):
            try:
                data["imagenes"] = _enriquecer_imagenes_jimmi(data["imagenes"])
            except Exception as e:
                print("jimmi imagenes:", e)
            res["data"] = data
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Jimmi: {str(e)}"}), 500


@app.route("/api/secretario/jobs/<job_id>", methods=["GET"])
def secretario_job_estado(job_id):
    try:
        from jimmi_cursor import obtener_job
        job = obtener_job(job_id)
        if not job:
            return jsonify({"ok": False, "error": "Trabajo no encontrado"}), 404
        return jsonify({"ok": True, "data": job})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/secretario/chat/cerrar", methods=["POST"])
def secretario_chat_cerrar():
    datos = request.json or {}
    historial = datos.get("historial") if isinstance(datos.get("historial"), list) else []
    modo = datos.get("modo") or datos.get("contexto") or "todo"
    try:
        cierre = cerrar_conversacion(historial, modo=modo)
        return jsonify({"ok": True, "data": cierre})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Jimmi: {str(e)}"}), 500


@app.route("/api/secretario/cruzar", methods=["POST"])
def secretario_cruzar():
    datos = request.json or {}
    articulos = datos.get("articulos") or []
    try:
        return jsonify({"ok": True, "data": cruzar_articulos(articulos)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/secretario/aplicar", methods=["POST"])
def secretario_aplicar():
    datos = request.json or {}
    tipo = (datos.get("tipo") or "ticket").strip().lower()
    try:
        if tipo in {"ticket", "almacen", "gastos"}:
            faena_id = _parse_faena_id_seguro(datos.get("faena_id")) if tipo != "almacen" else None
            payload = datos.get("data") or datos
            if isinstance(payload, str):
                payload = _extraer_json_de_texto(payload)
            articulos = payload.get("articulos") if isinstance(payload, dict) else []
            if not articulos and isinstance(datos.get("articulos"), list):
                articulos = datos.get("articulos")
                payload = {"articulos": articulos, "proveedor": datos.get("proveedor") or ""}
            origen = "ticket" if tipo != "almacen" else "almacen"
            resumen = _persistir_resultado_ia_en_nube(faena_id, origen, payload if isinstance(payload, dict) else {"articulos": articulos})
            guardar_extraccion_compra(origen, payload if isinstance(payload, dict) else {"articulos": articulos}, faena_id)
            destino = f"faena {faena_id}" if faena_id else "almacén"
            anotar_contexto(f"Aceptó ticket → {destino}: {resumen.get('gastos_creados', 0)} gastos, {resumen.get('materiales_creados', 0)} materiales nuevos, {resumen.get('precios_actualizados', 0)} precios")
            return jsonify({"ok": True, "data": resumen})
        if tipo == "presupuesto":
            faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
            if not faena_id:
                return jsonify({"ok": False, "error": "Falta la faena"}), 400
            desc = str(datos.get("descripcion") or "").strip()
            cantidad = _to_float_seguro(datos.get("cantidad") or 1)
            precio = _to_float_seguro(datos.get("precio_unitario") or 0)
            total = cantidad * precio
            conn = get_connection()
            _insertar_partida_presupuesto(conn, faena_id, "presupuesto", desc, cantidad, precio, total, "", 1)
            conn.commit()
            conn.close()
            anotar_contexto(f"Aceptó partida de presupuesto en faena {faena_id}: {desc} {total:.2f} €")
            return jsonify({"ok": True, "data": {"faena_id": faena_id}})
        if tipo == "anotacion":
            faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
            contenido = str(datos.get("contenido") or datos.get("descripcion") or "").strip()
            if not faena_id or not contenido:
                return jsonify({"ok": False, "error": "Falta faena o contenido"}), 400
            nuevo = insertar_anotacion_faena(faena_id, tipo=datos.get("tipo_anotacion") or "texto", contenido=contenido)
            anotar_contexto(f"Jimmi anotación en faena {faena_id}: {contenido[:120]}")
            return jsonify({"ok": True, "data": {"anotacion": nuevo}})
        if tipo == "gasto":
            faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
            if not faena_id:
                return jsonify({"ok": False, "error": "Falta la faena"}), 400
            desc = str(datos.get("descripcion") or "").strip() or "Gasto"
            cantidad = _to_float_seguro(datos.get("cantidad") or 1) or 1
            precio = _to_float_seguro(datos.get("precio_unitario") or datos.get("importe") or 0)
            total = round(cantidad * precio, 2) if precio else _to_float_seguro(datos.get("importe") or 0)
            if precio <= 0 and total:
                precio = total
                cantidad = 1
            conn = get_connection()
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO gastos_faena (faena_id, tipo, descripcion, cantidad, precio_unitario, total, ticket_foto) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (faena_id, "gasto", desc, cantidad, precio, total, ""),
            )
            gid = cur.lastrowid
            conn.commit()
            conn.close()
            anotar_contexto(f"Jimmi gasto en faena {faena_id}: {desc} {total:.2f} €")
            return jsonify({"ok": True, "data": {"id": gid, "faena_id": faena_id}})
        if tipo == "cobro":
            faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
            if not faena_id:
                return jsonify({"ok": False, "error": "Falta la faena"}), 400
            importe = _to_float_seguro(datos.get("importe") or datos.get("precio_unitario") or 0)
            nota = str(datos.get("nota") or datos.get("descripcion") or "").strip()
            conn = get_connection()
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO cobros_faena (faena_id, importe, fecha, nota, origen) VALUES (?, ?, datetime('now'), ?, ?)",
                (faena_id, importe, nota, "jimmi"),
            )
            cid = cur.lastrowid
            conn.commit()
            conn.close()
            anotar_contexto(f"Jimmi cobro en faena {faena_id}: {importe:.2f} €")
            return jsonify({"ok": True, "data": {"id": cid, "faena_id": faena_id}})
        if tipo == "material":
            payload = {"articulos": [datos.get("data") or datos], "proveedor": datos.get("proveedor") or ""}
            resumen = _persistir_resultado_ia_en_nube(None, "almacen", payload)
            return jsonify({"ok": True, "data": resumen})
        return jsonify({"ok": False, "error": "Tipo no reconocido"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/ollama/consulta", methods=["POST"])
@app.route("/api/ia/consulta", methods=["POST"])
def ollama_consulta():
    datos = request.json or {}
    pregunta = (datos.get("pregunta") or "").strip()
    faena_id = datos.get("faena_id")
    contexto = datos.get("contexto") if isinstance(datos.get("contexto"), dict) else {}
    contexto_tipo = (datos.get("contexto_tipo") or contexto.get("contexto_tipo") or contexto.get("tipo") or "general")
    alcance = (datos.get("alcance") or contexto.get("alcance") or "general")
    if not pregunta:
        return jsonify({"ok": False, "error": "Falta la pregunta"}), 400

    try:
        consulta_proveedor_material = (
            str(contexto_tipo).lower() == "materiales"
            and any(k in pregunta.lower() for k in ["material", "materiales"])
            and any(k in pregunta.lower() for k in ["tiene", "tienen", "hay", "proveedor"])
        )
        if consulta_proveedor_material:
            texto = _respuesta_ia_local(pregunta, contexto, faena_id=faena_id)
            _guardar_memoria_ia(pregunta, texto, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0)
            return jsonify({"ok": True, "data": {"respuesta": texto, "motor": "local_catalogo"}})

        if IA_API_KEY and _ia_provider_activo() == "gemini":
            try:
                texto = _respuesta_ia_cloud(pregunta, contexto, faena_id=faena_id)
                _guardar_memoria_ia(pregunta, texto, contexto_tipo=contexto_tipo, alcance=alcance, faena_id=faena_id or 0, fuente="api_key")
                return jsonify({"ok": True, "data": {"respuesta": texto, "motor": "api_key"}})
            except Exception as e_cloud:
                # Fallback seguro para no cortar la funcionalidad de consulta.
                texto = _respuesta_ia_local(pregunta, contexto, faena_id=faena_id)
                return jsonify({"ok": True, "data": {"respuesta": texto, "motor": "local_fallback", "detalle": str(e_cloud)}})

        texto = _respuesta_ia_local(pregunta, contexto, faena_id=faena_id)
        return jsonify({"ok": True, "data": {"respuesta": texto, "motor": "local"}})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error en consulta IA: {str(e)}"}), 500


@app.route("/api/ia/procesar-texto", methods=["POST"])
def ia_procesar_texto():
    datos = request.json or {}
    texto = (datos.get("texto") or "").strip()
    prompt = (datos.get("prompt") or "").strip()
    tipo_fuente = (datos.get("tipo_fuente") or "texto").strip()
    faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
    guardar = _parse_bool_seguro(datos.get("guardar"), True)
    if not texto:
        return jsonify({"ok": False, "error": "Falta el texto"}), 400
    try:
        prompt_base = prompt or _prompt_ticket_base()
        data = _extraer_materiales_json_con_ia(prompt_base, texto=texto, tipo="texto")
        articulos = data.get("articulos") or []
        data["articulos"] = [_normalizar_articulo(a) for a in articulos if isinstance(a, dict) and (a.get("nombre") or "").strip()]
        data["tipo_fuente"] = tipo_fuente
        data["guardado_en_nube"] = guardar
        if guardar:
            data["resumen_guardado"] = _persistir_resultado_ia_en_nube(faena_id, "texto", data)
        data["ficha"] = guardar_extraccion_compra("texto", data, faena_id)
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error procesando texto con IA: {str(e)}"}), 502


@app.route("/api/ia/procesar-ticket", methods=["POST"])
def ia_procesar_ticket():
    try:
        datos = request.get_json(silent=True) or {}
        imagen = datos.get("imagen") or datos.get("ticketFotoBase64") or datos.get("data")
        # Mantener data URL completa para comprimir/MIME; limpiar solo al enviar a Gemini.
        if isinstance(imagen, str) and imagen.startswith("data:") and ";base64," in imagen:
            pass
        else:
            limpio = limpiar_data_b64(imagen)
            imagen = ("data:image/jpeg;base64," + limpio) if limpio else ""
        prompt = (datos.get("prompt") or "").strip()
        faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
        guardar = _parse_bool_seguro(datos.get("guardar"), True)
        if not imagen:
            return jsonify({"ok": False, "error": "Falta la imagen del ticket"}), 400
        prompt_base = prompt or _prompt_ticket_base()
        data = _extraer_materiales_json_con_ia(prompt_base, imagen=imagen, tipo="ticket")
        articulos = data.get("articulos") or []
        data["articulos"] = [
            _normalizar_articulo(a)
            for a in articulos
            if isinstance(a, dict) and (a.get("nombre") or "").strip()
        ]
        data.pop("_modelo", None)
        data["tipo_fuente"] = "ticket"
        data["guardado_en_nube"] = guardar
        if guardar:
            try:
                data["resumen_guardado"] = _persistir_resultado_ia_en_nube(faena_id, "ticket", data)
            except Exception:
                data["resumen_guardado"] = None
        try:
            data["ficha"] = guardar_extraccion_compra("ticket", data, faena_id)
        except Exception:
            data["ficha"] = None
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error procesando ticket con IA: {str(e)}"}), 502


def _lineas_de_respuesta_ia(data):
    if not isinstance(data, dict):
        return [], {}
    arts = data.get("articulos") or data.get("materiales") or []
    if not isinstance(arts, list):
        arts = []
    meta = {
        "proveedor": data.get("proveedor"),
        "fecha": data.get("fecha"),
        "total_ticket": data.get("total_ticket"),
    }
    return arts, meta


def _extraer_lineas_desde_pdf(texto, imagenes, nombre, pdf_bytes=None):
    articulos = []
    meta = {"proveedor": None, "fecha": None, "total_ticket": None, "tipo_documento": None, "iva_incluido": None, "iva_porcentaje": None, "tipo_iva": None}

    def _acumular(data):
        arts, m = _lineas_de_respuesta_ia(data)
        if not isinstance(data, dict):
            data = {}
        if m.get("proveedor") and not meta.get("proveedor"):
            meta["proveedor"] = m.get("proveedor")
        if m.get("fecha") and not meta.get("fecha"):
            meta["fecha"] = m.get("fecha")
        if m.get("total_ticket") and not meta.get("total_ticket"):
            meta["total_ticket"] = m.get("total_ticket")
        if data.get("tipo_documento") and not meta.get("tipo_documento"):
            meta["tipo_documento"] = data.get("tipo_documento")
        if data.get("iva_porcentaje") is not None and meta.get("iva_porcentaje") is None:
            meta["iva_porcentaje"] = data.get("iva_porcentaje")
        if data.get("tipo_iva") and not meta.get("tipo_iva"):
            meta["tipo_iva"] = data.get("tipo_iva")
        if "iva_incluido" in data and meta.get("iva_incluido") is None:
            meta["iva_incluido"] = data.get("iva_incluido")
        for a in arts:
            if isinstance(a, dict) and str(a.get("nombre") or "").strip() and not _es_nombre_articulo_ejemplo(a.get("nombre")):
                articulos.append(a)

    imgs = [_comprimir_imagen_data_url(x) for x in (imagenes or []) if x]
    if texto:
        _acumular(_json_ticket_desde_ocr(texto))
    # Preferir documento+texto(+PDF) cuando hay texto: más estable que ticket+imágenes.
    if not articulos and (texto or pdf_bytes or imgs[:2]):
        intentos = 2
        for intento in range(intentos):
            try:
                data_ia = _extraer_materiales_json_con_ia(
                    _prompt_documento_base(nombre) if (texto or pdf_bytes) else _prompt_ticket_base(),
                    texto=texto or None,
                    imagenes=(None if (texto or pdf_bytes) else (imgs[:2] or None)),
                    tipo="documento" if (texto or pdf_bytes) else "ticket",
                    pdf_bytes=pdf_bytes,
                )
                _acumular(data_ia)
                if articulos:
                    break
            except Exception as e:
                print("pdf ia lote:", e)
    # Si no hay líneas, cada página como foto de ticket.
    if not articulos:
        for img in imgs:
            try:
                _acumular(_extraer_materiales_json_con_ia(
                    _prompt_ticket_base(),
                    imagen=img,
                    tipo="ticket",
                ))
            except Exception as e:
                print("pdf ia pagina:", e)
    if not articulos:
        textos_ocr = []
        if texto:
            textos_ocr.append(texto)
        for img in imgs:
            ocr = _texto_ocr_desde_imagen_base64(img)
            if ocr:
                textos_ocr.append(ocr)
        if textos_ocr:
            _acumular(_json_ticket_desde_ocr("\n".join(textos_ocr)))
            # Reintento heurístico mejorado para facturas tipo tabla multipágina/lineas rotas
            if not articulos:
                _acumular(_json_factura_lineas_sueltas("\n".join(textos_ocr)))
    iva_pct = meta.get("iva_porcentaje")
    if iva_pct is None:
        iva_pct = 21
    tipo_iva = meta.get("tipo_iva") or _tipo_iva_desde_porcentaje(iva_pct)
    return {
        "proveedor": meta.get("proveedor"),
        "fecha": meta.get("fecha"),
        "total_ticket": meta.get("total_ticket"),
        "tipo_documento": meta.get("tipo_documento") or "factura",
        "iva_incluido": False if meta.get("iva_incluido") is None else meta.get("iva_incluido"),
        "iva_porcentaje": iva_pct,
        "tipo_iva": tipo_iva,
        "iva_etiqueta": _etiqueta_tipo_iva(iva_pct, tipo_iva),
        "articulos": articulos,
    }


def _procesar_bytes_documento(bruto, nombre, mime_type="", texto=""):
    """Lee un PDF o imagen en este ordenador (OCR) y devuelve el JSON de líneas."""
    nombre = (nombre or "documento").strip() or "documento"
    mime_type = (mime_type or "").strip()
    texto = (texto or "").strip()
    bruto = bruto or b""
    imagenes = []
    es_pdf = bruto[:5] == b"%PDF-" or _es_pdf_nombre(nombre) or "pdf" in (mime_type or "").lower()
    if es_pdf and bruto:
        if not texto:
            texto = _texto_de_pdf_bytes(bruto)
        if not (texto or "").strip():
            texto = _ocr_pdf_bytes(bruto)
        imagenes = _imagenes_de_pdf_bytes(bruto, max_paginas=4)
    elif bruto and not es_pdf:
        mime = mime_type or "image/jpeg"
        if "png" in mime:
            imagenes = ["data:image/png;base64," + base64.b64encode(bruto).decode("ascii")]
        else:
            imagenes = ["data:image/jpeg;base64," + base64.b64encode(bruto).decode("ascii")]
    if not texto and not imagenes:
        raise ValueError("No se pudo abrir el PDF. Prueba de nuevo o usa una foto.")
    data = _extraer_lineas_desde_pdf(texto, imagenes, nombre, pdf_bytes=bruto if es_pdf else None)
    if not isinstance(data, dict):
        data = {"proveedor": None, "fecha": None, "total_ticket": None, "articulos": []}
    articulos = data.get("articulos") or []
    data["articulos"] = [
        _normalizar_articulo(a)
        for a in articulos
        if isinstance(a, dict) and (a.get("nombre") or "").strip() and not _es_nombre_articulo_ejemplo(a.get("nombre"))
    ]
    data["tipo_fuente"] = "documento"
    data["nombre_documento"] = nombre
    if not data.get("tipo_documento"):
        data["tipo_documento"] = "factura"
    # Siempre devolver precios con IVA incluido (facturas suelen venir en base).
    data = _limpiar_resultado_ia(data, origen_tipo="documento")
    if not data.get("articulos"):
        data["aviso"] = "Jimmi no vio líneas claras. Completa la tabla y guarda."
    return data


@app.route("/api/ia/procesar-documento", methods=["POST"])
def ia_procesar_documento():
    datos = request.get_json(silent=True) or {}
    nombre = (datos.get("nombre") or request.form.get("nombre") or "documento").strip() or "documento"
    mime_type = (datos.get("mime_type") or datos.get("mime") or request.form.get("mime_type") or "").strip()
    faena_id = _parse_faena_id_seguro(datos.get("faena_id") or request.form.get("faena_id"))
    guardar_raw = datos.get("guardar") if isinstance(datos, dict) and "guardar" in datos else request.form.get("guardar")
    guardar = _parse_bool_seguro(guardar_raw, True)
    texto = (datos.get("texto") or "").strip()
    ruta = (datos.get("ruta") or "").strip()
    archivo_base64 = (datos.get("archivo_base64") or datos.get("archivo") or datos.get("data") or "").strip()
    bruto = b""
    f = request.files.get("archivo") or request.files.get("file") or request.files.get("pdf")
    if f:
        bruto = f.read() or b""
        if f.filename:
            nombre = f.filename
        mime_type = mime_type or (f.mimetype or "")
    elif archivo_base64:
        try:
            bruto = base64.b64decode(limpiar_data_b64(archivo_base64))
        except Exception:
            bruto = b""
    if not texto and ruta:
        texto = _leer_texto_documento_para_ia(ruta)
    if not texto and not bruto and archivo_base64:
        texto = _leer_texto_documento_base64_para_ia(archivo_base64, nombre=nombre, mime_type=mime_type)
        img = _primera_pagina_pdf_base64(archivo_base64, nombre=nombre, mime_type=mime_type)
        if img and not bruto:
            try:
                bruto = base64.b64decode(limpiar_data_b64(img))
                mime_type = "image/png"
            except Exception:
                pass
    try:
        data = _procesar_bytes_documento(bruto, nombre, mime_type, texto)
        data["guardado_en_nube"] = guardar
        if guardar:
            try:
                data["resumen_guardado"] = _persistir_resultado_ia_en_nube(faena_id, "pdf", data)
            except Exception as e:
                print("pdf persistir:", e)
            try:
                data["ficha"] = guardar_extraccion_compra("pdf", data, faena_id, nombre)
            except Exception as e:
                print("pdf ficha:", e)
        return jsonify({"ok": True, "data": data})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error procesando documento con IA: {str(e)}"}), 502


def _nombre_ocr_seguro(nombre):
    base = os.path.basename(nombre or "documento.pdf")
    base = re.sub(r"[^\w.\-áéíóúÁÉÍÓÚñÑ]+", "_", base)
    return (base or "documento.pdf")[:160]


def _dict_trabajo_ocr(fila):
    d = fila_a_dict(fila) or {}
    resultado = d.get("resultado_json") or ""
    parsed = None
    if resultado:
        try:
            parsed = json.loads(resultado) if isinstance(resultado, str) else resultado
        except Exception:
            parsed = None
    return {
        "id": d.get("id"),
        "estado": d.get("estado") or "",
        "nombre": d.get("nombre") or "",
        "mime": d.get("mime") or "",
        "faena_id": d.get("faena_id") or 0,
        "error": d.get("error") or "",
        "resultado": parsed,
        "creado_en": d.get("creado_en"),
        "actualizado_en": d.get("actualizado_en"),
    }


def _guardar_archivo_trabajo_ocr(trabajo_id, nombre, data, mime):
    nombre = _nombre_ocr_seguro(nombre)
    if r2_activo():
        key = clave_objeto("ocr", "trabajos", str(trabajo_id), nombre)
        res = subir_bytes(key, data, mime or "application/pdf")
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "No se pudo subir el PDF a Cloudflare")
        return key
    carpeta = os.path.join(CARPETA_RAIZ, "ocr_trabajos", str(trabajo_id))
    os.makedirs(carpeta, exist_ok=True)
    ruta = os.path.join(carpeta, nombre)
    with open(ruta, "wb") as fh:
        fh.write(data)
    return ruta


def _leer_archivo_trabajo_ocr(object_key):
    if not object_key:
        return None
    if os.path.isfile(object_key):
        with open(object_key, "rb") as fh:
            return fh.read()
    data = descargar_bytes(object_key)
    if data:
        return data
    return None


def _liberar_trabajos_ocr_atascados(conn):
    if getattr(conn, "_backend", "") == "mysql":
        conn.execute(
            "UPDATE trabajos_ocr SET estado='pendiente', error='', actualizado_en=CURRENT_TIMESTAMP "
            "WHERE estado='procesando' AND actualizado_en < DATE_SUB(NOW(), INTERVAL 2 MINUTE)"
        )
    else:
        conn.execute(
            "UPDATE trabajos_ocr SET estado='pendiente', error='', actualizado_en=datetime('now') "
            "WHERE estado='procesando' AND actualizado_en < datetime('now', '-2 minutes')"
        )


@app.route("/api/ocr/trabajos", methods=["POST"])
def ocr_crear_trabajo():
    datos = request.get_json(silent=True) or {}
    nombre = (datos.get("nombre") or request.form.get("nombre") or "documento.pdf").strip() or "documento.pdf"
    mime_type = (datos.get("mime_type") or datos.get("mime") or request.form.get("mime_type") or "").strip()
    faena_id = _parse_faena_id_seguro(datos.get("faena_id") or request.form.get("faena_id")) or 0
    archivo_base64 = (datos.get("archivo_base64") or datos.get("archivo") or datos.get("data") or "").strip()
    bruto = b""
    f = request.files.get("archivo") or request.files.get("file") or request.files.get("pdf")
    if f:
        bruto = f.read() or b""
        if f.filename:
            nombre = f.filename
        mime_type = mime_type or (f.mimetype or "")
    elif archivo_base64:
        try:
            bruto = base64.b64decode(limpiar_data_b64(archivo_base64))
        except Exception:
            bruto = b""
    if not bruto:
        return jsonify({"ok": False, "error": "Falta el archivo PDF"}), 400
    mime_type = mime_type or _mime_archivo(nombre) or "application/pdf"
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO trabajos_ocr (estado, nombre, object_key, mime, faena_id, resultado_json, error) "
            "VALUES ('pendiente', ?, '', ?, ?, '', '')",
            (nombre, mime_type, faena_id),
        )
        trabajo_id = cur.lastrowid
        try:
            object_key = _guardar_archivo_trabajo_ocr(trabajo_id, nombre, bruto, mime_type)
        except Exception as exc:
            conn.execute(
                "UPDATE trabajos_ocr SET estado='error', error=?, actualizado_en=datetime('now') WHERE id=?",
                (str(exc)[:900], trabajo_id),
            )
            conn.commit()
            return jsonify({"ok": False, "error": str(exc)}), 502
        conn.execute(
            "UPDATE trabajos_ocr SET object_key=?, actualizado_en=datetime('now') WHERE id=?",
            (object_key, trabajo_id),
        )
        conn.commit()
        fila = conn.execute("SELECT * FROM trabajos_ocr WHERE id=?", (trabajo_id,)).fetchone()
        return jsonify({"ok": True, "trabajo": _dict_trabajo_ocr(fila), "id": trabajo_id})
    finally:
        conn.close()


@app.route("/api/ocr/trabajos/<int:trabajo_id>", methods=["GET"])
def ocr_ver_trabajo(trabajo_id):
    conn = get_connection()
    try:
        fila = conn.execute("SELECT * FROM trabajos_ocr WHERE id=?", (trabajo_id,)).fetchone()
        if not fila:
            return jsonify({"ok": False, "error": "Trabajo no encontrado"}), 404
        return jsonify({"ok": True, "trabajo": _dict_trabajo_ocr(fila)})
    finally:
        conn.close()


@app.route("/api/ocr/trabajos/<int:trabajo_id>/archivo", methods=["GET"])
def ocr_descargar_trabajo(trabajo_id):
    conn = get_connection()
    try:
        fila = fila_a_dict(conn.execute("SELECT * FROM trabajos_ocr WHERE id=?", (trabajo_id,)).fetchone())
    finally:
        conn.close()
    if not fila:
        return jsonify({"ok": False, "error": "Trabajo no encontrado"}), 404
    data = _leer_archivo_trabajo_ocr(fila.get("object_key") or "")
    if not data:
        return jsonify({"ok": False, "error": "No se encontró el archivo"}), 404
    nombre = _nombre_ocr_seguro(fila.get("nombre") or "documento.pdf")
    mime = fila.get("mime") or "application/pdf"
    return send_file(io.BytesIO(data), mimetype=mime, as_attachment=True, download_name=nombre)


@app.route("/api/ocr/trabajos/reclamar", methods=["POST"])
def ocr_reclamar_trabajo():
    conn = get_connection()
    try:
        _liberar_trabajos_ocr_atascados(conn)
        fila = conn.execute(
            "SELECT * FROM trabajos_ocr WHERE estado='pendiente' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if not fila:
            conn.commit()
            return jsonify({"ok": True, "trabajo": None})
        trabajo = _dict_trabajo_ocr(fila)
        cur = conn.execute(
            "UPDATE trabajos_ocr SET estado='procesando', actualizado_en=datetime('now') "
            "WHERE id=? AND estado='pendiente'",
            (trabajo["id"],),
        )
        if cur.rowcount == 0:
            conn.commit()
            return jsonify({"ok": True, "trabajo": None})
        conn.commit()
        trabajo["estado"] = "procesando"
        return jsonify({"ok": True, "trabajo": trabajo})
    finally:
        conn.close()


@app.route("/api/ocr/trabajos/<int:trabajo_id>/resultado", methods=["POST"])
def ocr_guardar_resultado(trabajo_id):
    datos = request.get_json(silent=True) or {}
    error = (datos.get("error") or "").strip()
    payload = datos.get("data") if isinstance(datos.get("data"), dict) else None
    conn = get_connection()
    try:
        fila = conn.execute("SELECT id FROM trabajos_ocr WHERE id=?", (trabajo_id,)).fetchone()
        if not fila:
            return jsonify({"ok": False, "error": "Trabajo no encontrado"}), 404
        if error or not payload:
            conn.execute(
                "UPDATE trabajos_ocr SET estado='error', error=?, resultado_json='', actualizado_en=datetime('now') WHERE id=?",
                ((error or "El PC no pudo leer el PDF")[:900], trabajo_id),
            )
        else:
            conn.execute(
                "UPDATE trabajos_ocr SET estado='hecho', error='', resultado_json=?, actualizado_en=datetime('now') WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), trabajo_id),
            )
        conn.commit()
        actual = conn.execute("SELECT * FROM trabajos_ocr WHERE id=?", (trabajo_id,)).fetchone()
        return jsonify({"ok": True, "trabajo": _dict_trabajo_ocr(actual)})
    finally:
        conn.close()


@app.route("/api/ocr/pc-vivo", methods=["GET", "POST"])
def ocr_pc_vivo():
    conn = get_connection()
    try:
        if request.method == "POST":
            if getattr(conn, "_backend", "") == "mysql":
                conn.execute("DELETE FROM ocr_pc_vivo WHERE id=1")
                conn.execute("INSERT INTO ocr_pc_vivo (id, visto_en) VALUES (1, NOW())")
            else:
                conn.execute("INSERT OR REPLACE INTO ocr_pc_vivo (id, visto_en) VALUES (1, datetime('now'))")
            conn.commit()
            return jsonify({"ok": True, "vivo": True, "segundos": 0})
        fila = conn.execute("SELECT visto_en FROM ocr_pc_vivo WHERE id=1").fetchone()
        visto = (fila_a_dict(fila) or {}).get("visto_en") or ""
        segundos = None
        if getattr(conn, "_backend", "") == "mysql":
            diff = conn.execute("SELECT TIMESTAMPDIFF(SECOND, visto_en, NOW()) AS s FROM ocr_pc_vivo WHERE id=1").fetchone()
            d = fila_a_dict(diff) or {}
            if d.get("s") is not None:
                segundos = int(d.get("s") or 0)
        elif visto:
            try:
                if isinstance(visto, datetime):
                    ts = visto
                else:
                    ts = datetime.strptime(str(visto)[:19], "%Y-%m-%d %H:%M:%S")
                segundos = max(0, int((datetime.now() - ts).total_seconds()))
            except Exception:
                segundos = None
        vivo = segundos is not None and segundos < 30
        return jsonify({"ok": True, "vivo": vivo, "segundos": segundos, "visto_en": str(visto or "")})
    except Exception as exc:
        return jsonify({"ok": False, "vivo": False, "error": str(exc)}), 500
    finally:
        conn.close()


@app.route("/api/ocr/tick-nube", methods=["POST", "GET"])
def ocr_tick_nube():
    if en_servidor_nube():
        return jsonify({"ok": False, "error": "Esto solo corre en el PC"}), 400
    hechos = 0
    errores = []
    for base in _urls_cola_ocr_pc():
        try:
            if _procesar_un_trabajo_ocr_remoto(base):
                hechos += 1
        except Exception as exc:
            errores.append(str(exc)[:200])
            _ocr_pc_log(f"tick {base}: {exc}")
    return jsonify({"ok": True, "hechos": hechos, "errores": errores, "colas": _urls_cola_ocr_pc()})


def _ocr_pc_log(mensaje):
    linea = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {mensaje}"
    try:
        os.makedirs(CARPETA_RAIZ, exist_ok=True)
        with open(os.path.join(CARPETA_RAIZ, "ocr_pc.log"), "a", encoding="utf-8") as fh:
            fh.write(linea + "\n")
    except Exception:
        pass
    try:
        print(linea)
    except Exception:
        pass


def _urls_cola_ocr_pc():
    if en_servidor_nube():
        return []
    forzadas = (os.environ.get("FAENAS_OCR_COLA_URL", "") or "").strip()
    candidatos = [forzadas] if forzadas else [
        os.environ.get("FAENAS_API_BASE", ""),
        PUBLIC_BASE_URL or "",
        "https://faenas-app.onrender.com",
    ]
    vistos = []
    for cand in candidatos:
        url = (cand or "").strip().rstrip("/")
        if url.endswith("/api"):
            url = url[:-4]
        if not (url.startswith("http://") or url.startswith("https://")):
            continue
        host = url.split("://", 1)[-1].split("/", 1)[0].lower()
        if ("127.0.0.1" in host or host.startswith("localhost") or host.startswith("[::1]")) and not forzadas:
            continue
        if url not in vistos:
            vistos.append(url)
    return vistos


def _url_cola_ocr_pc():
    urls = _urls_cola_ocr_pc()
    return urls[0] if urls else ""


def _http_open(req, timeout=30):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except ssl.SSLError:
        ctx = ssl._create_unverified_context()
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)


def _http_json(url, method="GET", payload=None, timeout=30):
    data = None
    headers = {"Accept": "application/json", "User-Agent": "FaenasPC-OCR"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _http_open(req, timeout=timeout) as resp:
        bruto = resp.read() or b"{}"
        return json.loads(bruto.decode("utf-8"))


def _avisar_pc_vivo(base):
    try:
        _http_json(f"{base}/api/ocr/pc-vivo", method="POST", payload={}, timeout=15)
    except Exception as exc:
        _ocr_pc_log(f"ping {base}: {exc}")


def _procesar_un_trabajo_ocr_remoto(base):
    _avisar_pc_vivo(base)
    info = _http_json(f"{base}/api/ocr/trabajos/reclamar", method="POST", payload={"pc": True}, timeout=25)
    trabajo = (info or {}).get("trabajo")
    if not trabajo:
        return False
    tid = trabajo.get("id")
    nombre = trabajo.get("nombre") or "documento.pdf"
    mime = trabajo.get("mime") or "application/pdf"
    _ocr_pc_log(f"leyendo trabajo {tid} ({nombre}) de {base}")
    req = urllib.request.Request(
        f"{base}/api/ocr/trabajos/{tid}/archivo",
        headers={"User-Agent": "FaenasPC-OCR"},
        method="GET",
    )
    with _http_open(req, timeout=90) as resp:
        bruto = resp.read() or b""
        mime = resp.headers.get("Content-Type") or mime
    try:
        data = _procesar_bytes_documento(bruto, nombre, mime)
        _http_json(
            f"{base}/api/ocr/trabajos/{tid}/resultado",
            method="POST",
            payload={"ok": True, "data": data},
            timeout=30,
        )
        _ocr_pc_log(f"trabajo {tid} listo: {len(data.get('articulos') or [])} lineas")
    except Exception as exc:
        try:
            _http_json(
                f"{base}/api/ocr/trabajos/{tid}/resultado",
                method="POST",
                payload={"ok": False, "error": str(exc)[:900]},
                timeout=20,
            )
        except Exception:
            pass
        _ocr_pc_log(f"trabajo {tid} error: {exc}")
    return True


def _bucle_trabajador_ocr_pc():
    time.sleep(2)
    _ocr_pc_log("trabajador OCR arrancado: " + ", ".join(_urls_cola_ocr_pc() or ["(sin url)"]))
    while True:
        urls = _urls_cola_ocr_pc()
        if not urls:
            time.sleep(8)
            continue
        for base in urls:
            try:
                _procesar_un_trabajo_ocr_remoto(base)
            except Exception as exc:
                _ocr_pc_log(str(exc))
        time.sleep(3)


def _arrancar_trabajador_ocr_pc():
    if en_servidor_nube():
        return
    t = threading.Thread(target=_bucle_trabajador_ocr_pc, name="ocr-pc", daemon=True)
    t.start()


@app.route("/api/ia/guardar-json", methods=["POST"])
def ia_guardar_json():
    try:
        datos = request.json or {}
        origen = (datos.get("origen") or "ticket").strip().lower()
        faena_id = _parse_faena_id_seguro(datos.get("faena_id"))
        payload = datos.get("data")
        if isinstance(payload, str):
            payload = _extraer_json_de_texto(payload)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "Falta JSON válido en data"}), 400
        articulos = payload.get("articulos") or []
        payload["articulos"] = [_normalizar_articulo(a) for a in articulos if isinstance(a, dict) and (a.get("nombre") or "").strip()]
        if not payload["articulos"]:
            return jsonify({"ok": False, "error": "No hay artículos para guardar"}), 400
        resumen = _persistir_resultado_ia_en_nube(faena_id, origen, payload)
        guardar_extraccion_compra(origen or "ticket", payload, faena_id)
        return jsonify({"ok": True, "data": {"resumen_guardado": resumen}})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error guardando en nube: {str(e)}"}), 502

# -------------------- SINCRONIZACIÓN WiFi --------------------
@app.route("/api/sync/estado", methods=["GET"])
def sync_estado():
    return jsonify({
        "ok": True,
        "data": {
            "estado": "disponible",
            "r2": r2_listo(),
            "r2_error": r2_error(),
        },
    })

@app.route("/api/sync/datos", methods=["GET"])
def sync_datos():
    conn = get_connection()
    faenas = conn.execute("""
        SELECT f.*, c.nombre AS cliente_nombre, c.telefono AS cliente_telefono, c.direccion AS cliente_direccion
        FROM faenas f
        LEFT JOIN clientes c ON f.cliente_id = c.id
        WHERE f.archivada = 0
        ORDER BY f.id DESC
    """).fetchall()
    resultado = []
    ids = [f["id"] for f in faenas]
    anots_por = {}
    presup_por = {}
    gastos_por = {}
    cobros_por = {}
    fotos_por = {}
    if ids:
        placeholders = ",".join(["?"] * len(ids))
        for fila in filas_a_lista(conn.execute(
            f"SELECT * FROM anotaciones WHERE faena_id IN ({placeholders}) ORDER BY fecha DESC, id DESC",
            ids,
        ).fetchall()):
            anots_por.setdefault(fila.get("faena_id"), []).append(fila)
        for fila in filas_a_lista(conn.execute(
            f"SELECT * FROM presupuestos_faena WHERE faena_id IN ({placeholders}) ORDER BY fecha DESC, id ASC",
            ids,
        ).fetchall()):
            presup_por.setdefault(fila.get("faena_id"), []).append(fila)
        try:
            for fila in filas_a_lista(conn.execute(
                f"SELECT * FROM gastos_faena WHERE faena_id IN ({placeholders}) AND LOWER(COALESCE(tipo,''))<>'presupuesto' ORDER BY fecha DESC, id DESC",
                ids,
            ).fetchall()):
                gastos_por.setdefault(fila.get("faena_id"), []).append(fila)
        except Exception:
            pass
        try:
            for fila in filas_a_lista(conn.execute(
                f"SELECT * FROM cobros_faena WHERE faena_id IN ({placeholders}) ORDER BY fecha DESC, id DESC",
                ids,
            ).fetchall()):
                cobros_por.setdefault(fila.get("faena_id"), []).append(fila)
        except Exception:
            pass
        for fila in filas_a_lista(conn.execute(
            f"SELECT id, faena_id, nombre, ruta_foto FROM fotos_faena WHERE faena_id IN ({placeholders}) ORDER BY id ASC",
            ids,
        ).fetchall()):
            # Metadatos ligeros: sin base64 en la sync (las fotos se cargan al abrir la faena).
            fotos_por.setdefault(fila.get("faena_id"), []).append({
                "id": fila.get("id"),
                "nombre": fila.get("nombre"),
                "ruta": (fila.get("ruta_foto") or "").strip(),
                "data": _url_desde_ruta(fila.get("ruta_foto") or ""),
            })
    for f in faenas:
        faena = fila_a_dict(f)
        fid = f["id"]
        presupuesto_lista = presup_por.get(fid, [])
        bloques, total_inc = agrupar_bloques_presupuesto(presupuesto_lista)
        faena["bloques"] = bloques
        faena["total_incluido"] = total_inc
        if presupuesto_lista:
            faena["importe"] = total_inc
        faena["anotaciones"] = anots_por.get(fid, [])
        faena["presupuesto"] = presupuesto_lista
        faena["gastos"] = gastos_por.get(fid, [])
        cobros_raw = cobros_por.get(fid, [])
        vistos_c = set()
        cobros = []
        for c in cobros_raw:
            clave = (
                _fecha_cobro_norm(c.get("fecha")),
                round(_to_float_seguro(c.get("importe")), 2),
                str(c.get("nota") or "").strip(),
            )
            if clave in vistos_c:
                continue
            vistos_c.add(clave)
            cobros.append(c)
        faena["cobros"] = cobros
        faena["total_cobrado"] = round(sum(_to_float_seguro(c.get("importe")) for c in cobros), 2)
        faena["fotos"] = fotos_por.get(fid, [])
        resultado.append(faena)
    terminadas = []
    try:
        filas_t = conn.execute("""
            SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.fase, f.archivada,
                   c.nombre AS cliente_nombre
            FROM faenas f
            LEFT JOIN clientes c ON f.cliente_id = c.id
            WHERE f.archivada = 1
            ORDER BY f.id DESC
        """).fetchall()
        for fila in filas_a_lista(filas_t):
            terminadas.append({
                "id": fila.get("id"),
                "numero": fila.get("numero") or "",
                "cliente_nombre": fila.get("cliente_nombre") or "",
                "tipo_trabajo": fila.get("tipo_trabajo") or "",
                "importe": fila.get("importe") or 0,
                "fase": fila.get("fase") or "terminada",
                "archivada": 1,
            })
    except Exception:
        terminadas = []
    conn.close()
    # #region agent log
    try:
        _dbg_escribir({
            "sessionId": "c268e0",
            "runId": "pre",
            "hypothesisId": "A",
            "location": "server2.py:sync_datos",
            "message": "payload-gastos",
            "data": {
                "faenas": [
                    {
                        "id": f.get("id"),
                        "ng": len(f.get("gastos") or []),
                        "np": len(f.get("presupuesto") or []),
                        "gt": [(g.get("id"), g.get("tipo")) for g in (f.get("gastos") or [])[:4]],
                        "pt": [(p.get("id"), p.get("tipo")) for p in (f.get("presupuesto") or [])[:4]],
                    }
                    for f in resultado
                    if (f.get("gastos") or f.get("presupuesto"))
                ][:8]
            },
            "timestamp": int(time.time() * 1000),
        })
    except Exception:
        pass
    # #endregion
    return jsonify({"ok": True, "data": resultado, "terminadas": terminadas})

@app.route("/api/sync/anotaciones", methods=["POST"])
def sync_anotaciones():
    datos = request.json or {}
    anotaciones = datos.get("anotaciones", [])
    insertadas = 0
    for a in anotaciones:
        nuevo = insertar_anotacion_faena(
            a.get("faena_id"),
            tipo=a.get("tipo", "texto"),
            contenido=a.get("contenido", ""),
            fecha=a.get("fecha"),
            numero=a.get("numero"),
        )
        if nuevo:
            insertadas += 1
    return jsonify({"ok": True, "data": {"insertadas": insertadas}})

@app.route("/api/sync/anotaciones-editar", methods=["POST"])
def sync_anotaciones_editar():
    datos = request.json
    ediciones = datos.get("ediciones", [])
    conn = get_connection()
    actualizadas = 0
    for e in ediciones:
        try:
            conn.execute(
                "UPDATE anotaciones SET tipo=?, contenido=? WHERE id=?",
                (e.get("tipo", "texto"), e.get("contenido", ""), e["id"])
            )
            actualizadas += 1
        except Exception:
            pass
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"actualizadas": actualizadas}})

@app.route("/api/sync/anotaciones-eliminar", methods=["POST"])
def sync_anotaciones_eliminar():
    datos = request.json
    ids = datos.get("ids", [])
    conn = get_connection()
    eliminadas = 0
    for id_ in ids:
        try:
            conn.execute("DELETE FROM anotaciones WHERE id=?", (id_,))
            eliminadas += 1
        except Exception:
            pass
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"eliminadas": eliminadas}})

@app.route("/api/sync/cobros", methods=["POST"])
def sync_cobros():
    datos = request.json or {}
    operaciones = datos.get("operaciones") or datos.get("cobros") or []
    if not isinstance(operaciones, list):
        return jsonify({"ok": False, "error": "Faltan operaciones"}), 400
    conn = get_connection()
    creados = 0
    eliminados = 0
    omitidos = 0
    creados_detalle = []
    try:
        for op in operaciones:
            if not isinstance(op, dict):
                continue
            tipo_op = (op.get("op") or "create").strip().lower()
            faena_id = _parse_faena_id_seguro(op.get("faena_id"))
            if tipo_op == "delete":
                cid = op.get("id")
                if not faena_id or cid is None or str(cid).startswith("temp_"):
                    continue
                try:
                    cur = conn.execute(
                        "DELETE FROM cobros_faena WHERE id=? AND faena_id=?",
                        (int(cid), faena_id),
                    )
                    eliminados += cur.rowcount or 0
                except Exception:
                    pass
                continue
            if not faena_id:
                continue
            importe = _to_float_seguro(op.get("importe"))
            if importe <= 0:
                continue
            fecha = _fecha_cobro_norm(op.get("fecha"))
            nota = str(op.get("nota") or "").strip()
            origen = str(op.get("origen") or "movil").strip() or "movil"
            if not fecha:
                from datetime import datetime, timezone
                fecha = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            try:
                ex = _existe_cobro_faena(conn, faena_id, importe, fecha, nota)
                if ex:
                    omitidos += 1
                    creados_detalle.append({
                        "temp_id": op.get("id") or op.get("temp_id"),
                        "id": ex.get("id"),
                        "faena_id": faena_id,
                    })
                    continue
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO cobros_faena (faena_id, importe, fecha, nota, origen) VALUES (?, ?, ?, ?, ?)",
                    (faena_id, round(importe, 2), fecha, nota, origen),
                )
                nuevo_id = cur.lastrowid
                creados_detalle.append({
                    "temp_id": op.get("id") or op.get("temp_id"),
                    "id": nuevo_id,
                    "faena_id": faena_id,
                })
                creados += 1
            except Exception:
                pass
        conn.commit()
        return jsonify({
            "ok": True,
            "data": {
                "creados": creados,
                "eliminados": eliminados,
                "omitidos": omitidos,
                "creados_detalle": creados_detalle,
            },
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/api/sync/gastos", methods=["POST"])
@app.route("/sync/gastos", methods=["POST"])
def sync_gastos():
    datos = request.json
    operaciones = datos.get("operaciones", [])
    conn = get_connection()
    creados = 0
    actualizados = 0
    eliminados = 0
    creados_detalle = []
    for op in operaciones:
        try:
            tipo_op = op.get("op")
            if tipo_op == "create":
                cantidad = op.get("cantidad", 1)
                precio_unitario = op.get("precio_unitario", 0)
                total = cantidad * precio_unitario
                cursor = conn.execute(
                    "INSERT INTO gastos_faena (faena_id, tipo, descripcion, cantidad, precio_unitario, total, ticket_foto) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (op.get("faena_id"), op.get("tipo", "gasto"), op.get("descripcion", ""), cantidad, precio_unitario, total, op.get("ticket_foto", ""))
                )
                gasto_id = cursor.lastrowid
                creados_detalle.append({"temp_id": op.get("id"), "id": gasto_id, "faena_id": op.get("faena_id")})
                creados += 1
            elif tipo_op == "update":
                gasto_id = op.get("id")
                if str(gasto_id).startswith("temp_"):
                    cantidad = op.get("cantidad", 1)
                    precio_unitario = op.get("precio_unitario", 0)
                    total = cantidad * precio_unitario
                    cursor = conn.execute(
                        "INSERT INTO gastos_faena (faena_id, tipo, descripcion, cantidad, precio_unitario, total, ticket_foto) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (op.get("faena_id"), op.get("tipo", "gasto"), op.get("descripcion", ""), cantidad, precio_unitario, total, op.get("ticket_foto", ""))
                    )
                    nuevo_id = cursor.lastrowid
                    creados_detalle.append({"temp_id": gasto_id, "id": nuevo_id, "faena_id": op.get("faena_id")})
                    creados += 1
                else:
                    cantidad = op.get("cantidad", 1)
                    precio_unitario = op.get("precio_unitario", 0)
                    total = cantidad * precio_unitario
                    cursor = conn.execute(
                        "UPDATE gastos_faena SET tipo=?, descripcion=?, cantidad=?, precio_unitario=?, total=? WHERE id=?",
                        (op.get("tipo", "gasto"), op.get("descripcion", ""), cantidad, precio_unitario, total, gasto_id)
                    )
                    actualizados += cursor.rowcount
            elif tipo_op == "delete":
                gasto_id = op.get("id")
                if gasto_id and not str(gasto_id).startswith("temp_"):
                    cursor = conn.execute("DELETE FROM gastos_faena WHERE id=?", (gasto_id,))
                    eliminados += cursor.rowcount
        except Exception:
            pass
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"creados": creados, "actualizados": actualizados, "eliminados": eliminados, "creados_detalle": creados_detalle}})

@app.route("/api/sync/fotos", methods=["POST"])
def sync_fotos():
    import base64
    datos = request.json
    faena_id = datos.get("faena_id")
    nombre_original = datos.get("nombre") or f"foto_{int(time.time())}.jpg"
    data_b64 = datos.get("data", "")
    if not faena_id or not data_b64:
        return jsonify({"ok": False, "error": "Faltan datos"}), 400
    motivo = _omitir_sync_faena(faena_id)
    if motivo:
        return jsonify({"ok": True, "omitida": True, "motivo": motivo})
    conn = get_connection()
    faena = conn.execute("SELECT numero, carpeta FROM faenas WHERE id=?", (faena_id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": True, "omitida": True, "motivo": "no_encontrada"})
    if not faena["carpeta"] and not r2_activo():
        conn.close()
        return jsonify({"ok": False, "error": "Faena o carpeta no encontrada"}), 404

    total_previas = conn.execute(
        "SELECT COUNT(*) AS n FROM fotos_faena WHERE faena_id=?", (faena_id,)
    ).fetchone()["n"]
    ext = os.path.splitext(nombre_original)[1].lower() or ".jpg"
    numero_faena = (faena["numero"] or str(faena_id)).strip()
    nombre = f"{numero_faena}_{int(total_previas) + 1:03d}{ext}"

    if "," in data_b64:
        data_b64 = data_b64.split(",")[1]
    img_bytes = base64.b64decode(data_b64)
    try:
        ruta, object_key, _url, _backend = _guardar_binario(fila_a_dict(faena), "fotos", nombre, img_bytes, _mime_archivo(nombre))
    except Exception as exc:
        conn.close()
        return jsonify({"ok": False, "error": str(exc)}), 500

    conn.execute(
        "INSERT INTO fotos_faena (faena_id, nombre, ruta_foto, data_base64, fecha) VALUES (?, ?, ?, ?, datetime('now'))",
        (faena_id, nombre, object_key or ruta, ""),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"ruta": object_key or ruta, "nombre": nombre}})

@app.route("/api/sync/book", methods=["GET"])
@app.route("/api/book", methods=["GET"])
def sync_book():
    conn = get_connection()
    filas = conn.execute("""
        SELECT b.*, f.numero AS faena_numero, c.nombre AS cliente_nombre
        FROM book_fotos b
        LEFT JOIN faenas f ON b.faena_id = f.id
        LEFT JOIN clientes c ON f.cliente_id = c.id
        ORDER BY b.orden ASC, b.id DESC
    """).fetchall()
    resultado = []
    for fila in filas:
        item = fila_a_dict(fila)
        item["data"] = f"/api/book/{item['id']}/imagen"
        resultado.append(item)
    conn.close()
    return jsonify({"ok": True, "data": resultado})


@app.route("/api/book/<int:id>/imagen", methods=["GET"])
def imagen_book(id):
    conn = get_connection()
    fila = conn.execute("SELECT ruta_foto, faena_id FROM book_fotos WHERE id=?", (id,)).fetchone()
    conn.close()
    if not fila:
        return Response("No encontrada", status=404)
    fila = fila_a_dict(fila)
    raw = _bytes_desde_ruta_foto(fila.get("ruta_foto"), fila.get("faena_id"))
    if not raw:
        return Response("No encontrada", status=404)
    resp = send_file(io.BytesIO(raw), mimetype="image/jpeg", download_name=f"book_{id}.jpg")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp

# -------------------- FOTOS DE FAENA (PC) --------------------
def _mime_por_extension(nombre):
    ext = os.path.splitext(nombre or "")[1].lower()
    return {".png": "image/png", ".webp": "image/webp", ".jpeg": "image/jpeg"}.get(ext, "image/jpeg")


@app.route("/api/faenas/<int:id>/fotos", methods=["GET"])
def listar_fotos(id):
    import base64
    conn = _conn_para_faena(id)
    faena = conn.execute("SELECT numero, carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    faena = fila_a_dict(faena)

    filas = conn.execute(
        "SELECT * FROM fotos_faena WHERE faena_id=? ORDER BY id ASC", (id,)
    ).fetchall()
    fotos = [_payload_foto(fila) for fila in filas_a_lista(filas)]

    # Compatibilidad: fotos que ya existan en el disco pero no en la BD (subidas antiguas).
    carpeta_local = _resolver_carpeta_local(faena)
    if carpeta_local:
        carpeta_fotos = os.path.join(carpeta_local, "fotos")
        if os.path.exists(carpeta_fotos):
            registrados = {f["nombre"] for f in fotos}
            extensiones = {".jpg", ".jpeg", ".png", ".webp"}
            for nombre in sorted(os.listdir(carpeta_fotos)):
                if nombre in registrados or os.path.splitext(nombre)[1].lower() not in extensiones:
                    continue
                ruta = os.path.join(carpeta_fotos, nombre)
                try:
                    with open(ruta, "rb") as f:
                        data = f"data:{_mime_por_extension(nombre)};base64," + base64.b64encode(f.read()).decode()
                except Exception:
                    continue
                fotos.append({"id": None, "nombre": nombre, "ruta": ruta, "data": data})

    conn.close()
    return jsonify({"ok": True, "data": fotos})


@app.route("/api/faenas/<int:id>/fotos/<path:nombre>", methods=["GET"])
def servir_foto_faena(id, nombre):
    conn = _conn_para_faena(id)
    try:
        fila = conn.execute(
            "SELECT nombre, ruta_foto, data_base64 FROM fotos_faena WHERE faena_id=? AND nombre=?",
            (id, nombre),
        ).fetchone()
    finally:
        conn.close()
    raw = None
    if fila:
        fila = fila_a_dict(fila)
        b64 = (fila.get("data_base64") or "").strip()
        if b64:
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            try:
                raw = base64.b64decode(b64)
            except Exception:
                raw = None
        if not raw:
            raw = _bytes_desde_ruta_foto(fila.get("ruta_foto"), id)
    if not raw:
        raw = _bytes_fotos_de_faena(id, nombre)
    if not raw:
        return Response("No encontrada", status=404)
    resp = send_file(io.BytesIO(raw), mimetype=_mime_por_extension(nombre), download_name=nombre)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp

@app.route("/api/faenas/<int:id>/fotos/<path:nombre>", methods=["DELETE"])
def eliminar_foto(id, nombre):
    conn = get_connection()
    faena = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    fila_foto = conn.execute(
        "SELECT ruta_foto FROM fotos_faena WHERE faena_id=? AND nombre=?", (id, nombre)
    ).fetchone()
    ruta_foto = fila_foto["ruta_foto"] if fila_foto else ""
    conn.execute("DELETE FROM fotos_faena WHERE faena_id=? AND nombre=?", (id, nombre))
    conn.commit()
    conn.close()
    _borrar_binario(ruta_foto, ruta_foto)
    if faena["carpeta"]:
        ruta = os.path.join(faena["carpeta"], "fotos", nombre)
        if os.path.exists(ruta):
            os.remove(ruta)
    return jsonify({"ok": True})

@app.route("/api/faenas/<int:id>/fotos/carpeta", methods=["POST"])
def abrir_carpeta_fotos(id):
    conn = _conn_para_faena(id)
    faena = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    conn.close()
    if not faena:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    if os.name != "nt" or not faena["carpeta"]:
        return jsonify({"ok": False, "error": "Las fotos están en Cloudflare. Ábrelas desde esta pantalla."}), 400
    carpeta_fotos = os.path.join(faena["carpeta"], "fotos")
    os.makedirs(carpeta_fotos, exist_ok=True)
    subprocess.Popen(["explorer", carpeta_fotos])
    return jsonify({"ok": True})

# -------------------- DOCUMENTOS --------------------
@app.route("/api/faenas/sincronizar-pc", methods=["POST"])
def api_sincronizar_archivos_pc():
    resultado = sincronizar_archivos_desde_pc()
    return jsonify({"ok": True, "data": resultado})

@app.route("/api/faenas/<int:id>/documentos", methods=["GET"])
def listar_documentos(id):
    conn = _conn_para_faena(id)
    faena = conn.execute("SELECT numero, carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    faena = fila_a_dict(faena)
    vistos = set()
    archivos = []
    try:
        filas = filas_a_lista(conn.execute(
            "SELECT * FROM archivos_faena WHERE faena_id=? ORDER BY id DESC", (id,)
        ).fetchall())
    except Exception:
        filas = []
    conn.close()
    for fila in filas:
        nombre = fila.get("nombre") or ""
        if not nombre or nombre in vistos:
            continue
        vistos.add(nombre)
        archivos.append({
            "id": fila.get("id"),
            "nombre": nombre,
            "ruta": fila.get("public_url") or fila.get("object_key") or "",
            "tamaño": fila.get("tamaño") or 0,
            "fecha": fila.get("fecha") or "",
            "extension": _extension(nombre),
            "storage": fila.get("storage_backend") or "",
            "descarga": f"/api/faenas/{id}/documentos/{nombre}/descargar",
        })
    carpeta = _resolver_carpeta_local(faena)
    if carpeta:
        carpeta_docs = os.path.join(carpeta, "Documentos")
        if os.path.isdir(carpeta_docs):
            for nombre in sorted(os.listdir(carpeta_docs)):
                if nombre in vistos:
                    continue
                ruta = os.path.join(carpeta_docs, nombre)
                if not os.path.isfile(ruta):
                    continue
                vistos.add(nombre)
                stat = os.stat(ruta)
                archivos.append({
                    "nombre": nombre,
                    "ruta": ruta,
                    "tamaño": stat.st_size,
                    "fecha": stat.st_mtime,
                    "extension": _extension(nombre),
                    "storage": "pc",
                    "descarga": f"/api/faenas/{id}/documentos/{nombre}/descargar",
                })
    return jsonify({"ok": True, "data": archivos})

@app.route("/api/faenas/<int:id>/documentos", methods=["POST"])
def subir_documento(id):
    ficheros = request.files.getlist("archivos") or request.files.getlist("file")
    if not ficheros and request.files:
        ficheros = list(request.files.values())
    if not ficheros:
        return jsonify({"ok": False, "error": "Selecciona archivos desde el navegador"}), 400
    conn = get_connection()
    faena = conn.execute("SELECT id, numero, carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    faena_d = fila_a_dict(faena)
    copiados = []
    for fichero in ficheros:
        nombre = os.path.basename(fichero.filename or "")
        if not nombre:
            continue
        data = fichero.read()
        mime = fichero.mimetype or _mime_archivo(nombre)
        if _es_pdf_nombre(nombre) or _es_foto_nombre(nombre):
            tipo = "pdf" if _es_pdf_nombre(nombre) else "foto"
            carpeta_rel = "pdf" if tipo == "pdf" else "fotos"
            try:
                _url, object_key, public_url, backend = _guardar_binario(faena_d, carpeta_rel, nombre, data, mime)
            except Exception as exc:
                conn.close()
                return jsonify({"ok": False, "error": str(exc)}), 500
            _registrar_archivo(conn, id, tipo, nombre, backend, object_key, public_url, mime, len(data))
        else:
            backend = "pc"
            object_key = ""
            public_url = ""
            if r2_activo():
                try:
                    _url, object_key, public_url, backend = _guardar_binario(faena_d, "documentos", nombre, data, mime)
                except Exception:
                    backend = "pc"
                    object_key = ""
                    public_url = ""
            elif faena_d.get("carpeta"):
                destino_dir = os.path.join(faena_d["carpeta"], "Documentos")
                os.makedirs(destino_dir, exist_ok=True)
                with open(os.path.join(destino_dir, nombre), "wb") as fh:
                    fh.write(data)
            _registrar_archivo(conn, id, "documento", nombre, backend, object_key, public_url, mime, len(data))
        copiados.append(nombre)
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "data": {"copiados": copiados, "analisis": []}})

@app.route("/api/faenas/<int:id>/documentos/<path:nombre>", methods=["DELETE"])
def eliminar_documento(id, nombre):
    conn = get_connection()
    faena = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    if not faena:
        conn.close()
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    fila = None
    try:
        fila = conn.execute(
            "SELECT * FROM archivos_faena WHERE faena_id=? AND nombre=?", (id, nombre)
        ).fetchone()
    except Exception:
        fila = None
    if fila:
        fila = fila_a_dict(fila)
        _borrar_binario(fila.get("object_key") or "", fila.get("object_key") or "")
        conn.execute("DELETE FROM archivos_faena WHERE faena_id=? AND nombre=?", (id, nombre))
        conn.commit()
    conn.close()
    if faena["carpeta"]:
        ruta = os.path.join(faena["carpeta"], "Documentos", nombre)
        if os.path.exists(ruta):
            os.remove(ruta)
    return jsonify({"ok": True})

@app.route("/api/faenas/<int:id>/documentos/<path:nombre>/descargar", methods=["GET"])
def descargar_documento(id, nombre):
    """Sirve el archivo vía API (proxy R2). Evita redirect a URLs R2 que el móvil/CF bloquean (403)."""
    conn = _conn_para_faena(id)
    faena = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    fila = None
    try:
        fila = conn.execute(
            "SELECT * FROM archivos_faena WHERE faena_id=? AND nombre=?", (id, nombre)
        ).fetchone()
    except Exception:
        fila = None
    conn.close()
    mime = _mime_archivo(nombre)
    if fila:
        fila = fila_a_dict(fila)
        mime = fila.get("mime_type") or mime
        # Preferir object_key + proxy (funciona en móvil). Solo redirect si no hay otra vía.
        if fila.get("object_key"):
            try:
                contenido = descargar_bytes(fila["object_key"])
            except Exception:
                contenido = None
            if contenido:
                buf = io.BytesIO(contenido)
                return send_file(
                    buf,
                    as_attachment=True,
                    download_name=nombre,
                    mimetype=mime or "application/octet-stream",
                )
        if fila.get("public_url"):
            # Intentar bajar nosotros la URL pública y servirla; si falla, redirect.
            try:
                req = urllib.request.Request(
                    fila["public_url"],
                    headers={"User-Agent": "faenas-app/1.0"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=45) as resp:
                    contenido = resp.read()
                if contenido:
                    buf = io.BytesIO(contenido)
                    return send_file(
                        buf,
                        as_attachment=True,
                        download_name=nombre,
                        mimetype=mime or "application/octet-stream",
                    )
            except Exception:
                return redirect(fila["public_url"])
    if faena and faena["carpeta"]:
        ruta = os.path.join(faena["carpeta"], "Documentos", nombre)
        if os.path.exists(ruta):
            return send_file(ruta, as_attachment=True, download_name=nombre, mimetype=mime or "application/octet-stream")
    # Último recurso: buscar object_key por nombre en R2 vía listado DB sin mime
    return jsonify({"ok": False, "error": "Archivo no encontrado. Si es un plano de PolyBoard, está en el PC."}), 404

@app.route("/api/faenas/<int:id>/documentos/<path:nombre>/abrir", methods=["POST"])
def abrir_documento(id, nombre):
    return descargar_documento(id, nombre)

@app.route("/api/faenas/<int:id>/documentos/carpeta", methods=["POST"])
def abrir_carpeta_documentos(id):
    if os.name != "nt":
        return jsonify({"ok": False, "error": "Abrir carpeta solo está disponible en el PC Windows."}), 400
    conn = _conn_para_faena(id)
    faena = conn.execute("SELECT id, numero, carpeta FROM faenas WHERE id=?", (id,)).fetchone()
    conn.close()
    if not faena:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    carpeta = _resolver_carpeta_local(fila_a_dict(faena))
    if not carpeta:
        return jsonify({"ok": False, "error": "No hay carpeta local de esta faena en el PC."}), 400
    carpeta_docs = os.path.join(carpeta, "Documentos")
    os.makedirs(carpeta_docs, exist_ok=True)
    subprocess.Popen(["explorer", carpeta_docs])
    return jsonify({"ok": True})


# -------------------- CURSOR --------------------
@app.route("/api/cursor/abrir", methods=["POST"])
def abrir_en_cursor():
    datos = request.json
    carpeta = datos.get("carpeta", "")
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    ruta_archivo = filedialog.askopenfilename(
        initialdir=carpeta if os.path.exists(carpeta) else "/",
        title="Selecciona el archivo para abrir en Cursor"
    )
    root.destroy()
    if not ruta_archivo:
        return jsonify({"ok": False, "error": "No se seleccionó ningún archivo"})
    try:
        subprocess.Popen([CURSOR_PATH, ruta_archivo])
        return jsonify({"ok": True, "data": {"archivo": ruta_archivo}})
    except FileNotFoundError:
        return jsonify({
            "ok": False,
            "error": f"No se encontró Cursor en '{CURSOR_PATH}'. Edita CURSOR_PATH en config.py"
        }), 500

# -------------------- POLYBOARD --------------------
@app.route("/api/polyboard/procesar", methods=["POST"])
def polyboard_procesar():
    """Acepta TXT o PDF resumen PolyBoard (multipart, JSON o ruta local). Agrupa por espesor."""
    from polyboard import (
        leer_contenido_polyboard, leer_txt_polyboard,
        procesar_archivo_polyboard, agrupar_por_espesor,
    )

    archivo = request.files.get("archivo") or request.files.get("file")
    if archivo and getattr(archivo, "filename", None):
        try:
            raw = archivo.read()
            nombre = os.path.basename(archivo.filename) or "despiece.txt"
            data = procesar_archivo_polyboard(nombre, raw)
            piezas = data.get("piezas") or {}
            if not piezas:
                return jsonify({"ok": False, "error": "No se encontraron piezas (TXT o Lista de Corte del PDF)"}), 400
            return jsonify({
                "ok": True,
                "data": {
                    "piezas": piezas,
                    "piezas_origen": data.get("piezas_origen") or {},
                    "herrajes": data.get("herrajes") or [],
                    "agrupado_por": data.get("agrupado_por") or "espesor",
                    "ruta": nombre,
                },
            })
        except Exception as e:
            return jsonify({"ok": False, "error": f"Error al leer el archivo: {str(e)}"}), 500

    datos = request.get_json(silent=True) or {}
    contenido = datos.get("contenido")
    if contenido is not None and str(contenido).strip():
        try:
            piezas_orig = leer_contenido_polyboard(contenido)
            piezas = agrupar_por_espesor(piezas_orig)
            if not piezas:
                return jsonify({"ok": False, "error": "El TXT no tiene piezas válidas"}), 400
            nombre = (datos.get("nombre") or datos.get("ruta") or "despiece.txt").strip()
            return jsonify({
                "ok": True,
                "data": {
                    "piezas": piezas,
                    "piezas_origen": piezas_orig,
                    "herrajes": [],
                    "agrupado_por": "espesor",
                    "ruta": nombre,
                },
            })
        except Exception as e:
            return jsonify({"ok": False, "error": f"Error al leer el archivo: {str(e)}"}), 500

    ruta_txt = (datos.get("ruta_txt") or "").strip()
    if not ruta_txt:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            ruta_txt = filedialog.askopenfilename(
                initialdir=CARPETA_RAIZ,
                title="Selecciona TXT o PDF resumen de PolyBoard",
                filetypes=[
                    ("PolyBoard", "*.txt;*.pdf"),
                    ("TXT despiece", "*.txt"),
                    ("PDF resumen", "*.pdf"),
                    ("Todos", "*.*"),
                ],
            )
            root.destroy()
        except Exception:
            return jsonify({
                "ok": False,
                "error": "Sube el TXT o PDF desde el Optimizador (Seleccionar archivo)."
            }), 400
    if not ruta_txt:
        return jsonify({"ok": False, "error": "No se seleccionó ningún archivo"}), 400
    try:
        with open(ruta_txt, "rb") as fh:
            raw = fh.read()
        data = procesar_archivo_polyboard(os.path.basename(ruta_txt), raw)
        piezas = data.get("piezas") or {}
        if not piezas and str(ruta_txt).lower().endswith(".txt"):
            piezas = agrupar_por_espesor(leer_txt_polyboard(ruta_txt))
        if not piezas:
            return jsonify({"ok": False, "error": "No se encontraron piezas"}), 400
        return jsonify({
            "ok": True,
            "data": {
                "piezas": piezas,
                "herrajes": data.get("herrajes") or [],
                "agrupado_por": "espesor",
                "ruta": ruta_txt,
            },
        })
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al leer el archivo: {str(e)}"}), 500

@app.route("/api/polyboard/pdf", methods=["POST"])
def polyboard_pdf():
    import tempfile
    from flask import send_file
    datos = request.json
    piezas = datos.get("piezas", {})
    faena_id = datos.get("faena_id")
    excluir = datos.get("excluir_materiales", ["Separacion"])
    piezas_filtradas = {k: v for k, v in piezas.items() if k not in excluir}
    if not piezas_filtradas:
        return jsonify({"ok": False, "error": "No hay piezas para generar el pedido"}), 400
    cliente_nombre = "Cliente"
    numero_faena = "—"
    if faena_id:
        conn = get_connection()
        faena = conn.execute("""
            SELECT f.numero, c.nombre AS cliente_nombre
            FROM faenas f LEFT JOIN clientes c ON f.cliente_id = c.id
            WHERE f.id = ?
        """, (faena_id,)).fetchone()
        conn.close()
        if faena:
            numero_faena = faena["numero"]
            cliente_nombre = faena["cliente_nombre"]
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp.close()
    try:
        from polyboard import generar_pdf_pedido
        generar_pdf_pedido(piezas_filtradas, cliente_nombre, numero_faena, tmp.name)
        return send_file(
            tmp.name,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"pedido_tableros_{numero_faena}.pdf"
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error generando PDF: {str(e)}"}), 500


def _norm_txt_poly(t):
    t = (t or "").lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ü", "u"), ("ñ", "n")):
        t = t.replace(a, b)
    return t


def _precio_min_material(conn, material_id):
    try:
        fila = conn.execute(
            "SELECT precio_unitario, proveedor FROM precios WHERE material_id=? ORDER BY precio_unitario ASC LIMIT 1",
            (material_id,),
        ).fetchone()
    except Exception:
        return None, ""
    if not fila:
        return None, ""
    d = fila_a_dict(fila)
    try:
        return float(d.get("precio_unitario") or 0), str(d.get("proveedor") or "")
    except Exception:
        return None, ""


def _tarifas_almacen_polyboard(espesores=None, herrajes=None):
    """Precios de almacén por espesor (tablero) y servicios ml + herrajes."""
    from polyboard import espesor_de_material
    conn = get_connection()
    try:
        mats = filas_a_lista(conn.execute(
            "SELECT id, nombre, unidad, categoria FROM materiales"
        ).fetchall())
    except Exception:
        conn.close()
        return {"tableros": {}, "corte": None, "cantear": None, "canto": None, "herrajes": []}

    espesores_in = []
    for x in (espesores or []):
        try:
            espesores_in.append(int(re.search(r"\d+", str(x)).group(0)))
        except Exception:
            pass
    espesores_in = sorted(set(espesores_in))

    tableros = {}
    for esp in espesores_in:
        candidatos = []
        for m in mats:
            nombre = str(m.get("nombre") or "")
            unid = str(m.get("unidad") or "").lower().replace("²", "2")
            if espesor_de_material(nombre) != esp:
                continue
            cat = _norm_txt_poly(m.get("categoria") or "")
            nom = _norm_txt_poly(nombre)
            es_tablero = (
                "tablero" in cat
                or "tablero" in nom
                or "agplast" in nom
                or unid in ("m2", "m2")
            )
            if not es_tablero:
                continue
            precio, prov = _precio_min_material(conn, m["id"])
            if precio is None:
                continue
            # Preferir m2; luego ud
            score = 0 if unid in ("m2", "m2") else 1
            candidatos.append((score, precio, prov, m, unid))
        candidatos.sort(key=lambda x: (x[0], x[1]))
        if candidatos:
            _sc, precio, prov, m, unid = candidatos[0]
            tableros[f"{esp} mm"] = {
                "material_id": m["id"],
                "nombre": m.get("nombre"),
                "unidad": m.get("unidad"),
                "precio_m2": precio,
                "proveedor": prov,
                "espesor": esp,
            }

    def _buscar_servicio(*claves):
        for m in mats:
            nombre = _norm_txt_poly(m.get("nombre") or "")
            if any(c in nombre for c in claves):
                precio, prov = _precio_min_material(conn, m["id"])
                if precio is not None:
                    return {
                        "material_id": m["id"],
                        "nombre": m.get("nombre"),
                        "precio_ml": precio,
                        "proveedor": prov,
                        "unidad": m.get("unidad"),
                    }
        return None

    corte = _buscar_servicio("corte seccion", "cortesecc", "seccionadora")
    if not corte:
        corte = _buscar_servicio("corte")
    cantear = _buscar_servicio("canteado", "cantear")
    canto = _buscar_servicio("canto pvc", "canto melamina")
    if not canto:
        canto = _buscar_servicio("canto")

    herrajes_out = []
    for h in herrajes or []:
        nombre_h = str(h.get("nombre") or "").strip()
        if not nombre_h:
            continue
        nh = _norm_txt_poly(nombre_h)
        tokens = [t for t in re.split(r"\W+", nh) if len(t) >= 3]
        mejor = None
        mejor_score = 0
        for m in mats:
            nm = _norm_txt_poly(m.get("nombre") or "")
            score = sum(1 for tok in tokens if tok in nm)
            if score <= 0:
                continue
            precio, prov = _precio_min_material(conn, m["id"])
            if precio is None:
                continue
            if score > mejor_score or (score == mejor_score and (mejor is None or precio < mejor["precio_unitario"])):
                mejor_score = score
                mejor = {
                    "nombre_origen": nombre_h,
                    "cantidad": int(h.get("cantidad") or 0),
                    "material_id": m["id"],
                    "nombre_almacen": m.get("nombre"),
                    "precio_unitario": precio,
                    "proveedor": prov,
                    "unidad": m.get("unidad") or "ud",
                    "total": round(precio * int(h.get("cantidad") or 0), 2),
                }
        if mejor:
            herrajes_out.append(mejor)
        else:
            herrajes_out.append({
                "nombre_origen": nombre_h,
                "cantidad": int(h.get("cantidad") or 0),
                "material_id": None,
                "nombre_almacen": None,
                "precio_unitario": None,
                "proveedor": "",
                "unidad": "ud",
                "total": None,
                "aviso": "Sin precio en almacén",
            })

    conn.close()
    return {
        "tableros": tableros,
        "corte": corte,
        "cantear": cantear,
        "canto": canto,
        "herrajes": herrajes_out,
    }


@app.route("/api/polyboard/tarifas-almacen", methods=["POST"])
def polyboard_tarifas_almacen():
    datos = request.json or {}
    try:
        data = _tarifas_almacen_polyboard(datos.get("espesores") or [], datos.get("herrajes") or [])
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/polyboard/optimizar", methods=["POST"])
def polyboard_optimizar():
    """Optimiza corte, metros de canto y costes a partir del despiece PolyBoard."""
    datos = request.json or {}
    piezas = datos.get("piezas") or {}
    if not piezas:
        return jsonify({"ok": False, "error": "No hay piezas para optimizar"}), 400
    herrajes = datos.get("herrajes") or []
    opciones = {
        "margen_borde": datos.get("margen_borde", 10),
        "espesor_sierra": datos.get("espesor_sierra", 4),
        "permitir_rotacion": bool(datos.get("permitir_rotacion", False)),
        "stock_tableros": datos.get("stock_tableros", 50),
        "precio_corte_ml": datos.get("precio_corte_ml", 0.50),
        "precio_cantear_ml": datos.get("precio_cantear_ml", 0.75),
        "precio_material_canto_ml": datos.get("precio_material_canto_ml", 0.40),
        "tableros": datos.get("tableros") or {},
        "excluir_materiales": datos.get("excluir_materiales") or ["Separacion", "Separación", "separacion"],
        "generar_esquemas": bool(datos.get("generar_esquemas", True)),
    }
    try:
        from polyboard_optimizar import optimizar_despiece
        resultado = optimizar_despiece(piezas, opciones)
        coste_herrajes = 0.0
        herrajes_val = []
        for h in herrajes:
            try:
                cant = int(h.get("cantidad") or 0)
            except Exception:
                cant = 0
            try:
                pu = float(h.get("precio_unitario")) if h.get("precio_unitario") not in (None, "") else 0.0
            except Exception:
                pu = 0.0
            total = round(cant * pu, 2) if pu else None
            if total is not None:
                coste_herrajes += total
            item = dict(h)
            item["cantidad"] = cant
            item["precio_unitario"] = pu if pu else h.get("precio_unitario")
            item["total"] = total
            herrajes_val.append(item)
        resultado["herrajes"] = herrajes_val
        resultado["coste_herrajes"] = round(coste_herrajes, 2)
        resultado["coste_total"] = round(float(resultado.get("coste_total") or 0) + coste_herrajes, 2)
        for _m, r in (resultado.get("materiales") or {}).items():
            if isinstance(r, dict) and "metros_canto" in r:
                r["metros_canteado"] = r.get("metros_canto")
                r["coste_canteado"] = r.get("coste_servicio_cantear")
        return jsonify({"ok": True, "data": resultado})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al optimizar: {str(e)}"}), 500

# -------------------- PRESUPUESTO --------------------
def leer_presupuesto_txt(ruta_txt):
    if not ruta_txt or not os.path.exists(ruta_txt):
        return []
    conceptos = []
    seccion = ""
    with open(ruta_txt, encoding="utf-8", errors="replace") as f:
        for linea in f:
            texto = linea.strip()
            if not texto:
                continue
            texto_may = texto.upper()
            if texto_may == "MATERIALES":
                seccion = "material"
                continue
            if texto_may == "MANO DE OBRA":
                seccion = "mano_obra"
                continue
            if texto.startswith("=") or texto.startswith("-") or texto_may.startswith("TARIFA HORA"):
                continue
            if texto_may.startswith("SUBTOTAL") or texto_may.startswith("TOTAL FAENA") or texto_may.startswith("PRESUPUESTO FAENA"):
                continue
            m = re.search(r"^(.*?)\s+([0-9]+(?:[.,][0-9]{2})?)\s*€$", texto)
            if not m:
                continue
            descripcion = m.group(1).strip()
            total = float(m.group(2).replace(",", "."))
            conceptos.append({
                "id": f"txt_{len(conceptos)+1}",
                "faena_id": None,
                "tipo": seccion or "material",
                "descripcion": descripcion,
                "cantidad": 1,
                "precio_unitario": total,
                "total": total,
                "fecha": "",
                "origen": "txt"
            })
    return conceptos

def asegurar_presupuesto_editable(conn, faena_id, carpeta):
    filas_db = conn.execute(
        "SELECT * FROM presupuestos_faena WHERE faena_id=? ORDER BY fecha DESC, id ASC",
        (faena_id,)
    ).fetchall()
    if filas_db:
        return filas_a_lista(filas_db)

    if not carpeta:
        return []

    presupuesto_txt = leer_presupuesto_txt(os.path.join(carpeta, "presupuesto.txt"))
    if not presupuesto_txt:
        return []

    for concepto in presupuesto_txt:
        _insertar_partida_presupuesto(
            conn,
            faena_id,
            concepto.get("tipo", "material"),
            concepto.get("descripcion", ""),
            float(concepto.get("cantidad", 1) or 1),
            float(concepto.get("precio_unitario", 0) or 0),
            float(concepto.get("total", 0) or 0),
            "",
            1,
        )
    conn.commit()

    filas_db = conn.execute(
        "SELECT * FROM presupuestos_faena WHERE faena_id=? ORDER BY fecha DESC, id ASC",
        (faena_id,)
    ).fetchall()
    return filas_a_lista(filas_db)

@app.route("/api/faenas/<int:id>/presupuesto", methods=["GET"])
def get_presupuesto(id):
    conn = get_connection()
    faena = conn.execute("""
        SELECT f.*, c.nombre AS cliente_nombre
        FROM faenas f LEFT JOIN clientes c ON f.cliente_id = c.id
        WHERE f.id = ?
    """, (id,)).fetchone()
    conn.close()
    if not faena:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    carpeta = faena["carpeta"]
    ruta_txt = os.path.join(carpeta, "presupuesto.txt") if carpeta else None
    contenido = None
    if ruta_txt and os.path.exists(ruta_txt):
        with open(ruta_txt, encoding="utf-8") as f:
            contenido = f.read()
    return jsonify({"ok": True, "data": {"contenido": contenido}})

@app.route("/api/faenas/<int:id>/presupuesto", methods=["POST"])
def guardar_presupuesto(id):
    datos = request.json
    conn = get_connection()
    faena = conn.execute("""
        SELECT f.*, c.nombre AS cliente_nombre
        FROM faenas f LEFT JOIN clientes c ON f.cliente_id = c.id
        WHERE f.id = ?
    """, (id,)).fetchone()
    conn.close()
    if not faena:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    materiales  = datos.get("materiales", [])
    mano_obra   = datos.get("mano_obra", [])
    tarifa_hora = float(datos.get("tarifa_hora", 0))
    total_mat = sum(float(m.get("cantidad", 0)) * float(m.get("precio_unitario", 0)) for m in materiales)
    total_mo  = sum(float(l.get("cantidad", 0)) * float(l.get("precio", 0)) for l in mano_obra)
    total     = total_mat + total_mo
    conn = get_connection()
    conn.execute("DELETE FROM presupuestos_faena WHERE faena_id=?", (id,))
    for m in materiales:
        cant  = float(m.get("cantidad", 0))
        precio = float(m.get("precio_unitario", 0))
        total_linea = cant * precio
        _insertar_partida_presupuesto(conn, id, "material", m.get("descripcion", ""), cant, precio, total_linea, "", 1)
    for l in mano_obra:
        cant   = float(l.get("cantidad", 0))
        precio = float(l.get("precio", 0))
        total_linea = cant * precio
        _insertar_partida_presupuesto(conn, id, l.get("tipo", "hora"), l.get("descripcion", ""), cant, precio, total_linea, "", 1)
    total_faena = sincronizar_importe_faena(conn, id)
    conn.commit()
    conn.close()
    from datetime import datetime
    fecha = datetime.now().strftime("%d/%m/%Y")
    lineas = [
        "=" * 50,
        f"PRESUPUESTO FAENA: {faena['numero']}",
        f"Cliente: {faena['cliente_nombre']}",
        f"Tipo: {faena['tipo_trabajo'] or '—'}",
        f"Fecha: {fecha}",
        "=" * 50,
        "",
        "MATERIALES",
        "-" * 50,
    ]
    for m in materiales:
        cant  = float(m.get("cantidad", 0))
        precio = float(m.get("precio_unitario", 0))
        total_linea = cant * precio
        desc  = m.get("descripcion", "")
        lineas.append(f"{desc:<35} {total_linea:>8.2f} €")
    lineas += [
        "-" * 50,
        f"{'Subtotal materiales:':<35} {total_mat:>8.2f} €",
        "",
        "MANO DE OBRA",
        "-" * 50,
        f"Tarifa hora: {tarifa_hora:.2f} €/h",
    ]
    for l in mano_obra:
        cant   = float(l.get("cantidad", 0))
        precio = float(l.get("precio", 0))
        total_linea = cant * precio
        desc   = l.get("descripcion", "")
        tipo   = l.get("tipo", "hora")
        unidad = "h" if tipo == "hora" else "ud"
        lineas.append(f"{desc} ({cant}{unidad}){'':<10} {total_linea:>8.2f} €")
    lineas += [
        "-" * 50,
        f"{'Subtotal mano de obra:':<35} {total_mo:>8.2f} €",
        "",
        "=" * 50,
        f"{'TOTAL FAENA:':<35} {total:>8.2f} €",
        "=" * 50,
    ]
    contenido = "\n".join(lineas)
    carpeta = faena["carpeta"]
    if not carpeta or not os.path.exists(carpeta):
        return jsonify({"ok": False, "error": "La carpeta de la faena no existe"}), 400
    ruta_txt = os.path.join(carpeta, "presupuesto.txt")
    with open(ruta_txt, "w", encoding="utf-8") as f:
        f.write(contenido)
    return jsonify({"ok": True, "data": {
        "ruta": ruta_txt,
        "total_materiales": total_mat,
        "total_mano_obra": total_mo,
        "total": total_faena,
        "importe": total_faena,
        "contenido": contenido
    }})


def _campos_book_request():
    ctype = (request.content_type or "").lower()
    datos = request.get_json(silent=True) or {} if "application/json" in ctype else {}
    form = request.form

    def campo(nombre, defecto=None):
        if nombre in datos and datos[nombre] is not None:
            return datos[nombre]
        if nombre in form:
            return form.get(nombre)
        return defecto

    return {
        "faena_id": campo("faena_id", 0),
        "titulo": (campo("titulo", "") or "")[:255],
        "descripcion": (campo("descripcion", "") or "")[:5000],
        "orden": campo("orden", None),
        "ruta_foto": (campo("ruta_foto", "") or "").strip(),
        "data": campo("data", "") or "",
    }


def _bytes_imagen_book_request(campos=None, solo_nueva=False):
    import base64 as b64mod
    archivo = request.files.get("archivo") or request.files.get("file")
    if archivo and getattr(archivo, "filename", ""):
        return archivo.read()
    campos = campos or _campos_book_request()
    foto_b64 = campos.get("data") or ""
    if foto_b64:
        raw = foto_b64.split(",")[1] if "," in foto_b64 else foto_b64
        return b64mod.b64decode(raw)
    if solo_nueva:
        return None
    ruta_origen = (campos.get("ruta_foto") or "").strip()
    if ruta_origen:
        return _bytes_desde_ruta_foto(ruta_origen)
    return None


def _jpeg_book(img_bytes, max_lado=1600, calidad=78):
    if not img_bytes:
        return None
    if Image is None:
        return img_bytes
    try:
        im = Image.open(io.BytesIO(img_bytes))
        if ImageOps is not None:
            im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            im = im.convert("RGB")
        w, h = im.size
        lado = max(w, h)
        if lado > max_lado:
            ratio = max_lado / float(lado)
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
            im = im.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), resample)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=calidad, optimize=True)
        return out.getvalue()
    except Exception:
        return img_bytes


def _resolver_faena_book(conn, faena_id):
    try:
        faena_id = int(faena_id or 0)
    except (TypeError, ValueError):
        faena_id = 0
    numero_faena = "generico"
    if faena_id:
        faena = conn.execute("SELECT numero, archivada FROM faenas WHERE id=?", (faena_id,)).fetchone()
        archivada = False
        if faena:
            try:
                archivada = int(faena["archivada"] or 0) == 1
            except (TypeError, ValueError):
                archivada = False
        if not faena or archivada:
            return 0, "generico"
        return faena_id, faena["numero"]
    return 0, numero_faena


def _guardar_archivo_book(img_bytes, numero_faena):
    img_bytes = _jpeg_book(img_bytes)
    if not img_bytes:
        return {"ok": False, "error": "No se pudo leer la imagen"}
    nombre_foto = f"book_{numero_faena}_{int(time.time() * 1000)}.jpg"
    try:
        if r2_activo():
            key = clave_objeto("_book", nombre_foto)
            res = subir_bytes(key, img_bytes, "image/jpeg")
            if not res.get("ok"):
                return {"ok": False, "error": res.get("error") or "No se pudo subir al book"}
            return {"ok": True, "ruta": res.get("url") or key}
        carpeta_book = os.path.join(CARPETA_RAIZ, "_book")
        os.makedirs(carpeta_book, exist_ok=True)
        ruta_foto = os.path.join(carpeta_book, nombre_foto)
        with open(ruta_foto, "wb") as f:
            f.write(img_bytes)
        return {"ok": True, "ruta": ruta_foto}
    except Exception as e:
        return {"ok": False, "error": str(e) or "No se pudo guardar la foto"}


@app.route("/api/book", methods=["POST"])
def crear_book():
    try:
        campos = _campos_book_request()
        try:
            img_bytes = _bytes_imagen_book_request(campos)
        except Exception:
            return jsonify({"ok": False, "error": "La foto no es válida"}), 400
        if not img_bytes:
            return jsonify({"ok": False, "error": "Se requiere una foto"}), 400
        conn = get_connection()
        try:
            faena_id, numero_faena = _resolver_faena_book(conn, campos.get("faena_id"))
            guardado = _guardar_archivo_book(img_bytes, numero_faena)
            if not guardado.get("ok"):
                return jsonify({"ok": False, "error": guardado.get("error") or "No se pudo guardar"}), 500
            ruta_foto = guardado["ruta"]
            max_fila = conn.execute("SELECT COALESCE(MAX(orden),0) AS max_orden FROM book_fotos").fetchone()
            max_orden = int((max_fila["max_orden"] if max_fila else 0) or 0)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO book_fotos (faena_id, ruta_foto, titulo, descripcion, orden) VALUES (?,?,?,?,?)",
                (int(faena_id or 0), ruta_foto, campos.get("titulo") or "", campos.get("descripcion") or "", max_orden + 1)
            )
            conn.commit()
            nuevo_id = cursor.lastrowid
        finally:
            conn.close()
        return jsonify({"ok": True, "data": {"id": nuevo_id}})
    except Exception as e:
        print("crear_book:", e)
        return jsonify({"ok": False, "error": str(e) or "No se pudo guardar la foto"}), 500

@app.route("/api/book/<int:id>", methods=["PUT"])
def editar_book(id):
    try:
        campos = _campos_book_request()
        conn = get_connection()
        try:
            fila = conn.execute("SELECT * FROM book_fotos WHERE id=?", (id,)).fetchone()
            if not fila:
                return jsonify({"ok": False, "error": "Foto no encontrada"}), 404
            actual = fila_a_dict(fila)
            json_body = {}
            ctype = (request.content_type or "").lower()
            if "application/json" in ctype:
                json_body = request.get_json(silent=True) or {}
            titulo = campos.get("titulo") if ("titulo" in request.form or "titulo" in json_body) else (actual.get("titulo") or "")
            descripcion = campos.get("descripcion") if ("descripcion" in request.form or "descripcion" in json_body) else (actual.get("descripcion") or "")
            if campos.get("orden") is not None and str(campos.get("orden")) != "":
                try:
                    orden = int(campos.get("orden"))
                except (TypeError, ValueError):
                    orden = actual.get("orden") or 0
            else:
                orden = actual.get("orden") or 0
            if "faena_id" in request.form or "faena_id" in json_body:
                faena_id, numero_faena = _resolver_faena_book(conn, campos.get("faena_id"))
            else:
                faena_id, numero_faena = _resolver_faena_book(conn, actual.get("faena_id") or 0)
            ruta_foto = actual.get("ruta_foto")
            try:
                img_bytes = _bytes_imagen_book_request(campos, solo_nueva=True)
            except Exception:
                return jsonify({"ok": False, "error": "La foto no es válida"}), 400
            if img_bytes:
                guardado = _guardar_archivo_book(img_bytes, numero_faena)
                if not guardado.get("ok"):
                    return jsonify({"ok": False, "error": guardado.get("error") or "No se pudo guardar"}), 500
                ruta_foto = guardado["ruta"]
            conn.execute(
                "UPDATE book_fotos SET faena_id=?, ruta_foto=?, titulo=?, descripcion=?, orden=? WHERE id=?",
                (int(faena_id or 0), ruta_foto or "", (titulo or "")[:255], (descripcion or "")[:5000], int(orden or 0), id)
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True})
    except Exception as e:
        print("editar_book:", e)
        return jsonify({"ok": False, "error": str(e) or "No se pudo guardar los cambios"}), 500

@app.route("/api/book/<int:id>", methods=["DELETE"])
def eliminar_book(id):
    conn = get_connection()
    conn.execute("DELETE FROM book_fotos WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/book/fotos-faena/<int:faena_id>", methods=["GET"])
def fotos_disponibles_faena(faena_id):
    import base64
    conn = get_connection()
    faena = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (faena_id,)).fetchone()
    conn.close()
    if not faena or not faena["carpeta"]:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    carpeta_fotos = os.path.join(faena["carpeta"], "fotos")
    if not os.path.exists(carpeta_fotos):
        return jsonify({"ok": True, "data": []})
    fotos = []
    for nombre in sorted(os.listdir(carpeta_fotos)):
        if os.path.splitext(nombre)[1].lower() in {".jpg", ".jpeg", ".png", ".webp"}:
            ruta = os.path.join(carpeta_fotos, nombre)
            with open(ruta, "rb") as f:
                data = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
            fotos.append({"nombre": nombre, "ruta": ruta, "data": data})
    return jsonify({"ok": True, "data": fotos})

# -------------------- IMPORTAR MATERIALES DESDE PDF --------------------
def _pdf_subido_bytes():
    f = request.files.get("archivo") or request.files.get("file") or request.files.get("pdf")
    if not f:
        return None, None
    return f.read(), (f.filename or "documento.pdf")


def _texto_de_pdf_bytes(contenido):
    import fitz
    doc = fitz.open(stream=contenido, filetype="pdf")
    try:
        return "".join(p.get_text() or "" for p in doc)
    finally:
        doc.close()


@app.route("/api/materiales/importar-pdf", methods=["POST"])
def importar_pdf_materiales():
    contenido, nombre_pdf = _pdf_subido_bytes()
    if not contenido:
        return jsonify({"ok": False, "error": "Selecciona un PDF"}), 400
    try:
        texto = _texto_de_pdf_bytes(contenido)
        if not texto.strip():
            return jsonify({"ok": False, "error": "El PDF no contiene texto extraíble"}), 400
        texto_truncado = texto[:8000]
        if len(texto) > 8000:
            texto_truncado += "\n[... texto truncado ...]"
        prompt = f"""Analiza el siguiente texto extraído del PDF "{nombre_pdf}" que es un catálogo o factura de materiales de carpintería.

Extrae todos los materiales, herrajes o productos con sus precios y devuelve ÚNICAMENTE este JSON sin texto adicional:

{{
  "proveedor": "Nombre del proveedor o tienda si aparece",
  "materiales": [
    {{
      "nombre": "Nombre del material o herraje",
      "referencia": "Referencia o código si aparece",
      "unidad": "ud/ml/kg/caja/m2/litro",
      "precio_unitario": 0.00,
      "categoria": "Trabajo/Tableros/Molduras-Maderas/Herrajes/Otros"
    }}
  ]
}}

Texto del PDF:
---
{texto_truncado}
---

Extrae solo productos con precio. Si no hay precios claros, incluye el producto con precio_unitario: null."""
        return jsonify({"ok": True, "data": {"prompt": prompt, "nombre_pdf": nombre_pdf, "caracteres": len(texto)}})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al leer el PDF: {str(e)}"}), 500

@app.route("/api/faenas/<int:id>/gastos/importar-pdf", methods=["POST"])
def importar_pdf_gastos(id):
    conn = get_connection()
    faena = conn.execute("""
        SELECT f.*, c.nombre AS cliente_nombre
        FROM faenas f LEFT JOIN clientes c ON f.cliente_id = c.id
        WHERE f.id = ?
    """, (id,)).fetchone()
    conn.close()
    if not faena:
        return jsonify({"ok": False, "error": "Faena no encontrada"}), 404
    contenido, nombre_pdf = _pdf_subido_bytes()
    if not contenido:
        return jsonify({"ok": False, "error": "Selecciona un PDF"}), 400
    try:
        texto = _texto_de_pdf_bytes(contenido)
        if not texto.strip():
            return jsonify({"ok": False, "error": "El PDF no contiene texto extraíble"}), 400
        texto_truncado = texto[:6000] + ("\n[... truncado ...]" if len(texto) > 6000 else "")
        prompt = f"""Analiza esta factura de materiales para una obra de carpintería.
Faena: {faena['numero']} — {faena['tipo_trabajo'] or '—'} — Cliente: {faena['cliente_nombre']}

Extrae todos los artículos comprados y devuelve ÚNICAMENTE este JSON sin texto adicional:

{{
  "proveedor": "Nombre del proveedor",
  "fecha": "YYYY-MM-DD",
  "articulos": [
    {{
      "nombre": "Nombre del artículo",
      "cantidad": 1,
      "precio_unitario": 0.00,
      "total": 0.00,
      "unidad": "ud"
    }}
  ],
  "total_factura": 0.00
}}

Texto de la factura "{nombre_pdf}":
---
{texto_truncado}
---"""
        return jsonify({"ok": True, "data": {"prompt": prompt, "nombre_pdf": nombre_pdf}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

if __name__ == "__main__":
    print("=" * 50)
    print("  🪵 Gestión de Faenas — Arrancando...")
    print("=" * 50)
    inicializar_db()
    try:
        hostname = socket.gethostname()
        infos = socket.getaddrinfo(hostname, None)
        ips_validas = []
        for info in infos:
            ip = info[4][0]
            if ":" not in ip and not ip.startswith("127.") and not ip.startswith("172."):
                if ip not in ips_validas:
                    ips_validas.append(ip)
        if not ips_validas:
            ips_validas = ["127.0.0.1"]
    except Exception:
        ips_validas = ["127.0.0.1"]
    print(f"✓ Servidor en:  http://localhost:{PORT}")
    colas = _urls_cola_ocr_pc()
    if colas:
        print("  Este PC lee los PDF de: " + ", ".join(colas))
    for ip in ips_validas:
        print(f"✓ IP para móvil: http://{ip}:{PORT}/movil2")
    if PUBLIC_BASE_URL:
        print(f"✓ URL cloud para móvil: {PUBLIC_BASE_URL}/movil2")
    print("=" * 50)
    _arrancar_trabajador_ocr_pc()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", PORT))
    except OSError:
        print(f"✗ El puerto {PORT} ya está en uso. Cierra la otra instancia de Faenas o libera el puerto antes de abrir el exe.")
        raise SystemExit(1)
    finally:
        sock.close()
    app.run(host=HOST, port=PORT, debug=False, threaded=True)