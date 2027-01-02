import os
import re
import json
import html
import base64
import hashlib
import requests
import io
import random
import smtplib
import ssl
import threading
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from email.message import EmailMessage
import cloudinary
import cloudinary.uploader
import psycopg2
from psycopg2.extras import DictCursor
from flask import Flask, jsonify, render_template, request, redirect, url_for, session, Response
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(32).hex()

# 🐘 CONFIGURACIÓN DE POSTGRESQL EXTERNA (Supabase)
DATABASE_URL = os.environ.get("DATABASE_URL")

OPENROUTER_API_KEY = os.environ.get("DIAMANTKEY", "")

# 🔒 CONTRASEÑA ADMINISTRADOR PARA MANDAR LA UPDATE Y GESTIONAR CUENTAS DESDE LA WEB
ADMIN_PASSWORD_UPDATE = os.environ.get("ADMIN_PASSWORD_UPDATE") or os.urandom(24).hex()

# 📧 CONFIGURACIÓN BREVO API (HTTPS) + RESPALDO SMTP
BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = os.environ.get("SMTP_USER", "diamant.company1936@gmail.com").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
BREVO_SENDER_EMAIL = (os.environ.get("BREVO_SENDER_EMAIL") or SMTP_USER or "").strip()
BREVO_SENDER_NAME = (os.environ.get("BREVO_SENDER_NAME") or "Diamant Store").strip()

# 🌟 CONFIGURACIÓN DE CLOUDINARY
cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME", "dwoaq0vf6"),
    api_key=os.environ.get("CLOUDINARY_API_KEY", ""),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET", ""),
    secure=True
)

# Diccionario en memoria para códigos 2FA temporales
codigos_2fa_temporales = {}
_hilo_promos_iniciado = False
_hilo_lanzamiento_iniciado = False
_hilo_mantenimiento_iniciado = False

# 🛠️ MODO MANTENIMIENTO (automático durante el bot o manual por env/API)
AUTO_PURGE_SOSPECHOSAS = os.environ.get("AUTO_PURGE_SOSPECHOSAS", "0").strip() == "1"
MANTENIMIENTO_FORZADO_ENV = os.environ.get("MANTENIMIENTO_ACTIVO", "0").strip() == "1"
_estado_mantenimiento = {
    "activo": MANTENIMIENTO_FORZADO_ENV,
    "motivo": "Mantenimiento manual activado por entorno." if MANTENIMIENTO_FORZADO_ENV else "",
    "desde_utc": datetime.now(timezone.utc).isoformat() if MANTENIMIENTO_FORZADO_ENV else None,
    "por_bot": False,
}


def set_mantenimiento(activo, motivo="", por_bot=False):
    _estado_mantenimiento["activo"] = bool(activo)
    _estado_mantenimiento["motivo"] = (motivo or "").strip()
    _estado_mantenimiento["desde_utc"] = datetime.now(timezone.utc).isoformat() if activo else None
    _estado_mantenimiento["por_bot"] = bool(por_bot) if activo else False


def esta_en_mantenimiento():
    return bool(MANTENIMIENTO_FORZADO_ENV or _estado_mantenimiento.get("activo"))


def _obtener_brevo_config():
    api_key = (os.environ.get("BREVO_API_KEY") or BREVO_API_KEY or "").strip()
    sender_email = (os.environ.get("BREVO_SENDER_EMAIL") or BREVO_SENDER_EMAIL or os.environ.get("SMTP_USER") or SMTP_USER or "").strip()
    sender_name = (os.environ.get("BREVO_SENDER_NAME") or BREVO_SENDER_NAME or "Diamant Store").strip()
    return api_key, sender_email, sender_name


def _enviar_via_brevo_api(destinatario, asunto, texto_plano, cuerpo_html=None, nombre_remitente=None, sesion_http=None):
    api_key, sender_email, sender_name = _obtener_brevo_config()
    remitente_nombre = (nombre_remitente or sender_name or "Diamant Store").strip()

    if not api_key:
        return False, "BREVO_API_KEY no configurada"
    if not sender_email:
        return False, "BREVO_SENDER_EMAIL no configurado"
    if not destinatario:
        return False, "Destinatario faltante"

    payload = {
        "sender": {
            "name": remitente_nombre,
            "email": sender_email,
        },
        "to": [
            {"email": destinatario}
        ],
        "subject": asunto,
        "textContent": texto_plano,
    }
    if cuerpo_html:
        payload["htmlContent"] = cuerpo_html

    headers = {
        "accept": "application/json",
        "api-key": api_key,
        "content-type": "application/json",
    }

    try:
        cliente = sesion_http if sesion_http is not None else requests
        resp = cliente.post(
            BREVO_API_URL,
            json=payload,
            headers=headers,
            timeout=15,
        )
        if 200 <= resp.status_code < 300:
            return True, ""

        detalle_api = (resp.text or "").strip()
        detalle = f"HTTP {resp.status_code}: {detalle_api[:220]}"
        print(f"❌ Error Brevo enviando a {destinatario}: {detalle}")
        return False, detalle
    except Exception as e:
        detalle = f"{type(e).__name__}: {e}"
        print(f"❌ Excepción Brevo enviando a {destinatario}: {detalle}")
        return False, detalle


def conectar_db(usar_dict=False):
    """Helper seguro para conectar a Supabase PostgreSQL con SSL"""
    if not DATABASE_URL:
        raise ValueError("Error crítico: La variable de entorno DATABASE_URL no está configurada en Render.")
    url_final = DATABASE_URL
    if "sslmode=" not in url_final:
        separador = "&" if "?" in url_final else "?"
        url_final = f"{url_final}{separador}sslmode=require"
    if usar_dict:
        return psycopg2.connect(url_final, cursor_factory=DictCursor)
    return psycopg2.connect(url_final)


def inicializar_base_datos():
    """Crea las tablas y columnas necesarias en PostgreSQL al arrancar"""
    try:
        conexion = conectar_db()
        cursor = conexion.cursor()

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS aplicaciones (
                id SERIAL PRIMARY KEY,
                nombre TEXT NOT NULL,
                version TEXT NOT NULL,
                descripcion TEXT,
                categoria TEXT,
                codigo_fuente TEXT,
                autor TEXT,
                url_descarga TEXT,
                pagina_web TEXT,
                fecha_subida TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('ALTER TABLE aplicaciones ADD COLUMN IF NOT EXISTS pagina_web TEXT')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS usuarios (
                username TEXT PRIMARY KEY,
                password TEXT NOT NULL,
                correo_recuperacion TEXT,
                mote TEXT,
                avatar_url TEXT,
                estado_cuenta TEXT DEFAULT 'activa'
            )
        ''')
        cursor.execute('ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS mote TEXT')
        cursor.execute('ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS avatar_url TEXT')
        cursor.execute("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS estado_cuenta TEXT DEFAULT 'activa'")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ota_version (
                id INTEGER PRIMARY KEY,
                version TEXT NOT NULL,
                url_zip TEXT NOT NULL
            )
        ''')

        cursor.execute('SELECT COUNT(*) FROM ota_version')
        if cursor.fetchone()[0] == 0:
            cursor.execute('''
                INSERT INTO ota_version (id, version, url_zip)
                VALUES (1, '1.0.0 bf3', '')
            ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS historial_promos (
                id SERIAL PRIMARY KEY,
                clave_ciclo TEXT UNIQUE NOT NULL,
                temporada TEXT NOT NULL,
                enviados INTEGER DEFAULT 0,
                fecha_envio TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS carrusel_slides (
                id SERIAL PRIMARY KEY,
                etiqueta TEXT NOT NULL,
                titulo TEXT NOT NULL,
                subtitulo TEXT,
                app_vinculada TEXT,
                color TEXT DEFAULT '#00d2ff',
                orden INTEGER DEFAULT 0,
                activo BOOLEAN DEFAULT TRUE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS lanzamiento_programado (
                id INTEGER PRIMARY KEY,
                version TEXT NOT NULL,
                url_zip TEXT NOT NULL,
                fecha_objetivo_utc TIMESTAMP WITH TIME ZONE NOT NULL,
                estado TEXT DEFAULT 'pendiente'
            )
        ''')

        cursor.execute('ALTER TABLE carrusel_slides ADD COLUMN IF NOT EXISTS imagen_url TEXT')
        cursor.execute('ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS vip BOOLEAN DEFAULT FALSE')
        cursor.execute('ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS strikes INTEGER DEFAULT 0')
        cursor.execute('ALTER TABLE aplicaciones ADD COLUMN IF NOT EXISTS bloqueada BOOLEAN DEFAULT FALSE')
        cursor.execute('''CREATE TABLE IF NOT EXISTS iconos (
            clave TEXT NOT NULL, autor TEXT NOT NULL, url TEXT NOT NULL, PRIMARY KEY (clave, autor))''')
        cursor.execute('ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS cumple TEXT')
        cursor.execute('''CREATE TABLE IF NOT EXISTS monedas (
            username TEXT NOT NULL, cantidad INTEGER NOT NULL, clave TEXT NOT NULL, motivo TEXT,
            fecha TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (username, clave))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS dlcs (
            id SERIAL PRIMARY KEY, app_clave TEXT NOT NULL, autor TEXT NOT NULL, nombre TEXT NOT NULL,
            descripcion TEXT, precio INTEGER NOT NULL DEFAULT 0, codigo TEXT NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS compras (
            username TEXT NOT NULL, dlc_id INTEGER NOT NULL, fecha TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (username, dlc_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS codigos_2fa (
            username TEXT PRIMARY KEY, codigo_hash TEXT NOT NULL, expira TIMESTAMPTZ NOT NULL,
            enviado TIMESTAMPTZ NOT NULL, intentos INTEGER DEFAULT 0)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS dispositivos (
            username TEXT NOT NULL, device_id TEXT NOT NULL, nombre TEXT, session_hash TEXT,
            confirm_hash TEXT, revoke_hash TEXT, login_count INTEGER DEFAULT 0, status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ, correo_enviado TIMESTAMPTZ,
            PRIMARY KEY (username, device_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS descargas (
            id SERIAL PRIMARY KEY, clave TEXT NOT NULL,
            fecha TIMESTAMPTZ NOT NULL DEFAULT NOW())''')
        conexion.commit()
        cursor.close()
        conexion.close()
        print("🐘 Base de datos PostgreSQL (Supabase) inicializada con éxito.")
    except Exception as e:
        print(f"❌ Error grave al inicializar la base de datos: {e}")


def normalizar_username(cuenta_o_user):
    limpio = (cuenta_o_user or "").strip().lower()
    if "@diamantaccount.com" in limpio:
        limpio = limpio.replace("@diamantaccount.com", "")
    return limpio.strip()


def enviar_correo_smtp(destinatario, codigo_token):
    """Envía el token de verificación de 6 dígitos vía Brevo API (con respaldo SMTP si no hay API key)"""
    cuerpo_2fa = (
        f"Hola,\n\nTu código de verificación de seguridad para Diamant Account (@diamantaccount.com) es:\n\n"
        f"{codigo_token}\n\nEste código expira en 120 segundos.\n\nAtentamente,\nDiamant OS Kernel Security"
    )
    asunto_2fa = "🔒 Código de Verificación - Diamant Account"

    api_key, _, _ = _obtener_brevo_config()
    if api_key:
        ok_api, err_api = _enviar_via_brevo_api(
            destinatario=destinatario,
            asunto=asunto_2fa,
            texto_plano=cuerpo_2fa,
            nombre_remitente="Diamant OS Security"
        )
        if ok_api:
            return True
        print(f"⚠️ Falló envío 2FA por Brevo ({err_api}), intentando respaldo SMTP...")

    if not SMTP_PASS:
        print("⚠️ Advertencia: BREVO_API_KEY y SMTP_PASS no están configuradas.")
        return False
    try:
        msg = EmailMessage()
        msg.set_content(cuerpo_2fa)
        msg['Subject'] = asunto_2fa
        msg['From'] = SMTP_USER
        msg['To'] = destinatario

        context = ssl.create_default_context()
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=20) as server:
            server.starttls(context=context)
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True
    except Exception as e:
        print(f"❌ Error enviando correo 2FA: {e}")
        return False


def _pagina_mantenimiento_html():
    motivo = html.escape(_estado_mantenimiento.get("motivo") or "El bot está limpiando paquetes duplicados y optimizando la nube.")
    desde = html.escape(_estado_mantenimiento.get("desde_utc") or "")
    origen = "Bot automático" if _estado_mantenimiento.get("por_bot") else "Administración"
    return f"""
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <meta http-equiv="refresh" content="20">
        <title>En Mantenimiento // Diamant Cloud</title>
        <style>
            * {{ box-sizing: border-box; }}
            body {{
                margin: 0; min-height: 100vh; display: grid; place-items: center;
                font-family: 'Segoe UI', system-ui, sans-serif;
                background: radial-gradient(circle at 50% 20%, #1e293b 0%, #090d16 65%, #05070d 100%);
                color: #f8fafc; padding: 24px;
            }}
            .card {{
                max-width: 560px; width: 100%; background: #131620;
                border: 1px solid #2a334a; border-radius: 22px; padding: 34px 28px;
                text-align: center; box-shadow: 0 20px 50px rgba(0,0,0,0.5);
            }}
            .badge {{
                display: inline-block; padding: 5px 14px; border-radius: 999px;
                background: rgba(245, 158, 11, 0.16); border: 1px solid rgba(245, 158, 11, 0.45);
                color: #fcd34d; font-size: 12px; font-weight: 800; letter-spacing: 0.08em;
                text-transform: uppercase; margin-bottom: 14px;
            }}
            h1 {{ margin: 0 0 10px; font-size: 30px; }}
            p {{ margin: 0 0 18px; color: #cbd5e1; line-height: 1.55; }}
            .meta {{ font-size: 12.5px; color: #94a3b8; margin-bottom: 22px; }}
            a {{
                display: inline-block; padding: 11px 18px; border-radius: 11px;
                background: linear-gradient(90deg, #0a6ef2, #00d2ff);
                color: #050912; font-weight: 800; text-decoration: none;
            }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="badge">🛠️ Web en mantenimiento</div>
            <h1>Diamant Cloud está en mantenimiento</h1>
            <p>{motivo}</p>
            <div class="meta">Origen: {origen}{f" • Desde: {desde}" if desde else ""} • Se recarga sola cada 20s</div>
            <a href="/diamant-ui">Ver Diamant UI 1.0.0</a>
        </div>
    </body>
    </html>
    """, 503


# ===== CORTE DE BETAS =====
FECHA_CORTE_BETAS = datetime.fromisoformat(
    os.environ.get("FECHA_CORTE_BETAS", "2027-02-01T00:00:00-03:00"))
_RUTA_CLIENTE = re.compile(
    r"^(/api/apps|/api/apps/subir|/api/apps/\d+/codigo|/api/store/promo|/appactualizacion"
    r"|/api/v1/assistant"
    r"|/api/diamant_account/(check|auth|verify_2fa|register|perfil|actualizar_perfil|change-password)"
    r"|/auth/(verify-code|session-status|resend-confirmation))$")


def _credencial_valida():
    v = (request.headers.get("X-Diamant-Version") or "").strip().lower()
    m = re.match(r"(\d+)\.\d+", v)
    return bool(m) and int(m.group(1)) >= 1 and "beta" not in v and "bf" not in v


@app.before_request
def _corte_betas():
    if datetime.now(timezone.utc) < FECHA_CORTE_BETAS or not _RUTA_CLIENTE.match(request.path):
        return None
    # Los navegadores envían Sec-Fetch-Mode: la web sigue funcionando
    if request.headers.get("Sec-Fetch-Mode") or _credencial_valida():
        return None
    return jsonify({"ok": False, "code": "BETA_DISCONTINUADA",
                    "error": "Esta beta ya no tiene soporte. Actualiza a Diamant UI 1.0.0.",
                    "message": "Actualiza a Diamant UI 1.0.0."}), 426


@app.after_request
def _cabeceras(resp):
    if request.path in ("/version.txt", "/update.zip"):
        resp.headers["Cache-Control"] = "no-store"
    if resp.status_code == 503:
        resp.headers["Retry-After"] = "60"
    return resp


@app.before_request
def _middleware_mantenimiento():
    if not esta_en_mantenimiento():
        return None
    ruta = request.path or "/"
    rutas_permitidas = (
        "/api/mantenimiento/",
        "/panel_sospechosas",
        "/panel_update",
        "/panel_promos",
        "/panel_apps",
        "/panel_cuentas",
        "/api/bot/",
        "/api/diamant_account/estado_cuenta",
        "/api/store/enviar_promo",
        "/finalizar_lanzamiento_programado",
        "/finalizar_update_ota",
        "/subir_parte_ota",
    )
    if any(ruta.startswith(p) for p in rutas_permitidas):
        return None
    if ruta.startswith("/api/"):
        return jsonify({
            "ok": False,
            "mantenimiento": True,
            "error": "La web está en mantenimiento en este momento.",
            "motivo": _estado_mantenimiento.get("motivo") or "Mantenimiento activo."
        }), 503
    return _pagina_mantenimiento_html()


@app.route('/api/mantenimiento/estado', methods=['GET'])
def api_mantenimiento_estado():
    return jsonify({
        "ok": True,
        "mantenimiento": esta_en_mantenimiento(),
        "forzado_env": MANTENIMIENTO_FORZADO_ENV,
        "detalle": _estado_mantenimiento
    }), 200


@app.route('/api/mantenimiento/toggle', methods=['POST'])
def api_mantenimiento_toggle():
    datos = request.get_json(silent=True) or {}
    clave = (datos.get("admin_key") or request.headers.get("X-Admin-Key") or "").strip()
    if clave != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de administrador incorrecta."}), 403
    activo = bool(datos.get("activo", False))
    motivo = (datos.get("motivo") or ("Mantenimiento activado por admin." if activo else "")).strip()
    set_mantenimiento(activo=activo, motivo=motivo, por_bot=False)
    return jsonify({"ok": True, "mantenimiento": esta_en_mantenimiento(), "detalle": _estado_mantenimiento}), 200


# =====================================================================
# 🤖 BOT DETECTOR Y LIMPIADOR DE APPS REPETIDAS (VERSIÓN INFERIOR)
# =====================================================================

def _normalizar_nombre_app(nombre):
    return "".join(c for c in (nombre or "").lower() if c.isalnum())


def _parsear_version_tuple(version_str):
    """Convierte '1.0.5', '1.0.0 bf3', etc. en una tupla comparable."""
    texto = (version_str or "0").strip().lower()
    nums = [int(n) for n in re.findall(r'\d+', texto)]
    if not nums:
        nums = [0]
    while len(nums) < 4:
        nums.append(0)
    es_prerelease = 0 if any(tag in texto for tag in ("alpha", "beta", "rc", "dev", "bf")) else 1
    return tuple(nums[:4]) + (es_prerelease, texto)


def _rank_app_para_conservar(app_item):
    fecha = app_item.get("fecha_subida")
    ts = fecha.timestamp() if hasattr(fecha, "timestamp") else 0.0
    return (_parsear_version_tuple(app_item.get("version")), ts, int(app_item.get("id") or 0))


def detectar_duplicados_apps(nombre_candidato=None, codigo_candidato=None):
    conexion = conectar_db(usar_dict=True)
    cursor = conexion.cursor()
    cursor.execute("SELECT id, nombre, version, autor, codigo_fuente, fecha_subida FROM aplicaciones ORDER BY fecha_subida DESC")
    apps = [dict(r) for r in cursor.fetchall()]
    cursor.close()
    conexion.close()

    por_nombre = {}
    por_hash = {}
    for a in apps:
        clave_n = _normalizar_nombre_app(a.get("nombre"))
        if clave_n:
            por_nombre.setdefault(clave_n, []).append({
                "id": a["id"], "nombre": a["nombre"], "version": a["version"], "autor": a["autor"]
            })
        cod = (a.get("codigo_fuente") or "").strip()
        if cod:
            h = hashlib.sha256(cod.encode("utf-8")).hexdigest()[:16]
            por_hash.setdefault(h, []).append({
                "id": a["id"], "nombre": a["nombre"], "version": a["version"], "autor": a["autor"]
            })

    duplicados_nombre = {k: v for k, v in por_nombre.items() if len(v) > 1}
    duplicados_codigo = {k: v for k, v in por_hash.items() if len(v) > 1}

    coincidencias_candidato = []
    if nombre_candidato:
        cn = _normalizar_nombre_app(nombre_candidato)
        if cn in por_nombre:
            coincidencias_candidato.extend(por_nombre[cn])
    if codigo_candidato and codigo_candidato.strip():
        hc = hashlib.sha256(codigo_candidato.strip().encode("utf-8")).hexdigest()[:16]
        if hc in por_hash:
            coincidencias_candidato.extend(por_hash[hc])

    ids_vistos = set()
    coincidencias_unicas = []
    for item in coincidencias_candidato:
        if item["id"] not in ids_vistos:
            ids_vistos.add(item["id"])
            coincidencias_unicas.append(item)

    return {
        "ok": True,
        "total_apps": len(apps),
        "duplicados_por_nombre": duplicados_nombre,
        "duplicados_por_codigo": duplicados_codigo,
        "coincidencias_candidato": coincidencias_unicas
    }


