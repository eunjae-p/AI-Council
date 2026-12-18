"""🪟 막힌 명령을 사용자가 직접 실행할 수 있게 풀어 주기.

Claude Code 가 Work 모드에서 쓰는 명령은 Git Bash(리눅스식) 문법이라 (`rm -rf /c/x`, `sed -i`, `| tail`)
Windows 의 PowerShell·cmd 에 붙여 넣으면 실행되지 않는다. 막힌 명령을 보여 줄 때
  - 이 PC 에서 그대로 붙여 넣어 실행할 수 있는 명령 (PowerShell 또는 cmd 중 어느 쪽인지)
  - 지금 어떤 단계에서 무엇을 하려다 멈췄는지 (한 줄)
  - 직접 실행하면 무엇이 바뀌는지 (지우는·덮어쓰는 파일 등)
를 모델(Claude, 실패하면 GPT)에게 한 번 물어 만든다. 도구 없는 Chat 호출이라 아무것도 실행하지 않는다.
같은 명령은 data/cmd_explain.json 에 기억해 다시 묻지 않는다 (data/ 는 Git 제외).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
from pathlib import Path

_lock = threading.Lock()
MAX_CACHE = 200

PROMPT = """You help a user run, by hand, a shell command that an AI coding agent (Claude Code) tried to run but was blocked.
The agent wrote it for Git Bash on {os_name} (POSIX syntax: /c/... paths, rm, sed, pipes).
The user will paste YOUR command into {shell_hint}, so it must work there as-is.

Return ONLY one JSON object, no code fence, with these keys:
- "shell": "PowerShell" or "cmd" (prefer PowerShell; use cmd only if clearly simpler){mac_rule}
- "command": the equivalent command for that shell. Same effect, same paths, converted to native paths
  (e.g. /d/GenAI Flowboard -> D:\\GenAI Flowboard, /c/Users/... -> C:\\Users\\...). Quote paths with spaces.
  Keep it a single paste-able block (several lines are fine). For in-place text edits (sed -i) use PowerShell
  (Get-Content -Raw / -replace / Set-Content -Encoding utf8) and keep the regex meaning exactly.
  If a step deletes files, keep it (the user decides) but do not add anything the original did not do.
- "stage": {lang} one short sentence: what the agent was in the middle of and what this command was for
  (use the recent activity below).
- "effect": {lang} one or two short sentences: what will change on the PC if the user runs it
  (which files/folders are deleted, created or rewritten, what program runs). Say plainly if anything is permanent.
- "caution": {lang} short warning if something is destructive or risky, else "".

Working folder: {workdir}
Why it was blocked: {reason}

Recent activity of the agent (latest last):
{activity}

Blocked command:
{command}
"""


def _cache_path(data_dir: Path) -> Path:
    return Path(data_dir) / "cmd_explain.json"


def _key(command: str, lang: str) -> str:
    return hashlib.sha256(f"{lang}\n{os.name}\n{command}".encode("utf-8")).hexdigest()[:24]


def _load(data_dir: Path) -> dict:
    try:
        return json.loads(_cache_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def cached(data_dir: Path, command: str, lang: str = "ko") -> dict | None:
    with _lock:
        return _load(data_dir).get(_key(command, lang))


def _save(data_dir: Path, command: str, lang: str, value: dict) -> None:
    with _lock:
        data = _load(data_dir)
        data[_key(command, lang)] = value
        if len(data) > MAX_CACHE:
            for k in list(data)[: len(data) - MAX_CACHE]:
                data.pop(k, None)
        path = _cache_path(data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)


def build_prompt(command: str, reason: str = "", workdir: str = "", activity: list[str] | None = None,
                 lang: str = "ko") -> str:
    mac = sys.platform == "darwin"
    acts = [" ".join(str(a).split())[:240] for a in (activity or []) if str(a).strip()][-12:]
    return PROMPT.format(
        os_name="macOS" if mac else ("Windows" if os.name == "nt" else "Linux"),
        shell_hint="the macOS Terminal (zsh)" if mac else "Windows PowerShell 5.1 or cmd.exe",
        mac_rule=' ("zsh" on macOS)' if mac else "",
        lang="In Korean," if lang == "ko" else "In English,",
        workdir=workdir or "(unknown)", reason=(reason or "(not given)")[:600],
        activity="\n".join(f"- {a}" for a in acts) or "- (none)",
        command=command[:4000])


def parse(text: str) -> dict:
    """모델 답에서 JSON 을 꺼내 필요한 칸만 남긴다. 없으면 ValueError."""
    t = str(text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        raise ValueError("no json")
    obj = json.loads(m.group(0))
    cmd = str(obj.get("command") or "").strip()
    if not cmd:
        raise ValueError("no command")
    shell = str(obj.get("shell") or "PowerShell").strip()
    shell = {"powershell": "PowerShell", "pwsh": "PowerShell", "cmd": "cmd", "cmd.exe": "cmd", "zsh": "zsh",
             "bash": "bash"}.get(shell.lower(), shell)[:20]
    return {"shell": shell, "command": cmd[:6000], "stage": str(obj.get("stage") or "").strip()[:400],
            "effect": str(obj.get("effect") or "").strip()[:600], "caution": str(obj.get("caution") or "").strip()[:300]}


def explain(call, data_dir: Path, command: str, reason: str = "", workdir: str = "",
            activity: list[str] | None = None, lang: str = "ko") -> dict:
    """call(which, prompt) -> 답 글. Claude 먼저, 실패하면 GPT. 결과는 기억해 둔다."""
    command = str(command or "").strip()
    if not command:
        raise ValueError("명령이 없습니다.")
    hit = cached(data_dir, command, lang)
    if hit:
        return {**hit, "cached": True}
    prompt = build_prompt(command, reason, workdir, activity, lang)
    last: Exception | None = None
    for which in ("claude", "gpt"):
        try:
            out = parse(call(which, prompt))
            out["by"] = which
            _save(data_dir, command, lang, out)
            return out
        except Exception as exc:  # noqa: BLE001 — 다음 모델로
            last = exc
    raise RuntimeError(f"직접 실행용 명령을 만들지 못했습니다: {last}")
