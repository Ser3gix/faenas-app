# secretario.py — Jimmi: consulta, memoria en TiDB y propuestas
MAX_RESUMEN = 8000
MAX_MEMORIA_MODO = 2500

import json
import re

from database import (
    get_connection, get_sqlite_local, fila_a_dict, filas_a_lista,
    listar_anotaciones_faena, anotaciones_junto_a_faena, fotos_junto_a_faena,
    book_fotos_junto_a_faena, insertar_anotacion_faena,
)


def leer_contexto():
    conn = get_connection()
    try:
        fila = conn.execute("SELECT resumen FROM secretario_contexto WHERE id=1").fetchone()
        if not fila:
            return ""
        return (fila["resumen"] if isinstance(fila, dict) else fila[0]) or ""
    except Exception:
        return ""
    finally:
        conn.close()


def leer_contexto_detalle():
    conn = get_connection()
    try:
        fila = conn.execute("SELECT resumen FROM secretario_contexto WHERE id=1").fetchone()
        if not fila:
            return {"resumen": "", "lineas": [], "actualizado_en": ""}
        resumen = (fila["resumen"] if isinstance(fila, dict) else fila[0]) or ""
        actualizado = ""
        try:
            fila2 = conn.execute("SELECT actualizado_en FROM secretario_contexto WHERE id=1").fetchone()
            if fila2:
                actualizado = str(fila2["actualizado_en"] if isinstance(fila2, dict) else fila2[0] or "")
        except Exception:
            actualizado = ""
        lineas = [ln.strip().lstrip("- ").strip() for ln in resumen.splitlines() if ln.strip()]
        return {"resumen": resumen, "lineas": lineas, "actualizado_en": actualizado}
    except Exception:
        return {"resumen": "", "lineas": [], "actualizado_en": ""}
    finally:
        conn.close()


def borrar_linea_contexto(indice):
    detalle = leer_contexto_detalle()
    lineas = detalle.get("lineas") or []
    try:
        idx = int(indice)
    except Exception:
        return False
    if idx < 0 or idx >= len(lineas):
        return False
    lineas.pop(idx)
    texto = "\n".join(f"- {ln}" for ln in lineas)
    escribir_contexto(texto)
    return True


def escribir_contexto(resumen):
    texto = (resumen or "").strip()[:MAX_RESUMEN]
    conn = get_connection()
    try:
        existe = conn.execute("SELECT id FROM secretario_contexto WHERE id=1").fetchone()
        if existe:
            conn.execute(
                "UPDATE secretario_contexto SET resumen=?, actualizado_en=datetime('now') WHERE id=1",
                (texto,),
            )
        else:
            conn.execute(
                "INSERT INTO secretario_contexto (id, resumen, actualizado_en) VALUES (1, ?, datetime('now'))",
                (texto,),
            )
        conn.commit()
    finally:
        conn.close()


def normalizar_modo(modo):
    m = str(modo or "").strip().lower()
    if m in ("materiales", "material"):
        return "materiales"
    if m in ("faenas", "trabajos", "trabajo"):
        return "faenas"
    return "todo"


_STOP_CONSULTA = {
    "cual", "cuales", "cuanto", "cuanta", "cuantos", "cuantas",
    "de", "del", "la", "el", "los", "las", "le", "lo",
    "es", "son", "tiene", "tienen", "hay", "para", "una", "un", "unos", "unas",
    "y", "o", "me", "te", "se", "mi", "tu", "dime", "quiero", "ver", "dame",
    "por", "favor", "puedo", "podrias", "podria", "ser", "al", "en", "con", "sin", "sobre",
    "que", "quien", "como", "donde", "cuando", "esta", "este", "estos", "estas",
    "lista", "listado", "todos", "todas", "algun", "alguno", "alguna",
    "existe", "existen", "consulta", "consultar", "app", "datos",
    "registro", "registros", "ficha", "fichas", "numero", "mas", "menos",
    "ensena", "ensename", "ensenar", "muestra", "muestrame", "mostrar",
}

_QUITAR_BUSQUEDA = {
    "material", "materiales", "precio", "precios", "coste", "costo",
    "proveedor", "proveedores", "almacen", "catalogo",
    "faena", "faenas", "cliente", "clientes", "presupuesto", "importe",
    "direccion", "trabajo", "trabajos", "activa", "activas", "activo", "activos",
    "terminada", "terminadas", "archivada", "archivadas", "abierta", "abiertas",
    "aplazada", "aplazadas", "aceptada", "aceptadas",
    "curso", "pendiente", "pendientes", "taller",
    "nota", "notas", "anotacion", "anotaciones",
    "informacion", "datos", "resumen", "gastos", "tiempos", "fotos",
    "telefono",
    "ultima", "ultimo", "ultimas", "ultimos", "reciente", "recientes",
    "adicional", "adicionales",
    "suma", "sumar", "sumamos", "resultado", "beneficio", "ganancia", "margen",
    "esa", "ese", "eso", "esas", "esos", "dicha", "dicho", "dichas", "dichos",
}

_CLAVES_MATERIALES = (
    "material", "materiales", "precio", "precios", "proveedor", "proveedores",
    "almacen", "catalogo", "tablero", "tableros", "herraje", "herrajes",
    "bisagra", "bisagras",
)
_CLAVES_FAENAS = (
    "faena", "faenas", "cliente", "clientes", "presupuesto", "importe",
    "direccion", "trabajo", "trabajos", "activa", "activas", "terminada",
    "terminadas", "archivada", "archivadas", "aplazada", "aplazadas",
    "nota", "notas", "anotacion", "anotaciones",
    "informacion", "datos", "resumen", "ficha", "gastos", "tiempos", "fotos",
    "telefono", "resultado", "beneficio", "ganancia",
)


def _norm_txt(texto):
    t = (texto or "").lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ü", "u"), ("ñ", "n")):
        t = t.replace(a, b)
    limpio = []
    for ch in t:
        limpio.append(ch if ch.isalnum() or ch.isspace() else " ")
    return " ".join("".join(limpio).split())


def _tokens_consulta(pregunta):
    return [t for t in _norm_txt(pregunta).split() if len(t) > 1 and t not in _STOP_CONSULTA]


def _tokens_busqueda(pregunta):
    return [t for t in _tokens_consulta(pregunta) if t not in _QUITAR_BUSQUEDA]


def _score_texto(texto, tokens):
    t = _norm_txt(texto)
    n = 0
    for tok in tokens:
        variantes = [tok]
        if len(tok) > 4 and tok.endswith("s"):
            variantes.append(tok[:-1])
        if any(v in t for v in variantes):
            n += 1
    return n


def _filtra_por_tokens(items, tokens, campos_fn):
    if not tokens:
        return list(items)
    estrictos = []
    amplios = []
    for item in items:
        sc = _score_texto(campos_fn(item), tokens)
        if sc >= len(tokens):
            estrictos.append((sc, item))
        elif sc > 0:
            amplios.append((sc, item))
    elegidos = estrictos or amplios
    elegidos.sort(key=lambda x: -x[0])
    return [i for _, i in elegidos]


def _pide_web(pregunta):
    txt = _norm_txt(pregunta)
    claves = (
        "internet", "google", "en la web", "online", "busca en web",
        "buscar en web", "busca en internet", "buscar en internet",
        "tienda", "tiendas", "leroy", "amazon", "brico", "obramat",
        "manomano", "bauhaus", "hornbach", "aki", "bigmat",
        "cuanto cuesta", "cuánto cuesta", "que precio", "qué precio",
        "precio de", "precios de", "buscar precio", "busca precio",
        "comparar precio", "comparar precios",
        "que hay en", "qué hay en", "hay en", "que venden", "qué venden",
        "listones", "liston", "listón",
        "cruzada", "cruzar", "varias tiendas",
    )
    return any(k in txt for k in claves)


def _pide_web_materiales(pregunta, modo):
    """En modo materiales, también busca web ante consultas de producto/precio."""
    if _pide_web(pregunta):
        return True
    if normalizar_modo(modo) != "materiales":
        return False
    txt = _norm_txt(pregunta)
    if len(txt) < 3:
        return False
    if any(k in txt for k in ("en el almacen", "en el almacén", "catalogo", "catálogo", "ya tengo", "mis materiales")):
        # "catálogo" en almacén local; pero "hay en obramat" sí es web
        if not any(t in txt for t in ("obramat", "leroy", "brico", "amazon", "manomano", "bauhaus")):
            return False
    return _huele_materiales(pregunta, modo) or any(
        k in txt for k in ("precio", "precios", "coste", "cuesta", "buscar", "busca", "donde compro", "dónde compro", "hay en", "tienen")
    )


def _es_respuesta_aclaracion_web(historial):
    for m in reversed(historial or []):
        if not isinstance(m, dict):
            continue
        rol = str(m.get("rol") or "").lower()
        if rol in {"usuario", "user"}:
            continue
        if rol in {"jimmi", "asistente", "assistant", "model"}:
            t = _norm_txt(m.get("texto") or "")
            return any(k in t for k in (
                "para buscar bien", "para afinar", "necesito afinar",
                "necesito un dato", "dime la medida", "responde con esos datos",
                "afinar un poco", "afino la busqueda", "afino la búsqueda",
                "si quieres, dime", "no he encontrado opciones claras",
            ))
        break
    return False


def _construir_consulta_web(pregunta, historial):
    pregunta = (pregunta or "").strip()
    hist = [m for m in (historial or []) if isinstance(m, dict)]
    if not _es_respuesta_aclaracion_web(hist):
        return pregunta
    prev_users = []
    for m in hist:
        rol = str(m.get("rol") or "").lower()
        if rol in {"usuario", "user"}:
            txt = str(m.get("texto") or "").strip()
            if txt:
                prev_users.append(txt)
    base = " ".join(prev_users[-3:]).strip()
    if not base:
        return pregunta
    if pregunta and pregunta not in base:
        return f"{base} {pregunta}".strip()
    return base


def _consulta_web_ambigua(pregunta):
    txt = _norm_txt(pregunta or "")
    if not txt:
        return True
    # Consultas a una tienda concreta con producto/categoría no son vagas.
    if any(t in txt for t in (
        "obramat", "obrama", "leroy", "brico", "manomano", "bauhaus", "hornbach",
        "amazon", "aki", "bigmat",
    )) and any(k in txt for k in (
        "liston", "listón", "tablero", "bisagra", "tornillo", "canto", "melamina",
        "pino", "abeto", "mdf", "herraje", "hay", "venden", "tienen", "moldura",
    )):
        return False
    ruido = {
        "busca", "buscar", "buscame", "búscame", "web", "internet", "google", "online",
        "precio", "precios", "cuanto", "cuesta", "tienda", "tiendas", "comparar", "comparacion",
        "en", "la", "el", "de", "del", "un", "una", "unos", "unas", "me", "por", "favor",
        "hola", "necesito", "quiero", "podrias", "puedes", "hay", "donde", "compro",
        "material", "materiales", "producto", "productos",
    }
    utiles = [p for p in txt.split() if len(p) > 1 and p not in ruido]
    if re.search(r"\d", txt):
        return len(utiles) < 1
    if len(utiles) <= 1:
        return True
    if len(utiles) <= 2 and not any(
        k in txt for k in (
            "bisagra", "tablero", "tornillo", "canto", "melamina", "herraje",
            "cazoleta", "corredera", "guia", "guía", "mdf", "dm", "barniz", "cola",
            "liston", "listón", "pino", "abeto",
        )
    ):
        return True
    return False


