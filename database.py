import os
import sqlite3
import threading
from datetime import date, datetime
from decimal import Decimal

from config import (
    APP_DIR,
    CARPETA_RAIZ,
    DB_BACKEND,
    DB_PATH,
    MYSQL_CHARSET,
    MYSQL_DATABASE,
    MYSQL_HOST,
    MYSQL_PASSWORD,
    MYSQL_PORT,
    MYSQL_CREATE_DATABASE,
    MYSQL_SSL,
    MYSQL_USER,
    raices_datos,
)

MYSQL_CONNECT_TIMEOUT = int(os.environ.get("MYSQL_CONNECT_TIMEOUT", "10") or 10)
MYSQL_POOL_SIZE = max(1, min(16, int(os.environ.get("MYSQL_POOL_SIZE", "5") or 5)))

try:
    import mysql.connector
    from mysql.connector import pooling as mysql_pooling
except Exception:
    mysql = None
    mysql_pooling = None
else:
    mysql = mysql.connector


def _usar_mysql():
    return DB_BACKEND == "mysql" and not _MYSQL_DESHABILITADO


_MYSQL_DESHABILITADO = False
_MYSQL_ERROR = None
_MYSQL_BD_LISTA = False
_MYSQL_POOL = None
_MYSQL_POOL_LOCK = threading.Lock()


def _serializar_valor(valor):
    if isinstance(valor, datetime):
        return valor.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(valor, date):
        return valor.isoformat()
    if isinstance(valor, Decimal):
        return float(valor)
    return valor


def fila_a_dict(fila):
    if fila is None:
        return None
    if isinstance(fila, dict):
        items = fila.items()
    else:
        items = dict(fila).items()
    return {clave: _serializar_valor(valor) for clave, valor in items}


def filas_a_lista(filas):
    return [fila_a_dict(f) for f in filas]


def _adaptar_sql(sql):
    sql = sql.replace("INSERT OR IGNORE", "INSERT IGNORE")
    sql = sql.replace("datetime('now')", "CURRENT_TIMESTAMP")
    sql = sql.replace('datetime("now")', "CURRENT_TIMESTAMP")
    sql = sql.replace("?", "%s")
    return sql


def _adaptar_params(params):
    if params is None:
        return ()
    if isinstance(params, tuple):
        return params
    if isinstance(params, list):
        return tuple(params)
    return (params,)


class _CursorCompat:
    def __init__(self, cursor, backend):
        self._cursor = cursor
        self._backend = backend

    def execute(self, sql, params=None):
        if self._backend == "mysql":
            sql = _adaptar_sql(sql)
            params = _adaptar_params(params)
        elif params is None:
            params = ()
        self._cursor.execute(sql, params)
        return self

    def executemany(self, sql, seq_of_params):
        if self._backend == "mysql":
            sql = _adaptar_sql(sql)
            seq_of_params = [_adaptar_params(p) for p in seq_of_params]
        self._cursor.executemany(sql, seq_of_params)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def close(self):
        return self._cursor.close()

    @property
    def lastrowid(self):
        return getattr(self._cursor, "lastrowid", None)

    @property
    def rowcount(self):
        return getattr(self._cursor, "rowcount", -1)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _ConnectionCompat:
    def __init__(self, connection, backend):
        self._connection = connection
        self._backend = backend

    def cursor(self):
        if self._backend == "mysql":
            return _CursorCompat(self._connection.cursor(dictionary=True), self._backend)
        return _CursorCompat(self._connection.cursor(), self._backend)

    def execute(self, sql, params=None):
        return self.cursor().execute(sql, params)

    def commit(self):
        return self._connection.commit()

    def close(self):
        return self._connection.close()

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _mysql_ssl_params():
    if not MYSQL_SSL:
        return {}
    ca_path = os.path.join(APP_DIR, "isrgrootx1.pem")
    if os.path.exists(ca_path):
        return {
            "ssl_ca": ca_path,
            "ssl_verify_cert": True,
            "ssl_verify_identity": False,
        }
    return {
        "ssl_disabled": False,
        "ssl_verify_cert": False,
        "ssl_verify_identity": False,
    }


def _mysql_params(include_database=True):
    if mysql is None:
        raise RuntimeError("Falta la dependencia mysql-connector-python. Instala requirements.txt primero.")
    params = dict(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        charset=MYSQL_CHARSET,
        use_unicode=True,
        autocommit=False,
        connection_timeout=MYSQL_CONNECT_TIMEOUT,
    )
    if include_database:
        params["database"] = MYSQL_DATABASE
    params.update(_mysql_ssl_params())
    return params


def _mysql_conectar_sin_bd():
    return mysql.connect(**_mysql_params(include_database=False))


