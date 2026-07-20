import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from deep_translator import GoogleTranslator
from flask import Flask, jsonify, render_template, request, send_file
from faster_whisper import WhisperModel
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.utils import secure_filename

APP_TITLE = "Subtitle Extractor Pro"
BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", "/tmp/subtitle_extractor_pro/uploads"))
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/tmp/subtitle_extractor_pro/outputs"))
MODEL_NAME = os.environ.get("WHISPER_MODEL", "base")
DEVICE = os.environ.get("WHISPER_DEVICE", "cpu")
COMPUTE_TYPE = os.environ.get("WHISPER_COMPUTE_TYPE", "int8")
MAX_CONTENT_LENGTH_MB = int(os.environ.get("MAX_CONTENT_LENGTH_MB", "1024"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "1"))
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
YTDLP_COOKIES_PATH = os.environ.get("YTDLP_COOKIES_PATH", "").strip()
YTDLP_FORMAT = os.environ.get("YTDLP_FORMAT", "bestaudio/best")

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_TRANSLATION_TARGETS = {
    "none": None,
    "ko": "ko",
    "en": "en",
    "ja": "ja",
    "zh-CN": "zh-CN",
    "zh-TW": "zh-TW",
    "es": "es",
    "fr": "fr",
    "de": "de",
}

SOURCE_LANGUAGE_OPTIONS = {
    "": None,
    "auto": None,
    "ko": "ko",
    "en": "en",
    "ja": "ja",
    "zh": "zh",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH_MB * 1024 * 1024

executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
jobs: Dict[str, Dict[str, Any]] = {}
job_lock = threading.Lock()

_whisper_model: Optional[WhisperModel] = None
_diarization_pipeline = None
_diarization_lock = threading.Lock()


class ProcessingError(Exception):
    pass


def update_job(job_id: str, **kwargs: Any) -> None:
    with job_lock:
        if job_id in jobs:
            jobs[job_id].update(kwargs)


def create_job_record(job_id: str, original_name: str, source_mode: str) -> None:
    with job_lock:
        jobs[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress": 0,
            "step": "업로드 대기",
            "error": None,
            "original_name": original_name,
            "source_mode": source_mode,
            "result": None,
        }


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with job_lock:
        job = jobs.get(job_id)
        return dict(job) if job else None


def get_whisper_model() -> WhisperModel:
    global _whisper_model
    if _whisper_model is None:
        _whisper_model = WhisperModel(MODEL_NAME, device=DEVICE, compute_type=COMPUTE_TYPE)
    return _whisper_model


def get_diarization_pipeline():
    global _diarization_pipeline
    if _diarization_pipeline is not None:
        return _diarization_pipeline

    if not HF_TOKEN:
        raise ProcessingError(
            "화자 분리를 사용하려면 서버 환경변수 HF_TOKEN(Hugging Face access token)이 필요합니다."
        )

    with _diarization_lock:
        if _diarization_pipeline is not None:
            return _diarization_pipeline

        try:
            from pyannote.audio import Pipeline
        except Exception as exc:
            raise ProcessingError(f"pyannote.audio 로드 실패: {exc}") from exc

        _diarization_pipeline = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            use_auth_token=HF_TOKEN,
        )
        return _diarization_pipeline


def ensure_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise ProcessingError("ffmpeg가 설치되어 있지 않습니다.")


def ensure_yt_dlp() -> None:
    cmd = [sys.executable, "-m", "yt_dlp", "--version"]
    result = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")
    if result.returncode != 0:
        raise ProcessingError(
            "yt-dlp가 설치되어 있지 않습니다. requirements.txt에 yt-dlp를 추가하고 재배포하세요."
        )


def detect_js_runtime_args() -> List[str]:
    """
    yt-dlp YouTube 추출용 JS runtime을 자동 감지합니다.
    우선순위: deno -> node -> quickjs(qjs/quickjs)
    """
    if shutil.which("deno"):
        return []

    if shutil.which("node"):
        return ["--js-runtimes", "node"]

    if shutil.which("qjs") or shutil.which("quickjs"):
        return ["--js-runtimes", "quickjs"]

    raise ProcessingError(
        "유튜브 다운로드용 JavaScript runtime이 없습니다. "
        "Dockerfile에 Deno 설치 후 재배포하세요."
    )


