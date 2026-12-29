"""Minhas Ferramentas - servidor local de downloads."""
from __future__ import annotations

import threading
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
import shutil
import subprocess
import tempfile
import uuid
import re
from io import BytesIO
from functools import lru_cache
import json
import zipfile
from PIL import Image, ImageOps, UnidentifiedImageError
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from flask import Flask, jsonify, render_template, request, send_file
from yt_dlp import YoutubeDL

ROOT = Path(__file__).resolve().parent
DOWNLOADS = ROOT / "downloads"
DOWNLOADS.mkdir(exist_ok=True)
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 150 * 1024 * 1024
jobs: dict[str, dict] = {}
captured_playlists: dict[str, dict] = {}
lock = threading.Lock()
PLATFORM_HOSTS = {
    "youtube": {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"},
    "tiktok": {"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"},
    "twitter": {"twitter.com", "www.twitter.com", "mobile.twitter.com", "x.com", "www.x.com", "mobile.x.com"},
    "instagram": {"instagram.com", "www.instagram.com", "m.instagram.com"},
}
ALLOWED_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be", "tiktok.com", "www.tiktok.com",
    "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com",
    "x.com", "www.x.com", "mobile.x.com",
}


def allowed_url(value: str, platform: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        return parsed.scheme in ("http", "https") and parsed.hostname in PLATFORM_HOSTS.get(platform, set()) and bool(parsed.path.strip("/"))
    except ValueError:
        return False


def update_job(job_id: str, **changes: object) -> None:
    with lock:
        jobs[job_id].update(changes)


def playlist_link(url: str) -> bool:
    parsed = urlparse(url)
    return bool(parse_qs(parsed.query).get("list")) or parsed.path.rstrip("/") == "/playlist"


@app.post("/api/playlist/capture")
def capture_playlist():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url") or "").strip()
    items = payload.get("items")
    if not allowed_url(url, "youtube") or not playlist_link(url):
        return jsonify(error="Link de playlist inválido."), 400
    if not isinstance(items, list) or not 0 < len(items) <= 5000:
        return jsonify(error="Nenhum vídeo válido foi capturado."), 400
    cleaned, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            continue
        vid = str(item.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) or vid in seen:
            continue
        seen.add(vid)
        cleaned.append({"id": vid, "title": str(item.get("title") or "Vídeo")[:250],
                        "index": len(cleaned) + 1})
    if not cleaned:
        return jsonify(error="Nenhum vídeo válido foi capturado."), 400
    token = uuid.uuid4().hex
    data = {"title": str(payload.get("title") or "Mix capturado do navegador")[:150],
            "mix": True, "items": cleaned, "url": url, "source": "browser"}
    with lock:
        captured_playlists[token] = data
        if len(captured_playlists) > 30:
            captured_playlists.pop(next(iter(captured_playlists)))
    return jsonify(token=token, count=len(cleaned))


@app.get("/api/playlist/capture/<token>")
def get_captured_playlist(token: str):
    with lock:
        data = captured_playlists.get(token)
    if not data:
        return jsonify(error="Captura não encontrada. Capture novamente pelo navegador."), 404
    return jsonify(data)


def inspect_playlist(url: str) -> dict:
    mix = parse_qs(urlparse(url).query).get("list", [""])[0].startswith("RD")
    with YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
                    "skip_download": True, "noplaylist": False, "socket_timeout": 20,
                    "playlistend": 30 if mix else -1, "ignoreerrors": True}) as probe:
        info = probe.extract_info(url, download=False)
    if not info or info.get("_type") != "playlist":
        raise ValueError("Não foi possível identificar a playlist.")
    entries = []
    for position, entry in enumerate(info.get("entries") or [], 1):
        if entry and re.fullmatch(r"[A-Za-z0-9_-]{11}", str(entry.get("id") or "")):
            entries.append({"index": position, "id": str(entry["id"]),
                            "title": str(entry.get("title") or "Vídeo sem título")})
    if not entries:
        raise ValueError("Nenhum vídeo público encontrado na playlist.")
    return {"title": str(info.get("title") or "Playlist sem nome"), "mix": mix, "items": entries}