@app.route('/api/bot/auditoria_cuentas', methods=['GET'])
def api_bot_auditoria_cuentas():
    clave = (request.args.get("admin_key") or request.headers.get("X-Admin-Key") or "").strip()
    if clave != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de administrador incorrecta."}), 403
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute("""
            SELECT u.username, u.correo_recuperacion, COALESCE(u.estado_cuenta, 'activa') AS estado,
                   COUNT(a.id) AS total_apps
            FROM usuarios u
            LEFT JOIN aplicaciones a ON LOWER(a.autor) = LOWER(u.username)
            GROUP BY u.username, u.correo_recuperacion, u.estado_cuenta
            ORDER BY u.username ASC
        """)
        usuarios = [dict(r) for r in cursor.fetchall()]
        cursor.close()
        conexion.close()

        sospechosas = []
        for u in usuarios:
            motivos = []
            if not (u.get("correo_recuperacion") or "").strip():
                motivos.append("sin_correo")
            if int(u.get("total_apps") or 0) == 0:
                motivos.append("sin_apps")
            if len(motivos) == 2:
                sospechosas.append({"username": u["username"], "estado": u["estado"], "motivos": motivos})

        return jsonify({"ok": True, "total_cuentas": len(usuarios), "cuentas_sospechosas": sospechosas}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def limpiar_apps_repetidas_version_inferior(nombre_objetivo=None, excluir_id=None, dry_run=False):
    """
    Elimina versiones inferiores de apps repetidas (mismo nombre normalizado o mismo hash SHA-256).
    Conserva siempre la versión más alta (y en empate, la más reciente).
    """
    conexion = conectar_db(usar_dict=True)
    cursor = conexion.cursor()
    cursor.execute("SELECT id, nombre, version, autor, codigo_fuente, fecha_subida FROM aplicaciones ORDER BY id DESC")
    apps = [dict(r) for r in cursor.fetchall()]
    cursor.close()
    conexion.close()

    grupos = {}
    for a in apps:
        clave_n = _normalizar_nombre_app(a.get("nombre"))
        if nombre_objetivo and clave_n != _normalizar_nombre_app(nombre_objetivo):
            continue
        if clave_n:
            grupos.setdefault(clave_n, []).append(a)

    por_hash = {}
    for a in apps:
        cod = (a.get("codigo_fuente") or "").strip()
        if not cod:
            continue
        h = "hash:" + hashlib.sha256(cod.encode("utf-8")).hexdigest()
        if nombre_objetivo and excluir_id is not None and a["id"] != excluir_id and _normalizar_nombre_app(a.get("nombre")) != _normalizar_nombre_app(nombre_objetivo):
            continue
        por_hash.setdefault(h, []).append(a)

    candidatos_borrar = {}

    for clave, lista in grupos.items():
        if len(lista) <= 1:
            continue
        ordenada = sorted(lista, key=_rank_app_para_conservar, reverse=True)
        ganadora = ordenada[0]
        if excluir_id is not None:
            for item in ordenada:
                if item["id"] == excluir_id:
                    ganadora = item
                    break
        for item in ordenada:
            if item["id"] != ganadora["id"]:
                candidatos_borrar[item["id"]] = {
                    "id": item["id"],
                    "nombre": item["nombre"],
                    "version": item["version"],
                    "motivo": f"version_inferior_a_{ganadora['version']}_id_{ganadora['id']}"
                }

    for h, lista in por_hash.items():
        if len(lista) <= 1:
            continue
        ordenada = sorted(lista, key=_rank_app_para_conservar, reverse=True)
        ganadora = ordenada[0]
        for item in ordenada:
            if item["id"] != ganadora["id"] and item["id"] not in candidatos_borrar:
                candidatos_borrar[item["id"]] = {
                    "id": item["id"],
                    "nombre": item["nombre"],
                    "version": item["version"],
                    "motivo": f"codigo_duplicado_id_{ganadora['id']}"
                }

    eliminadas = []
    errores = []

    if not dry_run:
        for app_id, info in candidatos_borrar.items():
            ok_del, res_del, _ = _eliminar_aplicacion_en_cloud(app_id=app_id, borrar_cloudinary=True)
            if ok_del:
                eliminadas.append(info)
            else:
                errores.append({"id": app_id, "error": res_del})
    else:
        eliminadas = list(candidatos_borrar.values())

    return {
        "ok": len(errores) == 0,
        "dry_run": dry_run,
        "eliminadas_count": len(eliminadas),
        "eliminadas": eliminadas,
        "errores": errores
    }


def ejecutar_mantenimiento_automatico(purgar_cuentas=False):
    if not DATABASE_URL:
        return {"ok": False, "error": "DATABASE_URL no configurada"}

    set_mantenimiento(
        activo=True,
        motivo="El bot está limpiando versiones inferiores de apps y auditando cuentas.",
        por_bot=True
    )
    try:
        res_apps = limpiar_apps_repetidas_version_inferior(dry_run=False)
        desactivadas = []
        if purgar_cuentas:
            conexion = conectar_db(usar_dict=True)
            cursor = conexion.cursor()
            cursor.execute("""
                SELECT u.username
                FROM usuarios u
                LEFT JOIN aplicaciones a ON LOWER(a.autor) = LOWER(u.username)
                WHERE COALESCE(u.estado_cuenta, 'activa') = 'activa'
                  AND (u.correo_recuperacion IS NULL OR TRIM(u.correo_recuperacion) = '')
                GROUP BY u.username
                HAVING COUNT(a.id) = 0
            """)
            candidatas = [r["username"] for r in cursor.fetchall()]
            for uname in candidatas:
                cursor.execute(
                    "UPDATE usuarios SET estado_cuenta = 'eliminada_temporal' WHERE username = %s",
                    (uname,)
                )
                codigos_2fa_temporales.pop(uname, None)
                desactivadas.append(uname)
            conexion.commit()
            cursor.close()
            conexion.close()
        return {"ok": True, "apps": res_apps, "cuentas_desactivadas": desactivadas}
    finally:
        set_mantenimiento(activo=False)


def iniciar_bucle_mantenimiento(intervalo_segundos=1800):
    global _hilo_mantenimiento_iniciado
    if _hilo_mantenimiento_iniciado or not DATABASE_URL or os.environ.get("AUTO_LIMPIAR_APPS") != "1":
        return
    _hilo_mantenimiento_iniciado = True

    def _loop():
        while True:
            try:
                ejecutar_mantenimiento_automatico(purgar_cuentas=AUTO_PURGE_SOSPECHOSAS)
            except Exception as err:
                print(f"Error en hilo de mantenimiento: {err}")
            time.sleep(intervalo_segundos)

    threading.Thread(target=_loop, daemon=True).start()


@app.route('/panel_sospechosas', methods=['GET'])
def panel_sospechosas():
    return """
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Sospechosas // Diamant Bot</title>
        <style>
            body { font-family: 'Segoe UI', sans-serif; background:#07080c; color:#f4f7fb; margin:0; padding:30px 16px; display:flex; justify-content:center; }
            .card { background:#131620; border:1px solid #222738; border-radius:20px; padding:26px; width:100%; max-width:820px; }
            .row { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; }
            input { flex:1; min-width:220px; padding:11px 14px; border-radius:10px; border:1px solid #222738; background:#1b1f2d; color:#fff; }
            button { padding:10px 14px; border-radius:10px; border:none; font-weight:800; cursor:pointer; }
            .btn-load { background:linear-gradient(90deg,#0a6ef2,#00d2ff); color:#050912; }
            .btn-mnt-on { background:#f59e0b; color:#050912; }
            .btn-mnt-off { background:#10b981; color:#050912; }
            table { width:100%; border-collapse:collapse; background:#0e1017; border-radius:12px; overflow:hidden; }
            th, td { padding:11px 13px; border-bottom:1px solid #1b2234; text-align:left; font-size:13.5px; }
            th { background:#161925; color:#94a3b8; font-size:11.5px; text-transform:uppercase; }
            .temp { background:#d97706; color:#fff; }
            .act { background:#10b981; color:#050912; }
            .perm { background:#dc2626; color:#fff; }
            .status-bar { margin-bottom:14px; font-size:13px; color:#cbd5e1; }
            a { color:#00d2ff; text-decoration:none; font-weight:700; display:inline-block; margin-top:16px; margin-right:14px; }
        </style>
    </head>
    <body>
        <div class="card">
            <h1>🕵️ Cuentas Sospechosas // Bot</h1>
            <div class="status-bar" id="mntStatus">Estado web: verificando...</div>
            <div class="row">
                <input type="password" id="adminKey" placeholder="Clave admin (ADMIN_PASSWORD_UPDATE)">
                <button class="btn-load" onclick="cargar()">Auditar</button>
                <button class="btn-mnt-on" onclick="setMnt(true)">🛠️ Activar Mantenimiento</button>
                <button class="btn-mnt-off" onclick="setMnt(false)">✅ Quitar Mantenimiento</button>
            </div>
            <table>
                <thead><tr><th>Usuario</th><th>Estado</th><th>Motivos</th><th>Acciones</th></tr></thead>
                <tbody id="tbody"><tr><td colspan="4" style="text-align:center;color:#94a3b8;">Ingresa la clave y pulsa Auditar.</td></tr></tbody>
            </table>
            <a href="/">← Volver a Diamant Store</a>
            <a href="/panel_apps">🗑️ Gestionar Apps</a>
        </div>
        <script>
            async function refrescarMnt() {
                try {
                    const r = await fetch('/api/mantenimiento/estado');
                    const d = await r.json();
                    const el = document.getElementById('mntStatus');
                    el.innerHTML = d.mantenimiento
                        ? `<span style="color:#fcd34d;font-weight:800;">🛠️ WEB EN MANTENIMIENTO</span> — ${d.detalle?.motivo || ''}`
                        : `<span style="color:#34d399;font-weight:800;">● WEB OPERATIVA</span>`;
                } catch (_) {}
            }
            async function setMnt(activo) {
                const admin_key = document.getElementById('adminKey').value.trim();
                if (!admin_key) { alert('Ingresa la clave admin primero.'); return; }
                const r = await fetch('/api/mantenimiento/toggle', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ admin_key, activo, motivo: activo ? 'Mantenimiento manual desde /panel_sospechosas.' : '' })
                });
                const d = await r.json();
                alert(d.ok ? (activo ? 'Mantenimiento activado.' : 'Mantenimiento desactivado.') : (d.error || 'Error'));
                refrescarMnt();
            }
            async function cargar() {
                const key = document.getElementById('adminKey').value.trim();
                const r = await fetch(`/api/bot/auditoria_cuentas?admin_key=${encodeURIComponent(key)}`);
                const d = await r.json();
                const tb = document.getElementById('tbody');
                if (!r.ok || !d.ok) {
                    tb.innerHTML = `<tr><td colspan="4" style="color:#fca5a5;">${d.error || 'Error'}</td></tr>`;
                    return;
                }
                if (!d.cuentas_sospechosas.length) {
                    tb.innerHTML = `<tr><td colspan="4" style="text-align:center;color:#7ef9c0;">Sin cuentas sospechosas.</td></tr>`;
                    return;
                }
                tb.innerHTML = d.cuentas_sospechosas.map(u => `
                    <tr>
                        <td><strong>@${u.username}</strong></td>
                        <td>${u.estado}</td>
                        <td>${u.motivos.join(', ')}</td>
                        <td style="white-space:nowrap;">
                            <button class="temp" onclick="accion('${u.username}','temporal')">Desactivar</button>
                            <button class="act" onclick="accion('${u.username}','activar')">Reactivar</button>
                            <button class="perm" onclick="accion('${u.username}','permanente')">Eliminar</button>
                        </td>
                    </tr>
                `).join('');
            }
            async function accion(cuenta, tipo) {
                const admin_key = document.getElementById('adminKey').value.trim();
                if (!confirm(`¿Aplicar "${tipo}" a @${cuenta}?`)) return;
                const r = await fetch('/api/diamant_account/estado_cuenta', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ cuenta, tipo, admin_key })
                });
                const d = await r.json();
                alert(d.message || d.error || 'Listo');
                cargar();
            }
            refrescarMnt();
        </script>
    </body>
    </html>
    """


@app.route('/api/apps/duplicados', methods=['GET'])
def api_duplicados_apps():
    try:
        return jsonify(detectar_duplicados_apps()), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/bot/limpiar_apps', methods=['POST'])
def api_bot_limpiar_apps():
    datos = request.get_json(silent=True) or {}
    clave = (datos.get("admin_key") or request.headers.get("X-Admin-Key") or "").strip()
    if clave != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de administrador incorrecta."}), 403
    dry_run = bool(datos.get("dry_run", False))
    nombre = (datos.get("nombre") or "").strip() or None
    try:
        if not dry_run:
            set_mantenimiento(True, "Limpiando versiones inferiores de apps...", por_bot=True)
        res = limpiar_apps_repetidas_version_inferior(nombre_objetivo=nombre, dry_run=dry_run)
        return jsonify(res), 200 if res.get("ok") else 500
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if not dry_run:
            set_mantenimiento(False)


# =====================================================================
# 📣 CARRUSEL PROMOCIONAL 1.0.0 Y CAMPAÑAS BREVO API
# =====================================================================

def obtener_temporada_actual(fecha=None):
    hoy = fecha or datetime.now()
    if hoy.month == 12 and hoy.day <= 25:
        return "Navidad"
    if hoy.month == 12 and hoy.day >= 26:
        return "FinDeAno"
    return "Normal"


def clasificar_objeto_app(app_item):
    cat = (app_item.get("categoria") or "").strip().lower()
    nombre = (app_item.get("nombre") or "Aplicación").strip()
    version = app_item.get("version") or "1.0.0"
    autor = app_item.get("autor") or "Comunidad Diamant"
    desc = (app_item.get("descripcion") or "").strip()

    nombre_low = nombre.lower()
    if "juego" in cat or any(k in nombre_low for k in ["game", "rat", "football", "wars", "quest", "arcade"]):
        etiqueta = "🎮 MÓDULO LÚDICO"
        prefijo = f"v{version} • Para 1.0.0"
        cuerpo = desc or f"Entretenimiento y partida rápida por @{autor}."
        color = "#a855f7"
    elif "sistema" in cat or "kernel" in cat or any(k in nombre_low for k in ["ui", "os", "shell", "driver", "ota", "kernel"]):
        etiqueta = "⚙️ NÚCLEO & SISTEMA"
        prefijo = f"Build v{version} • Extensión del entorno"
        cuerpo = desc or f"Componente de sistema desarrollado por @{autor}."
        color = "#00d2ff"
    elif "herramient" in cat or any(k in nombre_low for k in ["calc", "nota", "bridge", "proxy", "tool", "convert"]):
        etiqueta = "🧮 UTILIDAD RÁPIDA"
        prefijo = f"v{version} • Productividad & flujo"
        cuerpo = desc or f"Herramienta práctica creada por @{autor}."
        color = "#00e676"
    else:
        etiqueta = f"📦 {(app_item.get('categoria') or 'PAQUETE').upper()}"
        prefijo = f"v{version} • @{autor}"
        cuerpo = desc or f"Módulo disponible en Diamant Cloud por @{autor}."
        color = "#0a6ef2"

    resumen = f"{prefijo} — {cuerpo}" if cuerpo not in prefijo else cuerpo
    return {
        "etiqueta": etiqueta,
        "titulo": nombre,
        "subtitulo": resumen[:135],
        "app": nombre,
        "color": color
    }


def generar_carrusel_automatico(apps_lista):
    temporada = obtener_temporada_actual()
    slides = []
    primera_app = apps_lista[0]["nombre"] if apps_lista else ""

    slides.append({
        "etiqueta": "💎 YA DISPONIBLE",
        "titulo": "Diamant UI 1.0.0 ya está aquí",
        "subtitulo": "Actualiza tu sistema y explora las novedades.",
        "app": primera_app,
        "color": "#00d2ff"
    })

    if temporada == "Navidad":
        slides.append({
            "etiqueta": "🎄 EDICIÓN NAVIDAD",
            "titulo": "Especial Festivo Diamant Store",
            "subtitulo": "Módulos, juegos y herramientas destacadas para acompañar las fiestas en Diamant OS.",
            "app": primera_app,
            "color": "#00e676"
        })
    elif temporada == "FinDeAno":
        slides.append({
            "etiqueta": "🎆 CIERRE DE CICLO",
            "titulo": "Cerramos el año con Diamant UI 1.0.0",
            "subtitulo": "Revisa los paquetes más recientes y deja tu entorno actualizado.",
            "app": primera_app,
            "color": "#a855f7"
        })

    for app_item in (apps_lista or [])[:4]:
        slides.append(clasificar_objeto_app(app_item))

    return slides

def detectar_temporada_correo(fecha=None):
    hoy = fecha or datetime.now(timezone.utc)
    mes, dia = hoy.month, hoy.day

    if mes == 10 and dia >= 15:
        return "Halloween"
    if mes == 12 and dia <= 25:
        return "Navidad"
    if (mes == 12 and dia >= 26) or (mes == 1 and dia <= 5):
        return "FinDeAno"
    return "Normal"


def _construir_cuerpos_promo(titulo_promo, mensaje_promo, temporada=None, apps_destacadas=None, fecha_referencia=None):
    apps_destacadas = apps_destacadas or []
    temp_str = (temporada or "").strip() or detectar_temporada_correo(fecha_referencia)
    temp_low = temp_str.lower()

    if "halloween" in temp_low:
        hero_grad = "linear-gradient(135deg,#1b0b2e 0%,#4c1d95 52%,#ea580c 100%)"
        acento = "#fb923c"
        cta_bg = "#f97316"
        cta_txt = "#140802"
        chip_bg = "rgba(251,146,60,0.20)"
        chip_txt = "#ffedd5"
        patron_bg = "radial-gradient(circle at 88% 20%, rgba(251,146,60,0.28), transparent 36%)"
        kicker = "EDICIÓN HALLOWEEN"
        sub_temp = "Noche oscura, builds afiladas y cero bugs fantasma."
    elif "navidad" in temp_low:
        hero_grad = "linear-gradient(135deg,#0b3b2c 0%,#14532d 48%,#991b1b 100%)"
        acento = "#4ade80"
        cta_bg = "#fde047"
        cta_txt = "#142218"
        chip_bg = "rgba(255,255,255,0.16)"
        chip_txt = "#fef9c3"
        patron_bg = "radial-gradient(circle at 86% 18%, rgba(254,240,138,0.24), transparent 38%)"
        kicker = "ESPECIAL NAVIDAD"
        sub_temp = "Regalos digitales, parches listos y espíritu festivo en Diamant."
    elif "fin" in temp_low or "ano" in temp_low or "año" in temp_low:
        hero_grad = "linear-gradient(135deg,#090d1e 0%,#1e1b4b 52%,#0f766e 100%)"
        acento = "#facc15"
        cta_bg = "#facc15"
        cta_txt = "#090d1e"
        chip_bg = "rgba(250,204,21,0.18)"
        chip_txt = "#fef08a"
        patron_bg = "radial-gradient(circle at 86% 20%, rgba(250,204,21,0.25), transparent 36%)"
        kicker = "CIERRE DE FIN DE AÑO"
        sub_temp = "Cerramos el ciclo con todo y dejamos la pista lista para lo que viene."
    else:
        hero_grad = "linear-gradient(135deg,#071a3a 0%,#0a6ef2 55%,#00c2ff 100%)"
        acento = "#38bdf8"
        cta_bg = "#ffffff"
        cta_txt = "#071326"
        chip_bg = "rgba(255,255,255,0.16)"
        chip_txt = "#ffffff"
        patron_bg = "radial-gradient(circle at 86% 20%, rgba(56,189,248,0.25), transparent 36%)"
        kicker = "DIAMANT UI 1.0.0"
        sub_temp = "Novedades, actualizaciones y módulos listos en Diamant Cloud."

    lineas_texto = [
        "DIAMANT CLOUD // DIAMANT UI 1.0.0",
        "=" * 40,
        f"{kicker} — Temporada: {temp_str}",
        titulo_promo,
        "",
        mensaje_promo,
    ]
    if apps_destacadas:
        lineas_texto.extend(["", "Módulos y apps destacadas:"])
        for item in apps_destacadas[:3]:
            lineas_texto.append(
                f"  * {item.get('nombre', 'Módulo')} v{item.get('version', '1.0.0')} "
                f"[{item.get('categoria') or 'General'}]"
            )
    lineas_texto.extend([
        "",
        "Ver Diamant UI 1.0.0: https://diamant-cloud.onrender.com/diamant-ui",
        "Abrir Diamant Store: https://diamant-cloud.onrender.com/",
    ])
    texto_plano = "\n".join(lineas_texto)

    temp_safe = html.escape("Fin de año" if temp_str == "FinDeAno" else temp_str)
    kicker_safe = html.escape(kicker)
    sub_temp_safe = html.escape(sub_temp)
    titulo_safe = html.escape(str(titulo_promo or "Diamant UI 1.0.0 ya está aquí"))
    mensaje_safe = html.escape(str(mensaje_promo or "")).replace("\n", "<br>")

    tarjetas_apps_html = ""
    for idx, item in enumerate(apps_destacadas[:3]):
        n_safe = html.escape(str(item.get("nombre", "Aplicación")))
        v_safe = html.escape(str(item.get("version", "1.0.0")))
        c_safe = html.escape(str(item.get("categoria") or "General"))
        desc_raw = (item.get("descripcion") or "").strip()
        desc_safe = html.escape(desc_raw[:110] + ("..." if len(desc_raw) > 110 else "")) if desc_raw else "Paquete listo para el ecosistema Diamant OS."
        borde_color = acento if idx == 0 else ("#22c55e" if idx == 1 else "#a855f7")

        tarjetas_apps_html += f"""
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:0 0 12px 0;background:#121826;border:1px solid #243049;border-left:4px solid {borde_color};border-radius:14px;">
            <tr>
                <td style="padding:16px 18px;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                        <tr>
                            <td style="font-size:16px;font-weight:800;color:#ffffff;">
                                {"🎮" if c_safe == "Juegos" else "🎬" if c_safe == "Multimedia" else "⚙️" if c_safe == "Sistema" else "🧰"} {n_safe}
                                <span style="display:inline-block;margin-left:8px;padding:2px 8px;border-radius:6px;background:#1e293b;color:{acento};font-size:11px;font-weight:700;vertical-align:middle;">
                                    v{v_safe}
                                </span>
                            </td>
                            <td style="text-align:right;vertical-align:top;">
                                <span style="display:inline-block;padding:4px 10px;border-radius:999px;background:#0b1220;border:1px solid #2d3b59;color:#cbd5e1;font-size:11px;font-weight:700;">
                                    {c_safe}
                                </span>
                            </td>
                        </tr>
                    </table>
                    <div style="margin-top:8px;font-size:13px;line-height:1.5;color:#94a3b8;">
                        {desc_safe}
                    </div>
                </td>
            </tr>
        </table>
        """

    bloque_apps_html = ""
    if tarjetas_apps_html:
        bloque_apps_html = f"""
        <div style="margin:26px 0 6px 0;font-size:12px;font-weight:800;letter-spacing:1.1px;text-transform:uppercase;color:{acento};">
            🔥 Lo más nuevo en la tienda
        </div>
        <div style="margin:0 0 14px 0;font-size:14px;color:#94a3b8;">
            {sub_temp_safe}
        </div>
        {tarjetas_apps_html}
        """

    cuerpo_html = f"""
    <div style="margin:0;padding:28px 12px;background-color:#05070d;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:640px;margin:0 auto;background-color:#0c101b;border:1px solid #1e293b;border-radius:24px;overflow:hidden;box-shadow:0 24px 60px rgba(0,0,0,0.55);">
            <tr>
                <td style="padding:18px 28px;background:#090d16;border-bottom:1px solid #1b2438;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                        <tr>
                            <td style="font-size:13px;font-weight:900;letter-spacing:1.6px;color:#ffffff;text-transform:uppercase;">
                                &#9670; DIAMANT CLOUD
                            </td>
                            <td style="text-align:right;font-size:12px;font-weight:700;color:{acento};">
                                {temp_safe.upper()} &bull; 1.0.0
                            </td>
                        </tr>
                    </table>
                </td>
            </tr>
            <tr>
                <td style="padding:0;">
                    <img src="https://picsum.photos/seed/diamantcorreo/1280/440" width="640" alt="Diamant UI 1.0.0" style="display:block;width:100%;height:auto;border:0;">
                </td>
            </tr>
            <tr>
                <td style="height:6px;line-height:6px;font-size:0;background-color:{acento};background-image:linear-gradient(90deg,#00d2ff,#a855f7,#ff4d8d,#facc15);">&nbsp;</td>
            </tr>
            <tr>
                <td bgcolor="#1e1b4b" style="background-color:#1e1b4b;background-image:{hero_grad};padding:42px 32px 38px 32px;">
                    <div style="display:inline-block;padding:6px 14px;border-radius:999px;background:{chip_bg};color:{chip_txt};font-size:11px;font-weight:800;letter-spacing:1px;text-transform:uppercase;margin-bottom:16px;">
                        🎉 {kicker_safe} ✨
                    </div>
                    <h1 style="margin:0 0 14px 0;font-size:32px;line-height:1.15;font-weight:900;color:#ffffff;letter-spacing:-0.6px;">
                        🚀 {titulo_safe}
                    </h1>
                    <p style="margin:0 0 26px 0;font-size:16px;line-height:1.6;color:#e2e8f0;max-width:520px;">
                        {mensaje_safe}
                    </p>
                    <table role="presentation" cellspacing="0" cellpadding="0">
                        <tr>
                            <td style="border-radius:12px;background:{cta_bg};">
                                <a href="https://diamant-cloud.onrender.com/diamant-ui" target="_blank" style="display:inline-block;padding:14px 26px;font-size:14px;font-weight:900;color:{cta_txt};text-decoration:none;border-radius:12px;">
                                    Explorar Diamant UI 1.0.0 &rarr;
                                </a>
                            </td>
                            <td style="width:12px;"></td>
                            <td style="border-radius:12px;border:1px solid rgba(255,255,255,0.45);background:rgba(5,7,13,0.35);">
                                <a href="https://diamant-cloud.onrender.com/" target="_blank" style="display:inline-block;padding:13px 20px;font-size:14px;font-weight:700;color:#ffffff;text-decoration:none;border-radius:12px;">
                                    Abrir Tienda
                                </a>
                            </td>
                        </tr>
                    </table>
                </td>
            </tr>
            <tr>
                <td style="padding:30px 32px 28px 32px;">
                    {bloque_apps_html}
                </td>
            </tr>
            <tr>
                <td align="center" bgcolor="#312e81" style="padding:30px 24px;background-color:#312e81;">
                    <div style="font-size:30px;line-height:1.2;">💎 🎆 🥳</div>
                    <div style="margin:10px 0 16px 0;font-size:20px;font-weight:900;color:#ffffff;">¡Gracias por ser parte de Diamant!</div>
                    <a href="https://diamant-cloud.onrender.com/diamant-ui" style="display:inline-block;padding:14px 30px;border-radius:999px;background-color:#facc15;color:#090d1e;font-weight:900;text-decoration:none;">Actualizar ahora ⚡</a>
                </td>
            </tr>
            <tr>
                <td style="padding:20px 32px;background:#070a12;border-top:1px solid #192234;font-size:12px;color:#64748b;line-height:1.6;">
                    Enviado por <strong style="color:#94a3b8;">Diamant Cloud</strong> &bull;
                    <a href="https://diamant-cloud.onrender.com/" style="color:#94a3b8;text-decoration:none;">diamant-cloud.onrender.com</a>
                </td>
            </tr>
        </table>
    </div>
    """
    return texto_plano, cuerpo_html



def enviar_correo_promocional_brevo(destinatario, asunto, titulo_promo, mensaje_promo, temporada, apps_destacadas=None, sesion_http=None):
    texto_plano, cuerpo_html = _construir_cuerpos_promo(
        titulo_promo, mensaje_promo, temporada, apps_destacadas=apps_destacadas
    )
    return _enviar_via_brevo_api(
        destinatario=destinatario,
        asunto=asunto,
        texto_plano=texto_plano,
        cuerpo_html=cuerpo_html,
        sesion_http=sesion_http,
    )


def ejecutar_campana_promocional(forzar=False):
    if not DATABASE_URL:
        return {"ok": False, "error": "DATABASE_URL no configurada"}

    api_key, _, _ = _obtener_brevo_config()
    if not api_key:
        return {"ok": False, "error": "BREVO_API_KEY no está configurada en Render."}

    temporada = obtener_temporada_actual()
    clave_ciclo = f"100_{temporada}_{datetime.now().year}"

    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS historial_promos (
                id SERIAL PRIMARY KEY,
                clave_ciclo TEXT UNIQUE NOT NULL,
                temporada TEXT NOT NULL,
                enviados INTEGER DEFAULT 0,
                fecha_envio TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        if not forzar:
            cursor.execute("SELECT id FROM historial_promos WHERE clave_ciclo = %s", (clave_ciclo,))
            if cursor.fetchone():
                cursor.close()
                conexion.close()
                return {
                    "ok": True,
                    "enviados": 0,
                    "total_elegibles": 0,
                    "temporada": temporada,
                    "motivo": "Ya enviada hoy para esta temporada"
                }

        cursor.execute("SELECT nombre, version, categoria, descripcion FROM aplicaciones WHERE bloqueada IS NOT TRUE ORDER BY fecha_subida DESC LIMIT 3")
        apps_recientes = [dict(r) for r in cursor.fetchall()]

        cursor.execute('''
            SELECT username, correo_recuperacion, mote
            FROM usuarios
            WHERE COALESCE(estado_cuenta, 'activa') = 'activa'
              AND correo_recuperacion IS NOT NULL
              AND TRIM(correo_recuperacion) <> ''
        ''')
        cuentas = [dict(r) for r in cursor.fetchall()]

        if apps_recientes:
            resumen_apps = ", ".join([f"{a['nombre']} (v{a['version']})" for a in apps_recientes])
        else:
            resumen_apps = "nuevos módulos y herramientas listas para 1.0.0"

        asunto = "🎉 ¡Diamant UI 1.0.0 ya salió! Mira lo nuevo 🚀"
        titulo_promo = "¡Diamant UI 1.0.0 ya está disponible!"
        mensaje_promo = f"Mira lo último en la tienda: {resumen_apps}."

        destinos = [
            (cta.get("correo_recuperacion") or "").strip()
            for cta in cuentas
            if (cta.get("correo_recuperacion") or "").strip()
        ]
        enviados = 0
        ultimo_error = ""

        if destinos:
            with requests.Session() as sesion_http:
                for destino in destinos:
                    ok_envio, err_envio = enviar_correo_promocional_brevo(
                        destino,
                        asunto,
                        titulo_promo,
                        mensaje_promo,
                        temporada,
                        apps_destacadas=apps_recientes,
                        sesion_http=sesion_http,
                    )
                    if ok_envio:
                        enviados += 1
                    elif not ultimo_error:
                        ultimo_error = err_envio

        if not forzar:
            cursor.execute(
                "INSERT INTO historial_promos (clave_ciclo, temporada, enviados) VALUES (%s, %s, %s) ON CONFLICT (clave_ciclo) DO NOTHING",
                (clave_ciclo, temporada, enviados)
            )

        conexion.commit()
        cursor.close()
        conexion.close()

        respuesta = {
            "ok": True,
            "enviados": enviados,
            "total_elegibles": len(destinos),
            "temporada": temporada
        }
        if enviados == 0 and ultimo_error:
            respuesta["error"] = ultimo_error
            respuesta["ok"] = False
        return respuesta
    except Exception as e:
        print(f"❌ Error en campaña promocional: {e}")
        return {"ok": False, "error": str(e)}


def iniciar_bucle_promos_segundo_plano(intervalo_segundos=21600):
    global _hilo_promos_iniciado
    if _hilo_promos_iniciado or not DATABASE_URL:
        return
    _hilo_promos_iniciado = True

    def _loop():
        while True:
            try:
                ejecutar_campana_promocional(forzar=False)
            except Exception as err:
                print(f"Error en hilo de promos: {err}")
            time.sleep(intervalo_segundos)

    hilo = threading.Thread(target=_loop, daemon=True)
    hilo.start()


# =====================================================================
# 🚀 LANZAMIENTO PROGRAMADO 1.0.0 (DESDE /panel_update)
# =====================================================================

def verificar_y_publicar_lanzamiento():
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute("SELECT version, url_zip, fecha_objetivo_utc, estado FROM lanzamiento_programado WHERE id = 1")
        fila = cursor.fetchone()

        if fila and fila["estado"] == "pendiente":
            objetivo = fila["fecha_objetivo_utc"]
            if objetivo.tzinfo is None:
                objetivo = objetivo.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= objetivo:
                cursor.execute(
                    "UPDATE ota_version SET version = %s, url_zip = %s WHERE id = 1",
                    (fila["version"], fila["url_zip"])
                )
                cursor.execute("UPDATE lanzamiento_programado SET estado = 'publicado' WHERE id = 1")
                conexion.commit()
                print(f"🚀 Lanzamiento automático publicado: {fila['version']}")

        cursor.close()
        conexion.close()
    except Exception as e:
        print(f"Error verificando lanzamiento programado: {e}")


def iniciar_bucle_lanzamiento(intervalo_segundos=30):
    global _hilo_lanzamiento_iniciado
    if _hilo_lanzamiento_iniciado or not DATABASE_URL:
        return
    _hilo_lanzamiento_iniciado = True

    def _loop():
        while True:
            verificar_y_publicar_lanzamiento()
            time.sleep(intervalo_segundos)

    threading.Thread(target=_loop, daemon=True).start()


@app.route('/api/lanzamiento/estado', methods=['GET'])
def api_lanzamiento_estado():
    try:
        verificar_y_publicar_lanzamiento()
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute("SELECT version, fecha_objetivo_utc, estado FROM lanzamiento_programado WHERE id = 1")
        fila = cursor.fetchone()
        cursor.close()
        conexion.close()

        if not fila:
            return jsonify({"ok": True, "programado": False, "estado": "sin_programar"}), 200

        ahora = datetime.now(timezone.utc)
        objetivo = fila["fecha_objetivo_utc"]
        if objetivo.tzinfo is None:
            objetivo = objetivo.replace(tzinfo=timezone.utc)
        restante = max(0, int((objetivo - ahora).total_seconds()))

        return jsonify({
            "ok": True,
            "programado": True,
            "version": fila["version"],
            "fecha_objetivo_utc": objetivo.isoformat(),
            "segundos_restantes": restante,
            "estado": fila["estado"],
            "listo_para_descargar": fila["estado"] == "publicado"
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/finalizar_lanzamiento_programado', methods=['POST'])
def finalizar_lanzamiento_programado():
    datos = request.get_json(silent=True) or {}
    if datos.get("admin_key") != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de desarrollador incorrecta."}), 403

    version = (datos.get("nueva_version") or "1.0.0").strip()
    urls = datos.get("urls") or []
    fecha_iso = (datos.get("fecha_objetivo_utc") or "").strip()

    if not urls or not fecha_iso:
        return jsonify({"ok": False, "error": "Faltan las partes del ZIP o la fecha objetivo."}), 400

    try:
        fecha_dt = datetime.fromisoformat(fecha_iso.replace("Z", "+00:00"))
        if fecha_dt.tzinfo is None:
            fecha_dt = fecha_dt.replace(tzinfo=timezone.utc)

        valor_url_zip = "|".join([str(u).strip() for u in urls if str(u).strip()])
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('''
            INSERT INTO lanzamiento_programado (id, version, url_zip, fecha_objetivo_utc, estado)
            VALUES (1, %s, %s, %s, 'pendiente')
            ON CONFLICT (id) DO UPDATE SET
                version = EXCLUDED.version,
                url_zip = EXCLUDED.url_zip,
                fecha_objetivo_utc = EXCLUDED.fecha_objetivo_utc,
                estado = 'pendiente'
        ''', (version, valor_url_zip, fecha_dt))
        conexion.commit()
        cursor.close()
        conexion.close()
        return jsonify({"ok": True, "version": version, "fecha_objetivo_utc": fecha_dt.isoformat()}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/diamant-ui', methods=['GET'])
@app.route('/lanzamiento', methods=['GET'])
def pagina_diamant_ui():
    return """<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Diamant UI 1.0.0</title>
<style>
body{margin:0;background:#0a1120;color:#eef4ff;font:16px/1.6 'Segoe UI',system-ui,sans-serif}
header{min-height:62vh;display:flex;align-items:flex-end;padding:40px 6vw;
background:linear-gradient(transparent,#0a1120),url(https://picsum.photos/seed/diamantui/1600/900) center/cover}
h1{font-size:clamp(40px,8vw,84px);line-height:1;margin:0;text-shadow:0 2px 20px #000}
main{max-width:720px;padding:8px 6vw 60px}
a{display:inline-block;margin:8px 12px 0 0;padding:12px 20px;border-radius:8px;background:#38bdf8;color:#06101f;font-weight:700;text-decoration:none}
a+a{background:transparent;color:#9bdcff;border:1px solid #2b4a70}
</style></head><body>
<header><h1>Diamant UI 1.0.0</h1></header>
<main><p>Ya está disponible. Trae Diamant Store, Diamant Account y Diamant Assistant.</p>
<p>Las versiones beta dejan de conectarse el 1 de febrero de 2027. Actualiza antes de esa fecha.</p>
<a href="/update.zip">Descargar actualización</a><a href="/">Abrir Diamant Store</a></main>
</body></html>"""


def _con_aviso_betas(slides):
    """Pone el aviso de cierre como primera diapositiva (solo hasta la fecha de corte)."""
    if datetime.now(timezone.utc) >= FECHA_CORTE_BETAS:
        return slides
    aviso = {
        "etiqueta": "⚠️ AVISO IMPORTANTE",
        "titulo": "Las betas se desconectan el 1 de febrero",
        "subtitulo": "Desde el 1/02/2027 las versiones beta ya no podrán conectarse. Actualiza a Diamant UI 1.0.0.",
        "app": "",
        "color": "#b45309",
        "imagen": "https://picsum.photos/seed/diamantaviso/1200/360",
    }
    return [aviso] + slides


def _con_resumen(slides):
    """Desde el 28 de diciembre anuncia el resumen en el carrusel."""
    ahora = datetime.now(timezone.utc)
    if not _fecha_resumen(2026) <= ahora < datetime.fromisoformat("2027-01-15T00:00:00-03:00"):
        return slides
    return [{
        "etiqueta": "🎆 RESUMEN 2026",
        "titulo": "Lo más popular del año ya está aquí",
        "subtitulo": "Míralo en diamant-cloud.onrender.com/resumen",
        "app": "",
        "color": "#4c1d95",
        "imagen": "https://picsum.photos/seed/diamantresumen/1200/360",
    }] + slides


@app.route('/api/store/promo', methods=['GET'])
def api_store_promo():
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('''
            SELECT etiqueta, titulo, subtitulo, app_vinculada AS app, color, imagen_url AS imagen
            FROM carrusel_slides
            WHERE activo = TRUE
            ORDER BY orden ASC, id ASC
        ''')
        manuales = [dict(fila) for fila in cursor.fetchall()]

        if manuales:
            for i, s in enumerate(manuales):
                s["imagen"] = s.get("imagen") or f"https://picsum.photos/seed/diamant{i}/1200/360"
            cursor.close()
            conexion.close()
            return jsonify({
                "ok": True,
                "version_lanzamiento": "1.0.0",
                "temporada": obtener_temporada_actual(),
                "origen": "manual",
                "promos": _con_resumen(_con_aviso_betas(manuales))
            }), 200

        cursor.execute('SELECT id, nombre, version, descripcion, categoria, autor FROM aplicaciones WHERE bloqueada IS NOT TRUE ORDER BY fecha_subida DESC LIMIT 6')
        apps = [dict(fila) for fila in cursor.fetchall()]
        cursor.close()
        conexion.close()
        slides = generar_carrusel_automatico(apps)
        for i, s in enumerate(slides):
            s["imagen"] = f"https://picsum.photos/seed/diamant{i}/1200/360"
        return jsonify({
            "ok": True,
            "version_lanzamiento": "1.0.0",
            "temporada": obtener_temporada_actual(),
            "origen": "automatico",
            "promos": _con_resumen(_con_aviso_betas(slides))
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/store/enviar_promo', methods=['POST'])
def api_enviar_promo():
    datos = request.get_json(silent=True) or {}
    clave = datos.get("admin_key", "")
    forzar = bool(datos.get("forzar", True))
    if clave != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de administrador incorrecta."}), 403

    resultado = ejecutar_campana_promocional(forzar=forzar)
    status_code = 200 if resultado.get("ok") else 500
    return jsonify(resultado), status_code


@app.route('/panel_promos', methods=['GET'])
def panel_promos():
    cuentas_lista = []
    error_db = ""
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('''
            SELECT username, correo_recuperacion, mote, COALESCE(estado_cuenta, 'activa') AS estado_cuenta
            FROM usuarios
            ORDER BY username ASC
        ''')
        cuentas_lista = [dict(fila) for fila in cursor.fetchall()]
        cursor.close()
        conexion.close()
    except Exception as e:
        error_db = str(e)

    total_cuentas = len(cuentas_lista)
    listas_count = 0
    filas_html = ""

    for cta in cuentas_lista:
        correo = (cta.get("correo_recuperacion") or "").strip()
        estado = cta.get("estado_cuenta") or "activa"
        elegible = (estado == "activa" and bool(correo))
        if elegible:
            listas_count += 1
        estado_texto = (
            "<span style='color:#00e676;font-weight:800;'>● Lista para recibir</span>"
            if elegible
            else "<span style='color:#ff9f1c;font-weight:800;'>▲ No recibe (revisar correo/estado)</span>"
        )
        filas_html += (
            f"<tr>"
            f"<td><strong>{html.escape(str(cta.get('mote') or cta.get('username')))}</strong> <span style='color:#7f889c;font-family:monospace;font-size:12px;'>({html.escape(str(cta.get('username')))})</span></td>"
            f"<td style='font-family:monospace;font-size:12.5px;'>{html.escape(correo) if correo else '<span style=\"color:#7f889c;\">Sin correo</span>'}</td>"
            f"<td>{estado_texto}</td>"
            f"</tr>"
        )

    if not filas_html:
        filas_html = "<tr><td colspan='3' style='text-align:center;color:#7f889c;padding:22px;'>No hay cuentas registradas todavía.</td></tr>"

    aviso_error = (
        f"<div style='background:rgba(255,42,85,0.14);border:1px solid rgba(255,42,85,0.45);padding:12px 14px;border-radius:12px;margin-bottom:16px;color:#ff9bb0;font-size:13px;'>Error DB: {html.escape(error_db)}</div>"
        if error_db else ""
    )

    api_key_act, _, _ = _obtener_brevo_config()
    mailer_ok = bool(api_key_act or SMTP_PASS)
    mailer_etiqueta = "BREVO API" if api_key_act else ("SMTP" if SMTP_PASS else "SIN CLAVE")
    aviso_mailer = (
        ""
        if mailer_ok else
        "<div style='background:rgba(255,159,28,0.14);border:1px solid rgba(255,159,28,0.45);padding:12px 14px;border-radius:12px;margin-bottom:16px;color:#fcd34d;font-size:13px;'>⚠️ <strong>BREVO_API_KEY</strong> no está detectada en este entorno. Configúrala en Render antes de disparar campañas.</div>"
    )

    return f'''
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Panel Promos // Diamant Cloud</title>
        <style>
            * {{ box-sizing: border-box; }}
            body {{
                font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
                background-color: #07080c;
                background-image:
                    radial-gradient(circle at 18% 12%, rgba(0, 210, 255, 0.08), transparent 36%),
                    radial-gradient(circle at 85% 15%, rgba(168, 85, 247, 0.08), transparent 40%);
                color: #f4f7fb; margin: 0; padding: 32px 18px 56px 18px;
                display: flex; justify-content: center; min-height: 100vh;
            }}
            .card {{ background: #131620; border: 1px solid #222738; border-radius: 24px; padding: 28px; width: 100%; max-width: 840px; box-shadow: 0 18px 42px rgba(0, 0, 0, 0.45); }}
            .top-bar {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 18px; }}
            .chip {{ font-size: 11px; font-weight: 900; letter-spacing: 0.9px; text-transform: uppercase; color: #07080c; background: linear-gradient(90deg, #00d2ff, #a855f7); padding: 4px 10px; border-radius: 7px; }}
            .stats {{ display: flex; gap: 10px; flex-wrap: wrap; font-size: 12.5px; color: #cbd5e1; }}
            .stat-pill {{ background: #1b1f2d; border: 1px solid #262c40; padding: 5px 11px; border-radius: 999px; font-weight: 700; }}
            h1 {{ margin: 0 0 6px 0; font-size: 26px; font-weight: 900; letter-spacing: -0.4px; background: linear-gradient(90deg, #ffffff, #00d2ff); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
            p.sub {{ margin: 0 0 22px 0; color: #7f889c; font-size: 14px; }}
            .btn-wrap {{ display: flex; flex-direction: column; gap: 11px; margin-bottom: 18px; }}
            .row {{ display: flex; gap: 12px; flex-wrap: wrap; }}
            input {{ flex: 1; min-width: 220px; padding: 12px 15px; border-radius: 12px; border: 1px solid #222738; background: #1b1f2d; color: #ffffff; font-size: 14px; }}
            button.send-btn {{ padding: 12px 22px; border-radius: 12px; border: none; background: linear-gradient(90deg, #0a6ef2, #00d2ff); color: #ffffff; font-weight: 800; font-size: 14px; cursor: pointer; }}
            .progreso-box {{ display: none; background: #0e1017; border: 1px solid #262d42; border-radius: 14px; padding: 13px 15px; }}
            .progreso-meta {{ display: flex; justify-content: space-between; align-items: center; font-size: 13px; color: #cbd5e1; margin-bottom: 8px; gap: 10px; }}
            .progreso-tiempo {{ font-family: 'Consolas', monospace; color: #00d2ff; font-weight: 700; }}
            .barra-track {{ width: 100%; height: 10px; background: #1b1f2d; border-radius: 999px; overflow: hidden; }}
            .barra-fill {{ height: 100%; width: 12%; background: linear-gradient(90deg, #0a6ef2, #00d2ff, #00e676); border-radius: 999px; transition: width 0.35s ease; }}
            .resultado {{ display: none; padding: 14px 16px; border-radius: 13px; margin-bottom: 20px; font-size: 14px; font-weight: 600; white-space: pre-line; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 8px; background: #0e1017; border-radius: 14px; overflow: hidden; border: 1px solid #222738; }}
            th, td {{ padding: 12px 14px; border-bottom: 1px solid #1b2234; text-align: left; font-size: 13.5px; }}
            th {{ color: #9aa3b8; background: #161925; font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.7px; }}
            tr:last-child td {{ border-bottom: none; }}
            .nav-links {{ display: flex; gap: 18px; margin-top: 22px; flex-wrap: wrap; }}
            .volver {{ color: #00d2ff; text-decoration: none; font-weight: 700; font-size: 14px; }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="top-bar">
                <span class="chip">Diamant Mailer // 1.0.0</span>
                <div class="stats">
                    <span class="stat-pill">Cuentas: {total_cuentas}</span>
                    <span class="stat-pill" style="color:#00e676;">Listas envío: {listas_count}</span>
                    <span class="stat-pill" style="color:{'#00e676' if mailer_ok else '#ff9f1c'};">MAILER: {mailer_etiqueta}</span>
                </div>
            </div>
            <h1>Panel de Correos Promocionales</h1>
            <p class="sub">Dispara campañas de lanzamiento 1.0.0 y monitorea el progreso en vivo.</p>
            {aviso_error}
            {aviso_mailer}

            <div class="btn-wrap">
                <div class="row">
                    <input type="password" id="adminKey" placeholder="Clave admin">
                    <button type="button" id="btnEnviar" class="send-btn" onclick="enviarCampana()">🚀 Enviar correos 1.0.0</button>
                </div>
                <div id="progresoBox" class="progreso-box">
                    <div class="progreso-meta">
                        <span id="progresoTexto">Preparando envío...</span>
                        <span id="progresoTiempo" class="progreso-tiempo">0.0s • 12%</span>
                    </div>
                    <div class="barra-track"><div id="barraFill" class="barra-fill"></div></div>
                </div>
            </div>

            <div id="resultadoBox" class="resultado"></div>

            <table>
                <thead><tr><th>Cuenta</th><th>Correo de respaldo</th><th>Estado para envío</th></tr></thead>
                <tbody>{filas_html}</tbody>
            </table>

            <div class="nav-links">
                <a href="/" class="volver">← Volver a Diamant Store</a>
                <a href="/diamant-ui" class="volver" style="color:#38bdf8;">💎 Ver Diamant UI 1.0.0</a>
                <a href="/panel_update" class="volver" style="color:#a855f7;">🚀 Ir al Panel OTA</a>
                <a href="/panel_apps" class="volver" style="color:#f87171;">🗑️ Gestionar Apps</a>
                <a href="/panel_sospechosas" class="volver" style="color:#fbbf24;">🕵️ Sospechosas</a>
            </div>
        </div>

        <script>
            async function enviarCampana() {{
                const adminKey = document.getElementById('adminKey').value.trim();
                const btn = document.getElementById('btnEnviar');
                const box = document.getElementById('resultadoBox');
                const progresoBox = document.getElementById('progresoBox');
                const progresoTexto = document.getElementById('progresoTexto');
                const progresoTiempo = document.getElementById('progresoTiempo');
                const barraFill = document.getElementById('barraFill');

                btn.disabled = true; box.style.display = 'none'; progresoBox.style.display = 'block';
                let ancho = 12; barraFill.style.width = ancho + '%';
                const inicio = performance.now();
                const crono = setInterval(() => {{
                    const segs = ((performance.now() - inicio) / 1000).toFixed(1);
                    if (ancho < 88) ancho += (ancho < 50) ? 7 : 2.5;
                    const pct = Math.min(Math.round(ancho), 88);
                    barraFill.style.width = pct + '%';
                    progresoTiempo.textContent = `${{segs}}s • ${{pct}}%`;
                }}, 250);

                try {{
                    const resp = await fetch('/api/store/enviar_promo', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json' }},
                        body: JSON.stringify({{ admin_key: adminKey, forzar: true }})
                    }});
                    const data = await resp.json();
                    clearInterval(crono);
                    const totalSegs = ((performance.now() - inicio) / 1000).toFixed(1);
                    barraFill.style.width = '100%';
                    progresoTiempo.textContent = `${{totalSegs}}s • 100%`;
                    progresoTexto.textContent = 'Envío finalizado';
                    box.style.display = 'block';
                    if (resp.ok && data.ok) {{
                        box.style.background = 'rgba(0, 230, 118, 0.14)'; box.style.color = '#7ef9c0';
                        box.textContent = `Listo en ${{totalSegs}}s -> Temporada: ${{data.temporada}} | Correos enviados: ${{data.enviados}} de ${{data.total_elegibles}}`;
                    }} else {{
                        box.style.background = 'rgba(255, 42, 85, 0.14)'; box.style.color = '#ff9bb0';
                        box.textContent = `Error tras ${{totalSegs}}s -> ${{data.error || 'No se pudo enviar'}}`;
                    }}
                }} catch (err) {{
                    clearInterval(crono);
                    box.style.display = 'block';
                    box.style.background = 'rgba(255, 42, 85, 0.14)'; box.style.color = '#ff9bb0';
                    box.textContent = `Error de red -> ${{err.message}}`;
                }} finally {{
                    btn.disabled = false;
                }}
            }}
        </script>
    </body>
    </html>
    '''


# =====================================================================
# 🤖 BICONECTOR CLOUD: DIAMANT ASSISTANT v1.0.0
# =====================================================================

@app.route('/api/v1/assistant', methods=['POST'])
def diamant_assistant_v1():
    datos = request.json or {}
    query = datos.get('query', '').strip()
    usuario = datos.get('user', '').strip()

    if not usuario:
        return jsonify({"Reply": "🔒 Acceso denegado. Inicia sesión en Diamant Account.", "ActionCode": "NONE"}), 401

    if not query:
        return jsonify({"Reply": "¿En qué te ayudo en duix?", "ActionCode": "NONE"}), 200

    prompt_sistema = """
    Eres Diamant Assistant v1.0.0, el asistente oficial integrado en duix y Diamant UI 1.0.
    Responde de forma cercana, útil y concisa en español.
    Devuelve SIEMPRE un JSON puro con esta estructura exacta:
    {
        "Reply": "Tu respuesta para el usuario",
        "ActionCode": "CODIGO_ACCION"
    }
    Códigos de acción permitidos para ActionCode:
    - "NONE" (si solo es conversación o pregunta)
    - "OPEN_CALC" (si pide abrir la calculadora)
    - "OPEN_NOTEPAD" (si pide abrir notas o bloc de notas)
    - "OPEN_SETTINGS" (si pide abrir ajustes o configuración)
    - "OPEN_STORE" (si pide abrir Diamant Shop / tienda)
    """

    try:
        respuesta = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": "google/gemini-2.5-flash",
                "messages": [
                    {"role": "system", "content": prompt_sistema},
                    {"role": "user", "content": f"[Usuario: {usuario}] {query}"}
                ],
                "response_format": {"type": "json_object"}
            },
            timeout=15
        )

        if respuesta.status_code == 200:
            contenido = respuesta.json()['choices'][0]['message']['content'].strip()
            if "```" in contenido:
                contenido = contenido.split("```")[1].replace("json", "", 1).split("```")[0].strip()
            parsed = json.loads(contenido)
            return jsonify({
                "Reply": parsed.get("Reply", "Listo."),
                "ActionCode": parsed.get("ActionCode", "NONE")
            }), 200
    except Exception as e:
        print(f"Error en Biconector IA: {e}")

    q = query.lower()
    if "calculadora" in q:
        return jsonify({"Reply": "Abriendo la calculadora en duix.", "ActionCode": "OPEN_CALC"}), 200
    if "notas" in q or "bloc" in q:
        return jsonify({"Reply": "Abriendo el bloc de notas.", "ActionCode": "OPEN_NOTEPAD"}), 200
    if "ajustes" in q or "configuracion" in q:
        return jsonify({"Reply": "Abriendo Ajustes del sistema.", "ActionCode": "OPEN_SETTINGS"}), 200

    return jsonify({"Reply": "Biconector conectado, pero la IA está ocupada. Intenta de nuevo en un segundo.", "ActionCode": "NONE"}), 200


# =====================================================================
# 🌐 SECCIÓN DEDICADA: ENDPOINTS PARA ACTUALIZACIONES OTA (DIAMANT OS)
# =====================================================================

@app.route('/version.txt', methods=['GET'])
def obtener_version_ota():
    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT version FROM ota_version WHERE id = 1')
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()
        version = resultado[0] if resultado else "1.0.0 bf3"
        return Response(version, mimetype='text/plain')
    except Exception as e:
        return Response(f"Error leyendo version desde DB: {str(e)}", status=500, mimetype='text/plain')


@app.route('/set_version', methods=['POST'])
def cambiar_version_ota():
    if request.form.get('admin_key') != ADMIN_PASSWORD_UPDATE:
        return jsonify({"error": "No autorizado"}), 403
    nueva_version = request.form.get('version')
    if nueva_version:
        try:
            conexion = conectar_db()
            cursor = conexion.cursor()
            cursor.execute('UPDATE ota_version SET version = %s WHERE id = 1', (nueva_version.strip(),))
            conexion.commit()
            cursor.close()
            conexion.close()
            return jsonify({"status": "ok", "version_guardada": nueva_version}), 200
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    return jsonify({"error": "Falta el parámetro 'version'"}), 400


@app.route('/update.zip', methods=['GET'])
def descargar_update_ota():
    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT url_zip FROM ota_version WHERE id = 1')
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()

        raw_urls = (resultado[0] or "").strip() if resultado else ""
        partes_urls = [u.strip() for u in raw_urls.split("|") if u.strip().startswith("http")]

        if not partes_urls:
            return jsonify({"error": "El archivo de actualización no está configurado."}), 404

        if len(partes_urls) == 1:
            url_zip = partes_urls[0]
            resp = requests.get(url_zip, timeout=45)
            if resp.status_code == 200 and resp.content:
                return Response(
                    resp.content,
                    status=200,
                    mimetype='application/zip',
                    headers={"Content-Disposition": "attachment; filename=update.zip"}
                )
            return jsonify({"error": f"No se pudo obtener el ZIP desde el almacenamiento ({resp.status_code})."}), resp.status_code

        buffer_zip = io.BytesIO()
        for indice, url_parte in enumerate(partes_urls, start=1):
            resp = requests.get(url_parte, timeout=45)
            if resp.status_code != 200 or not resp.content:
                return jsonify({"error": f"Fallo al descargar la parte {indice} ({resp.status_code})."}), 502
            buffer_zip.write(resp.content)

        buffer_zip.seek(0)
        return Response(
            buffer_zip.getvalue(),
            status=200,
            mimetype='application/zip',
            headers={"Content-Disposition": "attachment; filename=update.zip"}
        )
    except Exception as e:
        return jsonify({"error": f"Error recuperando OTA: {str(e)}"}), 500


# =====================================================================
# 📱 ENDPOINT DE ACTUALIZACIÓN DE APPS INTEGRADO A BASE DE DATOS
# =====================================================================

@app.route('/appactualizacion', methods=['GET'])
def app_actualizacion():
    id_app = request.args.get('app')
    if not id_app:
        return Response("error|Falta el parametro app", status=400, mimetype='text/plain')

    nombre_limpio = id_app.strip().lower()
    nombre_con_guiones = nombre_limpio.replace(" ", "_")

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('''
            SELECT version, url_descarga FROM aplicaciones
            WHERE bloqueada IS NOT TRUE AND (LOWER(nombre) = %s OR LOWER(nombre) = %s)
            ORDER BY fecha_subida DESC LIMIT 1
        ''', (nombre_limpio, nombre_con_guiones))
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()

        if resultado:
            version_db = resultado[0]
            url_db = resultado[1] if resultado[1] else "https://diamant-cloud.onrender.com/"
            return Response(f"{version_db}|{url_db}", mimetype='text/plain')
    except Exception as db_err:
        print(f"Error consultando la app en PostgreSQL: {db_err}")

    ecosistema_apps = {
        "bloc_notas": {"version": "1.2.0", "url": "https://diamant-cloud.onrender.com/downloads/bloc_notas.zip"},
        "calculadora": {"version": "1.0.5", "url": "https://diamant-cloud.onrender.com/downloads/calculadora.zip"},
        "diamant_store": {"version": "2.0.1", "url": "https://diamant-cloud.onrender.com/downloads/store.zip"}
    }
    app_info = ecosistema_apps.get(nombre_limpio) or ecosistema_apps.get(nombre_con_guiones)
    if app_info:
        return Response(f"{app_info['version']}|{app_info['url']}", mimetype='text/plain')

    return Response("error|Aplicacion no registrada", status=404, mimetype='text/plain')


# =====================================================================
# 🔐 GESTIÓN CENTRALIZADA DIAMANT ACCOUNT, PERFIL, MOTE, AVATAR Y 2FA
# =====================================================================

@app.route('/api/diamant_account/check', methods=['POST'])
def check_diamant_account():
    datos = request.json or {}
    username_limpio = normalizar_username(datos.get('cuenta', ''))

    if not username_limpio:
        return jsonify({"status": "invalid", "message": "Nombre de cuenta vacío"}), 400

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute(
            'SELECT username, mote, avatar_url, estado_cuenta FROM usuarios WHERE username = %s',
            (username_limpio,)
        )
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()

        if resultado:
            return jsonify({
                "status": "exists",
                "cuenta_completa": f"{username_limpio}@diamantaccount.com",
                "mote": resultado[1] or username_limpio,
                "avatar_url": resultado[2] or "",
                "estado_cuenta": resultado[3] or "activa",
                "message": "La cuenta existe. Proceder al login."
            }), 200
        return jsonify({
            "status": "not_found",
            "cuenta_completa": f"{username_limpio}@diamantaccount.com",
            "message": "La cuenta no existe."
        }), 200
    except Exception as e:
        return jsonify({"status": "error", "message": f"Fallo de conexión DB: {str(e)}"}), 500


@app.route('/api/diamant_account/auth', methods=['POST'])
def auth_diamant_account():
    datos = request.json or {}
    password = datos.get('password', '')
    username_limpio = normalizar_username(datos.get('cuenta', ''))

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute(
            'SELECT password, correo_recuperacion, mote, avatar_url, estado_cuenta FROM usuarios WHERE username = %s',
            (username_limpio,)
        )
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()

        if resultado and check_password_hash(resultado[0], password):
            estado = resultado[4] or "activa"
            if estado == "baneada":
                return jsonify({"auth": False, "estado_cuenta": estado, "message": "Cuenta baneada por incumplir las reglas."}), 403
            if estado == "eliminada_temporal":
                return jsonify({
                    "auth": False,
                    "estado_cuenta": estado,
                    "message": "Esta cuenta está eliminada temporalmente."
                }), 403

            correo_respaldo = resultado[1] or ""
            mote_actual = resultado[2] if resultado[2] else username_limpio
            avatar_actual = resultado[3] or ""

            if correo_respaldo:
                _enviar_codigo(username_limpio, correo_respaldo)

            if not correo_respaldo and "@" in username_limpio:
                _enviar_codigo(username_limpio, username_limpio)

            return jsonify({
                "auth": True,
                "requires_2fa": bool(correo_respaldo) or "@" in username_limpio,
                "username": username_limpio,
                "cuenta": f"{username_limpio}@diamantaccount.com",
                "mote": mote_actual,
                "avatar_url": avatar_actual,
                "estado_cuenta": estado,
                "correo_respaldo": correo_respaldo or "No asignado"
            }), 200

        return jsonify({"auth": False, "message": "Credenciales incorrectas para Diamant Account"}), 401
    except Exception as e:
        return jsonify({"auth": False, "message": f"Fallo de conexión DB: {str(e)}"}), 500


@app.route('/api/diamant_account/verify_2fa', methods=['POST'])
def verify_2fa_diamant_account():
    datos = request.json or {}
    codigo_ingresado = datos.get('codigo', '').strip()
    username_limpio = normalizar_username(datos.get('cuenta', ''))

    if _codigo_valido(username_limpio, codigo_ingresado):
        return jsonify({"verified": True, "message": "¡Verificación 2FA completada con éxito!"}), 200

    return jsonify({"verified": False, "message": "Código de verificación inválido o expirado."}), 400


@app.route('/api/diamant_account/register', methods=['POST'])
def registrar_diamant_account():
    datos = request.json or {}
    password = datos.get('password', '')
    correo_respaldo = datos.get('correo_respaldo', '').strip()
    mote_inicial = datos.get('mote', '').strip()
    avatar_base64 = (datos.get('avatar_base64') or '').strip()
    username_limpio = normalizar_username(datos.get('cuenta', ''))

    if not username_limpio or not password:
        return jsonify({"status": "error", "message": "Campos obligatorios incompletos"}), 400
    if not USUARIO_VALIDO.match(username_limpio):
        return jsonify({"status": "error", "message": "El usuario solo admite letras, números, punto, guion y @."}), 400

    mote_final = mote_inicial if mote_inicial else username_limpio
    avatar_url_final = ""

    try:
        if avatar_base64:
            b64_limpio = avatar_base64.split(",", 1)[1] if "," in avatar_base64 else avatar_base64
            bytes_img = base64.b64decode(b64_limpio)
            subida = cloudinary.uploader.upload(
                io.BytesIO(bytes_img),
                folder="diamant_avatars",
                public_id=f"avatar_{username_limpio}",
                overwrite=True,
                resource_type="image"
            )
            avatar_url_final = subida.get("secure_url", "")

        conexion = conectar_db()
        cursor = conexion.cursor()
        password_encriptada = generate_password_hash(password)
        cursor.execute(
            '''
            INSERT INTO usuarios (username, password, correo_recuperacion, mote, avatar_url, estado_cuenta)
            VALUES (%s, %s, %s, %s, %s, 'activa')
            ''',
            (username_limpio, password_encriptada, correo_respaldo, mote_final, avatar_url_final)
        )
        conexion.commit()
        cursor.close()
        conexion.close()
        return jsonify({
            "status": "created",
            "username": username_limpio,
            "cuenta": f"{username_limpio}@diamantaccount.com",
            "mote": mote_final,
            "avatar_url": avatar_url_final,
            "estado_cuenta": "activa",
            "message": "¡Cuenta del Kernel creada con éxito en la nube!"
        }), 201
    except psycopg2.IntegrityError:
        return jsonify({"status": "error", "message": "El identificador de cuenta ya se encuentra ocupado."}), 409
    except Exception as e:
        return jsonify({"status": "error", "message": f"Fallo de conexión: {str(e)}"}), 500


@app.route('/api/diamant_account/perfil', methods=['POST'])
def obtener_perfil_diamant_account():
    datos = request.json or {}
    username_limpio = normalizar_username(datos.get('cuenta', ''))

    if not username_limpio:
        return jsonify({"ok": False, "message": "Cuenta vacía"}), 400

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute(
            'SELECT username, correo_recuperacion, mote, avatar_url, estado_cuenta, vip FROM usuarios WHERE username = %s',
            (username_limpio,)
        )
        fila = cursor.fetchone()
        cursor.close()
        conexion.close()

        if not fila:
            return jsonify({"ok": False, "message": "Cuenta no encontrada"}), 404

        return jsonify({
            "ok": True,
            "username": fila[0],
            "cuenta": f"{fila[0]}@diamantaccount.com",
            "mote": fila[2] if fila[2] else fila[0],
            "avatar_url": fila[3] or "",
            "estado_cuenta": fila[4] or "activa",
            "vip": bool(fila[5])
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "message": f"Error al leer perfil: {str(e)}"}), 500


@app.route('/api/diamant_account/actualizar_perfil', methods=['POST'])
def actualizar_perfil_diamant_account():
    datos = request.json or {}
    username_limpio = normalizar_username(datos.get('cuenta', ''))
    nuevo_mote = (datos.get('mote') or '').strip()
    avatar_base64 = (datos.get('avatar_base64') or '').strip()
    quitar_avatar = bool(datos.get('quitar_avatar', False))

    if not username_limpio:
        return jsonify({"ok": False, "message": "Cuenta inválida"}), 400

    mote_final = nuevo_mote if nuevo_mote else username_limpio

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT avatar_url FROM usuarios WHERE username = %s', (username_limpio,))
        actual = cursor.fetchone()
        if not actual:
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "message": "La cuenta no existe"}), 404

        avatar_final = actual[0] or ""

        if quitar_avatar:
            avatar_final = ""
        elif avatar_base64:
            b64_limpio = avatar_base64.split(",", 1)[1] if "," in avatar_base64 else avatar_base64
            bytes_img = base64.b64decode(b64_limpio)
            subida = cloudinary.uploader.upload(
                io.BytesIO(bytes_img),
                folder="diamant_avatars",
                public_id=f"avatar_{username_limpio}",
                overwrite=True,
                resource_type="image"
            )
            avatar_final = subida.get("secure_url", avatar_final)

        cursor.execute(
            'UPDATE usuarios SET mote = %s, avatar_url = %s WHERE username = %s',
            (mote_final, avatar_final, username_limpio)
        )
        conexion.commit()
        cursor.close()
        conexion.close()

        return jsonify({
            "ok": True,
            "message": "Perfil actualizado en Diamant Cloud",
            "username": username_limpio,
            "cuenta": f"{username_limpio}@diamantaccount.com",
            "mote": mote_final,
            "avatar_url": avatar_final
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "message": f"Error actualizando perfil: {str(e)}"}), 500


@app.route('/api/diamant_account/estado_cuenta', methods=['POST'])
def gestionar_eliminacion_diamant_account():
    datos = request.json or {}
    username_limpio = normalizar_username(datos.get('cuenta', ''))
    password = datos.get('password', '')
    admin_key = datos.get('admin_key', '')
    tipo_eliminacion = (datos.get('tipo') or 'permanente').strip().lower()

    if not username_limpio:
        return jsonify({"ok": False, "message": "Debes ingresar la cuenta."}), 400

    if tipo_eliminacion not in ("temporal", "permanente", "activar"):
        return jsonify({"ok": False, "message": "Tipo de acción no válido."}), 400

    es_admin = bool(admin_key and admin_key == ADMIN_PASSWORD_UPDATE)

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT password, avatar_url FROM usuarios WHERE username = %s', (username_limpio,))
        fila = cursor.fetchone()

        if not fila:
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "message": "La cuenta no existe."}), 404

        if not es_admin and not check_password_hash(fila[0], password):
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "message": "Contraseña o clave de administrador incorrecta."}), 401

        if not es_admin and _cuenta(username_limpio).get("estado_cuenta") == "baneada":
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "message": "Cuenta baneada."}), 403

        if tipo_eliminacion == "activar":
            cursor.execute(
                "UPDATE usuarios SET estado_cuenta = 'activa' WHERE username = %s",
                (username_limpio,)
            )
            conexion.commit()
            cursor.close()
            conexion.close()
            return jsonify({"ok": True, "message": "Cuenta reactivada correctamente."}), 200

        if tipo_eliminacion == "temporal":
            cursor.execute(
                "UPDATE usuarios SET estado_cuenta = 'eliminada_temporal' WHERE username = %s",
                (username_limpio,)
            )
            conexion.commit()
            cursor.close()
            conexion.close()
            codigos_2fa_temporales.pop(username_limpio, None)
            return jsonify({"ok": True, "message": "Cuenta desactivada temporalmente."}), 200

        try:
            cloudinary.uploader.destroy(f"diamant_avatars/avatar_{username_limpio}", resource_type="image")
        except Exception:
            pass

        cursor.execute('DELETE FROM usuarios WHERE username = %s', (username_limpio,))
        conexion.commit()
        cursor.close()
        conexion.close()

        codigos_2fa_temporales.pop(username_limpio, None)
        return jsonify({"ok": True, "message": "Cuenta eliminada permanentemente."}), 200
    except Exception as e:
        return jsonify({"ok": False, "message": f"Error en el servidor: {str(e)}"}), 500