def _texto_aclaracion_web(pregunta):
    q = (pregunta or "").strip() or "ese material"
    return (
        f"Para buscar bien «{q}», necesito afinar un poco:\n"
        f"• ¿Medida o referencia? (ej. 35 mm, 20x40, código…)\n"
        f"• ¿Tipo o material? (cazoleta, pino, abeto, blanco…)\n"
        f"• ¿Tienda concreta, comparar un producto, o cruzar varios en varias tiendas?\n\n"
        f"Respóndeme con esos datos y te traigo opciones con enlace al producto."
    )


def _huele_materiales(pregunta, modo):
    if modo == "materiales":
        return True
    txt = _norm_txt(pregunta)
    return any(k in txt for k in _CLAVES_MATERIALES)


def _huele_faenas(pregunta, modo):
    if modo == "faenas":
        return True
    txt = _norm_txt(pregunta)
    return any(k in txt for k in _CLAVES_FAENAS)


def _pide_ficha(pregunta):
    pal = set(_norm_txt(pregunta).split())
    return bool(pal & {
        "nota", "notas", "anotacion", "anotaciones",
        "informacion", "datos", "resumen", "ficha",
        "presupuesto", "direccion", "gastos", "tiempos", "fotos", "telefono",
    })


def _pide_notas(pregunta):
    pal = set(_norm_txt(pregunta).split())
    return bool(pal & {"nota", "notas", "anotacion", "anotaciones"})


def _pide_fotos(pregunta):
    pal = set(_norm_txt(pregunta).split())
    return bool(pal & {"foto", "fotos", "imagen", "imagenes"})


def _pide_solo_fotos(pregunta):
    if not _pide_fotos(pregunta):
        return False
    pal = set(_norm_txt(pregunta).split())
    if pal & {"solo", "solamente", "unicamente"}:
        return True
    if pal & {"datos", "informacion", "ficha", "resumen", "todo", "todos", "todas"}:
        return False
    return True


_RE_VERBO_GUARDAR = re.compile(
    r"(?i)\b(guarda(?:me)?|guardar|apunta(?:me)?|apuntar|anota(?:me)?|anotar|"
    r"registra(?:me)?|registrar|apuntalo|anotalo|guardalo)\b"
)


def _pide_guardar_nota(pregunta):
    txt = _norm_txt(pregunta)
    if any(x in txt for x in ("no guardes", "no anotes", "no apuntes", "no registres")):
        return False
    if not _RE_VERBO_GUARDAR.search(pregunta or ""):
        return False
    pal = set(txt.split())
    if pal & {"material", "materiales", "precio", "precios", "catalogo"}:
        return False
    if pal & {"nota", "notas", "anotacion", "anotaciones"}:
        return True
    return bool(re.search(r"(?i)(:|\bque\b|\besto\b|\besta nota\b|\besta anotacion\b)", pregunta or ""))


def _texto_a_guardar(pregunta, historial=None):
    t = (pregunta or "").strip()
    t2 = re.sub(
        r"(?is)^\s*(?:por\s+favor\s+|jimmi[,:\s]+)?"
        r"(?:guarda(?:me)?|guardar|apunta(?:me)?|apuntar|anota(?:me)?|anotar|"
        r"registra(?:me)?|registrar|apuntalo|anotalo|guardalo)"
        r"(?:\s+una|\s+la|\s+esta|\s+este)?"
        r"(?:\s+anotaci[oó]n|\s+nota)?"
        r"(?:\s+(?:en|de|para)\s+(?:la\s+)?faena(?:\s+\d+)?)?"
        r"(?:\s+de\s+\w+)?"
        r"\s*(?::|que|diciendo|con\s+el\s+texto)?\s*",
        "",
        t,
        count=1,
    )
    texto = t2.strip(" :.-\"'«»")
    texto = re.sub(r"(?i)^(?:una|la|esta|este)\s+(?:anotaci[oó]n|nota)\s*", "", texto).strip()
    texto = re.sub(r"(?i)^(?:en|de|para)\s+(?:la\s+)?faena\s+\d+\s*(?::|que)?\s*", "", texto).strip()
    texto = texto.strip(" :.-\"'«»")
    n = _norm_txt(texto)
    if n in {"", "esto", "eso", "esta", "una", "la", "una nota", "una anotacion", "la nota", "la anotacion"}:
        prev = _ultima_pregunta_usuario(historial, pregunta)
        if prev and not _pide_guardar_nota(prev):
            texto = prev.strip()
        else:
            texto = ""
    return texto[:4000]


def _resolver_faena_para_guardar(conn, pregunta, faena_id=None, historial=None):
    nums = _numeros_pregunta(pregunta)
    hilo = " ".join(_mensajes_hilo(historial, pregunta))
    clave = (("faena " + " ".join(nums) + " ") if nums else "") + hilo
    clave = clave.strip()
    if clave:
        encontrada = _resolver_faena(conn, clave, faena_id, historial=historial)
        if encontrada:
            return encontrada
    if faena_id:
        return _faena_por_id(conn, faena_id)
    return None


def _pide_ultima(pregunta):
    pal = set(_norm_txt(pregunta).split())
    return bool(pal & {"ultima", "ultimo", "ultimas", "ultimos", "reciente", "recientes", "actual"})


_RE_FAENA_NUM = re.compile(r"(?i)(?:faena|numero)\s*(\d{3,6})")


def _parece_numero_faena(dig):
    if not dig or len(dig) < 4 or len(dig) > 6:
        return False
    if len(dig) == 4 and dig.startswith("20"):
        return False
    return True


def _numeros_pregunta(pregunta):
    numeros = []
    texto = pregunta or ""
    for m in _RE_FAENA_NUM.findall(_norm_txt(texto)):
        if m not in numeros:
            numeros.append(m)
    for tok in _norm_txt(texto).split():
        dig = "".join(ch for ch in tok if ch.isdigit())
        if _parece_numero_faena(dig) and dig not in numeros:
            numeros.append(dig)
    return numeros


def _variantes_numero(numero):
    n = "".join(ch for ch in str(numero or "") if ch.isdigit())
    if not n:
        return []
    vars_ = [n, n.lstrip("0") or "0"]
    if len(n) < 5:
        vars_.append(n.zfill(5))
    out = []
    for v in vars_:
        if v not in out:
            out.append(v)
    return out


def _sql_faena_campos():
    return (
        "SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.direccion, f.archivada, f.fase, "
        "f.fecha_inicio, f.carpeta, "
        "c.nombre AS cliente_nombre, c.telefono AS cliente_telefono, "
        "c.direccion AS cliente_direccion, c.email AS cliente_email, c.notas AS cliente_notas, "
        "i.nombre AS intermediario_nombre, i.telefono AS intermediario_telefono "
        "FROM faenas f "
        "LEFT JOIN clientes c ON f.cliente_id=c.id "
        "LEFT JOIN intermediarios i ON f.intermediario_id=i.id"
    )


def _sql_faena_campos_min():
    return (
        "SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.direccion, f.archivada, "
        "c.nombre AS cliente_nombre "
        "FROM faenas f LEFT JOIN clientes c ON f.cliente_id=c.id"
    )


def _fila_faena(conn, sql, params):
    try:
        fila = conn.execute(sql, params).fetchone()
        return fila_a_dict(fila) if fila else None
    except Exception:
        return None


def _faena_por_id(conn, faena_id):
    f = _fila_faena(conn, _sql_faena_campos() + " WHERE f.id=?", (faena_id,))
    if f:
        return f
    return _fila_faena(conn, _sql_faena_campos_min() + " WHERE f.id=?", (faena_id,))


def _buscar_faena_por_numero(conn, numero):
    for v in _variantes_numero(numero):
        for sql in (_sql_faena_campos(), _sql_faena_campos_min()):
            f = _fila_faena(
                conn,
                sql + " WHERE f.numero=? OR REPLACE(f.numero,'-','')=? OR REPLACE(REPLACE(f.numero,'-',''),'.','')=?",
                (v, v, v),
            )
            if f:
                return f
    return None


def _todas_faenas(conn):
    filas = _filas_faena_sql(conn, _sql_faena_campos() + " ORDER BY f.id DESC", ())
    if filas:
        return filas
    return _faenas_activas(conn, 800) + _faenas_terminadas(conn, 800)


def _mejor_faena_por_tokens(conn, tokens):
    if not tokens:
        return None
    pool = _filtra_por_tokens(
        _todas_faenas(conn),
        tokens,
        lambda f: " ".join(str(f.get(k) or "") for k in (
            "numero", "tipo_trabajo", "cliente_nombre", "direccion", "fase", "importe",
        )),
    )
    if not pool:
        return None
    return _faena_por_id(conn, pool[0].get("id")) or pool[0]


def _ultima_por_cliente(conn, tokens):
    if not tokens:
        return None
    hits = []
    for f in _todas_faenas(conn):
        nombre = _norm_txt(f.get("cliente_nombre") or "")
        if nombre and all(t in nombre for t in tokens):
            hits.append(f)
    if not hits:
        return None
    hits.sort(key=lambda x: int(x.get("id") or 0), reverse=True)
    return _faena_por_id(conn, hits[0].get("id")) or hits[0]


def _pide_listado_faenas(pregunta):
    txt = _norm_txt(pregunta)
    return any(k in txt for k in (
        "cuantas", "cuantos", "activas", "terminadas", "listado", "todas las faenas", "que faenas",
        "faenas de", "las faenas de", "de quien", "de que cliente", "quien tiene",
        "cuales son las faenas", "que faena es de",
    ))


def _pide_faenas_de_cliente(pregunta):
    txt = _norm_txt(pregunta)
    return any(k in txt for k in (
        "de quien", "de que cliente", "faenas de", "las faenas de",
        "que faenas", "cuales son las faenas", "quien tiene",
        "que faena es de", "faena de",
    ))


def _pide_detalle_todas(pregunta):
    txt = _norm_txt(pregunta)
    pal = set(txt.split())
    if not (pal & {"datos", "informacion", "ficha", "fichas", "completo", "completa", "completos", "completas"}):
        return False
    return any(k in txt for k in (
        "todas", "todos", "las faenas", "cada faena", "cada una",
    ))


def _mensajes_hilo(historial, pregunta=""):
    actual = _norm_txt(pregunta)
    out = []
    for m in historial or []:
        if not isinstance(m, dict):
            continue
        t = str(m.get("texto") or "").strip()
        if not t:
            continue
        if actual and _norm_txt(t) == actual:
            continue
        out.append(t)
    return out[-16:]


def _ultima_pregunta_usuario(historial, pregunta=""):
    actual = _norm_txt(pregunta)
    for m in reversed(historial or []):
        if not isinstance(m, dict):
            continue
        if str(m.get("rol") or "").lower() not in ("usuario", "user"):
            continue
        t = str(m.get("texto") or "").strip()
        if t and _norm_txt(t) != actual:
            return t
    return ""


def _es_seguimiento(pregunta):
    txt = _norm_txt(pregunta)
    pal = set(txt.split())
    if pal & {
        "esa", "ese", "eso", "esas", "esos", "esta", "este", "estas", "estos",
        "tambien", "igual", "mismo", "misma", "anterior",
        "dicha", "dicho", "dichas", "dichos",
    }:
        return True
    if txt.startswith("y ") or txt.startswith("y las") or txt.startswith("y los") or txt.startswith("y la "):
        return True
    if len(pal) <= 8 and (pal & {
        "nota", "notas", "anotacion", "anotaciones", "foto", "fotos",
        "presupuesto", "presupuestos", "gastos", "datos", "ficha", "tiempos",
        "suma", "resultado", "beneficio",
    }) and not _numeros_pregunta(pregunta):
        return True
    return False