@app.post("/api/playlist/preview")
def preview_playlist():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url") or "").strip()
    if not allowed_url(url, "youtube") or not playlist_link(url):
        return jsonify(error="Informe um link válido de playlist do YouTube."), 400
    try:
        return jsonify(inspect_playlist(url))
    except Exception as exc:
        return jsonify(error=str(exc)[:350]), 400


def run_download(job_id: str, url: str, output_format: str, quality: str, platform: str, full_playlist: bool = False, selected_ids: list[str] | None = None, capture_token: str | None = None) -> None:
    folder = DOWNLOADS / platform / (job_id if platform == "youtube" else "")
    folder.mkdir(parents=True, exist_ok=True)
    previous_files = {p.name: (p.stat().st_mtime_ns, p.stat().st_size) for p in folder.iterdir() if p.is_file()} if platform != "youtube" else {}
    playlist_mode = platform == "youtube" and full_playlist
    mix_mode = playlist_mode and (parse_qs(urlparse(url).query).get("list", [""])[0].startswith("RD"))
    playlist_name = ""
    items = []

    def event(message: str, status: str | None = None) -> None:
        with lock:
            job = jobs[job_id]
            job["events"].append({"time": __import__("datetime").datetime.now().strftime("%H:%M:%S"), "message": message})
            job["events"] = job["events"][-120:]
            if status:
                job["status"] = status
            job["activity"] = message

    try:
        if playlist_mode:
            event("Consultando o YouTube e identificando os vídeos da playlist...", "scanning")
            with lock:
                captured = captured_playlists.get(capture_token) if capture_token else None
            info = captured if captured and captured["url"] == url else inspect_playlist(url)
            playlist_name = re.sub(r'[<>:"/\\|?*\\x00-\\x1f]', "_",
                                   info.get("title") or "Playlist sem nome").strip(" .")[:110] or "Playlist"
            folder = folder / playlist_name
            folder.mkdir(parents=True, exist_ok=True)
            chosen = set(selected_ids) if selected_ids is not None else None
            for entry in info["items"]:
                if chosen is None or entry["id"] in chosen:
                    items.append({**entry, "status": "pending", "progress": 0})
            if not items:
                raise RuntimeError("A playlist não possui vídeos públicos disponíveis.")
            update_job(job_id, playlist_name=playlist_name, items=items, total=len(items),
                       completed=0, progress=0)
            event(f"Playlist identificada: {playlist_name} ({len(items)} vídeos).")
            if mix_mode and not captured:
                event("Mix automático: a consulta pelo yt-dlp considera os primeiros 30 itens.")
        else:
            event("Preparando download individual...", "preparing")

        def hook(data: dict) -> None:
            info = data.get("info_dict") or {}
            vid = str(info.get("id") or "")
            title = str(info.get("title") or "Vídeo")
            downloaded = data.get("downloaded_bytes") or 0
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            percent = round(downloaded * 100 / total, 1) if total else None
            with lock:
                job = jobs[job_id]
                if playlist_mode:
                    item = next((x for x in items if x["id"] == vid), None)
                    if item:
                        item["status"] = "processing" if data.get("status") == "finished" else "downloading"
                        item["progress"] = 100 if data.get("status") == "finished" else percent
                        job["current_title"] = item["title"]
                    done = sum(x["status"] == "complete" for x in items)
                    job["progress"] = round((done + (percent or 0) / 100) * 100 / len(items), 1)
                else:
                    job["progress"] = percent
                    job["current_title"] = title
                job["speed"] = data.get("_speed_str", "")
                job["status"] = "processing" if data.get("status") == "finished" else "downloading"
                job["activity"] = ("Convertendo/processando: " if data.get("status") == "finished" else "Baixando: ") + title
            if data.get("status") == "finished":
                event("Download recebido; iniciando processamento: " + title)

        def post_hook(data: dict) -> None:
            if data.get("status") != "finished":
                return
            info = data.get("info_dict") or {}
            vid = str(info.get("id") or "")
            title = str(info.get("title") or "Vídeo")
            with lock:
                for item in items:
                    if item["id"] == vid:
                        item["status"] = "complete"
                        item["progress"] = 100
                        break
                jobs[job_id]["completed"] = sum(x["status"] == "complete" for x in items)
            event("Arquivo processado: " + title)

        options = {
            "outtmpl": str(folder / "%(title).150B [%(id)s].%(ext)s"),
            "restrictfilenames": True,
            "noplaylist": True,

            "nooverwrites": True,
            "progress_hooks": [hook],
            "postprocessor_hooks": [post_hook],
            "quiet": True, "no_warnings": True,
            "retries": 5, "fragment_retries": 5, "concurrent_fragment_downloads": 1, "socket_timeout": 25,
            "max_filesize": 2 * 1024 * 1024 * 1024,
            "ignoreerrors": False,
        }
        if output_format in ("mp3", "original"):
            options["format"] = "bestaudio/best"
            if output_format == "mp3":
                options["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}]
        else:
            height = int(quality)
            options.update({"format": f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best",
                            "merge_output_format": "mp4",
                            "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}]})
        event("Iniciando transferência dos arquivos...", "downloading")
        if playlist_mode:
            def download_one(item: dict) -> None:
                event("Iniciando vídeo " + str(item["index"]) + ": " + item["title"])
                last_error = ""
                for attempt in range(1, 5):
                    try:
                        if attempt > 1:
                            with lock:
                                item["status"] = "pending"
                                item["progress"] = 0
                            event(f"Tentativa automática {attempt}/4: {item['title']}")
                        with YoutubeDL(options.copy()) as worker:
                            result = worker.download(["https://www.youtube.com/watch?v=" + item["id"]])
                        if result != 0 or item["status"] != "complete":
                            raise RuntimeError("O arquivo não foi confirmado como concluído.")
                        return
                    except Exception as exc:
                        last_error = str(exc)[:180]
                        if attempt < 4:
                            delay = min(30, 5 * (2 ** (attempt - 1)))
                            event(f"Falha em {item['title']}; nova tentativa automática em {delay}s.")
                            time.sleep(delay)
                with lock:
                    item["status"] = "skipped"
                event("Falha após 4 tentativas em " + item["title"] + ": " + last_error)

            # Two simultaneous videos, each with its own automatic retries.
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(download_one, item) for item in items]
                for future in as_completed(futures):
                    future.result()
        else:
            with YoutubeDL(options) as downloader:
                downloader.download([url])
        files = sorted(p.name for p in folder.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl")) and (platform == "youtube" or previous_files.get(p.name) != (p.stat().st_mtime_ns, p.stat().st_size)))
        if not files:
            raise RuntimeError("Nenhum arquivo final foi encontrado. Confira FFmpeg, acesso ao YouTube e mensagens acima.")
        if playlist_mode:
            for item in items:
                if item["status"] != "complete":
                    item["status"] = "skipped"
            succeeded = sum(item["status"] == "complete" for item in items)
            failed = [item for item in items if item["status"] == "skipped"]
            update_job(job_id, completed=succeeded, failed_ids=[item["id"] for item in failed])
            if failed:
                event(f"{succeeded}/{len(items)} arquivos concluídos; {len(failed)} não puderam ser baixados após 4 tentativas automáticas.", "partial")
            else:
                event(f"Concluído: {succeeded} arquivo(s) salvo(s).", "complete")
        else:
            event(f"Concluído: {len(files)} arquivo(s) salvo(s).", "complete")
        update_job(job_id, progress=100, files=files, playlist_name=playlist_name)
    except Exception as exc:
        event("Erro: " + str(exc)[:350], "error")
        update_job(job_id, error=str(exc)[:400])


@app.post("/api/audio/convert")
def convert_audio():
    """Convert a locally assembled WAV to MP3 with FFmpeg."""
    if shutil.which("ffmpeg") is None:
        return jsonify(error="FFmpeg não encontrado no PATH. Instale-o para exportar MP3."), 503
    uploaded = request.files.get("audio")
    if not uploaded or not uploaded.filename:
        return jsonify(error="Envie um arquivo WAV para conversão."), 400
    with tempfile.TemporaryDirectory(prefix="minhas-ferramentas-") as folder:
        source = Path(folder) / "input.wav"
        target = Path(folder) / "editado.mp3"
        uploaded.save(source)
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
             "-codec:a", "libmp3lame", "-b:a", "320k", str(target)],
            capture_output=True, text=True, timeout=180, check=False,
        )
        if result.returncode != 0 or not target.exists():
            return jsonify(error=(result.stderr or "Falha ao converter MP3.")[-350:]), 500
        return send_file(BytesIO(target.read_bytes()), mimetype="audio/mpeg", as_attachment=True, download_name="audio-editado.mp3")


@app.post("/api/audio/from-video")
def audio_from_video():
    """Extract audio from an uploaded local video as 320 kbps MP3."""
    if shutil.which("ffmpeg") is None:
        return jsonify(error="FFmpeg não encontrado no PATH."), 503
    uploaded = request.files.get("video")
    if not uploaded or not uploaded.filename:
        return jsonify(error="Selecione um arquivo de vídeo."), 400
    extension = Path(uploaded.filename).suffix.lower()
    if extension not in {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}:
        return jsonify(error="Formato de vídeo não suportado."), 400
    with tempfile.TemporaryDirectory(prefix="minhas-video-") as folder:
        source = Path(folder) / ("video" + extension)
        target = Path(folder) / "audio-extraido.mp3"
        uploaded.save(source)
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 "-i", str(source), "-vn", "-map", "0:a:0", "-codec:a", "libmp3lame",
                 "-b:a", "320k", str(target)],
                capture_output=True, text=True, timeout=300, check=False,
            )
        except subprocess.TimeoutExpired:
            return jsonify(error="A conversão ultrapassou o tempo limite de 5 minutos."), 504
        if result.returncode != 0 or not target.exists():
            return jsonify(error=(result.stderr or "Não foi possível extrair o áudio.")[-350:]), 400
        return send_file(BytesIO(target.read_bytes()), mimetype="audio/mpeg", as_attachment=True,
                         download_name="audio-extraido.mp3")