@app.route('/api/diamant_account/eliminar_cuenta', methods=['POST'])
def eliminar_diamant_account():
    datos = request.json or {}
    username_limpio = normalizar_username(datos.get('cuenta', ''))
    password = datos.get('password', '')

    if not username_limpio or not password:
        return jsonify({"ok": False, "message": "Debes ingresar cuenta y contraseña para eliminar."}), 400

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT password, avatar_url FROM usuarios WHERE username = %s', (username_limpio,))
        fila = cursor.fetchone()

        if not fila or not check_password_hash(fila[0], password):
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "message": "Contraseña incorrecta. No se eliminó la cuenta."}), 401
        if _cuenta(username_limpio).get("estado_cuenta") == "baneada":
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "message": "Cuenta baneada."}), 403

        try:
            cloudinary.uploader.destroy(f"diamant_avatars/avatar_{username_limpio}", resource_type="image")
        except Exception:
            pass

        cursor.execute('DELETE FROM usuarios WHERE username = %s', (username_limpio,))
        conexion.commit()
        cursor.close()
        conexion.close()

        codigos_2fa_temporales.pop(username_limpio, None)
        return jsonify({"ok": True, "message": "Cuenta eliminada de Diamant Cloud."}), 200
    except Exception as e:
        return jsonify({"ok": False, "message": f"Error al eliminar cuenta: {str(e)}"}), 500


