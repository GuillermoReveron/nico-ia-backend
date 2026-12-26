import asyncio
import base64
import io
import json
import logging
import os
import random
import re
import secrets
import time
import unicodedata
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape
import zoneinfo

import docx
import edge_tts
import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from PIL import Image
import pypdf
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer
from tavily import TavilyClient

# ==============================================================================
# LOGGING Y CONFIGURACIÓN GLOBAL (RENDER)
# ==============================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [NicoIA] %(message)s",
)
logger = logging.getLogger("nico_ia")

_groq_env = (os.getenv("GROQ_API_KEY") or "").strip()
_gemini_legacy_env = (os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = _groq_env or _gemini_legacy_env
GROQ_KEY_SOURCE = "GROQ_API_KEY" if _groq_env else ("GEMINI_API_KEY_FALLBACK" if _gemini_legacy_env else "MISSING")

TAVILY_API_KEY = (os.getenv("TAVILY_API_KEY") or "").strip()
POLLINATIONS_API_KEY = (os.getenv("POLLINATIONS_API_KEY") or "").strip()

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"

# Modelos Groq vigentes (con cadena de fallback automática si un modelo se deprecia o satura).
_env_text_model = (os.getenv("GROQ_MODEL") or "").strip()
TEXT_MODEL_CHAIN: List[str] = [
    m
    for m in [
        _env_text_model,
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
        "openai/gpt-oss-20b",
        "llama-3.3-70b-versatile",
    ]
    if m
]
TEXT_MODEL_CHAIN = list(dict.fromkeys(TEXT_MODEL_CHAIN))

_env_vision_model = (os.getenv("GROQ_VISION_MODEL") or "").strip()
VISION_MODEL_CHAIN: List[str] = list(
    dict.fromkeys(
        m
        for m in [
            _env_vision_model,
            "qwen/qwen3.8-27b",
            "meta-models/muse-spark-open",
        ]
        if m
    )
)

DEFAULT_LOCATION_NAME = "Benito Juárez, Provincia de Buenos Aires, Argentina"
DEFAULT_LAT = -37.6746
DEFAULT_LON = -59.8007
try:
    ARG_TZ = zoneinfo.ZoneInfo("America/Argentina/Buenos_Aires")
except Exception:
    ARG_TZ = timezone(timedelta(hours=-3))

tavily_client = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None

# Diagnóstico en memoria (nunca almacena ni expone API keys)
DIAG_STATE: Dict[str, Any] = {
    "started_at": datetime.now(ARG_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    "last_model_used": None,
    "last_error": None,
    "recent_events": [],
}


def record_diag_event(event: str, detail: str = "") -> None:
    entry = {
        "time": datetime.now(ARG_TZ).strftime("%H:%M:%S"),
        "event": event,
        "detail": (detail or "")[:300],
    }
    DIAG_STATE["recent_events"].append(entry)
    DIAG_STATE["recent_events"] = DIAG_STATE["recent_events"][-10:]
    if event.startswith("error"):
        DIAG_STATE["last_error"] = entry

# Cache temporal en memoria para descargas directas GET /api/download-pdf/{token}
PDF_CACHE: Dict[str, Tuple[float, str, bytes]] = {}
PDF_CACHE_TTL_SECONDS = 600
PDF_CACHE_MAX_ITEMS = 25

# ==============================================================================
# APP FASTAPI Y MIDDLEWARES
# ==============================================================================
app = FastAPI(title="Nico IA Backend", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Error no controlado en %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={
            "response": "Tuve un problema interno al procesar tu pedido. Probá de nuevo en un instante.",
            "reply": "Tuve un problema interno al procesar tu pedido. Probá de nuevo en un instante.",
            "error": True,
        },
    )


# ==============================================================================
# UTILIDADES DE TEXTO, NORMALIZACIÓN E HISTORIAL
# ==============================================================================
def normalize_text(text: str) -> str:
    """Pasa a minúsculas, quita tildes y signos para comparaciones robustas."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text.lower().strip())
    no_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^\w\s]", " ", no_accents)
    return re.sub(r"\s+", " ", cleaned).strip()


PURE_PLEASANTRIES = {
    "si",
    "no",
    "ok",
    "okay",
    "okey",
    "dale",
    "listo",
    "gracias",
    "muchas gracias",
    "mil gracias",
    "gracias nico",
    "muchas gracias nico",
    "no gracias",
    "no no gracias",
    "no nada mas",
    "nada mas",
    "nada mas gracias",
    "eso es todo",
    "eso es todo gracias",
    "si gracias",
    "si dale",
    "si por favor",
    "si es correcto",
    "si es correcto gracias",
    "es correcto",
    "correcto",
    "asi es",
    "tal cual",
    "perfecto",
    "genial",
    "buenisimo",
    "barbaro",
    "joya",
    "de una",
    "de nada",
    "todo bien",
    "entendido",
    "comprendido",
    "chau",
    "chao",
    "adios",
    "hasta luego",
    "nos vemos",
    "hola",
    "buenas",
    "buen dia",
    "buenos dias",
    "buenas tardes",
    "buenas noches",
    "hola nico",
    "que tal",
    "como estas",
    "como andas",
    "todo tranqui",
}


def is_pure_pleasantry(text: str) -> bool:
    """Detecta respuestas cortas de cortesía o saludos que NUNCA deben disparar búsquedas web."""
    norm = normalize_text(text)
    if not norm:
        return False
    return norm in PURE_PLEASANTRIES


ERROR_PREFIXES = (
    "error de conexión",
    "error interno",
    "superé el límite",
    "tuve un problema interno",
    "falta la api key",
    "pensando...",
    "no recibí respuesta",
)

MEDIA_BADGE_PREFIXES = ("📷", "🎥", "📄", "🖼️")


def strip_thinking_tags(text: str) -> str:
    """Elimina posibles bloques <think>...</think> de modelos razonadores."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def sanitize_history(raw_history: Any, current_user_text: str = "") -> List[Dict[str, str]]:
    """
    Limpia y sincroniza el historial enviado por el cliente:
    - Solo mantiene mensajes válidos de texto (user / assistant).
    - Filtra basura, base64, URLs de imágenes markdown, placeholders de carga y errores.
    - Evita duplicar el último mensaje si el frontend lo incluyó antes de enviarlo.
    """
    if not isinstance(raw_history, list):
        return []

    clean_messages: List[Dict[str, str]] = []
    for item in raw_history:
        if not isinstance(item, dict):
            continue
        role_raw = (item.get("role") or item.get("sender") or "").lower().strip()
        if role_raw in ("user", "usuario"):
            role = "user"
        elif role_raw in ("assistant", "bot", "model"):
            role = "assistant"
        else:
            continue

        content = item.get("content")
        if content is None:
            content = item.get("text") or ""
        if not isinstance(content, str):
            continue

        # Quitar imágenes markdown y bloques base64 embebidos
        content = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", content)
        content = re.sub(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=]+", "", content)
        content = strip_thinking_tags(content).strip()

        if not content:
            continue
        if content.startswith(MEDIA_BADGE_PREFIXES):
            continue
        lower_c = content.lower()
        if any(lower_c.startswith(p) for p in ERROR_PREFIXES):
            continue

        # Limitar longitud por turno histórico para cuidar tokens
        if len(content) > 1800:
            content = content[:1800] + "..."

        clean_messages.append({"role": role, "content": content})

    # Evitar duplicación si el cliente incluyó el mensaje actual al final del historial
    if (
        clean_messages
        and current_user_text
        and clean_messages[-1]["role"] == "user"
        and clean_messages[-1]["content"].strip() == current_user_text.strip()
    ):
        clean_messages.pop()

    # Conservar los últimos 16 turnos útiles
    return clean_messages[-16:]


# ==============================================================================
# VOZ (EDGE-TTS ARGENTINA - es-AR-TomasNeural, +10%)
# ==============================================================================
def clean_text_for_tts(text: str) -> str:
    """Limpia Markdown, URLs, emojis y símbolos para una locución natural."""
    if not text:
        return ""
    t = strip_thinking_tags(text)
    t = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"```[\s\S]*?```", " ", t)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = t.replace("°C", " grados").replace("ºC", " grados").replace("°", " grados")
    t = re.sub(r"[*_#~>|]", " ", t)
    # Quitar emojis y símbolos gráficos no pronunciables
    t = re.sub(r"[\U00010000-\U0010ffff]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    # Limitar extensión de lectura en voz alta para respuesta ágil
    if len(t) > 1200:
        t = t[:1200].rsplit(".", 1)[0] + "."
    return t


async def generate_voice_male(text: str) -> str:
    """Genera audio MP3 en Base64 con es-AR-TomasNeural (+10%). Nunca rompe la respuesta si falla."""
    clean_text = clean_text_for_tts(text)
    if not clean_text:
        return ""

    async def _synthesize() -> str:
        communicate = edge_tts.Communicate(clean_text, "es-AR-TomasNeural", rate="+10%")
        fp = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                fp.write(chunk["data"])
        return base64.b64encode(fp.getvalue()).decode("utf-8")

    try:
        return await asyncio.wait_for(_synthesize(), timeout=15.0)
    except Exception as exc:
        logger.warning("TTS falló o excedió el timeout (se devuelve solo texto): %s", exc)
        return ""


# ==============================================================================
# PROCESAMIENTO DE IMÁGENES Y DOCUMENTOS
# ==============================================================================
def normalize_image_data_uri(raw_b64: str, max_side: int = 1280) -> Optional[str]:
    """Valida, convierte a JPEG RGB y redimensiona una imagen Base64 para Groq Vision."""
    if not raw_b64 or not isinstance(raw_b64, str):
        return None
    try:
        if raw_b64.startswith("data:video"):
            return None
        b64_payload = raw_b64.split(",", 1)[1] if "," in raw_b64 else raw_b64
        raw_bytes = base64.b64decode(b64_payload)

        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.mode in ("RGBA", "P", "LA"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                if img.mode == "P":
                    img = img.convert("RGBA")
                bg.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")

            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

            out = io.BytesIO()
            img.save(out, format="JPEG", quality=82, optimize=True)
            encoded = base64.b64encode(out.getvalue()).decode("utf-8")
            return f"data:image/jpeg;base64,{encoded}"
    except Exception as exc:
        logger.warning("No se pudo normalizar la imagen adjunta: %s", exc)
        return None


def extract_text_from_file_b64(file_b64: str, filename: str) -> str:
    """Extrae texto real de documentos PDF, DOCX (párrafos y tablas) y texto plano."""
    try:
        payload = file_b64.split(",", 1)[1] if "," in file_b64 else file_b64
        file_bytes = base64.b64decode(payload)
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        parts: List[str] = []

        if ext == "pdf":
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
            for idx, page in enumerate(reader.pages):
                txt = page.extract_text() or ""
                if txt.strip():
                    parts.append(f"--- Página {idx + 1} ---\n{txt.strip()}")
        elif ext in ("docx", "doc"):
            document = docx.Document(io.BytesIO(file_bytes))
            for para in document.paragraphs:
                if para.text and para.text.strip():
                    parts.append(para.text.strip())
            for table in document.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
        else:
            try:
                parts.append(file_bytes.decode("utf-8"))
            except UnicodeDecodeError:
                parts.append(file_bytes.decode("latin-1", errors="ignore"))

        return "\n".join(parts).strip()
    except Exception as exc:
        logger.error("Error extrayendo texto de %s: %s", filename, exc)
        return ""


# ==============================================================================
# GENERACIÓN DE IMÁGENES (POLLINATIONS.AI)
# ==============================================================================
def build_pollinations_url(prompt_en: str) -> str:
    """Construye la URL de generación de imagen con Pollinations.ai."""
    clean_prompt = re.sub(r"\s+", " ", (prompt_en or "").strip())
    if not clean_prompt:
        clean_prompt = "beautiful digital art illustration"
    seed = random.randint(1, 999999)
    encoded = urllib.parse.quote(clean_prompt, safe="")
    if POLLINATIONS_API_KEY:
        return (
            f"https://gen.pollinations.ai/image/{encoded}"
            f"?width=768&height=768&seed={seed}&nologo=true&key={urllib.parse.quote(POLLINATIONS_API_KEY, safe='')}"
        )
    return (
        f"https://image.pollinations.ai/prompt/{encoded}"
        f"?width=768&height=768&nologo=true&enhance=true&seed={seed}"
    )


# ==============================================================================
# CLIMA EN TIEMPO REAL (OPEN-METEO CON DESAMBIGUACIÓN ARGENTINA + FALLBACK TAVILY)
# ==============================================================================
WMO_WEATHER_ES = {
    0: "despejado",
    1: "mayormente despejado",
    2: "parcialmente nublado",
    3: "nublado",
    45: "con niebla",
    48: "con niebla y escarcha",
    51: "llovizna débil",
    53: "llovizna moderada",
    55: "llovizna intensa",
    56: "llovizna helada débil",
    57: "llovizna helada intensa",
    61: "lluvia débil",
    63: "lluvia moderada",
    65: "lluvia fuerte",
    66: "lluvia helada débil",
    67: "lluvia helada fuerte",
    71: "nevada débil",
    73: "nevada moderada",
    75: "nevada intensa",
    77: "granizo fino",
    80: "chaparrones débiles",
    81: "chaparrones moderados",
    82: "chaparrones fuertes",
    85: "chaparrones de nieve débiles",
    86: "chaparrones de nieve fuertes",
    95: "tormenta eléctrica",
    96: "tormenta eléctrica con granizo",
    99: "tormenta fuerte con granizo",
}

COUNTRY_ALIASES = {
    "argentina": "AR",
    "mexico": "MX",
    "espana": "ES",
    "spain": "ES",
    "chile": "CL",
    "uruguay": "UY",
    "brasil": "BR",
    "brazil": "BR",
    "paraguay": "PY",
    "bolivia": "BO",
    "peru": "PE",
    "colombia": "CO",
    "ecuador": "EC",
    "venezuela": "VE",
    "estados unidos": "US",
    "eeuu": "US",
    "usa": "US",
    "francia": "FR",
    "italia": "IT",
    "alemania": "DE",
    "reino unido": "GB",
    "inglaterra": "GB",
    "japon": "JP",
}


async def geocode_city_open_meteo(
    client: httpx.AsyncClient, city: str, country_hint: str = ""
) -> Optional[Dict[str, Any]]:
    """Resuelve coordenadas de cualquier ciudad (incluyendo nombres compuestos) priorizando Argentina."""
    clean_city = re.sub(r"[¿?¡!.,]+", "", (city or "").strip())
    if not clean_city:
        return None

    target_cc = COUNTRY_ALIASES.get(normalize_text(country_hint), "")

    # Si el usuario escribió "Benito Juárez, México" o "Córdoba, España" dentro de city
    if "," in city and not target_cc:
        parts = [p.strip() for p in city.split(",") if p.strip()]
        clean_city = parts[0]
        for p in parts[1:]:
            cc = COUNTRY_ALIASES.get(normalize_text(p), "")
            if cc:
                target_cc = cc
                break

    resp = await client.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": clean_city, "count": 10, "language": "es", "format": "json"},
    )
    resp.raise_for_status()
    results = resp.json().get("results") or []
    if not results:
        return None

    # 1) Si se especificó país explícito, filtrar por ese país
    if target_cc:
        filtered = [r for r in results if (r.get("country_code") or "").upper() == target_cc]
        if filtered:
            return max(filtered, key=lambda r: r.get("population") or 0)

    # 2) Si no se especificó país, priorizar Argentina (evita Benito Juárez México, Córdoba España, etc.)
    ar_matches = [r for r in results if (r.get("country_code") or "").upper() == "AR"]
    if ar_matches:
        # Priorizar coincidencia exacta de nombre y Provincia de Buenos Aires o mayor población
        norm_target = normalize_text(clean_city)
        exact_ar = [r for r in ar_matches if normalize_text(r.get("name", "")) == norm_target]
        pool = exact_ar or ar_matches
        ba_matches = [r for r in pool if "buenos aires" in normalize_text(r.get("admin1", ""))]
        if ba_matches and norm_target in ("benito juarez", "las flores", "tres arroyos", "la plata", "necochea", "tandil", "azul", "olavarria", "bahia blanca", "mar del plata"):
            return max(ba_matches, key=lambda r: r.get("population") or 0)
        return max(pool, key=lambda r: r.get("population") or 0)

    # 3) Ciudades internacionales
    return max(results, key=lambda r: r.get("population") or 0)


async def reverse_geocode_label(client: httpx.AsyncClient, lat: float, lon: float) -> str:
    """Obtiene el nombre aproximado de la localidad desde coordenadas GPS."""
    try:
        resp = await client.get(
            "https://api.bigdatacloud.net/data/reverse-geocode-client",
            params={"latitude": lat, "longitude": lon, "localityLanguage": "es"},
            timeout=3.5,
        )
        if resp.status_code == 200:
            data = resp.json()
            city = data.get("city") or data.get("locality") or ""
            region = data.get("principalSubdivision") or ""
            country = data.get("countryName") or ""
            parts = [p for p in [city, region, country] if p]
            if parts:
                return ", ".join(parts)
    except Exception:
        pass
    return f"tu ubicación actual ({lat:.2f}, {lon:.2f})"


async def get_weather_data(
    city: str = "",
    country: str = "",
    timeframe: str = "now",
    user_coords: Optional[Dict[str, float]] = None,
    fallback_location: str = DEFAULT_LOCATION_NAME,
) -> Dict[str, Any]:
    """Obtiene clima real en °C usando Open-Meteo (primario) con fallback a Tavily."""
    city = (city or "").strip()
    country = (country or "").strip()

    async with httpx.AsyncClient(timeout=8.0) as client:
        lat: Optional[float] = None
        lon: Optional[float] = None
        resolved_label = ""

        # Caso 1: El usuario nombró una ciudad explícita
        if city:
            try:
                geo = await geocode_city_open_meteo(client, city, country)
                if geo:
                    lat = float(geo["latitude"])
                    lon = float(geo["longitude"])
                    label_parts = [geo.get("name"), geo.get("admin1"), geo.get("country")]
                    resolved_label = ", ".join(p for p in label_parts if p)
            except Exception as exc:
                logger.warning("Error geocodificando '%s' en Open-Meteo: %s", city, exc)
        # Caso 2: Clima local (GPS real del celular o respaldo Benito Juárez, BA, AR)
        else:
            if (
                isinstance(user_coords, dict)
                and user_coords.get("lat") is not None
                and user_coords.get("lon") is not None
            ):
                try:
                    lat = float(user_coords["lat"])
                    lon = float(user_coords["lon"])
                    resolved_label = await reverse_geocode_label(client, lat, lon)
                except (TypeError, ValueError):
                    lat = None
                    lon = None

            if lat is None or lon is None:
                # Si el cliente mandó un nombre de ciudad distinto al default sin coords
                if fallback_location and "benito" not in normalize_text(fallback_location):
                    try:
                        geo = await geocode_city_open_meteo(client, fallback_location.split(",")[0])
                        if geo:
                            lat = float(geo["latitude"])
                            lon = float(geo["longitude"])
                            label_parts = [geo.get("name"), geo.get("admin1"), geo.get("country")]
                            resolved_label = ", ".join(p for p in label_parts if p)
                    except Exception:
                        pass
                if lat is None or lon is None:
                    lat = DEFAULT_LAT
                    lon = DEFAULT_LON
                    resolved_label = DEFAULT_LOCATION_NAME

        # Consultar pronóstico real en Open-Meteo (siempre en °C y km/h)
        if lat is not None and lon is not None:
            try:
                fc_resp = await client.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": lat,
                        "longitude": lon,
                        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,wind_speed_10m",
                        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                        "temperature_unit": "celsius",
                        "wind_speed_unit": "kmh",
                        "timezone": "auto",
                        "forecast_days": 3,
                    },
                )
                fc_resp.raise_for_status()
                fc = fc_resp.json()
                cur = fc.get("current") or {}
                daily = fc.get("daily") or {}

                cur_code = int(cur.get("weather_code", 0) or 0)
                days_summary = []
                dates = daily.get("time") or []
                maxs = daily.get("temperature_2m_max") or []
                mins = daily.get("temperature_2m_min") or []
                rains = daily.get("precipitation_probability_max") or []
                codes = daily.get("weather_code") or []

                for i in range(min(3, len(dates))):
                    day_label = ["Hoy", "Mañana", "Pasado mañana"][i]
                    d_code = int(codes[i] or 0) if i < len(codes) else 0
                    days_summary.append(
                        {
                            "dia": day_label,
                            "fecha": dates[i],
                            "estado": WMO_WEATHER_ES.get(d_code, "variable"),
                            "min_c": mins[i] if i < len(mins) else None,
                            "max_c": maxs[i] if i < len(maxs) else None,
                            "prob_lluvia_pct": rains[i] if i < len(rains) else None,
                        }
                    )

                logger.info("Clima Open-Meteo OK para %s (%.4f, %.4f)", resolved_label, lat, lon)
                return {
                    "source": "Open-Meteo (tiempo real)",
                    "ubicacion": resolved_label,
                    "timeframe_pedido": timeframe,
                    "unidad": "°C",
                    "actual": {
                        "temperatura_c": cur.get("temperature_2m"),
                        "sensacion_termica_c": cur.get("apparent_temperature"),
                        "humedad_pct": cur.get("relative_humidity_2m"),
                        "viento_kmh": cur.get("wind_speed_10m"),
                        "precipitacion_mm": cur.get("precipitation"),
                        "estado": WMO_WEATHER_ES.get(cur_code, "variable"),
                    },
                    "pronostico": days_summary,
                }
            except Exception as exc:
                logger.warning("Open-Meteo forecast falló para %s: %s", resolved_label, exc)

    # Fallback con Tavily si Open-Meteo no encontró la ciudad o falló
    target_name = city or fallback_location or DEFAULT_LOCATION_NAME
    if tavily_client:
        try:
            q = f"clima temperatura actual grados celsius pronostico {target_name} {country or 'Argentina'}"
            search_res = await asyncio.to_thread(
                tavily_client.search,
                query=q,
                max_results=3,
                search_depth="basic",
            )
            snippets = [
                f"{r.get('title', '')}: {r.get('content', '')[:350]}"
                for r in (search_res.get("results") or [])
            ]
            if snippets:
                return {
                    "source": "Tavily Web",
                    "ubicacion": target_name,
                    "unidad": "°C",
                    "datos_web": snippets,
                }
        except Exception as exc:
            logger.warning("Fallback clima Tavily falló: %s", exc)

    return {
        "error": f"No pude encontrar datos meteorológicos confiables para '{target_name}' en este momento."
    }