def validate_youtube_url(url: str) -> bool:
    lowered = (url or "").strip().lower()
    return (
        lowered.startswith("https://www.youtube.com/")
        or lowered.startswith("https://youtube.com/")
        or lowered.startswith("https://youtu.be/")
        or lowered.startswith("https://m.youtube.com/")
    )


def parse_bool(value: Any) -> bool:
    return str(value).lower() in {"1", "true", "on", "yes"}


def parse_fps(value: str) -> float:
    try:
        fps = float(value)
    except Exception as exc:
        raise ProcessingError("FPS 값이 올바르지 않습니다.") from exc

    if fps <= 0 or fps > 120:
        raise ProcessingError("FPS는 0보다 크고 120 이하여야 합니다.")
    return fps


def parse_start_tc(tc: str, fps: float) -> int:
    parts = tc.strip().replace(";", ":").split(":")
    if len(parts) != 4:
        raise ProcessingError("시작 타임코드는 HH:MM:SS:FF 형식이어야 합니다.")

    try:
        hh, mm, ss, ff = [int(part) for part in parts]
    except Exception as exc:
        raise ProcessingError("시작 타임코드 값이 올바르지 않습니다.") from exc

    if mm >= 60 or ss >= 60 or ff < 0:
        raise ProcessingError("시작 타임코드 값이 범위를 벗어났습니다.")

    fps_int = max(1, round(fps))
    if ff >= fps_int:
        raise ProcessingError(f"프레임 값 FF는 {fps_int - 1} 이하여야 합니다.")

    return ((hh * 3600) + (mm * 60) + ss) * fps_int + ff


def seconds_to_timestamp(seconds: float, decimal_marker: str = ",") -> str:
    total_ms = int(round(seconds * 1000))
    hours = total_ms // 3_600_000
    total_ms -= hours * 3_600_000
    minutes = total_ms // 60_000
    total_ms -= minutes * 60_000
    secs = total_ms // 1000
    total_ms -= secs * 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{decimal_marker}{total_ms:03d}"


def frames_to_tc(total_frames: int, fps: float) -> str:
    fps_int = max(1, round(fps))
    hours = total_frames // (fps_int * 3600)
    total_frames %= fps_int * 3600
    minutes = total_frames // (fps_int * 60)
    total_frames %= fps_int * 60
    seconds = total_frames // fps_int
    frames = total_frames % fps_int
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}"


def seconds_to_tc(seconds: float, fps: float, start_tc_frames: int) -> str:
    absolute_frames = start_tc_frames + int(round(seconds * max(1, round(fps))))
    return frames_to_tc(absolute_frames, fps)


def extract_audio(input_path: Path, output_wav: Path) -> None:
    ensure_ffmpeg()
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(output_wav),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")
    if result.returncode != 0:
        raise ProcessingError(f"오디오 추출 실패: {(result.stderr or result.stdout)[:800]}")


def download_youtube_media(
    youtube_url: str,
    job_dir: Path,
    cookies_path: Optional[Path] = None,
) -> Tuple[Path, str]:
    ensure_yt_dlp()

    output_template = job_dir / "youtube_source.%(ext)s"
    runtime_args = detect_js_runtime_args()

    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "-f",
        YTDLP_FORMAT,
        "--restrict-filenames",
        "-o",
        str(output_template),
    ]

    if runtime_args:
        cmd.extend(runtime_args)

    if cookies_path and cookies_path.exists():
        cmd.extend(["--cookies", str(cookies_path)])
    elif YTDLP_COOKIES_PATH:
        env_cookie_path = Path(YTDLP_COOKIES_PATH)
        if env_cookie_path.exists():
            cmd.extend(["--cookies", str(env_cookie_path)])

    cmd.append(youtube_url)

    result = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")

    if result.returncode != 0:
        stderr = (result.stderr or result.stdout or "")[:2000]
        raise ProcessingError(
            "유튜브 다운로드 실패. 연령 제한/지역 제한/봇 차단 영상일 수 있습니다. "
            "필요하면 cookies.txt를 함께 업로드해 보세요. "
            f"상세 오류: {stderr}"
        )

    candidates = [
        p for p in job_dir.glob("youtube_source.*")
        if p.is_file() and p.suffix not in {".part", ".ytdl"}
    ]

    if not candidates:
        raise ProcessingError("유튜브 다운로드 결과 파일을 찾지 못했습니다.")

    media_path = max(candidates, key=lambda p: p.stat().st_size)
    return media_path, media_path.name


