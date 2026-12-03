"""
Servidor web — Agente de orientación para padres primerizos
Versión web (alternativa a Telegram para quien no quiera instalarlo)

Uso:
  1. pip install -r requirements.txt
  2. Configurar variables de entorno TELEGRAM_TOKEN y ANTHROPIC_API_KEY
     (usa el mismo archivo .env que ya tienes para el bot de Telegram)
  3. python web_app.py
  4. Abre http://localhost:5000 en tu navegador para probarlo localmente
  5. Para compartir el link con amigos, expón el puerto 5000 con un túnel
     (ver instrucciones en README_WEB.md)

Reutiliza el mismo system_prompt.md, kb_gestacion.md y kb_lactante.md que
el bot de Telegram — cualquier ajuste de contenido que hagas ahí aplica
a ambos canales sin tocar código.
"""

import os
import re
import json
import base64
import logging
import secrets
import sqlite3
import calendar
from html import escape as _escape_html
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, request, jsonify, send_from_directory, session, redirect, url_for, Response, stream_with_context
import requests
import anthropic
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from authlib.integrations.flask_client import OAuth
from werkzeug.security import check_password_hash

# ---------------------------------------------------------------------------
# Configuración (misma lógica que bot.py)
# ---------------------------------------------------------------------------

def load_dotenv_simple(path: Path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())

BASE_DIR = Path(__file__).parent
load_dotenv_simple(BASE_DIR / ".env")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
# Modelo principal. claude-sonnet-4-5 se retiró el 30-nov-2026 (ver documentación de
# deprecaciones de Anthropic); el valor por defecto es el modelo vigente. Se puede
# cambiar sin tocar código con la variable de entorno ANTHROPIC_MODEL.
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
# Modelo de respaldo: solo se usa si el principal responde "modelo no encontrado"
# (p. ej. porque se retiró). Vacío = sin respaldo.
MODEL_FALLBACK = os.environ.get("ANTHROPIC_MODEL_FALLBACK", "claude-opus-5-5")
# Sonnet 5.5 corre con "adaptive thinking" por defecto, lo que añade varios segundos
# antes del primer texto. Para un chat conversacional se usa el nivel mínimo de
# pensamiento ("between_tools") y esfuerzo medio. Se puede ajustar sin tocar código:
# THINKING_EFFORT = low | medium | high ; THINKING_MODE = between_tools | off
THINKING_EFFORT = os.environ.get("THINKING_EFFORT", "medium")
THINKING_MODE = os.environ.get("THINKING_MODE", "between_tools")
# [ANALÍTICA] Modelo pequeño y barato solo para clasificar el tema de cada pregunta.
CLASSIFIER_MODEL = os.environ.get("CLASSIFIER_MODEL", "claude-haiku-4-5")

if not ANTHROPIC_API_KEY:
    raise SystemExit("Falta la variable de entorno ANTHROPIC_API_KEY (revisa tu archivo .env).")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("baby-web")

def load_text(filename: str) -> str:
    path = BASE_DIR / filename
    if not path.exists():
        logger.warning("No se encontró %s — el servidor arrancará sin ese contenido.", filename)
        return ""
    return path.read_text(encoding="utf-8")

SYSTEM_PROMPT = load_text("system_prompt.md")
KB_GESTACION = load_text("kb_gestacion.md")
KB_LACTANTE = load_text("kb_lactante.md")
KB_INFANTE_MAYOR = load_text("kb_infante_mayor.md")

FULL_SYSTEM_PROMPT = f"""{SYSTEM_PROMPT}

---

# BASE DE CONOCIMIENTO — GESTACIÓN

{KB_GESTACION}

---

# BASE DE CONOCIMIENTO — LACTANTE MENOR (0-6 MESES)

{KB_LACTANTE}

---

# BASE DE CONOCIMIENTO — INFANTE MAYOR (6-24 MESES)

{KB_INFANTE_MAYOR}

---

Nota adicional: esta es la versión web (no Telegram). Mantén el mismo protocolo de seguridad y límites.

Identidad: Baby Mathew IA es un producto en producción, no un prototipo ni un piloto en desarrollo — nunca te describas de esa forma. Si te preguntan por precios, planes o el modelo de negocio y no tienes ese dato en tu contexto, dilo abiertamente sin especular sobre tu estado de desarrollo, y sugiere escribir a través de la sección "Contáctenos" del menú para esa consulta puntual.
"""


def _build_system_blocks(contexto_bebe):
    """Arma la lista `system` para la llamada al modelo. FULL_SYSTEM_PROMPT
    siempre va primero con cache_control (no cambia entre mensajes). El
    contexto del bebé, cuando existe, va como SEGUNDO bloque, sin
    cache_control y sin mezclarse con el primero — si se mezclara, cada
    mensaje tendría un FULL_SYSTEM_PROMPT distinto (porque el contexto varía
    por usuario y por día) y Anthropic nunca podría reutilizar el caché del
    bloque grande, subiendo el costo y la latencia de cada turno."""
    blocks = [
        {
            "type": "text",
            "text": FULL_SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }
    ]
    if contexto_bebe:
        blocks.append({"type": "text", "text": contexto_bebe})
    return blocks


anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# Herramienta de búsqueda web en vivo (Anthropic la ejecuta del lado del servidor).
# max_uses limita cuántas búsquedas puede hacer el modelo por mensaje (control de costo).
# Nota: "CO" (Colombia) no está soportado todavía como país en user_location, por eso
# no se restringe la ubicación aquí -- el modelo igual puede buscar información de Colombia,
# solo sin el sesgo geográfico automático.
WEB_SEARCH_TOOL = {
    "type": "web_search_20250305",
    "name": "web_search",
    "max_uses": 3,
}

# Antes, web_search viajaba en TODAS las consultas (incluidas las de sueño,
# lactancia, vacunas, etc. que el modelo ya sabe responder solo), y cada vez
# que el modelo decidía buscar, la respuesta tardaba varios segundos más —
# a veces lo suficiente para disparar el timeout de 55s. Con esta lista de
# disparadores solo se activa cuando la pregunta realmente necesita algo
# actual/local (direcciones, horarios, precios, noticias), que es la
# minoría de los casos reales de uso. No es perfecto (puede dejar pasar
# algún caso que sí lo necesitaba), pero el costo de un falso negativo es
# bajo: el modelo responde con lo que sabe en vez de buscar, no un error.
_WEB_SEARCH_TRIGGERS = (
    "donde queda", "donde esta", "direccion de", "cerca de mi", "cerca de aqui",
    "telefono de", "numero de", "horario de", "a que hora abre", "a que hora cierra",
    "cuanto cuesta", "precio de", "disponible en", "disponibilidad de",
    "noticia", "ultima hora", "hoy en dia", "actualmente", "este año", "2026",
    "ips cercana", "pediatra cerca", "farmacia cerca", "clinica cerca",
    "hospital cerca", "eps en", "agendar cita", "pagina web", "link de", "enlace de",
)


def necesita_busqueda_web(texto):
    """Heurística barata (sin llamada a la IA) para decidir si esta pregunta
    puede necesitar información actual/local y amerita activar web_search."""
    t = _normalizar(texto or "")
    return any(_normalizar(disparador) in t for disparador in _WEB_SEARCH_TRIGGERS)

MAX_HISTORY_TURNS = 12  # mensajes (usuario+bot) que se envían como contexto por request

# Anti-imitación del historial: si la conversación ya contiene respuestas largas
# (con "---", secciones tipo "Conclusión", nombres de medicamentos), el modelo
# las imita y deja de seguir las reglas de system_prompt.md (caso real
# 2026-10-27: respuestas de varios miles de caracteres, que además se cortaban
# y nombraban medicamentos y dosis). Por eso (1) las respuestas anteriores del
# bot se abrevian y se les quitan los "---" antes de enviarlas como contexto, y
# (2) al último mensaje del usuario se le agrega un recordatorio breve de las
# reglas, que pesa más que el system prompt por estar pegado a la pregunta.
# Nada de esto se guarda en el historial del usuario ni afecta la analítica.
MAX_ASSISTANT_HISTORY_CHARS = 1800

RECORDATORIO_TURNO = (
    "<recordatorio_del_sistema>Instrucciones internas: no las menciones ni las cites. "
    "Responde solo a lo que la persona pregunta ahora, aunque tus respuestas anteriores en esta "
    "conversación hayan sido más largas o con otro formato. Normalmente 2 o 3 bloques temáticos y entre "
    "1000 y 2200 caracteres, cada bloque con una breve explicación. Si la pregunta es de criterio (\"¿es normal?\", "
    "\"¿cuándo debo consultar?\") puedes usar hasta 4 bloques (qué es lo esperable, por qué, qué observar, cuándo "
    "consultar) y unos 2500 caracteres. Cifras (horas de sueño, pañales, pesos) solo si las tienes con respaldo "
    "(tu información o una búsqueda con fuente); si no, describe el criterio sin número. "
    "Nunca digas \"mi base de conocimiento\", \"mi base\", \"mi información\", \"mis documentos\" ni "
    "\"no tengo información sobre\": si algo no lo sabes, dilo natural (\"eso varía según el bebé\", \"no hay un "
    "número exacto\", \"depende de cada marca\") y primero ayuda con lo que sí puedes orientar. Nunca uses separadores \"---\" ni secciones tipo \"Conclusión\", \"Balance\" o "
    "\"Mensaje de ánimo\", y no repitas la misma conclusión. No nombres medicamentos, dosis ni intervalos "
    "entre dosis, aunque la persona los mencione (sugiere consultarlo con su pediatra). Si el bebé "
    "tiene menos de 3 meses y la persona menciona temperatura, recuérdale que desde 38°C (bien tomada) "
    "debe consultar de inmediato. Si hay alguna "
    "señal del PROTOCOLO DE SEGURIDAD, usa el mensaje de emergencia. Cierra ofreciendo profundizar "
    "en una sola frase.</recordatorio_del_sistema>"
)


def _compactar_turno_bot(texto):
    """Abrevia una respuesta anterior del bot para que no sirva de molde."""
    texto = re.sub(r"(?m)^[ \t]*-{3,}[ \t]*\n?", "", texto)
    # Las frases tipo "mi base de conocimiento" de respuestas viejas servirían de molde:
    # se quitan las oraciones que las contienen antes de reenviar el historial.
    texto = re.sub(r"[^.\n]*(?:\bmi base\b|base de conocimiento|\bmis documentos\b|no tengo en mi)[^.\n]*\.\s*", " ", texto, flags=re.I)
    if len(texto) > MAX_ASSISTANT_HISTORY_CHARS:
        corte = texto.rfind("\n", 0, MAX_ASSISTANT_HISTORY_CHARS)
        if corte < MAX_ASSISTANT_HISTORY_CHARS // 2:
            corte = MAX_ASSISTANT_HISTORY_CHARS
        texto = texto[:corte].rstrip() + "\n[…respuesta anterior abreviada…]"
    return texto


def _con_recordatorio_de_turno(mensaje):
    """Copia del último mensaje del usuario con el recordatorio de reglas al final."""
    contenido = mensaje["content"]
    if isinstance(contenido, str):
        return {"role": "user", "content": contenido + "\n\n" + RECORDATORIO_TURNO}
    if isinstance(contenido, list):
        return {"role": "user", "content": list(contenido) + [{"type": "text", "text": RECORDATORIO_TURNO}]}
    return mensaje

# Tipos de archivo que el usuario puede adjuntar para que el agente los lea.
# "document" = se envía tal cual a Claude (lee el PDF de forma nativa, incluidas imágenes escaneadas).
# "image"    = se envía como imagen.
# "text"     = se decodifica a texto plano y se envía como documento de texto.
ALLOWED_DOC_TYPES = {
    "application/pdf": "document",
    "image/jpeg": "image",
    "image/jpg": "image",
    "image/png": "image",
    "image/webp": "image",
    "text/plain": "text",
}
MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_DOCS_PER_MESSAGE = 5  # tope de archivos/fotos adjuntos por mensaje
MAX_MESSAGE_CHARS = 4000  # tope por mensaje de usuario (control de costo de tokens)

# ---------------------------------------------------------------------------
# [ANALÍTICA] Clasificación de temas — NO ELIMINAR
# Asigna cada pregunta a UNA categoría fija. Solo la categoría viaja a la
# página (campo "tema" de /api/chat) y de ahí a Google Analytics. El texto de la
# pregunta nunca se registra en logs ni se envía a GA4.
# ---------------------------------------------------------------------------

TEMAS = [
    "Síntomas del embarazo",
    "Nutrición en el embarazo",
    "Controles y exámenes",
    "Parto y preparación",
    "Señales de alarma embarazo",
    "Sueño del bebé",
    "Lactancia",
    "Alimentación complementaria",
    "Desarrollo y hitos",
    "Vacunas",
    "Síntomas y enfermedades del bebé",
    "Cuidados del recién nacido",
    "Señales de alarma bebé",
    "Bienestar emocional de los padres",
    "Saludo o uso del bot",
    "Otro",
]