def _mysql_asegurar_base():
    global _MYSQL_BD_LISTA
    if _MYSQL_BD_LISTA:
        return
    if not MYSQL_DATABASE:
        raise RuntimeError("No has configurado MYSQL_DATABASE.")
    if MYSQL_CREATE_DATABASE:
        conexion = _mysql_conectar_sin_bd()
        cursor = conexion.cursor()
        cursor.execute(
            f"CREATE DATABASE IF NOT EXISTS `{MYSQL_DATABASE}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )
        conexion.commit()
        cursor.close()
        conexion.close()
    _MYSQL_BD_LISTA = True


def _mysql_pool():
    global _MYSQL_POOL
    if _MYSQL_POOL is not None:
        return _MYSQL_POOL
    with _MYSQL_POOL_LOCK:
        if _MYSQL_POOL is not None:
            return _MYSQL_POOL
        if mysql is None or mysql_pooling is None:
            raise RuntimeError("Falta la dependencia mysql-connector-python. Instala requirements.txt primero.")
        _mysql_asegurar_base()
        params = _mysql_params(include_database=True)
        _MYSQL_POOL = mysql_pooling.MySQLConnectionPool(
            pool_name="faenas_pool",
            pool_size=MYSQL_POOL_SIZE,
            pool_reset_session=True,
            **params,
        )
        return _MYSQL_POOL


def _mysql_conectar_con_bd():
    try:
        conexion = _mysql_pool().get_connection()
    except Exception:
        # Si el pool falla (p. ej. agotado), conexión directa
        _mysql_asegurar_base()
        conexion = mysql.connect(**_mysql_params(include_database=True))
    return _ConnectionCompat(conexion, "mysql")


def _sqlite_conectar_local():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return _ConnectionCompat(conn, "sqlite")


def get_sqlite_local():
    """Siempre SQLite local — para leer/escribir faenas archivadas."""
    return _sqlite_conectar_local()


def _fecha_anotacion(fecha):
    s = str(fecha or "").strip()
    if not s:
        return None
    s = s.replace("T", " ").replace("Z", "")
    if "." in s:
        s = s.split(".")[0]
    s = s[:19].strip()
    return s if len(s) >= 10 else None


def _rutas_sqlite_faenas():
    rutas = []
    for raiz in list(raices_datos() or []) + [os.path.dirname(DB_PATH or "")]:
        if not raiz:
            continue
        p = os.path.abspath(os.path.join(raiz, "faenas.db"))
        if os.path.isfile(p) and p not in rutas:
            rutas.append(p)
    dbp = os.path.abspath(DB_PATH) if DB_PATH else ""
    if dbp and os.path.isfile(dbp) and dbp not in rutas:
        rutas.append(dbp)
    return rutas


def _sqlite_conectar_ruta(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return _ConnectionCompat(conn, "sqlite")


def _variantes_numero_faena(numero):
    n = "".join(ch for ch in str(numero or "") if ch.isdigit())
    if not n:
        return []
    out = []
    for v in (n, n.lstrip("0") or "0"):
        if v not in out:
            out.append(v)
    if len(n) < 5:
        z = n.zfill(5)
        if z not in out:
            out.append(z)
    return out


def _ids_faena_en_conexion(conn, faena_id=None, numero=None):
    """Solo ids de faenas que existen en esta conexión. No reutiliza el id de otra base."""
    ids = []
    if faena_id not in (None, ""):
        try:
            fid = int(faena_id)
        except Exception:
            fid = None
        if fid is not None:
            try:
                fila = conn.execute("SELECT id FROM faenas WHERE id=?", (fid,)).fetchone()
            except Exception:
                fila = None
            if fila:
                ids.append(fid)
    if numero:
        for v in _variantes_numero_faena(numero):
            try:
                filas = filas_a_lista(conn.execute(
                    "SELECT id FROM faenas WHERE numero=? OR REPLACE(numero,'-','')=? "
                    "OR REPLACE(REPLACE(numero,'-',''),'.','')=?",
                    (v, v, v),
                ).fetchall())
            except Exception:
                filas = []
            for fila in filas:
                try:
                    i = int(fila.get("id"))
                except Exception:
                    continue
                if i not in ids:
                    ids.append(i)
    return ids


def anotaciones_junto_a_faena(conn, faena_id=None, numero=None, extra_ids=None):
    """Notas de esta conexión: unidas por faena_id o por número, aunque el id no coincida entre bases."""
    acc = []
    vistos = set()
    ids = list(_ids_faena_en_conexion(conn, faena_id, numero))
    huérfanos = []
    for x in list(extra_ids or []) + ([faena_id] if faena_id not in (None, "") else []):
        try:
            i = int(x)
        except Exception:
            continue
        if i not in ids and i not in huérfanos:
            huérfanos.append(i)
    consultas = []
    for fid in ids:
        consultas.append((
            "SELECT a.* FROM anotaciones a INNER JOIN faenas f ON f.id=a.faena_id "
            "WHERE f.id=? ORDER BY a.id DESC",
            (fid,),
        ))
        consultas.append(("SELECT * FROM anotaciones WHERE faena_id=? ORDER BY id DESC", (fid,)))
    for hid in huérfanos:
        consultas.append(("SELECT * FROM anotaciones WHERE faena_id=? ORDER BY id DESC", (hid,)))
    if numero:
        for v in _variantes_numero_faena(numero):
            consultas.append((
                "SELECT a.* FROM anotaciones a INNER JOIN faenas f ON f.id=a.faena_id "
                "WHERE f.numero=? OR REPLACE(f.numero,'-','')=? "
                "ORDER BY a.id DESC",
                (v, v),
            ))
    for sql, params in consultas:
        try:
            filas = filas_a_lista(conn.execute(sql, params).fetchall())
        except Exception as e:
            print("anotaciones:", e)
            continue
        for a in filas:
            clave = (
                str(a.get("id") or ""),
                str(a.get("faena_id") or ""),
                str(a.get("contenido") or a.get("texto") or "")[:240],
                str(a.get("fecha") or ""),
            )
            if clave in vistos:
                continue
            vistos.add(clave)
            acc.append(a)
    return acc


def _es_foto_adjunto(fila):
    mime = str(fila.get("mime_type") or "").lower()
    if mime.startswith("image/"):
        return True
    nombre = str(fila.get("nombre") or "").lower()
    return nombre.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".bmp"))


def fotos_junto_a_faena(conn, faena_id=None, numero=None):
    """Fotos unidas a la faena en esta conexión: fotos_faena y archivos de imagen."""
    acc = []
    vistos = set()
    ids = _ids_faena_en_conexion(conn, faena_id, numero)
    consultas = []
    for fid in ids:
        consultas.append((
            "SELECT a.id, a.faena_id, a.nombre, a.fecha FROM fotos_faena a WHERE a.faena_id=? ORDER BY a.id DESC",
            (fid,),
        ))
        consultas.append((
            "SELECT a.id, a.faena_id, a.nombre, a.fecha, a.mime_type FROM archivos_faena a WHERE a.faena_id=? ORDER BY a.id DESC",
            (fid,),
        ))
    if numero:
        for v in _variantes_numero_faena(numero):
            consultas.append((
                "SELECT a.id, a.faena_id, a.nombre, a.fecha FROM fotos_faena a "
                "INNER JOIN faenas f ON f.id=a.faena_id "
                "WHERE f.numero=? OR REPLACE(f.numero,'-','')=? ORDER BY a.id DESC",
                (v, v),
            ))
            consultas.append((
                "SELECT a.id, a.faena_id, a.nombre, a.fecha, a.mime_type FROM archivos_faena a "
                "INNER JOIN faenas f ON f.id=a.faena_id "
                "WHERE f.numero=? OR REPLACE(f.numero,'-','')=? ORDER BY a.id DESC",
                (v, v),
            ))
    for sql, params in consultas:
        try:
            filas = filas_a_lista(conn.execute(sql, params).fetchall())
        except Exception:
            continue
        es_archivo = "archivos_faena" in sql
        for fo in filas:
            if es_archivo and not _es_foto_adjunto(fo):
                continue
            nombre = (fo.get("nombre") or "").strip() or "foto"
            clave = ("faena", str(fo.get("id") or ""), nombre.lower())
            if clave in vistos:
                continue
            vistos.add(clave)
            fid_foto = fo.get("faena_id") or faena_id
            acc.append({
                "origen": "faena",
                "id": fo.get("id"),
                "faena_id": fid_foto,
                "nombre": nombre,
                "fecha": str(fo.get("fecha") or ""),
                "url": f"/faenas/{fid_foto}/fotos/{nombre}" if fid_foto and nombre else "",
            })
    return acc


