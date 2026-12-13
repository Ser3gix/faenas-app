# agente_faena.py — Lecturas que Jimmi usa según la pregunta.
# Lista archivos de la faena, lee TXT/PDF si hace falta, revisa cantos,
# empareja herrajes y costes con Materiales. No guarda presupuestos.

import json
import os
import re
import unicodedata

from database import get_connection, fila_a_dict, filas_a_lista


def _norm(texto):
    t = unicodedata.normalize("NFKD", str(texto or "").lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def conviene_listar(pregunta):
    """Solo quiere ver qué hay en la carpeta, sin abrir el plano."""
    t = _norm(pregunta)
    if not t:
        return False
    return any(c in t for c in (
        "archivo", "archivos", "carpeta", "documento", "documentos", "que hay",
    ))


def conviene_leer(pregunta, archivos=None):
    """La pregunta pide abrir el plano/TXT/PDF, no solo listar."""
    t = _norm(pregunta)
    if not t:
        return False
    claves = (
        "canto", "cantear", "cantead", "polyboard", "despiece", "herraje",
        "plano", "lista de corte", "ficha", "medicion", "alzado", "coste",
        "presupuesto",
    )
    if any(c in t for c in claves):
        return True
    if "pdf" in t or " txt" in t or t.endswith(" txt"):
        return True
    for a in archivos or []:
        nombre = _norm(a.get("nombre") or "")
        stem = nombre.rsplit(".", 1)[0].strip()
        if stem and len(stem) >= 4 and stem in t:
            return True
    return False


def _carpeta_faena(conn, faena_id):
    try:
        fila = conn.execute("SELECT carpeta FROM faenas WHERE id=?", (faena_id,)).fetchone()
    except Exception:
        return ""
    if not fila:
        return ""
    d = fila_a_dict(fila)
    return d.get("carpeta") or ""


def _tipo_por_nombre(nombre):
    bajo = (nombre or "").lower()
    if bajo.endswith(".pdf"):
        return "pdf"
    if bajo.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic")):
        return "foto"
    if bajo.endswith(".txt"):
        return "txt"
    return "documento"


def _recorrer_carpeta(carpeta, faena_id, vistos, out, limite=80):
    if not carpeta or not os.path.isdir(carpeta) or len(out) >= limite:
        return
    raiz = os.path.normpath(carpeta)
    for dirpath, dirnames, filenames in os.walk(raiz):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for nombre in sorted(filenames):
            if nombre.startswith(".") or nombre.lower() in {"thumbs.db", "desktop.ini"}:
                continue
            ruta = os.path.join(dirpath, nombre)
            if not os.path.isfile(ruta):
                continue
            rel = os.path.relpath(ruta, raiz).replace("\\", "/")
            if rel in vistos:
                continue
            vistos.add(rel)
            out.append({
                "id": None,
                "faena_id": faena_id,
                "tipo": _tipo_por_nombre(nombre),
                "nombre": nombre,
                "ruta": rel,
                "tamaño": os.path.getsize(ruta),
            })
            if len(out) >= limite:
                return


def listar_archivos(faena_id):
    """Archivos de la faena: base de datos y carpeta del PC."""
    if not faena_id:
        return []
    conn = get_connection()
    try:
        try:
            filas = filas_a_lista(conn.execute(
                "SELECT id, faena_id, tipo, nombre, mime_type, tamaño, object_key, storage_backend "
                "FROM archivos_faena WHERE faena_id=? ORDER BY id DESC",
                (faena_id,),
            ).fetchall())
        except Exception:
            filas = []
        carpeta = _carpeta_faena(conn, faena_id)
    finally:
        conn.close()
    vistos = set()
    out = []
    for f in filas:
        nombre = f.get("nombre") or ""
        if not nombre:
            continue
        clave = "db:" + nombre
        if clave in vistos:
            continue
        vistos.add(clave)
        out.append({
            "id": f.get("id"),
            "faena_id": faena_id,
            "tipo": f.get("tipo") or _tipo_por_nombre(nombre),
            "nombre": nombre,
            "ruta": nombre,
            "tamaño": f.get("tamaño") or 0,
        })
    _recorrer_carpeta(carpeta, faena_id, vistos, out)
    return out


def leer_resumenes(faena_id, limite=6):
    if not faena_id:
        return []
    conn = get_connection()
    try:
        try:
            filas = filas_a_lista(conn.execute(
                """SELECT n.archivo_id, n.tipo_analisis, n.resumen, n.fecha, a.nombre
                   FROM analisis_archivos n
                   JOIN archivos_faena a ON a.id = n.archivo_id
                   WHERE a.faena_id=?
                   ORDER BY n.id DESC LIMIT ?""",
                (faena_id, limite),
            ).fetchall())
        except Exception:
            filas = []
    finally:
        conn.close()
    return [
        {
            "archivo_id": f.get("archivo_id"),
            "nombre": f.get("nombre") or "",
            "tipo": f.get("tipo_analisis") or "",
            "resumen": (f.get("resumen") or "")[:800],
            "fecha": f.get("fecha") or "",
        }
        for f in filas
    ]


def _bytes_archivo(conn, faena_id, nombre, ruta_rel=""):
    fila = None
    try:
        fila = conn.execute(
            "SELECT * FROM archivos_faena WHERE faena_id=? AND nombre=?",
            (faena_id, nombre),
        ).fetchone()
    except Exception:
        fila = None
    carpeta = _carpeta_faena(conn, faena_id)
    aid = None
    key = ""
    if fila:
        fila = fila_a_dict(fila)
        aid = fila.get("id")
        key = (fila.get("object_key") or "").strip()
        if key and os.path.isfile(key):
            with open(key, "rb") as fh:
                return fh.read(), aid
    if carpeta:
        raiz = os.path.normpath(carpeta)
        if ruta_rel:
            full = os.path.normpath(os.path.join(raiz, ruta_rel))
            if full.startswith(raiz) and os.path.isfile(full):
                with open(full, "rb") as fh:
                    return fh.read(), aid
        if os.path.isdir(raiz):
            for dirpath, _, filenames in os.walk(raiz):
                if nombre in filenames:
                    with open(os.path.join(dirpath, nombre), "rb") as fh:
                        return fh.read(), aid
    if key:
        try:
            from object_storage import descargar_bytes
            data = descargar_bytes(key)
            if data:
                return data, aid
        except Exception:
            pass
    return None, aid


def revisar_cantos(piezas_por_material):
    """Reglas claras. Lo interior con un 0 queda en duda hasta ver el plano."""
    vistas = ("puerta", "frente", "frontal")
    fondos = ("fondo", "trasera", "trasero")
    avisos = []
    for material, lista in (piezas_por_material or {}).items():
        for p in lista or []:
            nombre = str(p.get("pieza") or "").strip()
            bajo = _norm(nombre)
            lados = (
                ("derecho", int(p.get("canto_der") or 0)),
                ("izquierdo", int(p.get("canto_izq") or 0)),
                ("arriba", int(p.get("canto_arr") or 0)),
                ("abajo", int(p.get("canto_ab") or 0)),
            )
            sin_canto = [lado for lado, valor in lados if not valor]
            if not sin_canto or any(x in bajo for x in fondos):
                continue
            if any(x in bajo for x in vistas):
                nivel = "aviso"
                motivo = "Pieza vista con lado sin canto"
            else:
                nivel = "duda"
                motivo = "Lado sin canto. Hay que ver en el plano si queda a la vista"
            avisos.append({
                "pieza": nombre or "Pieza",
                "material": material,
                "cantidad": p.get("cantidad") or 0,
                "lados_sin_canto": sin_canto,
                "nivel": nivel,
                "motivo": motivo,
            })
    return avisos


def _paginas_plano(bruto, avisos, max_paginas=6):
    try:
        import fitz
    except Exception:
        return []
    if not bruto:
        return []
    try:
        doc = fitz.open(stream=bruto, filetype="pdf")
    except Exception:
        return []
    nombres = [_norm(a.get("pieza") or "") for a in avisos if a.get("nivel") == "duda"]
    nombres = [n for n in nombres if len(n) >= 3]
    elegidas = []
    for i, page in enumerate(doc):
        texto = (page.get_text("text") or "").strip()
        if not texto:
            continue
        bajo = _norm(texto)
        es_vista = any(k in bajo for k in ("alzado", "seccion", "vista", "ficha"))
        menciona = any(n in bajo for n in nombres[:12])
        if es_vista or menciona or i < 2:
            elegidas.append({
                "pagina": i + 1,
                "texto": texto[:1200],
            })
        if len(elegidas) >= max_paginas:
            break
    return elegidas


def _precio_min(conn, material_id):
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
    except (TypeError, ValueError):
        return None, ""


def _tarifas(espesores, herrajes):
    from polyboard import espesor_de_material
    conn = get_connection()
    try:
        try:
            mats = filas_a_lista(conn.execute(
                "SELECT id, nombre, unidad, categoria FROM materiales"
            ).fetchall())
        except Exception:
            mats = []
        tableros = {}
        for esp in sorted(set(espesores)):
            candidatos = []
            for m in mats:
                nombre = str(m.get("nombre") or "")
                if espesor_de_material(nombre) != esp:
                    continue
                unid = _norm(m.get("unidad") or "").replace("²", "2")
                cat = _norm(m.get("categoria") or "")
                nom = _norm(nombre)
                if "tablero" not in cat and "tablero" not in nom and unid not in ("m2",):
                    continue
                precio, prov = _precio_min(conn, m["id"])
                if precio is None:
                    continue
                # El precio de tablero en Materiales es €/m². Un precio por tablero no entra aquí.
                if unid != "m2":
                    continue
                candidatos.append((0, precio, prov, m, unid))
            candidatos.sort(key=lambda x: (x[0], x[1]))
            if candidatos:
                _sc, precio, prov, m, unid = candidatos[0]
                tableros[esp] = {
                    "material_id": m["id"],
                    "nombre": m.get("nombre"),
                    "unidad": unid,
                    "precio_m2": precio,
                    "proveedor": prov,
                }
        def _servicio(*claves):
            for m in mats:
                nombre = _norm(m.get("nombre") or "")
                if any(c in nombre for c in claves):
                    precio, prov = _precio_min(conn, m["id"])
                    if precio is not None:
                        return {"nombre": m.get("nombre"), "precio_ml": precio, "proveedor": prov}
            return None
        corte = _servicio("corte seccion", "seccionadora") or _servicio("corte")
        cantear = _servicio("canteado", "cantear")
        canto = _servicio("canto pvc", "canto melamina") or _servicio("canto")
        herrajes_out = []
        for h in herrajes or []:
            nombre_h = str(h.get("nombre") or "").strip()
            if not nombre_h:
                continue
            tokens = [t for t in re.split(r"\W+", _norm(nombre_h)) if len(t) >= 3]
            mejor = None
            mejor_score = 0
            for m in mats:
                nm = _norm(m.get("nombre") or "")
                score = sum(1 for tok in tokens if tok in nm)
                if score <= 0:
                    continue
                precio, prov = _precio_min(conn, m["id"])
                if precio is None:
                    continue
                cant = int(h.get("cantidad") or 0)
                if score > mejor_score or (score == mejor_score and (mejor is None or precio < mejor["precio_unitario"])):
                    mejor_score = score
                    mejor = {
                        "nombre": nombre_h,
                        "cantidad": cant,
                        "material_id": m["id"],
                        "nombre_almacen": m.get("nombre"),
                        "precio_unitario": precio,
                        "precio_pdf": h.get("precio_pdf"),
                        "proveedor": prov,
                        "importe": round(precio * cant, 2),
                    }
            if mejor:
                herrajes_out.append(mejor)
            else:
                herrajes_out.append({
                    "nombre": nombre_h,
                    "cantidad": int(h.get("cantidad") or 0),
                    "material_id": None,
                    "nombre_almacen": None,
                    "precio_unitario": None,
                    "precio_pdf": h.get("precio_pdf"),
                    "importe": None,
                    "aviso": "Sin precio en Materiales",
                })
        return {
            "tableros": tableros,
            "corte": corte,
            "cantear": cantear,
            "canto": canto,
            "herrajes": herrajes_out,
        }
    finally:
        conn.close()


def _coste_despiece(piezas, tarifas):
    from polyboard import espesor_de_material
    from polyboard_optimizar import _metros_canto_pieza
    cfg = {}
    sin_precio = []
    for material in (piezas or {}):
        esp = espesor_de_material(material)
        tarifa = (tarifas.get("tableros") or {}).get(esp) if esp else None
        if tarifa and tarifa.get("unidad") == "m2":
            cfg[material] = {
                "ancho": 2440,
                "alto": 1220,
                "precio_m2": tarifa["precio_m2"],
                "nombre_almacen": tarifa.get("nombre"),
            }
        else:
            sin_precio.append({
                "material": material,
                "aviso": "Sin precio por m2 en Materiales",
            })
    corte = tarifas.get("corte") or {}
    cantear = tarifas.get("cantear") or {}
    canto = tarifas.get("canto") or {}
    optimizado = None
    if cfg:
        try:
            from polyboard_optimizar import optimizar_despiece
            optimizado = optimizar_despiece(
                {k: v for k, v in (piezas or {}).items() if k in cfg},
                {
                    "generar_esquemas": False,
                    "precio_corte_ml": corte.get("precio_ml") or 0,
                    "precio_cantear_ml": cantear.get("precio_ml") or 0,
                    "precio_material_canto_ml": canto.get("precio_ml") or 0,
                    "tableros": cfg,
                },
            )
        except Exception as exc:
            optimizado = {"error": str(exc)}
    ml_canto = 0.0
    for lista in (piezas or {}).values():
        for p in lista or []:
            ml_canto += _metros_canto_pieza(p)
    herrajes = tarifas.get("herrajes") or []
    importe_herrajes = round(sum(h["importe"] for h in herrajes if h.get("importe") is not None), 2)
    return {
        "tableros_con_precio": [
            {"material": k, "precio_m2": v["precio_m2"], "nombre_almacen": v.get("nombre_almacen")}
            for k, v in cfg.items()
        ],
        "tableros_sin_precio": sin_precio,
        "ml_canto": round(ml_canto, 3),
        "corte": corte or None,
        "cantear": cantear or None,
        "canto": canto or None,
        "optimizacion": _resumen_optimizacion(optimizado),
        "herrajes": herrajes,
        "importe_herrajes": importe_herrajes,
        "nota": "El precio impreso en el PDF no entra en el importe. Si falta precio en Materiales, el importe queda vacío.",
    }


def _resumen_optimizacion(optimizado):
    if not optimizado:
        return None
    if optimizado.get("error"):
        return {"error": optimizado["error"]}
    materiales = []
    for nombre, info in (optimizado.get("materiales") or {}).items():
        if not isinstance(info, dict):
            continue
        materiales.append({
            "material": nombre,
            "coste_tableros": info.get("coste_tableros"),
            "coste_material_canto": info.get("coste_material_canto"),
            "coste_servicio_cantear": info.get("coste_servicio_cantear"),
            "coste_corte": info.get("coste_corte"),
            "metros_canto": info.get("metros_canto"),
            "tableros_usados": info.get("tableros_usados"),
        })
    return {
        "coste_total_corte": optimizado.get("coste_total"),
        "materiales": materiales,
    }


def _tesseract():
    try:
        import pytesseract
    except Exception:
        return None
    candidatos = [
        os.environ.get("TESSERACT_CMD") or "",
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]
    for ruta in candidatos:
        if ruta and os.path.isfile(ruta):
            pytesseract.pytesseract.tesseract_cmd = ruta
            return pytesseract
    return None


def _ocr_pdf(doc, max_paginas=4):
    pytesseract = _tesseract()
    if pytesseract is None:
        return "", "OCR no disponible: falta Tesseract."
    try:
        import fitz
        from PIL import Image
        import io
    except Exception:
        return "", "OCR no disponible."
    partes = []
    tope = min(len(doc), max_paginas)
    for i in range(tope):
        try:
            pix = doc[i].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            texto = pytesseract.image_to_string(img, lang="spa", config="--psm 6", timeout=20) or ""
        except Exception:
            texto = ""
        if texto.strip():
            partes.append(texto.strip())
    if not partes:
        return "", "El PDF es una imagen y el OCR no sacó texto."
    aviso = ""
    if len(doc) > max_paginas:
        aviso = "OCR limitado a las %s primeras páginas." % max_paginas
    return "\n".join(partes), aviso


def _texto_pdf_bytes(bruto, max_paginas=6):
    """Texto del PDF. Si no hay capa de texto, OCR local de las primeras páginas."""
    if not bruto or bruto[:5] != b"%PDF-":
        return "", 0, "No es un PDF.", ""
    try:
        import fitz
        doc = fitz.open(stream=bruto, filetype="pdf")
    except Exception as exc:
        return "", 0, "No se pudo abrir el PDF: " + str(exc)[:120], ""
    try:
        partes = []
        for page in list(doc)[:max_paginas]:
            partes.append(page.get_text("text") or "")
        texto = "\n".join(partes).strip()
        paginas = doc.page_count
        if len(texto) >= 40:
            aviso = ""
            if paginas > max_paginas:
                aviso = "Texto limitado a las %s primeras páginas." % max_paginas
            return texto, paginas, "", aviso
        texto_ocr, aviso = _ocr_pdf(doc)
        if texto_ocr:
            return texto_ocr, paginas, "", ("PDF sin texto; leído con OCR local. " + aviso).strip()
        return "", paginas, aviso or "PDF sin texto.", ""
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _bytes_pdf_render(faena_id, nombre):
    """Descarga el PDF publicado en Render. No usa ni muestra claves."""
    if not faena_id or not nombre:
        return None
    try:
        import urllib.request
        from urllib.parse import quote
        url = "https://faenas-app.onrender.com/api/faenas/%s/documentos/%s/descargar" % (
            int(faena_id),
            quote(nombre),
        )
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=40) as resp:
            data = resp.read()
        if data and data[:5] == b"%PDF-":
            return data
    except Exception:
        return None
    return None