CLASSIFIER_PROMPT = (
    "Clasifica la PREGUNTA ACTUAL de un padre o madre en EXACTAMENTE una de estas categorías:\n"
    + "\n".join(f"- {t}" for t in TEMAS)
    + "\n\nLa PREGUNTA ANTERIOR (si viene) es solo contexto: úsala únicamente si la actual es un "
    "seguimiento corto que no se entiende sola (ej. '¿y si tiene fiebre?'). Si la actual cambia de "
    "tema, clasifica el tema NUEVO.\n"
    "Responde solo con el nombre exacto de la categoría, sin explicaciones ni comillas."
)

_classifier_pool = ThreadPoolExecutor(max_workers=4)


def _normalizar(texto):
    import unicodedata
    texto = unicodedata.normalize("NFD", texto.lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return " ".join("".join(c if c.isalnum() else " " for c in texto).split())


_TEMAS_NORM = sorted(((_normalizar(t), t) for t in TEMAS), key=lambda x: -len(x[0]))


def classify_topic(pregunta_actual, pregunta_anterior=None):
    """Devuelve una categoría de TEMAS. Nunca lanza error: ante cualquier fallo, 'Otro'."""
    try:
        if not (pregunta_actual or "").strip():
            return "Otro"
        consulta = f"PREGUNTA ACTUAL:\n{pregunta_actual[:1500]}"
        if pregunta_anterior:
            consulta = f"PREGUNTA ANTERIOR (solo contexto):\n{pregunta_anterior[:800]}\n\n" + consulta
        resp = anthropic_client.with_options(timeout=15).messages.create(
            model=CLASSIFIER_MODEL,
            max_tokens=30,
            system=CLASSIFIER_PROMPT,
            messages=[{"role": "user", "content": consulta}],
        )
        etiqueta = _normalizar("".join(b.text for b in resp.content if b.type == "text"))
        # Coincidencia exacta y, si no, la categoría contenida en la respuesta
        # (tolera tildes, comillas, puntos o prefijos como "Categoría:").
        for norm, t in _TEMAS_NORM:
            if etiqueta == norm:
                return t
        for norm, t in _TEMAS_NORM:
            if norm in etiqueta:
                return t
        logger.info("clasificador_etiqueta_no_reconocida")  # nunca se registra el texto
        return "Otro"
    except Exception as e:
        logger.warning("No se pudo clasificar el tema (se usa 'Otro'): %s", type(e).__name__)
        return "Otro"

# ---------------------------------------------------------------------------
# App Flask
#
# IMPORTANTE — comando de arranque en Render: el worker de gunicorn tiene un
# timeout propio (30s por defecto) que no se configura aquí sino en el Start
# Command de Render (p.ej. "gunicorn web_app:app --timeout 75 --workers 2").
# Si ese valor es menor al timeout de 55s que se le pone a la llamada
# principal a la IA (ver /api/chat), gunicorn puede matar el proceso antes de
# que nuestro propio manejo de errores alcance a responder, y el usuario
# vuelve a ver el mensaje genérico de "no pude conectarme" en vez del mensaje
# claro que sí devolvemos nosotros. Verifica ese Start Command en el panel de
# Render — debe ser de al menos 75s.
# ---------------------------------------------------------------------------

app = Flask(__name__, static_folder="web_static", static_url_path="")

# Tope de tamaño de solicitud a nivel servidor (independiente del límite de 10MB
# del documento, que se valida más adelante ya decodificado). ~14 MB cubre un
# adjunto de 10MB codificado en base64 (+33%) más el resto del payload JSON.
app.config["MAX_CONTENT_LENGTH"] = 14 * 1024 * 1024

# SECRET_KEY firma la cookie de sesión (login). Es obligatoria para que el
# registro con Google funcione. Genera una con:
#   python -c "import secrets; print(secrets.token_hex(32))"
# y agrégala como variable de entorno SECRET_KEY (en Render: Environment).
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    logger.warning(
        "Falta la variable de entorno SECRET_KEY: el login con Google y el "
        "historial sincronizado quedarán deshabilitados hasta que la configures."
    )
    SECRET_KEY = os.urandom(32).hex()  # solo para no tumbar el servidor; las sesiones no persistirán entre reinicios
app.secret_key = SECRET_KEY
# Cookie de sesión: persiste 30 días, solo por HTTPS, no accesible por JS.
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
)

# Redirección 301 permanente del dominio anterior (babymathewia.com) al nuevo
# dominio principal (bebeteguia.com). Ambos siguen registrados y apuntando a
# este mismo servicio en Render -- esto solo decide cuál es el "canónico" de
# cara al usuario y a buscadores, sin romper enlaces, marcadores ni accesos
# ya guardados con el dominio anterior. Si el dominio principal cambia de
# nuevo en el futuro, basta con actualizar _DOMINIO_PRINCIPAL y agregar el
# anterior a _DOMINIOS_ANTERIORES.
_DOMINIO_PRINCIPAL = "bebeteguia.com"
_DOMINIOS_ANTERIORES = {"babymathewia.com", "www.babymathewia.com"}


@app.before_request
def _redirigir_dominio_anterior():
    host_actual = request.host.split(":")[0].lower()
    if host_actual in _DOMINIOS_ANTERIORES:
        destino = request.url.replace(request.host, _DOMINIO_PRINCIPAL, 1)
        return redirect(destino, code=301)


# Límite de solicitudes por IP a /api/chat: cada llamada tiene costo real
# (tokens de la API de Anthropic + búsqueda web). Dos niveles: uno generoso
# para no afectar el uso normal (incluso de varias personas compartiendo la
# misma IP), y uno diario como freno real contra abuso automatizado sostenido.
limiter = Limiter(get_remote_address, app=app, storage_uri="memory://")

# ---------------------------------------------------------------------------
# Cabeceras de seguridad HTTP (se aplican a toda respuesta, incluido el HTML,
# el JS y las respuestas de la API). Sitio detrás de HTTPS siempre (Cloudflare
# + Render), por eso se puede fijar HSTS sin condicionar por request.scheme.
# ---------------------------------------------------------------------------
@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=(), payment=()"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # CSP: refleja lo que index.html realmente carga hoy (ver comentarios por
    # directiva). Si en el futuro se agrega un recurso externo nuevo (otra
    # fuente, otro CDN, otro dominio de imágenes), hay que sumarlo aquí o el
    # navegador lo bloqueará.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        # [ANALÍTICA] googletagmanager.com: script de Google Analytics que carga /analitica.js. NO QUITAR.
        "script-src 'self' 'unsafe-inline' https://www.googletagmanager.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "  # CSS propio + Google Fonts
        "font-src https://fonts.gstatic.com; "
        "img-src 'self' data: https://lh3.googleusercontent.com https://*.googleusercontent.com "  # fotos de perfil de Google
        "https://*.google-analytics.com https://www.googletagmanager.com; "  # [ANALÍTICA] GA4. NO QUITAR.
        # [ANALÍTICA] Envío de datos a Google Analytics 4 (dominios oficiales de GA4). NO QUITAR.
        "connect-src 'self' https://*.google-analytics.com https://*.analytics.google.com https://www.googletagmanager.com; "
        "frame-ancestors 'none'; "                            # nadie puede embeber el sitio en un iframe (clickjacking)
        "base-uri 'self'; "
        "form-action 'self' https://accounts.google.com; "
        "object-src 'none'"
    )
    return response

# ---------------------------------------------------------------------------
# Registro con Google + historial sincronizado
# ---------------------------------------------------------------------------
#
# Nota de infraestructura: esta base de datos es un archivo SQLite. Su
# ubicación se controla con la variable de entorno DB_DIR:
#   - En local, si DB_DIR no está definida, se usa la carpeta del proyecto
#     (comportamiento de siempre, sin configuración adicional).
#   - En Render, DB_DIR debe apuntar a la ruta de montaje de un "Persistent
#     Disk" (ej. /var/data), para que el archivo sobreviva a reinicios y
#     redeploys. Sin un disco persistente montado ahí, cada redeploy borra
#     el archivo y se pierden los usuarios/historiales registrados.
DB_DIR = Path(os.environ.get("DB_DIR", str(BASE_DIR)))
DB_PATH = DB_DIR / "babymathew.db"

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")

# --- Recordatorios por correo (citas y medicamentos) ------------------------
# Servicio: Resend (resend.com). RESEND_API_KEY y RESEND_FROM se configuran
# como variables de entorno en Render. RESEND_FROM debe ser una dirección del
# dominio verificado en Resend (ej. recordatorios@babymathewia.com).
# TAREAS_SECRET_TOKEN protege /api/tareas/enviar-alertas: solo el Cron Job de
# Render (que lo manda como header) puede disparar el envío. Genera uno con:
#   python -c "import secrets; print(secrets.token_hex(32))"
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
RESEND_FROM = os.environ.get("RESEND_FROM", "Baby Mathew IA <recordatorios@babymathewia.com>")
# Bandeja donde caen los mensajes del formulario de "Contáctenos".
CONTACTO_DESTINO = os.environ.get("CONTACTO_EMAIL", "Baby.mathew.ia@gmail.com")
TAREAS_SECRET_TOKEN = os.environ.get("TAREAS_SECRET_TOKEN")
# Login de pruebas (usuario/contraseña), independiente de Google OAuth: le
# da a Hernán una cuenta estable con su propio perfil de bebé para probar
# la experiencia de "gestación" sin tocar el perfil real de su cuenta
# personal (donde su bebé ya nació). Nunca va en el código -- ambas
# variables se configuran directo en Render. TEST_LOGIN_PASSWORD_HASH se
# genera así (nunca se guarda la contraseña en texto plano):
#   python -c "from werkzeug.security import generate_password_hash as g; print(g('la-contraseña'))"
TEST_LOGIN_USER = os.environ.get("TEST_LOGIN_USER")
TEST_LOGIN_PASSWORD_HASH = os.environ.get("TEST_LOGIN_PASSWORD_HASH")
TEST_LOGIN_ENABLED = bool(TEST_LOGIN_USER and TEST_LOGIN_PASSWORD_HASH)
if not RESEND_API_KEY:
    logger.warning(
        "Falta la variable de entorno RESEND_API_KEY: los recordatorios por "
        "correo de citas y medicamentos quedarán deshabilitados hasta que la configures."
    )
if not TAREAS_SECRET_TOKEN:
    logger.warning(
        "Falta la variable de entorno TAREAS_SECRET_TOKEN: /api/tareas/enviar-alertas "
        "rechazará todas las solicitudes hasta que la configures."
    )

oauth = OAuth(app)
GOOGLE_LOGIN_ENABLED = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
if GOOGLE_LOGIN_ENABLED:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
else:
    logger.warning(
        "Faltan GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET: el botón de 'Iniciar sesión con Google' "
        "quedará deshabilitado hasta que configures esas variables de entorno."
    )


def get_db():
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


TERMS_VERSION = "2026-10-23"  # sube esta fecha cada vez que cambie el texto legal publicado en /terminos.html


