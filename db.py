"""Acceso a la base de datos.

- Si existe la variable de entorno DATABASE_URL (postgres://...), usa PostgreSQL (por ejemplo Neon).
- Si no, usa un archivo SQLite local en datos/solmax.db (ideal para probar en la PC).

Cada recordatorio y cada pedido se guarda como una fila con sus datos en JSON.
Las consultas se escriben una sola vez con '?' como marcador y funcionan en los dos motores.
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
ES_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))
SQLITE_PATH = Path(__file__).resolve().parent / "datos" / "solmax.db"

COLECCIONES = ("recordatorios", "pedidos")

ESQUEMA = """
CREATE TABLE IF NOT EXISTS recordatorios (
    id TEXT PRIMARY KEY,
    datos TEXT NOT NULL,
    actualizado TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pedidos (
    id TEXT PRIMARY KEY,
    datos TEXT NOT NULL,
    actualizado TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ajustes (
    clave TEXT PRIMARY KEY,
    valor TEXT
)
"""


class _Cursor:
    def __init__(self, con):
        self.con = con

    def q(self, sql, params=()):
        """Ejecuta una consulta y devuelve una lista de dicts (vacía si no es un SELECT)."""
        if ES_POSTGRES:
            cur = self.con.execute(sql.replace("?", "%s"), params)
            return cur.fetchall() if cur.description else []
        cur = self.con.execute(sql, params)
        return [dict(r) for r in cur.fetchall()] if cur.description else []

    def uno(self, sql, params=()):
        filas = self.q(sql, params)
        return filas[0] if filas else None

    # --- documentos (recordatorios / pedidos) ---
    def todos(self, col):
        assert col in COLECCIONES
        return {r["id"]: json.loads(r["datos"]) for r in self.q(f"SELECT id, datos FROM {col}")}

    def leer(self, col, id_):
        assert col in COLECCIONES
        r = self.uno(f"SELECT datos FROM {col} WHERE id = ?", (id_,))
        return json.loads(r["datos"]) if r else None

    def guardar(self, col, id_, datos, cuando):
        assert col in COLECCIONES
        txt = json.dumps(datos, ensure_ascii=False)
        self.q(
            f"INSERT INTO {col} (id, datos, actualizado) VALUES (?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET datos = excluded.datos, actualizado = excluded.actualizado",
            (id_, txt, cuando),
        )

    def borrar(self, col, id_):
        assert col in COLECCIONES
        self.q(f"DELETE FROM {col} WHERE id = ?", (id_,))

    # --- ajustes ---
    def ajuste(self, clave, defecto=None):
        r = self.uno("SELECT valor FROM ajustes WHERE clave = ?", (clave,))
        return json.loads(r["valor"]) if r and r["valor"] is not None else defecto

    def guardar_ajuste(self, clave, valor):
        self.q(
            "INSERT INTO ajustes (clave, valor) VALUES (?, ?) "
            "ON CONFLICT (clave) DO UPDATE SET valor = excluded.valor",
            (clave, json.dumps(valor, ensure_ascii=False)),
        )


if ES_POSTGRES:
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    _pool = ConnectionPool(
        DATABASE_URL,
        min_size=1,
        max_size=5,
        kwargs={"row_factory": dict_row},
        check=ConnectionPool.check_connection,  # Neon cierra conexiones inactivas: se verifican antes de usarlas
        open=True,
    )

    @contextmanager
    def transaccion():
        """Todo lo que se hace adentro se confirma junto (o se deshace si hay un error)."""
        with _pool.connection() as con:
            yield _Cursor(con)

    def iniciar():
        with transaccion() as c:
            for sentencia in ESQUEMA.split(";"):
                if sentencia.strip():
                    c.q(sentencia)

    MOTOR = "postgres"

else:

    def _conectar():
        con = sqlite3.connect(SQLITE_PATH, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    @contextmanager
    def transaccion():
        con = _conectar()
        try:
            with con:  # commit al salir, rollback si hay excepción
                yield _Cursor(con)
        finally:
            con.close()

    def iniciar():
        SQLITE_PATH.parent.mkdir(exist_ok=True)
        con = _conectar()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(ESQUEMA)
        finally:
            con.close()

    MOTOR = "sqlite"