def _es_charla(pregunta):
    txt = _norm_txt(pregunta)
    pal = set(txt.split())
    if not pal:
        return False
    if pal <= {"hola", "buenas", "hey", "hi", "gracias", "vale", "ok", "adios", "hasta", "luego", "buenos", "dias", "tardes", "noches"}:
        return True
    return txt in {"que tal", "como estas", "muy bien", "de nada", "que hay"}


def _pregunta_para_buscar(pregunta, historial):
    if not _es_seguimiento(pregunta):
        return pregunta
    extra = []
    prev = _ultima_pregunta_usuario(historial, pregunta)
    if prev:
        extra.append(prev)
    nums = _numeros_hilo(pregunta, historial)
    if nums:
        extra.append("faenas " + " ".join(nums))
    if not extra:
        return pregunta
    return (pregunta + " " + " ".join(extra)).strip()


def _numeros_hilo(pregunta, historial):
    nums = _numeros_pregunta(pregunta)
    if nums:
        return nums
    actual = _norm_txt(pregunta)
    de_usuario = []
    for m in reversed(historial or []):
        if not isinstance(m, dict):
            continue
        t = str(m.get("texto") or "").strip()
        if not t:
            continue
        if actual and _norm_txt(t) == actual:
            continue
        found = _numeros_pregunta(t)
        if not found:
            continue
        rol = str(m.get("rol") or "").lower()
        if rol in ("usuario", "user"):
            if not de_usuario:
                de_usuario = found
            continue
        return found
    return de_usuario


def _resolver_faena(conn, pregunta, faena_id=None, historial=None):
    busqueda = _pregunta_para_buscar(pregunta, historial)
    tokens = _tokens_busqueda(busqueda)
    for num in _numeros_pregunta(pregunta):
        faena = _buscar_faena_por_numero(conn, num)
        if faena:
            return faena
    if _pide_ultima(busqueda) and tokens:
        ultima = _ultima_por_cliente(conn, tokens)
        if ultima:
            return ultima
    for num in _numeros_hilo(pregunta, historial):
        faena = _buscar_faena_por_numero(conn, num)
        if faena:
            return faena
    if faena_id:
        f = _faena_por_id(conn, faena_id)
        if f:
            return f
    hallada = _mejor_faena_por_tokens(conn, tokens)
    if hallada:
        return hallada
    if getattr(conn, "_backend", "") == "mysql":
        sqlite = None
        try:
            sqlite = get_sqlite_local()
            for num in _numeros_pregunta(pregunta):
                faena = _buscar_faena_por_numero(sqlite, num)
                if faena:
                    return faena
            if _pide_ultima(busqueda) and tokens:
                ultima = _ultima_por_cliente(sqlite, tokens)
                if ultima:
                    return ultima
            for num in _numeros_hilo(pregunta, historial):
                faena = _buscar_faena_por_numero(sqlite, num)
                if faena:
                    return faena
            if faena_id:
                f = _faena_por_id(sqlite, faena_id)
                if f:
                    return f
            return _mejor_faena_por_tokens(sqlite, tokens)
        except Exception as e:
            print("jimmi sqlite faena:", e)
            return None
        finally:
            if sqlite:
                sqlite.close()
    return None


def _numero_consulta(pregunta, historial=None, faena=None):
    nums = _numeros_pregunta(pregunta) or _numeros_hilo(pregunta, historial)
    if nums:
        return nums[0]
    if faena and faena.get("numero"):
        return faena.get("numero")
    return ""


def _anotaciones_de_faena(conn, faena_id, limite=80, numero=""):
    return listar_anotaciones_faena(faena_id, numero or None)[:limite]


def _mezclar_fotos(acc, filas):
    vistos = {
        (str(f.get("origen") or ""), str(f.get("id") or ""), str(f.get("nombre") or "").lower(), str(f.get("fecha") or ""))
        for f in acc
    }
    for fo in filas:
        clave = (str(fo.get("origen") or ""), str(fo.get("id") or ""), str(fo.get("nombre") or "").lower(), str(fo.get("fecha") or ""))
        if clave in vistos:
            continue
        vistos.add(clave)
        acc.append(fo)
    return acc


def _fotos_de_faena(conn, faena, limite=40):
    fid = faena.get("id")
    numero = faena.get("numero") or ""
    acc = list(fotos_junto_a_faena(conn, fid, numero))
    acc = _mezclar_fotos(acc, book_fotos_junto_a_faena(conn, fid, numero))
    if getattr(conn, "_backend", "") == "mysql":
        sqlite = None
        try:
            sqlite = get_sqlite_local()
            acc = _mezclar_fotos(acc, fotos_junto_a_faena(sqlite, None, numero))
            acc = _mezclar_fotos(acc, book_fotos_junto_a_faena(sqlite, None, numero))
        except Exception as e:
            print("jimmi sqlite fotos:", e)
        finally:
            if sqlite:
                sqlite.close()
    return acc[:limite]


def _imagenes_chat(fotos, limite=24):
    out = []
    vistos = set()
    for fo in fotos or []:
        url = str(fo.get("url") or "").strip()
        if not url or url in vistos:
            continue
        vistos.add(url)
        out.append({
            "url": url,
            "nombre": fo.get("nombre") or fo.get("titulo") or "foto",
            "origen": fo.get("origen") or "faena",
            "id": fo.get("id"),
            "faena_id": fo.get("faena_id"),
        })
        if len(out) >= limite:
            break
    return out


def _filas_faena_sql(conn, sql, params):
    try:
        return filas_a_lista(conn.execute(sql, params).fetchall())
    except Exception:
        return []


def _cargar_faena_completa(conn, faena):
    fid = faena.get("id")
    gastos = _filas_faena_sql(
        conn,
        "SELECT tipo, descripcion, cantidad, precio_unitario, total, fecha FROM gastos_faena "
        "WHERE faena_id=? ORDER BY id DESC LIMIT 40",
        (fid,),
    )
    presupuesto = _filas_faena_sql(
        conn,
        "SELECT tipo, descripcion, cantidad, precio_unitario, total FROM presupuestos_faena "
        "WHERE faena_id=? ORDER BY id LIMIT 40",
        (fid,),
    )
    fotos = _fotos_de_faena(conn, faena)
    extracciones = _filas_faena_sql(
        conn,
        "SELECT origen, proveedor, fecha_documento, resumen FROM extracciones_compra "
        "WHERE faena_id=? ORDER BY id DESC LIMIT 10",
        (fid,),
    )
    return {
        "faena": faena,
        "anotaciones": _anotaciones_de_faena(conn, fid, numero=faena.get("numero") or ""),
        "gastos": gastos,
        "presupuesto": presupuesto,
        "tiempos": _tiempos_de_faena(conn, fid),
        "tiempos_resumen": _tiempos_resumen_faena(conn, fid),
        "fotos": fotos,
        "compras": extracciones,
    }


def _linea_importe(item):
    desc = (item.get("descripcion") or "").strip() or "sin descripción"
    cant = item.get("cantidad")
    total = _fmt_precio(item.get("total") if item.get("total") not in (None, "") else None)
    if total == "sin precio":
        total = _fmt_precio(item.get("precio_unitario"))
    extra = f" x {cant}" if cant not in (None, "", 1, 1.0) else ""
    return f"- {desc}{extra}: {total}"


_ETIQUETA_FASE = {
    "medicion": "medición",
    "presupuestada": "presupuestada",
    "aplazada": "aplazada",
    "en_proceso": "en proceso",
    "no_aceptada": "no aceptada",
    "terminada": "terminada",
}


def _etiqueta_estado_faena(f):
    fase = (f.get("fase") or "").strip()
    if fase in _ETIQUETA_FASE:
        return _ETIQUETA_FASE[fase]
    if int(float(f.get("archivada") or 0)):
        return "terminada"
    return _ETIQUETA_FASE.get(fase or "en_proceso", fase or "en proceso")


def _texto_faena_completa(datos):
    f = datos.get("faena") or {}
    num = f.get("numero") or f.get("id") or ""
    estado = _etiqueta_estado_faena(f)
    partes = [
        f"Faena {num}",
        f"- Cliente: {f.get('cliente_nombre') or 'sin cliente'}",
        f"- Teléfono: {f.get('cliente_telefono') or 'sin teléfono'}",
        f"- Dirección: {f.get('direccion') or f.get('cliente_direccion') or 'sin dirección'}",
        f"- Intermediario: {f.get('intermediario_nombre') or 'cliente directo'}",
        f"- Trabajo: {f.get('tipo_trabajo') or 'sin tipo'}",
        f"- Importe: {_fmt_precio(f.get('importe'))}",
        f"- Estado: {estado}",
        f"- Inicio: {f.get('fecha_inicio') or 'sin fecha'}",
    ]
    notas_cli = (f.get("cliente_notas") or "").strip()
    if notas_cli:
        partes.append(f"- Notas del cliente: {notas_cli[:400]}")

    anotaciones = datos.get("anotaciones") or []
    partes.append("Anotaciones:")
    if not anotaciones:
        partes.append("- ninguna")
    else:
        lineas_n = _texto_notas_faena(f, anotaciones).splitlines()[1:]
        partes.extend(lineas_n or ["- ninguna"])

    pres = datos.get("presupuesto") or []
    partes.append("Presupuesto:")
    if not pres:
        partes.append("- sin líneas")
    else:
        partes.extend(_linea_importe(p) for p in pres[:20])
        if len(pres) > 20:
            partes.append(f"- Y {len(pres) - 20} más.")

    gastos = datos.get("gastos") or []
    partes.append("Gastos:")
    if not gastos:
        partes.append("- ninguno")
    else:
        partes.extend(_linea_importe(g) for g in gastos[:20])
        if len(gastos) > 20:
            partes.append(f"- Y {len(gastos) - 20} más.")

    tres = datos.get("tiempos_resumen") or []
    partes.append("Tiempos:")
    if not tres:
        partes.append("- sin tiempos cerrados")
    else:
        for t in tres:
            mins = float(t.get("minutos") or 0)
            partes.append(f"- {t.get('categoria') or 'otro'}: {mins:.0f} min ({mins/60:.1f} h)")

    fotos = datos.get("fotos") or []
    partes.append("Fotos:")
    if not fotos:
        partes.append("- ninguna")
    else:
        for fo in fotos[:15]:
            partes.append(f"- {fo.get('nombre') or 'foto'}")
        if len(fotos) > 15:
            partes.append(f"- Y {len(fotos) - 15} más.")

    compras = datos.get("compras") or []
    if compras:
        partes.append("Compras leídas:")
        for c in compras:
            partes.append(f"- {c.get('origen') or 'ticket'} {c.get('proveedor') or ''} {c.get('resumen') or ''}".strip())

    return "\n".join(partes)


def _texto_notas_faena(faena, anotaciones):
    num = faena.get("numero") or faena.get("id") or ""
    cliente = faena.get("cliente_nombre") or "sin cliente"
    trabajo = faena.get("tipo_trabajo") or "sin tipo"
    if not anotaciones:
        return f"La faena {num} ({cliente}, {trabajo}) no tiene anotaciones."
    lineas = []
    for a in anotaciones:
        tipo = str(a.get("tipo") or "texto").strip().lower()
        contenido = str(a.get("contenido") or a.get("texto") or a.get("nota") or "").strip()
        fecha = str(a.get("fecha") or "").strip()
        pref = f"[{fecha}] " if fecha else ""
        if contenido.startswith("data:") or (tipo in {"foto", "imagen", "image", "photo"} and len(contenido) > 200):
            lineas.append(f"- {pref}foto".strip())
            continue
        if tipo == "archivo" and (not contenido or contenido.startswith("/") or "." in contenido[:40] and " " not in contenido):
            lineas.append(f"- {pref}archivo {contenido[:120]}".strip())
            continue
        if not contenido:
            lineas.append(f"- {pref}({tipo or 'nota vacía'})".strip())
            continue
        lineas.append(f"- {pref}{contenido[:1200]}".strip())
    if not lineas:
        return f"La faena {num} ({cliente}, {trabajo}) no tiene anotaciones de texto."
    return f"Anotaciones de la faena {num} ({cliente}, {trabajo}):\n" + "\n".join(lineas)