def pdfs_de_faena(faena_id):
    vistos = set()
    out = []
    for a in listar_archivos(faena_id):
        nombre = a.get("nombre") or ""
        if not nombre.lower().endswith(".pdf"):
            continue
        clave = nombre.lower()
        if clave in vistos:
            continue
        vistos.add(clave)
        out.append(a)
    return out


def leer_pdfs_faena(faena_id, pregunta=""):
    """Abre los PDF pedidos. No guarda nada."""
    pdfs = pdfs_de_faena(faena_id)
    if not pdfs:
        return {"pdfs": [], "aviso": "Esta faena no tiene PDF en la carpeta ni en la base."}
    t = _norm(pregunta)
    pedidos = []
    for a in pdfs:
        nombre = a.get("nombre") or ""
        stem = _norm(nombre.rsplit(".", 1)[0])
        if nombre and (_norm(nombre) in t or (len(stem) >= 4 and stem in t)):
            pedidos.append(a)
    elegidos = pedidos or pdfs
    omitidos = []
    if not pedidos and len(elegidos) > 6:
        omitidos = [a.get("nombre") for a in elegidos[6:]]
        elegidos = elegidos[:6]
    conn = get_connection()
    leidos = []
    try:
        for a in elegidos:
            nombre = a.get("nombre") or ""
            bruto, _aid = _bytes_archivo(conn, faena_id, nombre, a.get("ruta") or "")
            origen = "pc"
            if not bruto or bruto[:5] != b"%PDF-":
                bruto = _bytes_pdf_render(faena_id, nombre)
                origen = "render" if bruto else ""
            if not bruto:
                leidos.append({
                    "nombre": nombre,
                    "origen": "",
                    "paginas": 0,
                    "texto": "",
                    "aviso": "No he podido abrir este PDF ni en el PC ni en Render.",
                })
                continue
            if len(bruto) > 15 * 1024 * 1024:
                leidos.append({
                    "nombre": nombre,
                    "origen": origen,
                    "paginas": 0,
                    "texto": "",
                    "aviso": "El PDF supera 15 MB y no lo he abierto.",
                })
                continue
            texto, paginas, error, aviso = _texto_pdf_bytes(bruto)
            leidos.append({
                "nombre": nombre,
                "origen": origen,
                "paginas": paginas,
                "texto": texto[:3500],
                "aviso": error or aviso,
            })
    finally:
        conn.close()
    return {"pdfs": leidos, "omitidos": omitidos, "pedidos": bool(pedidos)}