@app.post("/api/video/trim")
def trim_video():
    """Export a selected video interval, preserving video and audio."""
    if shutil.which("ffmpeg") is None:
        return jsonify(error="FFmpeg não encontrado no PATH."), 503
    uploaded = request.files.get("video")
    if not uploaded or not uploaded.filename:
        return jsonify(error="Selecione um vídeo."), 400
    extension = Path(uploaded.filename).suffix.lower()
    if extension not in {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}:
        return jsonify(error="Formato de vídeo não suportado."), 400
    try:
        start, end = float(request.form["start"]), float(request.form["end"])
    except (ValueError, KeyError):
        return jsonify(error="Informe início e fim válidos."), 400
    if not (0 <= start < end and end - start <= 7200):
        return jsonify(error="Intervalo inválido ou maior que duas horas."), 400
    with tempfile.TemporaryDirectory(prefix="minhas-video-trim-") as folder:
        source = Path(folder) / ("input" + extension)
        target = Path(folder) / "video-cortado.mp4"
        uploaded.save(source)
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 "-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end-start:.3f}",
                 "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                 "-movflags", "+faststart", str(target)],
                capture_output=True, text=True, timeout=600, check=False,
            )
        except subprocess.TimeoutExpired:
            return jsonify(error="O corte excedeu o tempo limite de 10 minutos."), 504
        if result.returncode != 0 or not target.exists():
            return jsonify(error=(result.stderr or "Não foi possível cortar o vídeo.")[-400:]), 400
        return send_file(BytesIO(target.read_bytes()), mimetype="video/mp4",
                         as_attachment=True, download_name="video-cortado.mp4")