# =====================================================================
# 👥 PANELES VISUALES Y GESTIÓN WEB DE USUARIOS Y OTA
# =====================================================================

@app.route('/panel_cuentas', methods=['GET'])
def panel_cuentas():
    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute(
            'SELECT username, correo_recuperacion, mote, avatar_url, estado_cuenta FROM usuarios ORDER BY username ASC'
        )
        lista_usuarios = cursor.fetchall()
        cursor.close()
        conexion.close()
    except Exception as e:
        return f"<h3>Error al cargar panel: {str(e)}</h3>"

    filas_tabla = ""
    for user in lista_usuarios:
        username_raw = user[0]
        correo_rec = html.escape(user[1]) if user[1] else '<span style="color: #ecc94b;">⚠️ Sin correo asignado</span>'
        mote_txt = html.escape(user[2] if user[2] else username_raw)
        estado_txt = user[4] if len(user) > 4 and user[4] else "activa"
        badge_estado = (
            "<span style='color:#fbbf24;font-size:12px;'> • ⏳ Temporal</span>"
            if estado_txt == "eliminada_temporal" else ""
        )
        avatar_html = (
            f'<img src="{html.escape(user[3])}" style="width:28px;height:28px;border-radius:50%;object-fit:cover;vertical-align:middle;margin-right:8px;">'
            if user[3] else '👤 '
        )
        btn_extra = (
            f"<button class='btn-acc btn-act' onclick=\"accionCuenta('{username_raw}', 'activar')\">Reactivar</button>"
            if estado_txt == "eliminada_temporal"
            else f"<button class='btn-acc btn-temp' onclick=\"accionCuenta('{username_raw}', 'temporal')\">Desactivar</button>"
        )
        filas_tabla += (
            f"<tr><td>{avatar_html}<strong>{mote_txt}</strong> "
            f"<small style='color:#9ca3af;'>({html.escape(username_raw)}@diamantaccount.com)</small>{badge_estado}</td>"
            f"<td>📧 {correo_rec}</td>"
            f"<td style='white-space:nowrap;'>{btn_extra} "
            f"<button class='btn-acc btn-perm' onclick=\"accionCuenta('{username_raw}', 'permanente')\">Eliminar</button></td></tr>"
        )

    return f'''
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>Diamant OS - Panel de Usuarios</title>
        <style>
            body {{ font-family: 'Segoe UI', sans-serif; background: #121824; color: #f3f4f6; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; padding: 20px; }}
            .container {{ background: #1a2333; padding: 35px; border-radius: 16px; box-shadow: 0 10px 25px rgba(0,0,0,0.3); width: 760px; max-width: 100%; border: 1px solid #2d3d5a; }}
            h2 {{ color: #3b82f6; margin-top: 0; text-align: center; font-size: 24px; }}
            .admin-bar {{ display: flex; gap: 10px; margin-top: 16px; }}
            .admin-bar input {{ flex: 1; padding: 10px 12px; border-radius: 8px; border: 1px solid #2d3d5a; background: #121824; color: #f3f4f6; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 18px; }}
            th, td {{ padding: 12px; border-bottom: 1px solid #2d3d5a; text-align: left; font-size: 14px; }}
            th {{ background: #233047; color: #9ca3af; }}
            .btn-acc {{ border: none; padding: 7px 11px; border-radius: 7px; font-weight: bold; cursor: pointer; font-size: 12px; }}
            .btn-temp {{ background: #d97706; color: white; }}
            .btn-act {{ background: #10b981; color: #0b111e; }}
            .btn-perm {{ background: #dc2626; color: white; }}
            .btn-volver {{ display: block; text-align: center; padding: 12px; margin-top: 25px; background: #3b82f6; color: white; text-decoration: none; font-weight: bold; border-radius: 8px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <h2>👥 Diamant Accounts Activos <span style="background:#2563eb; padding:3px 8px; border-radius:20px; font-size:12px;">{len(lista_usuarios)}</span></h2>
            <div class="admin-bar">
                <input type="password" id="adminKeyInput" placeholder="Clave de desarrollador / admin para gestionar cuentas...">
            </div>
            <table>
                <thead><tr><th>Mote / Identidad Kernel</th><th>Correo de Respaldo</th><th>Acción</th></tr></thead>
                <tbody>{filas_tabla if filas_tabla else '<tr><td colspan="3" style="text-align:center;">No hay cuentas aún.</td></tr>'}</tbody>
            </table>
            <a href="/" class="btn-volver">Volver a Diamant Store</a>
        </div>
        <script>
            async function accionCuenta(cuenta, tipo) {{
                const adminKey = document.getElementById('adminKeyInput').value;
                if (!adminKey) {{ alert('Ingresa la clave de desarrollador/admin arriba primero.'); return; }}
                const msg = tipo === 'permanente'
                    ? `¿Eliminar PERMANENTEMENTE la cuenta "${{cuenta}}"?`
                    : tipo === 'temporal'
                        ? `¿Desactivar TEMPORALMENTE la cuenta "${{cuenta}}"?`
                        : `¿Reactivar la cuenta "${{cuenta}}"?`;
                if (!confirm(msg)) return;
                const resp = await fetch('/api/diamant_account/estado_cuenta', {{
                    method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ cuenta, tipo, admin_key: adminKey }})
                }});
                const data = await resp.json();
                alert(data.message || 'Listo');
                if (resp.ok && data.ok) location.reload();
            }}
        </script>
    </body>
    </html>
    '''