def normalize_word_timestamps(segment: Any) -> List[Dict[str, Any]]:
    words = []
    for word in getattr(segment, "words", []) or []:
        words.append(
            {
                "start": round(float(getattr(word, "start", 0.0) or 0.0), 3),
                "end": round(float(getattr(word, "end", 0.0) or 0.0), 3),
                "word": str(getattr(word, "word", "")).strip(),
                "probability": round(float(getattr(word, "probability", 0.0) or 0.0), 4),
            }
        )
    return words


def build_segment_dicts(segments_iter: Any) -> List[Dict[str, Any]]:
    segments: List[Dict[str, Any]] = []
    for idx, segment in enumerate(segments_iter, start=1):
        segments.append(
            {
                "index": idx,
                "start": round(float(segment.start), 3),
                "end": round(float(segment.end), 3),
                "text": str(segment.text).strip(),
                "speaker": "SPK_01",
                "translation": "",
                "words": normalize_word_timestamps(segment),
            }
        )
    return segments


def assign_speakers_to_segments(segments: List[Dict[str, Any]], audio_path: Path) -> None:
    pipeline = get_diarization_pipeline()
    diarization = pipeline(str(audio_path))
    diarization_turns: List[Tuple[float, float, str]] = []

    for turn, _, speaker in diarization.itertracks(yield_label=True):
        diarization_turns.append((float(turn.start), float(turn.end), str(speaker)))

    speaker_map: Dict[str, str] = {}
    speaker_counter = 1

    for seg in segments:
        best_label = "SPEAKER_01"
        best_overlap = 0.0

        for start, end, label in diarization_turns:
            overlap = max(0.0, min(seg["end"], end) - max(seg["start"], start))
            if overlap > best_overlap:
                best_overlap = overlap
                best_label = label

        if best_label not in speaker_map:
            speaker_map[best_label] = f"SPK_{speaker_counter:02d}"
            speaker_counter += 1

        seg["speaker"] = speaker_map[best_label]


def translate_segments(segments: List[Dict[str, Any]], target_language: str) -> None:
    translator = GoogleTranslator(source="auto", target=target_language)
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            seg["translation"] = ""
            continue
        try:
            seg["translation"] = translator.translate(text) or ""
        except Exception:
            seg["translation"] = ""


def subtitle_line(seg: Dict[str, Any], bilingual: bool) -> str:
    source_text = seg.get("text", "").strip()
    translated = seg.get("translation", "").strip()
    speaker = seg.get("speaker", "").strip()
    prefix = f"[{speaker}] " if speaker else ""

    if bilingual and translated:
        return f"{prefix}{source_text}\n{translated}"
    return f"{prefix}{translated or source_text}"


