import html
import json
import mimetypes
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, List, Literal, Optional, Union

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
if not API_KEY:
    raise RuntimeError("لم يتم العثور على GEMINI_API_KEY داخل متغيرات البيئة أو ملف .env")

PRIMARY_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash").strip()
CANDIDATE_MODELS = list(
    dict.fromkeys(
        [
            PRIMARY_MODEL,
            "gemini-3.5-flash",
            "gemini-3.6-flash",
            "gemini-3.7-flash",
            "gemini-3.5-flash-lite",
        ]
    )
)
MODEL_NAME = CANDIDATE_MODELS[0]

COOKIES_PATH = BASE_DIR / "cookies.txt"
if os.getenv("FB_COOKIES"):
    COOKIES_PATH = Path(tempfile.gettempdir()) / "cookies.txt"
    COOKIES_PATH.write_text(os.getenv("FB_COOKIES", ""), encoding="utf-8")

YT_COOKIES_PATH = Path(tempfile.gettempdir()) / "yt_cookies.txt"
if os.getenv("YT_COOKIES"):
    YT_COOKIES_PATH.write_text(os.getenv("YT_COOKIES", ""), encoding="utf-8")

MAX_MEDIA_BYTES = 20 * 1024 * 1024
MAX_HTML_BYTES = 1 * 1024 * 1024
FALLBACK_BUDGET_SEC = 10.0

client = genai.Client(api_key=API_KEY)

# ==========================================
# 1. هيكل البيانات المطابق لتطبيق Flutter
# ==========================================

FolderKey = Literal[
    "main_dishes",
    "breakfast",
    "appetizers",
    "soups",
    "salads",
    "baked_goods",
    "desserts",
    "drinks",
    "sauces",
    "other",
]

IconKey = Literal[
    "chicken", "meat", "fish", "shrimp", "egg",
    "milk", "cheese", "butter", "cream", "yogurt",
    "flour", "rice", "pasta", "bread", "oats",
    "tomato", "onion", "garlic", "potato", "carrot",
    "pepper", "cucumber", "lemon", "herbs", "mushroom",
    "oil", "olive_oil", "vinegar", "sauce", "water",
    "salt", "spices", "sugar", "honey", "chocolate",
    "nuts", "fruit", "yeast", "baking_powder", "other",
]


class IngredientItem(BaseModel):
    name_ar: str = Field(description="اسم المكون باللغة العربية الفصحى الواضحة")
    quantity: str = Field(default="", description="الكمية مثل: 2 أو 1/2 أو فارغة إذا كانت حسب الرغبة")
    unit_ar: str = Field(default="", description="وحدة القياس بالعربية مثل: كوب، ملعقة كبيرة، جرام، حبة، حسب الرغبة")
    icon_key: IconKey = Field(default="other", description="أقرب مفتاح أيقونة مناسب للمكون من القائمة المحددة فقط")


class RecipeStepItem(BaseModel):
    step_number: int = Field(description="رقم الخطوة بدءاً من 1")
    instruction_ar: str = Field(description="شرح واضح ومرتب للخطوة بالعربية")


class RecipeSchema(BaseModel):
    title_ar: str = Field(description="عنوان الوصفة بالعربية")
    folder_key: FolderKey = Field(default="other", description="التصنيف الأنسب للوصفة")
    prep_time_minutes: Optional[int] = Field(default=None, description="وقت التحضير بالدقائق إن ذُكر أو أمكن تقديره")
    cook_time_minutes: Optional[int] = Field(default=None, description="وقت الطهي بالدقائق إن ذُكر أو أمكن تقديره")
    servings: Optional[str] = Field(default=None, description="عدد الحصص أو الأشخاص مثل: 4")
    ingredients: List[IngredientItem] = Field(description="قائمة المكونات المستخرجة بدقة")
    steps: List[RecipeStepItem] = Field(description="خطوات التحضير المرتبة")
    tips_ar: Optional[str] = Field(default=None, description="ملاحظات إضافية أو أسرار نجاح الوصفة بالعربية إن وجدت")


class Recipe(RecipeSchema):
    source_url: Optional[str] = None
    thumbnail_url: Optional[str] = None


Ingredient = IngredientItem
RecipeStep = RecipeStepItem