def _texto_fotos_faena(faena, fotos):
    num = faena.get("numero") or faena.get("id") or ""
    cliente = faena.get("cliente_nombre") or "sin cliente"
    trabajo = faena.get("tipo_trabajo") or "sin tipo"
    if not fotos:
        return f"La faena {num} ({cliente}, {trabajo}) no tiene fotos."
    lineas = []
    for fo in fotos[:40]:
        nombre = (fo.get("nombre") or fo.get("titulo") or "foto").strip()
        fecha = str(fo.get("fecha") or "").strip()
        pref = f"[{fecha}] " if fecha else ""
        origen = "book" if (fo.get("origen") == "book") else "faena"
        lineas.append(f"- {pref}[{origen}] {nombre}".strip())
    extra = f"\n- Y {len(fotos) - 40} más." if len(fotos) > 40 else ""
    return f"Fotos de la faena {num} ({cliente}, {trabajo}):\n" + "\n".join(lineas) + extra


def _etiquetas_linea(linea):
    tags = []
    rest = (linea or "").lstrip("- ").strip()
    while rest.startswith("["):
        fin = rest.find("]")
        if fin <= 0:
            break
        tags.append(rest[1:fin].strip().lower())
        rest = rest[fin + 1:].lstrip()
    return tags, rest


def _es_correccion(tags):
    return any(t.replace("ó", "o") == "correccion" for t in tags)


def memoria_para_modo(modo):
    modo = normalizar_modo(modo)
    lineas = leer_contexto_detalle().get("lineas") or []
    elegidas = []
    for ln in lineas:
        tags, _cuerpo = _etiquetas_linea(ln)
        if _es_correccion(tags):
            elegidas.append(ln)
            continue
        if modo == "todo":
            if not tags or "todo" in tags or "general" in tags:
                elegidas.append(ln)
        elif modo == "faenas":
            if "faenas" in tags or "trabajos" in tags:
                elegidas.append(ln)
        elif modo == "materiales":
            if "materiales" in tags:
                elegidas.append(ln)
    texto = "\n".join(f"- {ln}" for ln in elegidas)
    return texto[:MAX_MEMORIA_MODO]


def anotar_contexto(nota, modo=None):
    nota = (nota or "").strip()
    if not nota:
        return
    if not nota.startswith("["):
        nota = f"[{normalizar_modo(modo)}] {nota}"
    actual = leer_contexto()
    if nota in actual:
        return
    mezclado = (actual + "\n- " + nota).strip()
    if len(mezclado) > MAX_RESUMEN:
        mezclado = _compactar_resumen(mezclado)
    escribir_contexto(mezclado)


def _pide_cerrar(pregunta):
    txt = _norm_txt(pregunta)
    if txt in {"cerrar", "cierra", "adios"}:
        return True
    return any(k in txt for k in (
        "adios", "hasta luego", "hasta manana",
        "cierra la conversacion", "cerrar conversacion", "cierra el chat", "cerrar el chat",
        "terminamos", "nueva conversacion",
    ))


def _es_pregunta_chat(texto):
    t = (texto or "").strip()
    if t.endswith("?"):
        return True
    txt = _norm_txt(t)
    return txt.startswith((
        "que ", "cual ", "cuales ", "cuanto ", "cuanta ", "cuantos ", "cuantas ",
        "donde ", "quien ", "como ", "dime ", "ensena ", "muestra ", "lista ",
        "hay ", "tiene ", "tienen ",
    ))


def _hechos_usuario(historial):
    hechos = []
    for m in historial or []:
        if not isinstance(m, dict):
            continue
        if str(m.get("rol") or "").lower() not in ("usuario", "user"):
            continue
        t = str(m.get("texto") or "").strip()
        if len(t) < 20:
            continue
        if _es_charla(t) or _es_pregunta_chat(t) or _es_seguimiento(t) or _pide_cerrar(t):
            continue
        if t not in hechos:
            hechos.append(t[:240])
    return hechos[:4]


def _resumen_ia_conversacion(historial, modo):
    from server2 import _peticion_gemini, _gemini_extraer_texto, IA_API_KEY
    if not IA_API_KEY:
        return None
    hilo = []
    for m in (historial or [])[-16:]:
        if not isinstance(m, dict) or not m.get("texto"):
            continue
        hilo.append(f"{m.get('rol') or 'usuario'}: {m.get('texto')}")
    if len(hilo) < 2:
        return None
    raw = _peticion_gemini(
        contents=[{"role": "user", "parts": [{"text": "\n".join(hilo)[:6000]}]}],
        system_instruction=(
            "Eres Jimmi. Del chat extrae SOLO hechos nuevos para recordar "
            "(precios, preferencias, correcciones, datos del cliente o faena que el usuario enseñe). "
            "No copies consultas ni listados de la app. "
            'JSON: {"util": true o false, "hechos": ["..."], "modo": "faenas" o "materiales" o "todo"}. '
            "Si no hay nada que aprender, util false y hechos vacío."
        ),
        response_mime_type="application/json",
        max_tokens=400,
        temperature=0.1,
        timeout=40,
    )
    texto = (_gemini_extraer_texto(raw) or "").strip()
    parsed = extraer_ticket_de_texto(texto) if texto else None
    if not isinstance(parsed, dict):
        try:
            parsed = json.loads(texto)
        except Exception:
            parsed = None
    if not isinstance(parsed, dict):
        return None
    return parsed


def cerrar_conversacion(historial, modo="todo"):
    """Al cerrar el chat: resume solo si hay algo útil y lo guarda en la memoria de Jimmi."""
    modo = normalizar_modo(modo)
    msgs = [
        m for m in (historial or [])
        if isinstance(m, dict) and str(m.get("texto") or "").strip()
    ]
    if len(msgs) < 2:
        return {"util": False, "resumen": "", "guardado": False}
    hechos = []
    modo_nota = modo
    try:
        parsed = _resumen_ia_conversacion(historial, modo)
        if isinstance(parsed, dict):
            if parsed.get("util") is False:
                return {"util": False, "resumen": "", "guardado": False}
            raw_hechos = parsed.get("hechos") or []
            if isinstance(raw_hechos, str):
                raw_hechos = [raw_hechos]
            for h in raw_hechos:
                t = str(h or "").strip()
                if t and t.lower() not in {"nada", "ninguno", "ninguna"}:
                    hechos.append(t[:240])
            if parsed.get("modo") in ("faenas", "materiales", "todo"):
                modo_nota = parsed.get("modo")
    except Exception as e:
        print("jimmi cierre ia:", e)
    if not hechos:
        hechos = _hechos_usuario(historial)
    if not hechos:
        return {"util": False, "resumen": "", "guardado": False}
    for h in hechos:
        anotar_contexto(h, modo=modo_nota)
    resumen = "; ".join(hechos)
    return {"util": True, "resumen": resumen[:500], "guardado": True}


def _compactar_resumen(texto):
    try:
        from server2 import _peticion_gemini, IA_API_KEY
        if not IA_API_KEY:
            return texto[-MAX_RESUMEN:]
        raw = _peticion_gemini(
            contents=[{"role": "user", "parts": [{"text": "Resume en español, viñetas cortas, sin inventar:\n" + texto}]}],
            system_instruction="Eres Jimmi, secretario de carpintería. Resume solo hechos útiles.",
            max_tokens=800,
            temperature=0.1,
        )
        from server2 import _gemini_extraer_texto
        compacto = (_gemini_extraer_texto(raw) or "").strip()
        return compacto[:MAX_RESUMEN] if compacto else texto[-MAX_RESUMEN:]
    except Exception:
        return texto[-MAX_RESUMEN:]


def _normalizar(texto):
    t = (texto or "").lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ü", "u"), ("ñ", "n")):
        t = t.replace(a, b)
    return " ".join(t.split())


def cruzar_articulos(articulos):
    conn = get_connection()
    try:
        mats = filas_a_lista(conn.execute("SELECT id, nombre, unidad, categoria FROM materiales").fetchall())
        precios = filas_a_lista(conn.execute(
            "SELECT material_id, proveedor, precio_unitario FROM precios"
        ).fetchall())
        por_mat = {}
        for p in precios:
            por_mat.setdefault(p.get("material_id"), []).append(p)
        idx = {_normalizar(m.get("nombre")): m for m in mats if m.get("nombre")}
        resultado = []
        for art in articulos or []:
            if not isinstance(art, dict):
                continue
            nombre = str(art.get("nombre") or "").strip()
            if not nombre:
                continue
            match = idx.get(_normalizar(nombre))
            precio_ticket = art.get("precio_unitario")
            try:
                precio_ticket = float(str(precio_ticket).replace(",", ".") or 0)
            except Exception:
                precio_ticket = 0
            item = dict(art)
            item["nombre"] = nombre
            if not match:
                item["accion_almacen"] = "crear"
                item["material_id"] = None
                item["precio_almacen"] = None
                item["nota_almacen"] = "No está en el almacén"
            else:
                item["material_id"] = match.get("id")
                item["accion_almacen"] = "mantener"
                item["nota_almacen"] = "Ya está en el almacén"
                propios = por_mat.get(match.get("id")) or []
                if propios:
                    mejor = min(propios, key=lambda x: float(x.get("precio_unitario") or 0) or 999999)
                    item["precio_almacen"] = mejor.get("precio_unitario")
                    item["proveedor_almacen"] = mejor.get("proveedor")
                    try:
                        pa = float(mejor.get("precio_unitario") or 0)
                    except Exception:
                        pa = 0
                    if precio_ticket and pa and abs(precio_ticket - pa) >= 0.01:
                        item["accion_almacen"] = "actualizar_precio"
                        item["nota_almacen"] = f"Tu precio: {pa:.2f} €. Ticket: {precio_ticket:.2f} €"
                unid = str(art.get("unidad") or "").strip()
                if unid and unid != str(match.get("unidad") or ""):
                    item["accion_almacen"] = "actualizar_datos"
                    item["nota_almacen"] = (item.get("nota_almacen") or "") + f" Unidad almacén: {match.get('unidad')}"
            resultado.append(item)
        return resultado
    finally:
        conn.close()


def _faenas_activas(conn, limite):
    try:
        return filas_a_lista(conn.execute(
            """SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.direccion, f.archivada, f.fase,
                      c.nombre AS cliente_nombre
               FROM faenas f LEFT JOIN clientes c ON f.cliente_id=c.id
               WHERE f.archivada=0
                 AND COALESCE(f.fase,'') NOT IN ('terminada','no_aceptada')
               ORDER BY f.id DESC LIMIT ?""",
            (limite,),
        ).fetchall())
    except Exception:
        return filas_a_lista(conn.execute(
            """SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.direccion, f.archivada,
                      c.nombre AS cliente_nombre
               FROM faenas f LEFT JOIN clientes c ON f.cliente_id=c.id
               WHERE f.archivada=0 ORDER BY f.id DESC LIMIT ?""",
            (limite,),
        ).fetchall())


