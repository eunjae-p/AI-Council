"""채팅 첨부 파일 처리.

- 텍스트 파일: 브라우저가 내용을 보내면 검사 후 data/attachments/<대화 ID>/ 에 원본을 보관한다.
  ComfyUI 워크플로우 JSON이면 council_workflow 로 요약을 만든다.
- 이미지·영상: /api/upload 로 먼저 원본을 올려 두고(save_upload), 채팅 요청에는 저장된 파일 이름만 보낸다.
  영상은 council_media 로 프레임을 뽑아 이미지로 전달한다.
- ZIP: 이미지·영상처럼 /api/upload 로 올린 뒤 council_archive 로 안전하게 풀어 파일 목록·텍스트 내용·이미지를 전달한다.
- 모델 프롬프트에는 "요약 + 원본(길면 잘라서)"을, 대화 기록에는 요약만 남겨 다음 질문에서도 참고하게 한다.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import council_archive as archive
import council_media as media
from council_workflow import summarize_text

MAX_FILES = 5
MAX_FILE_CHARS = 2_000_000
RAW_PROMPT_BUDGET = 90_000      # 한 번의 프롬프트에 넣을 원본 최대 글자 수 (전체 첨부 합계)
HISTORY_SUMMARY_CHARS = 4_000   # 대화 기록에 남길 요약 길이
TEXT_EXT = {
    ".json", ".txt", ".md", ".py", ".yaml", ".yml", ".csv", ".tsv", ".toml", ".ini", ".cfg",
    ".log", ".js", ".ts", ".html", ".css", ".xml", ".ps1", ".bat", ".cmd", ".sh",
}
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str) -> str:
    name = _BAD.sub("_", Path(str(name)).name).strip().rstrip(". ") or "file"
    return name[:120]


def attach_dir(data_dir: Path, conversation_id: str) -> Path:
    return Path(data_dir) / "attachments" / conversation_id


def upload_kind(name: str) -> str:
    """미리 올리는 첨부의 종류: image | video | zip | ''"""
    return "zip" if archive.is_zip_name(name) else media.kind_of(name)


def save_upload(data_dir: Path, conversation_id: str, name: str, stream, length: int) -> dict:
    """이미지·영상·ZIP 원본을 받아 저장한다. 반환: {id, name, size, kind}"""
    name = safe_name(name).replace(",", "_")  # codex --image 는 쉼표를 구분자로 씀
    kind = upload_kind(name)
    if not kind:
        raise ValueError(f"{name}: 이미지(png·jpg·webp·gif·bmp), 영상(mp4·mov·mkv·avi·webm 등), ZIP 만 올릴 수 있습니다.")
    if kind == "video" and not media.ffmpeg_available():
        raise ValueError(media.FFMPEG_MISSING)
    limit = {"image": media.MAX_IMAGE_BYTES, "video": media.MAX_VIDEO_BYTES, "zip": archive.MAX_ZIP_BYTES}[kind]
    if length <= 0:
        raise ValueError("빈 파일입니다.")
    if length > limit:
        raise ValueError(f"{name}: 파일이 너무 큽니다 (이미지 최대 20MB, 영상 최대 2GB, ZIP 최대 500MB).")
    folder = attach_dir(data_dir, conversation_id)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = folder / f"{stamp}_{name}"
    n = 2
    while target.exists():
        target = folder / f"{stamp}_{n}_{name}"
        n += 1
    remaining = length
    try:
        with target.open("wb") as out:
            while remaining > 0:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("업로드가 중간에 끊겼습니다.")
                out.write(chunk)
                remaining -= len(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return {"id": target.name, "name": name, "size": length, "kind": kind}


def validate(raw, data_dir: Path | None = None, conversation_id: str = "") -> list[dict]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("첨부 형식이 올바르지 않습니다.")
    if len(raw) > MAX_FILES:
        raise ValueError(f"첨부는 한 번에 {MAX_FILES}개까지 가능합니다.")
    files = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("첨부 형식이 올바르지 않습니다.")
        if item.get("upload"):  # 미리 올린 이미지·영상·ZIP
            stored = str(item["upload"])
            if data_dir is None or stored != Path(stored).name or stored.startswith("."):
                raise ValueError("첨부 파일 정보가 올바르지 않습니다.")
            path = attach_dir(data_dir, conversation_id) / stored
            if not path.is_file():
                raise ValueError(f"{item.get('name', stored)}: 업로드된 파일을 찾을 수 없습니다. 다시 첨부해 주세요.")
            kind = upload_kind(stored)
            if not kind:
                raise ValueError(f"{stored}: 지원하지 않는 형식입니다.")
            files.append({"name": safe_name(item.get("name") or stored), "upload": str(path), "kind": kind})
            continue
        name = safe_name(item.get("name", "file"))
        content = item.get("content", "")
        if not isinstance(content, str):
            raise ValueError(f"{name}: 텍스트 파일만 첨부할 수 있습니다.")
        if Path(name).suffix.lower() not in TEXT_EXT:
            raise ValueError(f"{name}: 지원하지 않는 형식입니다. (JSON·텍스트·이미지·영상·ZIP 만 가능)")
        if len(content) > MAX_FILE_CHARS:
            raise ValueError(f"{name}: 파일이 너무 큽니다 (최대 약 2MB).")
        files.append({"name": name, "content": content})
    return files


def process(files: list[dict], data_dir: Path, conversation_id: str) -> list[dict]:
    """원본 저장 + 요약. 반환 항목: name, size, kind, summary, path, images, frames, content(프롬프트용)"""
    out = []
    folder = attach_dir(data_dir, conversation_id)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for f in files:
        if f.get("upload"):
            path = Path(f["upload"])
            item = {"name": f["name"], "size": path.stat().st_size, "kind": f["kind"], "path": str(path),
                    "content": "", "images": [], "frames": [], "summary": "", "error": ""}
            if f["kind"] == "image":
                item["images"] = [str(path)]
                item["summary"] = media.image_summary(f["name"], path)
                _embedded_metadata(item, path, "image")
            elif f["kind"] == "zip":
                try:
                    res = archive.analyze(f["name"], path, summarize_text)
                    item.update(summary=res["summary"], content=res["content"], images=res["images"],
                                folder=res["folder"], count=res["count"])
                except archive.ArchiveError as exc:
                    item["error"] = str(exc)
                    item["summary"] = f"ZIP {f['name']}: 풀기 실패 — {exc}"
                except Exception as exc:  # 예상 못 한 오류도 질문은 멈추지 않게
                    item["error"] = f"{type(exc).__name__}: {exc}"
                    item["summary"] = f"ZIP {f['name']}: 풀기 실패 — {item['error']}"
            else:
                try:
                    meta, frames = media.extract_frames(path, path.with_name(path.name + "_frames"))
                    item["frames"] = frames
                    item["images"] = [fr["path"] for fr in frames]
                    item["summary"] = media.video_summary(f["name"], meta, frames)
                    _embedded_metadata(item, path, "video")
                except (media.MediaError, OSError, ValueError) as exc:
                    item["error"] = str(exc)
                    item["summary"] = f"영상 {f['name']}: 분석 준비 실패 — {exc}"
                except Exception as exc:  # ffmpeg 시간 초과 등
                    item["error"] = f"{type(exc).__name__}: {exc}"
                    item["summary"] = f"영상 {f['name']}: 분석 준비 실패 — {item['error']}"
            out.append(item)
            continue
        summary = summarize_text(f["content"], f["name"]) if f["name"].lower().endswith(".json") else ""
        kind = "workflow" if summary else ("json" if f["name"].lower().endswith(".json") else "text")
        path = ""
        try:
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{stamp}_{f['name']}"
            n = 2
            while target.exists():
                target = folder / f"{stamp}_{n}_{f['name']}"
                n += 1
            target.write_text(f["content"], encoding="utf-8")
            path = str(target)
        except OSError:
            pass  # 보관 실패해도 이번 질문 분석은 진행
        out.append({"name": f["name"], "size": len(f["content"]), "kind": kind, "images": [], "frames": [],
                    "summary": summary, "path": path, "content": f["content"], "error": ""})
    return out


def _embedded_metadata(item: dict, path: Path, kind: str) -> None:
    """🧩 ComfyUI 결과물처럼 생성 정보가 들어 있는 이미지·영상 (V0.30.1, 데스크톱 앱처럼 자동):
    워크플로우(노드·연결·모델·값)까지 읽어 요약·원본으로 넘긴다. 워크플로우 JSON 은 첨부 옆에 따로 저장해
    ComfyUI 에 다시 불러올 수도 있게 한다. 붙여넣기(Ctrl+V)한 이미지는 브라우저가 메타데이터를 지워 읽을 수 없다."""
    try:
        meta = media.embedded_metadata(path, kind)
    except Exception:  # 메타데이터를 못 읽어도 첨부 자체는 그대로
        return
    if not meta:
        return
    wf = meta.get("workflow") or meta.get("prompt") or ""
    summary = summarize_text(wf, item["name"]) if wf else ""
    if summary:
        item["kind_detail"] = "comfyui"
        item["content"] = wf
        item["summary"] += ("\n🧩 ComfyUI 워크플로우가 들어 있는 " + ("영상" if kind == "video" else "이미지")
                            + (" (UI 형식 'workflow')" if meta.get("workflow") else " (API 형식 'prompt')") + "\n" + summary)
        if meta.get("workflow") and meta.get("prompt"):
            item["api_prompt"] = meta["prompt"]  # 실제 실행된 값 (UI 형식에 없는 연결 결과 포함)
        try:
            side = path.with_name(path.stem + ".workflow.json")
            side.write_text(wf, encoding="utf-8")
            item["workflow_file"] = str(side)
        except OSError:
            pass
        return
    params = meta.get("parameters") or meta.get("Description") or meta.get("Comment") or ""
    if params:  # A1111·Forge 등 생성 정보
        item["kind_detail"] = "params"
        item["content"] = params[:20_000]
        item["summary"] += "\n🧩 생성 정보(parameters)가 들어 있는 " + ("영상" if kind == "video" else "이미지")


def images_for(items: list[dict]) -> list[str]:
    """모델에 이미지로 넘길 파일 경로 (최대 media.MAX_IMAGES_PER_CALL 장)."""
    paths = [p for it in items for p in it.get("images") or [] if Path(p).is_file()]
    return paths[: media.MAX_IMAGES_PER_CALL]


def _meta_block(parts: list, it: dict, resent: bool, per_file: int, budget: int) -> int:
    """첨부 이미지·영상에 들어 있던 생성 정보(🧩 워크플로우 등)를 프롬프트에 붙인다. 쓴 글자 수를 돌려준다."""
    raw = it.get("content") or ""
    if raw and not resent:
        limit = max(min(per_file, budget), 5_000)
        body = raw if len(raw) <= limit else raw[:limit] + f"\n… (truncated: first {limit:,} of {len(raw):,} chars)"
        if it.get("kind_detail") == "comfyui":
            parts.append("This attachment contains its ComfyUI workflow (embedded metadata, read by code). The parsed summary "
                         "above is reliable for nodes, models, values and colors; raw workflow JSON:\n```json\n" + body + "\n```")
            if it.get("api_prompt"):
                api = it["api_prompt"]
                cut = 20_000
                parts.append("Executed values (API 'prompt' metadata):\n```json\n" + (api if len(api) <= cut else api[:cut] + "\n… (truncated)") + "\n```")
            if it.get("workflow_file"):
                parts.append(f"The workflow JSON was also saved next to the attachment: {it['workflow_file']} (can be loaded into ComfyUI).")
        else:
            parts.append("Generation parameters embedded in this attachment (metadata, read by code):\n```\n" + body + "\n```")
        return min(len(raw), limit)
    return 0


def prompt_block(items: list[dict], resent: bool = False, budget: int | None = None) -> str:
    if not items:
        return ""
    head = ("## Images from an earlier message in this conversation (re-attached so you can see them again)"
            if resent else "## Attached files (the user attached these to the newest question)")
    parts = [head]
    text_items = [it for it in items if it.get("content")]  # 🧩 생성 정보가 든 이미지·영상 포함
    budget = budget or RAW_PROMPT_BUDGET
    per_file = max(budget // max(len(text_items), 1), 5_000)
    n_image = 0
    for it in items:
        if it["kind"] == "image":
            n_image += 1
            parts.append(f"### Image #{n_image}: {it['name']}\n{it['summary']}\n(attached as image input; look at it directly)")
            budget -= _meta_block(parts, it, resent, per_file, budget)
            continue
        if it["kind"] == "video":
            first = n_image + 1
            n_image += len(it.get("images") or [])
            parts.append(f"### Video: {it['name']}\n{it['summary']}")
            if it.get("images"):
                parts.append(f"The {len(it['images'])} frames above are attached as image inputs #{first}-#{n_image}, "
                             "in time order. Analyse what is visible across frames (composition, color, artifacts, "
                             "flicker, continuity). Audio is not available.")
            if it.get("error"):
                parts.append(f"(frames could not be extracted: {it['error']})")
            budget -= _meta_block(parts, it, resent, per_file, budget)
            continue
        if it["kind"] == "zip":
            parts.append(f"### ZIP archive: {it['name']} ({it['size']:,} bytes)")
            if it.get("error"):
                parts.append(f"(the archive could not be extracted: {it['error']})")
                continue
            parts.append("Council extracted it safely. Summary and file list (generated by code):\n" + it["summary"])
            if it.get("folder"):
                parts.append(f"The extracted files are in this folder: {it['folder']}\n"
                             "If your tools allow reading files there, you may open other files from it when needed. "
                             "To use these files in the work folder, copy them; never modify the extracted folder itself.")
            if it.get("images"):
                first = n_image + 1
                n_image += len(it["images"])
                parts.append(f"{len(it['images'])} image(s) from the archive are attached as image inputs #{first}-#{n_image}, "
                             "in file-list order.")
            raw = it.get("content") or ""
            if raw:
                limit = min(per_file, budget)
                body = raw if len(raw) <= limit else raw[:limit] + f"\n… (truncated: first {limit:,} of {len(raw):,} chars)"
                parts.append(f"#### Text/code file contents\n```\n{body}\n```")
                budget -= min(len(raw), limit)
            continue
        parts.append(f"### File: {it['name']} ({it['size']:,} chars, {it['kind']})")
        if it["summary"]:
            parts.append("#### Parsed summary (generated by code from the JSON — reliable for node/model/color facts)\n"
                         + it["summary"])
        raw = it["content"]
        limit = min(per_file, budget)
        if len(raw) > limit:
            parts.append(f"#### Raw content (first {limit:,} of {len(raw):,} chars; rely on the parsed summary for the rest)\n"
                         f"```\n{raw[:limit]}\n```")
            budget -= limit
        else:
            parts.append(f"#### Raw content\n```\n{raw}\n```")
            budget -= len(raw)
    return "\n\n".join(parts) + "\n"


def history_records(items: list[dict]) -> list[dict]:
    """대화 기록(JSONL)에 남길 첨부 정보. 원본 내용은 넣지 않는다."""
    records = []
    for it in items:
        rec = {
            "name": it["name"], "size": it["size"], "kind": it["kind"], "path": it["path"],
            "summary": it["summary"][:HISTORY_SUMMARY_CHARS] + ("…" if len(it["summary"]) > HISTORY_SUMMARY_CHARS else ""),
        }
        if it.get("images"):
            rec["images"] = it["images"]
        if it.get("frames"):
            rec["frames"] = it["frames"]
        if it.get("error"):
            rec["error"] = it["error"]
        if it.get("workflow_file"):
            rec["workflow_file"] = it["workflow_file"]
        if it.get("folder"):
            rec["folder"] = it["folder"]
            rec["count"] = it.get("count", 0)
        records.append(rec)
    return records


MEDIA_WORDS = re.compile(r"이미지|사진|그림|영상|동영상|비디오|프레임|화면|캡처|캡쳐|스샷|스크린샷|썸네일|첨부|장면|컷|색감|구도|"
                         r"생성한|만든 거|방금 거|배경|하늘|조명|색|톤|스타일|포스터|로고|"
                         r"image|photo|picture|video|frame|screenshot|thumbnail|attach|scene|shot", re.IGNORECASE)


def recent_media(messages: list[dict], question: str | None = None, window: int = 10) -> list[dict]:
    """최근 메시지 중 가장 마지막으로 이미지·영상이 첨부된 사용자 메시지의 첨부 기록 (다시 보여주기용).
    이미지는 한 장에 토큰을 많이 쓰므로(영상은 프레임 12장), 바로 다음 질문이거나 질문이 이미지·영상을 가리킬 때만 다시 보낸다.
    question=None 이면 조건 없이 (예전 동작)."""
    user_seen = 0
    for item in reversed(messages[-window:]):
        if item.get("role") == "assistant" and item.get("gen_images"):
            # 이 대화에서 GPT 가 만든 이미지도 다시 보여 준다 (바로 다음 질문이거나 질문이 이미지를 가리킬 때)
            if question is not None and user_seen > 0 and not MEDIA_WORDS.search(question):
                return []
            shown = [p for p in item["gen_images"] if Path(p).is_file()][:4]
            if shown:
                return [{"name": Path(p).name, "kind": "image", "content": "", "images": [p],
                         "summary": "이 대화에서 GPT 가 생성한 이미지", "generated": True} for p in shown]
            continue
        if item.get("role") != "user":
            continue
        user_seen += 1
        if question is not None and user_seen > 1 and not MEDIA_WORDS.search(question):
            return []
        media_items = [a for a in item.get("attachments") or [] if a.get("kind") in ("image", "video")
                       and any(Path(p).is_file() for p in a.get("images") or [])]
        if media_items:
            return [{**a, "content": "", "images": [p for p in a.get("images") or [] if Path(p).is_file()]}
                    for a in media_items]
    return []