def book_fotos_junto_a_faena(conn, faena_id=None, numero=None):
    """Fotos del book ligadas a la faena, por id o por número."""
    acc = []
    vistos = set()
    ids = _ids_faena_en_conexion(conn, faena_id, numero)
    consultas = []
    for fid in ids:
        consultas.append((
            "SELECT id, faena_id, ruta_foto, titulo, descripcion, fecha FROM book_fotos "
            "WHERE faena_id=? ORDER BY orden ASC, id DESC",
            (fid,),
        ))
    if numero:
        for v in _variantes_numero_faena(numero):
            consultas.append((
                "SELECT b.id, b.faena_id, b.ruta_foto, b.titulo, b.descripcion, b.fecha "
                "FROM book_fotos b INNER JOIN faenas f ON f.id=b.faena_id "
                "WHERE f.numero=? OR REPLACE(f.numero,'-','')=? ORDER BY b.orden ASC, b.id DESC",
                (v, v),
            ))
    for sql, params in consultas:
        try:
            filas = filas_a_lista(conn.execute(sql, params).fetchall())
        except Exception:
            continue
        for fo in filas:
            bid = fo.get("id")
            if bid in vistos:
                continue
            vistos.add(bid)
            titulo = (fo.get("titulo") or "").strip()
            nombre = titulo or os.path.basename(str(fo.get("ruta_foto") or "").replace("\\", "/")) or f"book_{bid}"
            acc.append({
                "origen": "book",
                "id": bid,
                "faena_id": fo.get("faena_id"),
                "nombre": nombre,
                "titulo": titulo,
                "fecha": str(fo.get("fecha") or ""),
                "url": f"/book/{bid}/imagen" if bid else "",
            })
    return acc


def listar_anotaciones_faena(faena_id=None, numero=None):
    """Anotaciones de la faena en TiDB y en todos los SQLite de datos/, por id y por número."""
    conns = []
    try:
        principal = get_connection()
        conns.append(principal)
        acc = []
        vistos = set()

        def _mezclar(filas):
            for a in filas:
                clave = (
                    str(a.get("id") or ""),
                    str(a.get("faena_id") or ""),
                    str(a.get("contenido") or a.get("texto") or "")[:240],
                    str(a.get("fecha") or ""),
                )
                if clave in vistos:
                    continue
                vistos.add(clave)
                acc.append(a)

        ids_p = _ids_faena_en_conexion(principal, faena_id, numero)
        _mezclar(anotaciones_junto_a_faena(principal, faena_id, numero))
        extra_sqlite = []
        if getattr(principal, "_backend", "") == "mysql":
            extra_sqlite.append(get_sqlite_local())
        ya = {os.path.abspath(DB_PATH)} if DB_PATH else set()
        for ruta in _rutas_sqlite_faenas():
            if ruta in ya:
                continue
            ya.add(ruta)
            extra_sqlite.append(_sqlite_conectar_ruta(ruta))
        ids_extra = []
        for sqlite in extra_sqlite:
            conns.append(sqlite)
            ids_s = _ids_faena_en_conexion(sqlite, None, numero)
            ids_extra.extend(ids_s)
            _mezclar(anotaciones_junto_a_faena(sqlite, None, numero, extra_ids=ids_p))
        if ids_extra:
            _mezclar(anotaciones_junto_a_faena(principal, faena_id, numero, extra_ids=ids_extra))
        return acc
    finally:
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass


def insertar_anotacion_faena(faena_id, tipo="texto", contenido="", fecha=None, numero=None):
    """Escribe la nota en la base de la faena y, si hay TiDB, también en el SQLite local."""
    conns = []
    nuevo_id = None
    fecha_n = _fecha_anotacion(fecha)
    try:
        principal = get_connection()
        conns.append(principal)
        fila = principal.execute("SELECT id, numero FROM faenas WHERE id=?", (faena_id,)).fetchone()
        if not fila and getattr(principal, "_backend", "") == "mysql":
            sqlite = get_sqlite_local()
            conns.append(sqlite)
            fila = sqlite.execute("SELECT id, numero FROM faenas WHERE id=?", (faena_id,)).fetchone()
        datos_f = fila_a_dict(fila) if fila else {}
        numero = numero or (datos_f.get("numero") if datos_f else None)
        destinos = [principal]
        if getattr(principal, "_backend", "") == "mysql":
            if not any(getattr(c, "_backend", "") == "sqlite" for c in conns):
                conns.append(get_sqlite_local())
            destinos = list(conns)
        for conn in destinos:
            ids = _ids_faena_en_conexion(conn, faena_id if conn is principal else None, numero)
            if not ids:
                try:
                    fid0 = int(faena_id) if faena_id not in (None, "") else None
                except Exception:
                    fid0 = None
                if fid0 is not None and conn.execute("SELECT id FROM faenas WHERE id=?", (fid0,)).fetchone():
                    ids = [fid0]
                else:
                    continue
            fid = ids[0]
            try:
                if fecha_n:
                    cur = conn.execute(
                        "INSERT INTO anotaciones (faena_id, tipo, contenido, fecha) VALUES (?, ?, ?, ?)",
                        (fid, tipo or "texto", contenido or "", fecha_n),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO anotaciones (faena_id, tipo, contenido) VALUES (?, ?, ?)",
                        (fid, tipo or "texto", contenido or ""),
                    )
                conn.commit()
                if nuevo_id is None:
                    nuevo_id = cur.lastrowid
            except Exception as e:
                print("insert anotacion:", e)
        return nuevo_id
    finally:
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass


