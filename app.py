import ast
import asyncio
import base64
import io
import json
import logging
import math
import operator
import os
import random
import re
import secrets
import time
import unicodedata
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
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
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    Preformatted,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from tavily import TavilyClient

# ==============================================================================
# LOGGING Y CONFIGURACIÓN GLOBAL (RENDER)
# ==============================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [NicoIA] %(message)s",
)
logger = logging.getLogger("nico_ia")

APP_VERSION = "3.0.0"

_groq_env = (os.getenv("GROQ_API_KEY") or "").strip()
_gemini_legacy_env = (os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = _groq_env or _gemini_legacy_env
GROQ_KEY_SOURCE = (
    "GROQ_API_KEY"
    if _groq_env
    else ("GEMINI_API_KEY_FALLBACK" if _gemini_legacy_env else "MISSING")
)

TAVILY_API_KEY = (os.getenv("TAVILY_API_KEY") or "").strip()
POLLINATIONS_API_KEY = (os.getenv("POLLINATIONS_API_KEY") or "").strip()

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
HTTP_USER_AGENT = "NicoIA/3.0 (+https://github.com/GuillermoReveron/nico-ia-backend)"

# Cadena inteligente de modelos Groq con fallback anti-caídas (HTTP 429 / deprecación):
# - Prioriza GROQ_MODEL si se configura manualmente en Render.
# - Usa modelos vigentes de producción en Groq (openai/gpt-oss-120b, qwen/qwen3.8-27b,
#   openai/gpt-oss-20b) y mantiene llama-3.3-70b-versatile / llama-3.1-8b-instant para
#   cuentas con acceso habilitado, descartando automáticamente en caché cualquier modelo
#   deprecado/inaccesible sin penalizar latencia en siguientes consultas.
_env_text_model = (os.getenv("GROQ_MODEL") or "").strip()
TEXT_MODEL_CHAIN: List[str] = list(
    dict.fromkeys(
        m
        for m in [
            _env_text_model,
            "openai/gpt-oss-120b",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
        ]
        if m
    )
)

_env_vision_model = (os.getenv("GROQ_VISION_MODEL") or "").strip()
VISION_MODEL_CHAIN: List[str] = list(
    dict.fromkeys(
        m
        for m in [
            _env_vision_model,
            "qwen/qwen3.8-27b",
            "meta-models/muse-spark-open",
            "meta-llama/llama-4-scout-17b-16e-instruct",
        ]
        if m
    )
)

# Caché en memoria de modelos permanentemente no disponibles (400/404 model_decommissioned/not_found)
UNAVAILABLE_MODELS: Set[str] = set()

# Respaldo exacto: Benito Juárez, Provincia de Buenos Aires, Argentina
DEFAULT_LOCATION_NAME = "Benito Juárez, Provincia de Buenos Aires, Argentina"
DEFAULT_LAT = -37.6761
DEFAULT_LON = -59.7997
try:
    ARG_TZ = zoneinfo.ZoneInfo("America/Argentina/Buenos_Aires")
except Exception:
    ARG_TZ = timezone(timedelta(hours=-3))

tavily_client = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None

# Cachés ligeras en memoria
PDF_CACHE: Dict[str, Tuple[float, str, bytes]] = {}
PDF_CACHE_TTL_SECONDS = 600
PDF_CACHE_MAX_ITEMS = 25

WEATHER_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
WEATHER_CACHE_TTL_SECONDS = 300

DIAG_STATE: Dict[str, Any] = {
    "started_at": datetime.now(ARG_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    "last_model_used": None,
    "last_weather_source": None,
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
    DIAG_STATE["recent_events"] = DIAG_STATE["recent_events"][-12:]
    if event.startswith("error"):
        DIAG_STATE["last_error"] = entry


# ==============================================================================
# APP FASTAPI Y MIDDLEWARES
# ==============================================================================
app = FastAPI(title="Nico IA Backend", version=APP_VERSION)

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
    record_diag_event("error_unhandled", f"{request.url.path}: {exc}")
    return JSONResponse(
        status_code=500,
        content={
            "response": "Tuve un problema interno al procesar tu pedido. Probá de nuevo en un instante.",
            "reply": "Tuve un problema interno al procesar tu pedido. Probá de nuevo en un instante.",
            "error": True,
        },
    )


# ==============================================================================
# UTILIDADES DE TEXTO, NORMALIZACIÓN, HISTORIAL Y MEMORIA INTELIGENTE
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
    "hola nico como estas",
    "como estas",
    "como andas",
    "que tal",
    "todo tranqui",
    "todo bien y vos",
}


def is_pure_pleasantry(text: str) -> bool:
    """Detecta saludos/cortesías puras que NUNCA deben disparar herramientas externas."""
    norm = normalize_text(text)
    return bool(norm and norm in PURE_PLEASANTRIES)


ERROR_PREFIXES = (
    "error de conexión",
    "error interno",
    "superé el límite",
    "tuve un problema interno",
    "falta la api key",
    "falta configurar",
    "pensando...",
    "no recibí respuesta",
    "no pude procesar la consulta",
)

MEDIA_BADGE_PREFIXES = ("📷", "🎥", "📄", "🖼️")


def strip_thinking_tags(text: str) -> str:
    """Elimina posibles bloques <think>...</think> de modelos razonadores."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def sanitize_history(
    raw_history: Any, current_user_text: str = "", max_total_chars: int = 14000
) -> List[Dict[str, str]]:
    """
    Gestión inteligente de memoria/contexto:
    - Filtra basura, base64, URLs de imágenes markdown, placeholders y mensajes de error.
    - Evita duplicación del mensaje actual.
    - Comprime turnos antiguos largos para preservar contexto sin desperdiciar tokens.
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

        content = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", content)
        content = re.sub(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=]+", "", content)
        content = strip_thinking_tags(content).strip()

        if not content or content.startswith(MEDIA_BADGE_PREFIXES):
            continue
        lower_c = content.lower()
        if any(lower_c.startswith(p) for p in ERROR_PREFIXES):
            continue

        clean_messages.append({"role": role, "content": content})

    if (
        clean_messages
        and current_user_text
        and clean_messages[-1]["role"] == "user"
        and clean_messages[-1]["content"].strip() == current_user_text.strip()
    ):
        clean_messages.pop()

    # Conservar hasta los últimos 20 turnos y ajustar presupuesto total de caracteres
    recent = clean_messages[-20:]
    result_reversed: List[Dict[str, str]] = []
    used_chars = 0
    for idx, msg in enumerate(reversed(recent)):
        # Los últimos 6 turnos conservan mayor detalle; los más antiguos se compactan si son largos
        per_msg_cap = 2400 if idx < 6 else 900
        text = msg["content"]
        if len(text) > per_msg_cap:
            text = text[:per_msg_cap].rsplit(" ", 1)[0] + "…"
        if used_chars + len(text) > max_total_chars and result_reversed:
            break
        used_chars += len(text)
        result_reversed.append({"role": msg["role"], "content": text})

    result_reversed.reverse()
    return result_reversed


def is_deep_request(user_text: str, has_docs: bool) -> bool:
    """Detecta si el usuario pide un desarrollo extenso (proyecto, guía, código, análisis de PDFs)."""
    if has_docs:
        return True
    norm = normalize_text(user_text)
    deep_keywords = (
        "proyecto",
        "completo",
        "detallado",
        "guia",
        "resumen",
        "resumir",
        "informe",
        "comparar",
        "compara",
        "estudiar",
        "plan de",
        "explicame en detalle",
        "paso a paso",
        "codigo",
        "programa",
        "script",
        "tabla",
        "pdf",
        "ensayo",
        "propuesta",
    )
    return len(norm) > 120 or any(k in norm for k in deep_keywords)


# ==============================================================================
# VOZ INTELIGENTE (EDGE-TTS ARGENTINA - es-AR-TomasNeural, +10%)
# ==============================================================================
def clean_text_for_tts(text: str, smart_summarize: bool = True) -> str:
    """
    Limpia Markdown/código/tablas y, si la respuesta es muy larga (un proyecto o guía),
    condensa automáticamente la locución a una introducción ágil para no trabar el audio.
    """
    if not text:
        return ""
    t = strip_thinking_tags(text)
    # Quitar bloques de código y tablas extensas de la lectura en voz alta
    has_code = "```" in t
    has_table = bool(re.search(r"^\s*\|.+\|\s*$", t, flags=re.MULTILINE))
    t = re.sub(r"```[\s\S]*?```", " ", t)
    t = re.sub(r"^\s*\|.*\|\s*$", " ", t, flags=re.MULTILINE)
    t = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = t.replace("°C", " grados").replace("ºC", " grados").replace("°", " grados")
    t = re.sub(r"[*_#~>|]", " ", t)
    t = re.sub(r"[\U00010000-\U0010ffff]", "", t)
    t = re.sub(r"\s+", " ", t).strip()

    if not t:
        if has_code or has_table:
            return "Te dejé el resultado estructurado en pantalla para que lo revises o copies."
        return ""

    # Voz inteligente: si la respuesta es extensa (> 460 caracteres), lee un resumen introductorio ágil
    if smart_summarize and len(t) > 460:
        sentences = re.split(r"(?<=[.!?])\s+", t)
        intro_parts: List[str] = []
        acc = 0
        for s in sentences:
            if not s.strip():
                continue
            if acc + len(s) > 340 and intro_parts:
                break
            intro_parts.append(s.strip())
            acc += len(s)
            if len(intro_parts) >= 3:
                break
        intro = " ".join(intro_parts) if intro_parts else t[:320].rsplit(" ", 1)[0] + "."
        if not intro.endswith((".", "!", "?")):
            intro += "."
        return f"{intro} Te dejé el desarrollo completo en pantalla para que lo leas o descargues en PDF."

    return t[:1000]


async def generate_voice_male(text: str, smart_summarize: bool = True) -> str:
    """Genera audio MP3 en Base64 con es-AR-TomasNeural (+10%). Nunca rompe la respuesta si falla."""
    clean_text = clean_text_for_tts(text, smart_summarize=smart_summarize)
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
        logger.warning("TTS falló o excedió timeout (se devuelve solo texto): %s", exc)
        return ""


# ==============================================================================
# PROCESAMIENTO DE IMÁGENES Y MÚLTIPLES DOCUMENTOS (PDF, DOCX, TXT)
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
            img.save(out, format="JPEG", quality=84, optimize=True)
            encoded = base64.b64encode(out.getvalue()).decode("utf-8")
            return f"data:image/jpeg;base64,{encoded}"
    except Exception as exc:
        logger.warning("No se pudo normalizar la imagen adjunta: %s", exc)
        return None


def extract_document_details(file_b64: str, filename: str) -> Dict[str, Any]:
    """Extrae texto completo y metadatos (páginas, palabras) de PDF, DOCX o texto plano."""
    try:
        payload = file_b64.split(",", 1)[1] if "," in file_b64 else file_b64
        file_bytes = base64.b64decode(payload)
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        parts: List[str] = []
        page_count = 1

        if ext == "pdf":
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
            page_count = len(reader.pages)
            for idx, page in enumerate(reader.pages):
                txt = (page.extract_text() or "").strip()
                if txt:
                    parts.append(f"--- Página {idx + 1} ---\n{txt}")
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
            page_count = max(1, len(parts) // 25 + 1)
        else:
            try:
                text_raw = file_bytes.decode("utf-8")
            except UnicodeDecodeError:
                text_raw = file_bytes.decode("latin-1", errors="ignore")
            parts.append(text_raw)

        full_text = "\n".join(parts).strip()
        # Límite generoso por archivo (28.000 chars) para trabajar con varios PDFs juntos
        truncated = len(full_text) > 28000
        kept_text = full_text[:28000]
        return {
            "filename": filename,
            "page_count": page_count,
            "char_count": len(full_text),
            "word_count": len(full_text.split()),
            "truncated": truncated,
            "text": kept_text,
            "ok": bool(kept_text),
        }
    except Exception as exc:
        logger.error("Error extrayendo texto de %s: %s", filename, exc)
        return {
            "filename": filename,
            "page_count": 0,
            "char_count": 0,
            "word_count": 0,
            "truncated": False,
            "text": "",
            "ok": False,
            "error": str(exc),
        }


def extract_text_from_file_b64(file_b64: str, filename: str) -> str:
    """Wrapper retrocompatible para extracción simple de texto."""
    return extract_document_details(file_b64, filename)["text"]


def build_documents_context(docs: List[Dict[str, Any]], max_total_chars: int = 58000) -> str:
    """Construye un bloque estructurado con todos los documentos activos en la conversación."""
    if not docs:
        return ""
    blocks: List[str] = []
    remaining = max_total_chars
    per_doc_limit = max(6000, max_total_chars // max(1, len(docs)))

    for idx, doc in enumerate(docs, start=1):
        fname = (doc.get("filename") or f"documento_{idx}").strip()
        txt = (doc.get("text") or "").strip()
        if not txt:
            blocks.append(
                f"### Archivo {idx}: {fname}\n"
                "(No se pudo extraer texto; puede ser un PDF escaneado como imagen. "
                "El usuario puede sacarle una foto para analizarlo con visión.)"
            )
            continue
        take = min(len(txt), per_doc_limit, remaining)
        if take <= 0:
            break
        snippet = txt[:take]
        remaining -= len(snippet)
        pages_note = f" ({doc['page_count']} pág.)" if doc.get("page_count") else ""
        blocks.append(f"### Archivo {idx}: {fname}{pages_note}\n{snippet}")

    if not blocks:
        return ""
    return (
        "\n\n[DOCUMENTOS ACTIVOS EN ESTA CONVERSACIÓN — USALOS COMO FUENTE PRINCIPAL]\n"
        + "\n\n".join(blocks)
    )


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
            f"?width=1024&height=1024&seed={seed}&nologo=true&key={urllib.parse.quote(POLLINATIONS_API_KEY, safe='')}"
        )
    return (
        f"https://image.pollinations.ai/prompt/{encoded}"
        f"?width=768&height=768&nologo=true&enhance=true&seed={seed}"
    )


# ==============================================================================
# CALCULADORA CIENTÍFICA SEGURA (HERRAMIENTA DE VALOR AGREGADO)
# ==============================================================================
_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_SAFE_FUNCS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sqrt": math.sqrt,
    "pow": pow,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
    "ceil": math.ceil,
    "floor": math.floor,
}
_SAFE_CONSTS = {"pi": math.pi, "e": math.e}


def safe_calculate_math(expression: str) -> Dict[str, Any]:
    """Evalúa expresiones matemáticas de forma 100% segura usando AST."""
    expr = (expression or "").strip().replace("^", "**").replace(",", ".")
    if not expr or len(expr) > 200:
        return {"error": "Expresión inválida o demasiado larga."}

    def _eval(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name) and node.id in _SAFE_CONSTS:
            return _SAFE_CONSTS[node.id]
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return _SAFE_UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("Exponente demasiado grande")
            return _SAFE_BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
            args = [_eval(a) for a in node.args]
            return _SAFE_FUNCS[node.func.id](*args)
        raise ValueError("Operación no permitida")

    try:
        tree = ast.parse(expr, mode="eval")
        result = _eval(tree.body)
        if isinstance(result, float):
            result = round(result, 6)
        return {"expression": expression, "result": result}
    except Exception as exc:
        return {"error": f"No pude calcular '{expression}': {exc}"}


# ==============================================================================
# CLIMA REAL Y EXACTO (OPEN-METEO -> MET NORWAY -> WTTR.IN | NUNCA TAVILY)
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

MET_NO_SYMBOL_ES = {
    "clearsky": "despejado",
    "fair": "mayormente despejado",
    "partlycloudy": "parcialmente nublado",
    "cloudy": "nublado",
    "fog": "con niebla",
    "lightrain": "lluvia débil",
    "rain": "lluvia",
    "heavyrain": "lluvia fuerte",
    "lightrainshowers": "chaparrones débiles",
    "rainshowers": "chaparrones",
    "heavyrainshowers": "chaparrones fuertes",
    "lightrainandthunder": "lluvia y tormenta eléctrica",
    "rainandthunder": "tormenta eléctrica con lluvia",
    "heavyrainandthunder": "tormenta fuerte",
    "snow": "nieve",
    "lightsnow": "nevada débil",
    "sleet": "aguanieve",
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


def _met_symbol_to_es(symbol_code: str) -> str:
    if not symbol_code:
        return "variable"
    base = symbol_code.split("_")[0].lower()
    if base in MET_NO_SYMBOL_ES:
        return MET_NO_SYMBOL_ES[base]
    if "thunder" in base:
        return "tormenta eléctrica"
    if "rain" in base:
        return "lluvia"
    if "cloud" in base:
        return "nublado"
    if "clear" in base or "fair" in base:
        return "despejado"
    return "variable"


async def geocode_city_open_meteo(
    client: httpx.AsyncClient, city: str, country_hint: str = ""
) -> Optional[Dict[str, Any]]:
    """Resuelve coordenadas de cualquier ciudad priorizando Argentina (Open-Meteo + respaldo Nominatim)."""
    clean_city = re.sub(r"[¿?¡!.,]+", "", (city or "").strip())
    if not clean_city:
        return None

    target_cc = COUNTRY_ALIASES.get(normalize_text(country_hint), "")

    if "," in city and not target_cc:
        parts = [p.strip() for p in city.split(",") if p.strip()]
        clean_city = parts[0]
        for p in parts[1:]:
            cc = COUNTRY_ALIASES.get(normalize_text(p), "")
            if cc:
                target_cc = cc
                break

    # 1) Open-Meteo Geocoding API (primario)
    try:
        resp = await client.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": clean_city, "count": 10, "language": "es", "format": "json"},
        )
        if resp.status_code == 200:
            results = resp.json().get("results") or []
            if results:
                if target_cc:
                    filtered = [r for r in results if (r.get("country_code") or "").upper() == target_cc]
                    if filtered:
                        return max(filtered, key=lambda r: r.get("population") or 0)

                ar_matches = [r for r in results if (r.get("country_code") or "").upper() == "AR"]
                if ar_matches:
                    norm_target = normalize_text(clean_city)
                    exact_ar = [r for r in ar_matches if normalize_text(r.get("name", "")) == norm_target]
                    pool = exact_ar or ar_matches
                    ba_matches = [r for r in pool if "buenos aires" in normalize_text(r.get("admin1", ""))]
                    if ba_matches and norm_target in (
                        "benito juarez",
                        "las flores",
                        "tres arroyos",
                        "la plata",
                        "necochea",
                        "tandil",
                        "azul",
                        "olavarria",
                        "bahia blanca",
                        "mar del plata",
                        "gonzales chaves",
                        "coronel pringles",
                        "laprida",
                    ):
                        return max(ba_matches, key=lambda r: r.get("population") or 0)
                    return max(pool, key=lambda r: r.get("population") or 0)

                return max(results, key=lambda r: r.get("population") or 0)
    except Exception as exc:
        logger.warning("Open-Meteo geocoding falló para '%s': %s", clean_city, exc)

    # 2) Fallback Nominatim (OpenStreetMap)
    try:
        nom_params: Dict[str, Any] = {"q": clean_city, "format": "json", "limit": 5, "addressdetails": 1}
        if target_cc:
            nom_params["countrycodes"] = target_cc.lower()
        else:
            nom_params["countrycodes"] = "ar"
        nom = await client.get("https://nominatim.openstreetmap.org/search", params=nom_params)
        items = nom.json() if nom.status_code == 200 else []
        if not items and not target_cc:
            nom_params.pop("countrycodes", None)
            nom = await client.get("https://nominatim.openstreetmap.org/search", params=nom_params)
            items = nom.json() if nom.status_code == 200 else []
        if items:
            top = items[0]
            addr = top.get("address") or {}
            return {
                "name": addr.get("city") or addr.get("town") or addr.get("village") or clean_city,
                "admin1": addr.get("state") or "",
                "country": addr.get("country") or "",
                "country_code": (addr.get("country_code") or "").upper(),
                "latitude": float(top["lat"]),
                "longitude": float(top["lon"]),
            }
    except Exception as exc:
        logger.warning("Nominatim geocoding falló para '%s': %s", clean_city, exc)

    return None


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


async def _fetch_open_meteo_forecast(
    client: httpx.AsyncClient, lat: float, lon: float, resolved_label: str, timeframe: str
) -> Optional[Dict[str, Any]]:
    """Proveedor primario: Open-Meteo (exacto en °C y km/h)."""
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
        if fc_resp.status_code != 200:
            logger.warning("Open-Meteo HTTP %s para %s: %s", fc_resp.status_code, resolved_label, fc_resp.text[:160])
            return None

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

        return {
            "source": "Open-Meteo (tiempo real)",
            "ubicacion": resolved_label,
            "coordenadas": {"lat": round(lat, 4), "lon": round(lon, 4)},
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
        logger.warning("Open-Meteo falló para %s: %s", resolved_label, exc)
        return None


async def _fetch_met_norway_forecast(
    client: httpx.AsyncClient, lat: float, lon: float, resolved_label: str, timeframe: str
) -> Optional[Dict[str, Any]]:
    """
    Respaldo meteorológico oficial en tiempo real (MET Norway) si Open-Meteo devuelve 429
    en las IPs compartidas de Render. 100% numérico en °C, sin artículos viejos de Tavily.
    """
    try:
        resp = await client.get(
            "https://api.met.no/weatherapi/locationforecast/2.0/compact",
            params={"lat": round(lat, 4), "lon": round(lon, 4)},
            timeout=9.0,
        )
        if resp.status_code != 200:
            logger.warning("MET Norway HTTP %s para %s", resp.status_code, resolved_label)
            return None

        timeseries = (resp.json().get("properties") or {}).get("timeseries") or []
        if not timeseries:
            return None

        first = timeseries[0]
        instant = (first.get("data") or {}).get("instant", {}).get("details", {})
        next_1h = (first.get("data") or {}).get("next_1_hours") or (first.get("data") or {}).get("next_6_hours") or {}
        sym_now = (next_1h.get("summary") or {}).get("symbol_code") or ""
        precip_now = (next_1h.get("details") or {}).get("precipitation_amount", 0.0)
        wind_ms = float(instant.get("wind_speed") or 0.0)

        # Agrupar por fecha local (Argentina / aproximación por longitud) para calcular min/max diarios exactos
        tz_offset_hours = round(lon / 15.0)
        local_tz = ARG_TZ if (-74 <= lon <= -53 and -56 <= lat <= -21) else timezone(timedelta(hours=tz_offset_hours))

        daily_buckets: Dict[str, Dict[str, Any]] = {}
        for entry in timeseries[:80]:
            ts_str = entry.get("time") or ""
            try:
                dt_utc = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                dt_local = dt_utc.astimezone(local_tz)
            except Exception:
                continue
            date_key = dt_local.strftime("%Y-%m-%d")
            det = (entry.get("data") or {}).get("instant", {}).get("details", {})
            temp = det.get("air_temperature")
            n6 = (entry.get("data") or {}).get("next_6_hours") or (entry.get("data") or {}).get("next_1_hours") or {}
            rain_mm = float((n6.get("details") or {}).get("precipitation_amount") or 0.0)
            sym = (n6.get("summary") or {}).get("symbol_code") or ""

            bucket = daily_buckets.setdefault(
                date_key, {"temps": [], "rain_mm": 0.0, "symbols": []}
            )
            if temp is not None:
                bucket["temps"].append(float(temp))
            bucket["rain_mm"] += rain_mm
            if sym:
                bucket["symbols"].append(sym)

        days_summary = []
        for idx, (date_key, b) in enumerate(sorted(daily_buckets.items())[:3]):
            if not b["temps"]:
                continue
            day_label = ["Hoy", "Mañana", "Pasado mañana"][idx]
            dominant_sym = b["symbols"][len(b["symbols"]) // 2] if b["symbols"] else sym_now
            days_summary.append(
                {
                    "dia": day_label,
                    "fecha": date_key,
                    "estado": _met_symbol_to_es(dominant_sym),
                    "min_c": round(min(b["temps"]), 1),
                    "max_c": round(max(b["temps"]), 1),
                    "lluvia_estimada_mm": round(b["rain_mm"], 1),
                }
            )

        return {
            "source": "MET Norway (tiempo real)",
            "ubicacion": resolved_label,
            "coordenadas": {"lat": round(lat, 4), "lon": round(lon, 4)},
            "timeframe_pedido": timeframe,
            "unidad": "°C",
            "actual": {
                "temperatura_c": instant.get("air_temperature"),
                "humedad_pct": instant.get("relative_humidity"),
                "viento_kmh": round(wind_ms * 3.6, 1),
                "precipitacion_mm": precip_now,
                "estado": _met_symbol_to_es(sym_now),
            },
            "pronostico": days_summary,
        }
    except Exception as exc:
        logger.warning("MET Norway falló para %s: %s", resolved_label, exc)
        return None


async def _fetch_wttr_forecast(
    client: httpx.AsyncClient, lat: float, lon: float, resolved_label: str, timeframe: str
) -> Optional[Dict[str, Any]]:
    """Último respaldo meteorológico por coordenadas exactas (wttr.in JSON)."""
    try:
        resp = await client.get(f"https://wttr.in/{lat:.4f},{lon:.4f}?format=j1", timeout=8.0)
        if resp.status_code != 200:
            return None
        data = resp.json()
        cur = (data.get("current_condition") or [{}])[0]
        weather_days = data.get("weather") or []
        days_summary = []
        for i, d in enumerate(weather_days[:3]):
            days_summary.append(
                {
                    "dia": ["Hoy", "Mañana", "Pasado mañana"][i],
                    "fecha": d.get("date"),
                    "min_c": float(d.get("mintempC")) if d.get("mintempC") is not None else None,
                    "max_c": float(d.get("maxtempC")) if d.get("maxtempC") is not None else None,
                }
            )
        return {
            "source": "wttr.in (tiempo real)",
            "ubicacion": resolved_label,
            "coordenadas": {"lat": round(lat, 4), "lon": round(lon, 4)},
            "timeframe_pedido": timeframe,
            "unidad": "°C",
            "actual": {
                "temperatura_c": float(cur.get("temp_C")) if cur.get("temp_C") is not None else None,
                "sensacion_termica_c": float(cur.get("FeelsLikeC")) if cur.get("FeelsLikeC") is not None else None,
                "humedad_pct": float(cur.get("humidity")) if cur.get("humidity") is not None else None,
                "viento_kmh": float(cur.get("windspeedKmph")) if cur.get("windspeedKmph") is not None else None,
            },
            "pronostico": days_summary,
        }
    except Exception as exc:
        logger.warning("wttr.in falló para %s: %s", resolved_label, exc)
        return None


async def get_weather_data(
    city: str = "",
    country: str = "",
    timeframe: str = "now",
    user_coords: Optional[Dict[str, float]] = None,
    fallback_location: str = DEFAULT_LOCATION_NAME,
) -> Dict[str, Any]:
    """
    Obtiene clima REAL y EXACTO en °C usando exclusivamente APIs meteorológicas numéricas:
    1) Open-Meteo (primario)
    2) MET Norway (respaldo automático ante HTTP 429 en IPs compartidas de Render)
    3) wttr.in por coordenadas exactas
    NUNCA usa Tavily para evitar resultados viejos o confusión con Benito Juárez de México.
    """
    city = (city or "").strip()
    country = (country or "").strip()

    async with httpx.AsyncClient(timeout=9.0, headers={"User-Agent": HTTP_USER_AGENT}) as client:
        lat: Optional[float] = None
        lon: Optional[float] = None
        resolved_label = ""

        # Caso 1: El usuario nombró una ciudad explícita
        if city:
            norm_city = normalize_text(city)
            norm_country = normalize_text(country)
            # Atajo exacto para Benito Juárez sin país extranjero -> Buenos Aires, Argentina
            if norm_city == "benito juarez" and (not norm_country or "argentina" in norm_country):
                lat = DEFAULT_LAT
                lon = DEFAULT_LON
                resolved_label = DEFAULT_LOCATION_NAME
            else:
                geo = await geocode_city_open_meteo(client, city, country)
                if geo:
                    lat = float(geo["latitude"])
                    lon = float(geo["longitude"])
                    label_parts = [geo.get("name"), geo.get("admin1"), geo.get("country")]
                    resolved_label = ", ".join(p for p in label_parts if p)
        # Caso 2: Clima local (GPS real o respaldo exacto Benito Juárez, Buenos Aires, Argentina)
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
                if fallback_location and "benito" not in normalize_text(fallback_location) and "gps" not in normalize_text(fallback_location):
                    geo = await geocode_city_open_meteo(client, fallback_location.split(",")[0])
                    if geo:
                        lat = float(geo["latitude"])
                        lon = float(geo["longitude"])
                        label_parts = [geo.get("name"), geo.get("admin1"), geo.get("country")]
                        resolved_label = ", ".join(p for p in label_parts if p)

                if lat is None or lon is None:
                    lat = DEFAULT_LAT
                    lon = DEFAULT_LON
                    resolved_label = DEFAULT_LOCATION_NAME

        if lat is None or lon is None:
            return {
                "error": f"No encontré las coordenadas de '{city}'. Verificá el nombre de la ciudad o agregá la provincia/país."
            }

        # Verificar caché de 5 minutos por coordenadas redondeadas
        cache_key = f"{lat:.2f},{lon:.2f}"
        cached = WEATHER_CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < WEATHER_CACHE_TTL_SECONDS:
            result = dict(cached[1])
            result["ubicacion"] = resolved_label
            result["timeframe_pedido"] = timeframe
            return result

        # Cadena estricta de APIs meteorológicas reales (SIN Tavily)
        for fetcher in (_fetch_open_meteo_forecast, _fetch_met_norway_forecast, _fetch_wttr_forecast):
            weather = await fetcher(client, lat, lon, resolved_label, timeframe)
            if weather:
                WEATHER_CACHE[cache_key] = (time.time(), weather)
                DIAG_STATE["last_weather_source"] = weather["source"]
                record_diag_event("weather_ok", f"{weather['source']} -> {resolved_label}")
                logger.info("Clima OK (%s) para %s", weather["source"], resolved_label)
                return weather

    record_diag_event("error_weather", f"Sin datos para {resolved_label or city}")
    return {
        "error": f"Los servidores meteorológicos no respondieron para '{resolved_label or city}'. Probá de nuevo en un instante."
    }


# ==============================================================================
# BÚSQUEDA WEB INTELIGENTE (TAVILY — SOLO NOTICIAS, PRECIOS, DÓLAR, DEPORTES)
# ==============================================================================
async def run_tavily_search(query: str) -> Dict[str, Any]:
    """Ejecuta búsqueda web en tiempo real con Tavily inyectando contexto temporal actual."""
    if not tavily_client:
        return {"error": "La búsqueda web no está configurada (falta TAVILY_API_KEY)."}
    try:
        now_arg = datetime.now(ARG_TZ)
        clean_q = (query or "").strip()
        if str(now_arg.year) not in clean_q and any(
            w in normalize_text(clean_q) for w in ("hoy", "actual", "noticias", "dolar", "precio", "resultado", "gano")
        ):
            clean_q = f"{clean_q} {now_arg.strftime('%B %Y')}"

        logger.info("Tavily search ejecutada: %s", clean_q)
        res = await asyncio.to_thread(
            tavily_client.search,
            query=clean_q,
            max_results=4,
            search_depth="basic",
        )
        items = [
            {
                "titulo": r.get("title", ""),
                "url": r.get("url", ""),
                "contenido": (r.get("content") or "")[:480],
            }
            for r in (res.get("results") or [])
        ]
        if not items:
            return {"resultados": [], "aviso": "No se encontraron resultados recientes."}
        return {"query": clean_q, "fecha_consulta": now_arg.strftime("%d/%m/%Y"), "resultados": items}
    except Exception as exc:
        logger.warning("Error en Tavily search '%s': %s", query, exc)
        return {"error": f"Error al consultar internet: {exc}"}


# ==============================================================================
# GROQ CLIENT CON FUNCTION CALLING NATIVO Y FALLBACK ANTI-CAÍDAS
# ==============================================================================
NICO_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Consulta el clima real y pronóstico exacto en grados Celsius (°C) para cualquier ciudad "
                "(incluyendo nombres compuestos como 'Benito Juárez', 'Las Flores', 'Tres Arroyos', 'La Plata', "
                "'Necochea', 'Mar del Plata') o para la ubicación GPS actual del usuario. "
                "USALA SIEMPRE que el usuario pregunte por clima, temperatura, lluvia, viento o pronóstico. "
                "NUNCA uses web_search para clima."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": (
                            "Nombre exacto de la ciudad pedida (ej. 'Benito Juárez', 'Las Flores', 'Tres Arroyos'). "
                            "Dejar vacío si pregunta por el clima local sin nombrar otra ciudad."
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
                "Busca información actualizada en tiempo real en internet: noticias recientes, cotización "
                "del dólar blue/oficial/MEP, resultados deportivos, precios actuales, eventos recientes o "
                "datos actuales. NUNCA la uses para clima (usá get_weather), ni para saludos, agradecimientos, "
                "cortesías, cálculos matemáticos ni conocimiento general atemporal."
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
                "Genera una imagen, foto, ilustración, logo o dibujo nuevo con IA. "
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
    {
        "type": "function",
        "function": {
            "name": "calculate_math",
            "description": (
                "Calculadora matemática exacta para operaciones aritméticas, porcentajes, presupuestos, "
                "potencias, raíces y trigonometría. Usala cuando necesites precisión numérica exacta."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Expresión matemática válida, ej. '(1540 * 12) * 1.21' o 'sqrt(144) + 25'.",
                    }
                },
                "required": ["expression"],
            },
        },
    },
]


def build_groq_payload(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[str] = None,
    max_tokens: int = 1000,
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
        payload["max_completion_tokens"] = max(max_tokens + 600, 1600)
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
    max_tokens: int = 1000,
    temperature: float = 0.35,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """
    Llama a Groq con fallback automático anti-caídas (429 / 5xx / modelos deprecados).
    """
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    last_error = "Sin respuesta de Groq"
    candidates = [m for m in model_chain if m not in UNAVAILABLE_MODELS] or list(model_chain)

    async with httpx.AsyncClient(timeout=35.0) as client:
        for model in candidates:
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

            # Si el modelo fue deprecado o no existe en este plan, excluirlo de intentos futuros
            if resp.status_code in (400, 404) and any(
                k in body_text.lower()
                for k in ("model_decommissioned", "model_not_found", "does not exist", "has been decommissioned")
            ):
                UNAVAILABLE_MODELS.add(model)
                continue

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
# GENERADOR DE PDF PROFESIONAL (HEADINGS, TABLAS, CÓDIGO, VIÑETAS, UTF-8)
# ==============================================================================
def _sanitize_pdf_text(text: str) -> str:
    """Conserva acentos españoles y signos (°C, ¿¡ñ) eliminando emojis fuera de Latin-1."""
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
    """Convierte **negrita** y `código` a etiquetas seguras para ReportLab Paragraph."""
    escaped = xml_escape(_sanitize_pdf_text(line))
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`(.+?)`", r"<font name='Courier'>\1</font>", escaped)
    return escaped


def create_pdf_binary(text_content: str, title: str = "Informe y Proyecto - Nico IA") -> bytes:
    """Genera un PDF multipágina con soporte para títulos, tablas Markdown, código y listas."""
    buffer = io.BytesIO()
    now_str = datetime.now(ARG_TZ).strftime("%d/%m/%Y %H:%M hs (Argentina)")

    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=1.8 * cm,
        rightMargin=1.8 * cm,
        topMargin=1.9 * cm,
        bottomMargin=1.9 * cm,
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
        fontSize=10,
        leading=14.5,
        textColor=colors.HexColor("#1e293b"),
        spaceAfter=5,
    )
    bullet_style = ParagraphStyle(
        "NicoBullet",
        parent=body_style,
        leftIndent=14,
        firstLineIndent=-8,
        spaceAfter=3.5,
    )
    code_style = ParagraphStyle(
        "NicoCode",
        parent=styles["Code"],
        fontName="Courier",
        fontSize=8.5,
        leading=11.5,
        textColor=colors.HexColor("#0f172a"),
        backColor=colors.HexColor("#f1f5f9"),
        leftIndent=8,
        rightIndent=8,
        spaceBefore=4,
        spaceAfter=6,
    )
    cell_style = ParagraphStyle(
        "NicoCell",
        parent=body_style,
        fontSize=8.8,
        leading=11.5,
        spaceAfter=0,
    )

    story: List[Any] = [
        Paragraph(_inline_markdown_to_rl(title), title_style),
        Paragraph(f"Generado por Nico IA el {now_str}", meta_style),
        HRFlowable(width="100%", thickness=1, color=colors.HexColor("#38bdf8"), spaceAfter=12),
    ]

    clean_md = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text_content or "Sin contenido.")
    lines = clean_md.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        line = raw_line.strip()

        # Bloques de código ```
        if line.startswith("```"):
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(_sanitize_pdf_text(lines[i]))
                i += 1
            i += 1
            if code_lines:
                story.append(Preformatted("\n".join(code_lines), code_style))
            continue

        # Tablas Markdown (| col1 | col2 |)
        if line.startswith("|") and line.endswith("|"):
            table_rows: List[List[Any]] = []
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                row_str = lines[i].strip().strip("|")
                cells = [c.strip() for c in row_str.split("|")]
                # Saltar línea separadora |---|---|
                if all(re.match(r"^:?-{2,}:?$", c) for c in cells if c):
                    i += 1
                    continue
                table_rows.append([Paragraph(_inline_markdown_to_rl(c), cell_style) for c in cells])
                i += 1

            if table_rows:
                max_cols = max(len(r) for r in table_rows)
                for r in table_rows:
                    while len(r) < max_cols:
                        r.append(Paragraph("", cell_style))
                col_w = (A4[0] - 3.6 * cm) / max(1, max_cols)
                tbl = Table(table_rows, colWidths=[col_w] * max_cols, repeatRows=1)
                tbl.setStyle(
                    TableStyle(
                        [
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e0f2fe")),
                            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("PADDING", (0, 0), (-1, -1), 5),
                        ]
                    )
                )
                story.append(Spacer(1, 4))
                story.append(tbl)
                story.append(Spacer(1, 8))
            continue

        if not line:
            story.append(Spacer(1, 4))
        elif line.startswith("### ") or line.startswith("## ") or line.startswith("# "):
            heading_txt = line.lstrip("#").strip()
            story.append(Paragraph(_inline_markdown_to_rl(heading_txt), h2_style))
        elif re.match(r"^[-*•]\s+", line):
            bullet_txt = re.sub(r"^[-*•]\s+", "", line)
            story.append(Paragraph(f"- {_inline_markdown_to_rl(bullet_txt)}", bullet_style))
        else:
            story.append(Paragraph(_inline_markdown_to_rl(line), body_style))
        i += 1

    def _draw_footer(canvas_obj, doc_obj):
        canvas_obj.saveState()
        canvas_obj.setFont("Helvetica", 8)
        canvas_obj.setFillColor(colors.HexColor("#94a3b8"))
        canvas_obj.drawString(1.8 * cm, 1.0 * cm, "Nico IA - Asistente Multimodal")
        canvas_obj.drawRightString(A4[0] - 1.8 * cm, 1.0 * cm, f"Página {doc_obj.page}")
        canvas_obj.restoreState()

    doc.build(story, onFirstPage=_draw_footer, onLaterPages=_draw_footer)
    return buffer.getvalue()