def _faenas_terminadas(conn, limite):
    try:
        return filas_a_lista(conn.execute(
            """SELECT f.id, f.numero, f.tipo_trabajo, f.importe, f.fase, f.archivada,
                      c.nombre AS cliente_nombre
               FROM faenas f LEFT JOIN clientes c ON f.cliente_id=c.id
               WHERE f.archivada=1 OR f.fase IN ('terminada','no_aceptada')
               ORDER BY f.id DESC LIMIT ?""",
            (limite,),
        ).fetchall())
    except Exception:
        return filas_a_lista(conn.execute(
            """SELECT f.id, f.numero, f.tipo_trabajo, f.importe,
                      c.nombre AS cliente_nombre
               FROM faenas f LEFT JOIN clientes c ON f.cliente_id=c.id
               WHERE f.archivada=1 ORDER BY f.id DESC LIMIT ?""",
            (limite,),
        ).fetchall())


def snapshot_negocio(faena_id=None, modo="todo", pregunta=None, historial=None, ligero=False):
    modo = normalizar_modo(modo)
    incluir_faenas = modo in ("todo", "faenas")
    incluir_mats = modo in ("todo", "materiales")
    # Consultas rápidas / jobs Cursor: menos filas y menos scans.
    if ligero:
        lim_act = 12 if modo == "todo" else 20
        lim_ter = 8 if modo == "todo" else 15
        lim_mat = 20 if modo == "todo" else 30
        scan_mult = 2
        lim_extra = 6
        lim_ref = 6
        lim_tiempos = 15
        max_completas = 1
    else:
        lim_act = 25 if modo == "todo" else 40
        lim_ter = 20 if modo == "todo" else 40
        lim_mat = 40 if modo == "todo" else 60
        scan_mult = 1
        lim_extra = 15
        lim_ref = 15
        lim_tiempos = 40
        max_completas = 3
    tokens = _tokens_busqueda(pregunta or "")
    conn = get_connection()
    try:
        scan_f = (200 if ligero else 400) if tokens else lim_act
        scan_t = (200 if ligero else 400) if tokens else lim_ter
        if not tokens and ligero:
            scan_f = lim_act * scan_mult
            scan_t = lim_ter * scan_mult
        faenas = _faenas_activas(conn, scan_f) if incluir_faenas else []
        terminadas = _faenas_terminadas(conn, scan_t) if incluir_faenas else []
        if tokens and incluir_faenas:
            def _txt_faena(f):
                return " ".join(str(f.get(k) or "") for k in (
                    "numero", "tipo_trabajo", "cliente_nombre", "direccion", "fase", "importe",
                ))
            faenas = _filtra_por_tokens(faenas, tokens, _txt_faena)[:lim_act]
            terminadas = _filtra_por_tokens(terminadas, tokens, _txt_faena)[:lim_ter]
        else:
            faenas = faenas[:lim_act]
            terminadas = terminadas[:lim_ter]
        mats = []
        if incluir_mats:
            sql_mat = (
                "SELECT m.id, m.nombre, m.unidad, m.categoria, m.definicion, p.proveedor, p.precio_unitario, p.fecha_actualizacion "
                "FROM materiales m LEFT JOIN precios p ON p.material_id=m.id "
                "ORDER BY m.nombre"
            )
            if tokens:
                mats = filas_a_lista(conn.execute(sql_mat).fetchall())
                mats = _filtra_por_tokens(
                    mats,
                    tokens,
                    lambda m: " ".join(str(m.get(k) or "") for k in (
                        "nombre", "categoria", "definicion", "proveedor",
                    )),
                )[:lim_mat]
            else:
                mats = filas_a_lista(conn.execute(sql_mat + " LIMIT ?", (lim_mat,)).fetchall())
        extra = {}
        faenas_completas = []
        if incluir_faenas:
            ids_detalle = []
            if faena_id:
                ids_detalle.append(faena_id)
            for num in _numeros_hilo(pregunta or "", historial):
                fnum = _buscar_faena_por_numero(conn, num)
                if fnum and fnum.get("id") and fnum.get("id") not in ids_detalle:
                    ids_detalle.append(fnum.get("id"))
            resuelta = _resolver_faena(conn, pregunta or "", faena_id, historial=historial)
            if resuelta and resuelta.get("id") and resuelta.get("id") not in ids_detalle:
                ids_detalle.append(resuelta.get("id"))
            for fid in ids_detalle[:max_completas]:
                fila_id = conn.execute(_sql_faena_campos() + " WHERE f.id=?", (fid,)).fetchone()
                if not fila_id:
                    continue
                completo = _cargar_faena_completa(conn, fila_a_dict(fila_id))
                faenas_completas.append({
                    "faena": completo.get("faena"),
                    "anotaciones": [
                        {
                            "tipo": a.get("tipo"),
                            "fecha": a.get("fecha"),
                            "contenido": (a.get("contenido") or "")[:500],
                        }
                        for a in (completo.get("anotaciones") or [])
                        if not str(a.get("contenido") or "").startswith("data:")
                    ],
                    "presupuesto": completo.get("presupuesto") or [],
                    "gastos": completo.get("gastos") or [],
                    "tiempos": completo.get("tiempos") or [],
                    "tiempos_resumen": completo.get("tiempos_resumen") or [],
                    "fotos": completo.get("fotos") or [],
                    "compras": completo.get("compras") or [],
                })
            if faenas_completas:
                extra = faenas_completas[0]
        return {
            "modo": modo,
            "faenas": faenas,
            "faenas_terminadas": terminadas,
            "materiales": mats,
            "extracciones_compra": _extracciones_snapshot(conn, lim_extra) if incluir_mats or incluir_faenas else [],
            "referencias_faena": _referencias_snapshot(conn, lim_ref) if incluir_faenas else [],
            "tiempos_resumen": _tiempos_resumen(conn, lim_tiempos) if incluir_faenas else [],
            "faena_detalle": extra,
            "faenas_completas": faenas_completas,
        }
    finally:
        conn.close()


def _pide_gestion(pregunta):
    """Detecta peticiones de gestionar/cambiar datos (no solo consultar)."""
    t = _norm_txt(pregunta or "")
    if not t:
        return False
    verbos = (
        "anade", "añade", "añadir", "agrega", "agregar", "crea", "crear", "guarda", "guardar",
        "apunta", "apuntar", "registra", "registrar", "edita", "editar", "modifica", "modificar",
        "cambia", "cambiar", "pon", "poner", "borra", "borrar", "elimina", "eliminar",
        "actualiza", "actualizar", "aplica", "aplicar", "sube", "subir", "marca", "marcar",
        "cobrale", "cobrar", "anota gasto", "añade gasto", "añade cobro", "añade partida",
        "linea de presupuesto", "línea de presupuesto",
    )
    return any(v in t for v in verbos)


def _extracciones_snapshot(conn, limite):
    try:
        filas = filas_a_lista(conn.execute(
            "SELECT id, origen, proveedor, fecha_documento, faena_id, resumen, datos_json, fecha "
            "FROM extracciones_compra ORDER BY id DESC LIMIT ?",
            (limite,),
        ).fetchall())
    except Exception:
        return []
    out = []
    for f in filas:
        datos = {}
        raw = f.get("datos_json") or ""
        if isinstance(raw, str) and raw.strip():
            try:
                datos = json.loads(raw)
            except Exception:
                datos = {}
        arts = datos.get("articulos") if isinstance(datos, dict) else []
        if not isinstance(arts, list):
            arts = []
        out.append({
            "id": f.get("id"),
            "origen": f.get("origen"),
            "proveedor": f.get("proveedor"),
            "fecha_documento": f.get("fecha_documento"),
            "faena_id": f.get("faena_id"),
            "resumen": (f.get("resumen") or "")[:400],
            "articulos": arts[:20],
        })
    return out


def _referencias_snapshot(conn, limite):
    try:
        return filas_a_lista(conn.execute(
            "SELECT faena_id, numero, tipo_trabajo, resumen FROM referencias_faena ORDER BY id DESC LIMIT ?",
            (limite,),
        ).fetchall())
    except Exception:
        return []


def _tiempos_resumen(conn, limite):
    try:
        return filas_a_lista(conn.execute(
            """SELECT t.faena_id, f.numero AS faena_numero, t.categoria, SUM(t.minutos) AS minutos
               FROM tiempos_faena t LEFT JOIN faenas f ON f.id=t.faena_id
               WHERE COALESCE(t.fin,'')<>''
               GROUP BY t.faena_id, f.numero, t.categoria
               ORDER BY minutos DESC LIMIT ?""",
            (limite,),
        ).fetchall())
    except Exception:
        return []


def _tiempos_de_faena(conn, faena_id):
    try:
        return filas_a_lista(conn.execute(
            "SELECT categoria, inicio, fin, minutos FROM tiempos_faena WHERE faena_id=? ORDER BY id DESC LIMIT 40",
            (faena_id,),
        ).fetchall())
    except Exception:
        return []


def guardar_extraccion_compra(origen, data, faena_id=None, nombre_archivo=""):
    data = data if isinstance(data, dict) else {}
    articulos = data.get("articulos") or data.get("materiales") or []
    if not isinstance(articulos, list) or not articulos:
        return None
    data = dict(data)
    data["articulos"] = articulos
    proveedor = str(data.get("proveedor") or "").strip()
    fecha_doc = str(data.get("fecha") or data.get("fecha_documento") or "").strip()
    nombres = [str(a.get("nombre") or "").strip() for a in articulos if isinstance(a, dict)]
    nombres = [n for n in nombres if n][:6]
    resumen = f"{proveedor or 'compra'} {fecha_doc}. " + ", ".join(nombres)
    resumen = resumen.strip()[:500]
    fid = 0
    try:
        fid = int(faena_id or 0)
    except Exception:
        fid = 0
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO extracciones_compra
               (origen, nombre_archivo, proveedor, fecha_documento, faena_id, resumen, datos_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                (origen or "ticket").strip().lower(),
                (nombre_archivo or data.get("nombre_documento") or "")[:255],
                proveedor[:255],
                fecha_doc[:32],
                fid,
                resumen,
                json.dumps(data, ensure_ascii=False),
            ),
        )
        conn.commit()
        return resumen
    except Exception:
        return None
    finally:
        conn.close()


def extraer_ticket_de_texto(texto):
    if not texto:
        return None
    import re
    candidatos = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", texto, re.S | re.I)
    if "{" in texto and "}" in texto:
        candidatos.append(texto[texto.find("{"):texto.rfind("}") + 1])
    for c in candidatos:
        try:
            data = json.loads(c)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        arts = data.get("articulos") or data.get("materiales")
        if isinstance(arts, list) and any(isinstance(a, dict) and a.get("nombre") for a in arts):
            data["articulos"] = arts
            return data
    return None


def texto_sin_json_ticket(texto, ticket):
    if not texto or not ticket:
        return texto or ""
    import re
    limpio = re.sub(r"```(?:json)?\s*\{.*?\}\s*```", "", texto, flags=re.S | re.I).strip()
    return limpio or texto