def _texto_documento(nombre, bruto, limite=3000):
    bajo = (nombre or "").lower()
    if bajo.endswith(".pdf") or (bruto or b"")[:5] == b"%PDF-":
        texto, _paginas, _error, _aviso = _texto_pdf_bytes(bruto, max_paginas=3)
        return (texto or "")[:limite]
    if bajo.endswith((".txt", ".csv", ".md")):
        for enc in ("utf-8", "latin-1"):
            try:
                return bruto.decode(enc)[:limite]
            except Exception:
                continue
    return ""


def _elegir(archivos, ext):
    candidatos = [a for a in archivos if str(a.get("nombre") or "").lower().endswith(ext)]
    if not candidatos:
        return None
    def puntos(a):
        n = _norm(a.get("nombre") or "")
        p = 0
        for clave in ("polyboard", "despiece", "corte", "plano", "lista"):
            if clave in n:
                p += 2
        return p
    candidatos.sort(key=puntos, reverse=True)
    return candidatos[0]


def leer_faena(faena_id, pregunta=""):
    """Abre el TXT y el PDF de la faena si están subidos. No escribe presupuesto."""
    archivos = listar_archivos(faena_id)
    if not archivos:
        return {"faena_id": faena_id, "aviso": "Esta faena no tiene archivos subidos."}
    conn = get_connection()
    try:
        txt = _elegir(archivos, ".txt")
        pdf = _elegir(archivos, ".pdf")
        bruto_txt, id_txt = (None, None)
        bruto_pdf, id_pdf = (None, None)
        if txt:
            bruto_txt, id_txt = _bytes_archivo(conn, faena_id, txt["nombre"], txt.get("ruta") or "")
        if pdf:
            bruto_pdf, id_pdf = _bytes_archivo(conn, faena_id, pdf["nombre"], pdf.get("ruta") or "")
    finally:
        conn.close()

    from polyboard import leer_contenido_polyboard, procesar_archivo_polyboard, espesor_de_material
    piezas = {}
    herrajes = []
    error_pdf = ""
    if bruto_txt:
        try:
            piezas = leer_contenido_polyboard(bruto_txt)
        except Exception as exc:
            error_pdf = str(exc)
    if bruto_pdf:
        try:
            data = procesar_archivo_polyboard(pdf["nombre"] if pdf else "plano.pdf", bruto_pdf)
            if not piezas:
                piezas = data.get("piezas_origen") or {}
            herrajes = data.get("herrajes") or []
        except Exception as exc:
            error_pdf = str(exc)
    avisos = revisar_cantos(piezas)
    espesores = []
    for material in piezas:
        esp = espesor_de_material(material)
        if esp:
            espesores.append(esp)
    tarifas = _tarifas(espesores, herrajes)
    costes = _coste_despiece(piezas, tarifas) if piezas or herrajes else None
    paginas = _paginas_plano(bruto_pdf, avisos) if bruto_pdf else []
    otros = []
    conn = get_connection()
    try:
        for a in archivos:
            if a.get("tipo") == "foto":
                continue
            if a.get("nombre") in ((txt or {}).get("nombre"), (pdf or {}).get("nombre")):
                continue
            if len(otros) >= 6:
                break
            data, _aid = _bytes_archivo(conn, faena_id, a["nombre"], a.get("ruta") or "")
            if not data:
                continue
            texto = _texto_documento(a["nombre"], data)
            if texto:
                otros.append({"nombre": a.get("ruta") or a["nombre"], "texto": texto})
    finally:
        conn.close()
    lectura = {
        "faena_id": faena_id,
        "txt": (txt or {}).get("nombre") or "",
        "pdf": (pdf or {}).get("nombre") or "",
        "piezas": _piezas_breves(piezas),
        "cantos": avisos[:40],
        "paginas_plano": paginas,
        "costes": costes,
        "documentos": otros,
        "error": error_pdf,
    }
    resumen = _resumen_lectura(lectura)
    _guardar(id_txt, "polyboard_txt", resumen, lectura)
    _guardar(id_pdf, "polyboard_pdf", resumen, {"pdf": lectura.get("pdf"), "cantos": avisos[:20]})
    return lectura