def inicializar_sqlite_local():
    """Asegura que el esquema SQLite local existe (necesario cuando el backend es MySQL)."""
    os.makedirs(CARPETA_RAIZ, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = _CursorCompat(conn.cursor(), "sqlite")
    _crear_esquema_sqlite(cur)
    conn.commit()
    conn.close()


def mysql_configurado():
    return DB_BACKEND == "mysql" or bool(MYSQL_HOST and MYSQL_USER and MYSQL_DATABASE)


def get_db_status():
    conn = get_connection()
    activo = conn._backend
    conn.close()
    return {
        "backend_configurado": DB_BACKEND,
        "backend_activo": activo,
        "mysql_configurado": mysql_configurado(),
        "mysql_deshabilitado": _MYSQL_DESHABILITADO,
        "mysql_error": _MYSQL_ERROR,
    }


def get_connection():
    global _MYSQL_DESHABILITADO, _MYSQL_ERROR

    if _usar_mysql():
        try:
            return _mysql_conectar_con_bd()
        except Exception as exc:
            _MYSQL_DESHABILITADO = True
            _MYSQL_ERROR = str(exc)
            print("[AVISO] No se pudo conectar a MySQL. Se usara SQLite local.")
            print(f"[AVISO] Motivo MySQL: {_MYSQL_ERROR}")

    return _sqlite_conectar_local()


def _crear_esquema_sqlite(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS intermediarios (
            id INTEGER PRIMARY KEY,
            nombre TEXT NOT NULL,
            telefono TEXT DEFAULT '',
            email TEXT DEFAULT ''
        )
    """)
    cursor.execute("INSERT OR IGNORE INTO intermediarios (id, nombre) VALUES (0, 'Cliente directo')")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS clientes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL,
            telefono TEXT DEFAULT '',
            direccion TEXT DEFAULT '',
            email TEXT DEFAULT '',
            intermediario_id INTEGER DEFAULT 0,
            notas TEXT DEFAULT '',
            FOREIGN KEY (intermediario_id) REFERENCES intermediarios(id)
        )
    """)

    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN direccion TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS faenas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            numero TEXT UNIQUE,
            cliente_id INTEGER NOT NULL,
            intermediario_id INTEGER DEFAULT 0,
            direccion TEXT DEFAULT '',
            tipo_trabajo TEXT DEFAULT '',
            importe REAL DEFAULT 0,
            fecha_inicio TEXT DEFAULT '',
            archivada INTEGER DEFAULT 0,
            fase TEXT DEFAULT 'en_proceso',
            carpeta TEXT DEFAULT '',
            FOREIGN KEY (cliente_id) REFERENCES clientes(id),
            FOREIGN KEY (intermediario_id) REFERENCES intermediarios(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS anotaciones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            tipo TEXT DEFAULT 'texto',
            contenido TEXT DEFAULT '',
            fecha TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (faena_id) REFERENCES faenas(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS materiales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL,
            unidad TEXT DEFAULT 'ud',
            categoria TEXT DEFAULT 'Herraje'
        )
    """)

    try:
        cursor.execute("ALTER TABLE materiales ADD COLUMN definicion TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS precios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            material_id INTEGER NOT NULL,
            proveedor TEXT NOT NULL,
            precio_unitario REAL NOT NULL,
            fecha_actualizacion TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (material_id) REFERENCES materiales(id),
            UNIQUE (material_id, proveedor)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gastos_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            tipo TEXT DEFAULT 'otro',
            descripcion TEXT DEFAULT '',
            cantidad REAL DEFAULT 1,
            precio_unitario REAL DEFAULT 0,
            total REAL DEFAULT 0,
            fecha TEXT DEFAULT (datetime('now')),
            ticket_foto TEXT DEFAULT '',
            FOREIGN KEY (faena_id) REFERENCES faenas(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS presupuestos_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            tipo TEXT DEFAULT 'material',
            descripcion TEXT DEFAULT '',
            cantidad REAL DEFAULT 1,
            precio_unitario REAL DEFAULT 0,
            total REAL DEFAULT 0,
            fecha TEXT DEFAULT (datetime('now')),
            bloque TEXT DEFAULT '',
            incluido INTEGER DEFAULT 1,
            FOREIGN KEY (faena_id) REFERENCES faenas(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS fotos_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            nombre TEXT NOT NULL,
            ruta_foto TEXT NOT NULL,
            fecha TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (faena_id) REFERENCES faenas(id)
        )
    """)

    try:
        cursor.execute("ALTER TABLE fotos_faena ADD COLUMN data_base64 TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    _asegurar_columna_fase(cursor, mysql=False)
    _asegurar_columnas_presupuesto(cursor, mysql=False)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS book_fotos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER DEFAULT 0,
            ruta_foto TEXT NOT NULL,
            titulo TEXT DEFAULT '',
            descripcion TEXT DEFAULT '',
            fecha TEXT DEFAULT (datetime('now')),
            orden INTEGER DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS archivos_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            tipo TEXT NOT NULL DEFAULT 'documento',
            nombre TEXT NOT NULL,
            storage_backend TEXT NOT NULL DEFAULT 'local',
            bucket TEXT DEFAULT '',
            object_key TEXT NOT NULL DEFAULT '',
            public_url TEXT DEFAULT '',
            mime_type TEXT DEFAULT '',
            tamaño INTEGER DEFAULT 0,
            hash_sha256 TEXT DEFAULT '',
            origen_local TEXT DEFAULT '',
            estado_ia TEXT NOT NULL DEFAULT 'pendiente',
            metadata_json TEXT DEFAULT '',
            fecha TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (faena_id) REFERENCES faenas(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS analisis_archivos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            archivo_id INTEGER NOT NULL,
            agente TEXT NOT NULL DEFAULT '',
            tipo_analisis TEXT NOT NULL DEFAULT 'extraccion',
            version_modelo TEXT DEFAULT '',
            estado TEXT NOT NULL DEFAULT 'pendiente',
            resumen TEXT DEFAULT '',
            datos_json TEXT DEFAULT '',
            confianza REAL DEFAULT 0,
            fecha TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (archivo_id) REFERENCES archivos_faena(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ia_memoria (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pregunta TEXT NOT NULL,
            respuesta TEXT NOT NULL,
            contexto_tipo TEXT NOT NULL DEFAULT 'general',
            alcance TEXT NOT NULL DEFAULT 'general',
            faena_id INTEGER DEFAULT 0,
            tokens TEXT NOT NULL DEFAULT '',
            fuente TEXT NOT NULL DEFAULT 'local',
            creado_en TEXT DEFAULT (datetime('now'))
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS secretario_contexto (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            resumen TEXT NOT NULL DEFAULT '',
            actualizado_en TEXT DEFAULT (datetime('now'))
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS jimmi_jobs (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending',
            pregunta TEXT NOT NULL DEFAULT '',
            faena_id INTEGER DEFAULT 0,
            modo TEXT DEFAULT 'todo',
            resultado_json TEXT DEFAULT '',
            error TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS extracciones_compra (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            origen TEXT NOT NULL DEFAULT 'ticket',
            nombre_archivo TEXT DEFAULT '',
            proveedor TEXT DEFAULT '',
            fecha_documento TEXT DEFAULT '',
            faena_id INTEGER DEFAULT 0,
            resumen TEXT DEFAULT '',
            datos_json TEXT DEFAULT '',
            fecha TEXT DEFAULT (datetime('now'))
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS referencias_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            numero TEXT DEFAULT '',
            tipo_trabajo TEXT DEFAULT '',
            resumen TEXT DEFAULT '',
            datos_json TEXT DEFAULT '',
            fecha TEXT DEFAULT (datetime('now'))
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tiempos_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            categoria TEXT NOT NULL,
            inicio TEXT NOT NULL DEFAULT '',
            fin TEXT DEFAULT '',
            minutos REAL DEFAULT 0,
            origen TEXT DEFAULT 'movil',
            fecha TEXT DEFAULT (datetime('now'))
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS cobros_faena (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faena_id INTEGER NOT NULL,
            importe REAL NOT NULL DEFAULT 0,
            fecha TEXT DEFAULT (datetime('now')),
            nota TEXT DEFAULT '',
            origen TEXT DEFAULT 'movil',
            FOREIGN KEY (faena_id) REFERENCES faenas(id)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cobros_faena ON cobros_faena(faena_id)")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categorias_material (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL UNIQUE,
            orden INTEGER DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trabajos_ocr (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            nombre TEXT NOT NULL DEFAULT '',
            object_key TEXT NOT NULL DEFAULT '',
            mime TEXT NOT NULL DEFAULT '',
            faena_id INTEGER DEFAULT 0,
            resultado_json TEXT DEFAULT '',
            error TEXT DEFAULT '',
            creado_en TEXT DEFAULT (datetime('now')),
            actualizado_en TEXT DEFAULT (datetime('now'))
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ocr_pc_vivo (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            visto_en TEXT DEFAULT (datetime('now'))
        )
    """)
    _asegurar_categorias_material(cursor, mysql=False)


def _crear_esquema_mysql(cursor):
    sentencias = [
        """
        CREATE TABLE IF NOT EXISTS intermediarios (
            id INT NOT NULL PRIMARY KEY,
            nombre VARCHAR(255) NOT NULL,
            telefono VARCHAR(50) NOT NULL DEFAULT '',
            email VARCHAR(255) NOT NULL DEFAULT ''
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        "INSERT IGNORE INTO intermediarios (id, nombre) VALUES (0, 'Cliente directo')",
        """
        CREATE TABLE IF NOT EXISTS clientes (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            nombre VARCHAR(255) NOT NULL,
            telefono VARCHAR(50) NOT NULL DEFAULT '',
            direccion VARCHAR(255) NOT NULL DEFAULT '',
            email VARCHAR(255) NOT NULL DEFAULT '',
            intermediario_id INT NOT NULL DEFAULT 0,
            notas VARCHAR(2000) NOT NULL DEFAULT '',
            CONSTRAINT fk_clientes_intermediarios
                FOREIGN KEY (intermediario_id) REFERENCES intermediarios(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS faenas (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            numero VARCHAR(50) UNIQUE,
            cliente_id INT NOT NULL,
            intermediario_id INT NOT NULL DEFAULT 0,
            direccion VARCHAR(255) NOT NULL DEFAULT '',
            tipo_trabajo VARCHAR(255) NOT NULL DEFAULT '',
            importe DOUBLE NOT NULL DEFAULT 0,
            fecha_inicio VARCHAR(32) NOT NULL DEFAULT '',
            archivada TINYINT(1) NOT NULL DEFAULT 0,
            fase VARCHAR(32) NOT NULL DEFAULT 'en_proceso',
            carpeta VARCHAR(255) NOT NULL DEFAULT '',
            CONSTRAINT fk_faenas_clientes
                FOREIGN KEY (cliente_id) REFERENCES clientes(id),
            CONSTRAINT fk_faenas_intermediarios
                FOREIGN KEY (intermediario_id) REFERENCES intermediarios(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS anotaciones (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            tipo VARCHAR(50) NOT NULL DEFAULT 'texto',
            contenido TEXT NOT NULL,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT fk_anotaciones_faenas
                FOREIGN KEY (faena_id) REFERENCES faenas(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS materiales (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            nombre VARCHAR(255) NOT NULL,
            unidad VARCHAR(20) NOT NULL DEFAULT 'ud',
            categoria VARCHAR(100) NOT NULL DEFAULT 'Herraje',
            definicion VARCHAR(5000) NOT NULL DEFAULT ''
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS precios (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            material_id INT NOT NULL,
            proveedor VARCHAR(255) NOT NULL,
            precio_unitario DOUBLE NOT NULL,
            fecha_actualizacion DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_precios_material_proveedor (material_id, proveedor),
            CONSTRAINT fk_precios_materiales
                FOREIGN KEY (material_id) REFERENCES materiales(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS gastos_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            tipo VARCHAR(50) NOT NULL DEFAULT 'otro',
            descripcion VARCHAR(5000) NOT NULL DEFAULT '',
            cantidad DOUBLE NOT NULL DEFAULT 1,
            precio_unitario DOUBLE NOT NULL DEFAULT 0,
            total DOUBLE NOT NULL DEFAULT 0,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ticket_foto VARCHAR(500) NOT NULL DEFAULT '',
            CONSTRAINT fk_gastos_faena
                FOREIGN KEY (faena_id) REFERENCES faenas(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS presupuestos_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            tipo VARCHAR(50) NOT NULL DEFAULT 'material',
            descripcion VARCHAR(5000) NOT NULL DEFAULT '',
            cantidad DOUBLE NOT NULL DEFAULT 1,
            precio_unitario DOUBLE NOT NULL DEFAULT 0,
            total DOUBLE NOT NULL DEFAULT 0,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            bloque VARCHAR(255) NOT NULL DEFAULT '',
            incluido TINYINT NOT NULL DEFAULT 1,
            CONSTRAINT fk_presupuestos_faena
                FOREIGN KEY (faena_id) REFERENCES faenas(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS fotos_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            nombre VARCHAR(255) NOT NULL,
            ruta_foto VARCHAR(500) NOT NULL,
            data_base64 LONGTEXT,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT fk_fotos_faena
                FOREIGN KEY (faena_id) REFERENCES faenas(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS book_fotos (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL DEFAULT 0,
            ruta_foto VARCHAR(500) NOT NULL,
            titulo VARCHAR(255) NOT NULL DEFAULT '',
            descripcion VARCHAR(5000) NOT NULL DEFAULT '',
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            orden INT NOT NULL DEFAULT 0
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS archivos_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            tipo VARCHAR(50) NOT NULL DEFAULT 'documento',
            nombre VARCHAR(255) NOT NULL,
            storage_backend VARCHAR(50) NOT NULL DEFAULT 'local',
            bucket VARCHAR(255) NOT NULL DEFAULT '',
            object_key VARCHAR(500) NOT NULL DEFAULT '',
            public_url VARCHAR(1000) NOT NULL DEFAULT '',
            mime_type VARCHAR(255) NOT NULL DEFAULT '',
            tamaño BIGINT NOT NULL DEFAULT 0,
            hash_sha256 VARCHAR(128) NOT NULL DEFAULT '',
            origen_local VARCHAR(500) NOT NULL DEFAULT '',
            estado_ia VARCHAR(50) NOT NULL DEFAULT 'pendiente',
            metadata_json LONGTEXT,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_archivos_faena_faena (faena_id),
            KEY idx_archivos_faena_object_key (object_key),
            CONSTRAINT fk_archivos_faena
                FOREIGN KEY (faena_id) REFERENCES faenas(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS analisis_archivos (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            archivo_id INT NOT NULL,
            agente VARCHAR(100) NOT NULL DEFAULT '',
            tipo_analisis VARCHAR(100) NOT NULL DEFAULT 'extraccion',
            version_modelo VARCHAR(255) NOT NULL DEFAULT '',
            estado VARCHAR(50) NOT NULL DEFAULT 'pendiente',
            resumen VARCHAR(5000) NOT NULL DEFAULT '',
            datos_json LONGTEXT,
            confianza DOUBLE NOT NULL DEFAULT 0,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_analisis_archivos_archivo (archivo_id),
            CONSTRAINT fk_analisis_archivos
                FOREIGN KEY (archivo_id) REFERENCES archivos_faena(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS ia_memoria (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            pregunta VARCHAR(5000) NOT NULL,
            respuesta LONGTEXT NOT NULL,
            contexto_tipo VARCHAR(50) NOT NULL DEFAULT 'general',
            alcance VARCHAR(50) NOT NULL DEFAULT 'general',
            faena_id INT NOT NULL DEFAULT 0,
            tokens VARCHAR(2000) NOT NULL DEFAULT '',
            fuente VARCHAR(50) NOT NULL DEFAULT 'local',
            creado_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_ia_memoria_tokens (tokens(255)),
            KEY idx_ia_memoria_faena (faena_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS secretario_contexto (
            id INT NOT NULL PRIMARY KEY,
            resumen LONGTEXT NOT NULL,
            actualizado_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS jimmi_jobs (
            id VARCHAR(64) NOT NULL PRIMARY KEY,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            pregunta VARCHAR(4000) NOT NULL DEFAULT '',
            faena_id INT NOT NULL DEFAULT 0,
            modo VARCHAR(50) NOT NULL DEFAULT 'todo',
            resultado_json LONGTEXT,
            error VARCHAR(2000) NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS extracciones_compra (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            origen VARCHAR(50) NOT NULL DEFAULT 'ticket',
            nombre_archivo VARCHAR(255) NOT NULL DEFAULT '',
            proveedor VARCHAR(255) NOT NULL DEFAULT '',
            fecha_documento VARCHAR(32) NOT NULL DEFAULT '',
            faena_id INT NOT NULL DEFAULT 0,
            resumen VARCHAR(2000) NOT NULL DEFAULT '',
            datos_json LONGTEXT,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_extracciones_faena (faena_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS referencias_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            numero VARCHAR(50) NOT NULL DEFAULT '',
            tipo_trabajo VARCHAR(255) NOT NULL DEFAULT '',
            resumen VARCHAR(4000) NOT NULL DEFAULT '',
            datos_json LONGTEXT,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_referencias_faena (faena_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS tiempos_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            categoria VARCHAR(50) NOT NULL,
            inicio VARCHAR(64) NOT NULL DEFAULT '',
            fin VARCHAR(64) NOT NULL DEFAULT '',
            minutos DOUBLE NOT NULL DEFAULT 0,
            origen VARCHAR(20) NOT NULL DEFAULT 'movil',
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_tiempos_faena (faena_id),
            KEY idx_tiempos_fin (fin)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS cobros_faena (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            faena_id INT NOT NULL,
            importe DOUBLE NOT NULL DEFAULT 0,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            nota VARCHAR(2000) NOT NULL DEFAULT '',
            origen VARCHAR(20) NOT NULL DEFAULT 'movil',
            KEY idx_cobros_faena (faena_id),
            CONSTRAINT fk_cobros_faena
                FOREIGN KEY (faena_id) REFERENCES faenas(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS categorias_material (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            nombre VARCHAR(100) NOT NULL,
            orden INT NOT NULL DEFAULT 0,
            UNIQUE KEY uk_categorias_material_nombre (nombre)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS trabajos_ocr (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            estado VARCHAR(20) NOT NULL DEFAULT 'pendiente',
            nombre VARCHAR(255) NOT NULL DEFAULT '',
            object_key VARCHAR(500) NOT NULL DEFAULT '',
            mime VARCHAR(120) NOT NULL DEFAULT '',
            faena_id INT NOT NULL DEFAULT 0,
            resultado_json LONGTEXT,
            error VARCHAR(1000) NOT NULL DEFAULT '',
            creado_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            actualizado_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_trabajos_ocr_estado (estado)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS ocr_pc_vivo (
            id INT NOT NULL PRIMARY KEY,
            visto_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
    ]
    for sentencia in sentencias:
        cursor.execute(sentencia)

    try:
        cursor.execute("ALTER TABLE fotos_faena ADD COLUMN data_base64 LONGTEXT")
    except Exception:
        pass

    _asegurar_columna_fase(cursor, mysql=True)
    _asegurar_columnas_presupuesto(cursor, mysql=True)
    _asegurar_anotaciones_contenido(cursor, mysql=True)
    _asegurar_categorias_material(cursor, mysql=True)


def _asegurar_columnas_presupuesto(cursor, mysql=False):
    """Añade bloque e incluido sin romper partidas ya guardadas."""
    try:
        if mysql:
            cursor.execute("ALTER TABLE presupuestos_faena ADD COLUMN bloque VARCHAR(255) NOT NULL DEFAULT ''")
        else:
            cursor.execute("ALTER TABLE presupuestos_faena ADD COLUMN bloque TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        if mysql:
            cursor.execute("ALTER TABLE presupuestos_faena ADD COLUMN incluido TINYINT NOT NULL DEFAULT 1")
        else:
            cursor.execute("ALTER TABLE presupuestos_faena ADD COLUMN incluido INTEGER DEFAULT 1")
    except Exception:
        pass


def _asegurar_anotaciones_contenido(cursor, mysql=False):
    """En TiDB el contenido era VARCHAR(5000); las notas van en TEXT, como en SQLite."""
    if not mysql:
        return
    try:
        cursor.execute("ALTER TABLE anotaciones MODIFY contenido TEXT NOT NULL")
    except Exception:
        pass


def _asegurar_columna_fase(cursor, mysql=False):
    """Añade fase sin romper datos ya guardados."""
    try:
        if mysql:
            cursor.execute("ALTER TABLE faenas ADD COLUMN fase VARCHAR(32) NOT NULL DEFAULT 'en_proceso'")
        else:
            cursor.execute("ALTER TABLE faenas ADD COLUMN fase TEXT DEFAULT 'en_proceso'")
    except Exception:
        pass
    try:
        cursor.execute(
            "UPDATE faenas SET fase='terminada' WHERE COALESCE(archivada,0)=1 AND (fase IS NULL OR fase='')"
        )
        cursor.execute(
            "UPDATE faenas SET fase='en_proceso' WHERE COALESCE(archivada,0)=0 AND (fase IS NULL OR fase='')"
        )
    except Exception:
        pass


CATEGORIAS_MATERIAL_DEFECTO = [
    ("Trabajo", 1),
    ("Tableros", 2),
    ("Molduras-Maderas", 3),
    ("Herrajes", 4),
    ("Otros", 5),
]

_MAPA_CATEGORIA_MATERIAL = {
    "herraje": "Herrajes",
    "herrajes": "Herrajes",
    "tornilleria": "Herrajes",
    "tornillería": "Herrajes",
    "otro": "Otros",
    "otros": "Otros",
    "consumible": "Otros",
    "cola": "Otros",
    "tablero": "Tableros",
    "tableros": "Tableros",
    "moldura": "Molduras-Maderas",
    "molduras": "Molduras-Maderas",
    "madera": "Molduras-Maderas",
    "maderas": "Molduras-Maderas",
    "molduras-maderas": "Molduras-Maderas",
    "trabajo": "Trabajo",
    "adhesivo": "Adhesivos y colas",
    "adhesivos": "Adhesivos y colas",
}


def _asegurar_categorias_material(cursor, mysql=False):
    """Crea categorías por defecto y unifica nombres viejos sin perder materiales."""
    try:
        if mysql:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS categorias_material (
                    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    nombre VARCHAR(100) NOT NULL,
                    orden INT NOT NULL DEFAULT 0,
                    UNIQUE KEY uk_categorias_material_nombre (nombre)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )
        else:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS categorias_material (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    nombre TEXT NOT NULL UNIQUE,
                    orden INTEGER DEFAULT 0
                )
                """
            )
    except Exception:
        pass
    try:
        cursor.execute("SELECT COUNT(*) FROM categorias_material")
        fila = cursor.fetchone()
        n = 0
        if fila is not None:
            n = int(fila[0] if not isinstance(fila, dict) else list(fila.values())[0])
        if n == 0:
            for nombre, orden in CATEGORIAS_MATERIAL_DEFECTO:
                try:
                    cursor.execute(
                        "INSERT INTO categorias_material (nombre, orden) VALUES (?, ?)",
                        (nombre, orden),
                    )
                except Exception:
                    pass
    except Exception:
        pass
    try:
        cursor.execute("SELECT DISTINCT categoria FROM materiales")
        usadas = cursor.fetchall() or []
        for fila in usadas:
            if isinstance(fila, dict):
                vieja = str(fila.get("categoria") or "").strip()
            else:
                vieja = str(fila[0] if fila else "").strip()
            if not vieja:
                continue
            nueva = _MAPA_CATEGORIA_MATERIAL.get(vieja.lower(), vieja)
            if nueva != vieja:
                try:
                    cursor.execute(
                        "UPDATE materiales SET categoria=? WHERE categoria=?",
                        (nueva, vieja),
                    )
                except Exception:
                    pass
                vieja = nueva
            try:
                cursor.execute("SELECT id FROM categorias_material WHERE nombre=?", (vieja,))
                if not cursor.fetchone():
                    cursor.execute(
                        "INSERT INTO categorias_material (nombre, orden) VALUES (?, ?)",
                        (vieja, 50),
                    )
            except Exception:
                pass
    except Exception:
        pass


def _completar_datos_cliente_en_faenas(cursor, mysql=False):
    """Copia dirección e intermediario del cliente a faenas que los tienen vacíos."""
    try:
        if mysql:
            cursor.execute(
                """
                UPDATE faenas f
                INNER JOIN clientes c ON c.id = f.cliente_id
                SET f.direccion = TRIM(c.direccion)
                WHERE TRIM(COALESCE(f.direccion, '')) = ''
                  AND TRIM(COALESCE(c.direccion, '')) <> ''
                """
            )
            n_dir = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            cursor.execute(
                """
                UPDATE faenas f
                INNER JOIN clientes c ON c.id = f.cliente_id
                SET f.intermediario_id = c.intermediario_id
                WHERE COALESCE(f.intermediario_id, 0) = 0
                  AND COALESCE(c.intermediario_id, 0) <> 0
                """
            )
            n_inter = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        else:
            cursor.execute(
                """
                UPDATE faenas
                SET direccion = (
                    SELECT TRIM(c.direccion) FROM clientes c WHERE c.id = faenas.cliente_id
                )
                WHERE TRIM(COALESCE(direccion, '')) = ''
                  AND EXISTS (
                    SELECT 1 FROM clientes c
                    WHERE c.id = faenas.cliente_id
                      AND TRIM(COALESCE(c.direccion, '')) != ''
                  )
                """
            )
            n_dir = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            cursor.execute(
                """
                UPDATE faenas
                SET intermediario_id = (
                    SELECT c.intermediario_id FROM clientes c WHERE c.id = faenas.cliente_id
                )
                WHERE COALESCE(intermediario_id, 0) = 0
                  AND EXISTS (
                    SELECT 1 FROM clientes c
                    WHERE c.id = faenas.cliente_id
                      AND COALESCE(c.intermediario_id, 0) != 0
                  )
                """
            )
            n_inter = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        if n_dir or n_inter:
            print(f"✓ Faenas completadas con datos del cliente: direccion={n_dir}, intermediario={n_inter}")
    except Exception as exc:
        print(f"completar datos cliente en faenas: {exc}")


def _completar_datos_faenas_en_clientes(cursor, mysql=False):
    """Si el cliente no tiene dirección, la toma de su faena más reciente que sí la tenga."""
    try:
        if mysql:
            cursor.execute(
                """
                UPDATE clientes c
                INNER JOIN (
                    SELECT f.cliente_id, f.direccion
                    FROM faenas f
                    INNER JOIN (
                        SELECT cliente_id, MAX(id) AS max_id
                        FROM faenas
                        WHERE TRIM(COALESCE(direccion, '')) <> ''
                        GROUP BY cliente_id
                    ) u ON u.max_id = f.id
                ) x ON x.cliente_id = c.id
                SET c.direccion = TRIM(x.direccion)
                WHERE TRIM(COALESCE(c.direccion, '')) = ''
                """
            )
            n = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        else:
            cursor.execute(
                """
                UPDATE clientes
                SET direccion = (
                    SELECT TRIM(f.direccion)
                    FROM faenas f
                    WHERE f.cliente_id = clientes.id
                      AND TRIM(COALESCE(f.direccion, '')) != ''
                    ORDER BY f.id DESC
                    LIMIT 1
                )
                WHERE TRIM(COALESCE(direccion, '')) = ''
                  AND EXISTS (
                    SELECT 1 FROM faenas f
                    WHERE f.cliente_id = clientes.id
                      AND TRIM(COALESCE(f.direccion, '')) != ''
                  )
                """
            )
            n = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        if n:
            print(f"✓ Clientes completados con dirección de faenas: {n}")
        return n
    except Exception as exc:
        print(f"completar datos faenas en clientes: {exc}")
        return 0


def inicializar_db():
    os.makedirs(CARPETA_RAIZ, exist_ok=True)
    if _usar_mysql():
        inicializar_sqlite_local()  # siempre mantener SQLite para faenas archivadas
    conn = get_connection()
    cursor = conn.cursor()
    try:
        if _usar_mysql():
            _crear_esquema_mysql(cursor)
            _completar_datos_cliente_en_faenas(cursor, mysql=True)
            _completar_datos_faenas_en_clientes(cursor, mysql=True)
        else:
            _crear_esquema_sqlite(cursor)
            _completar_datos_cliente_en_faenas(cursor, mysql=False)
            _completar_datos_faenas_en_clientes(cursor, mysql=False)
        conn.commit()
    finally:
        conn.close()

    destino = MYSQL_DATABASE if _usar_mysql() else DB_PATH
    print(f"✓ Base de datos lista en: {destino}")


def generar_numero_faena(intermediario_id, cliente_id, conn=None):
    """Número: 1 dígito intermediario + 2 dígitos cliente de ese intermediario + 2 dígitos faena del cliente.
    Sin intermediario la primera cifra es 0. No reescribe números ya guardados.
    """
    cerrar = False
    if conn is None:
        conn = get_connection()
        cerrar = True
    try:
        cli = conn.execute(
            "SELECT intermediario_id FROM clientes WHERE id=?",
            (cliente_id,),
        ).fetchone()
        if cli is not None:
            inter_cli = cli["intermediario_id"]
            if inter_cli is None or inter_cli == "":
                inter_cli = 0
            intermediario_id = inter_cli
        iid = int(intermediario_id or 0)
        if iid < 0:
            iid = 0
        digito_i = 0 if iid == 0 else min(iid, 9)

        filas_cli = conn.execute(
            "SELECT id FROM clientes WHERE COALESCE(intermediario_id, 0) = ? ORDER BY id",
            (iid,),
        ).fetchall()
        indice_cli = 1
        for i, fila in enumerate(filas_cli, start=1):
            if int(fila["id"]) == int(cliente_id):
                indice_cli = i
                break
        indice_cli = min(max(indice_cli, 1), 99)

        filas_f = conn.execute(
            "SELECT numero FROM faenas WHERE cliente_id = ?",
            (cliente_id,),
        ).fetchall()
        max_f = 0
        for fila in filas_f:
            solo = "".join(c for c in str(fila["numero"] or "") if c.isdigit())
            if len(solo) >= 2:
                max_f = max(max_f, int(solo[-2:]))
        indice_f = min(max_f + 1, 99)

        while indice_f <= 99:
            numero = f"{digito_i}{indice_cli:02d}{indice_f:02d}"
            existe = conn.execute("SELECT 1 FROM faenas WHERE numero=?", (numero,)).fetchone()
            if not existe:
                return numero
            indice_f += 1
        return f"{digito_i}{indice_cli:02d}{indice_f}"
    finally:
        if cerrar:
            conn.close()


def crear_carpeta_faena(numero_faena, nombre_cliente):
    nombre_limpio = nombre_cliente.replace(" ", "_")
    nombre_limpio = "".join(c for c in nombre_limpio if c.isalnum() or c == "_")
    nombre_carpeta = f"{numero_faena}_{nombre_limpio}"
    ruta = os.path.join(CARPETA_RAIZ, nombre_carpeta)
    os.makedirs(os.path.join(ruta, "Documentos"), exist_ok=True)
    os.makedirs(os.path.join(ruta, "fotos"), exist_ok=True)
    os.makedirs(os.path.join(ruta, "tickets"), exist_ok=True)
    return ruta