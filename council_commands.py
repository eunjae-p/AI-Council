"""Work 모드의 명령 실행 허용 목록 — 승인 기반 (MCP 와 같은 방식).

원칙
- Work 모드에서 Claude 는 파일 읽기·만들기·고치기와 명령 실행(Bash)을 할 수 있다.
- 명령은 **허용 목록에 있는 명령으로 시작할 때만** 묻지 않고 실행된다 (Claude Code --allowedTools "Bash(mkdir:*)").
- 목록에 없는 명령은 CLI 가 실행을 거부하고(permission_denials), Council 이 화면에 명령과 함께
  "이번만 허용 / 항상 허용 / 허용 안 함"을 보여 준다. 허용하면 멈춘 Claude 세션을 이어서(--resume) 실행한다.
- 허용 단위는 명령 앞부분(접두어)이다. 예: `npm install express` → `npm install`.
  접두어는 영문·숫자·공백·. _ - / 만 허용한다 (따옴표·&·| 등이 들어간 규칙은 만들지 않음).
- 기본은 허용 목록 + 승인. 사용자가 그 대화에서 확인 후 켠 "전체 권한 모드"에서만 Claude 작업 실행이
  bypassPermissions 로 돌아가 이 목록과 상관없이 실행된다 (ai_council_web·council_core 참고). 그때 막히는 명령은
  Claude Code 자체 검사라 승인으로 풀리지 않으므로 화면에 still_blocked 카드로 보인다.

저장 (Git 제외): data/cmd_settings.json — 사용자가 고친 허용 목록
"""
from __future__ import annotations

import json
import os
import re
import shlex
import threading
from pathlib import Path

# 처음 허용 목록: 확인·폴더 만들기·버전 확인처럼 되돌리기 쉬운 명령만
DEFAULT_PREFIXES = [
    "ls", "pwd", "dir", "cat", "head", "tail", "wc", "echo", "which", "where", "tree",
    "mkdir", "touch",
    "git status", "git diff", "git log", "git init", "git add",
    "python --version", "python3 --version", "node --version", "npm --version",
]
# V0.18.3 에서 기본 목록에 더한 읽기 전용 명령 (기존 사용자 목록에도 한 번 자동으로 추가)
DEFAULT_ADDED_V2 = [
    "sha1sum", "sha256sum", "md5sum", "cut", "sort", "uniq", "grep", "diff", "stat", "file", "du", "df", "date",
    "basename", "dirname", "realpath", "printf", "type", "test", "true",
    "git show", "git branch", "git rev-parse", "git remote", "git ls-files",
    "node --check", "node --version", "python -V", "py --version",
]
DEFAULT_PREFIXES = DEFAULT_PREFIXES + [p for p in DEFAULT_ADDED_V2 if p not in DEFAULT_PREFIXES]
DEFAULTS_VERSION = 2
# 셸 문법 단어 — 명령이 아니므로 허용 대상에서 뺀다 (do·then 을 허용하면 그 뒤 어떤 명령이든 통과하게 됨)
SHELL_WORDS = {"for", "do", "done", "while", "until", "if", "then", "else", "elif", "fi", "case", "esac", "in", "{", "}",
               "!", "function", "select", "time"}
# 🛡 "개발 명령 한 번에 허용" 버튼: 코드 작성·실행·설치에 자주 쓰는 명령 (사용자가 누를 때만 추가)
DEV_PRESET = ["node", "npm", "npx", "python", "python3", "py", "pip", "pip3", "uv", "git"]
# 🛡 "파일 복사·이동 허용" 버튼: 백업·정리에 자주 쓰는 명령 (덮어쓸 수 있으므로 사용자가 누를 때만)
FILE_PRESET = ["cp", "mv", "copy", "move", "xcopy", "robocopy", "unzip", "tar", "zip"]
PRESETS = {"dev": DEV_PRESET, "files": FILE_PRESET}
# 두 단어까지 접두어로 쓰는 명령 (npm install, git commit, pip install …)
TWO_WORD = {"git", "npm", "npx", "pnpm", "yarn", "pip", "pip3", "uv", "cargo", "docker", "brew", "winget", "conda", "go"}
# 인터프리터는 사실상 무엇이든 실행할 수 있다 → 화면에서 따로 경고
POWERFUL = {"python", "python3", "py", "node", "bash", "sh", "zsh", "powershell", "pwsh", "cmd", "rm", "del",
            "rmdir", "curl", "wget", "sudo", "npx", "mv", "chmod", "chown"}
