"""Solmax: recordatorios y pedidos a proveedores, con envío por WhatsApp (Bird).

Solo usa la biblioteca estándar de Python.
  - En la PC: SQLite en datos/solmax.db, y la clave de entrada en datos/config.json.
  - En internet: PostgreSQL (variable DATABASE_URL, por ejemplo de Neon).

Variables de entorno (todas opcionales en la PC):
  DATABASE_URL   cadena de conexión de PostgreSQL
  APP_CLAVE      clave para entrar a la web
  SECRETO        para firmar la sesión (si falta, se genera)
  BIRD_API_KEY   clave de la API de Bird (bk_us1_... o bk_eu1_...) para el envío automático
  PORT           puerto (lo pone el hosting automáticamente)
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import db

RAIZ = Path(__file__).resolve().parent
PUBLICO = RAIZ / "public"
CONFIG = RAIZ / "datos" / "config.json"
COOKIE = "solmax"
DURACION_SESION = 30 * 24 * 3600  # 30 días
MAX_CUERPO = 64 * 1024
RE_ID = re.compile(r"^[a-z0-9]{4,40}$")
RE_SLUG = re.compile(r"^[a-z0-9]([a-z0-9_-]*[a-z0-9])?$")
ESTADOS = ("pendiente", "enviado", "recibido")
# unidad de cada producto: (singular, plural)
UNIDADES = {"u": ("unidad", "unidades"), "pack": ("pack", "packs"), "caja": ("caja", "cajas"), "bulto": ("bulto", "bultos")}


def item_texto(i):
    """'6 x Coca 2,25L' para unidades; '3 packs (x6) Coca 2,25L' para packs, cajas y bultos."""
    c, u = i.get("c", ""), i.get("u") if i.get("u") in UNIDADES else "u"
    if u == "u":
        return (f"{c} x " if c else "") + i["p"]
    nombre = UNIDADES[u][0 if c == "1" else 1]
    return (f"{c} " if c else "") + nombre + (f" (x{i['x']})" if i.get("x") else "") + " " + i["p"]


def ahora():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cargar_claves():
    """Clave de entrada y secreto de sesión: de las variables de entorno o de datos/config.json."""
    clave = os.environ.get("APP_CLAVE", "").strip()
    secreto = os.environ.get("SECRETO", "").strip()
    if clave and secreto:
        return clave, secreto.encode()
    CONFIG.parent.mkdir(exist_ok=True)
    datos = {}
    if CONFIG.exists():
        try:
            datos = json.loads(CONFIG.read_text(encoding="utf-8"))
        except ValueError:
            datos = {}
    cambio = False
    if not datos.get("clave"):
        datos["clave"] = secrets.token_urlsafe(9)
        cambio = True
    if not datos.get("secreto"):
        datos["secreto"] = secrets.token_hex(32)
        cambio = True
    if cambio:
        CONFIG.write_text(json.dumps(datos, indent=2), encoding="utf-8")
    return clave or datos["clave"], (secreto or datos["secreto"]).encode()


CLAVE, SECRETO = cargar_claves()
BIRD_KEY = os.environ.get("BIRD_API_KEY", "").strip()


# ---------- sesión ----------
def firmar(texto):
    return hmac.new(SECRETO, texto.encode(), hashlib.sha256).hexdigest()


def crear_token():
    vence = str(int(time.time()) + DURACION_SESION)
    return vence + "." + firmar(vence)


def token_valido(token):
    try:
        vence, firma = token.split(".", 1)
        return hmac.compare_digest(firma, firmar(vence)) and int(vence) > time.time()
    except (ValueError, AttributeError):
        return False


class Limite:
    """Frena los intentos de clave repetidos desde una misma IP."""

    def __init__(self, maximo, ventana_seg):
        self.maximo, self.ventana = maximo, ventana_seg
        self.hits, self.lock = {}, threading.Lock()

    def permitir(self, clave):
        t = time.time()
        with self.lock:
            lista = [h for h in self.hits.get(clave, []) if t - h < self.ventana]
            ok = len(lista) < self.maximo
            if ok:
                lista.append(t)
            self.hits[clave] = lista
            return ok


LIMITE_LOGIN = Limite(8, 15 * 60)


# ---------- validación ----------
def texto(v, maximo):
    return str(v if v is not None else "").strip()[:maximo]


def limpiar_recordatorio(d, previo):
    dias = sorted({int(x) for x in d.get("dias", []) if str(x).isdigit() and 0 <= int(x) <= 6})
    prov = texto(d.get("prov"), 80)
    if not prov or not dias:
        raise ValueError("Falta el proveedor o los días.")
    hechos = {k: True for k, v in (d.get("hechos") or {}).items() if re.match(r"^\d{4}-\d{2}-\d{2}$", str(k)) and v}
    return {
        "prov": prov,
        "dias": dias,
        "nota": texto(d.get("nota"), 200),
        "hechos": dict(sorted(hechos.items())[-40:]),
        "creado": (previo or {}).get("creado") or ahora(),
    }


def limpiar_pedido(d, previo):
    prov = texto(d.get("prov"), 80)
    fecha = texto(d.get("fecha"), 10)
    if not prov or not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        raise ValueError("Falta el proveedor o la fecha.")
    items = []
    for i in d.get("items") or []:
        if not isinstance(i, dict):
            continue
        p = texto(i.get("p"), 80)
        if p:
            u = i.get("u") if i.get("u") in UNIDADES else "u"
            x = re.sub(r"\D", "", texto(i.get("x"), 6)) if u != "u" else ""
            items.append({"p": p, "c": texto(i.get("c"), 12), "u": u, "x": x})
    libre = str(d.get("texto") or "").replace("\r\n", "\n").strip()[:2000]
    if not items and not libre:
        raise ValueError("El pedido está vacío: escribí los productos.")
    if len(items) > 100:
        raise ValueError("El pedido puede tener hasta 100 productos.")
    estado = d.get("estado") if d.get("estado") in ESTADOS else "pendiente"
    out = {
        "prov": prov,
        "fecha": fecha,
        "items": items,
        "texto": libre,  # pedido escrito "todo junto"
        "nota": texto(d.get("nota"), 300),
        "estado": estado,
        "creado": (previo or {}).get("creado") or ahora(),
    }
    if previo and previo.get("envio"):
        out["envio"] = previo["envio"]  # el resultado del envío solo lo escribe el servidor
    return out


def limpiar_config(d):
    tpl = texto(d.get("bTpl"), 63) or "pedido_nuevo"
    if not RE_SLUG.match(tpl):
        raise ValueError("La plantilla va en minúsculas, sin espacios.")
    return {
        "wa": texto(d.get("wa"), 25),
        "bAuto": bool(d.get("bAuto")),
        "bFrom": texto(d.get("bFrom"), 25),
        "bTpl": tpl,
        "bLang": texto(d.get("bLang"), 10) or "es",
    }


# ---------- Bird ----------
DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sept", "oct", "nov", "dic"]


def fecha_corta(iso):
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
        return f"{DIAS[d.weekday()]}, {d.day} {MESES[d.month - 1]}"
    except ValueError:
        return iso


def e164(n):
    """Número con código de país. Los celulares argentinos se completan: 2241 623504 -> +5492241623504."""
    crudo = (n or "").strip()
    d = re.sub(r"\D", "", crudo)
    if d.startswith("00"):
        return "+" + d[2:]
    if not crudo.startswith("+"):
        d = d.lstrip("0")
        if len(d) == 10:
            d = "549" + d
        elif len(d) == 11 and d.startswith("9"):
            d = "54" + d
    if len(d) == 12 and d.startswith("54"):
        d = "549" + d[2:]
    return "+" + d


def detalle_bird(info):
    """Motivo del rechazo: Bird lo manda dentro de "error", con los campos que fallaron en "details"."""
    err = info.get("error") if isinstance(info, dict) else None
    if not isinstance(err, dict):
        return ""
    partes = [str(err.get("message") or err.get("name") or "")]
    for x in (err.get("details") or [])[:3]:
        if isinstance(x, dict):
            partes.append(f"{x.get('param', '')}: {x.get('message', '')}")
    if err.get("code"):
        partes.append(f"({err['code']})")
    return " ".join(p for p in partes if p)


def plano(s):
    return re.sub(r"\s+", " ", s or "").strip()


def enviar_bird(cfg, id_, pedido, clave_idem):
    """Manda el pedido por WhatsApp con la plantilla aprobada. Devuelve el id del mensaje o lanza RuntimeError."""
    if not BIRD_KEY:
        raise RuntimeError("Falta configurar BIRD_API_KEY en el servidor.")
    m = re.match(r"^bk_([a-z]{2}\d)_", BIRD_KEY)
    host = f"https://{m.group(1) if m else 'us1'}.platform.bird.com"
    # WhatsApp no deja saltos de línea en los datos de la plantilla: cada renglón se separa con "; "
    partes = [r.strip() for r in (pedido.get("texto") or "").split("\n") if r.strip()]
    partes += [item_texto(i) for i in pedido["items"]]
    productos = plano("; ".join(partes))[:900]
    cuerpo = {
        "from": e164(cfg["bFrom"]),
        "to": e164(cfg["wa"]),
        "template": {
            "slug": cfg["bTpl"],
            "language": cfg.get("bLang") or "es",
            "parameters": {
                "proveedor": plano(pedido["prov"]),
                "fecha": fecha_corta(pedido["fecha"]),
                "productos": productos,
                "nota": plano(pedido.get("nota")) or "-",
            },
        },
        "reference": "pedido-" + id_,
    }
    req = urllib.request.Request(
        host + "/v1/whatsapp/messages",
        data=json.dumps(cuerpo).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + BIRD_KEY,
            "Content-Type": "application/json",
            "Idempotency-Key": clave_idem,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}").get("id", "")
    except urllib.error.HTTPError as e:
        try:
            detalle = detalle_bird(json.loads(e.read() or b"{}"))
        except ValueError:
            detalle = ""
        raise RuntimeError(f"Bird respondió {e.code}. {detalle}".strip()) from None
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError("No hubo respuesta de Bird. Puede que se haya enviado igual: revisá WhatsApp.") from None


# ---------- servidor ----------
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(PUBLICO), **kw)

    def log_message(self, fmt, *args):
        if "/api/" in (self.path or ""):
            super().log_message(fmt, *args)

    def ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() if fwd else self.client_address[0]

    def es_https(self):
        return self.headers.get("X-Forwarded-Proto", "") == "https"

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data:; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'",
        )
        if self.es_https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        if not urlparse(self.path).path.startswith("/api/"):
            # que el navegador pregunte siempre si hay una versión nueva de la página
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def enviar_json(self, datos, estado=200, extra=None):
        cuerpo = json.dumps(datos, ensure_ascii=False).encode()
        self.send_response(estado)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(cuerpo)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(cuerpo)

    def error_json(self, msg, estado=400):
        self.enviar_json({"error": msg}, estado)

    def leer_json(self):
        largo = int(self.headers.get("Content-Length") or 0)
        if largo > MAX_CUERPO:
            raise ValueError("Demasiados datos.")
        try:
            d = json.loads(self.rfile.read(largo) or b"{}")
        except ValueError:
            raise ValueError("Datos inválidos.") from None
        if not isinstance(d, dict):
            raise ValueError("Datos inválidos.")
        return d

    def sesion_ok(self):
        for parte in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = parte.strip().partition("=")
            if k == COOKIE and token_valido(v):
                return True
        return False

    def cookie(self, valor, edad):
        seguro = "; Secure" if self.es_https() else ""
        return f"{COOKIE}={valor}; Path=/; Max-Age={edad}; HttpOnly; SameSite=Strict{seguro}"

    # --- GET ---
    def do_GET(self):
        ruta = urlparse(self.path).path
        if ruta == "/api/salud":
            return self.enviar_json({"ok": True, "motor": db.MOTOR})
        if ruta == "/api/sesion":
            return self.enviar_json({"ok": self.sesion_ok()})
        if ruta == "/api/datos":
            if not self.sesion_ok():
                return self.error_json("Tenés que entrar de nuevo.", 401)
            with db.transaccion() as c:
                datos = {
                    "recordatorios": c.todos("recordatorios"),
                    "pedidos": c.todos("pedidos"),
                    "config": c.ajuste("config", {}),
                }
            datos["bird"] = bool(BIRD_KEY)
            return self.enviar_json(datos)
        if ruta.startswith("/api/"):
            return self.error_json("No existe.", 404)
        if ruta in ("/", ""):
            self.path = "/index.html"
        return super().do_GET()

    def do_HEAD(self):
        if urlparse(self.path).path.startswith("/api/"):
            self.send_response(405)
            self.end_headers()
            return
        super().do_HEAD()

    # --- escritura ---
    def escribir(self, metodo):
        ruta = urlparse(self.path).path
        # Las escrituras exigen esta cabecera: un formulario de otro sitio no la puede mandar.
        if self.headers.get("X-Solmax") != "1":
            return self.error_json("Pedido no permitido.", 403)
        try:
            if ruta == "/api/login" and metodo == "POST":
                if not LIMITE_LOGIN.permitir(self.ip()):
                    return self.error_json("Demasiados intentos. Probá en 15 minutos.", 429)
                d = self.leer_json()
                if not hmac.compare_digest(str(d.get("clave", "")).encode(), CLAVE.encode()):
                    return self.error_json("Clave incorrecta.", 401)
                return self.enviar_json({"ok": True}, extra={"Set-Cookie": self.cookie(crear_token(), DURACION_SESION)})
            if ruta == "/api/logout" and metodo == "POST":
                return self.enviar_json({"ok": True}, extra={"Set-Cookie": self.cookie("", 0)})

            if not self.sesion_ok():
                return self.error_json("Tenés que entrar de nuevo.", 401)

            if ruta == "/api/config" and metodo == "PUT":
                cfg = limpiar_config(self.leer_json())
                with db.transaccion() as c:
                    c.guardar_ajuste("config", cfg)
                return self.enviar_json(cfg)

            m = re.match(r"^/api/(recordatorios|pedidos)/([^/]+)(/whatsapp)?$", ruta)
            if not m or not RE_ID.match(m.group(2)):
                return self.error_json("No existe.", 404)
            col, id_, wa = m.group(1), m.group(2), m.group(3)

            if wa:
                if col != "pedidos" or metodo != "POST":
                    return self.error_json("No existe.", 404)
                return self.enviar_whatsapp(id_)
            if metodo == "DELETE":
                with db.transaccion() as c:
                    c.borrar(col, id_)
                return self.enviar_json({"ok": True})
            if metodo == "PUT":
                d = self.leer_json()
                with db.transaccion() as c:
                    previo = c.leer(col, id_)
                    limpio = limpiar_recordatorio(d, previo) if col == "recordatorios" else limpiar_pedido(d, previo)
                    c.guardar(col, id_, limpio, ahora())
                return self.enviar_json(limpio)
            return self.error_json("Método no permitido.", 405)
        except ValueError as e:
            return self.error_json(str(e))

    def enviar_whatsapp(self, id_):
        d = self.leer_json()
        clave_idem = texto(d.get("clave"), 80) or f"pedido-{id_}-{int(time.time())}"
        with db.transaccion() as c:
            pedido = c.leer("pedidos", id_)
            cfg = c.ajuste("config", {})
        if not pedido:
            return self.error_json("Ese pedido no existe.", 404)
        if not (cfg.get("wa") and cfg.get("bFrom") and cfg.get("bTpl")):
            return self.error_json("Faltan datos de WhatsApp: número del dueño, número que envía o plantilla.")
        try:
            msg = enviar_bird(cfg, id_, pedido, clave_idem)
            envio = {"ok": True, "at": ahora(), "msg": msg}
            error = None
        except RuntimeError as e:
            envio = {"ok": False, "at": ahora(), "err": str(e)[:200]}
            error = str(e)
        with db.transaccion() as c:
            actual = c.leer("pedidos", id_) or pedido
            actual["envio"] = envio
            if envio["ok"]:
                actual["estado"] = "enviado"
            c.guardar("pedidos", id_, actual, ahora())
        if error:
            return self.enviar_json({"error": error, "pedido": actual}, 502)
        return self.enviar_json({"ok": True, "pedido": actual})

    def do_POST(self):
        self.escribir("POST")

    def do_PUT(self):
        self.escribir("PUT")

    def do_DELETE(self):
        self.escribir("DELETE")


def main():
    ap = argparse.ArgumentParser(description="Servidor de Solmax")
    ap.add_argument("--puerto", type=int, default=int(os.environ.get("PORT", 8000)))
    ap.add_argument("--red", action="store_true", help="abrir para otros equipos de la misma red")
    args = ap.parse_args()
    db.iniciar()
    en_hosting = bool(os.environ.get("PORT"))
    host = "0.0.0.0" if (args.red or en_hosting) else "127.0.0.1"
    srv = ThreadingHTTPServer((host, args.puerto), Handler)
    print(f"Solmax andando en http://localhost:{args.puerto}  (base: {db.MOTOR})")
    if not os.environ.get("APP_CLAVE"):
        print(f"Clave para entrar: {CLAVE}  (está en datos/config.json)")
    print("Envío automático por Bird:", "activo" if BIRD_KEY else "sin BIRD_API_KEY")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")


if __name__ == "__main__":
    main()