@app.route('/panel_update', methods=['GET'])
def panel_update():
    version_actual = "1.0.0"
    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT version FROM ota_version WHERE id = 1')
        fila = cursor.fetchone()
        if fila and fila[0]:
            version_actual = fila[0]
        cursor.close()
        conexion.close()
    except Exception:
        pass

    return f'''
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Panel OTA // Diamant OS Core</title>
        <style>
            * {{ box-sizing: border-box; }}
            body {{
                font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
                background-color: #07080c;
                background-image:
                    radial-gradient(circle at 18% 12%, rgba(255, 159, 28, 0.10), transparent 36%),
                    radial-gradient(circle at 85% 15%, rgba(0, 210, 255, 0.08), transparent 40%);
                color: #f4f7fb; margin: 0; padding: 32px 18px 56px 18px;
                display: flex; justify-content: center; align-items: center; min-height: 100vh;
            }}
            .card {{ background: #131620; border: 1px solid #222738; border-radius: 24px; padding: 30px; width: 100%; max-width: 560px; box-shadow: 0 18px 42px rgba(0, 0, 0, 0.48); }}
            .top-row {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }}
            .chip {{ font-size: 11px; font-weight: 900; letter-spacing: 0.9px; text-transform: uppercase; color: #07080c; background: linear-gradient(90deg, #ff9f1c, #00d2ff); padding: 4px 10px; border-radius: 7px; }}
            .ver-pill {{ font-family: 'Consolas', monospace; font-size: 12px; font-weight: 700; color: #fcd34d; background: rgba(255, 159, 28, 0.12); border: 1px solid rgba(255, 159, 28, 0.3); padding: 4px 10px; border-radius: 999px; }}
            h2 {{ margin: 0 0 6px 0; font-size: 24px; font-weight: 900; background: linear-gradient(90deg, #ffffff, #ff9f1c); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
            p.sub {{ margin: 0 0 18px 0; color: #7f889c; font-size: 13.5px; }}
            .modo-box {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; background: #0e1017; padding: 6px; border-radius: 12px; border: 1px solid #222738; margin-bottom: 16px; }}
            .modo-btn {{ padding: 9px 10px; border-radius: 9px; border: none; background: transparent; color: #9aa3b8; font-weight: 700; font-size: 12.5px; cursor: pointer; }}
            .modo-btn.active {{ background: #1f263a; color: #fff; }}
            label {{ display: block; font-size: 11px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.8px; color: #9aa3b8; margin-bottom: 6px; }}
            input {{ width: 100%; padding: 12px 14px; margin-bottom: 14px; border-radius: 12px; border: 1px solid #222738; background: #1b1f2d; color: #ffffff; font-size: 14px; }}
            #fechaProgramadaWrap {{ display: none; }}
            button.submit-btn {{ width: 100%; padding: 13px; border-radius: 12px; border: none; background: linear-gradient(90deg, #0a6ef2, #00d2ff); color: #ffffff; font-weight: 800; font-size: 14.5px; cursor: pointer; }}
            button.submit-btn:disabled {{ opacity: 0.6; cursor: not-allowed; }}
            .ota-progress-box {{ display: none; margin-top: 18px; background: #0e1017; border: 1px solid #262d42; border-radius: 14px; padding: 14px; }}
            .ota-meta {{ display: flex; justify-content: space-between; font-size: 13px; color: #cbd5e1; margin-bottom: 8px; gap: 10px; }}
            .ota-timer {{ font-family: 'Consolas', monospace; color: #ff9f1c; font-weight: 700; }}
            .ota-track {{ width: 100%; height: 10px; background: #1b1f2d; border-radius: 999px; overflow: hidden; }}
            .ota-fill {{ height: 100%; width: 0%; background: linear-gradient(90deg, #ff9f1c, #00d2ff, #00e676); border-radius: 999px; transition: width 0.25s ease; }}
            #estado {{ margin-top: 10px; font-size: 13px; color: #cbd5e1; white-space: pre-line; line-height: 1.5; }}
            .links {{ display: flex; justify-content: space-between; margin-top: 20px; font-size: 13.5px; flex-wrap: wrap; gap: 10px; }}
            .links a {{ color: #00d2ff; text-decoration: none; font-weight: 700; }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="top-row">
                <span class="chip">OTA Dispatcher // OS Core</span>
                <span class="ver-pill">Actual: {html.escape(version_actual)}</span>
            </div>
            <h2>Lanzar Update OTA / 1.0.0</h2>
            <p class="sub">Publica de inmediato o deja la 1.0.0 programada para salir sola cuando llegue el reloj.</p>

            <div class="modo-box">
                <button type="button" class="modo-btn active" id="btnModoAhora" onclick="setModo('ahora')">⚡ Publicar ahora</button>
                <button type="button" class="modo-btn" id="btnModoProg" onclick="setModo('programado')">⏱️ Programar 1.0.0</button>
            </div>

            <form id="formUpdate">
                <label>Versión</label>
                <input type="text" id="nueva_version" placeholder="Ej: 1.0.0" required>

                <div id="fechaProgramadaWrap">
                    <label>Fecha y hora de estreno (hora local)</label>
                    <input type="datetime-local" id="fecha_objetivo">
                </div>

                <label>Archivo de Actualización (.zip)</label>
                <input type="file" id="archivo_zip" accept=".zip" required>

                <label>Clave de Desarrollador</label>
                <input type="password" id="admin_key" placeholder="Contraseña de admin" required>

                <button type="submit" class="submit-btn" id="btnSubir">🚀 Dividir y Publicar OTA</button>
            </form>

            <div id="otaProgressBox" class="ota-progress-box">
                <div class="ota-meta">
                    <span id="otaStatusLabel">Preparando paquete...</span>
                    <span id="otaTimerLabel" class="ota-timer">0.0s • 0%</span>
                </div>
                <div class="ota-track"><div id="otaProgressFill" class="ota-fill"></div></div>
                <div id="estado"></div>
            </div>

            <div class="links">
                <a href="/">← Volver a la Tienda</a>
                <a href="/diamant-ui" style="color:#38bdf8;">💎 Ver /lanzamiento</a>
                <a href="/panel_promos" style="color:#a855f7;">📣 Panel Promos</a>
            </div>
        </div>

        <script>
            const TAMANO_PARTE = 8 * 1024 * 1024;
            let modoActual = 'ahora';

            function setModo(modo) {{
                modoActual = modo;
                const esProg = modo === 'programado';
                document.getElementById('btnModoAhora').classList.toggle('active', !esProg);
                document.getElementById('btnModoProg').classList.toggle('active', esProg);
                document.getElementById('fechaProgramadaWrap').style.display = esProg ? 'block' : 'none';
                document.getElementById('fecha_objetivo').required = esProg;
                document.getElementById('btnSubir').textContent = esProg
                    ? '⏱️ Subir y Programar Lanzamiento 1.0.0'
                    : '🚀 Dividir y Publicar OTA';
            }}

            document.getElementById("formUpdate").addEventListener("submit", async (e) => {{
                e.preventDefault();

                const version = document.getElementById("nueva_version").value.trim();
                const archivo = document.getElementById("archivo_zip").files[0];
                const adminKey = document.getElementById("admin_key").value;
                const fechaLocal = document.getElementById("fecha_objetivo").value;
                const btn = document.getElementById("btnSubir");
                const box = document.getElementById("otaProgressBox");
                const estado = document.getElementById("estado");
                const label = document.getElementById("otaStatusLabel");
                const timerEl = document.getElementById("otaTimerLabel");
                const fill = document.getElementById("otaProgressFill");

                if (!archivo) return;
                if (modoActual === 'programado' && !fechaLocal) {{
                    alert('Elige la fecha y hora del estreno.');
                    return;
                }}

                const totalPartes = Math.ceil(archivo.size / TAMANO_PARTE);
                const urlsSubidas = [];
                const mbTotal = (archivo.size / (1024 * 1024)).toFixed(2);

                btn.disabled = true; box.style.display = "block"; fill.style.width = "5%";
                label.textContent = "Fragmentando paquete OTA...";
                estado.textContent = `Paquete: ${{mbTotal}} MB • ${{totalPartes}} parte(s)`;

                const inicio = performance.now();
                const reloj = setInterval(() => {{
                    const segs = ((performance.now() - inicio) / 1000).toFixed(1);
                    const pctActual = parseFloat(fill.style.width) || 0;
                    timerEl.textContent = `${{segs}}s • ${{Math.round(pctActual)}}%`;
                }}, 200);

                try {{
                    for (let i = 0; i < totalPartes; i++) {{
                        const desde = i * TAMANO_PARTE;
                        const hasta = Math.min(desde + TAMANO_PARTE, archivo.size);
                        const trozo = archivo.slice(desde, hasta);

                        label.textContent = `Subiendo parte ${{i + 1}} de ${{totalPartes}}...`;
                        const formData = new FormData();
                        formData.append("admin_key", adminKey);
                        formData.append("indice", String(i + 1));
                        formData.append("parte", trozo, `${{archivo.name}}.part${{i + 1}}`);

                        const resp = await fetch("/subir_parte_ota", {{ method: "POST", body: formData }});
                        const data = await resp.json();
                        if (!resp.ok || !data.ok) throw new Error(data.error || `Error en parte ${{i + 1}}`);
                        urlsSubidas.push(data.url);
                        fill.style.width = Math.round(((i + 1) / totalPartes) * 88) + "%";
                    }}

                    fill.style.width = "95%";
                    if (modoActual === 'programado') {{
                        label.textContent = "Guardando estreno programado...";
                        const fechaUtcIso = new Date(fechaLocal).toISOString();
                        const finResp = await fetch("/finalizar_lanzamiento_programado", {{
                            method: "POST",
                            headers: {{ "Content-Type": "application/json" }},
                            body: JSON.stringify({{
                                nueva_version: version,
                                admin_key: adminKey,
                                urls: urlsSubidas,
                                fecha_objetivo_utc: fechaUtcIso
                            }})
                        }});
                        const finData = await finResp.json();
                        if (!finResp.ok || !finData.ok) throw new Error(finData.error || "Error al programar.");

                        clearInterval(reloj);
                        fill.style.width = "100%";
                        label.textContent = "¡Lanzamiento 1.0.0 programado!";
                        estado.textContent = `Versión ${{version}} lista para salir sola. Redirigiendo a /lanzamiento...`;
                        setTimeout(() => {{ window.location.href = "/lanzamiento"; }}, 1000);
                    }} else {{
                        label.textContent = "Registrando versión en base de datos...";
                        const finResp = await fetch("/finalizar_update_ota", {{
                            method: "POST",
                            headers: {{ "Content-Type": "application/json" }},
                            body: JSON.stringify({{ nueva_version: version, admin_key: adminKey, urls: urlsSubidas }})
                        }});
                        const finData = await finResp.json();
                        if (!finResp.ok || !finData.ok) throw new Error(finData.error || "Error al finalizar.");

                        clearInterval(reloj);
                        fill.style.width = "100%";
                        label.textContent = "¡OTA publicada con éxito!";
                        estado.textContent = `Versión ${{version}} activa. Redirigiendo...`;
                        setTimeout(() => {{ window.location.href = "/"; }}, 900);
                    }}
                }} catch (err) {{
                    clearInterval(reloj);
                    label.textContent = "Falló el despliegue OTA";
                    estado.textContent = `❌ Error: ${{err.message}}`;
                    btn.disabled = false;
                }}
            }});
        </script>
    </body>
    </html>
    '''