@app.errorhandler(413)
def upload_too_large(error):
    return jsonify(error="Arquivo muito grande. O limite atual é 150 MB."), 413


@app.get("/")
def home():
    return render_template("index.html")


def _tag_text(tags, keys):
    for key in keys:
        try:
            value = tags.get(key)
            if value:
                if isinstance(value, list):
                    value = value[0]
                return str(value)
        except (AttributeError, TypeError, KeyError):
            continue
    return ""


@lru_cache(maxsize=2048)
def identify_local_audio(path_string: str, mtime: float):
    from mutagen import File as AudioFile
    path = Path(path_string)
    title, artist, album = "", "", ""
    try:
        audio = AudioFile(path, easy=True)
        if audio and audio.tags:
            title = _tag_text(audio.tags, ("title",))
            artist = _tag_text(audio.tags, ("artist", "albumartist"))
            album = _tag_text(audio.tags, ("album",))
    except Exception:
        pass
    stem = re.sub(r"\s*\[[A-Za-z0-9_-]{11}\]$", "", path.stem).replace("_", " ").strip()
    if not title:
        if " - " in stem:
            guessed_artist, guessed_title = stem.split(" - ", 1)
            artist = artist or guessed_artist.strip()
            title = guessed_title.strip()
        else:
            title = stem
    return {"title": title, "artist": artist, "album": album,
            "identified": bool(album or artist)}