def extraer_referencia_faena(faena_id):
    conn = get_connection()
    faena = None
    resumen = ""
    try:
        fila = conn.execute(
            """SELECT f.id, f.numero, f.tipo_trabajo, f.importe, c.nombre AS cliente_nombre
               FROM faenas f LEFT JOIN clientes c ON f.cliente_id=c.id WHERE f.id=?""",
            (faena_id,),
        ).fetchone()
        if not fila:
            return
        faena = fila_a_dict(fila)
        try:
            pres = filas_a_lista(conn.execute(
                "SELECT descripcion, cantidad, precio_unitario, total, bloque, incluido FROM presupuestos_faena WHERE faena_id=?",
                (faena_id,),
            ).fetchall())
        except Exception:
            pres = filas_a_lista(conn.execute(
                "SELECT descripcion, cantidad, precio_unitario, total FROM presupuestos_faena WHERE faena_id=? LIMIT 40",
                (faena_id,),
            ).fetchall())
        pres = [p for p in pres if _partida_incluida_ref(p)][:80]
        vistos = []
        for p in pres:
            n = str(p.get("bloque") or "").strip() or "General"
            if n not in vistos:
                vistos.append(n)
        gastos = filas_a_lista(conn.execute(
            "SELECT descripcion, cantidad, precio_unitario, total FROM gastos_faena WHERE faena_id=? LIMIT 40",
            (faena_id,),
        ).fetchall())
        tiempos = _tiempos_resumen_faena(conn, faena_id)
        datos = {
            "numero": faena.get("numero"),
            "tipo_trabajo": faena.get("tipo_trabajo"),
            "cliente": faena.get("cliente_nombre"),
            "importe": faena.get("importe"),
            "presupuesto": pres,
            "bloques_aceptados": vistos,
            "gastos": gastos,
            "tiempos": tiempos,
        }
        resumen = _resumen_heuristico_faena(datos)
        try:
            from server2 import _peticion_gemini, _gemini_extraer_texto, IA_API_KEY
            if IA_API_KEY:
                raw = _peticion_gemini(
                    contents=[{"role": "user", "parts": [{"text": json.dumps(datos, ensure_ascii=False)[:6000]}]}],
                    system_instruction=(
                        "Resume en español una faena de carpintería para futuros presupuestos. "
                        "JSON compacto: tipo_trabajo, materiales_tipicos, precios_pagados, horas_por_categoria, notas. "
                        "Sin IVA. No inventes."
                    ),
                    response_mime_type="application/json",
                    max_tokens=600,
                    temperature=0.1,
                    timeout=40,
                )
                parsed = extraer_ticket_de_texto(_gemini_extraer_texto(raw) or "") or {}
                if isinstance(parsed, dict) and parsed:
                    datos["ia"] = parsed
                    if parsed.get("notas"):
                        resumen = str(parsed.get("notas") or resumen)[:800]
                    elif parsed.get("tipo_trabajo"):
                        resumen = (str(parsed.get("tipo_trabajo")) + ". " + resumen)[:800]
        except Exception:
            pass
        conn.execute(
            """INSERT INTO referencias_faena (faena_id, numero, tipo_trabajo, resumen, datos_json)
               VALUES (?, ?, ?, ?, ?)""",
            (
                faena_id,
                str(faena.get("numero") or ""),
                str(faena.get("tipo_trabajo") or ""),
                resumen[:2000],
                json.dumps(datos, ensure_ascii=False),
            ),
        )
        conn.commit()
    except Exception:
        return
    finally:
        conn.close()
    if faena:
        anotar_contexto(
            f"[faenas] Archivada {faena.get('numero') or faena_id}: {resumen[:220]}",
            modo="faenas",
        )


def _tiempos_resumen_faena(conn, faena_id):
    try:
        return filas_a_lista(conn.execute(
            "SELECT categoria, SUM(minutos) AS minutos FROM tiempos_faena WHERE faena_id=? AND COALESCE(fin,'')<>'' GROUP BY categoria",
            (faena_id,),
        ).fetchall())
    except Exception:
        return []


def _partida_incluida_ref(fila):
    v = fila.get("incluido") if isinstance(fila, dict) else None
    if v is None or v == "":
        return True
    try:
        return int(v) != 0
    except (TypeError, ValueError):
        return True


def _resumen_heuristico_faena(datos):
    tipo = datos.get("tipo_trabajo") or "faena"
    imp = datos.get("importe") or 0
    mats = []
    for g in (datos.get("gastos") or [])[:8]:
        n = str(g.get("descripcion") or "").strip()
        if n:
            mats.append(n)
    horas = []
    for t in datos.get("tiempos") or []:
        horas.append(f"{t.get('categoria')}: {round(float(t.get('minutos') or 0)/60, 1)} h")
    partes = [str(tipo), f"cobrado {imp} €"]
    bloques = datos.get("bloques_aceptados") or []
    if bloques:
        partes.append("presupuestos " + ", ".join(bloques[:8]))
    if mats:
        partes.append("materiales " + ", ".join(mats[:5]))
    if horas:
        partes.append("; ".join(horas))
    return ". ".join(partes)[:800]


def _estado_faena_pregunta(pregunta):
    txt = _norm_txt(pregunta)
    if any(k in txt for k in ("no aceptad", "noaceptad")):
        return "terminadas"
    if any(k in txt for k in ("terminad", "archivad")):
        return "terminadas"
    if any(k in txt for k in ("aplazad", "activ", "abierta", "en curso", "pendient", "presupuestad", "medicion", "medición")):
        return "activas"
    return "todas"


def _num_eur(valor):
    try:
        return round(float(valor or 0), 2)
    except Exception:
        return 0.0


def _pide_resultado_economico(pregunta):
    q = _norm_txt(pregunta)
    if not q:
        return False
    hay_pres = any(k in q for k in ("presupuesto", "presupuestos", "importe", "cobrar"))
    hay_gasto = any(k in q for k in ("gasto", "gastos", "coste", "costes"))
    hay_res = any(k in q for k in (
        "resultado", "beneficio", "ganancia", "margen",
        "resta", "restar", "restamos", "sumamos", "suma", "sumar", "sume",
    ))
    hay_faena = "faena" in q or "faenas" in q
    return (hay_pres and hay_gasto) or (hay_res and (hay_pres or hay_gasto or hay_faena)) or (
        hay_pres and (hay_faena or _es_seguimiento(pregunta))
    ) or (hay_res and _es_seguimiento(pregunta))


def _presupuesto_y_gastos_faena(conn, faena):
    fid = faena.get("id")
    pres = 0.0
    try:
        row = conn.execute(
            "SELECT SUM(total) AS t FROM presupuestos_faena WHERE faena_id=?",
            (fid,),
        ).fetchone()
        pres = _num_eur(row["t"] if isinstance(row, dict) else (row[0] if row else 0))
    except Exception:
        pres = 0.0
    if pres <= 0:
        try:
            row = conn.execute(
                "SELECT SUM(total) AS t FROM gastos_faena WHERE faena_id=? AND LOWER(COALESCE(tipo,''))='presupuesto'",
                (fid,),
            ).fetchone()
            pres = _num_eur(row["t"] if isinstance(row, dict) else (row[0] if row else 0))
        except Exception:
            pass
    if pres <= 0:
        pres = _num_eur(faena.get("importe"))
    gast = 0.0
    try:
        row = conn.execute(
            "SELECT SUM(total) AS t FROM gastos_faena WHERE faena_id=? AND LOWER(COALESCE(tipo,''))<>'presupuesto'",
            (fid,),
        ).fetchone()
        gast = _num_eur(row["t"] if isinstance(row, dict) else (row[0] if row else 0))
    except Exception:
        gast = 0.0
    return pres, gast


def _faenas_por_numeros(conn, numeros):
    pool = []
    vistos = set()
    for num in numeros or []:
        f = _buscar_faena_por_numero(conn, num)
        if not f:
            continue
        fid = f.get("id")
        if fid in vistos:
            continue
        vistos.add(fid)
        pool.append(f)
    return pool


def _texto_resultado_economico(conn, pregunta, historial=None):
    pool = _faenas_por_numeros(conn, _numeros_hilo(pregunta or "", historial))
    if not pool:
        busqueda = _pregunta_para_buscar(pregunta, historial)
        tokens = _tokens_busqueda(busqueda)
        todos = _todas_faenas(conn) or (_faenas_activas(conn, 500) + _faenas_terminadas(conn, 500))
        if tokens:
            filtrado = _filtra_por_tokens(
                todos,
                tokens,
                lambda f: " ".join(str(f.get(k) or "") for k in (
                    "numero", "tipo_trabajo", "cliente_nombre", "direccion",
                )),
            )
            nombres = sorted({
                (f.get("cliente_nombre") or "").strip()
                for f in filtrado
                if (f.get("cliente_nombre") or "").strip()
            })
            if len(nombres) == 1:
                cli = nombres[0]
                pool = [
                    f for f in todos
                    if (f.get("cliente_nombre") or "").strip() == cli
                ]
            else:
                pool = filtrado
    nombres = sorted({(f.get("cliente_nombre") or "").strip() for f in pool if (f.get("cliente_nombre") or "").strip()})
    cliente = nombres[0] if len(nombres) == 1 else ("esas faenas" if pool else "ese cliente")
    lineas = []
    suma_p = 0.0
    suma_g = 0.0
    for f in pool[:40]:
        fila = _faena_por_id(conn, f.get("id")) or f
        p, g = _presupuesto_y_gastos_faena(conn, fila)
        r = round(p - g, 2)
        suma_p += p
        suma_g += g
        lineas.append(
            f"- {f.get('numero') or f.get('id')} · {f.get('tipo_trabajo') or 'sin tipo'}: "
            f"presupuesto {p:.2f} €, gastos {g:.2f} €, resultado {r:.2f} €"
        )
    if not lineas:
        return "No encuentro faenas de ese cliente para sumar presupuestos y gastos."
    return (
        f"Resultado de las faenas de {cliente}:\n\n"
        + "\n".join(lineas)
        + f"\n\nSuma de presupuestos: {suma_p:.2f} €"
        + f"\nSuma de gastos: {suma_g:.2f} €"
        + f"\nResultado (presupuestos menos gastos): {round(suma_p - suma_g, 2):.2f} €"
        + "\n\nEl presupuesto es lo presupuestado al cliente. Los gastos son los costes de fabricación."
    )


def _fmt_precio(valor):
    try:
        n = float(valor or 0)
    except Exception:
        n = 0.0
    if n <= 0:
        return "sin precio"
    return f"{n:.2f} EUR"


def _texto_materiales(filas, tokens, limite=15):
    agrupados = {}
    orden = []
    for f in filas:
        nombre = (f.get("nombre") or "Sin nombre").strip() or "Sin nombre"
        if nombre not in agrupados:
            agrupados[nombre] = {
                "categoria": f.get("categoria") or "",
                "precios": [],
            }
            orden.append(nombre)
        if f.get("precio_unitario") is not None:
            unid = str(f.get("unidad") or "").strip()
            sufijo = " €/m²" if unid.lower().replace("²", "2") == "m2" else (f" €/{unid}" if unid else " €")
            agrupados[nombre]["precios"].append(
                f"{(f.get('proveedor') or 'sin proveedor')}: {_fmt_precio(f.get('precio_unitario'))}{sufijo}"
            )
    n = len(orden)
    q = " ".join(tokens) if tokens else "el catálogo"
    if n == 0:
        return f"No hay materiales que coincidan con «{q}»."
    lineas = []
    for nombre in orden[:limite]:
        info = agrupados[nombre]
        detalle = ", ".join(info["precios"]) or "sin precio registrado"
        cat = info["categoria"] or "Sin categoría"
        lineas.append(f"- {nombre} | {cat} | {detalle}")
    extra = "" if n <= limite else f"\nY {n - limite} más."
    return f"Hay {n} material(es) que coinciden con «{q}»:\n" + "\n".join(lineas) + extra