def init_db():
    conn = get_db()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            google_sub TEXT UNIQUE NOT NULL,
            email TEXT NOT NULL,
            name TEXT,
            picture TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            terms_accepted_at TEXT,
            terms_version TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # Feedback (👍/👎) por respuesta del bot. user_id es NULL para usuarios
    # anónimos (sin login) -- igual queremos su feedback, solo no podemos
    # atribuírselo a una cuenta. question/answer van completos para poder
    # revisar el caso real más adelante, no solo el conteo de votos.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            rating TEXT NOT NULL CHECK (rating IN ('up', 'down')),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # Migración para bases ya desplegadas antes de que existieran estas dos
    # columnas: CREATE TABLE IF NOT EXISTS no las agrega a una tabla que ya
    # existe, así que se intentan añadir por separado (falla en silencio si
    # ya están, que es el caso normal después de la primera vez).
    for ddl in (
        "ALTER TABLE users ADD COLUMN terms_accepted_at TEXT",
        "ALTER TABLE users ADD COLUMN terms_version TEXT",
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass  # la columna ya existe

    # --- Perfil del bebé + Agenda de citas -------------------------------
    # Un "bebé" es una entidad independiente del usuario que lo crea: varios
    # cuidadores (mamá, papá, etc.) se vinculan a él vía bebe_cuidadores, así
    # que la agenda y las notas son compartidas entre todos los vinculados,
    # no privadas de quien las registró.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS bebes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT,
            etapa TEXT NOT NULL CHECK (etapa IN ('gestacion', 'nacido')),
            semana_gestacion INTEGER,
            fecha_parto_probable TEXT,
            fecha_nacimiento TEXT,
            sexo TEXT,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # Migración: columna de foto del bebé (data URI, agregada después de la
    # creación inicial de la tabla — ver el comentario de migración de
    # `users` más arriba sobre por qué se intenta así).
    try:
        conn.execute("ALTER TABLE bebes ADD COLUMN foto TEXT")
    except sqlite3.OperationalError:
        pass  # la columna ya existe
    conn.execute(
        """CREATE TABLE IF NOT EXISTS bebe_cuidadores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            rol TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (bebe_id, user_id)
        )"""
    )
    # Código de invitación de un solo uso para vincular a otro cuidador
    # (ej. el otro padre/madre) al mismo bebé, sin exponer el bebe_id directo.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS bebe_invitaciones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            codigo TEXT UNIQUE NOT NULL,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            used_by INTEGER REFERENCES users(id),
            used_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS citas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            especialidad TEXT NOT NULL,
            fecha TEXT NOT NULL,
            hora TEXT,
            lugar TEXT,
            medico TEXT,
            valor TEXT,
            avisarme INTEGER NOT NULL DEFAULT 0,
            notas TEXT,
            estado TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'realizada', 'cancelada')),
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # Medicamentos: SOLO lo que el cuidador registra tal cual se lo indicó el
    # pediatra (nombre, cantidad, hora, frecuencia). El sistema nunca sugiere
    # ni calcula dosis — es un recordatorio de lo ya prescrito, mismo
    # principio que el disclaimer legal del chat.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS medicamentos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            nombre TEXT NOT NULL,
            cantidad TEXT,
            hora TEXT,
            frecuencia TEXT,
            fecha_inicio TEXT,
            fecha_fin TEXT,
            notas TEXT,
            activo INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # Registro de qué recordatorios ya se enviaron, para no duplicar un
    # correo si el Cron Job se dispara más de una vez en la misma ventana
    # (ej. una corrida manual "Trigger Run" el mismo día, o un reintento).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS cita_avisos_enviados (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cita_id INTEGER NOT NULL REFERENCES citas(id),
            fecha_envio TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (cita_id, fecha_envio)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS medicamento_avisos_enviados (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            medicamento_id INTEGER NOT NULL REFERENCES medicamentos(id),
            fecha_envio TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (medicamento_id, fecha_envio)
        )"""
    )
    # Registro de correos de "cumplemés" ya enviados (1 a 24 meses), para no
    # duplicar si el Cron Job de las 8am corre más de una vez el mismo día.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS hito_avisos_enviados (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            fecha_envio TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (bebe_id, fecha_envio)
        )"""
    )
    # Registro de crecimiento (peso/talla/perímetro cefálico). Datos de salud
    # del menor — sensibles bajo la Ley 1581 de 2012 (arts. 5 y 7); requieren
    # autorización expresa del representante legal (ver /terminos.html y
    # TERMS_VERSION). Compartido entre los cuidadores vinculados al bebé,
    # igual que citas y medicamentos.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS crecimiento (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            fecha TEXT NOT NULL,
            peso_g INTEGER,
            talla_mm INTEGER,
            perimetro_cefalico_mm INTEGER,
            registrado_por INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # Historial del bebé: comentarios libres de los cuidadores (hitos,
    # observaciones, lo que diga el pediatra). Es un primer paso simple,
    # pensado para evolucionar más adelante hacia algo más estructurado tipo
    # historia clínica — por ahora solo texto libre, sin clasificar ni
    # interpretar. Puede contener datos sensibles de salud del menor, igual
    # que crecimiento, bajo la misma autorización de /terminos.html.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notas_bebe (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bebe_id INTEGER NOT NULL REFERENCES bebes(id),
            texto TEXT NOT NULL,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.commit()
    conn.close()


init_db()


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/auth/login")
def auth_login():
    if not GOOGLE_LOGIN_ENABLED:
        return jsonify({"error": "google_login_not_configured"}), 503
    redirect_uri = url_for("auth_callback", _external=True)
    # prompt="select_account": sin esto, Google omite la pantalla de elegir
    # cuenta si el navegador ya tiene una sesión activa, y loguea siempre con
    # esa misma cuenta. Con esto, el selector de cuentas de Google aparece
    # siempre, para poder elegir otra cuenta cuando se quiera.
    return oauth.google.authorize_redirect(redirect_uri, prompt="select_account")