IMAGE_FORMATS = {"png": "PNG", "jpg": "JPEG", "webp": "WEBP", "bmp": "BMP", "tiff": "TIFF", "gif": "GIF", "avif": "AVIF"}
IMAGE_MAX_PIXELS = 45_000_000
Image.MAX_IMAGE_PIXELS = IMAGE_MAX_PIXELS


def _image_process(upload, target: str, quality: int) -> tuple[str, bytes]:
    if not upload.filename or Path(upload.filename).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif"}:
        raise ValueError("Selecione um arquivo de imagem válido.")
    raw = upload.read(35 * 1024 * 1024 + 1)
    if len(raw) > 35 * 1024 * 1024:
        raise ValueError("A imagem excede 35 MB.")
    try:
        with Image.open(BytesIO(raw)) as original:
            original.verify()
        with Image.open(BytesIO(raw)) as original:
            if original.width * original.height > IMAGE_MAX_PIXELS:
                raise ValueError("Imagem grande demais para processar.")
            image = ImageOps.exif_transpose(original)
            image.seek(0)
            image.load()
            image = image.copy()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Imagem inválida ou formato não suportado.") from exc
    fmt = IMAGE_FORMATS[target]
    if fmt == "JPEG":
        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, "#ffffff")
            background.paste(rgba, mask=rgba.getchannel("A"))
            image = background
        else:
            image = image.convert("RGB")
    elif fmt in ("BMP",):
        image = image.convert("RGB")
    elif fmt in ("PNG", "WEBP", "TIFF", "AVIF") and image.mode not in ("RGB", "RGBA", "L", "LA"):
        image = image.convert("RGBA")
    elif fmt == "GIF":
        image = image.convert("P", palette=Image.Palette.ADAPTIVE)
    output = BytesIO()
    kwargs = {"quality": quality} if fmt in ("JPEG", "WEBP", "AVIF") else {}
    if fmt == "PNG":
        kwargs["optimize"] = True
    try:
        image.save(output, format=fmt, **kwargs)
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError("Este formato não está disponível nesta instalação do Pillow.") from exc
    filename = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(upload.filename).stem)[:90] or "imagem"
    return filename + "." + target, output.getvalue()