def _store_pdf_in_cache(filename: str, pdf_bytes: bytes) -> str:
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
    return HTMLResponse("<h1>Servidor Nico IA v3 activo</h1>")


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": "nico-ia-backend",
        "version": APP_VERSION,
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
        "version": APP_VERSION,
        "groq_configured": bool(GROQ_API_KEY),
        "groq_key_source": GROQ_KEY_SOURCE,
        "tavily_configured": bool(TAVILY_API_KEY),
        "text_models": TEXT_MODEL_CHAIN,
        "vision_models": VISION_MODEL_CHAIN,
        "unavailable_models": sorted(UNAVAILABLE_MODELS),
        "started_at": DIAG_STATE["started_at"],
        "last_model_used": DIAG_STATE["last_model_used"],
        "last_weather_source": DIAG_STATE["last_weather_source"],
        "last_error": DIAG_STATE["last_error"],
        "recent_events": DIAG_STATE["recent_events"],
    }


@app.post("/api/extract-documents")
async def extract_documents_endpoint(request: Request):
    """Extrae texto de uno o varios documentos (PDF, DOCX, TXT) para mantenerlos en el chat."""
    try:
        data = await request.json()
        raw_files = data.get("files") or []
        if not raw_files and data.get("file_b64"):
            raw_files = [{"filename": data.get("filename") or "documento", "file_b64": data.get("file_b64")}]

        extracted_docs = []
        for f in raw_files[:8]:
            fname = (f.get("filename") or "documento").strip()
            fb64 = f.get("file_b64") or ""
            if not fb64:
                continue
            info = await asyncio.to_thread(extract_document_details, fb64, fname)
            extracted_docs.append(info)

        return {"documents": extracted_docs, "count": len(extracted_docs)}
    except Exception as exc:
        logger.exception("Error en /api/extract-documents: %s", exc)
        return JSONResponse({"error": "No se pudieron leer los documentos."}, status_code=500)