def _texto_faenas(filas, tokens, etiqueta, limite=12, agrupar_cliente=False):
    n = len(filas)
    q = " ".join(tokens) if tokens else etiqueta
    if n == 0:
        return f"No hay faenas {etiqueta} que coincidan con «{q}»." if tokens else f"No hay faenas {etiqueta}."
    if agrupar_cliente:
        grupos = []
        vistos = {}
        for f in filas:
            cli = (f.get("cliente_nombre") or "Sin cliente").strip() or "Sin cliente"
            if cli not in vistos:
                vistos[cli] = []
                grupos.append(cli)
            vistos[cli].append(f)
        lineas = []
        for cli in grupos:
            lineas.append(f"{cli}:")
            for f in vistos[cli]:
                lineas.append(
                    f"  - {f.get('numero') or f.get('id') or ''} · "
                    f"{f.get('tipo_trabajo') or 'Sin trabajo'}"
                )
        cab = f"Faenas por cliente ({n}):"
        return cab + "\n" + "\n".join(lineas)
    lineas = []
    for f in filas[:limite]:
        lineas.append(
            f"- {f.get('numero') or f.get('id') or ''} | "
            f"{f.get('cliente_nombre') or 'Sin cliente'} | "
            f"{f.get('tipo_trabajo') or 'Sin trabajo'} | "
            f"{_fmt_precio(f.get('importe'))}"
        )
    extra = "" if n <= limite else f"\nY {n - limite} más."
    cab = f"Hay {n} faena(s) {etiqueta}"
    if tokens:
        cab += f" que coinciden con «{' '.join(tokens)}»"
    return cab + ":\n" + "\n".join(lineas) + extra


def _respuesta_local_datos(pregunta, modo="todo", faena_id=None, historial=None):
    modo = normalizar_modo(modo)
    tokens = _tokens_busqueda(pregunta)
    quiere_m = _huele_materiales(pregunta, modo)
    quiere_f = _huele_faenas(pregunta, modo)
    guardar_nota = _pide_guardar_nota(pregunta)
    if _numeros_pregunta(pregunta) or _pide_ficha(pregunta) or _pide_ultima(pregunta) or guardar_nota:
        quiere_f = True
    if _pide_resultado_economico(pregunta):
        quiere_f = True
    if modo == "faenas":
        quiere_m = False
    if not quiere_m and not quiere_f:
        return None

    tarea_guardar = None
    anotacion_guardada = None
    imagenes_out = None
    conn = get_connection()
    try:
        texto_m = ""
        texto_f = ""
        if quiere_m and not guardar_nota:
            mats = filas_a_lista(conn.execute(
                "SELECT m.id, m.nombre, m.unidad, m.categoria, m.definicion, p.proveedor, p.precio_unitario "
                "FROM materiales m LEFT JOIN precios p ON p.material_id=m.id "
                "ORDER BY m.nombre"
            ).fetchall())
            if tokens:
                mats = _filtra_por_tokens(
                    mats,
                    tokens,
                    lambda m: " ".join(str(m.get(k) or "") for k in (
                        "nombre", "categoria", "definicion", "proveedor",
                    )),
                )
            texto_m = _texto_materiales(mats, tokens)
        if quiere_f:
            concreta = None
            if _pide_resultado_economico(pregunta) and not guardar_nota:
                texto_f = _texto_resultado_economico(conn, pregunta, historial)
            if not texto_f:
              if guardar_nota:
                concreta = _resolver_faena_para_guardar(conn, pregunta, faena_id, historial=historial)
              else:
                concreta = _resolver_faena(conn, pregunta, faena_id, historial=historial)
            detalle_todas = _pide_detalle_todas(pregunta) and not guardar_nota
            listado = _pide_listado_faenas(pregunta) and not detalle_todas and not guardar_nota
            if (_pide_notas(pregunta) or _pide_solo_fotos(pregunta)) and not guardar_nota:
                listado = False
            if _pide_faenas_de_cliente(pregunta) and not guardar_nota:
                listado = True
            if guardar_nota:
                contenido = _texto_a_guardar(pregunta, historial)
                if not concreta:
                    texto_f = "¿En qué faena o de qué cliente guardo la anotación?"
                elif not contenido:
                    texto_f = (
                        f"Dime el texto de la anotación para guardarla en la faena "
                        f"{concreta.get('numero') or concreta.get('id')}."
                    )
                else:
                    tarea_guardar = {
                        "id": concreta.get("id"),
                        "numero": concreta.get("numero") or "",
                        "cliente": concreta.get("cliente_nombre") or "",
                        "contenido": contenido,
                    }
            elif detalle_todas:
                estado = _estado_faena_pregunta(pregunta)
                activas = _faenas_activas(conn, 500)
                terminadas = _faenas_terminadas(conn, 500)
                if estado == "activas":
                    pool = activas
                elif estado == "terminadas":
                    pool = terminadas
                else:
                    pool = _todas_faenas(conn) or (activas + terminadas)
                if tokens:
                    filtrado = _filtra_por_tokens(
                        pool,
                        tokens,
                        lambda f: " ".join(str(f.get(k) or "") for k in (
                            "numero", "tipo_trabajo", "cliente_nombre", "direccion", "fase", "importe",
                        )),
                    )
                    if filtrado:
                        pool = filtrado
                limite = 8
                bloques = []
                for f in pool[:limite]:
                    fila = _faena_por_id(conn, f.get("id")) or f
                    bloques.append(_texto_faena_completa(_cargar_faena_completa(conn, fila)))
                if not bloques:
                    texto_f = "No encuentro faenas para listar con todos los datos."
                else:
                    extra = f"\n\nY {len(pool) - limite} faenas más." if len(pool) > limite else ""
                    texto_f = "\n\n".join(bloques) + extra
            elif _pide_solo_fotos(pregunta) and not _pide_notas(pregunta) and not detalle_todas:
                numero = _numero_consulta(pregunta, historial, concreta)
                fid = concreta.get("id") if concreta else None
                if numero or fid:
                    faena_txt = concreta or {"numero": numero or fid}
                    fotos = _fotos_de_faena(conn, faena_txt)
                    if not concreta and not fotos and numero:
                        texto_f = f"No encuentro la faena {numero}."
                    else:
                        texto_f = _texto_fotos_faena(faena_txt, fotos)
                        imagenes_out = _imagenes_chat(fotos)
                else:
                    texto_f = "Dime el número de la faena y te digo las fotos."
            elif _pide_notas(pregunta) and not detalle_todas:
                numero = _numero_consulta(pregunta, historial, concreta)
                fid = concreta.get("id") if concreta else None
                if numero or fid:
                    notas = listar_anotaciones_faena(fid, numero or None)
                    if not concreta and not notas and numero:
                        texto_f = f"No encuentro la faena {numero}."
                    else:
                        texto_f = _texto_notas_faena(concreta or {"numero": numero or fid}, notas)
                else:
                    texto_f = "Dime el número de la faena y te leo las anotaciones."
            elif concreta and not listado:
                texto_f = _texto_faena_completa(_cargar_faena_completa(conn, concreta))
            elif not concreta and (_pide_ficha(pregunta) or _numeros_pregunta(pregunta) or _pide_ultima(pregunta)) and not listado:
                if _numeros_pregunta(pregunta):
                    texto_f = f"No encuentro la faena {_numeros_pregunta(pregunta)[0]}."
                else:
                    texto_f = "Dime el número de la faena o el nombre del cliente y te paso todos los datos."
            if not texto_f and not tarea_guardar:
                estado = _estado_faena_pregunta(pregunta)
                activas = _faenas_activas(conn, 500)
                terminadas = _faenas_terminadas(conn, 500)
                if estado == "activas":
                    pool, etiqueta = activas, "activas"
                elif estado == "terminadas":
                    pool, etiqueta = terminadas, "terminadas"
                else:
                    pool, etiqueta = activas + terminadas, ""
                if tokens:
                    pool = _filtra_por_tokens(
                        pool,
                        tokens,
                        lambda f: " ".join(str(f.get(k) or "") for k in (
                            "numero", "tipo_trabajo", "cliente_nombre", "direccion", "fase", "importe",
                        )),
                    )
                texto_f = _texto_faenas(
                    pool,
                    tokens,
                    etiqueta or "en total",
                    limite=40 if _pide_faenas_de_cliente(pregunta) else 12,
                    agrupar_cliente=_pide_faenas_de_cliente(pregunta),
                )
    finally:
        conn.close()

    if tarea_guardar:
        nid = insertar_anotacion_faena(
            tarea_guardar["id"],
            tipo="texto",
            contenido=tarea_guardar["contenido"],
            numero=tarea_guardar["numero"] or None,
        )
        if nid:
            quien = tarea_guardar["cliente"]
            extra = f" ({quien})" if quien else ""
            num = tarea_guardar["numero"] or tarea_guardar["id"]
            texto_f = (
                f"He guardado la anotación en la faena {num}{extra}: "
                f"{tarea_guardar['contenido']}"
            )
            anotacion_guardada = {
                "id": nid,
                "faena_id": tarea_guardar["id"],
                "numero": tarea_guardar["numero"],
                "tipo": "texto",
                "contenido": tarea_guardar["contenido"],
            }
        else:
            texto_f = "No he podido guardar la anotación. Prueba desde Anotaciones en la ficha de la faena."

    partes = [p for p in (texto_m, texto_f) if p]
    if not partes:
        return None
    out = {"usar": True, "texto": "\n\n".join(partes)}
    if anotacion_guardada:
        out["anotacion_guardada"] = anotacion_guardada
    if imagenes_out:
        out["imagenes"] = imagenes_out
    return out


def _contents_conversacion(historial, pregunta, payload):
    contents = []
    actual = _norm_txt(pregunta)
    for m in historial or []:
        if not isinstance(m, dict):
            continue
        t = str(m.get("texto") or "").strip()
        if not t:
            continue
        rol = str(m.get("rol") or "").lower()
        if rol in ("usuario", "user") and actual and _norm_txt(t) == actual:
            continue
        grol = "user" if rol in ("usuario", "user") else "model"
        if contents and contents[-1]["role"] == grol:
            contents[-1]["parts"][0]["text"] += "\n" + t[:4000]
        else:
            contents.append({"role": grol, "parts": [{"text": t[:4000]}]})
    if contents and contents[0]["role"] == "model":
        contents.insert(0, {"role": "user", "parts": [{"text": "Continuamos la conversación."}]})
    contents.append({"role": "user", "parts": [{"text": payload}]})
    return contents


def _pack_datos(texto, modo, anotacion_guardada=None, modelo="", imagenes=None):
    data = {
        "respuesta": texto,
        "propuestas": [],
        "ticket": None,
        "motor": "datos",
        "modelo": modelo or "",
        "modo": modo,
    }
    if anotacion_guardada:
        data["anotacion_guardada"] = anotacion_guardada
    if imagenes:
        data["imagenes"] = imagenes
    return {"ok": True, "data": data}