_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/\-]{0,59}$")
_SPLIT_RE = re.compile(r"&&|\|\||;|\||\n")
_lock = threading.Lock()


def valid_prefix(prefix: object) -> bool:
    return isinstance(prefix, str) and bool(_PREFIX_RE.match(prefix.strip())) and "  " not in prefix


def prefixes_for(command: str) -> list[str]:
    """명령 문자열 → 허용할 접두어 목록 (&&, |, ; 로 이어진 명령은 각각)."""
    out: list[str] = []
    text = re.sub(r"\$\(|`|\)", ";", str(command or ""))  # $(…) 안의 명령도 각각 (a=$(sha1sum x | cut …))
    for part in _SPLIT_RE.split(text):
        part = part.strip()
        if not part:
            continue
        try:
            words = shlex.split(part, posix=True)
        except ValueError:
            words = part.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):  # FOO=1 cmd → cmd
            words = words[1:]
        if not words:
            continue
        if words[0] in ("for", "case", "select"):
            continue  # for f in a b — 반복문 머리 (명령 아님)
        while words and words[0] in SHELL_WORDS:
            words = words[1:]  # do echo x → echo x (do·then 자체는 허용하지 않음)
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        if not words:
            continue
        first = os.path.basename(words[0]).lower()
        if first.endswith(".exe"):
            first = first[:-4]
        prefix = first
        if first in TWO_WORD and len(words) > 1 and re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", words[1]):
            prefix = f"{first} {words[1]}"
        if first == "cd":
            continue  # 폴더 이동은 항상 허용 (작업 폴더 밖 쓰기는 CLI 가 따로 막음)
        if valid_prefix(prefix) and prefix not in out:
            out.append(prefix)
    return out


def is_powerful(prefix: str) -> bool:
    return prefix.split(" ")[0] in POWERFUL


def rules(prefixes: list[str]) -> list[str]:
    """접두어 → Claude Code 허용 규칙. cd 는 늘 허용."""
    return ["Bash(cd:*)"] + [f"Bash({p}:*)" for p in prefixes if valid_prefix(p)]


class CommandStore:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "cmd_settings.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def allowed(self) -> list[str]:
        data = self._load()
        items = data.get("allowed") if isinstance(data.get("allowed"), list) else DEFAULT_PREFIXES
        if isinstance(data.get("allowed"), list) and int(data.get("defaults_version") or 1) < DEFAULTS_VERSION:
            items = items + [p for p in DEFAULT_ADDED_V2 if p not in items]  # 새 기본(읽기 전용) 명령을 한 번 추가
        return [p for p in items if valid_prefix(p)]

    def set_allowed(self, prefix: str, allow: bool) -> list[str]:
        prefix = str(prefix or "").strip()
        if not valid_prefix(prefix):
            raise ValueError("명령 접두어가 올바르지 않습니다.")
        with _lock:
            current = self.allowed()
            if allow and prefix not in current:
                current.append(prefix)
            if not allow:
                current = [p for p in current if p != prefix]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"allowed": current, "defaults_version": DEFAULTS_VERSION}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self.path)
            return current

    def reset(self) -> list[str]:
        with _lock:
            try:
                self.path.unlink()
            except OSError:
                pass
        return self.allowed()

    def state(self) -> dict:
        return {"allowed": [{"prefix": p, "powerful": is_powerful(p)} for p in self.allowed()],
                "defaults": DEFAULT_PREFIXES, "dev_preset": DEV_PRESET, "presets": PRESETS}