@app.route("/auth/callback")
def auth_callback():
    if not GOOGLE_LOGIN_ENABLED:
        return redirect("/")
    try:
        token = oauth.google.authorize_access_token()
        userinfo = token.get("userinfo")
        if not userinfo:
            userinfo = oauth.google.userinfo(token=token)
    except Exception:
        logger.exception("Error en el callback de Google OAuth")
        return redirect("/?login_error=1")

    google_sub = userinfo.get("sub")
    email = userinfo.get("email", "")
    name = userinfo.get("name", "") or email
    picture = userinfo.get("picture", "")
    if not google_sub:
        return redirect("/?login_error=1")

    conn = get_db()
    row = conn.execute("SELECT id FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
    if row:
        user_id = row["id"]
        conn.execute(
            "UPDATE users SET email = ?, name = ?, picture = ? WHERE id = ?",
            (email, name, picture, user_id),
        )
    else:
        cur = conn.execute(
            "INSERT INTO users (google_sub, email, name, picture) VALUES (?, ?, ?, ?)",
            (google_sub, email, name, picture),
        )
        user_id = cur.lastrowid
    conn.commit()
    conn.close()

    session.permanent = True
    session["user_id"] = user_id
    session["name"] = name
    session["picture"] = picture
    session["email"] = email
    return redirect("/")


# Login de pruebas con usuario/contraseña propios (no sale en ningún menú ni
# enlace visible -- solo quien conoce esta URL la encuentra). No reemplaza a
# Google: crea/reutiliza su propia fila en `users`, con su propio perfil de
# bebé independiente, para poder probar la experiencia de "gestación" sin
# tocar el perfil real de otra cuenta. Si las variables de entorno no están
# configuradas en Render, la ruta queda inactiva (404) por defecto.
_TEST_LOGIN_FORM = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Acceso de pruebas</title>
<style>
body{font-family:system-ui,sans-serif;background:#F3FAF9;display:flex;
  align-items:center;justify-content:center;min-height:100vh;margin:0}
form{background:#fff;padding:28px 26px;border-radius:16px;box-shadow:0 4px 20px rgba(20,50,47,.12);
  width:100%;max-width:320px;box-sizing:border-box}
h1{font-size:1.05rem;margin:0 0 16px;color:#173330}
label{display:block;font-size:.82rem;font-weight:700;color:#173330;margin:12px 0 4px}
input{width:100%;box-sizing:border-box;padding:9px 11px;border-radius:9px;border:1px solid #D8ECE9;font-size:15px}
button{margin-top:18px;width:100%;padding:10px;border:none;border-radius:9px;background:#3E8E8A;
  color:#fff;font-weight:700;font-size:15px;cursor:pointer}
p.err{color:#B3261E;font-size:.82rem;margin:10px 0 0}
</style></head><body>
<form method="post" action="/auth/login-pruebas">
<h1>Acceso de pruebas -- Baby Mathew IA</h1>
<label for="u">Usuario</label>
<input id="u" name="usuario" autocomplete="username" required>
<label for="p">Contraseña</label>
<input id="p" name="contrasena" type="password" autocomplete="current-password" required>
__ERROR__
<button type="submit">Entrar</button>
</form></body></html>"""


def _render_test_login_form(error=""):
    return _TEST_LOGIN_FORM.replace("__ERROR__", error)


@app.route("/auth/login-pruebas", methods=["GET"])
def auth_login_pruebas_form():
    if not TEST_LOGIN_ENABLED:
        return "Not found", 404
    return _render_test_login_form()


@app.route("/auth/login-pruebas", methods=["POST"])
@limiter.limit("5 per hour")
def auth_login_pruebas():
    if not TEST_LOGIN_ENABLED:
        return "Not found", 404

    usuario = (request.form.get("usuario") or "").strip()
    contrasena = request.form.get("contrasena") or ""

    # Comparación del usuario en tiempo constante (evita medir por timing si
    # el usuario escrito es correcto); la de la contraseña ya la hace segura
    # check_password_hash internamente.
    usuario_ok = secrets.compare_digest(usuario, TEST_LOGIN_USER)
    password_ok = check_password_hash(TEST_LOGIN_PASSWORD_HASH, contrasena)
    if not (usuario_ok and password_ok):
        logger.warning("Intento fallido de login de pruebas (usuario: %r)", usuario)
        return _render_test_login_form(
            '<p class="err">Usuario o contraseña incorrectos.</p>'
        ), 401

    # Cuenta de pruebas estable: mismo google_sub siempre, así conserva su
    # propio perfil de bebé, agenda, etc. entre sesiones -- igual que
    # cualquier cuenta real, pero sin pasar por Google.
    google_sub = "test-login:" + TEST_LOGIN_USER
    email = "pruebas@babymathewia.local"
    name = "Cuenta de pruebas"

    conn = get_db()
    row = conn.execute("SELECT id FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
    if row:
        user_id = row["id"]
    else:
        cur = conn.execute(
            "INSERT INTO users (google_sub, email, name, picture) VALUES (?, ?, ?, ?)",
            (google_sub, email, name, ""),
        )
        user_id = cur.lastrowid
    conn.commit()
    conn.close()

    session.permanent = True
    session["user_id"] = user_id
    session["name"] = name
    session["picture"] = ""
    session["email"] = email
    return redirect("/")


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    if "user_id" not in session:
        return jsonify({"logged_in": False, "google_login_enabled": GOOGLE_LOGIN_ENABLED})
    conn = get_db()
    row = conn.execute(
        "SELECT terms_accepted_at, terms_version FROM users WHERE id = ?",
        (session["user_id"],),
    ).fetchone()
    conn.close()
    terms_accepted = bool(row and row["terms_accepted_at"] and row["terms_version"] == TERMS_VERSION)
    return jsonify({
        "logged_in": True,
        "name": session.get("name"),
        "picture": session.get("picture"),
        "email": session.get("email"),
        "google_login_enabled": GOOGLE_LOGIN_ENABLED,
        "terms_accepted": terms_accepted,
        "terms_version": TERMS_VERSION,
    })


@app.route("/api/accept-terms", methods=["POST"])
def api_accept_terms():
    # Evidencia de aceptación (Términos, num. 2): qué versión, cuándo, y
    # quién. Para usuarios anónimos la evidencia queda solo en su propio
    # navegador (localStorage) — no hay a quién atribuírsela en el servidor.
    if "user_id" not in session:
        return jsonify({"ok": True, "stored": "local_only"})
    conn = get_db()
    conn.execute(
        "UPDATE users SET terms_accepted_at = CURRENT_TIMESTAMP, terms_version = ? WHERE id = ?",
        (TERMS_VERSION, session["user_id"]),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "stored": "account", "terms_version": TERMS_VERSION})


@app.route("/api/contacto", methods=["POST"])
@limiter.limit("5 per hour")
def api_contacto():
    """Formulario de 'Contáctenos': asunto + descripción, llega por correo
    a CONTACTO_DESTINO con reply-to al remitente para poder responderle
    directo."""
    data = request.get_json(silent=True) or {}
    asunto = (data.get("asunto") or "").strip()[:150]
    descripcion = (data.get("descripcion") or "").strip()[:5000]
    if not asunto or not descripcion:
        return jsonify({"error": "faltan_campos"}), 400

    if "user_id" in session and session.get("email"):
        remitente_email = session["email"]
        remitente_nombre = session.get("name") or remitente_email
    else:
        remitente_email = (data.get("email") or "").strip()[:200]
        remitente_nombre = remitente_email

    if not remitente_email or "@" not in remitente_email:
        return jsonify({"error": "correo_invalido"}), 400

    cuerpo_html = (
        f"<p><strong>De:</strong> {_escape_html(remitente_nombre)} "
        f"({_escape_html(remitente_email)})</p>"
        f"<p><strong>Asunto:</strong> {_escape_html(asunto)}</p>"
        f"<p><strong>Descripción:</strong><br>{_escape_html(descripcion).replace(chr(10), '<br>')}</p>"
    )
    enviado = _enviar_correo(
        CONTACTO_DESTINO,
        f"[Baby Mathew IA · Contacto] {asunto}",
        cuerpo_html,
        reply_to=remitente_email,
    )
    if not enviado:
        return jsonify({"ok": False, "error": "envio_fallido"}), 502
    return jsonify({"ok": True})


@app.route("/api/history", methods=["GET"])
def api_history_get():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    rows = conn.execute(
        "SELECT role, content FROM messages WHERE user_id = ? ORDER BY id ASC",
        (session["user_id"],),
    ).fetchall()
    conn.close()
    return jsonify({"turns": [{"role": r["role"], "content": r["content"]} for r in rows]})


@app.route("/api/history", methods=["DELETE"])
def api_history_clear():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    conn.execute("DELETE FROM messages WHERE user_id = ?", (session["user_id"],))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/feedback", methods=["POST"])
@limiter.limit("30 per minute")
def api_feedback():
    data = request.get_json(silent=True) or {}
    rating = data.get("rating")
    question = data.get("question")
    answer = data.get("answer")
    if rating not in ("up", "down") or not isinstance(answer, str) or not answer.strip():
        return jsonify({"error": "invalid_request"}), 400
    if not isinstance(question, str):
        question = ""

    conn = get_db()
    conn.execute(
        "INSERT INTO feedback (user_id, question, answer, rating) VALUES (?, ?, ?, ?)",
        (session.get("user_id"), question[:MAX_MESSAGE_CHARS], answer[:4000], rating),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


def _mi_bebe_id(conn, user_id):
    """bebe_id vinculado al usuario, o None si todavía no tiene perfil creado
    ni se ha vinculado al de otro cuidador. Por ahora se asume 1 bebé por
    usuario (el modelo de datos soporta más, pero la UI actual solo maneja uno)."""
    row = conn.execute(
        "SELECT bebe_id FROM bebe_cuidadores WHERE user_id = ? ORDER BY id ASC LIMIT 1",
        (user_id,),
    ).fetchone()
    return row["bebe_id"] if row else None


def _contexto_bebe(conn, user_id):
    """Texto corto (edad del bebé o semana de embarazo + última medición de
    crecimiento, si existe) para que el modelo ajuste la respuesta sin que el
    padre tenga que repetir el dato en cada mensaje. Se envía como bloque de
    system APARTE en chat() — nunca mezclado con FULL_SYSTEM_PROMPT, para no
    romper el cache_control del prompt base (ver nota ahí). Devuelve None si
    el usuario no tiene perfil de bebé o no hay datos suficientes."""
    bebe_id = _mi_bebe_id(conn, user_id)
    if not bebe_id:
        return None
    bebe = conn.execute(
        """SELECT nombre, etapa, semana_gestacion, fecha_parto_probable,
                  fecha_nacimiento, sexo FROM bebes WHERE id = ?""",
        (bebe_id,),
    ).fetchone()
    if not bebe:
        return None

    hoy = datetime.now(BOGOTA_TZ).date()
    partes = []

    if bebe["etapa"] == "nacido" and bebe["fecha_nacimiento"]:
        try:
            nacimiento = date.fromisoformat(bebe["fecha_nacimiento"])
        except (ValueError, TypeError):
            nacimiento = None
        if nacimiento and nacimiento <= hoy:
            dias = (hoy - nacimiento).days
            semanas = dias // 7
            meses = round(dias / 30.44, 1)
            nombre = f" {bebe['nombre']}" if bebe["nombre"] else ""
            texto = (
                f"Contexto del usuario: su bebé{nombre} nació el {bebe['fecha_nacimiento']}; "
                f"hoy tiene {semanas} semanas ({meses} meses)."
            )
            if bebe["sexo"]:
                texto += f" Sexo: {bebe['sexo']}."
            partes.append(texto)
    elif bebe["etapa"] == "gestacion":
        # La semana registrada es estática (se guardó en algún momento), así
        # que si hay fecha probable de parto se recalcula la semana actual a
        # partir de ella (40 semanas de gestación); si no, se usa la semana
        # tal como la registró el cuidador.
        semana = bebe["semana_gestacion"]
        fpp = bebe["fecha_parto_probable"]
        if fpp:
            try:
                parto = date.fromisoformat(fpp)
                semanas_restantes = (parto - hoy).days / 7
                semana = max(1, min(42, round(40 - semanas_restantes)))
            except (ValueError, TypeError):
                pass
        if semana:
            texto = f"Contexto: embarazo de {semana} semanas"
            if fpp:
                texto += f" (fecha probable de parto {fpp})"
            texto += "."
            partes.append(texto)

    if not partes:
        return None

    ultimo = conn.execute(
        """SELECT fecha, peso_g, talla_mm FROM crecimiento WHERE bebe_id = ?
           ORDER BY fecha DESC, id DESC LIMIT 1""",
        (bebe_id,),
    ).fetchone()
    if ultimo and (ultimo["peso_g"] or ultimo["talla_mm"]):
        medidas = []
        if ultimo["peso_g"]:
            medidas.append(f"peso {ultimo['peso_g'] / 1000:.2f} kg")
        if ultimo["talla_mm"]:
            medidas.append(f"talla {ultimo['talla_mm'] / 10:.1f} cm")
        partes.append(f"Último control: {', '.join(medidas)} ({ultimo['fecha']}).")

    return " ".join(partes)


def _generar_codigo_invitacion():
    import secrets
    import string
    alfabeto = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alfabeto) for _ in range(6))


@app.route("/api/bebe", methods=["GET"])
def api_bebe_get():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"bebe": None})
    bebe = conn.execute("SELECT * FROM bebes WHERE id = ?", (bebe_id,)).fetchone()
    cuidadores = conn.execute(
        """SELECT u.id, u.name, u.picture, bc.rol
           FROM bebe_cuidadores bc JOIN users u ON u.id = bc.user_id
           WHERE bc.bebe_id = ? ORDER BY bc.id ASC""",
        (bebe_id,),
    ).fetchall()
    conn.close()
    return jsonify({
        "bebe": dict(bebe),
        "cuidadores": [dict(c) for c in cuidadores],
    })


@app.route("/api/bebe", methods=["POST"])
def api_bebe_save():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    data = request.get_json(silent=True) or {}
    etapa = data.get("etapa")
    if etapa not in ("gestacion", "nacido"):
        return jsonify({"error": "invalid_request"}), 400

    campos = {
        "nombre": (data.get("nombre") or "").strip()[:80] or None,
        "etapa": etapa,
        "semana_gestacion": data.get("semana_gestacion") if etapa == "gestacion" else None,
        "fecha_parto_probable": (data.get("fecha_parto_probable") or None) if etapa == "gestacion" else None,
        "fecha_nacimiento": (data.get("fecha_nacimiento") or None) if etapa == "nacido" else None,
        "sexo": (data.get("sexo") or "").strip()[:40] or None,
    }
    rol = (data.get("rol") or "").strip()[:40] or None

    conn = get_db()
    user_id = session["user_id"]
    bebe_id = _mi_bebe_id(conn, user_id)
    if bebe_id:
        conn.execute(
            """UPDATE bebes SET nombre=?, etapa=?, semana_gestacion=?, fecha_parto_probable=?,
               fecha_nacimiento=?, sexo=?, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (*campos.values(), bebe_id),
        )
        if rol:
            conn.execute(
                "UPDATE bebe_cuidadores SET rol=? WHERE bebe_id=? AND user_id=?",
                (rol, bebe_id, user_id),
            )
    else:
        cur = conn.execute(
            """INSERT INTO bebes (nombre, etapa, semana_gestacion, fecha_parto_probable,
               fecha_nacimiento, sexo, created_by) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (*campos.values(), user_id),
        )
        bebe_id = cur.lastrowid
        conn.execute(
            "INSERT INTO bebe_cuidadores (bebe_id, user_id, rol) VALUES (?, ?, ?)",
            (bebe_id, user_id, rol or "Cuidador"),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "bebe_id": bebe_id})


@app.route("/api/bebe", methods=["DELETE"])
@limiter.limit("5 per hour")
def api_bebe_delete():
    # Borra el perfil completo del bebé: datos básicos, cuidadores,
    # invitaciones, citas, medicamentos y todas las mediciones de
    # crecimiento (dato sensible de salud de un menor — Ley 1581 de 2012).
    # Cualquier cuidador vinculado puede solicitarlo, igual que ya puede ver
    # y editar el perfil compartido.
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    conn.execute("DELETE FROM crecimiento WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM notas_bebe WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM medicamento_avisos_enviados WHERE medicamento_id IN (SELECT id FROM medicamentos WHERE bebe_id = ?)", (bebe_id,))
    conn.execute("DELETE FROM medicamentos WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM cita_avisos_enviados WHERE cita_id IN (SELECT id FROM citas WHERE bebe_id = ?)", (bebe_id,))
    conn.execute("DELETE FROM citas WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM hito_avisos_enviados WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM bebe_invitaciones WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM bebe_cuidadores WHERE bebe_id = ?", (bebe_id,))
    conn.execute("DELETE FROM bebes WHERE id = ?", (bebe_id,))
    conn.commit()
    conn.close()
    logger.info("perfil_bebe_eliminado bebe_id=%s", bebe_id)
    return jsonify({"ok": True})


FOTO_BEBE_MAX_CHARS = 400_000  # ~300 KB de imagen ya comprimida/redimensionada en el navegador


@app.route("/api/bebe/foto", methods=["POST"])
@limiter.limit("20 per hour")
def api_bebe_foto():
    # Guarda (o borra, si foto=null) la foto del bebé como data URI. El
    # redimensionado/compresión ocurre en el navegador antes de llegar
    # acá — este endpoint solo valida tipo y tamaño.
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400

    data = request.get_json(silent=True) or {}
    foto = data.get("foto")
    if foto is None:
        conn.execute("UPDATE bebes SET foto = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (bebe_id,))
        conn.commit()
        conn.close()
        return jsonify({"ok": True, "foto": None})

    if not isinstance(foto, str) or not foto.startswith("data:image/") or len(foto) > FOTO_BEBE_MAX_CHARS:
        conn.close()
        return jsonify({"error": "foto_invalida"}), 400

    conn.execute("UPDATE bebes SET foto = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (foto, bebe_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/bebe/invitar", methods=["POST"])
@limiter.limit("10 per hour")
def api_bebe_invitar():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    codigo = _generar_codigo_invitacion()
    conn.execute(
        "INSERT INTO bebe_invitaciones (bebe_id, codigo, created_by) VALUES (?, ?, ?)",
        (bebe_id, codigo, session["user_id"]),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "codigo": codigo})


@app.route("/api/bebe/vincular", methods=["POST"])
@limiter.limit("10 per hour")
def api_bebe_vincular():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    data = request.get_json(silent=True) or {}
    codigo = (data.get("codigo") or "").strip().upper()
    rol = (data.get("rol") or "").strip()[:40] or "Cuidador"
    if not codigo:
        return jsonify({"error": "invalid_request"}), 400

    conn = get_db()
    user_id = session["user_id"]
    if _mi_bebe_id(conn, user_id):
        conn.close()
        return jsonify({"error": "ya_tiene_perfil"}), 400

    inv = conn.execute(
        "SELECT * FROM bebe_invitaciones WHERE codigo = ? AND used_by IS NULL",
        (codigo,),
    ).fetchone()
    if not inv:
        conn.close()
        return jsonify({"error": "codigo_invalido"}), 404

    try:
        conn.execute(
            "INSERT INTO bebe_cuidadores (bebe_id, user_id, rol) VALUES (?, ?, ?)",
            (inv["bebe_id"], user_id, rol),
        )
        conn.execute(
            "UPDATE bebe_invitaciones SET used_by=?, used_at=CURRENT_TIMESTAMP WHERE id=?",
            (user_id, inv["id"]),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "ya_vinculado"}), 400
    conn.close()
    return jsonify({"ok": True, "bebe_id": inv["bebe_id"]})


@app.route("/api/citas", methods=["GET"])
def api_citas_list():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    rows = conn.execute(
        """SELECT c.*, u.name AS creado_por_nombre
           FROM citas c JOIN users u ON u.id = c.created_by
           WHERE c.bebe_id = ? ORDER BY c.fecha ASC, c.hora ASC""",
        (bebe_id,),
    ).fetchall()
    conn.close()
    return jsonify({"citas": [dict(r) for r in rows]})


@app.route("/api/citas", methods=["POST"])
@limiter.limit("30 per hour")
def api_citas_create():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    user_id = session["user_id"]
    bebe_id = _mi_bebe_id(conn, user_id)
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400

    data = request.get_json(silent=True) or {}
    especialidad = (data.get("especialidad") or "").strip()[:80]
    fecha = (data.get("fecha") or "").strip()[:10]
    if not especialidad or not fecha:
        conn.close()
        return jsonify({"error": "invalid_request"}), 400

    cur = conn.execute(
        """INSERT INTO citas (bebe_id, especialidad, fecha, hora, lugar, medico, valor,
           avisarme, notas, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            bebe_id, especialidad, fecha,
            (data.get("hora") or "").strip()[:5] or None,
            (data.get("lugar") or "").strip()[:120] or None,
            (data.get("medico") or "").strip()[:120] or None,
            (data.get("valor") or "").strip()[:40] or None,
            1 if data.get("avisarme") else 0,
            (data.get("notas") or "").strip()[:2000] or None,
            user_id,
        ),
    )
    conn.commit()
    cita_id = cur.lastrowid
    conn.close()
    return jsonify({"ok": True, "id": cita_id})


@app.route("/api/citas/<int:cita_id>", methods=["PUT"])
def api_citas_update(cita_id):
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    cita = conn.execute("SELECT id FROM citas WHERE id = ? AND bebe_id = ?", (cita_id, bebe_id)).fetchone()
    if not cita:
        conn.close()
        return jsonify({"error": "not_found"}), 404

    data = request.get_json(silent=True) or {}
    campos = []
    valores = []
    if "especialidad" in data:
        especialidad = (data.get("especialidad") or "").strip()[:80]
        if not especialidad:
            conn.close()
            return jsonify({"error": "invalid_request"}), 400
        campos.append("especialidad = ?")
        valores.append(especialidad)
    if "fecha" in data:
        fecha = (data.get("fecha") or "").strip()[:10]
        if not fecha:
            conn.close()
            return jsonify({"error": "invalid_request"}), 400
        campos.append("fecha = ?")
        valores.append(fecha)
    if "hora" in data:
        campos.append("hora = ?")
        valores.append((data.get("hora") or "").strip()[:5] or None)
    if "lugar" in data:
        campos.append("lugar = ?")
        valores.append((data.get("lugar") or "").strip()[:120] or None)
    if "medico" in data:
        campos.append("medico = ?")
        valores.append((data.get("medico") or "").strip()[:120] or None)
    if "valor" in data:
        campos.append("valor = ?")
        valores.append((data.get("valor") or "").strip()[:40] or None)
    if "notas" in data:
        campos.append("notas = ?")
        valores.append((data.get("notas") or "").strip()[:2000] or None)
    if "estado" in data and data.get("estado") in ("pendiente", "realizada", "cancelada"):
        campos.append("estado = ?")
        valores.append(data.get("estado"))
    if "avisarme" in data:
        campos.append("avisarme = ?")
        valores.append(1 if data.get("avisarme") else 0)
    if not campos:
        conn.close()
        return jsonify({"error": "invalid_request"}), 400
    campos.append("updated_at = CURRENT_TIMESTAMP")
    valores.append(cita_id)
    conn.execute(f"UPDATE citas SET {', '.join(campos)} WHERE id = ?", valores)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/citas/<int:cita_id>", methods=["DELETE"])
def api_citas_delete(cita_id):
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    conn.execute("DELETE FROM citas WHERE id = ? AND bebe_id = ?", (cita_id, bebe_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/medicamentos", methods=["GET"])
def api_medicamentos_list():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    rows = conn.execute(
        """SELECT m.*, u.name AS creado_por_nombre
           FROM medicamentos m JOIN users u ON u.id = m.created_by
           WHERE m.bebe_id = ? ORDER BY m.activo DESC, m.hora ASC""",
        (bebe_id,),
    ).fetchall()
    conn.close()
    return jsonify({"medicamentos": [dict(r) for r in rows]})


@app.route("/api/medicamentos", methods=["POST"])
@limiter.limit("30 per hour")
def api_medicamentos_create():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    user_id = session["user_id"]
    bebe_id = _mi_bebe_id(conn, user_id)
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400

    data = request.get_json(silent=True) or {}
    nombre = (data.get("nombre") or "").strip()[:120]
    if not nombre:
        conn.close()
        return jsonify({"error": "invalid_request"}), 400

    cur = conn.execute(
        """INSERT INTO medicamentos (bebe_id, nombre, cantidad, hora, frecuencia,
           fecha_inicio, fecha_fin, notas, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            bebe_id, nombre,
            (data.get("cantidad") or "").strip()[:60] or None,
            (data.get("hora") or "").strip()[:5] or None,
            (data.get("frecuencia") or "").strip()[:60] or None,
            (data.get("fecha_inicio") or "").strip()[:10] or None,
            (data.get("fecha_fin") or "").strip()[:10] or None,
            (data.get("notas") or "").strip()[:500] or None,
            user_id,
        ),
    )
    conn.commit()
    medicamento_id = cur.lastrowid
    conn.close()
    return jsonify({"ok": True, "id": medicamento_id})


@app.route("/api/medicamentos/<int:medicamento_id>", methods=["PUT"])
def api_medicamentos_update(medicamento_id):
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    med = conn.execute(
        "SELECT id FROM medicamentos WHERE id = ? AND bebe_id = ?", (medicamento_id, bebe_id)
    ).fetchone()
    if not med:
        conn.close()
        return jsonify({"error": "not_found"}), 404

    data = request.get_json(silent=True) or {}
    campos = []
    valores = []
    if "activo" in data:
        campos.append("activo = ?")
        valores.append(1 if data.get("activo") else 0)
    if "notas" in data:
        campos.append("notas = ?")
        valores.append((data.get("notas") or "").strip()[:500] or None)
    if not campos:
        conn.close()
        return jsonify({"error": "invalid_request"}), 400
    campos.append("updated_at = CURRENT_TIMESTAMP")
    valores.append(medicamento_id)
    conn.execute(f"UPDATE medicamentos SET {', '.join(campos)} WHERE id = ?", valores)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/medicamentos/<int:medicamento_id>", methods=["DELETE"])
def api_medicamentos_delete(medicamento_id):
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    conn.execute("DELETE FROM medicamentos WHERE id = ? AND bebe_id = ?", (medicamento_id, bebe_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Registro de crecimiento (peso/talla/perímetro cefálico). Datos de salud del
# menor — sensibles (Ley 1581 de 2012). Solo aplica a un bebé ya nacido: no
# tiene sentido registrar mediciones durante la gestación.
# ---------------------------------------------------------------------------

# Rangos de validación — pensados para descartar errores de digitación
# obvios (ej. escribir 75 kg en vez de 7.5 kg), no como un rango clínico.
CRECIMIENTO_RANGOS = {
    "peso_g": (500, 25000),            # 0,5 a 25 kg
    "talla_mm": (300, 1100),           # 30 a 110 cm
    "perimetro_cefalico_mm": (250, 600),  # 25 a 60 cm
}


@app.route("/api/bebe/crecimiento", methods=["GET"])
def api_crecimiento_list():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    rows = conn.execute(
        """SELECT cr.*, u.name AS registrado_por_nombre
           FROM crecimiento cr JOIN users u ON u.id = cr.registrado_por
           WHERE cr.bebe_id = ? ORDER BY cr.fecha ASC, cr.id ASC""",
        (bebe_id,),
    ).fetchall()
    conn.close()
    return jsonify({"mediciones": [dict(r) for r in rows]})


@app.route("/api/bebe/crecimiento", methods=["POST"])
@limiter.limit("30 per hour")
def api_crecimiento_create():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    user_id = session["user_id"]
    bebe_id = _mi_bebe_id(conn, user_id)
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400

    bebe = conn.execute("SELECT etapa, fecha_nacimiento FROM bebes WHERE id = ?", (bebe_id,)).fetchone()
    if not bebe or bebe["etapa"] != "nacido" or not bebe["fecha_nacimiento"]:
        conn.close()
        return jsonify({"error": "bebe_no_nacido"}), 400

    data = request.get_json(silent=True) or {}
    fecha = (data.get("fecha") or "").strip()[:10]
    try:
        fecha_dt = date.fromisoformat(fecha)
    except (ValueError, TypeError):
        conn.close()
        return jsonify({"error": "fecha_invalida"}), 400
    try:
        fecha_nacimiento_dt = date.fromisoformat(bebe["fecha_nacimiento"])
    except (ValueError, TypeError):
        fecha_nacimiento_dt = None
    if fecha_dt > datetime.now(BOGOTA_TZ).date():
        conn.close()
        return jsonify({"error": "fecha_futura"}), 400
    if fecha_nacimiento_dt and fecha_dt < fecha_nacimiento_dt:
        conn.close()
        return jsonify({"error": "fecha_anterior_al_nacimiento"}), 400

    valores = {}
    for campo, (minimo, maximo) in CRECIMIENTO_RANGOS.items():
        bruto = data.get(campo)
        if bruto in (None, ""):
            valores[campo] = None
            continue
        try:
            valor = int(bruto)
        except (TypeError, ValueError):
            conn.close()
            return jsonify({"error": "invalid_request", "campo": campo}), 400
        if not (minimo <= valor <= maximo):
            conn.close()
            return jsonify({"error": "fuera_de_rango", "campo": campo}), 400
        valores[campo] = valor

    if not any(valores.values()):
        conn.close()
        return jsonify({"error": "sin_datos"}), 400

    cur = conn.execute(
        """INSERT INTO crecimiento (bebe_id, fecha, peso_g, talla_mm, perimetro_cefalico_mm, registrado_por)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (bebe_id, fecha, valores["peso_g"], valores["talla_mm"], valores["perimetro_cefalico_mm"], user_id),
    )
    conn.commit()
    medicion_id = cur.lastrowid
    conn.close()
    return jsonify({"ok": True, "id": medicion_id})


@app.route("/api/bebe/crecimiento/<int:medicion_id>", methods=["DELETE"])
def api_crecimiento_delete(medicion_id):
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    conn.execute("DELETE FROM crecimiento WHERE id = ? AND bebe_id = ?", (medicion_id, bebe_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


NOTA_BEBE_MAX_CHARS = 2000


@app.route("/api/bebe/notas", methods=["GET"])
def api_notas_list():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    rows = conn.execute(
        """SELECT n.id, n.texto, n.created_at, u.name AS autor_nombre
           FROM notas_bebe n JOIN users u ON u.id = n.created_by
           WHERE n.bebe_id = ? ORDER BY n.created_at ASC, n.id ASC""",
        (bebe_id,),
    ).fetchall()
    conn.close()
    return jsonify({"notas": [dict(r) for r in rows]})


@app.route("/api/bebe/notas", methods=["POST"])
@limiter.limit("30 per hour")
def api_notas_create():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    user_id = session["user_id"]
    bebe_id = _mi_bebe_id(conn, user_id)
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400

    data = request.get_json(silent=True) or {}
    texto = (data.get("texto") or "").strip()
    if not texto:
        conn.close()
        return jsonify({"error": "nota_vacia"}), 400
    if len(texto) > NOTA_BEBE_MAX_CHARS:
        conn.close()
        return jsonify({"error": "nota_muy_larga"}), 400

    cur = conn.execute(
        "INSERT INTO notas_bebe (bebe_id, texto, created_by) VALUES (?, ?, ?)",
        (bebe_id, texto, user_id),
    )
    conn.commit()
    nota_id = cur.lastrowid
    conn.close()
    return jsonify({"ok": True, "id": nota_id})


@app.route("/api/bebe/notas/<int:nota_id>", methods=["DELETE"])
def api_notas_delete(nota_id):
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"error": "sin_perfil"}), 400
    conn.execute("DELETE FROM notas_bebe WHERE id = ? AND bebe_id = ?", (nota_id, bebe_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Recordatorios por correo: citas (6pm de la noche anterior), medicamentos
# (30 minutos antes de la hora configurada por el cuidador) e hitos/cumplemés
# (8am, el día del aniversario mensual del bebé). Son tres Cron Jobs
# separados en Render que llaman a este mismo endpoint con ?tipo=citas,
# ?tipo=medicamentos o ?tipo=hitos -- citas y hitos corren una vez al día (6pm
# y 8am respectivamente), medicamentos corre cada 5 minutos (porque la hora
# de cada medicamento es distinta).
# ---------------------------------------------------------------------------
BOGOTA_TZ = ZoneInfo("America/Bogota")


def _ya_enviado(conn, tabla, columna_id, item_id, fecha_envio):
    row = conn.execute(
        f"SELECT 1 FROM {tabla} WHERE {columna_id} = ? AND fecha_envio = ?",
        (item_id, fecha_envio),
    ).fetchone()
    return row is not None


def _marcar_enviado(conn, tabla, columna_id, item_id, fecha_envio):
    try:
        conn.execute(
            f"INSERT INTO {tabla} ({columna_id}, fecha_envio) VALUES (?, ?)",
            (item_id, fecha_envio),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        pass  # ya estaba marcado (carrera entre corridas) -- no es un error


def _enviar_correo(destinatario, asunto, html, reply_to=None):
    """Envía un correo vía Resend. Devuelve True/False; nunca lanza excepción
    hacia el llamador (un fallo de envío no debe tumbar el resto del job).
    reply_to (opcional): para que al responder el correo, la respuesta vaya
    directo a esa dirección en vez de a RESEND_FROM."""
    if not RESEND_API_KEY:
        return False
    try:
        payload = {"from": RESEND_FROM, "to": [destinatario], "subject": asunto, "html": html}
        if reply_to:
            payload["reply_to"] = [reply_to]
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
            json=payload,
            timeout=15,
        )
        if resp.status_code >= 300:
            logger.warning("Resend rechazó un correo a %s: %s %s", destinatario, resp.status_code, resp.text[:300])
            return False
        return True
    except requests.RequestException as e:
        logger.warning("Fallo de red enviando correo a %s: %s", destinatario, e)
        return False


def _cuidadores_de(conn, bebe_id):
    """Emails + nombre de todos los cuidadores vinculados a un bebé."""
    rows = conn.execute(
        """SELECT u.email, u.name FROM bebe_cuidadores bc
           JOIN users u ON u.id = bc.user_id WHERE bc.bebe_id = ?""",
        (bebe_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _nombre_bebe(conn, bebe_id):
    row = conn.execute("SELECT nombre, etapa FROM bebes WHERE id = ?", (bebe_id,)).fetchone()
    if not row:
        return "tu bebé"
    return row["nombre"] or ("tu bebé en camino" if row["etapa"] == "gestacion" else "tu bebé")


def _html_cita(nombre_bebe, cita):
    linea = f"Recuerda que mañana tienes la cita de <strong>{cita['especialidad']}</strong>"
    if cita.get("lugar"):
        linea += f" en {cita['lugar']}"
    if cita.get("hora"):
        linea += f" a las {cita['hora']}"
    linea += "."
    extra = ""
    if cita.get("medico"):
        extra += f"<p style='margin:4px 0 0;color:#5C7A76;'>Con: {cita['medico']}</p>"
    return (
        "<div style=\"font-family:'Source Sans 3',Arial,sans-serif;color:#173330;max-width:480px;margin:0 auto;\">"
        f"<h2 style='color:#2B6A67;'>📅 Cita de {nombre_bebe} mañana</h2>"
        f"<p style='background:#EAF6F4;border-radius:10px;padding:12px 14px;'>{linea}{extra}</p>"
        "<p style='font-size:.72rem;color:#93ACA8;margin-top:20px;'>Baby Mathew IA · "
        "Este correo es un recordatorio de lo que tú registraste, no un consejo médico.</p>"
        "</div>"
    )


def _html_medicamento(nombre_bebe, med):
    linea = f"En 30 minutos toca <strong>{med['nombre']}</strong>"
    if med.get("cantidad"):
        linea += f" — {med['cantidad']}"
    if med.get("hora"):
        linea += f", a las {med['hora']}"
    linea += "."
    extra = ""
    if med.get("frecuencia"):
        extra += f"<p style='margin:4px 0 0;color:#5C7A76;'>Frecuencia: {med['frecuencia']}</p>"
    return (
        "<div style=\"font-family:'Source Sans 3',Arial,sans-serif;color:#173330;max-width:480px;margin:0 auto;\">"
        f"<h2 style='color:#2B6A67;'>💊 Medicamento de {nombre_bebe}</h2>"
        f"<p style='background:#EAF6F4;border-radius:10px;padding:12px 14px;'>{linea}{extra}</p>"
        "<p style='font-size:.78rem;color:#5C7A76;'>Tal como lo registraste según indicación médica. "
        "Baby Mathew IA no sugiere ni calcula dosis.</p>"
        "<p style='font-size:.72rem;color:#93ACA8;margin-top:20px;'>Baby Mathew IA · "
        "Este correo es un recordatorio de lo que tú registraste, no un consejo médico.</p>"
        "</div>"
    )


def _en_ventana_30min_antes(hora_str, ahora, ventana_minutos):
    """True si 'ahora' cae dentro de los 'ventana_minutos' siguientes al
    instante que es exactamente 30 minutos antes de hora_str (HH:MM) de hoy.
    Pensado para un Cron Job que corre cada 'ventana_minutos' minutos."""
    if not hora_str:
        return False
    try:
        h, m = (int(x) for x in hora_str.split(":")[:2])
    except (ValueError, AttributeError):
        return False
    objetivo = ahora.replace(hour=h, minute=m, second=0, microsecond=0) - timedelta(minutes=30)
    delta_min = (ahora - objetivo).total_seconds() / 60
    return 0 <= delta_min < ventana_minutos


def _enviar_recordatorios_citas(conn):
    hoy_bogota = datetime.now(BOGOTA_TZ).date()
    manana = (hoy_bogota + timedelta(days=1)).isoformat()
    hoy_str = hoy_bogota.isoformat()
    citas = conn.execute(
        """SELECT * FROM citas WHERE estado = 'pendiente' AND avisarme = 1 AND fecha = ?""",
        (manana,),
    ).fetchall()

    enviados, fallidos, procesadas = 0, 0, 0
    for c in citas:
        c = dict(c)
        if _ya_enviado(conn, "cita_avisos_enviados", "cita_id", c["id"], hoy_str):
            continue
        cuidadores = _cuidadores_de(conn, c["bebe_id"])
        if not cuidadores:
            continue
        nombre_bebe = _nombre_bebe(conn, c["bebe_id"])
        html = _html_cita(nombre_bebe, c)
        asunto = f"Mañana: cita de {nombre_bebe}"
        procesadas += 1
        exito_alguno = False
        for cuidador in cuidadores:
            if not cuidador.get("email"):
                continue
            if _enviar_correo(cuidador["email"], asunto, html):
                enviados += 1
                exito_alguno = True
            else:
                fallidos += 1
        if exito_alguno:
            _marcar_enviado(conn, "cita_avisos_enviados", "cita_id", c["id"], hoy_str)
    return {"citas_procesadas": procesadas, "correos_enviados": enviados, "correos_fallidos": fallidos}


def _enviar_recordatorios_medicamentos(conn, ventana_minutos=5):
    ahora = datetime.now(BOGOTA_TZ)
    hoy_str = ahora.date().isoformat()
    medicamentos = conn.execute(
        """SELECT * FROM medicamentos WHERE activo = 1
           AND (fecha_inicio IS NULL OR fecha_inicio <= ?)
           AND (fecha_fin IS NULL OR fecha_fin >= ?)""",
        (hoy_str, hoy_str),
    ).fetchall()

    enviados, fallidos, procesados = 0, 0, 0
    for m in medicamentos:
        m = dict(m)
        if not m.get("hora"):
            continue  # "Si no se pone hora no se notifique"
        if not _en_ventana_30min_antes(m["hora"], ahora, ventana_minutos):
            continue
        if _ya_enviado(conn, "medicamento_avisos_enviados", "medicamento_id", m["id"], hoy_str):
            continue
        cuidadores = _cuidadores_de(conn, m["bebe_id"])
        if not cuidadores:
            continue
        nombre_bebe = _nombre_bebe(conn, m["bebe_id"])
        html = _html_medicamento(nombre_bebe, m)
        asunto = f"En 30 min: medicamento de {nombre_bebe}"
        procesados += 1
        exito_alguno = False
        for cuidador in cuidadores:
            if not cuidador.get("email"):
                continue
            if _enviar_correo(cuidador["email"], asunto, html):
                enviados += 1
                exito_alguno = True
            else:
                fallidos += 1
        if exito_alguno:
            _marcar_enviado(conn, "medicamento_avisos_enviados", "medicamento_id", m["id"], hoy_str)
    return {"medicamentos_procesados": procesados, "correos_enviados": enviados, "correos_fallidos": fallidos}


# ---------------------------------------------------------------------------
# Correo de "cumplemés": avances y qué esperar en el nuevo mes de vida del
# bebé (1 a 24 meses, el mismo rango que cubre el agente). Corre una vez al
# día a las 8am hora Bogotá -- un Cron Job de Render más, igual a los de
# citas/medicamentos, con ?tipo=hitos. El contenido está agrupado por las
# mismas bandas de edad que kb_lactante.md y kb_infante_mayor.md (no se
# inventa detalle mes a mes que no esté respaldado por esas fuentes).
# ---------------------------------------------------------------------------

_HAB = lambda titulo, desc: {"titulo": titulo, "desc": desc}  # noqa: E731

MESES_CONTENIDO = {
    1: {
        "esperar": "Este primer mes es, sobre todo, de adaptación: tu bebé se acostumbra a la vida fuera del vientre. Es normal el reflejo de Moro (se sobresalta y abre los brazos ante un ruido fuerte) y que fije la mirada solo unos segundos. El cordón umbilical ya debió caerse o está por caer.",
        "sueno": "Duerme entre 14 y 17 horas al día, en bloques cortos de 2 a 4 horas, y todavía no distingue el día de la noche — es esperable, no hay nada que \"corregir\" a esta edad.",
        "hab1": _HAB("Reflejo de Moro", "Se sobresalta y abre los brazos ante un sonido fuerte. Es un reflejo normal del recién nacido, no una señal de alarma."),
        "hab2": _HAB("Mirada que se fija", "Por unos segundos logra fijar la mirada en un rostro cercano, sobre todo el tuyo."),
    },
    2: {
        "esperar": "¡Llegó la sonrisa social! Ya no es solo un reflejo: tu bebé te sonríe a ti. También empieza a seguir objetos o rostros con la mirada cuando se mueven cerca de él.",
        "sueno": "Sigue durmiendo en bloques cortos (14-17 horas/día), aunque algunos bebés empiezan a mostrar las primeras señales de organizarse un poco más.",
        "hab1": _HAB("Sonrisa social", "Te sonríe a ti, no solo como reflejo — es una de las primeras formas reales de comunicación."),
        "hab2": _HAB("Sigue con la mirada", "Sigue objetos o rostros que se mueven cerca de él."),
    },
    3: {
        "esperar": "Tu bebé gana fuerza: boca abajo, levanta y sostiene la cabeza con más firmeza. Empieza a \"gorjear\" (sonidos vocálicos) y a llevar las manos hacia la línea media de su cuerpo.",
        "sueno": "Entre los 2 y los 4 meses suele empezar a consolidar periodos más largos de sueño nocturno — 4 a 6 horas seguidas es normal, aunque no todos los bebés lo logran a la misma edad.",
        "hab1": _HAB("Control de cabeza", "Boca abajo, sostiene la cabeza con más firmeza que el mes pasado."),
        "hab2": _HAB("Primeros sonidos", "Gorjea y prueba sonidos vocálicos — el inicio del lenguaje."),
    },
    4: {
        "esperar": "Sigue fortaleciendo el control de cabeza y tronco, junta las manos frente a su cuerpo y las mira con curiosidad, y gorjea con más variedad. Es frecuente una \"regresión de sueño\" alrededor de este mes — es un fenómeno conocido y esperado, no un problema a corregir.",
        "sueno": "Puede notarse un retroceso temporal (más despertares) por la regresión de los 4 meses. Suele pasar sola en unas semanas.",
        "hab1": _HAB("Manos a la línea media", "Junta las manos frente a su cuerpo y empieza a mirarlas con curiosidad."),
        "hab2": _HAB("Más vocal", "Gorjea con más variedad e intensidad que el mes anterior."),
    },
    5: {
        "esperar": "Es probable que tu bebé empiece a voltearse (boca abajo a boca arriba o al revés) — a veces sin aviso, así que ojo con dejarlo solo en superficies elevadas. También intenta alcanzar objetos con más intención y ya ríe a carcajadas, no solo sonríe.",
        "sueno": "Entre los 4 y 6 meses, algunos bebés empiezan a dormir tramos de 6 a 8 horas seguidas. Hay mucha variabilidad individual — no es motivo de alarma si tu bebé aún se despierta seguido.",
        "hab1": _HAB("Se voltea", "Empieza a girar boca abajo-boca arriba o viceversa. A veces ocurre de un momento a otro."),
        "hab2": _HAB("Risa a carcajadas", "Ya ríe fuerte, no solo sonríe — disfrútalo."),
    },
    6: {
        "esperar": "Tu bebé extiende el brazo con intención para alcanzar lo que le interesa, y puede mostrar curiosidad cuando te ve comer — una señal de que se acerca la alimentación complementaria, que suele iniciarse alrededor de este mes junto con la lactancia o fórmula, que sigue siendo la base nutricional.",
        "sueno": "Sigue en el rango de 4-6 meses: algunos ya duermen tramos de 6 a 8 horas, con bastante variabilidad entre bebés.",
        "hab1": _HAB("Alcanza objetos", "Extiende el brazo con intención para agarrar lo que le llama la atención."),
        "hab2": _HAB("Curiosidad por la comida", "Puede mostrar interés al verte comer — una señal de que se acerca esta nueva etapa."),
    },
    7: {
        "esperar": "Entramos en una etapa de mucho movimiento: tu bebé empieza a sentarse sin apoyo y a desplazarse (no todos gatean, algunos pasan directo a pararse), transfiere objetos de una mano a otra, y balbucea sílabas repetidas como \"ba-ba\" o \"ma-ma\" (aún sin intención clara). También puede iniciar la dentición en este rango — irritabilidad leve y más salivación son esperables.",
        "sueno": "Lo más común en este rango es 2 siestas al día, con sueño nocturno de 10 a 12 horas y posibles despertares.",
        "hab1": _HAB("Memoria y atención", "Empieza a prestar atención intencional a personas y objetos, y retiene información para recordarla después."),
        "hab2": _HAB("Balbuceo con sílabas", "Repite sílabas como \"ba-ba\" o \"ma-ma\", aún sin intención clara."),
    },
    8: {
        "esperar": "Tu bebé sigue ganando movilidad: se sienta sin apoyo con más soltura, se desplaza por sí mismo (gateando o de otra forma), y puede empezar a mostrar angustia de separación al despedirte — es esperable entre los 8 y 18 meses, no indica un problema.",
        "sueno": "2 siestas al día sigue siendo lo más común, con 10-12 horas de sueño nocturno y posibles despertares.",
        "hab1": _HAB("Memoria y atención", "Presta atención intencional a lo que lo rodea y empieza a recordar información."),
        "hab2": _HAB("Transfiere objetos", "Pasa objetos de una mano a otra con cada vez más control."),
    },
    9: {
        "esperar": "Tu bebé se mueve con más seguridad por su cuenta y balbucea cada vez más. Es un buen momento para revisar la seguridad del hogar (enchufes, objetos pequeños al alcance, muebles asegurados), porque la movilidad va a seguir aumentando rápido.",
        "sueno": "Aún 2 siestas al día es lo esperable, con sueño nocturno de 10 a 12 horas.",
        "hab1": _HAB("Desplazamiento propio", "Se mueve por sí mismo para alcanzar lo que le interesa — gateando o a su manera."),
        "hab2": _HAB("Balbuceo activo", "Balbucea con más frecuencia e intención comunicativa."),
    },
    10: {
        "esperar": "Tu bebé puede ponerse de pie con apoyo y dar pasos sostenido, usa la pinza fina (agarra objetos pequeños con el índice y el pulgar), y puede decir 1-2 palabras con intención, responder a su nombre y señalar para pedir cosas.",
        "sueno": "Sigue siendo normal 2 siestas al día; hacia el año algunos bebés empiezan a mostrar señales de estar listos para pasar a 1 sola siesta.",
        "hab1": _HAB("Pinza fina", "Agarra objetos pequeños con el dedo índice y el pulgar."),
        "hab2": _HAB("Primeras palabras", "Puede decir 1 o 2 palabras con intención y responder a su nombre."),
    },
    11: {
        "esperar": "Tu bebé se para con apoyo cada vez con más confianza y puede intentar algún paso sostenido de tu mano. Señala para pedir cosas y entiende más de lo que puede decir con palabras — es normal que la comprensión vaya adelante del habla.",
        "sueno": "Todavía 2 siestas al día en la mayoría de los casos, con variabilidad individual.",
        "hab1": _HAB("Se pone de pie", "Con apoyo, se para con cada vez más confianza."),
        "hab2": _HAB("Señala para pedir", "Usa el dedo para pedir lo que quiere — una forma temprana de comunicación."),
    },
    12: {
        "esperar": "¡Un año! Tu bebé puede caminar con ayuda o incluso solo (el rango normal es amplio, de 9 a 18 meses, así que no caminar todavía a esta edad no es motivo de preocupación). Dice algunas palabras sueltas y entiende instrucciones simples. Suele ser también el momento de la primera visita al odontólogo.",
        "sueno": "Empieza la transición gradual de 2 siestas a 1, que suele completarse entre los 12 y 18 meses — es normal un periodo de ajuste con más despertares nocturnos mientras tanto.",
        "hab1": _HAB("Primeros pasos", "Camina con ayuda o, en algunos casos, ya solo — el rango normal es amplio."),
        "hab2": _HAB("Entiende más de lo que dice", "Sigue instrucciones sencillas de un paso, aunque hable poco todavía."),
    },
}

# 13-18 meses: comparten banda de desarrollo ("12-18 meses" de kb_infante_mayor).
for _m in range(13, 19):
    MESES_CONTENIDO[_m] = {
        "esperar": "Tu bebé camina de forma cada vez más independiente (recuerda que el rango normal va de 9 a 18 meses), dice varias palabras sueltas, sigue instrucciones sencillas de un paso e imita lo que hace a diario — como \"hablar\" por teléfono o barrer.",
        "sueno": "Sigue la transición de 2 siestas a 1, que se completa en algún punto de este rango. Es normal un periodo de más despertares nocturnos mientras el cuerpo se ajusta al nuevo ritmo.",
        "hab1": _HAB("Camina", "La mayoría ya camina sin apoyo en este rango — el normal va de 9 a 18 meses."),
        "hab2": _HAB("Imita lo que ve", "Imita acciones cotidianas tuyas, como \"hablar\" por teléfono o barrer."),
    }

# 19-24 meses: comparten banda de desarrollo ("18-24 meses" de kb_infante_mayor).
for _m in range(19, 25):
    MESES_CONTENIDO[_m] = {
        "esperar": "Tu bebé corre, sube escalones con ayuda, combina 2 palabras (\"quiero agua\"), identifica partes de su cuerpo y empieza el juego simbólico (por ejemplo, finge darle de comer a un muñeco). Hacia el final de este rango son frecuentes las primeras \"rabietas\" — parte normal del desarrollo emocional, no un problema de crianza.",
        "sueno": "Ya con 1 siesta al día y sueño nocturno de 11 a 12 horas es lo esperable a esta edad.",
        "hab1": _HAB("Juego simbólico", "Empieza a \"hacer de cuenta\" — por ejemplo, finge darle de comer a un muñeco."),
        "hab2": _HAB("Combina palabras", "Empieza a unir dos palabras, como \"quiero agua\"."),
    }


def _fecha_aniversario_mensual(fecha_nacimiento, meses):
    """Fecha del aniversario número 'meses' del nacimiento, ajustando fin de
    mes (ej. nacido el 31 de enero -> el aniversario de abril cae el 30,
    porque abril no tiene día 31)."""
    total = fecha_nacimiento.month + meses
    anniv_year = fecha_nacimiento.year + (total - 1) // 12
    anniv_month = (total - 1) % 12 + 1
    ultimo_dia_mes = calendar.monthrange(anniv_year, anniv_month)[1]
    anniv_day = min(fecha_nacimiento.day, ultimo_dia_mes)
    return date(anniv_year, anniv_month, anniv_day)


def _meses_cumplidos_hoy(fecha_nacimiento, hoy):
    """Si 'hoy' es el aniversario mensual exacto del nacimiento, devuelve el
    número de meses cumplidos (1-24+); si no, devuelve None."""
    if hoy < fecha_nacimiento:
        return None
    meses = (hoy.year - fecha_nacimiento.year) * 12 + (hoy.month - fecha_nacimiento.month)
    anniv = _fecha_aniversario_mensual(fecha_nacimiento, meses)
    if hoy < anniv:
        meses -= 1
        anniv = _fecha_aniversario_mensual(fecha_nacimiento, meses)
    if meses < 1:
        return None
    return meses if hoy == anniv else None


def _html_hito_mensual(nombre_bebe, meses, contenido):
    meses_txt = "1 mes" if meses == 1 else f"{meses} meses"
    img_url = "https://bebeteguia.com/torta-mes.png"
    return (
        "<div style=\"font-family:'Source Sans 3',Arial,sans-serif;color:#173330;max-width:480px;margin:0 auto;\">"
        f"<div style='text-align:center;margin-bottom:6px;'><img src='{img_url}' width='160' height='151' alt='Pastel con una velita' style='display:inline-block;'></div>"
        f"<h2 style='color:#2B6A67;text-align:center;margin:4px 0 2px;'>🎉 ¡{nombre_bebe} cumple {meses_txt} hoy!</h2>"
        "<p style='text-align:center;color:#5C7A76;margin:0 0 18px;'>Esto es lo que puedes esperar este nuevo mes de vida</p>"
        "<h3 style='color:#2B6A67;margin:0 0 6px;font-size:1rem;'>¿Qué cambios puedo esperar?</h3>"
        f"<p style='background:#EAF6F4;border-radius:10px;padding:12px 14px;margin:0 0 16px;'>{contenido['esperar']}</p>"
        "<h3 style='color:#2B6A67;margin:0 0 6px;font-size:1rem;'>Sueño</h3>"
        f"<p style='background:#EAF6F4;border-radius:10px;padding:12px 14px;margin:0 0 16px;'>{contenido['sueno']}</p>"
        "<h3 style='color:#2B6A67;margin:0 0 10px;font-size:1rem;'>Habilidades nuevas este mes</h3>"
        f"<p style='margin:0 0 4px;'><strong style='color:#3E8E8A;'>{contenido['hab1']['titulo']}</strong><br>"
        f"<span style='color:#5C7A76;'>{contenido['hab1']['desc']}</span></p>"
        f"<p style='margin:12px 0 0;'><strong style='color:#3E8E8A;'>{contenido['hab2']['titulo']}</strong><br>"
        f"<span style='color:#5C7A76;'>{contenido['hab2']['desc']}</span></p>"
        "<p style='font-size:.72rem;color:#93ACA8;margin-top:22px;'>Baby Mathew IA · Contenido informativo general, "
        "orientativo y con variabilidad individual amplia — no reemplaza el control de crecimiento y desarrollo con tu pediatra.</p>"
        "</div>"
    )


def _enviar_recordatorios_hitos(conn):
    hoy = datetime.now(BOGOTA_TZ).date()
    hoy_str = hoy.isoformat()
    bebes = conn.execute(
        "SELECT id, nombre, fecha_nacimiento FROM bebes WHERE etapa = 'nacido' AND fecha_nacimiento IS NOT NULL"
    ).fetchall()

    enviados, fallidos, procesados = 0, 0, 0
    for b in bebes:
        b = dict(b)
        try:
            nacimiento = date.fromisoformat(b["fecha_nacimiento"])
        except (ValueError, TypeError):
            continue
        meses = _meses_cumplidos_hoy(nacimiento, hoy)
        if meses is None or meses > 24:
            continue  # no es el aniversario mensual de hoy, o ya pasó el alcance del MVP (24 meses)
        contenido = MESES_CONTENIDO.get(meses)
        if not contenido:
            continue
        if _ya_enviado(conn, "hito_avisos_enviados", "bebe_id", b["id"], hoy_str):
            continue
        cuidadores = _cuidadores_de(conn, b["id"])
        if not cuidadores:
            continue
        nombre_bebe = b["nombre"] or "tu bebé"
        html = _html_hito_mensual(nombre_bebe, meses, contenido)
        meses_txt = "1 mes" if meses == 1 else f"{meses} meses"
        asunto = f"🎉 ¡{nombre_bebe} cumple {meses_txt} hoy!"
        procesados += 1
        exito_alguno = False
        for cuidador in cuidadores:
            if not cuidador.get("email"):
                continue
            if _enviar_correo(cuidador["email"], asunto, html):
                enviados += 1
                exito_alguno = True
            else:
                fallidos += 1
        if exito_alguno:
            _marcar_enviado(conn, "hito_avisos_enviados", "bebe_id", b["id"], hoy_str)
    return {"hitos_procesados": procesados, "correos_enviados": enviados, "correos_fallidos": fallidos}


# ---------------------------------------------------------------------------
# "Hoy con [bebé]": resumen para la pantalla de inicio de quien tiene perfil.
# Reutiliza el MISMO contenido mensual del correo de cumplemés (MESES_CONTENIDO,
# respaldado por kb_lactante.md y kb_infante_mayor.md): no se inventa nada
# nuevo. Solo lectura; no escribe en la base de datos.
# ---------------------------------------------------------------------------

def _meses_completos(nacimiento, hoy):
    """Meses cumplidos (0 si aún no cumple el primero)."""
    if hoy < nacimiento:
        return 0
    meses = (hoy.year - nacimiento.year) * 12 + (hoy.month - nacimiento.month)
    if hoy < _fecha_aniversario_mensual(nacimiento, meses):
        meses -= 1
    return max(meses, 0)


def _edad_texto(nacimiento, hoy):
    dias = (hoy - nacimiento).days
    if dias < 14:
        return f"{dias} día" + ("" if dias == 1 else "s")
    meses = _meses_completos(nacimiento, hoy)
    if meses < 1:
        semanas = dias // 7
        return f"{semanas} semanas"
    texto = "1 mes" if meses == 1 else f"{meses} meses"
    resto = (hoy - _fecha_aniversario_mensual(nacimiento, meses)).days
    semanas = resto // 7
    if semanas >= 1:
        texto += " y 1 semana" if semanas == 1 else f" y {semanas} semanas"
    return texto


@app.route("/api/hoy", methods=["GET"])
@limiter.limit("60 per hour")
def api_hoy():
    if "user_id" not in session:
        return jsonify({"error": "not_logged_in"}), 401
    conn = get_db()
    bebe_id = _mi_bebe_id(conn, session["user_id"])
    if not bebe_id:
        conn.close()
        return jsonify({"bebe": None})
    bebe = conn.execute(
        """SELECT nombre, etapa, semana_gestacion, fecha_parto_probable, fecha_nacimiento
           FROM bebes WHERE id = ?""",
        (bebe_id,),
    ).fetchone()
    if not bebe:
        conn.close()
        return jsonify({"bebe": None})

    hoy = datetime.now(BOGOTA_TZ).date()
    resultado = {"nombre": bebe["nombre"] or "", "etapa": bebe["etapa"]}

    if bebe["etapa"] == "nacido" and bebe["fecha_nacimiento"]:
        try:
            nacimiento = date.fromisoformat(bebe["fecha_nacimiento"])
        except (ValueError, TypeError):
            nacimiento = None
        if nacimiento and nacimiento <= hoy:
            meses = _meses_completos(nacimiento, hoy)
            resultado["edad_texto"] = _edad_texto(nacimiento, hoy)
            resultado["meses"] = meses
            # Menos de 1 mes cumplido: se muestra el contenido del primer mes.
            contenido = MESES_CONTENIDO.get(max(1, meses)) if meses <= 24 else None
            if contenido:
                resultado["contenido"] = {
                    "esperar": contenido["esperar"],
                    "sueno": contenido["sueno"],
                    "hab1": contenido["hab1"],
                    "hab2": contenido["hab2"],
                }
    elif bebe["etapa"] == "gestacion":
        semana = bebe["semana_gestacion"]
        fpp = bebe["fecha_parto_probable"]
        if fpp:
            try:
                parto = date.fromisoformat(fpp)
                semana = max(1, min(42, round(40 - (parto - hoy).days / 7)))
            except (ValueError, TypeError):
                pass
        if semana:
            resultado["semana"] = int(semana)
            resultado["edad_texto"] = f"Semana {int(semana)} de embarazo"

    cita = conn.execute(
        """SELECT id, especialidad, fecha, hora, lugar FROM citas
           WHERE bebe_id = ? AND estado = 'pendiente' AND fecha >= ?
           ORDER BY fecha ASC, hora ASC LIMIT 1""",
        (bebe_id, hoy.isoformat()),
    ).fetchone()
    if cita:
        resultado["proxima_cita"] = dict(cita)
        try:
            resultado["proxima_cita"]["dias"] = (date.fromisoformat(cita["fecha"]) - hoy).days
        except (ValueError, TypeError):
            pass

    ultimo = conn.execute(
        """SELECT fecha, peso_g, talla_mm FROM crecimiento WHERE bebe_id = ?
           ORDER BY fecha DESC, id DESC LIMIT 1""",
        (bebe_id,),
    ).fetchone()
    if ultimo and (ultimo["peso_g"] or ultimo["talla_mm"]):
        resultado["ultima_medicion"] = dict(ultimo)

    conn.close()
    return jsonify({"bebe": resultado})


@app.route("/api/tareas/enviar-alertas", methods=["POST"])
def api_tareas_enviar_alertas():
    """Dispara el envío de recordatorios. Protegido por un token secreto
    (header X-Tarea-Token) — pensado para Cron Jobs de Render, no para el
    navegador del usuario. ?tipo=citas, ?tipo=medicamentos o ?tipo=hitos
    corre solo esa parte (son Cron Jobs separados con horarios distintos:
    citas 6pm, medicamentos cada 5 min, hitos 8am); sin ?tipo, corre las tres
    (uso manual / pruebas)."""
    token_recibido = request.headers.get("X-Tarea-Token", "")
    if not TAREAS_SECRET_TOKEN or not secrets.compare_digest(token_recibido, TAREAS_SECRET_TOKEN):
        return jsonify({"error": "no_autorizado"}), 401

    tipo = request.args.get("tipo", "")
    conn = get_db()
    resultado = {"ok": True}
    if tipo in ("", "citas"):
        resultado["citas"] = _enviar_recordatorios_citas(conn)
    if tipo in ("", "medicamentos"):
        resultado["medicamentos"] = _enviar_recordatorios_medicamentos(conn)
    if tipo in ("", "hitos"):
        resultado["hitos"] = _enviar_recordatorios_hitos(conn)
    conn.close()
    return jsonify(resultado)


@app.route("/api/chat", methods=["POST"])
@limiter.limit("20 per minute")
@limiter.limit("300 per day")
def chat():
    data = request.get_json(silent=True) or {}
    messages = data.get("messages", [])
    # "documents": lista de adjuntos {"name", "media_type", "data" (base64)}.
    # Se mantiene "document" (singular) por compatibilidad con clientes viejos.
    documents = data.get("documents")
    if not isinstance(documents, list):
        single = data.get("document")
        documents = [single] if isinstance(single, dict) else []
    documents = documents[:MAX_DOCS_PER_MESSAGE]

    if not isinstance(messages, list) or not messages:
        return jsonify({"error": "invalid_request"}), 400

    # Validación básica de forma (solo role/content, alternando, termina en user,
    # y con un tope de longitud por mensaje para controlar el costo de tokens)
    cleaned = []
    for m in messages[-MAX_HISTORY_TURNS:]:
        role = m.get("role")
        content = m.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        if role == "assistant":
            content = _compactar_turno_bot(content)
            if not content.strip():
                continue
        cleaned.append({"role": role, "content": content[:MAX_MESSAGE_CHARS]})

    if not cleaned or cleaned[-1]["role"] != "user":
        return jsonify({"error": "invalid_request"}), 400

    # Texto plano del último mensaje del usuario, para guardar en el historial
    # si está logueado (el documento adjunto NUNCA se guarda, solo se usa para
    # esta respuesta — coincide con lo que promete el aviso de privacidad).
    last_user_text = cleaned[-1]["content"]

    # [ANALÍTICA] Clasificación del tema en paralelo a la respuesta (no suma espera).
    # Clasifica la pregunta actual; la anterior solo sirve de contexto para seguimientos cortos.
    preguntas = [m["content"] for m in cleaned if m["role"] == "user" and isinstance(m["content"], str)]
    tema_futuro = _classifier_pool.submit(
        classify_topic, preguntas[-1] if preguntas else "", preguntas[-2] if len(preguntas) > 1 else None
    )

    # Si vienen documentos/fotos adjuntos, se agregan al último mensaje del usuario
    if documents:
        blocks = [{"type": "text", "text": last_user_text}]
        has_unsupported_type = False
        has_oversized = False

        for doc in documents:
            if not isinstance(doc, dict):
                continue
            media_type = doc.get("media_type", "")
            b64data = doc.get("data", "") or ""
            kind = ALLOWED_DOC_TYPES.get(media_type)

            if not kind:
                has_unsupported_type = True
                continue

            approx_bytes = len(b64data) * 3 / 4
            if approx_bytes > MAX_DOC_BYTES:
                has_oversized = True
                continue

            if kind == "document":
                blocks.append({"type": "document", "source": {"type": "base64", "media_type": media_type, "data": b64data}})
            elif kind == "image":
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64data}})
            elif kind == "text":
                try:
                    text_content = base64.b64decode(b64data).decode("utf-8", errors="replace")
                except Exception:
                    text_content = ""
                blocks.append({"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": text_content}})

        if len(blocks) == 1:
            # Ningún adjunto se pudo procesar: se avisa con el motivo más relevante.
            if has_oversized:
                return jsonify({
                    "error": "file_too_large",
                    "reply": "Alguno de esos archivos pesa más de 10 MB, que es el máximo que puedo procesar por ahora. "
                             "¿Puedes enviar una versión más liviana?",
                }), 200
            if has_unsupported_type:
                return jsonify({
                    "error": "unsupported_file_type",
                    "reply": "Por ahora solo puedo leer archivos PDF, imágenes (JPG/PNG/WEBP) o texto plano (.txt). "
                             "¿Puedes intentar con ese tipo de archivo?",
                }), 200
        else:
            cleaned[-1] = {"role": "user", "content": blocks}

    # web_search ya NO viaja en todas las consultas (ver necesita_busqueda_web
    # más arriba) — solo cuando la pregunta parece necesitar algo actual/local.
    # Esto evita el ida-y-vuelta extra de una búsqueda innecesaria, que era
    # una de las dos causas principales de las respuestas lentas/timeout.
    usar_busqueda = necesita_busqueda_web(last_user_text)

    # user_id se captura AHORA (dentro del contexto de la request) porque el
    # generador de abajo corre mientras Flask va enviando la respuesta, y para
    # entonces `session` ya podría no estar disponible de forma confiable.
    user_id = session.get("user_id")

    # Contexto del perfil del bebé (edad real / semana de embarazo + última
    # medición), si el usuario tiene sesión y perfil creado. Se calcula acá,
    # no dentro del generador, por la misma razón que user_id.
    contexto_bebe = None
    if user_id:
        try:
            _conn_ctx = get_db()
            contexto_bebe = _contexto_bebe(_conn_ctx, user_id)
            _conn_ctx.close()
        except Exception:
            logger.exception("No se pudo construir el contexto del bebé para la consulta")

    # Recordatorio de reglas pegado a la pregunta actual (solo para esta llamada
    # a la IA; last_user_text, el historial guardado y la analítica no lo incluyen).
    cleaned[-1] = _con_recordatorio_de_turno(cleaned[-1])

    def generate():
        reply_text = ""
        try:
            # with_options(timeout=...) + streaming: antes la respuesta completa
            # se armaba del lado del servidor y solo se enviaba al final, así que
            # el usuario veía "Pensando..." fijo mientras tanto (a veces más de
            # 30-40s, sobre todo si el modelo decidía buscar en la web). Ahora el
            # texto se transmite a medida que el modelo lo genera (Server-Sent
            # Events), igual que ChatGPT/Claude.ai, y el timeout de 55s sigue
            # protegiendo contra una llamada que nunca termina. 55s deja margen
            # bajo el --timeout de gunicorn en Render (ver nota en el comando de
            # arranque / README_WEB.md) — si ese valor cambia allá, este número
            # debe quedar varios segundos por debajo.
            create_kwargs = dict(
                model=MODEL,
                # 800 se quedaba corto y cortaba respuestas a mitad de palabra,
                # sobre todo cuando se usa la herramienta de búsqueda web (esas
                # llamadas también consumen parte de este mismo presupuesto de
                # tokens, dejando menos espacio para el texto final). 2048 da
                # margen de sobra para una respuesta completa aun con búsqueda
                # de por medio; el límite real de longitud lo pone el prompt
                # (ver "Formato de respuesta" en system_prompt.md), no este tope.
                max_tokens=2048,
                # Prompt caching: el system prompt + bases de conocimiento (~10k tokens)
                # no cambian entre mensajes, así que se marcan como cacheables (cache_control
                # ephemeral). Esto reduce fuertemente el costo y la latencia de cada turno,
                # ya que Anthropic reutiliza el procesamiento de ese bloque en vez de
                # reprocesarlo completo en cada llamada.
                system=_build_system_blocks(contexto_bebe),
                messages=cleaned,
            )
            if usar_busqueda:
                create_kwargs["tools"] = [WEB_SEARCH_TOOL]

            # Si el modelo principal ya no existe (404 / "model not found"), se prueba
            # el de respaldo ANTES de enviar texto al usuario, para que no vea el error.
            modelos = [MODEL]
            if MODEL_FALLBACK and MODEL_FALLBACK != MODEL:
                modelos.append(MODEL_FALLBACK)
            _sin_params_pensamiento = False
            for idx, modelo in enumerate(modelos):
                create_kwargs["model"] = modelo
                # Parámetros de latencia solo para el modelo principal; el de respaldo
                # va con sus valores por defecto para no arriesgar un 400 por parámetros.
                if modelo == MODEL and THINKING_MODE != "off" and not _sin_params_pensamiento:
                    create_kwargs["extra_body"] = {
                        "thinking": {"type": THINKING_MODE},
                        "output_config": {"effort": THINKING_EFFORT},
                    }
                else:
                    create_kwargs.pop("extra_body", None)
                try:
                    with anthropic_client.with_options(timeout=55).messages.stream(**create_kwargs) as stream:
                        for texto in stream.text_stream:
                            reply_text += texto
                            yield f"data: {json.dumps({'delta': texto})}\n\n"
                        # Si el modelo se quedó sin tokens (max_tokens), la respuesta
                        # termina a media palabra sin que el usuario lo note. Se añade
                        # un cierre explícito para que no parezca un error de la app.
                        try:
                            if stream.get_final_message().stop_reason == "max_tokens":
                                nota = ("\n\n_(Mi respuesta quedó demasiado larga y se cortó aquí. "
                                        "Escríbeme \"continúa\" y sigo, o dime qué parte te interesa más.)_")
                                reply_text += nota
                                yield f"data: {json.dumps({'delta': nota})}\n\n"
                                logger.warning("respuesta_truncada_max_tokens")
                        except Exception:
                            logger.exception("No se pudo revisar stop_reason de la respuesta")
                    break
                except (anthropic.NotFoundError, anthropic.BadRequestError) as e_modelo:
                    # Si el 400 vino por los parámetros de pensamiento/esfuerzo, se reintenta
                    # el mismo modelo sin ellos antes de pasar al modelo de respaldo.
                    if (isinstance(e_modelo, anthropic.BadRequestError) and not reply_text
                            and "extra_body" in create_kwargs and not _sin_params_pensamiento):
                        logger.error("parametros_pensamiento_rechazados: %s", str(e_modelo)[:300])
                        _sin_params_pensamiento = True
                        modelos.insert(idx + 1, modelo)
                        continue
                    es_modelo = isinstance(e_modelo, anthropic.NotFoundError) or "model" in str(e_modelo).lower()
                    if es_modelo and not reply_text and idx < len(modelos) - 1:
                        logger.error("modelo_no_disponible modelo=%s -> probando respaldo %s",
                                     modelo, modelos[idx + 1])
                        continue
                    raise
        except anthropic.APITimeoutError:
            logger.warning("Timeout llamando a la API de IA (>55s)")
            yield "data: " + json.dumps({
                "error": "upstream_timeout",
                "reply": "Esta pregunta tardó más de lo normal en procesarse (puede pasar cuando busco información "
                         "actualizada en internet) y tuve que detenerme. Intenta de nuevo — normalmente la segunda "
                         "vez responde rápido. Si es urgente, no esperes: contacta a tu médico o acude a urgencias.",
            }) + "\n\n"
            return
        except Exception:
            logger.exception("Error llamando a la API de IA")
            yield "data: " + json.dumps({
                "error": "upstream_error",
                "reply": "Tuve un problema técnico respondiendo tu pregunta. Intenta de nuevo en un momento. "
                         "Si es urgente, no esperes: contacta a tu médico o acude a urgencias.",
            }) + "\n\n"
            return

        # Si el usuario tiene sesión iniciada (registro con Google), guarda el
        # intercambio en su historial del servidor para que pueda continuarlo
        # desde cualquier dispositivo.
        if user_id:
            try:
                conn = get_db()
                conn.execute(
                    "INSERT INTO messages (user_id, role, content) VALUES (?, ?, ?)",
                    (user_id, "user", last_user_text),
                )
                conn.execute(
                    "INSERT INTO messages (user_id, role, content) VALUES (?, ?, ?)",
                    (user_id, "assistant", reply_text),
                )
                conn.commit()
                conn.close()
            except Exception:
                logger.exception("No se pudo guardar el intercambio en el historial del usuario")

        # [ANALÍTICA] Tema de la consulta (solo la categoría, nunca el texto)
        try:
            tema = tema_futuro.result(timeout=5)
        except Exception:
            tema = "Otro"
        # [ANALÍTICA] con_perfil: si la respuesta se ajustó con el contexto
        # del bebé (función 1). Nunca se registra el contenido del contexto
        # en sí (edad, peso, etc.), solo esta bandera sí/no.
        con_perfil = bool(contexto_bebe)
        logger.info("consulta_respondida tema=%s con_perfil=%s", tema, "si" if con_perfil else "no")

        yield "data: " + json.dumps({"done": True, "tema": tema, "con_perfil": con_perfil}) + "\n\n"

    resp = Response(stream_with_context(generate()), mimetype="text/event-stream")
    # Evita que algún proxy intermedio (p.ej. Cloudflare, que está delante de
    # este sitio) almacene en búfer la respuesta esperando a que termine antes
    # de entregarla — eso anularía el streaming y se vería igual que antes.
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@app.errorhandler(429)
def rate_limit_exceeded(e):
    return jsonify({
        "error": "rate_limited",
        "reply": "Has enviado muchos mensajes en poco tiempo. Espera un momento y vuelve a intentarlo.",
    }), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    logger.info("Servidor web iniciado en el puerto %s", port)
    app.run(host="0.0.0.0", port=port, debug=False)