def _chat_jimmi_turno(pregunta, historial=None, faena_id=None, modo="todo"):
    from server2 import _peticion_gemini, _gemini_extraer_texto, IA_API_KEY
    pregunta = (pregunta or "").strip()
    if not pregunta:
        return {"ok": False, "error": "Escribe una pregunta"}

    try:
        from jimmi_ollama import atender_local
        local_ollama = atender_local(pregunta, faena_id=faena_id)
        if local_ollama:
            return local_ollama
    except Exception as e:
        print("jimmi ollama:", e)

    historial = [m for m in (historial or []) if isinstance(m, dict)][-16:]
    modo = normalizar_modo(modo)
    local = None
    try:
        if not _es_charla(pregunta):
            local = _respuesta_local_datos(pregunta, modo, faena_id=faena_id, historial=historial)
    except Exception as e:
        print("jimmi local:", e)
        local = None
    texto_local = (local or {}).get("texto") or ""
    aclarando = _es_respuesta_aclaracion_web(historial)
    if _pide_guardar_nota(pregunta) and not (_pide_web_materiales(pregunta, modo) or aclarando):
        if local and local.get("usar") and texto_local:
            return _pack_datos(texto_local, modo, local.get("anotacion_guardada"), imagenes=local.get("imagenes"))
        return _pack_datos(
            "No he podido guardar la anotación. Dime el número de la faena y el texto.",
            modo,
        )
    # Gestión (crear/editar/añadir…) → job Cursor (antes del atajo local de ficha).
    if _pide_gestion(pregunta) and not (_pide_web_materiales(pregunta, modo) or aclarando):
        try:
            from jimmi_cursor import iniciar_job_gestion
            return iniciar_job_gestion(pregunta, faena_id=faena_id, modo=modo, historial=historial)
        except Exception as e:
            print("jimmi cursor job:", e)
            return {"ok": False, "error": f"Jimmi gestión: {e}"}

    forzar_datos = (
        _pide_notas(pregunta) or _pide_ficha(pregunta) or _pide_fotos(pregunta)
        or _es_seguimiento(pregunta)
    )
    if (
        local and local.get("usar") and not (_pide_web_materiales(pregunta, modo) or aclarando)
        and (forzar_datos or "Dime el número de la faena" not in texto_local)
    ):
        return _pack_datos(texto_local, modo, local.get("anotacion_guardada"), imagenes=local.get("imagenes"))

    if not IA_API_KEY:
        if local and local.get("texto"):
            return _pack_datos(local.get("texto"), modo, local.get("anotacion_guardada"), imagenes=local.get("imagenes"))
        return {"ok": False, "error": "Jimmi necesita CLAVE_API (Gemini) en Render"}

    memoria = memoria_para_modo(modo)
    datos = snapshot_negocio(
        faena_id, modo,
        pregunta=_pregunta_para_buscar(pregunta, historial),
        historial=historial,
        ligero=True,
    )
    system = (
        "Eres Jimmi, secretario de un taller de carpintería. Hablas español, claro y breve. "
        "Mantén el hilo: esa, esta, las notas o las fotos se refieren a lo último de lo que habéis hablado. "
        "Usa los datos de la app y tu memoria. No inventes precios ni faenas. "
        f"Modo de consulta: {modo}. "
        "Las faenas en curso están en datos_app.faenas. Las terminadas en datos_app.faenas_terminadas. "
        "Las compras analizadas (PDF/tickets) están en datos_app.extracciones_compra, mismo formato que tickets (articulos). "
        "Los tiempos reales están en datos_app.tiempos_resumen (faena_id, faena_numero, categoria, minutos). "
        "Categorías de tiempo: medicion_diseno, compras_gestion, trabajo. "
        "Las referencias de faenas archivadas están en datos_app.referencias_faena. "
        "Primero usa tarifas, extracciones y tiempos propios. Si falta un precio o piden buscar en web/tiendas, busca en internet y cita fuente y fecha. "
        "Si la petición es vaga, pregunta 2 o 3 datos (medida, tipo, uso) antes de buscar. "
        "Los precios de compra van con IVA incluido. "
        "Si un tablero tiene unidad m2, su precio es €/m², no el precio del tablero entero. El coste es m² por ese precio. "
        "Si ofreces materiales o precios web para aceptar, termina con UN bloque ```json con VARIAS tiendas distintas (mínimo 4 si es posible): "
        "{proveedor:null, fecha, total_ticket, articulos:[{nombre,cantidad,precio_unitario,total,unidad,categoria,definicion,fuente,url,proveedor}]}. "
        "Cada artículo = una tienda distinta. url = ficha DIRECTA del producto (nunca la home ni el buscador). "
        "fuente es catalogo o web. proveedor de cada línea = nombre de esa tienda. "
        "Si preguntan el resultado de un cliente (sumar presupuestos y restar gastos), calcula el total de TODAS sus faenas: presupuesto, gastos y resultado en euros. No digas que no puedes. "
        "Si preguntan por una faena concreta (número, notas, datos), usa datos_app.faenas_completas: cliente, dirección, presupuesto, gastos, anotaciones, tiempos y fotos. "
        "Si preguntan solo las fotos, responde únicamente con las fotos. No repitas el resto de la ficha. "
        "Si preguntan cuáles están terminadas, usa faenas_terminadas. Las correcciones en memoria_jimmi prevalecen. "
        "No borres faenas ni clientes. "
        "Tú no puedes guardar anotaciones ni datos. No digas que has guardado, apuntado o registrado una nota si el servidor no lo ha hecho."
    )
    user = {
        "pregunta": pregunta,
        "faena_id": faena_id,
        "modo": modo,
        "memoria_jimmi": memoria,
        "datos_app": datos,
    }
    contents = _contents_conversacion(historial, pregunta, json.dumps(user, ensure_ascii=False))
    usa_web = _pide_web_materiales(pregunta, modo) or aclarando

    if usa_web and (aclarando or _huele_materiales(pregunta, modo) or modo == "materiales" or _pide_web(pregunta)):
        consulta = _construir_consulta_web(pregunta, historial)
        if _consulta_web_ambigua(consulta) and not aclarando:
            return {
                "ok": True,
                "data": {
                    "respuesta": _texto_aclaracion_web(consulta or pregunta),
                    "propuestas": [],
                    "ticket": None,
                    "motor": "jimmi_aclarar",
                    "modelo": "",
                    "modo": modo,
                    "consulta_base": consulta or pregunta,
                },
            }
        try:
            from server2 import _buscar_materiales_en_web, _detectar_modo_busqueda_web, _GEMINI_ULTIMO_MODELO
            modo_web = _detectar_modo_busqueda_web(consulta or pregunta)
            max_n = 12 if modo_web == "cruzada" else (10 if modo_web == "catalogo_tienda" else 8)
            data_web = _buscar_materiales_en_web(consulta or pregunta, max_resultados=max_n, modo=modo_web)
            arts = list(data_web.get("articulos") or [])
            if arts:
                if modo_web == "catalogo_tienda":
                    tienda = (data_web.get("proveedor") or (arts[0].get("proveedor") if arts else "") or "esa tienda").strip()
                    lineas = [f"Surtido en {tienda} para «{consulta or pregunta}» (precios con IVA):"]
                elif modo_web == "cruzada":
                    lineas = [f"Búsqueda cruzada (varios productos × varias tiendas) para «{consulta or pregunta}» (precios con IVA):"]
                else:
                    lineas = [f"Comparativa para «{consulta or pregunta}» en varias tiendas (precios con IVA):"]
                for a in arts:
                    precio = a.get("precio_unitario")
                    try:
                        precio_txt = f"{float(precio):.2f} €"
                    except Exception:
                        precio_txt = str(precio or "—")
                    tienda = (a.get("proveedor") or "Tienda").strip()
                    nombre = (a.get("nombre") or "Producto").strip()
                    defi = (a.get("definicion") or "").strip()
                    extra = f" ({defi})" if defi else ""
                    if modo_web == "catalogo_tienda":
                        lineas.append(f"• {nombre}{extra} — {precio_txt}")
                    else:
                        lineas.append(f"• {tienda}: {nombre}{extra} — {precio_txt}")
                lineas.append("Abre el enlace del producto y añade al almacén los que te interesen.")
                lineas.append("Puedes pedir: una tienda concreta, comparar un solo producto, o cruzar varios en varias tiendas.")
                return {
                    "ok": True,
                    "data": {
                        "respuesta": "\n".join(lineas),
                        "propuestas": arts,
                        "ticket": data_web,
                        "motor": "jimmi_web",
                        "modelo": _GEMINI_ULTIMO_MODELO or "",
                        "modo": modo,
                    },
                }
            return {
                "ok": True,
                "data": {
                    "respuesta": (
                        f"No he encontrado opciones claras para «{consulta or pregunta}». "
                        + _texto_aclaracion_web(consulta or pregunta)
                    ),
                    "propuestas": [],
                    "ticket": None,
                    "motor": "jimmi_aclarar",
                    "modelo": _GEMINI_ULTIMO_MODELO or "",
                    "modo": modo,
                    "consulta_base": consulta or pregunta,
                },
            }
        except Exception as e:
            print("jimmi buscar-web:", e)

    try:
        kwargs = dict(
            contents=contents,
            system_instruction=system,
            max_tokens=2500 if usa_web else 1200,
            temperature=0.25,
            timeout=100 if usa_web else 90,
        )
        if usa_web:
            try:
                raw = _peticion_gemini(tools=[{"googleSearch": {}}], **kwargs)
            except Exception:
                raw = _peticion_gemini(**kwargs)
        else:
            raw = _peticion_gemini(**kwargs)
    except Exception as e:
        if local and local.get("texto"):
            return _pack_datos(local.get("texto"), modo, local.get("anotacion_guardada"), imagenes=local.get("imagenes"))
        return {"ok": False, "error": f"Jimmi: {str(e)}"}
    from server2 import _GEMINI_ULTIMO_MODELO
    modelo = _GEMINI_ULTIMO_MODELO or ""
    texto = (_gemini_extraer_texto(raw) or "").strip()
    if not texto:
        if local and local.get("texto"):
            return _pack_datos(
                local.get("texto"), modo, local.get("anotacion_guardada"),
                modelo=modelo, imagenes=local.get("imagenes"),
            )
        return {"ok": False, "error": "Jimmi no ha podido responder"}
    ticket = extraer_ticket_de_texto(texto)
    propuestas = []
    if ticket:
        from server2 import _normalizar_articulo, _enriquecer_urls_productos, _gemini_uris_grounding
        arts = []
        for a in ticket.get("articulos") or []:
            if not isinstance(a, dict):
                continue
            n = _normalizar_articulo(a)
            n["fuente"] = a.get("fuente") or "web"
            n["url"] = a.get("url") or ""
            n["proveedor"] = a.get("proveedor") or ticket.get("proveedor") or ""
            n["faena_id"] = None
            n["_solo_materiales"] = True
            arts.append(n)
        arts = _enriquecer_urls_productos(arts, _gemini_uris_grounding(raw))
        ticket["articulos"] = arts
        if arts:
            guardar_extraccion_compra("web", ticket, faena_id)
            propuestas = arts
        texto = texto_sin_json_ticket(texto, ticket)
    return {
        "ok": True,
        "data": {
            "respuesta": texto,
            "propuestas": propuestas,
            "ticket": ticket if ticket and ticket.get("articulos") else None,
            "motor": "jimmi",
            "modelo": modelo,
            "modo": modo,
        },
    }


def chat_jimmi(pregunta, historial=None, faena_id=None, modo="todo"):
    historial = [m for m in (historial or []) if isinstance(m, dict)][-16:]
    modo = normalizar_modo(modo)
    res = _chat_jimmi_turno(pregunta, historial=historial, faena_id=faena_id, modo=modo)
    if not _pide_cerrar(pregunta):
        return res
    data = dict((res or {}).get("data") or {})
    if not res.get("ok"):
        data = {
            "respuesta": "Hasta luego.",
            "propuestas": [],
            "ticket": None,
            "motor": "datos",
            "modelo": "",
            "modo": modo,
        }
    hilo = list(historial)
    actual = _norm_txt(pregunta)
    if not any(
        str(m.get("rol") or "").lower() in ("usuario", "user") and _norm_txt(m.get("texto")) == actual
        for m in hilo
    ):
        hilo.append({"rol": "usuario", "texto": pregunta})
    hilo.append({"rol": "jimmi", "texto": data.get("respuesta") or ""})
    cierre = cerrar_conversacion(hilo, modo)
    data["conversacion_cerrada"] = True
    data["aprendizaje_util"] = bool(cierre.get("util"))
    data["aprendido"] = cierre.get("resumen") or ""
    if cierre.get("util") and cierre.get("resumen"):
        extra = "He cerrado el chat y he apuntado: " + cierre["resumen"]
    else:
        extra = "He cerrado el chat."
    data["respuesta"] = ((data.get("respuesta") or "").rstrip() + "\n\n" + extra).strip()
    return {"ok": True, "data": data}