# ==============================================================================
# BÚSQUEDA WEB (TAVILY)
# ==============================================================================
async def run_tavily_search(query: str) -> Dict[str, Any]:
    """Ejecuta una búsqueda web en tiempo real con Tavily sin bloquear el event loop."""
    if not tavily_client:
        return {"error": "La búsqueda web no está configurada (falta TAVILY_API_KEY)."}
    try:
        logger.info("Tavily search ejecutada: %s", query)
        res = await asyncio.to_thread(
            tavily_client.search,
            query=query,
            max_results=4,
            search_depth="basic",
        )
        items = []
        for r in res.get("results") or []:
            items.append(
                {
                    "titulo": r.get("title", ""),
                    "url": r.get("url", ""),
                    "contenido": (r.get("content") or "")[:450],
                }
            )
        if not items:
            return {"resultados": [], "aviso": "No se encontraron resultados recientes."}
        return {"query": query, "resultados": items}
    except Exception as exc:
        logger.warning("Error en Tavily search '%s': %s", query, exc)
        return {"error": f"Error al consultar internet: {exc}"}


# ==============================================================================
# GROQ CLIENT CON FUNCTION CALLING NATIVO Y FALLBACK DE MODELOS
# ==============================================================================
NICO_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Consulta el clima actual y pronóstico en grados Celsius (°C) para cualquier ciudad "
                "(incluyendo nombres compuestos como 'Las Flores', 'Tres Arroyos', 'La Plata', 'Necochea', "
                "'Mar del Plata', 'Benito Juárez') o para la ubicación GPS actual del usuario. "
                "Usala SOLO cuando el usuario pregunta por el clima, temperatura, lluvia, viento o pronóstico."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": (
                            "Nombre exacto de la ciudad pedida (ej. 'Las Flores', 'Tres Arroyos', 'La Plata'). "
                            "Dejar vacío si el usuario pregunta por el clima local sin nombrar otra ciudad."
                        ),
                    },
                    "country": {
                        "type": "string",
                        "description": (
                            "País solo si el usuario mencionó explícitamente otro país fuera de Argentina "
                            "(ej. 'México', 'España'). De lo contrario dejar vacío."
                        ),
                    },
                    "timeframe": {
                        "type": "string",
                        "enum": ["now", "today", "tomorrow", "forecast"],
                        "description": "Momento consultado por el usuario.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Busca información actualizada en tiempo real en internet (noticias recientes, cotización "
                "del dólar blue/oficial, resultados deportivos, precios actuales, eventos de hoy, quién ocupa "
                "un cargo actual o hechos recientes). NO la uses para saludos, cortesías ('gracias', 'sí', 'no'), "
                "conversación casual, matemáticas, programación o cultura general atemporal."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Consulta clara y concisa en español para buscar en la web.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": (
                "Genera una imagen, dibujo, ilustración o foto nueva con IA. "
                "Usala SOLO cuando el usuario pide crear, generar, dibujar, diseñar o hacer una imagen."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt_en": {
                        "type": "string",
                        "description": (
                            "Prompt visual detallado en inglés describiendo la escena, estilo e iluminación "
                            "sin incluir verbos de comando como 'draw' o 'create'."
                        ),
                    },
                    "summary_es": {
                        "type": "string",
                        "description": "Descripción corta en español de la imagen generada.",
                    },
                },
                "required": ["prompt_en"],
            },
        },
    },
]