@app.post("/api/images/process")
def process_images():
    target = request.form.get("format", "png").lower()
    files = request.files.getlist("images")
    if target not in IMAGE_FORMATS:
        return jsonify(error="Opção de processamento inválida."), 400
    if not files or len(files) > 30:
        return jsonify(error="Envie entre 1 e 30 imagens."), 400
    try:
        quality = int(request.form.get("quality", "90"))
    except ValueError:
        return jsonify(error="Parâmetros inválidos."), 400
    if not 50 <= quality <= 100:
        return jsonify(error="Qualidade inválida."), 400
    results, failures = [], []
    for upload in files:
        try:
            results.append(_image_process(upload, target, quality))
        except ValueError as exc:
            failures.append(f"{upload.filename}: {exc}")
    if not results:
        return jsonify(error="; ".join(failures[:5]) or "Nenhuma imagem processada."), 400
    if len(results) == 1 and len(files) == 1:
        name, data = results[0]
        response = send_file(BytesIO(data), as_attachment=True, download_name=name, mimetype="application/octet-stream")
    else:
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            seen = set()
            for name, data in results:
                base = Path(name)
                candidate = name
                counter = 2
                while candidate in seen:
                    candidate = f"{base.stem}_{counter}{base.suffix}"
                    counter += 1
                seen.add(candidate)
                archive.writestr(candidate, data)
            if failures:
                archive.writestr("erros.txt", "\\n".join(failures))
        buffer.seek(0)
        response = send_file(buffer, as_attachment=True, download_name="imagens_processadas.zip", mimetype="application/zip")
    response.headers["X-Images-Processed"] = str(len(results))
    response.headers["X-Images-Failed"] = str(len(failures))
    return response


@app.get("/api/library")
def library_files():
    entries = []
    extensions = {".mp3", ".mp4", ".m4a", ".webm", ".opus", ".flac", ".wav", ".mkv"}
    for platform_dir in DOWNLOADS.iterdir():
        if not platform_dir.is_dir():
            continue
        for path in platform_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in extensions:
                continue
            relative = path.relative_to(DOWNLOADS).as_posix()
            stat = path.stat()
            metadata = identify_local_audio(str(path), stat.st_mtime) if path.suffix.lower() in {".mp3", ".m4a", ".opus", ".flac", ".wav"} else {"title": path.stem, "artist": "", "album": "", "identified": False}
            entries.append({**metadata, "name": path.name, "platform": platform_dir.name,
                            "path": relative, "size": stat.st_size,
                            "modified": stat.st_mtime, "type": "audio" if path.suffix.lower() in {".mp3", ".m4a", ".opus", ".flac", ".wav"} else "video"})
    entries.sort(key=lambda item: item["modified"], reverse=True)
    return jsonify(items=entries[:1000], total=len(entries))


@app.get("/api/library/file/<path:filename>")
def library_file(filename: str):
    from flask import send_from_directory
    return send_from_directory(DOWNLOADS, filename, conditional=True)