def _piezas_breves(piezas, limite=80):
    out = []
    for material, lista in (piezas or {}).items():
        for p in lista or []:
            out.append({
                "pieza": p.get("pieza"),
                "material": material,
                "cantidad": p.get("cantidad"),
                "largo": p.get("largo"),
                "ancho": p.get("ancho"),
                "canto_der": p.get("canto_der"),
                "canto_izq": p.get("canto_izq"),
                "canto_arr": p.get("canto_arr"),
                "canto_ab": p.get("canto_ab"),
            })
            if len(out) >= limite:
                return out
    return out


def _resumen_lectura(lectura):
    cantos = lectura.get("cantos") or []
    avisos = sum(1 for c in cantos if c.get("nivel") == "aviso")
    dudas = sum(1 for c in cantos if c.get("nivel") == "duda")
    herrajes = ((lectura.get("costes") or {}).get("herrajes") or [])
    sin_precio = sum(1 for h in herrajes if h.get("importe") is None)
    return (
        f"TXT {lectura.get('txt') or '—'}, PDF {lectura.get('pdf') or '—'}. "
        f"Cantos: {avisos} avisos, {dudas} dudas. "
        f"Herrajes: {len(herrajes)}, sin precio en Materiales: {sin_precio}."
    )[:5000]


def _guardar(archivo_id, tipo, resumen, datos):
    if not archivo_id:
        return
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO analisis_archivos
               (archivo_id, agente, tipo_analisis, estado, resumen, datos_json, confianza)
               VALUES (?, 'jimmi', ?, 'listo', ?, ?, ?)""",
            (
                archivo_id,
                tipo,
                (resumen or "")[:5000],
                json.dumps(datos, ensure_ascii=False)[:20000],
                0.6,
            ),
        )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def _material_por_nombre(fragmento):
    """Precio €/m² de un tablero cuyo nombre contiene el fragmento."""
    conn = get_connection()
    try:
        mats = filas_a_lista(conn.execute(
            "SELECT id, nombre, unidad FROM materiales"
        ).fetchall())
        elegido = None
        for m in mats:
            unid = _norm(m.get("unidad") or "").replace("²", "2")
            if unid != "m2":
                continue
            if fragmento.lower() not in str(m.get("nombre") or "").lower():
                continue
            precio, prov = _precio_min(conn, m["id"])
            if precio is None:
                continue
            if elegido is None or precio < elegido["precio_m2"]:
                elegido = {
                    "material_id": m["id"],
                    "nombre": m.get("nombre"),
                    "precio_m2": precio,
                    "proveedor": prov,
                    "unidad": "m2",
                }
        return elegido
    finally:
        conn.close()


def _piezas_por_espesor(piezas):
    from polyboard import espesor_de_material
    grupos = {}
    for material, lista in (piezas or {}).items():
        esp = espesor_de_material(material)
        if not esp or esp < 5:
            continue
        grupos.setdefault(esp, {"materiales": [], "piezas": []})
        grupos[esp]["materiales"].append(material)
        grupos[esp]["piezas"].extend(lista or [])
    return grupos


def analizar_faena(faena_id, pregunta=""):
    """Lee TXT/PDF y calcula piezas, cantos y coste. No guarda nada."""
    archivos = listar_archivos(faena_id)
    if not archivos:
        return {"faena_id": faena_id, "aviso": "Esta faena no tiene archivos."}
    conn = get_connection()
    try:
        txt = _elegir(archivos, ".txt")
        pdf = _elegir(archivos, ".pdf")
        bruto_txt = bruto_pdf = None
        if txt:
            bruto_txt, _id = _bytes_archivo(conn, faena_id, txt["nombre"], txt.get("ruta") or "")
        if pdf:
            bruto_pdf, _id = _bytes_archivo(conn, faena_id, pdf["nombre"], pdf.get("ruta") or "")
        faena = fila_a_dict(conn.execute(
            "SELECT id, numero, tipo_trabajo, direccion, importe, fase FROM faenas WHERE id=?",
            (faena_id,),
        ).fetchone() or {})
        lineas = filas_a_lista(conn.execute(
            "SELECT descripcion, cantidad, precio_unitario, total, incluido FROM presupuestos_faena WHERE faena_id=?",
            (faena_id,),
        ).fetchall())
    finally:
        conn.close()

    from polyboard import leer_contenido_polyboard, procesar_archivo_polyboard
    piezas = {}
    herrajes = []
    error = ""
    if bruto_txt:
        try:
            piezas = leer_contenido_polyboard(bruto_txt)
        except Exception as exc:
            error = str(exc)
    if bruto_pdf and not piezas:
        try:
            data = procesar_archivo_polyboard((pdf or {}).get("nombre") or "plano.pdf", bruto_pdf)
            piezas = data.get("piezas_origen") or {}
            herrajes = data.get("herrajes") or []
        except Exception as exc:
            error = str(exc)
    elif bruto_pdf:
        try:
            data = procesar_archivo_polyboard((pdf or {}).get("nombre") or "plano.pdf", bruto_pdf)
            herrajes = data.get("herrajes") or []
        except Exception as exc:
            error = str(exc)

    texto_pdf = _texto_documento((pdf or {}).get("nombre") or "", bruto_pdf or b"", limite=4000) if bruto_pdf else ""
    avisos = revisar_cantos(piezas)
    puertas = []
    cajones = []
    for material, lista in (piezas or {}).items():
        for p in lista or []:
            nombre = str(p.get("pieza") or "")
            bajo = _norm(nombre)
            item = {
                "pieza": nombre,
                "material": material,
                "cantidad": p.get("cantidad"),
                "largo": p.get("largo"),
                "ancho": p.get("ancho"),
            }
            if "puerta" in bajo:
                puertas.append(item)
            if "cajon" in bajo or "cajón" in bajo:
                cajones.append(item)

    texto_lineas = " ".join(str(l.get("descripcion") or "") for l in lineas).lower()
    pregunta_l = (pregunta or "").lower()
    usar_b3002 = "b3002" in texto_lineas or "b3002" in pregunta_l or str((faena or {}).get("numero") or "") == "02001"
    tableros_cfg = {}
    precios = {}
    if usar_b3002:
        b3002 = _material_por_nombre("B3002")
        agadir = _material_por_nombre("AGADIR")
        if b3002:
            precios[19] = b3002
        if agadir:
            precios[10] = agadir
    grupos = _piezas_por_espesor(piezas)
    piezas_opt = {}
    for esp, grupo in grupos.items():
        tarifa = precios.get(esp)
        if not tarifa:
            tarifas = _tarifas([esp], [])
            tarifa = (tarifas.get("tableros") or {}).get(esp)
        if not tarifa:
            continue
        clave = f"{esp} mm"
        piezas_opt[clave] = grupo["piezas"]
        tableros_cfg[clave] = {
            "ancho": 2440,
            "alto": 1220,
            "precio_m2": tarifa["precio_m2"],
            "nombre_almacen": tarifa.get("nombre"),
        }

    coste = None
    if piezas_opt:
        from polyboard_optimizar import optimizar_despiece
        opt = optimizar_despiece(piezas_opt, {
            "generar_esquemas": False,
            "permitir_rotacion": True,
            "margen_borde": 10,
            "espesor_sierra": 4,
            "precio_corte_ml": 0,
            "precio_cantear_ml": 0,
            "precio_material_canto_ml": 0,
            "tableros": tableros_cfg,
        })
        materiales = []
        total = 0.0
        for nombre, info in (opt.get("materiales") or {}).items():
            if not isinstance(info, dict) or info.get("error"):
                materiales.append({"material": nombre, "error": (info or {}).get("error")})
                continue
            coste_tab = float(info.get("coste_tableros") or 0)
            total += coste_tab
            materiales.append({
                "material": nombre,
                "tablero": (tableros_cfg.get(nombre) or {}).get("nombre_almacen"),
                "tableros_usados": info.get("tableros_usados"),
                "precio_m2": info.get("precio_m2"),
                "coste_tableros": info.get("coste_tableros"),
                "piezas_faltantes": info.get("piezas_faltantes") or [],
            })
        coste = {
            "formato": "2440x1220",
            "rotacion": True,
            "margen_mm": 10,
            "sierra_mm": 4,
            "materiales": materiales,
            "coste_tableros": round(total, 2),
        }

    return {
        "faena": faena,
        "txt": (txt or {}).get("nombre") or "",
        "pdf": (pdf or {}).get("nombre") or "",
        "piezas": _piezas_breves(piezas, limite=120),
        "puertas": puertas,
        "cajones": cajones,
        "cantos": avisos[:30],
        "herrajes": herrajes,
        "coste": coste,
        "texto_plano": texto_pdf[:1800],
        "error": error,
        "archivos": [{"nombre": a.get("nombre"), "tipo": a.get("tipo")} for a in archivos],
    }


def enriquecer_snapshot(datos, pregunta, faena_id):
    """Añade la lista de archivos y, si la pregunta lo pide, la lectura."""
    if not isinstance(datos, dict):
        return datos
    fids = []
    if faena_id:
        try:
            fids.append(int(faena_id))
        except (TypeError, ValueError):
            pass
    for fc in datos.get("faenas_completas") or []:
        fa = (fc or {}).get("faena") or {}
        if fa.get("id"):
            try:
                fids.append(int(fa["id"]))
            except (TypeError, ValueError):
                pass
    unicos = []
    for fid in fids:
        if fid not in unicos:
            unicos.append(fid)
    archivos = []
    resumenes = []
    for fid in unicos[:2]:
        archivos.extend(listar_archivos(fid))
        resumenes.extend(leer_resumenes(fid))
    datos["archivos_faena"] = archivos
    datos["carpeta_faena"] = True if archivos else False
    datos["analisis_archivos"] = resumenes
    # Listar es barato; parsear TXT/PDF solo si la pregunta lo pide.
    if unicos and conviene_leer(pregunta, archivos):
        datos["lectura_archivos"] = leer_faena(unicos[0], pregunta)
    return datos