def build_groq_payload(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[str] = None,
    max_tokens: int = 800,
    temperature: float = 0.35,
) -> Dict[str, Any]:
    """Construye el payload compatible con cada familia de modelos en Groq."""
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }

    if model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"
        # GPT-OSS incluye tokens de razonamiento dentro de max_completion_tokens
        payload["max_completion_tokens"] = max(max_tokens, 1400)
    elif model.startswith("qwen/qwen3"):
        payload["reasoning_effort"] = "none"
        payload["max_completion_tokens"] = max_tokens
    else:
        payload["max_completion_tokens"] = max_tokens

    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    return payload


async def call_groq_chat(
    messages: List[Dict[str, Any]],
    model_chain: List[str],
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[str] = None,
    max_tokens: int = 800,
    temperature: float = 0.35,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """
    Llama a Groq con fallback automático de modelos y manejo limpio de errores.
    Devuelve: (message_dict, model_used, error_reason)
    """
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    last_error = "Sin respuesta de Groq"

    async with httpx.AsyncClient(timeout=28.0) as client:
        for model in model_chain:
            payload = build_groq_payload(
                model=model,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            try:
                resp = await client.post(GROQ_API_URL, json=payload, headers=headers)
            except httpx.TimeoutException:
                last_error = f"Timeout con modelo {model}"
                logger.warning(last_error)
                record_diag_event("error_groq_timeout", last_error)
                continue
            except Exception as exc:
                last_error = f"Error de red con {model}: {exc}"
                logger.warning(last_error)
                record_diag_event("error_groq_network", last_error)
                continue

            if resp.status_code == 200:
                data = resp.json()
                choice_msg = (data.get("choices") or [{}])[0].get("message") or {}
                logger.info("Groq OK con modelo %s", model)
                DIAG_STATE["last_model_used"] = model
                record_diag_event("groq_ok", f"model={model}")
                return choice_msg, model, None

            body_text = resp.text[:400]
            logger.warning("Groq HTTP %s con modelo %s: %s", resp.status_code, model, body_text)
            record_diag_event("error_groq_http", f"model={model} status={resp.status_code} body={body_text[:200]}")

            if resp.status_code == 401:
                return None, None, "auth_error"

            # Si falló el formato de tool_use en este modelo, reintentar sin herramientas
            if resp.status_code == 400 and "tool_use_failed" in body_text and tools:
                logger.warning("tool_use_failed en %s; reintentando respuesta directa sin tools.", model)
                retry_payload = build_groq_payload(
                    model=model,
                    messages=messages,
                    tools=None,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                retry_resp = await client.post(GROQ_API_URL, json=retry_payload, headers=headers)
                if retry_resp.status_code == 200:
                    choice_msg = (retry_resp.json().get("choices") or [{}])[0].get("message") or {}
                    DIAG_STATE["last_model_used"] = model
                    record_diag_event("groq_ok_retry_no_tools", f"model={model}")
                    return choice_msg, model, None

            last_error = f"HTTP {resp.status_code}"
            continue

    return None, None, last_error


# ==============================================================================
# GENERADOR DE PDF PROFESIONAL (REPORTLAB PLATYPUS CON UTF-8 / ACENTOS)
# ==============================================================================
def _sanitize_pdf_text(text: str) -> str:
    """Conserva acentos españoles y signos (°C, ¿¡ñ) eliminando emojis fuera de BMP."""
    # Reemplazar emojis y caracteres fuera de Latin-1/Windows-1252 seguro para Helvetica
    out_chars = []
    for ch in text:
        code = ord(ch)
        if ch in "\n\r\t" or (32 <= code <= 255):
            out_chars.append(ch)
        elif ch in ("—", "–"):
            out_chars.append("-")
        elif ch in ("“", "”"):
            out_chars.append('"')
        elif ch in ("‘", "’"):
            out_chars.append("'")
        elif ch == "•":
            out_chars.append("-")
        elif ch == "…":
            out_chars.append("...")
        elif ch == "€":
            out_chars.append("EUR")
    return "".join(out_chars)


def _inline_markdown_to_rl(line: str) -> str:
    """Convierte **negrita** a etiquetas <b> seguras para ReportLab Paragraph."""
    escaped = xml_escape(_sanitize_pdf_text(line))
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`(.+?)`", r"<font name='Courier'>\1</font>", escaped)
    return escaped


def create_pdf_binary(text_content: str, title: str = "Informe y Resumen - Nico IA") -> bytes:
    """Genera un PDF multipágina limpio con márgenes, encabezados, listas y pie de página."""
    buffer = io.BytesIO()
    now_str = datetime.now(ARG_TZ).strftime("%d/%m/%Y %H:%M hs (Argentina)")

    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=2.0 * cm,
        rightMargin=2.0 * cm,
        topMargin=2.0 * cm,
        bottomMargin=2.0 * cm,
        title=_sanitize_pdf_text(title),
        author="Nico IA",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "NicoTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=16,
        textColor=colors.HexColor("#0f172a"),
        spaceAfter=4,
    )
    meta_style = ParagraphStyle(
        "NicoMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        textColor=colors.HexColor("#64748b"),
        spaceAfter=10,
    )
    h2_style = ParagraphStyle(
        "NicoH2",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12.5,
        textColor=colors.HexColor("#1d4ed8"),
        spaceBefore=10,
        spaceAfter=4,
    )
    body_style = ParagraphStyle(
        "NicoBody",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=10.5,
        leading=15,
        textColor=colors.HexColor("#1e293b"),
        spaceAfter=6,
    )
    bullet_style = ParagraphStyle(
        "NicoBullet",
        parent=body_style,
        leftIndent=14,
        firstLineIndent=-8,
        spaceAfter=4,
    )

    story: List[Any] = [
        Paragraph(_inline_markdown_to_rl(title), title_style),
        Paragraph(f"Generado el {now_str}", meta_style),
        HRFlowable(width="100%", thickness=1, color=colors.HexColor("#38bdf8"), spaceAfter=12),
    ]

    clean_md = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text_content or "Sin contenido.")
    for raw_line in clean_md.splitlines():
        line = raw_line.strip()
        if not line:
            story.append(Spacer(1, 5))
            continue

        if line.startswith("### ") or line.startswith("## ") or line.startswith("# "):
            heading_txt = line.lstrip("#").strip()
            story.append(Paragraph(_inline_markdown_to_rl(heading_txt), h2_style))
        elif re.match(r"^[-*•]\s+", line):
            bullet_txt = re.sub(r"^[-*•]\s+", "", line)
            story.append(Paragraph(f"- {_inline_markdown_to_rl(bullet_txt)}", bullet_style))
        else:
            story.append(Paragraph(_inline_markdown_to_rl(line), body_style))

    def _draw_footer(canvas_obj, doc_obj):
        canvas_obj.saveState()
        canvas_obj.setFont("Helvetica", 8)
        canvas_obj.setFillColor(colors.HexColor("#94a3b8"))
        canvas_obj.drawString(2.0 * cm, 1.1 * cm, "Nico IA - Asistente Personal")
        canvas_obj.drawRightString(A4[0] - 2.0 * cm, 1.1 * cm, f"Página {doc_obj.page}")
        canvas_obj.restoreState()

    doc.build(story, onFirstPage=_draw_footer, onLaterPages=_draw_footer)
    return buffer.getvalue()


def _store_pdf_in_cache(filename: str, pdf_bytes: bytes) -> str:
    """Guarda un PDF brevemente en memoria para descargas GET (respaldo Android DownloadManager)."""
    now_ts = time.time()
    expired = [k for k, (ts, _, _) in PDF_CACHE.items() if now_ts - ts > PDF_CACHE_TTL_SECONDS]
    for k in expired:
        PDF_CACHE.pop(k, None)

    while len(PDF_CACHE) >= PDF_CACHE_MAX_ITEMS:
        oldest_key = min(PDF_CACHE.items(), key=lambda item: item[1][0])[0]
        PDF_CACHE.pop(oldest_key, None)

    token = secrets.token_urlsafe(16)
    PDF_CACHE[token] = (now_ts, filename, pdf_bytes)
    return token


# ==============================================================================
# ENDPOINTS HTTP
# ==============================================================================
@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path, media_type="text/html")
    return HTMLResponse("<h1>Servidor Nico IA v2 activo</h1>")


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": "nico-ia-backend",
        "version": "2.0.1",
        "groq_configured": bool(GROQ_API_KEY),
        "groq_key_source": GROQ_KEY_SOURCE,
        "tavily_configured": bool(TAVILY_API_KEY),
        "text_models": TEXT_MODEL_CHAIN,
        "vision_models": VISION_MODEL_CHAIN,
        "arg_time": datetime.now(ARG_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/api/debug-status")
async def debug_status():
    """Diagnóstico seguro para Render (nunca expone valores de API keys)."""
    return {
        "status": "ok",
        "version": "2.0.1",
        "groq_configured": bool(GROQ_API_KEY),
        "groq_key_source": GROQ_KEY_SOURCE,
        "tavily_configured": bool(TAVILY_API_KEY),
        "text_models": TEXT_MODEL_CHAIN,
        "vision_models": VISION_MODEL_CHAIN,
        "started_at": DIAG_STATE["started_at"],
        "last_model_used": DIAG_STATE["last_model_used"],
        "last_error": DIAG_STATE["last_error"],
        "recent_events": DIAG_STATE["recent_events"],
    }


@app.post("/api/download-pdf")
async def download_pdf_endpoint(request: Request):
    try:
        data = await request.json()
        content = (data.get("content") or "Sin contenido.").strip()
        title = (data.get("title") or "Informe y Resumen - Nico IA").strip()
        output_format = (data.get("format") or "binary").lower().strip()

        stamp = datetime.now(ARG_TZ).strftime("%Y%m%d_%H%M")
        filename = f"Informe_Nico_IA_{stamp}.pdf"
        pdf_bytes = await asyncio.to_thread(create_pdf_binary, content, title)

        if output_format == "base64":
            token = _store_pdf_in_cache(filename, pdf_bytes)
            return JSONResponse(
                {
                    "filename": filename,
                    "mime_type": "application/pdf",
                    "base64": base64.b64encode(pdf_bytes).decode("utf-8"),
                    "download_url": f"/api/download-pdf/{token}",
                }
            )

        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        }
        return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)
    except Exception as exc:
        logger.exception("Error generando PDF: %s", exc)
        return JSONResponse({"error": "No se pudo generar el PDF."}, status_code=500)