def write_srt(segments: List[Dict[str, Any]], path: Path, bilingual: bool) -> None:
    lines: List[str] = []
    for seg in segments:
        lines.extend(
            [
                str(seg["index"]),
                f"{seconds_to_timestamp(seg['start'], ',')} --> {seconds_to_timestamp(seg['end'], ',')}",
                subtitle_line(seg, bilingual),
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


def write_vtt(segments: List[Dict[str, Any]], path: Path, bilingual: bool) -> None:
    lines: List[str] = ["WEBVTT", ""]
    for seg in segments:
        lines.extend(
            [
                f"{seconds_to_timestamp(seg['start'], '.')} --> {seconds_to_timestamp(seg['end'], '.')}",
                subtitle_line(seg, bilingual),
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


def write_plain_text(segments: List[Dict[str, Any]], path: Path) -> None:
    lines = []
    for seg in segments:
        speaker = seg.get("speaker", "")
        prefix = f"[{speaker}] " if speaker else ""
        lines.append(f"{prefix}{seg.get('text', '').strip()}")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_translation_text(segments: List[Dict[str, Any]], path: Path) -> None:
    lines = []
    for seg in segments:
        speaker = seg.get("speaker", "")
        prefix = f"[{speaker}] " if speaker else ""
        lines.append(f"{prefix}{(seg.get('translation') or seg.get('text') or '').strip()}")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_timecoded_script(
    segments: List[Dict[str, Any]],
    path: Path,
    fps: float,
    start_tc_frames: int,
) -> None:
    blocks = []
    for seg in segments:
        start_tc = seconds_to_tc(seg["start"], fps, start_tc_frames)
        end_tc = seconds_to_tc(seg["end"], fps, start_tc_frames)
        speaker = seg.get("speaker", "")
        header = f"[{start_tc} - {end_tc}] {speaker}".strip()
        text = seg.get("text", "").strip()
        translated = seg.get("translation", "").strip()

        if translated:
            blocks.append(f"{header}\n{text}\n{translated}")
        else:
            blocks.append(f"{header}\n{text}")

    path.write_text("\n\n".join(blocks), encoding="utf-8")


def write_csv_script(
    segments: List[Dict[str, Any]],
    path: Path,
    fps: float,
    start_tc_frames: int,
) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["index", "start_sec", "end_sec", "start_tc", "end_tc", "speaker", "text", "translation"]
        )
        for seg in segments:
            writer.writerow(
                [
                    seg["index"],
                    seg["start"],
                    seg["end"],
                    seconds_to_tc(seg["start"], fps, start_tc_frames),
                    seconds_to_tc(seg["end"], fps, start_tc_frames),
                    seg.get("speaker", ""),
                    seg.get("text", ""),
                    seg.get("translation", ""),
                ]
            )


def write_json_payload(
    segments: List[Dict[str, Any]],
    path: Path,
    *,
    fps: float,
    start_tc: str,
    detected_language: str,
    translated_to: Optional[str],
    diarization_enabled: bool,
) -> None:
    payload = {
        "meta": {
            "fps": fps,
            "start_timecode": start_tc,
            "detected_language": detected_language,
            "translated_to": translated_to,
            "speaker_diarization": diarization_enabled,
        },
        "segments": [],
    }

    start_tc_frames = parse_start_tc(start_tc, fps)

    for seg in segments:
        payload["segments"].append(
            {
                "index": seg["index"],
                "speaker": seg.get("speaker", ""),
                "start_sec": seg["start"],
                "end_sec": seg["end"],
                "start_tc": seconds_to_tc(seg["start"], fps, start_tc_frames),
                "end_tc": seconds_to_tc(seg["end"], fps, start_tc_frames),
                "text": seg.get("text", ""),
                "translation": seg.get("translation", ""),
                "words": seg.get("words", []),
            }
        )

    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def zip_outputs(job_dir: Path, output_zip_path: Path) -> None:
    import zipfile

    with zipfile.ZipFile(output_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in job_dir.iterdir():
            if path.name == output_zip_path.name or path.is_dir():
                continue
            zf.write(path, arcname=path.name)


def process_job(job_id: str, input_path: Path, options: Dict[str, Any]) -> None:
    job_dir = OUTPUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    audio_path = job_dir / "audio.wav"
    media_path = input_path

    try:
        if options["source_mode"] == "youtube":
            update_job(job_id, status="processing", progress=10, step="유튜브 오디오 다운로드 중")

            cookies_path = Path(options["cookies_path"]) if options.get("cookies_path") else None
            youtube_url = options["youtube_url"]

            if not youtube_url and input_path.exists():
                youtube_url = input_path.read_text(encoding="utf-8").strip()

            media_path, downloaded_name = download_youtube_media(
                youtube_url,
                job_dir,
                cookies_path=cookies_path,
            )
            update_job(job_id, original_name=downloaded_name)

        update_job(job_id, status="processing", progress=28, step="오디오 추출 중")
        extract_audio(media_path, audio_path)

        update_job(job_id, progress=48, step="Whisper 전사 중")
        model = get_whisper_model()
        segments_iter, info = model.transcribe(
            str(audio_path),
            language=options["source_language"],
            vad_filter=True,
            beam_size=5,
            word_timestamps=True,
            task="transcribe",
        )
        segments = build_segment_dicts(segments_iter)
        detected_language = str(getattr(info, "language", "") or "")

        if not segments:
            raise ProcessingError("음성을 인식하지 못했습니다.")

        if options["enable_diarization"]:
            update_job(job_id, progress=68, step="화자 분리 중")
            assign_speakers_to_segments(segments, audio_path)
        else:
            for seg in segments:
                seg["speaker"] = ""

        if options["translation_target"]:
            update_job(job_id, progress=80, step="자막 번역 중")
            translate_segments(segments, options["translation_target"])

        update_job(job_id, progress=90, step="결과 파일 생성 중")
        start_tc_frames = parse_start_tc(options["start_tc"], options["fps"])

        plain_text_path = job_dir / "transcript.txt"
        translated_text_path = job_dir / "translated_transcript.txt"
        timecoded_path = job_dir / "timecoded_script.txt"
        srt_path = job_dir / "subtitles.srt"
        vtt_path = job_dir / "subtitles.vtt"
        csv_path = job_dir / "script.csv"
        json_path = job_dir / "transcript.json"
        archive_path = job_dir / "deliverables.zip"

        write_plain_text(segments, plain_text_path)

        if options["translation_target"]:
            write_translation_text(segments, translated_text_path)

        write_timecoded_script(segments, timecoded_path, options["fps"], start_tc_frames)
        write_srt(segments, srt_path, options["bilingual_subtitles"])
        write_vtt(segments, vtt_path, options["bilingual_subtitles"])
        write_csv_script(segments, csv_path, options["fps"], start_tc_frames)
        write_json_payload(
            segments,
            json_path,
            fps=options["fps"],
            start_tc=options["start_tc"],
            detected_language=detected_language,
            translated_to=options["translation_target"],
            diarization_enabled=options["enable_diarization"],
        )
        zip_outputs(job_dir, archive_path)

        preview_lines = []
        for seg in segments[:8]:
            start_tc = seconds_to_tc(seg["start"], options["fps"], start_tc_frames)
            speaker = f"[{seg['speaker']}] " if seg.get("speaker") else ""
            preview = f"{start_tc} {speaker}{seg['text']}"
            if seg.get("translation"):
                preview += f"\n→ {seg['translation']}"
            preview_lines.append(preview)

        files = [
            {"label": "전체 ZIP", "filename": archive_path.name},
            {"label": "원문 TXT", "filename": plain_text_path.name},
            {"label": "타임코드 스크립트", "filename": timecoded_path.name},
            {"label": "SRT", "filename": srt_path.name},
            {"label": "VTT", "filename": vtt_path.name},
            {"label": "CSV", "filename": csv_path.name},
            {"label": "JSON(단어 타임스탬프)", "filename": json_path.name},
        ]

        if options["translation_target"]:
            files.insert(2, {"label": "번역 TXT", "filename": translated_text_path.name})

        current_job = get_job(job_id) or {}
        original_name = current_job.get("original_name", "")

        result = {
            "original_name": original_name,
            "detected_language": detected_language or "auto",
            "source_mode": options["source_mode"],
            "speaker_diarization": options["enable_diarization"],
            "translation_target": options["translation_target"] or "없음",
            "fps": options["fps"],
            "start_tc": options["start_tc"],
            "used_cookies": bool(options.get("cookies_path")),
            "preview": "\n\n".join(preview_lines),
            "files": [
                {
                    "label": item["label"],
                    "url": f"/download/{job_id}/{item['filename']}",
                }
                for item in files
            ],
        }

        update_job(job_id, status="done", progress=100, step="완료", result=result)

    except Exception as exc:
        update_job(job_id, status="error", progress=100, step="실패", error=str(exc))

    finally:
        try:
            if input_path.exists():
                input_path.unlink(missing_ok=True)
        except Exception:
            pass

        cookies_path_str = options.get("cookies_path", "")
        if cookies_path_str:
            try:
                Path(cookies_path_str).unlink(missing_ok=True)
            except Exception:
                pass


def is_api_request() -> bool:
    return request.path.startswith("/api/")


@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(error):
    message = f"업로드 파일이 너무 큽니다. 현재 최대 업로드 크기는 {MAX_CONTENT_LENGTH_MB}MB 입니다."
    if is_api_request():
        return jsonify({"ok": False, "error": message}), 413
    return message, 413


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    if is_api_request():
        return jsonify(
            {"ok": False, "error": error.description or "요청 처리 중 오류가 발생했습니다."}
        ), error.code
    return error


@app.errorhandler(Exception)
def handle_unexpected_exception(error):
    if is_api_request():
        return jsonify({"ok": False, "error": f"서버 내부 오류: {str(error)}"}), 500
    raise error


@app.route("/")
def index():
    return render_template("index.html", title=APP_TITLE, model_name=MODEL_NAME)


@app.post("/api/jobs")
def create_job():
    source_mode = (request.form.get("source_mode") or "upload").strip()
    youtube_url = (request.form.get("youtube_url") or "").strip()
    uploaded = request.files.get("video")
    uploaded_cookies = request.files.get("cookies_file")

    if source_mode not in {"upload", "youtube"}:
        return jsonify({"ok": False, "error": "입력 방식이 올바르지 않습니다."}), 400

    if source_mode == "upload":
        if not uploaded or not uploaded.filename:
            return jsonify({"ok": False, "error": "업로드할 영상 또는 오디오 파일을 선택해 주세요."}), 400
        original_name = secure_filename(uploaded.filename) or f"upload-{uuid.uuid4().hex}.bin"
    else:
        if not youtube_url:
            return jsonify({"ok": False, "error": "유튜브 링크를 입력해 주세요."}), 400
        if not validate_youtube_url(youtube_url):
            return jsonify({"ok": False, "error": "유효한 유튜브 링크 형식이 아닙니다."}), 400
        original_name = youtube_url

    job_id = uuid.uuid4().hex
    create_job_record(job_id, original_name, source_mode)

    input_path = UPLOAD_DIR / f"{job_id}_input"
    cookies_path: Optional[Path] = None

    try:
        if source_mode == "upload":
            suffix = Path(original_name).suffix or ".bin"
            input_path = input_path.with_suffix(suffix)
            uploaded.save(input_path)
        else:
            input_path = input_path.with_suffix(".txt")
            input_path.write_text(youtube_url, encoding="utf-8")

            if uploaded_cookies and uploaded_cookies.filename:
                cookie_name = secure_filename(uploaded_cookies.filename) or "cookies.txt"
                if not cookie_name.lower().endswith(".txt"):
                    raise ProcessingError("cookies 파일은 .txt 형식이어야 합니다.")

                cookies_path = UPLOAD_DIR / f"{job_id}_cookies.txt"
                uploaded_cookies.save(cookies_path)

        source_language = SOURCE_LANGUAGE_OPTIONS.get(
            (request.form.get("source_language") or "auto").strip(),
            None,
        )
        translation_target_raw = (request.form.get("translation_target") or "none").strip()
        if translation_target_raw not in ALLOWED_TRANSLATION_TARGETS:
            raise ProcessingError("지원하지 않는 번역 언어입니다.")

        translation_target = ALLOWED_TRANSLATION_TARGETS.get(translation_target_raw)
        enable_diarization = parse_bool(request.form.get("enable_diarization"))
        bilingual_subtitles = parse_bool(request.form.get("bilingual_subtitles"))
        fps = parse_fps(request.form.get("fps") or "30")
        start_tc = (request.form.get("start_tc") or "00:00:00:00").strip()
        parse_start_tc(start_tc, fps)

    except Exception as exc:
        try:
            input_path.unlink(missing_ok=True)
        except Exception:
            pass

        if cookies_path:
            try:
                cookies_path.unlink(missing_ok=True)
            except Exception:
                pass

        with job_lock:
            jobs.pop(job_id, None)

        return jsonify({"ok": False, "error": str(exc)}), 400

    options = {
        "source_mode": source_mode,
        "youtube_url": youtube_url,
        "cookies_path": str(cookies_path) if cookies_path else "",
        "source_language": source_language,
        "translation_target": translation_target,
        "enable_diarization": enable_diarization,
        "bilingual_subtitles": bilingual_subtitles,
        "fps": fps,
        "start_tc": start_tc,
    }

    executor.submit(process_job, job_id, input_path, options)
    return jsonify({"ok": True, "job_id": job_id})


@app.get("/api/jobs/<job_id>")
def get_job_status(job_id: str):
    job = get_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "작업을 찾을 수 없습니다."}), 404
    return jsonify({"ok": True, "job": job})


@app.get("/download/<job_id>/<filename>")
def download_file(job_id: str, filename: str):
    target = OUTPUT_DIR / job_id / secure_filename(filename)
    if not target.exists():
        return jsonify({"ok": False, "error": "파일을 찾을 수 없습니다."}), 404
    return send_file(target, as_attachment=True, download_name=target.name)


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "model": MODEL_NAME})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), debug=False)
