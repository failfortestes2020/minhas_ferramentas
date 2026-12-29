"""Minhas Ferramentas - servidor local de downloads."""
from __future__ import annotations

import threading
import shutil
import subprocess
import tempfile
import uuid
import re
from io import BytesIO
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


def run_download(job_id: str, url: str, output_format: str, quality: str, platform: str, full_playlist: bool = False) -> None:
    folder = DOWNLOADS / platform / job_id
    folder.mkdir(parents=True, exist_ok=True)
    playlist_mode = platform == "youtube" and full_playlist
    playlist_name = ""
    if playlist_mode:
        try:
            with YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                            "skip_download": True, "noplaylist": False,
                            "socket_timeout": 20}) as probe:
                info = probe.extract_info(url, download=False)
            if not info or info.get("_type") != "playlist":
                raise RuntimeError("O link não retornou uma playlist válida.")
            playlist_name = re.sub(r'[<>:"/\\|?*\\x00-\\x1f]', "_",
                                   info.get("title") or "Playlist sem nome").strip(" .")[:110] or "Playlist"
            folder = folder / playlist_name
            folder.mkdir(parents=True, exist_ok=True)
            update_job(job_id, playlist_name=playlist_name)
        except Exception as exc:
            update_job(job_id, status="error", error="Não foi possível identificar a playlist: " + str(exc)[:300])
            return

    def hook(data: dict) -> None:
        if data.get("status") == "downloading":
            downloaded = data.get("downloaded_bytes", 0)
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            percent = round(downloaded * 100 / total, 1) if total else None
            update_job(job_id, status="downloading", progress=percent, speed=data.get("_speed_str", ""))
        elif data.get("status") == "finished":
            update_job(job_id, status="processing", progress=100)

    height = int(quality)
    options = {
        "outtmpl": str(folder / ("%(playlist_index)03d - %(title).150B [%(id)s].%(ext)s" if playlist_mode else "%(title).150B [%(id)s].%(ext)s")),
        "restrictfilenames": True,
        "noplaylist": not playlist_mode,
        "nooverwrites": True,
        "progress_hooks": [hook],
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 20,
        "max_filesize": 2 * 1024 * 1024 * 1024,
        "ignoreerrors": playlist_mode,
    }
    if output_format in ("mp3", "original"):
        options.update({"format": "bestaudio/best"})
        if output_format == "mp3":
            options["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}]
    else:
        options.update({
            "format": f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best",
            "merge_output_format": "mp4",
            "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
        })

    try:
        update_job(job_id, status="downloading")
        with YoutubeDL(options) as downloader:
            downloader.download([url])
        files = [p.name for p in folder.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
        if not files:
            raise RuntimeError("O download terminou, mas nenhum arquivo final foi encontrado.")
        update_job(job_id, status="complete", progress=100, files=sorted(files), playlist_name=playlist_name)
    except Exception as exc:
        update_job(job_id, status="error", error=str(exc)[:400])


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


@app.post("/api/download")
def create_download():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url", "")).strip()
    output_format = str(payload.get("format", "mp4")).lower()
    quality = str(payload.get("quality", "1080"))
    platform = str(payload.get("platform", "")).lower()
    full_playlist = payload.get("full_playlist") is True
    if not allowed_url(url, platform):
        return jsonify(error="Informe uma URL pública da rede selecionada (YouTube, TikTok, Instagram ou X/Twitter)."), 400
    if output_format not in ("mp3", "mp4", "original") or quality not in ("360", "480", "720", "1080", "1440", "2160"):
        return jsonify(error="Formato ou qualidade inválidos."), 400
    if full_playlist and (platform != "youtube" or not playlist_link(url)):
        return jsonify(error="Para baixar uma playlist, informe um link do YouTube com identificador de playlist."), 400
    job_id = uuid.uuid4().hex
    update_job_initial = {"id": job_id, "platform": platform, "status": "queued", "progress": 0, "files": [], "error": ""}
    with lock:
        jobs[job_id] = update_job_initial
    threading.Thread(target=run_download, args=(job_id, url, output_format, quality, platform, full_playlist), daemon=True).start()
    return jsonify(id=job_id), 202


@app.get("/api/download/<job_id>")
def download_status(job_id: str):
    with lock:
        job = jobs.get(job_id)
        return (jsonify(dict(job)), 200) if job else (jsonify(error="Tarefa não encontrada."), 404)


if __name__ == "__main__":
    print("Minhas Ferramentas: http://127.0.0.1:8766")
    app.run(host="127.0.0.1", port=8766, debug=False, threaded=True)