@app.get("/api/download-pdf/{token}")
async def download_pdf_by_token(token: str):
    item = PDF_CACHE.get(token)
    if not item:
        return JSONResponse({"error": "El enlace del PDF venció. Tocá el botón para generarlo de nuevo."}, status_code=404)
    ts, filename, pdf_bytes = item
    if time.time() - ts > PDF_CACHE_TTL_SECONDS:
        PDF_CACHE.pop(token, None)
        return JSONResponse({"error": "El enlace del PDF venció."}, status_code=404)

    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
    }
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


@app.post("/api/chat")
async def chat_endpoint(request: Request):
    try:
        if not GROQ_API_KEY:
            logger.error("Falta GROQ_API_KEY en variables de entorno.")
            return {
                "response": "Falta configurar GROQ_API_KEY en el servidor.",
                "reply": "Falta configurar GROQ_API_KEY en el servidor.",
                "audio": "",
                "has_pdf": False,
            }

        data = await request.json()
        user_text = (data.get("message") or data.get("prompt") or data.get("text") or "").strip()
        user_location = (data.get("location") or DEFAULT_LOCATION_NAME).strip()
        user_coords = data.get("coords")  # {"lat": float, "lon": float} opcional
        history_from_client = data.get("history") or []
        single_image = data.get("image") or ""
        multi_images = data.get("images") or []
        file_b64 = data.get("file_b64") or ""
        filename = (data.get("filename") or "documento").strip()

        # Recopilar todas las imágenes válidas (foto única o fotogramas de video, máx 3)
        raw_images: List[str] = []
        if isinstance(multi_images, list):
            raw_images.extend([img for img in multi_images if isinstance(img, str) and img])
        if isinstance(single_image, str) and single_image and not single_image.startswith("data:video"):
            if single_image not in raw_images:
                raw_images.insert(0, single_image)

        normalized_images: List[str] = []
        for img_str in raw_images[:3]:
            norm_uri = await asyncio.to_thread(normalize_image_data_uri, img_str)
            if norm_uri:
                normalized_images.append(norm_uri)

        if not user_text and not normalized_images and not file_b64:
            return {
                "response": "No recibí texto, foto ni archivo para analizar.",
                "reply": "No recibí texto, foto ni archivo para analizar.",
                "audio": "",
                "has_pdf": False,
            }

        # Fecha y hora exacta de Argentina inyectada dinámicamente
        now_arg = datetime.now(ARG_TZ)
        dias_es = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
        meses_es = [
            "enero", "febrero", "marzo", "abril", "mayo", "junio",
            "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
        ]
        current_time_str = (
            f"{dias_es[now_arg.weekday()]} {now_arg.day} de {meses_es[now_arg.month - 1]} "
            f"de {now_arg.year}, {now_arg.strftime('%H:%M')} hs (Argentina)"
        )

        # Extracción de texto de documentos (PDF, DOCX, TXT)
        document_context = ""
        if file_b64:
            extracted = await asyncio.to_thread(extract_text_from_file_b64, file_b64, filename)
            if extracted:
                document_context = (
                    f"\n\n[CONTENIDO EXTRAÍDO DEL DOCUMENTO '{filename}']:\n"
                    f"{extracted[:14000]}"
                )
            else:
                document_context = (
                    f"\n\n[AVISO DEL SISTEMA]: El usuario adjuntó '{filename}', pero no se pudo extraer texto "
                    "(puede ser un PDF escaneado como imagen o estar protegido). Avisale amablemente que puede "
                    "sacarle una foto para leerlo con visión."
                )

        # Prompt de sistema limpio, argentino natural, SIN 'che', °C siempre, fecha real
        system_prompt = (
            "Sos Nico IA, un asistente virtual argentino joven, cercano, claro y educado.\n"
            f"Fecha y hora actual exacta en Argentina: {current_time_str}.\n"
            f"Ubicación de referencia del usuario: {user_location}.\n\n"
            "REGLAS ESTRICTAS:\n"
            "1. Hablá en español argentino natural (vos/tenés/podés/acá), pero NUNCA uses la palabra 'che' ni muletillas repetitivas.\n"
            "2. Sé conciso, directo y ágil (ideal para escuchar en voz alta), salvo cuando te pidan un resumen largo, informe o desarrollo detallado.\n"
            "3. Respondé únicamente a lo que te consultan. No agregues datos no pedidos ni aclaraciones innecesarias.\n"
            "4. Temperaturas SIEMPRE en grados Celsius (°C) y viento en km/h.\n"
            "5. Recordá con coherencia los datos del historial de la charla (nombres, gustos, temas previos).\n"
            "6. Tenés acceso a herramientas en tiempo real (`get_weather` para clima, `web_search` para noticias/dólar/datos actuales, `generate_image` para crear imágenes). "
            "Usalas cuando corresponda y NUNCA digas 'no tengo acceso a información en tiempo real' si podés buscarlo con las herramientas.\n"
            "7. Para saludos, agradecimientos o respuestas cortas ('no, gracias', 'sí, es correcto', 'listo'), respondé breve y amable SIN buscar en internet.\n"
            "8. Si el usuario pide un PDF, informe o resumen descargable, redactá el contenido estructurado y aclarale al final que puede descargarlo con el botón de PDF."
        )

        clean_history = sanitize_history(history_from_client, user_text)
        messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        messages.extend(clean_history)

        # ======================================================================
        # RAMA A: VISIÓN MULTIMODAL (FOTOS O FOTOGRAMAS DE VIDEO)
        # ======================================================================
        if normalized_images:
            prompt_text = user_text or "Analizá y describí claramente lo que se ve en esta imagen."
            if document_context:
                prompt_text += document_context

            content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]
            for uri in normalized_images:
                content_blocks.append({"type": "image_url", "image_url": {"url": uri}})

            messages.append({"role": "user", "content": content_blocks})
            logger.info("Ruteando solicitud multimodal (%d imagen/es) a Groq Vision.", len(normalized_images))

            msg_obj, used_model, err = await call_groq_chat(
                messages=messages,
                model_chain=VISION_MODEL_CHAIN,
                tools=None,
                max_tokens=900,
                temperature=0.35,
            )
            if err == "auth_error":
                reply_text = "La clave de Groq (GROQ_API_KEY) es inválida o venció. Revisala en Render."
            elif not msg_obj:
                reply_text = "No pude analizar la imagen en este momento. Probá de nuevo en unos segundos."
            else:
                reply_text = strip_thinking_tags(msg_obj.get("content") or "") or "Recibí la imagen, pero no pude generar una descripción."

            audio_b64 = await generate_voice_male(reply_text)
            has_pdf = _should_offer_pdf(user_text, bool(file_b64))
            return {
                "response": reply_text,
                "reply": reply_text,
                "audio": audio_b64,
                "has_pdf": has_pdf,
                "model": used_model,
            }

        # ======================================================================
        # RAMA B: TEXTO / DOCUMENTOS CON ROUTING INTELIGENTE DE HERRAMIENTAS
        # ======================================================================
        user_payload_text = user_text + document_context
        messages.append({"role": "user", "content": user_payload_text})

        # Freno de mano: cortesías puras o documentos puros no necesitan tools web
        use_tools = not is_pure_pleasantry(user_text) and not bool(file_b64)
        active_tools = NICO_TOOLS if use_tools else None

        msg_obj, used_model, err = await call_groq_chat(
            messages=messages,
            model_chain=TEXT_MODEL_CHAIN,
            tools=active_tools,
            tool_choice="auto" if active_tools else None,
            max_tokens=900,
            temperature=0.35,
        )

        if err == "auth_error":
            return {
                "response": "La clave de Groq (GROQ_API_KEY) es inválida. Revisala en la configuración de Render.",
                "reply": "La clave de Groq (GROQ_API_KEY) es inválida. Revisala en la configuración de Render.",
                "audio": "",
                "has_pdf": False,
            }

        if not msg_obj:
            return {
                "response": "El servicio de IA está momentáneamente ocupado. Probá de nuevo en unos segundos.",
                "reply": "El servicio de IA está momentáneamente ocupado. Probá de nuevo en unos segundos.",
                "audio": "",
                "has_pdf": False,
            }

        generated_image_url = ""
        tool_calls = msg_obj.get("tool_calls") or []

        # Ejecutar herramientas solicitadas por el LLM
        if tool_calls:
            assistant_tool_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": msg_obj.get("content") or "",
                "tool_calls": tool_calls,
            }
            messages.append(assistant_tool_msg)

            for tc in tool_calls[:3]:
                tc_id = tc.get("id") or f"call_{secrets.token_hex(4)}"
                fn_info = tc.get("function") or {}
                fn_name = fn_info.get("name") or ""
                raw_args = fn_info.get("arguments") or "{}"
                try:
                    fn_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    fn_args = {}

                logger.info("Tool invocada por LLM: %s(%s)", fn_name, fn_args)

                if fn_name == "get_weather":
                    tool_result = await get_weather_data(
                        city=fn_args.get("city", ""),
                        country=fn_args.get("country", ""),
                        timeframe=fn_args.get("timeframe", "now"),
                        user_coords=user_coords,
                        fallback_location=user_location,
                    )
                elif fn_name == "web_search":
                    tool_result = await run_tavily_search(fn_args.get("query") or user_text)
                elif fn_name == "generate_image":
                    prompt_en = fn_args.get("prompt_en") or user_text
                    generated_image_url = build_pollinations_url(prompt_en)
                    summary_es = fn_args.get("summary_es") or "la imagen que pediste"
                    reply_text = f"¡Listo! Acá tenés {summary_es}.\n\n![Imagen Generada]({generated_image_url})"
                    audio_b64 = await generate_voice_male(f"¡Listo! Acá te generé {summary_es}.")
                    return {
                        "response": reply_text,
                        "reply": reply_text,
                        "image_url": generated_image_url,
                        "audio": audio_b64,
                        "has_pdf": False,
                        "model": used_model,
                    }
                else:
                    tool_result = {"error": f"Herramienta desconocida: {fn_name}"}

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": json.dumps(tool_result, ensure_ascii=False),
                    }
                )

            # Segunda pasada al LLM para redactar respuesta final natural con los datos reales
            final_msg, used_model, final_err = await call_groq_chat(
                messages=messages,
                model_chain=[used_model] + [m for m in TEXT_MODEL_CHAIN if m != used_model]
                if used_model
                else TEXT_MODEL_CHAIN,
                tools=None,
                max_tokens=900,
                temperature=0.3,
            )
            if final_msg and final_msg.get("content"):
                reply_text = strip_thinking_tags(final_msg["content"])
            else:
                logger.warning("Fallo segunda pasada post-tool (%s)", final_err)
                reply_text = "Encontré los datos, pero tuve un problema al redactar la respuesta. Probá de nuevo."
        else:
            reply_text = strip_thinking_tags(msg_obj.get("content") or "")
            if not reply_text:
                reply_text = "¿Me lo repetís? No alcancé a generar la respuesta."

        has_pdf = _should_offer_pdf(user_text, bool(file_b64))
        audio_b64 = await generate_voice_male(reply_text)

        return {
            "response": reply_text,
            "reply": reply_text,
            "audio": audio_b64,
            "has_pdf": has_pdf,
            "image_url": generated_image_url,
            "model": used_model,
        }

    except Exception as exc:
        logger.exception("Error inesperado en /api/chat: %s", exc)
        return JSONResponse(
            status_code=500,
            content={
                "response": "Hubo un error interno en el servidor. Probá de nuevo en un ratito.",
                "reply": "Hubo un error interno en el servidor. Probá de nuevo en un ratito.",
                "audio": "",
                "has_pdf": False,
            },
        )


def _should_offer_pdf(user_text: str, has_file: bool) -> bool:
    if has_file:
        return True
    norm = normalize_text(user_text)
    pdf_keywords = ("pdf", "descargar", "informe", "resumen", "resumir", "apunte", "guia de estudio", "documento")
    return any(k in norm for k in pdf_keywords)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 8000))
    logger.info("Iniciando Nico IA Backend en puerto %d", port)
    uvicorn.run(app, host="0.0.0.0", port=port)