SYSTEM_INSTRUCTION = """أنت خبير طهي محترف متخصص في استخراج وتنظيم وصفات الطبخ من الفيديوهات والصور والنصوص (بأي لغة أو لهجة) وتحويلها إلى وصفة عربية مرتبة ودقيقة.
القواعد الصارمة:
1. ترجم وصُغ جميع الحقول النصية (العنوان، المكونات، الوحدات، الخطوات، الملاحظات) باللغة العربية السلسة والواضحة.
2. اختر أقرب قيمة لـ folder_key و icon_key من القيم المسموح بها فقط.
3. إذا كانت المقادير مذكورة شفهياً في الصوت أو مكتوبة في الوصف أو الترجمة أو ظاهرة في الصورة، اجمعها بدقة بدون اختلاق مكونات غير موجودة.
4. رتب خطوات التحضير بوضوح وتسلسل منطقي.
5. أعد النتيجة بصيغة JSON مطابقة تماماً للمخطط المحدد."""

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _log(msg: str) -> None:
    print(msg, flush=True)


def _clean_error_text(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", str(text)).strip()


def _is_youtube_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(d in host for d in ("youtube.com", "youtu.be"))


def _is_facebook_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(d in host for d in ("facebook.com", "fb.watch", "fb.me"))


def _read_bounded_stream(resp: Any, max_bytes: int, deadline: float) -> bytes:
    try:
        if getattr(resp, "fp", None) is not None and hasattr(resp.fp, "raw"):
            try:
                resp.fp.raw._sock.settimeout(4.0)
            except Exception:
                pass
    except Exception:
        pass

    chunks: List[bytes] = []
    total = 0
    while total < max_bytes:
        if time.monotonic() > deadline:
            break
        try:
            chunk = resp.read(min(16384, max_bytes - total))
        except Exception:
            break
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _clean_vtt_text(raw: str) -> str:
    lines: List[str] = []
    prev = ""
    for line in raw.splitlines():
        line = line.strip()
        if (
            not line
            or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE"))
            or "-->" in line
            or line.isdigit()
        ):
            continue
        line = re.sub(r"<[^>]+>", "", line)
        line = html.unescape(line).strip()
        if line and line != prev:
            lines.append(line)
            prev = line
    return " ".join(lines)[:15000]


def _try_youtube_text_only(url: str, tmp_dir: str) -> Optional[dict[str, Any]]:
    sub_opts: dict[str, Any] = {
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["ar", "en"],
        "subtitlesformat": "vtt",
        "outtmpl": str(Path(tmp_dir) / "sub.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "source_address": "0.0.0.0",
        "socket_timeout": 5,
        "retries": 0,
    }
    if YT_COOKIES_PATH.exists():
        sub_opts["cookiefile"] = str(YT_COOKIES_PATH)
    try:
        with yt_dlp.YoutubeDL(sub_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        _log(f"[STEP 2A] Subtitle/meta fetch failed: {_clean_error_text(str(e))}")
        return None

    if not info:
        return None

    title = (info.get("title") or "").strip()
    description = (info.get("description") or "").strip()
    thumbnail = info.get("thumbnail")

    vtt_files = sorted(
        Path(tmp_dir).glob("*.vtt"),
        key=lambda p: (0 if ".ar." in p.name.lower() else 1, p.name),
    )
    transcript = ""
    for vf in vtt_files:
        try:
            transcript = _clean_vtt_text(vf.read_text(encoding="utf-8", errors="ignore"))
            if len(transcript) >= 120:
                break
        except Exception:
            continue

    if len(transcript) >= 120 or len(description) >= 280:
        _log(
            f"[STEP 2A] Zero-video extraction! (0 MB downloaded | "
            f"transcript={len(transcript)} chars, desc={len(description)} chars)"
        )
        prompt = (
            f"عنوان الفيديو: {title}\n\n"
            f"وصف الفيديو:\n{description[:4000]}\n\n"
            f"النص المنطوق (الترجمة التلقائية للفيديو):\n{transcript}\n\n"
            "استخرج الوصفة الكاملة بدقة باللغة العربية من العنوان والوصف والنص المنطوق أعلاه."
        )
        return _call_gemini([prompt], source_url=url, thumbnail_url=thumbnail)

    _log("[STEP 2A] No sufficient subtitles/description found; falling back to lightweight audio...")
    return None


def _parse_cookie_header_for_url(url: str) -> Optional[str]:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    is_yt = _is_youtube_url(url)
    cookie_file = YT_COOKIES_PATH if (is_yt and YT_COOKIES_PATH.exists()) else COOKIES_PATH
    if not cookie_file.exists():
        return None
    pairs: List[str] = []
    try:
        with open(cookie_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 7:
                    continue
                domain, _, _, _, _, name, value = parts[:7]
                clean_domain = domain.lstrip(".").lower()
                if host == clean_domain or host.endswith("." + clean_domain):
                    pairs.append(f"{name}={value}")
    except Exception:
        return None
    return "; ".join(pairs) if pairs else None


def _build_browser_headers(url: str, use_cookies: bool = True) -> dict[str, str]:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }
    if use_cookies:
        cookie_header = _parse_cookie_header_for_url(url)
        if cookie_header:
            headers["Cookie"] = cookie_header
    return headers


def _resolve_share_url(url: str) -> str:
    lower = url.lower()
    if not any(k in lower for k in ("facebook.com/share", "fb.watch", "fb.me")):
        return url
    prev_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(4.0)
    try:
        for use_cookies in (True, False):
            try:
                req = urllib.request.Request(url, headers=_build_browser_headers(url, use_cookies=use_cookies))
                with urllib.request.urlopen(req, timeout=4) as resp:
                    final_url = resp.geturl()
                    if final_url and "login" not in final_url.lower():
                        _log(f"[STEP 1] Resolved URL: {final_url}")
                        return final_url
            except Exception as e:
                _log(f"[STEP 1] Redirect skipped (cookies={use_cookies}): {e}")
        return url
    finally:
        socket.setdefaulttimeout(prev_timeout)


def _extract_meta(raw_html: str, prop: str) -> str:
    patterns = [
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\'](.*?)["\']',
        rf'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']',
    ]
    for pat in patterns:
        m = re.search(pat, raw_html, flags=re.IGNORECASE | re.DOTALL)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def _extract_fb_json_texts(raw_html: str) -> List[str]:
    found: List[str] = []
    seen = set()
    patterns = [
        r'"message"\s*:\s*\{\s*"text"\s*:\s*"((?:\\.|[^"\\])+)"',
        r'"story"\s*:\s*\{[^{}]{0,200}"text"\s*:\s*"((?:\\.|[^"\\])+)"',
    ]
    for pat in patterns:
        for raw_match in re.findall(pat, raw_html):
            try:
                decoded = json.loads(f'"{raw_match}"').strip()
            except Exception:
                continue
            if len(decoded) >= 25 and decoded not in seen:
                seen.add(decoded)
                found.append(decoded)
                if len(found) >= 3:
                    break
    return found


def _extract_fb_direct_video_url(raw_html: str) -> Optional[str]:
    patterns = [
        r'"browser_native_sd_url"\s*:\s*"((?:\\.|[^"\\])+)"',
        r'"playable_url"\s*:\s*"((?:\\.|[^"\\])+)"',
        r'"sd_src(?:_no_ratelimit)?"\s*:\s*"((?:\\.|[^"\\])+)"',
    ]
    for pat in patterns:
        m = re.search(pat, raw_html)
        if m:
            try:
                candidate = html.unescape(json.loads(f'"{m.group(1)}"'))
                if candidate.startswith("http"):
                    return candidate
            except Exception:
                continue
    return None


def _fetch_webpage_fallback(
    url: str,
) -> tuple[str, Optional[str], Optional[bytes], Optional[str], Optional[str]]:
    last_err = ""
    best_text = ""
    best_image = ""
    direct_video_url: Optional[str] = None
    deadline = time.monotonic() + FALLBACK_BUDGET_SEC
    prev_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(4.0)

    attempts = [False, True] if (COOKIES_PATH.exists() and _is_facebook_url(url)) else [False]
    try:
        for use_cookies in attempts:
            if time.monotonic() > deadline:
                break
            try:
                req = urllib.request.Request(url, headers=_build_browser_headers(url, use_cookies=use_cookies))
                with urllib.request.urlopen(req, timeout=4) as resp:
                    raw_bytes = _read_bounded_stream(resp, MAX_HTML_BYTES, deadline)
                    raw_html = raw_bytes.decode("utf-8", errors="ignore")

                if not raw_html:
                    continue

                if not direct_video_url and _is_facebook_url(url):
                    direct_video_url = _extract_fb_direct_video_url(raw_html)
                    if direct_video_url:
                        _log("[FALLBACK] Found direct Facebook SD stream in HTML!")

                og_title = _extract_meta(raw_html, "og:title")
                og_desc = _extract_meta(raw_html, "og:description") or _extract_meta(raw_html, "description")
                og_image = _extract_meta(raw_html, "og:image")
                fb_texts = _extract_fb_json_texts(raw_html)

                json_ld_blocks = re.findall(
                    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                    raw_html,
                    flags=re.IGNORECASE | re.DOTALL,
                )
                extra_ld = "\n".join(b.strip() for b in json_ld_blocks[:2])[:3000]

                parts: List[str] = []
                for item in [og_title, og_desc, *fb_texts, extra_ld]:
                    if item and item not in parts:
                        parts.append(item)
                candidate_text = "\n\n".join(parts).strip()

                lower_text = candidate_text.lower()
                is_login_wall = (
                    len(candidate_text) < 80
                    and any(
                        m in lower_text
                        for m in ("log in", "log into facebook", "sign up", "تسجيل الدخول")
                    )
                )
                if not is_login_wall and len(candidate_text) > len(best_text):
                    best_text = candidate_text
                    if og_image:
                        best_image = og_image
                if direct_video_url or len(best_text) >= 100:
                    break
            except Exception as e:
                last_err = str(e)
                _log(f"[FALLBACK] error (cookies={use_cookies}): {e}")
    finally:
        socket.setdefaulttimeout(prev_timeout)

    if not direct_video_url and (not best_text or len(best_text) < 25):
        raise ValueError(f"تعذر قراءة محتوى الصفحة ({last_err or 'منشور مقيد أو بدون نص كافٍ'}).")

    img_bytes: Optional[bytes] = None
    img_mime: Optional[str] = None
    if not direct_video_url and len(best_text) < 150 and best_image and best_image.startswith("http"):
        if time.monotonic() < deadline - 1.0:
            try:
                img_req = urllib.request.Request(best_image, headers={"User-Agent": BROWSER_UA})
                with urllib.request.urlopen(img_req, timeout=3) as img_resp:
                    img_bytes = _read_bounded_stream(img_resp, 3 * 1024 * 1024, deadline)
                    ctype = (img_resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
                    img_mime = ctype if ctype.startswith("image/") else "image/jpeg"
            except Exception:
                img_bytes = None
                img_mime = None

    return best_text, (best_image or None), img_bytes, img_mime, direct_video_url


def _call_gemini(
    contents: List[Any],
    source_url: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
) -> dict[str, Any]:
    last_exc: Optional[Exception] = None
    for model_name in CANDIDATE_MODELS:
        t0 = time.time()
        _log(f"[STEP 3] Sending to Gemini ({model_name})...")
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION,
                    response_mime_type="application/json",
                    response_schema=RecipeSchema,
                    temperature=0.2,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                    http_options=types.HttpOptions(timeout=12_000),
                ),
            )

            if getattr(response, "parsed", None) is not None:
                recipe_dict = response.parsed.model_dump()
            else:
                raw_text = (response.text or "").strip()
                if not raw_text:
                    raise ValueError("لم يُرجع نموذج الذكاء الاصطناعي بيانات صالحة للوصفة.")
                recipe_dict = RecipeSchema.model_validate_json(raw_text).model_dump()

            recipe_dict["source_url"] = source_url
            recipe_dict["thumbnail_url"] = thumbnail_url
            _log(f"[STEP 4] Gemini ({model_name}) done in {time.time() - t0:.1f}s -> {recipe_dict.get('title_ar')}")
            return recipe_dict
        except Exception as e:
            last_exc = e
            _log(f"[STEP 3] {model_name} failed in {time.time() - t0:.1f}s: {_clean_error_text(str(e))[:150]}")
            continue

    raise last_exc if last_exc else RuntimeError("فشل الاتصال بنموذج Gemini.")


def _guess_mime_type(file_path: Path, default: str = "audio/mp4") -> str:
    ext = file_path.suffix.lower()
    mapping = {
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".webm": "audio/webm",
        ".mp4": "video/mp4",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    if ext in mapping:
        return mapping[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or default


def _send_media_file_to_gemini(
    media_path: Path,
    text_context: str,
    source_url: str,
    thumbnail: Optional[str],
) -> dict[str, Any]:
    mime = _guess_mime_type(media_path)
    file_size = media_path.stat().st_size
    size_mb = file_size / (1024 * 1024)
    _log(f"[STEP 2] Media ready: {media_path.name} ({size_mb:.2f} MB, {mime})")

    contents: List[Any] = []
    uploaded_file = None
    try:
        if file_size <= 15 * 1024 * 1024:
            contents.append(types.Part.from_bytes(data=media_path.read_bytes(), mime_type=mime))
        else:
            _log("[STEP 2.5] Uploading file via Gemini Files API...")
            uploaded_file = client.files.upload(file=str(media_path))
            while getattr(uploaded_file, "state", None) and uploaded_file.state.name == "PROCESSING":
                time.sleep(2)
                uploaded_file = client.files.get(name=uploaded_file.name)
            contents.append(uploaded_file)

        contents.append(text_context)
        return _call_gemini(contents, source_url=source_url, thumbnail_url=thumbnail)
    finally:
        if uploaded_file is not None:
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception:
                pass


# ==========================================
# 2. دوال الاستخراج الرئيسية
# ==========================================

def extract_recipe_from_text(text: str, source_url: Optional[str] = None) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if len(cleaned) < 10:
        raise ValueError("النص المُدخل قصير جداً ولا يكفي لاستخراج وصفة.")
    prompt = f"استخرج الوصفة الكاملة بدقة من النص التالي:\n\n{cleaned}"
    return _call_gemini([prompt], source_url=source_url)


def extract_recipe_from_image(
    image_source: Union[bytes, str, Path],
    mime_type: Optional[str] = None,
    source_url: Optional[str] = None,
) -> dict[str, Any]:
    if isinstance(image_source, (str, Path)):
        path = Path(image_source)
        image_bytes = path.read_bytes()
        resolved_mime = mime_type or _guess_mime_type(path, default="image/jpeg")
    else:
        image_bytes = image_source
        resolved_mime = mime_type or "image/jpeg"

    if not image_bytes:
        raise ValueError("ملف الصورة فارغ.")

    part = types.Part.from_bytes(data=image_bytes, mime_type=resolved_mime)
    prompt = "اقرأ هذه الصورة بدقة واستخرج منها الوصفة الكاملة (المكونات والكميات والخطوات) باللغة العربية."
    return _call_gemini([part, prompt], source_url=source_url)


def extract_recipe_from_url(url: str) -> dict[str, Any]:
    t_start = time.time()
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("الرابط غير صالح؛ يجب أن يبدأ بـ http:// أو https://")

    _log(f"\n[STEP 1] Start URL: {url}")
    resolved_url = _resolve_share_url(url)
    is_yt = _is_youtube_url(resolved_url)
    is_fb = _is_facebook_url(resolved_url)

    with tempfile.TemporaryDirectory() as tmp_dir:
        if is_yt:
            fast_result = _try_youtube_text_only(resolved_url, tmp_dir)
            if fast_result is not None:
                return fast_result

        out_template = str(Path(tmp_dir) / "media.%(ext)s")

        def _make_opts(use_cookies: bool, fmt: str) -> dict[str, Any]:
            opts: dict[str, Any] = {
                "format": fmt,
                "outtmpl": out_template,
                "max_filesize": MAX_MEDIA_BYTES,
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "no_color": True,
                "source_address": "0.0.0.0",
                "socket_timeout": 5,
                "retries": 0,
                "extractor_retries": 0,
                "fragment_retries": 0,
                "http_headers": {"User-Agent": BROWSER_UA},
            }
            if use_cookies:
                if is_yt and YT_COOKIES_PATH.exists():
                    opts["cookiefile"] = str(YT_COOKIES_PATH)
                elif not is_yt and COOKIES_PATH.exists():
                    opts["cookiefile"] = str(COOKIES_PATH)
            return opts

        yt_attempts: List[tuple[str, dict[str, Any]]] = []
        if is_yt:
            yt_fmt = "worstaudio[ext=m4a]/worstaudio[ext=webm]/worstaudio/bestaudio[abr<=96]/bestaudio"
            if YT_COOKIES_PATH.exists():
                yt_attempts.append(("youtube-with-cookies", _make_opts(True, yt_fmt)))
            yt_attempts.append(("youtube-light-audio", _make_opts(False, yt_fmt)))
        elif is_fb:
            fb_fmt = "bestaudio/worst[height<=480]/best[height<=480]/worst"
            if COOKIES_PATH.exists():
                yt_attempts.append(("fb-with-cookies", _make_opts(True, fb_fmt)))
            yt_attempts.append(("fb-no-cookies", _make_opts(False, fb_fmt)))
        else:
            yt_attempts.append(("generic-light", _make_opts(False, "worstaudio/bestaudio/worst[height<=480]/worst")))

        # تخطي yt-dlp في منشورات فيسبوك النصية لتسريع الاستجابة على Vercel
        if is_fb and "/share/p/" in url.lower():
            yt_attempts = []

        info = None
        yt_error_msg: Optional[str] = None

        for label, opts in yt_attempts:
            _log(f"[STEP 2] Running yt-dlp ({label})...")
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(resolved_url, download=True)
                if info:
                    break
            except Exception as exc:
                yt_error_msg = _clean_error_text(str(exc))
                _log(f"[STEP 2] {label} failed in {time.time() - t_start:.1f}s: {yt_error_msg}")

        if info:
            title = info.get("title") or ""
            description = info.get("description") or ""
            thumbnail = info.get("thumbnail")
            downloaded_files = [
                p for p in Path(tmp_dir).iterdir()
                if p.is_file() and not p.name.endswith((".part", ".vtt"))
            ]
            text_context = (
                f"عنوان الفيديو: {title}\n\n"
                f"وصف الفيديو:\n{description[:4000]}\n\n"
                "استخرج الوصفة الكاملة بالاعتماد على الصوت/الفيديو المرفق بالإضافة إلى العنوان والوصف أعلاه."
            )
            if downloaded_files:
                media_path = max(downloaded_files, key=lambda p: p.stat().st_size)
                return _send_media_file_to_gemini(media_path, text_context, url, thumbnail)
            return _call_gemini([text_context], source_url=url, thumbnail_url=thumbnail)

        _log("[STEP 2B] Trying webpage fallback...")
        try:
            page_text, og_thumb, og_img_bytes, og_img_mime, direct_video_url = _fetch_webpage_fallback(resolved_url)
        except Exception as fb_exc:
            fb_err = _clean_error_text(str(fb_exc))
            _log(f"[FAILED] total={time.time() - t_start:.1f}s | yt={yt_error_msg} | fb={fb_err}")
            short_yt = (yt_error_msg or "").splitlines()[0][:140]
            raise ValueError(
                f"تعذر استخراج الوصفة من الرابط.\n"
                f"• السبب: {short_yt or fb_err}\n"
                f"• البديل السريع: استخدم خيار (صورة / لقطة شاشة) أو (لصق نص) داخل التطبيق."
            )

        if direct_video_url:
            try:
                vid_path = Path(tmp_dir) / "fb_direct.mp4"
                vid_req = urllib.request.Request(direct_video_url, headers={"User-Agent": BROWSER_UA})
                with urllib.request.urlopen(vid_req, timeout=6) as vresp:
                    vid_bytes = _read_bounded_stream(vresp, MAX_MEDIA_BYTES, time.monotonic() + 8.0)
                if len(vid_bytes) > 50_000:
                    vid_path.write_bytes(vid_bytes)
                    ctx = (
                        f"نص المنشور المصاحب (إن وُجد):\n{page_text}\n\n"
                        "استخرج الوصفة الكاملة بالعربية من الصوت/الفيديو المرفق والنص أعلاه."
                    )
                    return _send_media_file_to_gemini(vid_path, ctx, url, og_thumb)
            except Exception as ve:
                _log(f"[FALLBACK] Direct video download failed, using text/image: {ve}")

        contents: List[Any] = []
        if og_img_bytes and og_img_mime:
            contents.append(types.Part.from_bytes(data=og_img_bytes, mime_type=og_img_mime))
        contents.append(
            f"استخرج الوصفة الكاملة بالعربية من محتوى المنشور/الصفحة التالي:\n\n{page_text}"
        )
        return _call_gemini(contents, source_url=url, thumbnail_url=og_thumb)


extract_from_url = extract_recipe_from_url
extract_from_text = extract_recipe_from_text
extract_from_image = extract_recipe_from_image
extract_from_image_bytes = extract_recipe_from_image
extract_recipe_from_image_bytes = extract_recipe_from_image
