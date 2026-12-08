"""이미지·영상 첨부 처리.

- 이미지: 그대로 모델에 전달 (GPT: codex --image, Claude: 파일 읽기 도구로 열람)
- 영상: 모델이 영상을 직접 이해하지 못하므로 ffmpeg 로 프레임을 고르게 뽑아 이미지로 전달하고,
  ffprobe 로 얻은 길이·해상도·fps·코덱 정보를 함께 알려준다. (소리는 분석하지 않음)
ffmpeg/ffprobe 가 없으면 영상 분석만 안내 오류를 낸다.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from pathlib import Path

from council_core import SETUP_NAME

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mpg", ".mpeg", ".wmv"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
FRAME_COUNT = 12
FRAME_WIDTH = 1280
MAX_IMAGES_PER_CALL = 16
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class MediaError(RuntimeError):
    pass


def kind_of(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return ""


def find_tool(name: str) -> str:
    """ffmpeg/ffprobe 위치. PATH 에 없으면 Windows 의 흔한 설치 위치도 찾는다.
    (winget 으로 방금 설치하면 이미 실행 중인 Council 에는 새 PATH 가 반영되지 않기 때문)"""
    found = shutil.which(name)
    if found:
        return found
    if os.name != "nt":
        return ""
    exe = name + ".exe"
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(local, "Microsoft", "WinGet", "Links", exe),
        *glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", exe)),
        *glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin", exe)),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "ffmpeg", "bin", exe),
        os.path.join(r"C:\ffmpeg", "bin", exe),
        os.path.join(os.environ.get("ChocolateyInstall", r"C:\ProgramData\chocolatey"), "bin", exe),
        os.path.join(os.path.expanduser("~"), "scoop", "shims", exe),
    ]
    return next((c for c in candidates if c and os.path.isfile(c)), "")


FFMPEG_MISSING = (f"이 PC에 ffmpeg가 없어 영상을 분석할 수 없습니다. Council 폴더의 {SETUP_NAME}를 실행해 ffmpeg를 설치한 뒤 "
                  "Council을 다시 시작하세요. (이미지·텍스트 첨부는 ffmpeg 없이도 됩니다)")


def ffmpeg_available() -> bool:
    return bool(find_tool("ffmpeg") and find_tool("ffprobe"))


def _run(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)


def probe(path: Path) -> dict:
    exe = find_tool("ffprobe")
    if not exe:
        raise MediaError(FFMPEG_MISSING)
    proc = _run([exe, "-v", "error", "-show_entries",
                 "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt",
                 "-of", "json", str(path)], timeout=60)
    if proc.returncode != 0:
        raise MediaError("영상 정보를 읽지 못했습니다: " + proc.stderr.decode("utf-8", "replace")[-300:])
    data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    fps_text = video.get("r_frame_rate", "0/1")
    try:
        num, den = fps_text.split("/")
        fps = round(float(num) / float(den), 3) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {
        "duration": round(duration, 3), "width": video.get("width"), "height": video.get("height"),
        "fps": fps, "codec": video.get("codec_name", ""), "pix_fmt": video.get("pix_fmt", ""),
        "audio": audio.get("codec_name", ""),
    }


def _ts(sec: float) -> str:
    m, s = divmod(max(sec, 0), 60)
    return f"{int(m):02d}:{s:06.3f}"


def extract_frames(path: Path, out_dir: Path, count: int = FRAME_COUNT) -> tuple[dict, list[dict]]:
    """영상 길이 전체에 고르게 프레임을 뽑는다. 반환: (메타, [{path, time}])"""
    exe = find_tool("ffmpeg")
    if not exe:
        raise MediaError(FFMPEG_MISSING)
    meta = probe(path)
    duration = meta["duration"]
    out_dir.mkdir(parents=True, exist_ok=True)
    if duration <= 0:
        times = [0.0]
    else:
        n = max(1, min(count, int(duration * max(meta["fps"], 1)) or 1))
        times = [duration * (i + 0.5) / n for i in range(n)]  # 구간 중앙 시점
    frames = []
    for i, t in enumerate(times, start=1):
        target = out_dir / f"frame_{i:02d}.jpg"
        proc = _run([exe, "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                     "-vf", f"scale='min({FRAME_WIDTH},iw)':-2", "-q:v", "3", str(target)], timeout=120)
        if proc.returncode == 0 and target.exists() and target.stat().st_size:
            frames.append({"path": str(target), "time": round(t, 3)})
    if not frames:
        raise MediaError("영상에서 프레임을 뽑지 못했습니다. 코덱이 지원되지 않을 수 있습니다.")
    return meta, frames


def video_summary(name: str, meta: dict, frames: list[dict]) -> str:
    lines = [
        f"# 영상 정보: {name}",
        f"- 길이 {_ts(meta['duration'])} ({meta['duration']}초) · 해상도 {meta['width']}×{meta['height']} · "
        f"{meta['fps']} fps · 코덱 {meta['codec']}" + (f" ({meta['pix_fmt']})" if meta.get("pix_fmt") else ""),
        f"- 오디오: {meta['audio'] or '없음'} (소리는 분석 대상이 아님)",
        f"- 분석용 프레임 {len(frames)}장 (길이 전체에서 고르게 추출, 가로 최대 {FRAME_WIDTH}px):",
    ]
    lines += [f"  {i}. {_ts(f['time'])}" for i, f in enumerate(frames, start=1)]
    return "\n".join(lines)


PNG_SIG = b"\x89PNG\r\n\x1a\n"
PNG_TEXT_MAX = 8_000_000  # 텍스트 청크 합계 상한 (비정상 파일 보호)


def png_text(path: Path) -> dict[str, str]:
    """PNG 안의 글자 정보(tEXt·zTXt·iTXt)를 읽는다 — ComfyUI 는 'workflow'(UI 형식)·'prompt'(API 형식),
    A1111·Forge 는 'parameters' 에 생성 정보를 넣는다. PNG 가 아니거나 읽을 수 없으면 빈 dict."""
    import struct, zlib
    out: dict[str, str] = {}
    try:
        with open(path, "rb") as fh:
            if fh.read(8) != PNG_SIG:
                return out
            total = 0
            while True:
                head = fh.read(8)
                if len(head) < 8:
                    break
                length, ctype = struct.unpack(">I4s", head)
                if ctype == b"IEND" or length > PNG_TEXT_MAX:
                    break
                if ctype not in (b"tEXt", b"zTXt", b"iTXt"):
                    fh.seek(length + 4, 1)  # 데이터 + CRC 건너뜀
                    continue
                data = fh.read(length)
                fh.seek(4, 1)
                total += length
                if total > PNG_TEXT_MAX:
                    break
                key, _, rest = data.partition(b"\x00")
                try:
                    if ctype == b"tEXt":
                        text = rest.decode("latin-1")
                        try:  # ComfyUI 는 UTF-8 로 씀
                            text = rest.decode("utf-8")
                        except UnicodeDecodeError:
                            pass
                    elif ctype == b"zTXt":
                        text = zlib.decompressobj().decompress(rest[1:], PNG_TEXT_MAX).decode("utf-8", "replace")
                    else:  # iTXt: 압축 표시, 방식, 언어\0, 번역 키워드\0, 글
                        flag, rest2 = rest[0], rest[2:]
                        _, _, rest2 = rest2.partition(b"\x00")
                        _, _, body = rest2.partition(b"\x00")
                        text = (zlib.decompressobj().decompress(body, PNG_TEXT_MAX) if flag else body).decode("utf-8", "replace")
                except (zlib.error, IndexError):
                    continue
                out[key.decode("latin-1", "replace")] = text
    except OSError:
        return {}
    return out


def _json_after(blob: str, key: str) -> str:
    """'workflow:{...}' 처럼 키 뒤에 붙은 JSON 객체 하나를 잘라 낸다 (ComfyUI WebP·JPEG 의 EXIF 방식)."""
    import re as _re
    m = _re.search(_re.escape(key) + r"\s*:\s*\{", blob, _re.I)
    if not m:
        return ""
    try:
        obj, _ = json.JSONDecoder().raw_decode(blob[m.end() - 1:])
        return json.dumps(obj, ensure_ascii=False)
    except ValueError:
        return ""


def video_tags(path: Path) -> dict[str, str]:
    """영상 컨테이너의 메타데이터 태그 (ComfyUI Video Combine 등은 comment·workflow·prompt 에 JSON 을 넣음)."""
    exe = find_tool("ffprobe")
    if not exe:
        return {}
    try:
        proc = _run([exe, "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", str(path)], timeout=60)
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    tags: dict[str, str] = {}
    for src in [(data.get("format") or {}).get("tags") or {}] + [(st or {}).get("tags") or {} for st in data.get("streams") or []]:
        for k, v in src.items():
            tags.setdefault(str(k), str(v))
    return tags


def embedded_metadata(path: Path, kind: str) -> dict[str, str]:
    """첨부 이미지·영상에 들어 있는 생성 정보 — {workflow, prompt, parameters} 중 찾은 것.
    PNG: 글자 청크 / WebP·JPEG: EXIF 의 'workflow:{…}'·'prompt:{…}' / 영상: 컨테이너 태그 (comment 안의 JSON 포함)."""
    out: dict[str, str] = {}
    path = Path(path)
    if kind == "image":
        if path.suffix.lower() == ".png":
            meta = png_text(path)
            for k in ("workflow", "prompt", "parameters"):
                if meta.get(k):
                    out[k] = meta[k]
            return out
        try:
            with open(path, "rb") as fh:
                blob = fh.read(PNG_TEXT_MAX * 2).decode("latin-1")
        except OSError:
            return out
        for k in ("workflow", "prompt"):
            v = _json_after(blob, k)
            if v:
                out[k] = v.encode("latin-1", "replace").decode("utf-8", "replace")
        return out
    if kind == "video":
        tags = {k.lower(): v for k, v in video_tags(path).items()}
        for k in ("workflow", "prompt"):
            if tags.get(k, "").lstrip().startswith("{"):
                out[k] = tags[k]
        for k in ("comment", "description", "parameters"):
            v = tags.get(k, "").strip()
            if not v:
                continue
            try:
                obj = json.loads(v)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and ("workflow" in obj or "prompt" in obj):
                for kk in ("workflow", "prompt"):
                    val = obj.get(kk)
                    if val and kk not in out:
                        out[kk] = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            elif k == "parameters" or (k == "comment" and "Steps:" in v):
                out.setdefault("parameters", v)
    return out


def image_summary(name: str, path: Path) -> str:
    size = path.stat().st_size if path.exists() else 0
    dims = ""
    if find_tool("ffprobe"):
        try:
            m = probe(path)
            if m.get("width"):
                dims = f" · {m['width']}×{m['height']}"
        except (MediaError, subprocess.TimeoutExpired, ValueError):
            pass
    return f"이미지 {name} ({size / 1024:,.0f}KB{dims})"