@app.route('/subir_parte_ota', methods=['POST'])
def subir_parte_ota():
    clave = request.form.get('admin_key')
    indice = request.form.get('indice', type=int)
    parte = request.files.get('parte')

    if clave != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de desarrollador incorrecta."}), 403

    if not indice or indice < 1 or not parte or not parte.filename:
        return jsonify({"ok": False, "error": "Falta el índice o el archivo de la parte."}), 400

    try:
        resultado = cloudinary.uploader.upload(
            parte.stream,
            folder="diamant_os_updates",
            resource_type="raw",
            public_id=f"update_part_{indice}",
            access_mode="public",
            overwrite=True
        )
        return jsonify({
            "ok": True,
            "indice": indice,
            "url": resultado["secure_url"]
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/finalizar_update_ota', methods=['POST'])
def finalizar_update_ota():
    datos = request.json or {}
    version = (datos.get('nueva_version') or '').strip()
    clave = datos.get('admin_key')
    urls = datos.get('urls') or []

    if clave != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "error": "Clave de desarrollador incorrecta."}), 403

    if not version or not isinstance(urls, list) or len(urls) == 0:
        return jsonify({"ok": False, "error": "Faltan datos de versión o partes."}), 400

    try:
        valor_url_zip = "|".join([str(u).strip() for u in urls if str(u).strip()])
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('''
            UPDATE ota_version
            SET version = %s, url_zip = %s
            WHERE id = 1
        ''', (version, valor_url_zip))
        conexion.commit()
        cursor.close()
        conexion.close()

        return jsonify({
            "ok": True,
            "version": version,
            "partes": len(urls)
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# =====================================================================
# 🛒 DIAMANT SHOP: TIENDA, DETALLE DE APP Y GESTIÓN WEB + API UI
# =====================================================================

def _validar_codigo_csharp_ia(codigo):
    """Retorna (True, '') si pasa o (False, mensaje_error) si la IA detecta error real."""
    prompt_ia = f"""
    Eres un compilador estricto de C# para Diamant OS. Tu única tarea es validar si el código tiene errores de sintaxis reales.
    Responde OBLIGATORIAMENTE en este formato JSON puro:
    {{
        "valido": false,
        "error_mensaje": "Detalle del error"
    }} o {{
        "valido": true,
        "error_mensaje": ""
    }}
    Código C# a evaluar:
    {codigo}
    """
    try:
        url_api = "https://openrouter.ai/api/v1/chat/completions"
        encabezados = {
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json"
        }
        cuerpo_peticion = {
            "model": "google/gemini-2.5-flash",
            "messages": [{"role": "user", "content": prompt_ia}],
            "response_format": {"type": "json_object"}
        }

        respuesta = requests.post(url_api, headers=encabezados, json=cuerpo_peticion, timeout=12)
        if respuesta.status_code == 200:
            datos_ia = respuesta.json()
            contenido_respuesta = datos_ia['choices'][0]['message']['content'].strip()
            if "```" in contenido_respuesta:
                contenido_respuesta = contenido_respuesta.split("```")[1]
                if contenido_respuesta.startswith("json"):
                    contenido_respuesta = contenido_respuesta[4:]
                contenido_respuesta = contenido_respuesta.split("```")[0].strip()

            resultado_revision = json.loads(contenido_respuesta)
            if resultado_revision.get("valido") is False:
                return False, resultado_revision.get("error_mensaje", "Error de sintaxis.")
        return True, ""
    except Exception:
        return True, ""


def _guardar_aplicacion_en_cloud(nombre, version, descripcion, categoria, pagina_web_app, codigo, autor):
    nombre = (nombre or "").strip()
    version = (version or "").strip()
    descripcion = (descripcion or "").strip()
    categoria = (categoria or "General").strip()
    pagina_web_app = (pagina_web_app or "").strip()
    codigo = codigo or ""
    autor_limpio = normalizar_username(autor) or (autor or "").strip() or "comunidad_diamant"

    if not nombre or not version or not codigo.strip():
        return False, "Faltan campos obligatorios (nombre, version o codigo_fuente).", 400

    if pagina_web_app and not pagina_web_app.startswith(('http://', 'https://')):
        pagina_web_app = 'https://' + pagina_web_app

    url_descarga_final = ""
    try:
        nombre_archivo_cs = f"{nombre.lower().replace(' ', '_')}.cs"
        archivo_simulado = io.BytesIO(codigo.encode('utf-8'))
        resultado = cloudinary.uploader.upload(
            archivo_simulado,
            folder="diamant_store_uploads",
            resource_type="raw",
            public_id=nombre_archivo_cs,
            access_mode="public",
            overwrite=True
        )
        url_descarga_final = resultado.get('secure_url', '')
    except Exception as storage_err:
        url_descarga_final = f"error: {str(storage_err)}"

    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('''
            INSERT INTO aplicaciones (nombre, version, descripcion, categoria, codigo_fuente, autor, url_descarga, pagina_web)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, nombre, version, descripcion, categoria, autor, url_descarga, pagina_web, fecha_subida
        ''', (nombre, version, descripcion, categoria, codigo, autor_limpio, url_descarga_final, pagina_web_app))
        nueva_fila = cursor.fetchone()
        conexion.commit()
        cursor.close()
        conexion.close()
        return True, dict(nueva_fila) if nueva_fila else {"nombre": nombre, "version": version, "url_descarga": url_descarga_final}, 201
    except Exception as e:
        return False, f"Error al guardar la app: {str(e)}", 500


def _eliminar_aplicacion_en_cloud(app_id=None, nombre_app=None, borrar_cloudinary=True):
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()

        if app_id is not None:
            cursor.execute("SELECT id, nombre, autor, url_descarga FROM aplicaciones WHERE id = %s", (app_id,))
            fila = cursor.fetchone()
        elif nombre_app:
            limpio = nombre_app.strip().lower()
            guiones = limpio.replace(" ", "_")
            cursor.execute(
                """
                SELECT id, nombre, autor, url_descarga FROM aplicaciones
                WHERE LOWER(nombre) = %s OR LOWER(nombre) = %s
                ORDER BY fecha_subida DESC LIMIT 1
                """,
                (limpio, guiones)
            )
            fila = cursor.fetchone()
        else:
            cursor.close()
            conexion.close()
            return False, "Debes indicar 'id' o 'nombre'.", 400

        if not fila:
            cursor.close()
            conexion.close()
            return False, "Aplicación no encontrada en Diamant Cloud.", 404

        id_encontrado = fila["id"]
        nombre_encontrado = fila["nombre"]

        cursor.execute("DELETE FROM aplicaciones WHERE id = %s", (id_encontrado,))
        conexion.commit()
        cursor.execute("SELECT 1 FROM aplicaciones WHERE LOWER(REPLACE(nombre,' ','_')) = %s LIMIT 1",
                       (nombre_encontrado.lower().replace(" ", "_"),))
        if cursor.fetchone():
            borrar_cloudinary = False
        cursor.close()
        conexion.close()

        if borrar_cloudinary and nombre_encontrado:
            try:
                nombre_archivo_cs = f"{nombre_encontrado.lower().replace(' ', '_')}.cs"
                cloudinary.uploader.destroy(
                    f"diamant_store_uploads/{nombre_archivo_cs}",
                    resource_type="raw"
                )
            except Exception as cloud_err:
                print(f"⚠️ No se pudo borrar archivo en Cloudinary ({nombre_encontrado}): {cloud_err}")

        return True, {"id": id_encontrado, "nombre": nombre_encontrado}, 200
    except Exception as e:
        return False, f"Error al eliminar aplicación: {str(e)}", 500


def _autorizado_para_borrar_app(autor_app, datos, form):
    admin_key = (datos.get("admin_key") or form.get("admin_key") or request.headers.get("X-Admin-Key") or "").strip()
    if admin_key and admin_key == ADMIN_PASSWORD_UPDATE:
        return True, ""

    usuario_req = normalizar_username(
        datos.get("usuario") or datos.get("cuenta") or datos.get("autor") or
        form.get("usuario") or form.get("cuenta") or form.get("autor") or
        session.get("usuario") or ""
    )
    password_req = datos.get("password") or form.get("password") or ""

    if session.get("usuario") and normalizar_username(session.get("usuario")) == normalizar_username(autor_app):
        return True, ""

    if not usuario_req or not password_req:
        return False, "Se requiere clave de administrador o credenciales del autor para eliminar."

    if usuario_req != normalizar_username(autor_app):
        return False, "Solo el autor de la aplicación o un administrador puede eliminarla."

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute("SELECT password, estado_cuenta FROM usuarios WHERE username = %s", (usuario_req,))
        fila = cursor.fetchone()
        cursor.close()
        conexion.close()

        if not fila or not check_password_hash(fila[0], password_req):
            return False, "Credenciales inválidas."
        if (fila[1] or "activa") == "eliminada_temporal":
            return False, "La cuenta está desactivada temporalmente."
        return True, ""
    except Exception as e:
        return False, f"Error validando permisos: {str(e)}"


@app.route('/api/apps/subir', methods=['POST'])
def api_subir_app_diamant_ui():
    """Endpoint POST para subir aplicaciones y limpiar automáticamente versiones inferiores."""
    datos = request.get_json(silent=True) or {}
    form = request.form or {}

    nombre = (datos.get('nombre') or form.get('nombre') or '').strip()
    version = (datos.get('version') or form.get('version') or '').strip()
    descripcion = (datos.get('descripcion') or form.get('descripcion') or '').strip()
    categoria = (datos.get('categoria') or form.get('categoria') or 'General').strip()
    pagina_web_app = (datos.get('pagina_web') or form.get('pagina_web') or '').strip()
    codigo = datos.get('codigo_fuente') if 'codigo_fuente' in datos else form.get('codigo_fuente', '')
    autor = (datos.get('autor') or datos.get('usuario') or datos.get('cuenta') or form.get('autor') or session.get('usuario') or 'comunidad_diamant').strip()
    password = datos.get('password') or form.get('password') or ''
    validar_ia = bool(datos.get('validar_ia', True))

    if not nombre or not version or not (codigo or '').strip():
        return jsonify({"ok": False, "error": "Campos obligatorios incompletos (nombre, version, codigo_fuente)."}), 400

    username_autor = normalizar_username(autor) or "comunidad_diamant"
    if password:
        try:
            conexion = conectar_db()
            cursor = conexion.cursor()
            cursor.execute('SELECT password, estado_cuenta FROM usuarios WHERE username = %s', (username_autor,))
            fila_user = cursor.fetchone()
            cursor.close()
            conexion.close()
            if not fila_user or not check_password_hash(fila_user[0], password):
                return jsonify({"ok": False, "error": "Credenciales de cuenta inválidas para publicar."}), 401
            if (fila_user[1] or "activa") == "eliminada_temporal":
                return jsonify({"ok": False, "error": "La cuenta está desactivada temporalmente."}), 403
        except Exception as e:
            return jsonify({"ok": False, "error": f"Error verificando cuenta: {str(e)}"}), 500

    if validar_ia:
        ok_ia, err_ia = _validar_codigo_csharp_ia(codigo)
        if not ok_ia:
            return jsonify({"ok": False, "error": f"Error de sintaxis C#: {err_ia}"}), 422

    error_bot = _revisar_publicacion(nombre, codigo, username_autor, verificado=bool(password))
    if error_bot:
        return jsonify({"ok": False, "error": error_bot}), 403

    dup_info = detectar_duplicados_apps(nombre_candidato=nombre, codigo_candidato=codigo)
    if not password and any(_normalizar_nombre_app(d['nombre']) == _normalizar_nombre_app(nombre)
                            for d in dup_info['coincidencias_candidato']):
        return jsonify({"ok": False, "error": "Ya existe una app con ese nombre. Actualízala desde la web con tu cuenta."}), 409

    ok_save, payload_or_err, status_code = _guardar_aplicacion_en_cloud(
        nombre=nombre,
        version=version,
        descripcion=descripcion,
        categoria=categoria,
        pagina_web_app=pagina_web_app,
        codigo=codigo,
        autor=username_autor,
    )
    if not ok_save:
        return jsonify({"ok": False, "error": payload_or_err}), status_code

    nuevo_id = payload_or_err.get("id") if isinstance(payload_or_err, dict) else None
    limpieza = limpiar_apps_repetidas_version_inferior(
        nombre_objetivo=nombre,
        excluir_id=nuevo_id,
        dry_run=False
    )

    return jsonify({
        "ok": True,
        "message": "Aplicación publicada en Diamant Store",
        "duplicados_detectados": dup_info["coincidencias_candidato"],
        "versiones_inferiores_eliminadas": limpieza["eliminadas"],
        "app": payload_or_err
    }), 201


@app.route('/api/apps/eliminar', methods=['POST', 'DELETE'])
def api_eliminar_app():
    datos = request.get_json(silent=True) or {}
    form = request.form or {}

    app_id = datos.get("id") or form.get("id") or request.args.get("id")
    nombre_app = (datos.get("nombre") or form.get("nombre") or request.args.get("nombre") or "").strip()

    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        if app_id is not None and str(app_id).strip().isdigit():
            cursor.execute("SELECT autor FROM aplicaciones WHERE id = %s", (int(app_id),))
            fila = cursor.fetchone()
        elif nombre_app:
            limpio = nombre_app.lower()
            guiones = limpio.replace(" ", "_")
            cursor.execute(
                "SELECT autor FROM aplicaciones WHERE LOWER(nombre) = %s OR LOWER(nombre) = %s ORDER BY fecha_subida DESC LIMIT 1",
                (limpio, guiones)
            )
            fila = cursor.fetchone()
        else:
            cursor.close()
            conexion.close()
            return jsonify({"ok": False, "error": "Falta 'id' o 'nombre' de la aplicación."}), 400
        cursor.close()
        conexion.close()

        if not fila:
            return jsonify({"ok": False, "error": "Aplicación no encontrada."}), 404

        permitido, motivo = _autorizado_para_borrar_app(fila["autor"], datos, form)
        if not permitido:
            return jsonify({"ok": False, "error": motivo}), 403

        id_num = int(app_id) if (app_id is not None and str(app_id).strip().isdigit()) else None
        ok_del, info_or_err, status_code = _eliminar_aplicacion_en_cloud(
            app_id=id_num,
            nombre_app=None if id_num is not None else nombre_app,
            borrar_cloudinary=True
        )
        if not ok_del:
            return jsonify({"ok": False, "error": info_or_err}), status_code

        return jsonify({
            "ok": True,
            "message": f"Aplicación '{info_or_err['nombre']}' eliminada de Diamant Cloud.",
            "eliminada": info_or_err
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
@app.errorhandler(404)
def pagina_no_encontrada(error):
    ruta = request.path or "/"
    if ruta.startswith("/api/"):
        return jsonify({
            "ok": False,
            "error": "Endpoint no encontrado en Diamant Cloud.",
            "ruta": ruta
        }), 404

    ruta_safe = html.escape(ruta)
    return f"""
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>404 // Patos navegando — Diamant Cloud</title>
        <style>
            * {{ box-sizing: border-box; }}
            body {{
                margin: 0; min-height: 100vh; display: grid; place-items: center;
                font-family: 'Segoe UI', system-ui, sans-serif; padding: 24px;
                background:
                    radial-gradient(circle at 20% 15%, rgba(0, 210, 255, 0.14), transparent 38%),
                    radial-gradient(circle at 82% 80%, rgba(56, 189, 248, 0.14), transparent 42%),
                    #05070d;
                color: #f8fafc;
            }}
            .card {{
                max-width: 620px; width: 100%;
                background: rgba(15, 20, 34, 0.92);
                border: 1px solid #23304a; border-radius: 24px;
                padding: 34px 30px; box-shadow: 0 24px 60px rgba(0,0,0,0.55);
            }}
            .top {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 18px; }}
            .chip {{
                font-size: 11px; font-weight: 900; letter-spacing: 1px; text-transform: uppercase;
                padding: 5px 11px; border-radius: 999px;
                background: rgba(56, 189, 248, 0.14); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.35);
            }}
            .code {{ font-family: Consolas, monospace; font-size: 13px; color: #94a3b8; }}
            .pond {{
                font-size: 30px; letter-spacing: 8px; padding: 10px 14px;
                border-radius: 14px; background: #091322; border: 1px solid #1b3150;
                margin-bottom: 16px; text-align: center;
            }}
            h1 {{ margin: 0 0 10px; font-size: clamp(32px, 6.5vw, 48px); line-height: 1.05; font-weight: 900; letter-spacing: -0.03em; }}
            h1 span {{ color: #38bdf8; }}
            p {{ margin: 0 0 18px; color: #cbd5e1; line-height: 1.6; font-size: 15px; }}
            .cmd {{
                background: #090d16; border: 1px solid #1e293b; border-radius: 12px;
                padding: 12px 14px; font-family: Consolas, monospace; font-size: 13px;
                color: #7dd3fc; margin-bottom: 22px; overflow-x: auto;
            }}
            .actions {{ display: flex; gap: 10px; flex-wrap: wrap; }}
            a.btn {{
                text-decoration: none; padding: 12px 18px; border-radius: 12px;
                font-weight: 800; font-size: 13.5px; display: inline-block;
            }}
            .primary {{ background: linear-gradient(90deg, #0a6ef2, #00d2ff); color: #050912; }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="top">
                <span class="chip">Diamant Kernel Router</span>
                <span class="code">ERR_DUCKS_404</span>
            </div>
            <div class="pond">🦆〰️🦆〰️🌊</div>
            <h1><span>404</span> patos van navegando por aquí</h1>
            <p>Esta ruta no tiene servidor ni puerto asignado; solo un escuadrón de patos patrullando el agua.</p>
            <div class="cmd">$ diamant-router resolve "{ruta_safe}" &rarr; QUACK_NOT_FOUND</div>
            <div class="actions">
                <a class="btn primary" href="/">Volver a Diamant Store</a>
            </div>
        </div>
    </body>
    </html>
    """, 404



@app.route('/api/apps/<int:app_id>', methods=['DELETE'])
def api_eliminar_app_por_id(app_id):
    datos = request.get_json(silent=True) or {}
    form = request.form or {}

    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute("SELECT autor FROM aplicaciones WHERE id = %s", (app_id,))
        fila = cursor.fetchone()
        cursor.close()
        conexion.close()

        if not fila:
            return jsonify({"ok": False, "error": "App no encontrada"}), 404

        permitido, motivo = _autorizado_para_borrar_app(fila["autor"], datos, form)
        if not permitido:
            return jsonify({"ok": False, "error": motivo}), 403

        ok_del, info_or_err, status_code = _eliminar_aplicacion_en_cloud(app_id=app_id, borrar_cloudinary=True)
        if not ok_del:
            return jsonify({"ok": False, "error": info_or_err}), status_code

        return jsonify({
            "ok": True,
            "message": f"Aplicación '{info_or_err['nombre']}' eliminada.",
            "eliminada": info_or_err
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/panel_apps', methods=['GET'])
def panel_apps():
    apps_lista = []
    error_db = ""
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute("SELECT id, nombre, version, categoria, autor, fecha_subida FROM aplicaciones ORDER BY fecha_subida DESC")
        apps_lista = [dict(r) for r in cursor.fetchall()]
        cursor.close()
        conexion.close()
    except Exception as e:
        error_db = str(e)

    filas = ""
    for a in apps_lista:
        n_safe = html.escape(str(a.get("nombre") or ""))
        v_safe = html.escape(str(a.get("version") or "1.0"))
        c_safe = html.escape(str(a.get("categoria") or "General"))
        aut_safe = html.escape(str(a.get("autor") or "comunidad"))
        aid = a.get("id")
        filas += (
            f"<tr>"
            f"<td><strong>{n_safe}</strong> <span style='color:#94a3b8;font-size:12px;'>v{v_safe}</span></td>"
            f"<td>{c_safe}</td>"
            f"<td style='font-family:monospace;font-size:12.5px;'>@{aut_safe}</td>"
            f"<td><button onclick=\"borrarApp({aid}, '{n_safe}')\" style='background:#dc2626;color:#fff;border:none;padding:7px 12px;border-radius:8px;font-weight:700;cursor:pointer;'>Eliminar</button></td>"
            f"</tr>"
        )

    if not filas:
        filas = "<tr><td colspan='4' style='text-align:center;color:#94a3b8;padding:20px;'>No hay apps publicadas en la nube.</td></tr>"

    aviso = f"<div style='background:rgba(220,38,38,0.15);border:1px solid rgba(220,38,38,0.4);padding:12px;border-radius:10px;margin-bottom:14px;color:#fca5a5;'>{html.escape(error_db)}</div>" if error_db else ""

    return f"""
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Gestionar Apps // Diamant Cloud</title>
        <style>
            body {{ font-family: 'Segoe UI', sans-serif; background:#07080c; color:#f4f7fb; margin:0; padding:30px 16px; display:flex; justify-content:center; }}
            .card {{ background:#131620; border:1px solid #222738; border-radius:20px; padding:26px; width:100%; max-width:820px; }}
            h1 {{ margin:0 0 6px 0; font-size:24px; }}
            p {{ margin:0 0 18px 0; color:#94a3b8; font-size:13.5px; }}
            .row {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; }}
            input {{ flex:1; min-width:220px; padding:11px 14px; border-radius:10px; border:1px solid #222738; background:#1b1f2d; color:#fff; box-sizing:border-box; }}
            .btn-bot {{ background:linear-gradient(90deg,#0a6ef2,#00d2ff); color:#050912; border:none; padding:11px 16px; border-radius:10px; font-weight:800; cursor:pointer; }}
            table {{ width:100%; border-collapse:collapse; background:#0e1017; border-radius:12px; overflow:hidden; }}
            th, td {{ padding:11px 13px; border-bottom:1px solid #1b2234; text-align:left; font-size:13.5px; }}
            th {{ background:#161925; color:#94a3b8; font-size:11.5px; text-transform:uppercase; }}
            a {{ color:#00d2ff; text-decoration:none; font-weight:700; display:inline-block; margin-top:18px; margin-right:16px; }}
        </style>
    </head>
    <body>
        <div class="card">
            <h1>🗑️ Gestionar Apps en Diamant Cloud</h1>
            <p>Ingresa tu clave de administrador para borrar apps o ejecutar el bot que limpia versiones inferiores repetidas.</p>
            {aviso}
            <div class="row">
                <input type="password" id="adminKey" placeholder="Clave de administrador (ADMIN_PASSWORD_UPDATE)">
                <button type="button" class="btn-bot" onclick="limpiarRepetidas()">🤖 Limpiar versiones inferiores</button>
            </div>
            <table>
                <thead><tr><th>Aplicación</th><th>Categoría</th><th>Autor</th><th>Acción</th></tr></thead>
                <tbody>{filas}</tbody>
            </table>
            <a href="/">← Volver a Diamant Store</a>
            <a href="/panel_promos" style="color:#a855f7;">📣 Panel Promos</a>
            <a href="/panel_sospechosas" style="color:#fbbf24;">🕵️ Sospechosas</a>
        </div>
        <script>
            async function borrarApp(id, nombre) {{
                const adminKey = document.getElementById('adminKey').value.trim();
                if (!adminKey) {{ alert('Ingresa la clave de administrador primero.'); return; }}
                if (!confirm(`¿Eliminar "${{nombre}}" (ID ${{id}}) de la nube?`)) return;
                const resp = await fetch(`/api/apps/${{id}}`, {{
                    method: 'DELETE', headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ admin_key: adminKey }})
                }});
                const data = await resp.json();
                alert(data.message || data.error || 'Listo');
                if (resp.ok && data.ok) location.reload();
            }}
            async function limpiarRepetidas() {{
                const adminKey = document.getElementById('adminKey').value.trim();
                if (!adminKey) {{ alert('Ingresa la clave de administrador primero.'); return; }}
                if (!confirm('¿Eliminar automáticamente las versiones inferiores de apps repetidas?')) return;
                const resp = await fetch('/api/bot/limpiar_apps', {{
                    method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ admin_key: adminKey, dry_run: false }})
                }});
                const data = await resp.json();
                alert(data.ok ? `Listo: ${{data.eliminadas_count}} app(s) inferior(es) eliminada(s).` : (data.error || 'Error'));
                if (resp.ok && data.ok) location.reload();
            }}
        </script>
    </body>
    </html>
    """


@app.route('/', methods=['GET'])
def pagina_web():
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('SELECT * FROM aplicaciones WHERE bloqueada IS NOT TRUE ORDER BY fecha_subida DESC')
        apps = [dict(fila) for fila in cursor.fetchall()]
        cursor.close()
        conexion.close()
        apps = _con_iconos(apps)
    except Exception as e:
        apps = []
        print(f"Error cargando apps en página principal: {e}")

    usuario_logueado = session.get('usuario')
    aviso_duplicado = session.pop('aviso_duplicado', None)
    return render_template('tienda.html', aplicaciones=apps, usuario=usuario_logueado, aviso_duplicado=aviso_duplicado)


@app.route('/app/<int:app_id>', methods=['GET'])
def detalle_app_web(app_id):
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('SELECT * FROM aplicaciones WHERE bloqueada IS NOT TRUE AND id = %s', (app_id,))
        app_data = cursor.fetchone()
        cursor.close()
        conexion.close()
    except Exception as e:
        return f"<h3>Error cargando aplicación: {str(e)}</h3>", 500

    if not app_data:
        return "<h3>Aplicación no encontrada en Diamant Shop.</h3>", 404

    nombre_safe = html.escape(str(app_data['nombre'] or ''))
    version_safe = html.escape(str(app_data['version'] or ''))
    cat_safe = html.escape(str(app_data['categoria'] or 'General'))
    autor_safe = html.escape(str(app_data['autor'] or ''))
    descripcion = html.escape(app_data['descripcion'] or "Sin descripción proporcionada.")
    pagina_web_url = (app_data['pagina_web'] or "").strip()
    boton_web = f'<a href="{html.escape(pagina_web_url)}" target="_blank" rel="noopener" class="btn btn-web">🌐 Visitar Página Oficial</a>' if pagina_web_url.startswith(("http://", "https://")) else ''
    url_descarga = html.escape(app_data['url_descarga'] or '#')

    return f'''
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>{nombre_safe} - Diamant Shop</title>
        <style>
            body {{ font-family: 'Segoe UI', sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 40px 20px; display: flex; justify-content: center; }}
            .card {{ background: #1e293b; border-radius: 20px; padding: 35px; max-width: 680px; width: 100%; border: 1px solid #334155; box-shadow: 0 15px 35px rgba(0,0,0,0.4); }}
            .badge {{ background: #2563eb; color: white; padding: 4px 12px; border-radius: 20px; font-size: 12px; font-weight: bold; }}
            h1 {{ margin: 12px 0 6px 0; font-size: 28px; color: #38bdf8; }}
            .meta {{ color: #94a3b8; font-size: 14px; margin-bottom: 24px; }}
            .desc-box {{ background: #0f172a; padding: 20px; border-radius: 14px; line-height: 1.6; color: #e2e8f0; border: 1px solid #1e293b; white-space: pre-wrap; }}
            .actions {{ display: flex; gap: 12px; margin-top: 28px; flex-wrap: wrap; }}
            .btn {{ padding: 12px 20px; border-radius: 10px; text-decoration: none; font-weight: bold; font-size: 14px; }}
            .btn-dl {{ background: #10b981; color: white; }}
            .btn-web {{ background: #3b82f6; color: white; }}
            .btn-back {{ background: #334155; color: #cbd5e1; }}
        </style>
    </head>
    <body>
        <div class="card">
            <span class="badge">{cat_safe}</span>
            <h1>{nombre_safe} <span style="font-size:16px; color:#94a3b8;">v{version_safe}</span></h1>
            <div class="meta">Desarrollado por <strong>@{autor_safe}</strong> • Publicado en Diamant Shop</div>
            <h3>📝 Acerca de esta aplicación</h3>
            <div class="desc-box">{descripcion}</div>
            <div class="actions">
                <a href="{url_descarga}" class="btn btn-dl">⬇️ Descargar Código (.cs)</a>
                {boton_web}
                <a href="/" class="btn btn-back">← Volver a la Tienda</a>
            </div>
        </div>
    </body>
    </html>
    '''


@app.route('/login', methods=['POST'])
def login():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    accion = request.form.get('accion')

    if not username or not password:
        return '<script>alert("Campos vacíos."); window.history.back();</script>'

    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        if accion == "registro":
            if not USUARIO_VALIDO.match(normalizar_username(username)):
                cursor.close()
                conexion.close()
                return '<script>alert("El usuario solo admite letras, números, punto, guion y @."); window.history.back();</script>'
            if _cuenta(normalizar_username(username)):
                cursor.close()
                conexion.close()
                return '<script>alert("El nombre de usuario ya existe."); window.history.back();</script>'
            try:
                password_encriptada = generate_password_hash(password)
                cursor.execute(
                    "INSERT INTO usuarios (username, password, mote, estado_cuenta) VALUES (%s, %s, %s, 'activa')",
                    (username, password_encriptada, username)
                )
                conexion.commit()
                session['usuario'] = username
            except psycopg2.IntegrityError:
                cursor.close()
                conexion.close()
                return '<script>alert("El nombre de usuario ya existe."); window.history.back();</script>'
        else:
            cursor.execute('SELECT password, estado_cuenta FROM usuarios WHERE username = %s', (username,))
            resultado = cursor.fetchone()
            if resultado and check_password_hash(resultado[0], password):
                if resultado[1] == "baneada":
                    cursor.close()
                    conexion.close()
                    return '<script>alert("Cuenta baneada por incumplir las reglas."); window.history.back();</script>'
                if (resultado[1] or "activa") == "eliminada_temporal":
                    cursor.close()
                    conexion.close()
                    return '<script>alert("Esta cuenta está eliminada temporalmente."); window.history.back();</script>'
                session['usuario'] = username
            else:
                cursor.close()
                conexion.close()
                return '<script>alert("Usuario o contraseña incorrectos."); window.history.back();</script>'
        cursor.close()
        conexion.close()
    except Exception as e:
        return f'<script>alert("Error del servidor en DB: {str(e)}"); window.history.back();</script>'

    return redirect(url_for('pagina_web'))


@app.route('/logout')
def logout():
    session.pop('usuario', None)
    return redirect(url_for('pagina_web'))


@app.route('/subir', methods=['POST'])
def subir_app():
    if 'usuario' not in session:
        return redirect(url_for('pagina_web'))

    nombre = request.form.get('nombre')
    version = request.form.get('version')
    descripcion = request.form.get('descripcion', '').strip()
    categoria = request.form.get('categoria')
    pagina_web_app = request.form.get('pagina_web', '').strip()
    codigo = request.form.get('codigo_fuente')
    autor = session['usuario']

    if not nombre or not version or not (codigo or '').strip():
        return '<script>alert("❌ Error: Campos obligatorios vacíos."); window.history.back();</script>'

    error_bot = _revisar_publicacion(nombre, codigo, autor, verificado=True)
    if error_bot:
        return f'<script>alert({json.dumps(error_bot)}); window.history.back();</script>'

    ok_ia, err_ia = _validar_codigo_csharp_ia(codigo)
    if not ok_ia:
        error_formateado = err_ia.replace('"', '\\"').replace('\n', '\\n')
        return f'''
        <script>
            alert("⚠️ Diamant OS Cloud Reviewer - Error:\\n\\n{error_formateado}");
            window.history.back();
        </script>
        '''

    dup_info = detectar_duplicados_apps(nombre_candidato=nombre, codigo_candidato=codigo)
    ok_save, resultado_or_err, _ = _guardar_aplicacion_en_cloud(
        nombre=nombre,
        version=version,
        descripcion=descripcion,
        categoria=categoria,
        pagina_web_app=pagina_web_app,
        codigo=codigo,
        autor=autor,
    )
    if ok_save:
        nuevo_id = resultado_or_err.get("id") if isinstance(resultado_or_err, dict) else None
        limpieza = limpiar_apps_repetidas_version_inferior(
            nombre_objetivo=nombre,
            excluir_id=nuevo_id,
            dry_run=False
        )
        avisos = []
        if dup_info["coincidencias_candidato"]:
            avisos.append(f"Se detectaron {len(dup_info['coincidencias_candidato'])} coincidencia(s) previa(s) para '{nombre}'.")
        if limpieza["eliminadas_count"] > 0:
            avisos.append(f"Bot limpió {limpieza['eliminadas_count']} versión(es) inferior(es) de '{nombre}'.")
        if avisos:
            session['aviso_duplicado'] = " ".join(avisos)
        return redirect(url_for('pagina_web'))
    return f"<h3>{html.escape(str(resultado_or_err))}</h3>"


@app.route('/eliminar/<int:app_id>')
def eliminar_app(app_id):
    if 'usuario' not in session:
        return redirect(url_for('pagina_web'))
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('SELECT autor FROM aplicaciones WHERE id = %s', (app_id,))
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()
        if resultado and normalizar_username(resultado["autor"]) == normalizar_username(session['usuario']):
            _eliminar_aplicacion_en_cloud(app_id=app_id, borrar_cloudinary=True)
    except Exception as e:
        print(f"Error al eliminar la app: {e}")
    return redirect(url_for('pagina_web'))


@app.route('/api/apps', methods=['GET'])
def obtener_apps():
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('SELECT id, nombre, version, descripcion, categoria, autor, url_descarga, pagina_web, fecha_subida FROM aplicaciones WHERE bloqueada IS NOT TRUE ORDER BY fecha_subida DESC')
        apps = [dict(fila) for fila in cursor.fetchall()]
        cursor.close()
        conexion.close()
        return jsonify(_con_iconos(apps))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/apps/<int:app_id>', methods=['GET'])
def obtener_detalle_app_api(app_id):
    try:
        conexion = conectar_db(usar_dict=True)
        cursor = conexion.cursor()
        cursor.execute('SELECT id, nombre, version, descripcion, categoria, autor, url_descarga, pagina_web, fecha_subida FROM aplicaciones WHERE bloqueada IS NOT TRUE AND id = %s', (app_id,))
        fila = cursor.fetchone()
        cursor.close()
        conexion.close()
        if fila:
            return jsonify(dict(fila))
        return jsonify({"error": "App no encontrada"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ===== DESCARGAS, LO MÁS POPULAR Y RESUMEN DEL AÑO =====
# Se cuenta por nombre: al actualizar una app cambia su id, pero no pierde sus descargas
def _registrar_descarga(app_id):
    """Anota una descarga y devuelve la URL de la app (None si la app no existe)."""
    conexion = conectar_db(usar_dict=True)
    try:
        cursor = conexion.cursor()
        cursor.execute("SELECT nombre, url_descarga FROM aplicaciones WHERE bloqueada IS NOT TRUE AND id = %s", (app_id,))
        fila = cursor.fetchone()
        if not fila:
            return None
        cursor.execute("INSERT INTO descargas (clave) VALUES (%s)", (_normalizar_nombre_app(fila["nombre"]),))
        conexion.commit()
        return fila["url_descarga"] or ""
    finally:
        conexion.close()


def _fecha_resumen(anio):
    """El resumen de cada año sale el 28 de diciembre, hora de Chile."""
    return datetime.fromisoformat(f"{anio}-12-28T00:00:00-03:00")


def _ranking(anio=None, limite=5):
    """Apps ordenadas por descargas (de siempre, o de un año en hora de Chile)."""
    conexion = conectar_db(usar_dict=True)
    try:
        cursor = conexion.cursor()
        if anio:
            cursor.execute("SELECT clave, COUNT(*) AS total FROM descargas "
                           "WHERE EXTRACT(YEAR FROM fecha AT TIME ZONE 'America/Santiago') = %s AND fecha < %s GROUP BY clave",
                           (anio, _fecha_resumen(anio)))
        else:
            cursor.execute("SELECT clave, COUNT(*) AS total FROM descargas GROUP BY clave")
        totales = {f["clave"]: f["total"] for f in cursor.fetchall()}
        cursor.execute("SELECT id, nombre, version, categoria, autor FROM aplicaciones WHERE bloqueada IS NOT TRUE ORDER BY id DESC")
        apps = {}
        for f in cursor.fetchall():
            apps.setdefault(_normalizar_nombre_app(f["nombre"]), dict(f))
    finally:
        conexion.close()
    lista = [dict(a, descargas=totales[k]) for k, a in apps.items() if k in totales]
    lista.sort(key=lambda a: a["descargas"], reverse=True)
    return lista[:limite], sum(totales.values())


@app.route('/descargar/<int:app_id>', methods=['GET'])
def descargar_app(app_id):
    try:
        url = _registrar_descarga(app_id)
    except Exception as e:
        print(f"Error registrando descarga: {e}")
        return "No se pudo descargar, intenta de nuevo.", 500
    if not url or not url.startswith("http"):
        return "Aplicación sin archivo para descargar.", 404
    return redirect(url)


@app.route('/api/apps/<int:app_id>/instalada', methods=['POST'])
def api_app_instalada(app_id):
    try:
        if _registrar_descarga(app_id) is None:
            return jsonify({"ok": False, "error": "App no encontrada"}), 404
        return jsonify({"ok": True}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/apps/populares', methods=['GET'])
def api_apps_populares():
    try:
        lista, _ = _ranking()
        return jsonify({"ok": True, "apps": lista}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/resumen/<int:anio>', methods=['GET'])
def api_resumen_anual(anio):
    if not 2026 <= anio <= 2100 or datetime.now(timezone.utc) < _fecha_resumen(anio):
        return jsonify({"ok": False, "error": "Este resumen todavía no está disponible."}), 404
    try:
        top, total = _ranking(anio)
        conexion = conectar_db()
        try:
            cursor = conexion.cursor()
            cursor.execute("SELECT COUNT(*) FROM aplicaciones WHERE EXTRACT(YEAR FROM fecha_subida) = %s", (anio,))
            publicadas = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM usuarios")
            cuentas = cursor.fetchone()[0]
        finally:
            conexion.close()
        return jsonify({"ok": True, "anio": anio, "descargas": total, "top": top,
                        "apps_publicadas": publicadas, "cuentas_totales": cuentas}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/resumen', methods=['GET'])
@app.route('/resumen/<int:anio>', methods=['GET'])
def pagina_resumen(anio=2026):
    if not 2026 <= anio <= 2100:
        return "Resumen no encontrado.", 404
    if datetime.now(timezone.utc) < _fecha_resumen(anio):
        cuerpo = f"<p>El resumen se publica el 28 de diciembre de {anio}. ¡Vuelve pronto! ⏳</p>"
    else:
        try:
            top, total = _ranking(anio)
        except Exception as e:
            print(f"Error generando resumen: {e}")
            return "No se pudo generar el resumen, intenta de nuevo.", 500
        filas = "".join(
            f"<li style='animation-delay:{i * .15}s'><b>{['🥇','🥈','🥉','⭐','⭐'][i]} {html.escape(a['nombre'])}</b>"
            f"<span>{a['descargas']} descargas</span></li>" for i, a in enumerate(top))
        cuerpo = (f"<div class='total'>{total}</div><p>descargas este año</p>"
                  f"<h2>Lo más popular</h2><ol>{filas or '<li>Aún no hay descargas.</li>'}</ol>")
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Resumen {anio} // Diamant</title>
<style>
body{{margin:0;padding:40px 18px;text-align:center;background:#0b0d1a;color:#f4f7fb;font:16px 'Segoe UI',system-ui,sans-serif}}
main{{max-width:560px;margin:auto}}
h1{{font-size:38px}}
.total{{font-size:84px;font-weight:900;color:#facc15;line-height:1}}
ol{{list-style:none;padding:0}}
li{{display:flex;justify-content:space-between;gap:12px;margin:10px 0;padding:16px;border-radius:14px;background:#171b30;animation:subir .6s ease both}}
a{{color:#38bdf8}}
@keyframes subir{{from{{opacity:0;transform:translateY(18px)}}}}
</style></head><body><main>
<h1>🎆 Tu {anio} en Diamant</h1>{cuerpo}<p><a href="/">Volver a la tienda</a></p>
</main></body></html>"""


@app.route('/api/apps/<int:app_id>/codigo', methods=['GET'])
def obtener_codigo_app(app_id):
    try:
        conexion = conectar_db()
        cursor = conexion.cursor()
        cursor.execute('SELECT codigo_fuente, url_descarga FROM aplicaciones WHERE bloqueada IS NOT TRUE AND id = %s', (app_id,))
        resultado = cursor.fetchone()
        cursor.close()
        conexion.close()
        if resultado:
            return jsonify({
                "codigo": resultado[0],
                "url_descarga": resultado[1]
            })
        return jsonify({"error": "App no encontrada"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# =====================================================================
# ⭐ DIAMANT VIP, REGLAS DEL BOT, STRIKES Y BANEOS
# =====================================================================
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
MAX_STRIKES = 3
REGLAS_BOT = [
    (r"vssadmin[^\n]{0,40}delete", "borrar copias de seguridad de Windows"),
    (r"Set-MpPreference|DisableAntiSpyware|DisableRealtimeMonitoring", "desactivar el antivirus"),
    (r"\bformat\s+[a-z]:\s*/", "formatear discos"),
    (r"PhysicalDrive\d", "escribir directo en el disco"),
    (r"SetWindowsHookEx", "capturar el teclado o el ratón"),
    (r"Directory\.Delete\(\s*@?\"[a-z]:\\{1,2}(windows|users)?", "borrar carpetas del sistema"),
]


def _regla_rota(codigo):
    for patron, motivo in REGLAS_BOT:
        if re.search(patron, codigo or "", re.IGNORECASE):
            return motivo
    return None


def _sql(consulta, datos=(), leer=False):
    conexion = conectar_db(usar_dict=True)
    try:
        cursor = conexion.cursor()
        cursor.execute(consulta, datos)
        filas = [dict(f) for f in cursor.fetchall()] if leer else None
        conexion.commit()
        return filas
    finally:
        conexion.close()


def _cuenta(usuario):
    filas = _sql("SELECT username, password, estado_cuenta, vip, strikes FROM usuarios WHERE LOWER(username) = %s",
                 (normalizar_username(usuario),), leer=True)
    return filas[0] if filas else {}


def _banear(usuario):
    u = normalizar_username(usuario)
    _sql("UPDATE usuarios SET estado_cuenta = 'baneada', vip = FALSE WHERE LOWER(username) = %s", (u,))
    _sql("UPDATE aplicaciones SET bloqueada = TRUE WHERE LOWER(autor) = %s", (u,))


def _revisar_publicacion(nombre, codigo, autor, verificado):
    """Devuelve el motivo del rechazo, o None. Solo da strikes si se comprobó quién publica."""
    autor = normalizar_username(autor)
    cuenta = _cuenta(autor)
    if cuenta.get("estado_cuenta") == "baneada":
        return "Cuenta baneada: no puede publicar."
    motivo = _regla_rota(codigo)
    if motivo:
        if not (verificado and cuenta):
            return f"El bot rechazó el código: {motivo}."
        strikes = (cuenta.get("strikes") or 0) + 1
        _sql("UPDATE usuarios SET strikes = %s WHERE LOWER(username) = %s", (strikes, autor))
        if strikes >= MAX_STRIKES:
            _banear(autor)
            return f"El bot rechazó el código: {motivo}. Cuenta baneada."
        return f"El bot rechazó el código: {motivo}. Strike {strikes} de {MAX_STRIKES}."
    # Nadie puede reemplazar ni copiar la app de otro autor
    for a in _sql("SELECT nombre, autor, codigo_fuente FROM aplicaciones", leer=True):
        if normalizar_username(a["autor"]) == autor:
            continue
        if _normalizar_nombre_app(a["nombre"]) == _normalizar_nombre_app(nombre):
            return "Ese nombre pertenece a una app de otro autor."
        if (a.get("codigo_fuente") or "").strip() == (codigo or "").strip():
            return "Ese código ya está publicado por otro autor."
    return None


@app.route('/api/diamant_account/change-password', methods=['POST'])
def cambiar_password():
    datos = request.get_json(silent=True) or {}
    usuario = normalizar_username(datos.get("cuenta"))
    nueva = datos.get("password_nueva") or ""
    try:
        cuenta = _cuenta(usuario)
        if (not cuenta or cuenta.get("estado_cuenta") == "baneada"
                or not check_password_hash(cuenta["password"], datos.get("password_actual") or "")):
            return jsonify({"ok": False, "message": "Contraseña actual incorrecta."}), 401
        if len(nueva) < 4:
            return jsonify({"ok": False, "message": "La nueva contraseña es muy corta."}), 400
        _sql("UPDATE usuarios SET password = %s WHERE LOWER(username) = %s",
             (generate_password_hash(nueva), usuario))
        return jsonify({"ok": True, "message": "Contraseña actualizada."}), 200
    except Exception as e:
        print(f"Error cambiando contraseña: {e}")
        return jsonify({"ok": False, "message": "No se pudo cambiar."}), 500


@app.route('/api/vip/solicitar', methods=['POST'])
def api_vip_solicitar():
    datos = request.get_json(silent=True) or {}
    usuario = normalizar_username(datos.get("cuenta") or session.get("usuario"))
    try:
        cuenta = _cuenta(usuario)
        con_sesion = normalizar_username(session.get("usuario")) == usuario
        if not cuenta or not (con_sesion or check_password_hash(cuenta["password"], datos.get("password") or "")):
            return jsonify({"ok": False, "message": "Cuenta o contraseña incorrecta."}), 401
        apps = _sql("SELECT codigo_fuente FROM aplicaciones WHERE LOWER(autor) = %s AND bloqueada IS NOT TRUE",
                    (usuario,), leer=True)
        if (cuenta.get("estado_cuenta") or "activa") != "activa":
            motivo = "la cuenta no está activa"
        elif cuenta.get("strikes"):
            motivo = "tienes strikes"
        elif not apps:
            motivo = "necesitas al menos una app publicada"
        elif any(_regla_rota(a["codigo_fuente"]) for a in apps):
            motivo = "una de tus apps no cumple las reglas"
        else:
            _sql("UPDATE usuarios SET vip = TRUE WHERE LOWER(username) = %s", (usuario,))
            return jsonify({"ok": True, "message": "⭐ El bot aprobó tu solicitud. ¡Ya eres Diamant VIP!"}), 200
        return jsonify({"ok": False, "message": f"El bot no aprobó la solicitud: {motivo}."}), 200
    except Exception as e:
        print(f"Error en solicitud VIP: {e}")
        return jsonify({"ok": False, "message": "No se pudo revisar, intenta de nuevo."}), 500


def _pagina(titulo, cuerpo):
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{titulo}</title>
<style>body{{margin:0;padding:30px 16px;background:#0b0d1a;color:#f4f7fb;font:15px 'Segoe UI',sans-serif}}
main{{max-width:760px;margin:auto}}input,textarea{{box-sizing:border-box;width:100%;margin:6px 0 14px;padding:11px;border-radius:10px;border:1px solid #2a334a;background:#171b30;color:#fff}}
textarea.code{{height:380px;font:13px Consolas,monospace}}button{{padding:12px 18px;border:0;border-radius:10px;background:#facc15;color:#111;font-weight:800;cursor:pointer}}a{{color:#38bdf8}}</style>
</head><body><main><h1>{titulo}</h1>{cuerpo}<p><a href="/">Volver a la tienda</a></p></main></body></html>"""


@app.route('/vip', methods=['GET'])
def pagina_vip():
    if 'usuario' not in session:
        return _pagina("⭐ Diamant VIP", "<p>Inicia sesión en la tienda para solicitarlo.</p>")
    return _pagina("⭐ Diamant VIP", f"""<p>Con VIP actualizas tus apps tú mismo, sin borrarlas. Necesitas una app publicada y cero strikes.
Romper las reglas suma strikes; con {MAX_STRIKES} se banea la cuenta y sus apps.</p>
<button onclick="pedir()">Enviar solicitud</button><p id="r"></p>
<script>async function pedir(){{const r=await fetch('/api/vip/solicitar',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:'{{}}'}});
document.getElementById('r').textContent=(await r.json()).message;}}</script>""")


@app.route('/actualizar/<int:app_id>', methods=['GET', 'POST'])
def actualizar_app(app_id):
    if 'usuario' not in session:
        return redirect(url_for('pagina_web'))
    usuario = normalizar_username(session['usuario'])
    filas = _sql("SELECT nombre, version, descripcion, codigo_fuente, autor FROM aplicaciones "
                 "WHERE id = %s AND bloqueada IS NOT TRUE", (app_id,), leer=True)
    if not filas or normalizar_username(filas[0]["autor"]) != usuario:
        return _pagina("Sin permiso", "<p>Solo el autor puede actualizar esta app.</p>"), 403
    actual = filas[0]
    cuenta = _cuenta(usuario)
    if not cuenta.get("vip") or cuenta.get("estado_cuenta") == "baneada":
        return _pagina("⭐ Necesitas Diamant VIP", '<p><a href="/vip">Solicitar VIP</a></p>'), 403

    aviso, version, descripcion, codigo = "", actual["version"], actual["descripcion"] or "", actual["codigo_fuente"] or ""
    if request.method == 'POST':
        version = request.form.get('version', '').strip()
        descripcion = request.form.get('descripcion', '').strip()
        codigo = request.form.get('codigo_fuente', '')
        if not version or not codigo.strip():
            aviso = "Faltan la versión o el código."
        elif _parsear_version_tuple(version) <= _parsear_version_tuple(actual["version"]):
            aviso = f"La versión debe ser mayor que {actual['version']}."
        else:
            aviso = _revisar_publicacion(actual["nombre"], codigo, usuario, verificado=True)
        if not aviso:
            ok_ia, err_ia = _validar_codigo_csharp_ia(codigo)
            aviso = "" if ok_ia else f"Error de sintaxis: {err_ia}"
        if not aviso:
            try:
                subida = cloudinary.uploader.upload(
                    io.BytesIO(codigo.encode("utf-8")), folder="diamant_store_uploads", resource_type="raw",
                    public_id=f"{actual['nombre'].lower().replace(' ', '_')}.cs", overwrite=True, invalidate=True)
                _sql("UPDATE aplicaciones SET version = %s, descripcion = %s, codigo_fuente = %s, url_descarga = %s, "
                     "fecha_subida = CURRENT_TIMESTAMP WHERE id = %s",
                     (version, descripcion, codigo, subida["secure_url"], app_id))
                session['aviso_duplicado'] = f"'{actual['nombre']}' actualizada a v{version}."
                return redirect(url_for('pagina_web'))
            except Exception as e:
                print(f"Error actualizando app: {e}")
                aviso = "No se pudo guardar, intenta de nuevo."

    return _pagina(f"⬆️ Actualizar {html.escape(actual['nombre'])}", f"""<p style="color:#fca5a5">{html.escape(aviso or '')}</p>
<form method="POST"><label>Versión nueva</label><input name="version" value="{html.escape(version)}" required>
<label>Descripción</label><input name="descripcion" value="{html.escape(descripcion)}">
<label>Código C#</label><textarea class="code" name="codigo_fuente" required>{html.escape(codigo)}</textarea>
<button>Publicar actualización</button></form>""")


@app.route('/api/admin/moderar', methods=['POST'])
def api_admin_moderar():
    datos = request.get_json(silent=True) or {}
    if datos.get("admin_key") != ADMIN_PASSWORD_UPDATE:
        return jsonify({"ok": False, "message": "Clave incorrecta."}), 403
    u, accion = normalizar_username(datos.get("cuenta")), datos.get("accion")
    if not _cuenta(u):
        return jsonify({"ok": False, "message": "La cuenta no existe."}), 404
    if accion == "banear":
        _banear(u)
    elif accion == "perdonar":
        _sql("UPDATE usuarios SET estado_cuenta = 'activa', strikes = 0 WHERE LOWER(username) = %s", (u,))
        _sql("UPDATE aplicaciones SET bloqueada = FALSE WHERE LOWER(autor) = %s", (u,))
    elif accion == "quitar_vip":
        _sql("UPDATE usuarios SET vip = FALSE WHERE LOWER(username) = %s", (u,))
    else:
        return jsonify({"ok": False, "message": "Acción no válida."}), 400
    return jsonify({"ok": True, "message": "Listo."}), 200


@app.route('/panel_vip', methods=['GET'])
def panel_vip():
    return _pagina("🛡️ Moderación", """<input id="k" type="password" placeholder="Clave admin"><input id="u" placeholder="Usuario">
<button onclick="m('banear')">Banear</button> <button onclick="m('perdonar')">Perdonar</button> <button onclick="m('quitar_vip')">Quitar VIP</button><p id="r"></p>
<script>async function m(accion){if(!confirm(accion+'?'))return;const r=await fetch('/api/admin/moderar',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({accion,admin_key:document.getElementById('k').value,cuenta:document.getElementById('u').value})});
document.getElementById('r').textContent=(await r.json()).message;}</script>""")


# =====================================================================
# 🔐 DIAMANT ID: CÓDIGO EN EL SERVIDOR Y SESIONES POR EQUIPO
# =====================================================================
URL_PUBLICA = os.environ.get("URL_PUBLICA", "https://diamant-cloud.onrender.com").rstrip("/")
# Actívalo (EXIGIR_SESION=1) cuando el C# ya envíe X-Session-Token
EXIGIR_SESION = os.environ.get("EXIGIR_SESION") == "1"


def _ahora():
    return datetime.now(timezone.utc)


def _huella(texto):
    return hashlib.sha256((texto or "").encode("utf-8")).hexdigest()


def _correo(destino, asunto, texto, cuerpo_html):
    ok, _ = _enviar_via_brevo_api(destino, asunto, texto, cuerpo_html, nombre_remitente="Diamant ID")
    if ok or not SMTP_PASS:
        return ok
    try:
        msg = EmailMessage()
        msg['Subject'], msg['From'], msg['To'] = asunto, SMTP_USER, destino
        msg.set_content(texto)
        msg.add_alternative(cuerpo_html, subtype="html")
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=20) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True
    except Exception as e:
        print(f"Error enviando correo: {e}")
        return False


def _marco_correo(titulo, cuerpo):
    return (f"<div style='background:#0b0e17;padding:24px;font-family:Segoe UI,Arial,sans-serif'>"
            f"<div style='max-width:520px;margin:auto;background:#141927;border:1px solid #26334d;border-radius:16px;color:#cbd5e1'>"
            f"<div style='background-color:#1b3668;padding:22px;text-align:center;color:#fff;font-size:20px;font-weight:800;border-radius:16px 16px 0 0'>💎 {titulo}</div>"
            f"<div style='padding:24px;line-height:1.6'>{cuerpo}<p style='font-size:11px;color:#64748b'>Diamant Company</p></div></div></div>")


def _enviar_codigo(usuario, destino):
    previo = _sql("SELECT enviado FROM codigos_2fa WHERE username = %s", (usuario,), leer=True)
    if previo and (_ahora() - previo[0]["enviado"]).total_seconds() < 30:
        return True  # evita inundar el correo
    codigo = f"{int.from_bytes(os.urandom(4), 'big') % 1000000:06d}"
    _sql("INSERT INTO codigos_2fa (username, codigo_hash, expira, enviado, intentos) VALUES (%s, %s, %s, %s, 0) "
         "ON CONFLICT (username) DO UPDATE SET codigo_hash = EXCLUDED.codigo_hash, expira = EXCLUDED.expira, "
         "enviado = EXCLUDED.enviado, intentos = 0",
         (usuario, _huella(codigo), _ahora() + timedelta(seconds=120), _ahora()))
    return _correo(destino, "🔒 Código de verificación Diamant ID", f"Tu código es {codigo}. Expira en 2 minutos.",
                   _marco_correo("DIAMANT ID", f"<p>Tu código (expira en 2 minutos):</p><p style='font-size:32px;letter-spacing:8px;color:#38bdf8;text-align:center'>{codigo}</p>"))


def _codigo_valido(usuario, codigo):
    # Suma el intento antes de comparar: máximo 5 por código
    filas = _sql("UPDATE codigos_2fa SET intentos = intentos + 1 WHERE username = %s RETURNING codigo_hash, expira, intentos",
                 (usuario,), leer=True)
    if not filas or filas[0]["intentos"] > 5 or _ahora() > filas[0]["expira"] or filas[0]["codigo_hash"] != _huella(codigo):
        return False
    _sql("DELETE FROM codigos_2fa WHERE username = %s", (usuario,))
    return True


def _plazo(login_count):
    if login_count <= 1:
        return timedelta(hours=24)
    return timedelta(days=3) if login_count <= 3 else timedelta(days=7)


def _enviar_alerta(usuario, device_id):
    """Segundo correo, con tokens nuevos para confirmar o revocar."""
    cuenta = _sql("SELECT correo_recuperacion FROM usuarios WHERE LOWER(username) = %s", (usuario,), leer=True)
    destino = (cuenta[0]["correo_recuperacion"] if cuenta else "") or (usuario if "@" in usuario else "")
    if not destino:
        return False
    si, no = os.urandom(24).hex(), os.urandom(24).hex()
    fila = _sql("UPDATE dispositivos SET confirm_hash = %s, revoke_hash = %s, correo_enviado = %s "
                "WHERE username = %s AND device_id = %s RETURNING nombre, expires_at",
                (_huella(si), _huella(no), _ahora(), usuario, device_id), leer=True)[0]
    enlace_si = f"{URL_PUBLICA}/auth/confirm-device?token={si}"
    enlace_no = f"{URL_PUBLICA}/auth/revoke-device?token={no}"
    estilo = "display:inline-block;padding:12px 18px;border-radius:10px;color:#fff;text-decoration:none;font-weight:800;margin:6px"
    return _correo(destino, "¿Fuiste tú? Nuevo inicio de sesión en Diamant ID",
                   f"Inicio de sesión en {fila['nombre']}.\nSí, fui yo: {enlace_si}\nNo fui yo: {enlace_no}",
                   _marco_correo("¿Fuiste tú?", f"<p>Se inició sesión en <b>{html.escape(fila['nombre'])}</b>. "
                                 f"Si no confirmas, la sesión se cerrará sola.</p><p style='text-align:center'>"
                                 f"<a href='{enlace_si}' style='{estilo};background:#16a34a'>Sí, fui yo</a>"
                                 f"<a href='{enlace_no}' style='{estilo};background:#dc2626'>No fui yo</a></p>"))


def _estado_sesion(token):
    """Devuelve (fila del equipo, None) o (None, motivo)."""
    if not token:
        return None, "invalid"
    filas = _sql("SELECT d.*, u.estado_cuenta FROM dispositivos d JOIN usuarios u ON LOWER(u.username) = d.username "
                 "WHERE d.session_hash = %s", (_huella(token),), leer=True)
    if not filas:
        return None, "invalid"
    d = filas[0]
    if d["status"] == "revoked" or (d["estado_cuenta"] or "activa") != "activa":
        return None, "revoked"
    if d["status"] == "expired" or (d["status"] == "pending_confirmation" and _ahora() > d["expires_at"]):
        _sql("UPDATE dispositivos SET status = 'expired' WHERE username = %s AND device_id = %s",
             (d["username"], d["device_id"]))
        return None, "confirmation_expired"
    return d, None


@app.before_request
def _exigir_equipo_confiable():
    if not EXIGIR_SESION or request.method != "POST" or request.path not in (
            "/api/diamant_account/change-password", "/api/diamant_account/actualizar_perfil", "/api/apps/subir"):
        return None
    datos = request.get_json(silent=True) or {}
    d, motivo = _estado_sesion(request.headers.get("X-Session-Token"))
    quien = normalizar_username(datos.get("cuenta") or datos.get("autor"))
    if not d or d["status"] != "trusted" or d["username"] != quien:
        return jsonify({"ok": False, "reason": motivo or "pending_confirmation",
                        "message": "Confirma este equipo desde tu correo."}), 401
    return None


@app.route('/auth/verify-code', methods=['POST'])
def auth_verify_code():
    datos = request.get_json(silent=True) or {}
    usuario = normalizar_username(datos.get("cuenta"))
    device_id = str(datos.get("device_id") or "").strip()
    nombre = str(datos.get("device_name") or "Equipo").strip()[:60]
    if not usuario or not 16 <= len(device_id) <= 64:
        return jsonify({"ok": False, "message": "Faltan datos del equipo."}), 400
    if not _codigo_valido(usuario, str(datos.get("codigo") or "").strip()):
        return jsonify({"ok": False, "message": "Código inválido o expirado."}), 400
    if (_cuenta(usuario).get("estado_cuenta") or "activa") != "activa":
        return jsonify({"ok": False, "message": "La cuenta no está activa."}), 403

    previo = _sql("SELECT status, login_count FROM dispositivos WHERE username = %s AND device_id = %s",
                  (usuario, device_id), leer=True)
    anterior = previo[0] if previo else {"status": None, "login_count": 0}
    # Un equipo revocado empieza de cero
    veces = 1 if anterior["status"] == "revoked" else anterior["login_count"] + 1
    estado = "trusted" if anterior["status"] == "trusted" else "pending_confirmation"
    vence = None if estado == "trusted" else _ahora() + _plazo(veces)
    token = os.urandom(32).hex()
    _sql("INSERT INTO dispositivos (username, device_id, nombre, session_hash, login_count, status, created_at, expires_at) "
         "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (username, device_id) DO UPDATE SET "
         "nombre = EXCLUDED.nombre, session_hash = EXCLUDED.session_hash, login_count = EXCLUDED.login_count, "
         "status = EXCLUDED.status, created_at = EXCLUDED.created_at, expires_at = EXCLUDED.expires_at",
         (usuario, device_id, nombre, _huella(token), veces, estado, _ahora(), vence))
    enviado = _enviar_alerta(usuario, device_id) if estado != "trusted" else False
    return jsonify({"ok": True, "session_token": token, "status": estado, "login_count": veces,
                    "expires_at": vence.isoformat() if vence else None, "correo_enviado": enviado}), 200


@app.route('/auth/session-status', methods=['GET'])
def auth_session_status():
    d, motivo = _estado_sesion(request.headers.get("X-Session-Token"))
    if not d:
        return jsonify({"ok": False, "reason": motivo}), 401
    return jsonify({"ok": True, "status": d["status"], "device_name": d["nombre"],
                    "expires_at": d["expires_at"].isoformat() if d["expires_at"] else None}), 200


@app.route('/auth/resend-confirmation', methods=['POST'])
def auth_resend():
    d, motivo = _estado_sesion(request.headers.get("X-Session-Token"))
    if not d:
        return jsonify({"ok": False, "reason": motivo}), 401
    if d["status"] == "trusted":
        return jsonify({"ok": True, "message": "Este equipo ya es de confianza."}), 200
    if d["correo_enviado"] and (_ahora() - d["correo_enviado"]).total_seconds() < 60:
        return jsonify({"ok": False, "message": "Espera un minuto antes de reenviar."}), 429
    ok = _enviar_alerta(d["username"], d["device_id"])
    return jsonify({"ok": ok, "message": "Correo reenviado." if ok else "No se pudo enviar."}), 200 if ok else 500


@app.route('/auth/confirm-device', methods=['GET', 'POST'])
def auth_confirm_device():
    # Abrir el enlace no hace nada: algunos correos lo visitan solos. Se actúa al pulsar el botón
    token = request.values.get("token", "")
    filas = _sql("SELECT nombre, status, expires_at FROM dispositivos WHERE confirm_hash = %s", (_huella(token),), leer=True)
    d = filas[0] if filas else None
    if d and d["status"] == "trusted":
        return _pagina("✅ Equipo confirmado", "<p>Ya es un equipo de confianza.</p>")
    if not d or d["status"] != "pending_confirmation" or _ahora() > d["expires_at"]:
        return _pagina("Enlace no válido", "<p>El enlace venció o ya no sirve. Inicia sesión de nuevo.</p>"), 400
    if request.method == "POST":
        _sql("UPDATE dispositivos SET status = 'trusted', expires_at = NULL WHERE confirm_hash = %s", (_huella(token),))
        return _pagina("✅ Equipo confirmado", "<p>Listo, este equipo es de confianza.</p>")
    return _pagina("¿Fuiste tú?", f"<p>Equipo: <b>{html.escape(d['nombre'])}</b></p><form method='POST'>"
                   f"<input type='hidden' name='token' value='{html.escape(token)}'><button>Sí, fui yo</button></form>")


@app.route('/auth/revoke-device', methods=['GET', 'POST'])
def auth_revoke_device():
    token = request.values.get("token", "")
    filas = _sql("SELECT username, device_id, nombre FROM dispositivos WHERE revoke_hash = %s", (_huella(token),), leer=True)
    if not filas:
        return _pagina("Enlace no válido", "<p>Este enlace ya no sirve.</p>"), 400
    d = filas[0]
    aviso = ""
    if request.method == "POST":
        nueva = request.form.get("nueva", "")
        if len(nueva) < 8:
            aviso = "La contraseña nueva debe tener al menos 8 caracteres."
        else:
            # Quien entró sabe la clave: se cambia y se cierran TODOS los equipos
            _sql("UPDATE usuarios SET password = %s WHERE LOWER(username) = %s", (generate_password_hash(nueva), d["username"]))
            _sql("UPDATE dispositivos SET status = 'revoked', revoke_hash = NULL, confirm_hash = NULL WHERE username = %s",
                 (d["username"],))
            _sql("DELETE FROM codigos_2fa WHERE username = %s", (d["username"],))
            return _pagina("🛡️ Cuenta protegida", "<p>Cerramos todas las sesiones y cambiamos tu contraseña.</p>")
    return _pagina("No fui yo", f"<p>Equipo: <b>{html.escape(d['nombre'])}</b></p><p style='color:#fca5a5'>{aviso}</p>"
                   f"<form method='POST'><input type='hidden' name='token' value='{html.escape(token)}'>"
                   f"<label>Contraseña nueva</label><input type='password' name='nueva' minlength='8' required>"
                   f"<button>Cerrar sesiones y cambiar contraseña</button></form>")


# =====================================================================
# 🖼️ ICONOS PERSONALIZADOS
# =====================================================================
USUARIO_VALIDO = re.compile(r"^[\w.@+-]{2,60}$")
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024


def _con_iconos(apps):
    """Agrega icono_url. Se guarda por nombre y autor, así sobrevive a las actualizaciones."""
    try:
        iconos = {(f["clave"], f["autor"]): f["url"] for f in _sql("SELECT clave, autor, url FROM iconos", leer=True)}
    except Exception as e:
        print(f"Error leyendo iconos: {e}")
        iconos = {}
    for a in apps:
        clave = (_normalizar_nombre_app(a.get("nombre")), normalizar_username(a.get("autor")))
        a["icono_url"] = iconos.get(clave, "")
    return apps


def _es_imagen(datos):
    return (datos.startswith(b"\x89PNG") or datos.startswith(b"\xff\xd8\xff")
            or (datos[:4] == b"RIFF" and datos[8:12] == b"WEBP"))


@app.route('/icono/<int:app_id>', methods=['GET', 'POST'])
def icono_app(app_id):
    if 'usuario' not in session:
        return redirect(url_for('pagina_web'))
    usuario = normalizar_username(session['usuario'])
    filas = _sql("SELECT nombre, autor FROM aplicaciones WHERE id = %s AND bloqueada IS NOT TRUE", (app_id,), leer=True)
    if (not filas or normalizar_username(filas[0]["autor"]) != usuario
            or _cuenta(usuario).get("estado_cuenta") == "baneada"):
        return _pagina("Sin permiso", "<p>Solo el autor puede cambiar el icono.</p>"), 403
    nombre, aviso = filas[0]["nombre"], ""
    if request.method == 'POST':
        archivo = request.files.get("icono")
        datos = archivo.read(1024 * 1024 + 1) if archivo else b""
        if not datos or len(datos) > 1024 * 1024 or not _es_imagen(datos):
            aviso = "Sube una imagen PNG, JPG o WEBP de máximo 1 MB."
        else:
            try:
                clave = _normalizar_nombre_app(nombre)
                subida = cloudinary.uploader.upload(
                    io.BytesIO(datos), folder="diamant_store_icons", resource_type="image",
                    public_id=_huella(f"{clave}|{usuario}")[:24], overwrite=True, invalidate=True,
                    format="png", transformation=[{"width": 256, "height": 256, "crop": "fill"}])
                _sql("INSERT INTO iconos (clave, autor, url) VALUES (%s, %s, %s) "
                     "ON CONFLICT (clave, autor) DO UPDATE SET url = EXCLUDED.url",
                     (clave, usuario, subida["secure_url"]))
                session['aviso_duplicado'] = f"Icono de '{nombre}' actualizado."
                return redirect(url_for('pagina_web'))
            except Exception as e:
                print(f"Error subiendo icono: {e}")
                aviso = "No se pudo subir el icono, intenta de nuevo."
    return _pagina(f"🖼️ Icono de {html.escape(nombre)}", f"""<p style="color:#fca5a5">{aviso}</p>
<form method="POST" enctype="multipart/form-data">
<label>Imagen cuadrada (PNG, JPG o WEBP, máximo 1 MB)</label>
<input type="file" name="icono" accept="image/png,image/jpeg,image/webp" required>
<button>Guardar icono</button></form>""")


# =====================================================================
# 🪙 DIAMANT COINS Y 🧩 EXTENSIONES (DLC)
# =====================================================================
# Las monedas no se compran con dinero ni se regalan entre cuentas
PRECIO_MAXIMO = 1000


def _hoy_chile():
    return datetime.now(ZoneInfo("America/Santiago")).date()


def _saldo(usuario):
    return _sql("SELECT COALESCE(SUM(cantidad), 0) AS s FROM monedas WHERE username = %s", (usuario,), leer=True)[0]["s"]


def _dar_monedas(usuario, cantidad, clave, motivo):
    """Entrega una sola vez por clave. Devuelve True si se entregó ahora."""
    return bool(_sql("INSERT INTO monedas (username, cantidad, clave, motivo) VALUES (%s, %s, %s, %s) "
                     "ON CONFLICT (username, clave) DO NOTHING RETURNING cantidad",
                     (usuario, cantidad, clave, motivo), leer=True))


def _premios(usuario):
    """Misiones y regalos que hoy le corresponden: (clave, monedas, texto)."""
    hoy = _hoy_chile()
    año, semana, _ = hoy.isocalendar()
    lista = [(f"diaria-{hoy}", 10, "📅 Visita diaria"),
             (f"bot-{año}-{semana}", 5 + int(_huella(f"{usuario}{año}{semana}"), 16) % 46, "🤖 Regalo semanal del bot")]
    if _sql("SELECT 1 AS x FROM aplicaciones WHERE LOWER(autor) = %s AND bloqueada IS NOT TRUE LIMIT 1", (usuario,), leer=True):
        lista.append(("mision-app", 100, "🚀 Publicar tu primera app"))
    if _sql("SELECT 1 AS x FROM iconos WHERE autor = %s LIMIT 1", (usuario,), leer=True):
        lista.append(("mision-icono", 30, "🖼️ Ponerle icono a una app"))
    if hoy.month == 1 and hoy.day <= 7:
        lista.append((f"anonuevo-{hoy.year}", 100, "🎆 Regalo de Año Nuevo"))
    if hoy.month == 10 and hoy.day >= 24:
        lista.append((f"halloween-{hoy.year}", 80, "🎃 Regalo de Halloween"))
    if hoy.month == 12 and 18 <= hoy.day <= 31:
        lista.append((f"navidad-{hoy.year}", 150, "🎄 Regalo de Navidad"))
    cumple = _sql("SELECT cumple FROM usuarios WHERE LOWER(username) = %s", (usuario,), leer=True)
    if cumple and cumple[0]["cumple"] == hoy.strftime("%m-%d"):
        lista.append((f"cumple-{hoy.year}", 200, "🎂 Regalo de cumpleaños"))
    return lista


def _usuario_activo():
    """Usuario de la web o de Diamant UI (X-Session-Token); None si no puede operar."""
    usuario = normalizar_username(session.get("usuario"))
    if not usuario:
        d, _ = _estado_sesion(request.headers.get("X-Session-Token"))
        usuario = d["username"] if d else ""
    if usuario and (_cuenta(usuario).get("estado_cuenta") or "") in ("activa", ""):
        return usuario if _cuenta(usuario) else None
    return None


@app.route('/monedas', methods=['GET', 'POST'])
def pagina_monedas():
    u = _usuario_activo()
    if not u:
        return _pagina("🪙 Diamant Coins", "<p>Inicia sesión en la tienda para ver tus monedas.</p>"), 401
    aviso = ""
    if request.method == "POST":
        if request.form.get("cumple"):
            try:
                fecha = datetime.strptime(request.form["cumple"], "%Y-%m-%d").strftime("%m-%d")
                # Solo se puede guardar una vez
                _sql("UPDATE usuarios SET cumple = %s WHERE LOWER(username) = %s AND cumple IS NULL", (fecha, u))
                aviso = "Cumpleaños guardado."
            except ValueError:
                aviso = "Fecha no válida."
        else:
            for clave, monto, texto in _premios(u):
                if clave == request.form.get("clave") and _dar_monedas(u, monto, clave, texto):
                    aviso = f"+{monto} monedas: {texto}"
    cobrados = {f["clave"] for f in _sql("SELECT clave FROM monedas WHERE username = %s", (u,), leer=True)}
    filas = "".join(
        f"<form method='POST'><input type='hidden' name='clave' value='{clave}'><p>{texto}: <b>{monto}</b> 🪙 "
        + ("✅ Cobrado" if clave in cobrados else "<button>Cobrar</button>") + "</p></form>"
        for clave, monto, texto in _premios(u))
    if not _sql("SELECT cumple FROM usuarios WHERE LOWER(username) = %s", (u,), leer=True)[0]["cumple"]:
        filas += ("<form method='POST'><label>Tu cumpleaños (se guarda una sola vez)</label>"
                  "<input type='date' name='cumple' required><button>Guardar</button></form>")
    return _pagina("🪙 Diamant Coins", f"<h2>Saldo: {_saldo(u)} 🪙</h2><p style='color:#facc15'>{aviso}</p>{filas}")


def _comprar(usuario, dlc_id):
    conexion = conectar_db(usar_dict=True)
    try:
        cursor = conexion.cursor()
        # Un bloqueo por usuario evita gastar dos veces con clics simultáneos
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (usuario,))
        cursor.execute("SELECT nombre, precio, autor FROM dlcs WHERE id = %s", (dlc_id,))
        dlc = cursor.fetchone()
        if not dlc:
            return "Esa extensión no existe."
        cursor.execute("SELECT 1 FROM compras WHERE username = %s AND dlc_id = %s", (usuario, dlc_id))
        if cursor.fetchone() or dlc["autor"] == usuario:
            return "Ya la tienes."
        cursor.execute("SELECT COALESCE(SUM(cantidad), 0) AS s FROM monedas WHERE username = %s", (usuario,))
        if cursor.fetchone()["s"] < dlc["precio"]:
            return "No te alcanzan las monedas."
        cursor.execute("INSERT INTO compras (username, dlc_id) VALUES (%s, %s)", (usuario, dlc_id))
        if dlc["precio"]:
            for quien, monto, texto in ((usuario, -dlc["precio"], "Compra"), (dlc["autor"], dlc["precio"], "Venta")):
                cursor.execute("INSERT INTO monedas (username, cantidad, clave, motivo) VALUES (%s, %s, %s, %s)",
                               (quien, monto, f"dlc-{dlc_id}-{usuario}", f"{texto}: {dlc['nombre']}"))
        conexion.commit()
        return "¡Listo! La extensión es tuya."
    finally:
        conexion.close()


def _app_visible(app_id):
    filas = _sql("SELECT nombre, autor FROM aplicaciones WHERE id = %s AND bloqueada IS NOT TRUE", (app_id,), leer=True)
    return filas[0] if filas else None


@app.route('/extensiones/<int:app_id>', methods=['GET', 'POST'])
def pagina_extensiones(app_id):
    juego = _app_visible(app_id)
    if not juego:
        return _pagina("🧩 Extensiones", "<p>La app no existe.</p>"), 404
    clave, autor = _normalizar_nombre_app(juego["nombre"]), normalizar_username(juego["autor"])
    u, aviso = _usuario_activo(), ""
    if request.method == "POST" and u:
        if request.form.get("comprar", "").isdigit():
            dlc_id = int(request.form["comprar"])
            if _sql("SELECT 1 AS x FROM dlcs WHERE id = %s AND app_clave = %s AND autor = %s", (dlc_id, clave, autor), leer=True):
                aviso = _comprar(u, dlc_id)
        elif u == autor:
            nombre = request.form.get("nombre", "").strip()[:60]
            codigo = request.form.get("codigo", "")
            precio = request.form.get("precio", "0")
            if not nombre or not codigo.strip() or not precio.isdigit() or int(precio) > PRECIO_MAXIMO:
                aviso = f"Completa nombre, código y un precio entre 0 y {PRECIO_MAXIMO}."
            else:
                aviso = _revisar_publicacion(juego["nombre"], codigo, u, verificado=True)
                if not aviso:
                    _sql("INSERT INTO dlcs (app_clave, autor, nombre, descripcion, precio, codigo) VALUES (%s, %s, %s, %s, %s, %s)",
                         (clave, autor, nombre, request.form.get("descripcion", "")[:300], int(precio), codigo))
                    aviso = "Extensión publicada."
    mias = {f["dlc_id"] for f in _sql("SELECT dlc_id FROM compras WHERE username = %s", (u or "",), leer=True)}
    lista = ""
    for d in _sql("SELECT id, nombre, descripcion, precio FROM dlcs WHERE app_clave = %s AND autor = %s ORDER BY id",
                  (clave, autor), leer=True):
        if u and (u == autor or d["id"] in mias):
            accion = f"<a href='/dlc/{d['id']}'>📥 Descargar</a>"
        elif u:
            accion = f"<form method='POST'><button name='comprar' value='{d['id']}'>Obtener</button></form>"
        else:
            accion = "<small>Inicia sesión para obtenerla.</small>"
        precio = f"{d['precio']} 🪙" if d["precio"] else "Gratis"
        lista += f"<h3>{html.escape(d['nombre'])} · {precio}</h3><p>{html.escape(d['descripcion'] or '')}</p>{accion}"
    nueva = ""
    if u == autor:
        nueva = f"""<hr><h2>Nueva extensión</h2><form method="POST"><label>Nombre</label><input name="nombre" required>
<label>Descripción</label><input name="descripcion"><label>Precio (0 = gratis)</label>
<input type="number" name="precio" value="0" min="0" max="{PRECIO_MAXIMO}">
<label>Código C#</label><textarea class="code" name="codigo" required></textarea><button>Publicar</button></form>"""
    saldo = f"<p>Tu saldo: {_saldo(u)} 🪙 · <a href='/monedas'>Conseguir más</a></p>" if u else ""
    return _pagina(f"🧩 Extensiones de {html.escape(juego['nombre'])}",
                   f"{saldo}<p style='color:#facc15'>{html.escape(aviso)}</p>{lista or '<p>Todavía no hay extensiones.</p>'}{nueva}")


@app.route('/dlc/<int:dlc_id>', methods=['GET'])
def descargar_dlc(dlc_id):
    u = _usuario_activo()
    filas = _sql("SELECT nombre, autor, codigo, app_clave FROM dlcs WHERE id = %s", (dlc_id,), leer=True)
    if not u or not filas:
        return jsonify({"ok": False, "message": "No disponible."}), 401 if not u else 404
    d = filas[0]
    visible = any(_normalizar_nombre_app(a["nombre"]) == d["app_clave"] and normalizar_username(a["autor"]) == d["autor"]
                  for a in _sql("SELECT nombre, autor FROM aplicaciones WHERE bloqueada IS NOT TRUE", leer=True))
    tiene = u == d["autor"] or _sql("SELECT 1 AS x FROM compras WHERE username = %s AND dlc_id = %s", (u, dlc_id), leer=True)
    if not visible or not tiene:
        return jsonify({"ok": False, "message": "No tienes esta extensión."}), 403
    return Response(d["codigo"], mimetype="text/plain",
                    headers={"Content-Disposition": f"attachment; filename=dlc_{dlc_id}.cs"})


# ---------- API para Diamant UI (X-Session-Token) ----------
def _sin_sesion():
    return jsonify({"ok": False, "message": "Inicia sesión en Diamant Coins."}), 401


@app.route('/api/coins', methods=['GET', 'POST'])
def api_coins():
    u = _usuario_activo()
    if not u:
        return _sin_sesion()
    mensaje = ""
    if request.method == "POST":
        pedida = (request.get_json(silent=True) or {}).get("clave")
        mensaje = "Ese premio no está disponible."
        for clave, monto, texto in _premios(u):
            if clave == pedida and _dar_monedas(u, monto, clave, texto):
                mensaje = f"+{monto} monedas: {texto}"
    cobrados = {f["clave"] for f in _sql("SELECT clave FROM monedas WHERE username = %s", (u,), leer=True)}
    return jsonify({"ok": True, "saldo": _saldo(u), "message": mensaje,
                    "premios": [{"clave": k, "monedas": m, "texto": t, "cobrado": k in cobrados}
                                for k, m, t in _premios(u)]}), 200


@app.route('/api/extensiones/<int:app_id>', methods=['GET'])
def api_extensiones(app_id):
    juego = _app_visible(app_id)
    if not juego:
        return jsonify({"ok": False, "message": "La app no existe."}), 404
    autor = normalizar_username(juego["autor"])
    u = _usuario_activo()
    mias = {f["dlc_id"] for f in _sql("SELECT dlc_id FROM compras WHERE username = %s", (u or "",), leer=True)}
    lista = _sql("SELECT id, nombre, descripcion, precio FROM dlcs WHERE app_clave = %s AND autor = %s ORDER BY id",
                 (_normalizar_nombre_app(juego["nombre"]), autor), leer=True)
    for d in lista:
        d["tiene"] = bool(u) and (u == autor or d["id"] in mias)
    return jsonify({"ok": True, "extensiones": lista}), 200


@app.route('/api/dlc/<int:dlc_id>/obtener', methods=['POST'])
def api_obtener_dlc(dlc_id):
    u = _usuario_activo()
    if not u:
        return _sin_sesion()
    d, _ = _estado_sesion(request.headers.get("X-Session-Token"))
    if d and d["status"] != "trusted":
        return jsonify({"ok": False, "message": "Confirma este equipo desde tu correo antes de gastar monedas."}), 403
    dlc = _sql("SELECT app_clave, autor FROM dlcs WHERE id = %s", (dlc_id,), leer=True)
    visible = dlc and any(_normalizar_nombre_app(a["nombre"]) == dlc[0]["app_clave"]
                          and normalizar_username(a["autor"]) == dlc[0]["autor"]
                          for a in _sql("SELECT nombre, autor FROM aplicaciones WHERE bloqueada IS NOT TRUE", leer=True))
    if not visible:
        return jsonify({"ok": False, "message": "Esa extensión no está disponible."}), 404
    return jsonify({"ok": True, "message": _comprar(u, dlc_id)}), 200


if DATABASE_URL:
    inicializar_base_datos()
    iniciar_bucle_promos_segundo_plano(intervalo_segundos=21600)
    iniciar_bucle_lanzamiento(intervalo_segundos=30)
    iniciar_bucle_mantenimiento(intervalo_segundos=1800)

if __name__ == '__main__':
    inicializar_base_datos()
    iniciar_bucle_promos_segundo_plano(intervalo_segundos=21600)
    iniciar_bucle_lanzamiento(intervalo_segundos=30)
    iniciar_bucle_mantenimiento(intervalo_segundos=1800)
    puerto = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=puerto)