@app.post("/api/tts")
async def tts_on_demand_endpoint(request: Request):
    """Genera audio bajo demanda (útil para escuchar cualquier respuesta o en modo lectura)."""
    try:
        data = await request.json()
        text = (data.get("text") or "").strip()
        audio_b64 = await generate_voice_male(text, smart_summarize=True)
        return {"audio": audio_b64}
    except Exception as exc:
        logger.warning("Error en /api/tts: %s", exc)
        return {"audio": ""}


@app.post("/api/download-pdf")
async def download_pdf_endpoint(request: Request):
    try:
        data = await request.json()
        content = (data.get("content") or "Sin contenido.").strip()
        title = (data.get("title") or "Informe y Proyecto - Nico IA").strip()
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
        user_coords = data.get("coords")
        history_from_client = data.get("history") or []
        voice_enabled = data.get("voice_enabled", True) is not False

        # Imágenes (foto única de cámara/galería o hasta 3 fotogramas de video)
        single_image = data.get("image") or ""
        multi_images = data.get("images") or []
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

        # Documentos: acepta lista persistente `documents` (ya extraídos) + archivos nuevos (`files` o `file_b64`)
        session_docs: List[Dict[str, Any]] = []
        if isinstance(data.get("documents"), list):
            for d in data["documents"][:8]:
                if isinstance(d, dict) and d.get("filename"):
                    session_docs.append(d)

        incoming_raw_files = data.get("files") if isinstance(data.get("files"), list) else []
        if data.get("file_b64"):
            incoming_raw_files = list(incoming_raw_files) + [
                {"filename": data.get("filename") or "documento", "file_b64": data.get("file_b64")}
            ]
        for rf in incoming_raw_files[:8]:
            if isinstance(rf, dict) and rf.get("file_b64"):
                extracted = await asyncio.to_thread(
                    extract_document_details, rf["file_b64"], rf.get("filename") or "documento"
                )
                session_docs.append(extracted)

        if not user_text and not normalized_images and not session_docs:
            return {
                "response": "No recibí texto, foto ni archivo para analizar.",
                "reply": "No recibí texto, foto ni archivo para analizar.",
                "audio": "",
                "has_pdf": False,
            }

        # Fecha y hora exacta de Argentina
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

        documents_context = build_documents_context(session_docs)
        deep_mode = is_deep_request(user_text, bool(session_docs))
        max_out_tokens = 2400 if deep_mode else 950

        system_prompt = (
            "Sos Nico IA, un asistente multimodal argentino de última generación (al nivel de Gemini), cercano, claro y muy capaz.\n"
            f"Fecha y hora actual exacta en Argentina: {current_time_str}.\n"
            f"Ubicación de referencia del usuario: {user_location}.\n\n"
            "REGLAS CLAVE:\n"
            "1. Español argentino natural (vos/tenés/podés/acá), SIN usar jamás la palabra 'che' ni muletillas repetitivas.\n"
            "2. Adaptá el largo de tu respuesta: en charlas casuales sé breve y ágil; cuando te pidan un proyecto completo, guía de estudio, comparación de PDFs, informe o código, entregá un desarrollo profundo y bien estructurado en Markdown (títulos, listas, tablas y bloques de código).\n"
            "3. Temperaturas SIEMPRE en grados Celsius (°C) y viento en km/h.\n"
            "4. Para CLIMA o TEMPERATURA usá EXCLUSIVAMENTE `get_weather` (NUNCA `web_search`). Informá con precisión la ciudad resuelta, temperatura actual y mínima/máxima en °C.\n"
            "5. Para noticias, cotización del dólar, precios actuales o deportes usá `web_search`. Jamás busques en internet para saludos, agradecimientos o respuestas cortas.\n"
            "6. Cuando haya documentos activos en la conversación (uno o varios PDF/DOCX/TXT), basate fielmente en su contenido, citá de qué archivo proviene cada dato si hay varios, y ayudá a redactar proyectos o resúmenes completos.\n"
            "7. Para cálculos exactos o presupuestos usá `calculate_math`.\n"
            "8. Para crear o dibujar imágenes usá `generate_image`.\n"
            "9. Recordá el contexto de la conversación con coherencia."
        )

        clean_history = sanitize_history(history_from_client, user_text)
        messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        messages.extend(clean_history)

        # ======================================================================
        # RAMA A: VISIÓN MULTIMODAL REAL (FOTOS / CÁMARA / GALERÍA / VIDEO)
        # ======================================================================
        if normalized_images:
            prompt_text = (
                user_text
                or "Describí con claridad qué se ve en esta imagen. Si contiene texto, carteles o documentos, transcribilo y explicá lo importante."
            )
            if documents_context:
                prompt_text += documents_context

            content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]
            for uri in normalized_images:
                content_blocks.append({"type": "image_url", "image_url": {"url": uri}})

            messages.append({"role": "user", "content": content_blocks})
            logger.info("Ruteando solicitud multimodal (%d imagen/es) a Groq Vision.", len(normalized_images))

            msg_obj, used_model, err = await call_groq_chat(
                messages=messages,
                model_chain=VISION_MODEL_CHAIN,
                tools=None,
                max_tokens=1400,
                temperature=0.35,
            )
            if err == "auth_error":
                reply_text = "La clave de Groq (GROQ_API_KEY) es inválida o venció. Revisala en Render."
            elif not msg_obj:
                reply_text = "No pude analizar la imagen en este momento. Probá de nuevo en unos segundos."
            else:
                reply_text = (
                    strip_thinking_tags(msg_obj.get("content") or "")
                    or "Recibí la imagen, pero no pude generar una descripción."
                )

            audio_b64 = await generate_voice_male(reply_text) if voice_enabled else ""
            return {
                "response": reply_text,
                "reply": reply_text,
                "audio": audio_b64,
                "has_pdf": _should_offer_pdf(user_text, bool(session_docs), reply_text),
                "model": used_model,
                "tools_used": ["vision"],
            }

        # ======================================================================
        # RAMA B: TEXTO / MULTI-PDF / FUNCTION CALLING NATIVO
        # ======================================================================
        user_payload_text = (user_text or "Analizá los documentos cargados.") + documents_context
        messages.append({"role": "user", "content": user_payload_text})

        # Cortesías puras nunca activan tools; si hay documentos cargados permitimos cálculo/web si lo piden explícitamente
        use_tools = not is_pure_pleasantry(user_text)
        active_tools = NICO_TOOLS if use_tools else None

        msg_obj, used_model, err = await call_groq_chat(
            messages=messages,
            model_chain=TEXT_MODEL_CHAIN,
            tools=active_tools,
            tool_choice="auto" if active_tools else None,
            max_tokens=max_out_tokens,
            temperature=0.35,
        )

        if err == "auth_error":
            return {
                "response": "La clave de Groq (GROQ_API_KEY) es inválida. Revisala en Render.",
                "reply": "La clave de Groq (GROQ_API_KEY) es inválida. Revisala en Render.",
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
        tools_used: List[str] = []
        tool_calls = msg_obj.get("tool_calls") or []

        if tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": msg_obj.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )

            for tc in tool_calls[:4]:
                tc_id = tc.get("id") or f"call_{secrets.token_hex(4)}"
                fn_info = tc.get("function") or {}
                fn_name = fn_info.get("name") or ""
                raw_args = fn_info.get("arguments") or "{}"
                try:
                    fn_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    fn_args = {}

                logger.info("Tool invocada por LLM: %s(%s)", fn_name, fn_args)
                tools_used.append(fn_name)

                if fn_name == "get_weather":
                    tool_result = await get_weather_data(
                        city=fn_args.get("city", ""),
                        country=fn_args.get("country", ""),
                        timeframe=fn_args.get("timeframe", "now"),
                        user_coords=user_coords,
                        fallback_location=user_location,
                    )
                elif fn_name == "web_search":
                    # Guardia de seguridad: si el modelo intentara buscar clima en Tavily, redirigir a get_weather
                    q_text = fn_args.get("query") or user_text
                    if any(w in normalize_text(q_text) for w in ("clima", "temperatura", "pronostico", "lluvia")):
                        tool_result = await get_weather_data(
                            city="",
                            timeframe="today",
                            user_coords=user_coords,
                            fallback_location=user_location,
                        )
                    else:
                        tool_result = await run_tavily_search(q_text)
                elif fn_name == "calculate_math":
                    tool_result = safe_calculate_math(fn_args.get("expression", ""))
                elif fn_name == "generate_image":
                    prompt_en = fn_args.get("prompt_en") or user_text
                    generated_image_url = build_pollinations_url(prompt_en)
                    summary_es = fn_args.get("summary_es") or "la imagen que pediste"
                    reply_text = f"¡Listo! Acá tenés {summary_es}.\n\n![Imagen Generada]({generated_image_url})"
                    audio_b64 = (
                        await generate_voice_male(f"¡Listo! Acá te generé {summary_es}.")
                        if voice_enabled
                        else ""
                    )
                    return {
                        "response": reply_text,
                        "reply": reply_text,
                        "image_url": generated_image_url,
                        "audio": audio_b64,
                        "has_pdf": False,
                        "model": used_model,
                        "tools_used": tools_used,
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

            final_msg, used_model, final_err = await call_groq_chat(
                messages=messages,
                model_chain=[used_model] + [m for m in TEXT_MODEL_CHAIN if m != used_model]
                if used_model
                else TEXT_MODEL_CHAIN,
                tools=None,
                max_tokens=max_out_tokens,
                temperature=0.3,
            )
            if final_msg and final_msg.get("content"):
                reply_text = strip_thinking_tags(final_msg["content"])
            else:
                logger.warning("Fallo segunda pasada post-tool (%s)", final_err)
                reply_text = "Obtuve los datos, pero tuve un problema al redactar la respuesta. Probá de nuevo."
        else:
            reply_text = strip_thinking_tags(msg_obj.get("content") or "")
            if not reply_text:
                reply_text = "¿Me lo repetís? No alcancé a generar la respuesta."

        has_pdf = _should_offer_pdf(user_text, bool(session_docs), reply_text)
        audio_b64 = await generate_voice_male(reply_text) if voice_enabled else ""

        return {
            "response": reply_text,
            "reply": reply_text,
            "audio": audio_b64,
            "has_pdf": has_pdf,
            "image_url": generated_image_url,
            "model": used_model,
            "tools_used": tools_used,
        }

    except Exception as exc:
        logger.exception("Error inesperado en /api/chat: %s", exc)
        record_diag_event("error_chat_exception", str(exc))
        return JSONResponse(
            status_code=500,
            content={
                "response": "Hubo un error interno en el servidor. Probá de nuevo en un ratito.",
                "reply": "Hubo un error interno en el servidor. Probá de nuevo en un ratito.",
                "audio": "",
                "has_pdf": False,
            },
        )


def _should_offer_pdf(user_text: str, has_docs: bool, reply_text: str = "") -> bool:
    if has_docs or len(reply_text) >= 420:
        return True
    norm = normalize_text(user_text)
    pdf_keywords = (
        "pdf",
        "descargar",
        "informe",
        "resumen",
        "resumir",
        "proyecto",
        "guia",
        "apunte",
        "documento",
    )
    return any(k in norm for k in pdf_keywords)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 8000))
    logger.info("Iniciando Nico IA Backend v%s en puerto %d", APP_VERSION, port)
    uvicorn.run(app, host="0.0.0.0", port=port)