@app.post("/api/download")
def create_download():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url", "")).strip()
    output_format = str(payload.get("format", "mp4")).lower()
    quality = str(payload.get("quality", "1080"))
    platform = str(payload.get("platform", "")).lower()
    full_playlist = payload.get("full_playlist") is True
    selected_ids = payload.get("selected_ids")
    capture_token = payload.get("capture_token")
    if not allowed_url(url, platform):
        return jsonify(error="Informe uma URL pública da rede selecionada (YouTube, TikTok, Instagram ou X/Twitter)."), 400
    if output_format not in ("mp3", "mp4", "original") or quality not in ("360", "480", "720", "1080", "1440", "2160"):
        return jsonify(error="Formato ou qualidade inválidos."), 400
    if full_playlist and (platform != "youtube" or not playlist_link(url)):
        return jsonify(error="Para baixar uma playlist, informe um link do YouTube com identificador de playlist."), 400
    if selected_ids is not None and (not full_playlist or not isinstance(selected_ids, list) or not selected_ids or len(selected_ids) > 5000 or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", v) for v in selected_ids)):
        return jsonify(error="Seleção de vídeos inválida."), 400
    if capture_token is not None:
        with lock:
            captured = captured_playlists.get(capture_token)
        if not full_playlist or not captured or captured["url"] != url or selected_ids is None or not set(selected_ids).issubset({x["id"] for x in captured["items"]}):
            return jsonify(error="A seleção não corresponde à captura do navegador."), 400
    job_id = uuid.uuid4().hex
    update_job_initial = {"url": url, "format": output_format, "quality": quality, "full_playlist": full_playlist, "capture_token": capture_token, "selected_ids": selected_ids, "id": job_id, "platform": platform, "status": "queued", "progress": 0, "files": [], "error": "", "events": [], "items": [], "activity": "Na fila", "total": 0, "completed": 0}
    with lock:
        jobs[job_id] = update_job_initial
    threading.Thread(target=run_download, args=(job_id, url, output_format, quality, platform, full_playlist, selected_ids, capture_token), daemon=True).start()
    return jsonify(id=job_id), 202


@app.post("/api/download/<job_id>/retry")
def retry_failed_downloads(job_id: str):
    with lock:
        previous = jobs.get(job_id)
        if not previous:
            return jsonify(error="Tarefa não encontrada."), 404
        if previous.get("status") != "partial" or not previous.get("failed_ids"):
            return jsonify(error="Esta tarefa não possui downloads pendentes de nova tentativa."), 400
        ids = list(previous["failed_ids"])
        url = previous["url"]
        platform = previous["platform"]
        output_format = previous["format"]
        quality = previous["quality"]
        capture_token = previous.get("capture_token")
        previous_items = [dict(item) for item in previous["items"] if item["id"] in ids]
        playlist_name = previous.get("playlist_name", "")
    retry_id = uuid.uuid4().hex
    with lock:
        jobs[retry_id] = {"id": retry_id, "url": url, "platform": platform, "format": output_format,
                          "quality": quality, "full_playlist": True, "selected_ids": ids,
                          "capture_token": capture_token, "status": "queued", "progress": 0,
                          "files": [], "error": "", "events": [], "items": [],
                          "activity": "Repetindo arquivos que falharam", "total": 0, "completed": 0}
    threading.Thread(target=run_download, args=(retry_id, url, output_format, quality, platform, True, ids, capture_token), daemon=True).start()
    return jsonify(id=retry_id), 202


@app.post("/api/download/<job_id>/open-folder")
def open_download_folder(job_id: str):
    with lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify(error="Download não encontrado."), 404
        platform = job.get("platform", "")
        playlist_name = job.get("playlist_name", "")
        if job.get("status") not in ("complete", "partial") or not job.get("files"):
            return jsonify(error="A pasta estará disponível após o download."), 409
    if platform not in PLATFORM_HOSTS:
        return jsonify(error="Plataforma inválida."), 400
    base = (DOWNLOADS / platform / job_id).resolve() if platform == "youtube" else (DOWNLOADS / platform).resolve()
    folder = (base / playlist_name).resolve() if playlist_name and platform == "youtube" else base
    if not folder.is_relative_to(base) or not folder.is_dir():
        return jsonify(error="Pasta não encontrada."), 404
    try:
        if sys.platform == "win32":
            os.startfile(str(folder))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
    except (OSError, RuntimeError) as exc:
        return jsonify(error="Não foi possível abrir a pasta: " + str(exc)[:150]), 500
    return jsonify(ok=True)


@app.get("/api/download/<job_id>")
def download_status(job_id: str):
    with lock:
        job = jobs.get(job_id)
        return (jsonify(dict(job)), 200) if job else (jsonify(error="Tarefa não encontrada."), 404)


if __name__ == "__main__":
    print("Minhas Ferramentas: http://127.0.0.1:8766")
    app.run(host="127.0.0.1", port=8766, debug=False, threaded=True)
