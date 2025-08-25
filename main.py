from fastapi import FastAPI, File, UploadFile, HTTPException, Request, Query
from fastapi.responses import FileResponse, StreamingResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette import status
from pathlib import Path
from typing import List, Optional, Dict
import aiofiles
import mimetypes
import uuid
import html
import asyncio
import subprocess

app = FastAPI()

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

# Статика (player.js / player.css)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# -------------------- Утилиты --------------------

def safe_name(name: str) -> str:
    return Path(name).name

async def save_upload(src: UploadFile, dst: Path, chunk_size: int = 1024 * 1024) -> None:
    try:
        async with aiofiles.open(dst, "wb") as out:
            while True:
                chunk = await src.read(chunk_size)
                if not chunk:
                    break
                await out.write(chunk)
    finally:
        await src.close()

def have_ffmpeg() -> bool:
    try:
        subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except Exception:
        return False

def is_safari(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    # Safari содержит "safari", но НЕ содержит "chrome"/"chromium"/"edg"/"firefox"
    return ("safari" in ua) and all(x not in ua for x in ["chrome", "chromium", "edg", "firefox"])

# -------------------- Загрузка/выдача файлов --------------------

@app.post("/files", status_code=status.HTTP_201_CREATED)
async def upload_file(file: UploadFile = File(...)) -> dict:
    ext = Path(file.filename).suffix
    target = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
    await save_upload(file, target)
    return {"stored_as": target.name, "size_bytes": target.stat().st_size}

@app.post("/multiple-files", status_code=status.HTTP_201_CREATED)
async def upload_files(files: List[UploadFile] = File(...)) -> dict:
    saved: List[str] = []
    for f in files:
        ext = Path(f.filename).suffix
        target = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
        await save_upload(f, target)
        saved.append(target.name)
    return {"stored_as": saved, "count": len(saved)}

@app.get("/files/{filename}")
async def get_file(filename: str):
    path = UPLOAD_DIR / safe_name(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    media_type, _ = mimetypes.guess_type(path.name)
    return FileResponse(path, media_type=media_type or "application/octet-stream")

def iterfile(path: Path, chunk_size: int = 1024 * 1024):
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            yield chunk

@app.get("/files/streaming/{filename}")
def get_streaming_file(filename: str):
    path = UPLOAD_DIR / safe_name(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    media_type, _ = mimetypes.guess_type(path.name)
    return StreamingResponse(iterfile(path), media_type=media_type or "application/octet-stream")

# -------------------- Поиск видео и стемов --------------------

# Источники, из которых лучше перекодировать
LOSSLESS_EXTS = {".wav", ".flac", ".aiff", ".aif"}
# Готовые для отдачи форматы, которые мы предпочитаем
SERVE_EXTS = {".opus", ".m4a"}
# Любые допустимые к обнаружению форматы (для группировки)
AUDIO_EXTS_ALL = LOSSLESS_EXTS | SERVE_EXTS | {".mp3", ".aac", ".ogg"}

VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov"}

def find_video_for_base(base: str) -> Optional[Path]:
    base = safe_name(base)
    for ext in VIDEO_EXTS:
        p = UPLOAD_DIR / f"{base}{ext}"
        if p.exists():
            return p
    return None

def extract_label(base: str, p: Path) -> str:
    stem = p.stem
    prefix = f"{base}_"
    if stem.startswith(prefix):
        label = stem[len(prefix):]
    else:
        label = stem
    return label.strip()

def group_stems_by_label(base: str) -> Dict[str, List[Path]]:
    """
    Собираем все файлы вида "<base>_*" и группируем их по ярлыку (label),
    не включая временные файлы .tmp.
    """
    base = safe_name(base)
    groups: Dict[str, List[Path]] = {}
    for p in sorted(UPLOAD_DIR.glob(f"{base}_*")):
        if p.suffix.lower() not in AUDIO_EXTS_ALL:
            continue
        if p.suffix.lower().endswith(".tmp"):
            continue
        if not p.is_file():
            continue
        label = extract_label(base, p)
        norm = label.lower()
        groups.setdefault(norm, []).append(p)
    return groups

# -------------------- Безопасный автотранскод --------------------

_transcode_locks: Dict[str, asyncio.Lock] = {}

async def _run_ffmpeg(args: List[str]) -> None:
    def _run():
        subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    await asyncio.to_thread(_run)

async def ensure_transcoded(src: Path, prefer_ext: str, force: bool = False) -> Path:
    """
    Обеспечивает наличие 'рядом' файла src с расширением prefer_ext (.opus или .m4a).
    Если его нет или нужно форсировать — перекодирует через ffmpeg.
    """
    assert prefer_ext in (".opus", ".m4a")
    dst = src.with_suffix(prefer_ext)
    key = str(dst)
    lock = _transcode_locks.setdefault(key, asyncio.Lock())

    async with lock:
        if not have_ffmpeg():
            return src

        # Если есть готовый и (если не форсим) он свежий — используем
        if dst.exists() and not force:
            # Если исходник новее — перекодируем снова
            if src.stat().st_mtime <= dst.stat().st_mtime:
                return dst

        tmp = dst.with_suffix(dst.suffix + ".tmp")

        if prefer_ext == ".opus":
            args = [
                "ffmpeg", "-y",
                "-i", str(src),
                "-vn", "-ac", "2", "-ar", "48000",
                "-c:a", "libopus",
                "-b:a", "160k",
                "-vbr", "on",
                "-compression_level", "10",
                str(tmp)
            ]
        else:
            args = [
                "ffmpeg", "-y",
                "-i", str(src),
                "-vn", "-ac", "2", "-ar", "48000",
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                str(tmp)
            ]

        try:
            await _run_ffmpeg(args)
            if dst.exists():
                dst.unlink(missing_ok=True)
            tmp.rename(dst)
            return dst
        except Exception:
            # не удалось перекодировать — отдадим исходник
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            return src

def pick_best_source(files: List[Path]) -> Path:
    """
    Выбираем лучший источник для перекодирования:
    1) Любой lossless (wav/flac/aiff)
    2) Иначе — просто самый свежий по mtime
    """
    lossless = [p for p in files if p.suffix.lower() in LOSSLESS_EXTS]
    if lossless:
        # Возьмём самый свежий из lossless
        return max(lossless, key=lambda p: p.stat().st_mtime)
    # иначе — просто самый свежий из имеющихся
    return max(files, key=lambda p: p.stat().st_mtime)

ORDERED_LABELS = ["drums", "bass", "vocals", "other"]

def sort_labels_for_ui(label_list: List[str]) -> List[str]:
    # Сортируем по заданному порядку, остальные — альфавитом
    order = {name: i for i, name in enumerate(ORDERED_LABELS)}
    return sorted(label_list, key=lambda nm: (order.get(nm, 999), nm))

@app.get("/stems/{base}")
async def list_stems(request: Request, base: str, transcode: Optional[int] = Query(0)):
    """
    Возвращает JSON с видео и РОВНО ОДНОЙ дорожкой на каждый ярлык.
    При необходимости перекодирует в .opus (Chrome/Firefox) или .m4a (Safari).
    ?transcode=1 — форсировать перекодирование.
    """
    base = safe_name(base)
    video = find_video_for_base(base)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found for given base")

    groups = group_stems_by_label(base)
    ua = request.headers.get("user-agent", "")
    prefer_ext = ".m4a" if is_safari(ua) else ".opus"
    force = bool(transcode)

    prepared = []

    # Проходим по ярлыкам в стабильном порядке
    labels_sorted = sort_labels_for_ui(list(groups.keys()))
    for norm_label in labels_sorted:
        files = groups[norm_label]
        # 1) если сразу есть файл с prefer_ext — используем его (если не force)
        prefer_ready = [p for p in files if p.suffix.lower() == prefer_ext]
        if prefer_ready and not force:
            chosen = max(prefer_ready, key=lambda p: p.stat().st_mtime)
        else:
            # 2) иначе выберем лучший исходник и обеспечим перекод
            src = pick_best_source(files)
            # если уже совпадает по расширению и не force — отдаём как есть
            if src.suffix.lower() == prefer_ext and not force:
                chosen = src
            else:
                chosen = await ensure_transcoded(src, prefer_ext, force=force)

        label_display = extract_label(base, chosen)
        prepared.append({
            "label": label_display,
            "filename": chosen.name,
            "url": f"/files/{chosen.name}",
        })

    return JSONResponse({
        "base": base,
        "video": {"filename": video.name, "url": f"/files/{video.name}"},
        "stems": prepared,
        "preferred_ext": prefer_ext,
    })

# -------------------- Страница плеера --------------------

@app.get("/player/{base}", response_class=HTMLResponse)
async def player_page(base: str):
    base = safe_name(base)
    escaped_base = html.escape(base)
    # Весь JS/CSS вынесен в /static, чтобы избежать ошибок f-строк
    html_page = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Микшер стемов — {escaped_base}</title>
  <link rel="stylesheet" href="/static/player.css" />
</head>
<body>
  <div class="wrap">
    <div class="card video-card">
      <div class="toolbar grid2">
        <div><strong>Видео:</strong> {escaped_base}</div>
        <div style="display:flex; gap:8px; align-items:center;">
          <span id="status" class="badge">Загрузка…</span>
          <button id="syncBtn" class="btn" title="Пересобрать аудио под текущее время">Синхронизировать</button>
        </div>
      </div>
      <video id="vid" controls playsinline muted preload="metadata"></video>
      <div class="small mutednote">Основной звук видео выключен (muted). Управляй громкостями стемов ниже.</div>
    </div>

    <div class="card">
      <div class="controls" id="controls">
        <div class="row">
          <div class="label">Мастер-громкость</div>
          <input id="masterVolume" type="range" min="0" max="100" value="100" />
          <div id="masterVal">100%</div>
        </div>
        <div id="stemsRoot"></div>
      </div>
    </div>
  </div>

  <script>
    window.PLAYER_BASE = "{escaped_base}";
  </script>
  <script defer src="/static/player.js"></script>
</body>
</html>"""
    return HTMLResponse(html_page)