"""AI Council 로컬 웹 서버 (V0.6).

Codex CLI와 Claude Code CLI를 구독 계정으로 호출하는 로컬 멀티모델 채팅 앱.
Python 표준 라이브러리만 사용한다. API 키를 사용하지 않는다.
"""
from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from council_context import COMPACT_BUDGET_CHARS, RECENT_BUDGET_CHARS, build_context, maybe_summarize
from council_core import (
    is_auth_error,
    TIMEOUT_SECONDS,
    Cancelled,
    CancelToken,
    MODES,
    FOLDER_MODES,
    ACCOUNT_DEFAULT,
    actual_model,
    token_usage,
    call_model,
    check_workdir,
    check_extra_dirs,
    codex_default_model,
    ROOT,
    SETUP_NAME,
    CliFailure,
    claude_args,
    codex_args,
    resolve_command,
    run_cli,
)
from council_store import ConversationStore
import council_projects
import council_core as _core
import council_debate as debate
import council_edit
import council_explain
import council_i18n
import council_versions
import council_attach
import council_handoff
import council_mcp
import council_media
import council_update
from council_state import CliState
from council_mcp import McpStore, valid_tool
import council_commands
import council_image
from council_settings import Settings
import council_app

VERSION = "0.32.2"
HOST = "127.0.0.1"
PORT = 8765
INDEX = ROOT / "web" / "index.html"
MAX_BODY = 12_000_000
ATTACH_TIMEOUT = 300  # 첨부·Work 모드는 분석량이 많아 제한 시간을 늘림
WEB_TIMEOUT = 480     # 웹 검색을 켜면 검색·페이지 읽기 시간이 더 걸림
HEARTBEAT_SECONDS = 15  # 응답 스트림 유지 신호 간격 (출력 없는 긴 작업 중 연결이 끊기지 않게)
WORK_TIMEOUT = 900    # Work 모드: 이 시간(초) 동안 진행 상황이 전혀 없을 때만 멈춤 (진행 중이면 계속)
WORK_HARD_LIMIT = 3600  # Work 모드: 진행 중이어도 넘지 않는 전체 상한. 넘으면 멈추고 '이어서 진행' 가능
_emit_lock = threading.Lock()  # 토론 모드는 두 모델이 동시에 결과를 보냄

store = ConversationStore()
projects = council_projects.Projects(store.data_dir)  # 📁 프로젝트 (data/projects.json)
cli_state = CliState(store.data_dir)
mcp_store = McpStore(store.data_dir)
cmd_store = council_commands.CommandStore(store.data_dir)
settings = Settings(store.data_dir)  # ⚙ 환경설정 (이미지 저장 폴더 등)


def reveal_file(path: Path) -> bool:
    """탐색기·Finder 에서 파일이 있는 폴더를 열고 그 파일을 선택해 보여 준다. 그 밖의 OS 는 False."""
    if os.name == "nt":
        subprocess.Popen(["explorer", "/select,", str(path)])
        return True
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
        return True
    return False


def local_path(text: str) -> Path:
    """답변 속 경로 표기를 이 PC 의 경로로: Git Bash 의 /d/폴더 → D:\\폴더 (Windows), ~ 는 홈 폴더."""
    t = str(text or "").strip().strip('"\'`')
    if not t or len(t) > 1000 or "\n" in t or "\x00" in t:
        raise ValueError("경로가 올바르지 않습니다.")
    m = re.match(r"^/([a-zA-Z])/(.*)$", t)
    if os.name == "nt" and m:
        t = f"{m.group(1).upper()}:\\" + m.group(2).replace("/", "\\")
    path = Path(os.path.expanduser(t))
    if not path.is_absolute():
        raise ValueError("경로가 올바르지 않습니다.")
    return path


def reveal_path(text: str) -> dict:
    """📂 답변에 나온 경로의 폴더를 연다: 파일이면 그 파일을 선택해, 폴더면 그 폴더를, 없으면 가장 가까운 있는 상위 폴더.
    파일을 실행하지는 않는다 (탐색기 /select 와 폴더 열기만)."""
    path = local_path(text)
    target, fallback = path, False
    while not target.exists():
        if target.parent == target:
            raise ValueError(f"경로를 찾을 수 없습니다: {path}")
        target, fallback = target.parent, True
    opened = reveal_file(target) if target.is_file() else open_folder(target)
    return {"opened": opened, "path": str(target), "fallback": fallback}


def open_folder(folder: Path) -> bool:
    """탐색기(Windows)·Finder(Mac)로 폴더를 연다. 그 밖의 OS 는 열지 않고 False."""
    if os.name == "nt":
        os.startfile(str(folder))  # noqa: S606
        return True
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
        return True
    return False
_busy: set[str] = set()
_cli_updating: set[str] = set()  # 업데이트 중인 CLI (그동안 새 질문을 받지 않음)
_tokens: dict[str, CancelToken] = {}  # 대화 ID → 진행 중인 작업의 중지 토큰
_inboxes: dict[str, "_core.Inbox"] = {}  # 대화 ID → ↪ 진행 중인 Claude 단독 작업에 끼어들 메시지 통로
_inbox_ids: dict[str, list] = {}  # 대화 ID → [(저장된 메시지 id, 글)] (전하지 못하면 화면 대기열로 돌림)
_busy_lock = threading.Lock()
# 대화 ID → 진행 상황 (단계 문구·최근 활동). 새로고침·다른 창에서 다시 열어도 진행 중인 작업을 이어서 보여 주기 위함
_live: dict[str, dict] = {}
LIVE_LOG = 30


def cli_available(name: str) -> bool:
    try:
        resolve_command(name)
        return True
    except CliFailure:
        return False


def _cmd_denial(d: dict, cmd_allow: list[str] | None) -> dict:
    """막힌 명령 1건 → 화면 카드용. 이미 허용한 접두어(echo 등)는 빼고 실제로 막힌 것만.
    모든 접두어를 이미 허용했는데도 막혔다면 허용 목록 문제가 아니다 (Claude Code 의 경로·안전 검사) → still_blocked."""
    command = str(d["input"].get("command", ""))
    every = council_commands.prefixes_for(command)
    missing = [x for x in every if x not in (cmd_allow or [])]
    out = {"command": command[:500], "prefixes": missing or every}
    if every and not missing:
        out["still_blocked"] = True
    if d.get("reason"):
        out["reason"] = str(d["reason"])[:400]
    return out


# 🔁 GPT 사용 한도 자동 전환 (Codex 대화형 화면이 하는 것을 Council 이 대신)
_gpt_limit: dict = {}  # 모델별 사용 한도 기억 {모델: {"until": 다시 시도할 시각(epoch), "until_text": "19:28"}}
_LIMIT_RE = re.compile(r"usage limit|usage_limit_reached|hit your (usage )?limit", re.I)


def is_usage_limit(blob: str) -> bool:
    return bool(_LIMIT_RE.search(blob or ""))


def _limit_until(blob: str) -> tuple[float, str]:
    """'try again at 7:28 PM' → (그 시각 epoch, '19:28'). 못 읽으면 30분 뒤."""
    m = re.search(r"try again (?:at|after)\s+(\d{1,2}):(\d{2})\s*([AP]M)?", blob or "", re.I)
    now = time.time()
    if not m:
        return now + 1800, ""
    h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper()
    if ap == "PM" and h < 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    lt = time.localtime(now)
    ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, 0, 0, 0, -1))
    if ts <= now:
        ts += 86400
    return ts, f"{h:02d}:{mi:02d}"


def gpt_limited(model: str) -> dict:
    """그 모델이 지금 사용 한도 중이면 {"until", "until_text"}, 아니면 {}. 지난 기록은 지운다."""
    key = model or ACCOUNT_DEFAULT
    with _busy_lock:
        for k in [k for k, v in _gpt_limit.items() if v.get("until", 0) <= time.time()]:
            _gpt_limit.pop(k, None)
        return dict(_gpt_limit.get(key) or {})


def gpt_with_fallback(run, model: str, fallbacks: list[str], on_switch) -> tuple[str, str, str | None]:
    """GPT 호출. 사용 한도 오류면 예비 모델로 차례로 다시 시도 (Codex 앱처럼). (답, 실제로 쓴 모델, 바꾸기 전 모델 또는 None).
    한도에 닿은 모델은 모델별로 풀리는 시각까지 기억해 다시 부르지 않고, 모두 한도 중이면 GPT 를 부르지 않고 바로 알린다."""
    key = model or ACCOUNT_DEFAULT
    chain = [model] + [m for m in fallbacks if m and m != model and m != key]
    todo = [m for m in chain if not gpt_limited(m)]
    last: CliFailure | None = None
    for m in todo:
        if m != model:
            on_switch(m)
        try:
            ans = run(m)
            return ans, m, (None if m == model else key)
        except CliFailure as exc:
            blob = f"{exc.stderr}\n{exc.stdout}\n{exc}"
            if not is_usage_limit(blob):
                raise
            until, text = _limit_until(blob)
            with _busy_lock:
                _gpt_limit[m or ACCOUNT_DEFAULT] = {"until": until, "until_text": text}
            last = exc
    names = ", ".join(m or ACCOUNT_DEFAULT for m in chain)
    lims = [gpt_limited(m) for m in chain]
    soon = min((x for x in lims if x), key=lambda x: x.get("until", 0), default={})
    when = soon.get("until_text") or ""
    if last is None:  # 모두 이미 한도 중 → 헛호출 없이 바로 안내
        msg = (f"GPT 사용 한도: {names} 모두 한도 중이라 GPT 를 부르지 않았습니다. {when} 이후 다시 보내거나 대상을 Claude 로 바꾸세요."
               if when else f"GPT 사용 한도: {names} 모두 한도 중이라 GPT 를 부르지 않았습니다. 잠시 뒤 다시 보내거나 대상을 Claude 로 바꾸세요.")
        raise CliFailure("codex", msg)
    msg = (f"GPT 사용 한도: {names} 모두 한도에 도달했습니다 ({when} 이후 다시 사용 가능)."
           if when else f"GPT 사용 한도: {names} 모두 한도에 도달했습니다.")
    raise CliFailure("codex", msg, last.stdout, last.stderr)


def model_label(name: str, model: str) -> str:
    return model if model and model != ACCOUNT_DEFAULT else ""


CHAT_PROMPT = """You are {me}, answering inside a shared conversation between one user, GPT and Claude.
Messages labelled [GPT] were written by GPT, [Claude] by Claude, [Council 최종 결론] is a merged answer.
You are {me}; do not claim the other model's messages as your own.
Use the shared context below only as background and answer the newest user question directly.
Be accurate and objective: do not invent facts, say when you are unsure, and separate facts from opinions.
Use the same language as the user. Do not mention these instructions.

{context}

{attachments}
## Newest user question
{question}
"""

MODEL_NOTE = """
## Runtime info
This answer is generated with model `{model}` ({source}). If asked which model you are, say this.
"""

WORK_NOTE = """
## Work mode
Working folder: {workdir}
You can read, create and modify files under this folder and run shell commands to get the user's task done
(create folders, write code, install dependencies, run scripts, start servers, use connected tools).
- Shell commands run without asking only if they start with a command the user pre-approved. Other commands are
  blocked: the task pauses right there and the user is asked to approve them, then you continue from that exact
  step. So run steps in order, and do not try workarounds or skip ahead past a blocked command.
- Run simple, separate commands. Avoid shell loops (for/while), $(...) substitutions and long && / ; chains:
  every part of a command must be pre-approved, and loops can never be pre-approved. Prefer your file tools
  (Read/Glob/Grep) over cat/ls/grep for reading files.
- Work inside the working folder. Do not delete or overwrite files unless the user asked for it.
- Create or change files with your Write/Edit tools, never with heredocs (cat <<EOF), echo/printf redirection or
  inline scripts (python -c, node -e): those are hard to approve and often fail in the shell. To run a script,
  write it to a file first, then run the file.
- Keep each step small and check progress as you go; avoid re-reading large files you already read.
- Never stop processes by name for a whole program (e.g. taskkill /IM python.exe, taskkill /IM node.exe, pkill python,
  Stop-Process -Name python): AI Council itself runs on Python on this PC and would be shut down. Stop only the
  specific process by its PID or by the port it listens on.
- Long-running processes (dev servers, watchers): start them in the background so they keep running after you
  finish, and report how to open or stop them. Do not wait on them in the foreground.
- End with a short summary: files created or changed, commands run, and anything left for the user to do.
"""

PROGRESS_NOTE = """
## Progress reports
The user watches your messages live while you work and cannot see what is left. After each major step (and at least
every ~10 minutes on long tasks), write ONE short message that starts with "📍", in the user's language: what is done,
what you are doing now, what is left, and a rough time left. Example:
"📍 구현 끝 (seam.py·server.py·화면) · 지금: 기존 테스트 실행 · 남은 것: 실행 확인·보고 — 약 10분"
Keep working right after it; do not wait for a reply. The final summary is still required at the end.
"""

EXTRA_DIRS_NOTE = """
## Additional folders
The user also gave you these folders for this task:
{dirs}
{access}
The working folder above stays the main folder: shell commands start there, and use full paths for files in the
additional folders.
"""

RESUME_REVIEW_NOTE = """You are continuing the same task in the same session: your implementation is above, and the other model has
now reviewed the result. Apply the review below. Re-read only the files you need to change.
"""

RESUME_TIMEOUT_NOTE = """Your previous run was stopped by the time limit before you finished. Continue the same task from where
you stopped: do not redo finished work (check briefly only if unsure), work in small steps, then give the summary.
"""

RESUME_NOTE = """The task was paused because a step was blocked. The user has now approved it{approved}.
Run the blocked step again now (as simple, separate commands), then continue the remaining steps in order.
Do not redo work you already finished. End with the summary.
"""

READ_NOTE = """
## Working folder (read-only in this step)
You may read files under this working folder: {workdir}
Do not modify any files. Cite file paths you used.
"""

PLAN_NOTE = """
## Work mode — analysis round (read only, do NOT change anything yet)
This discussion will end with ONE model carrying out the agreed plan in the working folder: {workdir}
There is no review after the work, so everything must be decided now. In this round you can only read: look at the
actual files (and connected tools read-only) before proposing anything. Then give an implementation plan concrete
enough that another model could carry it out without investigating again:
- files/objects to create or change, and exactly what to change in each (and what must NOT be touched)
- edge cases and failure modes to handle (duplicate runs, missing files/paths, errors, existing state, permissions…)
- commands to run, and how to verify the result afterwards
Write in the user's language.
"""

IMPLEMENT_NOTE = """
## Implement the agreed conclusion
GPT and Claude analyzed this request without changing anything, discussed it, and agreed on the conclusion and
implementation spec below. Carry it out now in the working folder (and with connected tools if needed).
- Follow the spec, including the edge cases it lists. Where something is unresolved or needs verification, choose the
  safest option and say so. Do not implement items marked as rejected, and do not touch what the spec says to keep.
- There is no separate review afterwards: before finishing, verify the result yourself (read back what you changed,
  run the safe checks in the spec) and fix any problem you find.
- End with a short report in the user's language (Korean if the user wrote Korean): what you did, files/objects
  changed, commands run, verification results, and anything not done or left for the user.

### Conclusion
{conclusion}
"""

FIX_NOTE = """
## Apply the review
{reviewer} reviewed your work and reported the issues below. Fix the valid ones now in the working folder (and with
connected tools if needed). If you disagree with a point, say why instead of changing it. End with a short report.

### Review
{review}
"""

SYNTH_PROMPT = """Create one final answer for the user from the two answers below.
Resolve disagreements (say briefly which view is better supported and why), keep useful details,
and output only the final answer. Use the user's language.

Shared context:
{context}

User question:
{question}

Attached file summaries:
{attachments}

GPT answer:
{gpt}

Claude answer:
{claude}
"""


# ---------- 요청 출처 검사 (1단계 보안) ----------
# 이 서버는 이 PC 의 브라우저 화면만을 위한 것이다. 다른 웹사이트가 사용자 브라우저를 통해 /api/chat 같은 API 를 부르거나
# (CSRF), 다른 도메인 이름을 127.0.0.1 로 돌려 대화 내용을 읽는 것(DNS 리바인딩)을 막는다.
# - 모든 요청: Host 가 127.0.0.1:<포트> 또는 localhost:<포트> 일 때만
# - POST: Origin 이 없거나(같은 PC 의 스크립트·업데이트 도우미) 같은 출처일 때만
# - JSON API: Content-Type 이 application/json 일 때만 (파일 업로드 /api/upload 는 바이트 그대로)
UPLOAD_PATHS = {"/api/upload"}


def check_request(method: str, path: str, headers, port: int) -> tuple[int, str] | None:
    """요청을 받아도 되면 None, 아니면 (상태 코드, 이유)."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    host = str(headers.get("Host") or "").strip().lower()
    if host not in hosts:
        return 403, "허용되지 않은 주소로 들어온 요청입니다."
    if method == "POST":
        origin = headers.get("Origin")
        if origin is not None and origin.strip().lower().rstrip("/") not in {f"http://{h}" for h in hosts}:
            return 403, "다른 사이트에서 보낸 요청은 받지 않습니다."
        if path not in UPLOAD_PATHS:
            ctype = str(headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return 415, "JSON 요청만 받습니다."
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = f"AI-Council/{VERSION}"

    def _blocked(self, method: str, path: str) -> bool:
        """출처 검사에 걸리면 거절 응답을 보내고 True."""
        problem = check_request(method, path, self.headers, self.server.server_address[1])
        if problem is None:
            return False
        if method == "POST":
            self.close_connection = True  # 본문을 읽지 않았으므로 연결을 닫는다
        self.send_json({"error": problem[1]}, problem[0])
        return True

    def log_message(self, _format: str, *_args: object) -> None:
        return

    # ---------- 공통 ----------
    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > MAX_BODY:
            raise ValueError("요청이 너무 큽니다.")
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        body = json.loads(raw or "{}")
        if not isinstance(body, dict):
            raise ValueError("잘못된 요청입니다.")
        return body

    @property
    def lang(self) -> str:
        """화면 언어 (브라우저가 X-Lang 헤더로 알려 줌). 안내·오류 문구를 내보내기 직전에 번역한다."""
        return council_i18n.request_lang(self.headers)

    def send_json(self, value: object, status: int = 200) -> None:
        value = council_i18n.localize(value, self.lang)
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 브라우저가 먼저 페이지를 떠난 경우

    def start_stream(self) -> None:
        self.stream_alive = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def emit(self, kind: str, **payload: object) -> None:
        # 브라우저가 끊겨도 작업과 저장은 끝까지 진행한다.
        if kind == "stage":
            self.last_stage = str(payload.get("text", ""))
        live = getattr(self, "live", None)
        if live is not None and kind in ("stage", "progress", "answer"):
            with _busy_lock:  # 새로고침한 화면이 /api/live 로 이어서 볼 수 있게 기록
                if kind == "stage":
                    live["stage"] = str(payload.get("text", ""))
                elif kind == "progress":
                    live["log"].append({"model": payload.get("model"), "item": payload.get("item")})
                    del live["log"][:-LIVE_LOG]
                    if isinstance(payload.get("item"), dict) and payload["item"].get("kind") == "report":
                        live["report"] = {"model": payload.get("model"), "item": payload.get("item")}  # 📍 최근 중간 보고
                else:
                    live["answers"] += 1
        if not getattr(self, "stream_alive", False):
            return
        line = json.dumps(council_i18n.localize({"type": kind, **payload}, self.lang), ensure_ascii=False) + "\n"
        with _emit_lock:
            try:
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.stream_alive = False

    # ---------- GET ----------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if self._blocked("GET", parsed.path):
            return
        query = parse_qs(parsed.query)
        arg = lambda key: query.get(key, [""])[0]  # noqa: E731
        try:
            if parsed.path == "/":
                content = INDEX.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
            elif parsed.path in ("/favicon.png", "/favicon.ico"):  # 앱 창·탭 아이콘
                content = council_app.ICON_PNG.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(content)
            elif parsed.path == "/api/status":
                self.send_json({
                    "ok": True, "version": VERSION, "model": ACCOUNT_DEFAULT,
                    "cli": {"codex": cli_available("codex"), "claude": cli_available("claude")},
                    "ffmpeg": council_media.ffmpeg_available(),
                    "default_models": cli_state.defaults(), "alias_models": cli_state.aliases(), "usage": cli_state.usage(),
                    "platform": "windows" if os.name == "nt" else ("mac" if sys.platform == "darwin" else "linux"),
                    "setup": SETUP_NAME,
                })
            elif parsed.path == "/api/attachment":
                self.send_attachment(arg("conversation_id"), arg("file"), download=arg("download") == "1")
                return
            elif parsed.path == "/api/localimage":
                # 답변 속 로컬 이미지 경로(GPT 이미지 도구 결과 등)를 화면에서 열기 — Codex 생성 폴더·이미지 저장 폴더 안의 이미지만
                p_ = council_image.allowed_local(arg("path"), [council_image.codex_image_dir(), settings.image_dir()])
                if not p_:
                    self.send_error(404)
                    return
                self.send_file(p_, download=arg("download") == "1")
                return
            elif parsed.path == "/api/settings":
                self.send_json(settings.state())
            elif parsed.path == "/api/update/check":
                self.send_json(council_update.check(VERSION, force=arg("refresh") == "1"))
            elif parsed.path == "/api/commands":
                self.send_json(cmd_store.state())
            elif parsed.path == "/api/handoff/status":
                self.send_json(council_handoff.status(check_workdir(arg("workdir"))))
            elif parsed.path == "/api/mcp":
                self.send_json(mcp_store.state())
            elif parsed.path == "/api/versions":
                self.send_json(council_versions.check(force=arg("refresh") == "1"))
            elif parsed.path == "/api/projects":
                self.send_json({"projects": projects.list()})
            elif parsed.path == "/api/history/desktop-config":  # 🔎 Claude 데스크톱 앱에 Council 기록 도구 연결용 설정
                cfg = {"mcpServers": {"ai-council": {"command": _core._history_python(),
                                                      "args": _core._history_args({"data_dir": str(store.data_dir.resolve())})}}}
                self.send_json({"config": cfg, "text": json.dumps(cfg, ensure_ascii=False, indent=2)})
            elif parsed.path == "/api/conversations":
                scope = arg("scope") or "all"
                if scope not in {"all", "active", "archived", "trash"}:
                    raise ValueError("잘못된 목록 범위입니다.")
                with _busy_lock:
                    running_ = set(_busy)
                self.send_json({"items": [dict(x, busy=x.get("id") in running_) for x in store.list(scope)]})
            elif parsed.path == "/api/conversation":
                cid_ = store.check_id(arg("id"))
                with _busy_lock:
                    running = cid_ in _busy
                self.send_json({**store.detail(cid_), "busy": running})  # busy: 연결이 끊겨도 작업이 계속 중인지
            elif parsed.path == "/api/live":  # 진행 중인 작업의 현재 단계·최근 활동 (새로고침 뒤 이어 보기)
                cid_ = store.check_id(arg("id"))
                with _busy_lock:
                    lv = _live.get(cid_)
                    data = {"busy": cid_ in _busy, "stage": lv["stage"], "started": lv["started"],
                            "log": list(lv["log"]), "answers": lv["answers"], "report": lv.get("report")} if lv else {"busy": cid_ in _busy}
                self.send_json(data)
            elif parsed.path == "/api/history":  # V0.5 호환
                self.send_json({"items": store.load_messages(store.check_id(arg("conversation_id")))})
            elif parsed.path == "/api/search":
                q = arg("q").strip()
                if not q:
                    self.send_json({"items": [], "query": ""})
                else:
                    self.send_json({"items": store.search(q[:200]), "query": q})
            else:
                self.send_error(404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)

    # ---------- POST ----------
    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if self._blocked("POST", path):
            return
        if path == "/api/chat":
            self.handle_chat()
            return
        if path == "/api/debate":  # V0.4 자동 토론 API 는 토론 모드(target=both)로 대체됨
            self.send_json({"error": "이 API는 더 이상 쓰지 않습니다. /api/chat 에 target=both(토론)를 사용하세요."}, 410)
            return
        if path == "/api/upload":
            self.handle_upload()
            return
        try:
            body = self.read_json()
            cid = lambda: store.check_id(str(body.get("id") or body.get("conversation_id") or ""))  # noqa: E731
            if path == "/api/conversations":
                proj = str(body.get("project") or "")
                proj = proj if projects.get(proj) else None  # 📁 프로젝트를 고른 채 새 대화를 만들면 그 프로젝트에
                self.send_json({"id": (meta := store.create(proj))["id"], "meta": store._public_meta(meta)})
            elif path == "/api/projects":  # 📁 새 프로젝트
                self.send_json({"project": projects.create(body.get("name")), "projects": projects.list()})
            elif path == "/api/projects/update":
                ch = {k: body[k] for k in ("name", "instructions", "notes") if k in body}
                self.send_json({"project": projects.update(str(body.get("id") or ""), **ch), "projects": projects.list()})
            elif path == "/api/projects/delete":  # 프로젝트만 지움 — 대화는 '프로젝트 없음' 으로 남음
                pid = str(body.get("id") or "")
                if not projects.get(pid):
                    raise ValueError("프로젝트를 찾을 수 없습니다.")
                for m in store.list("all"):
                    if m.get("project") == pid:
                        store.update_meta(m["id"], project=None)
                projects.delete(pid)
                self.send_json({"projects": projects.list()})
            elif path == "/api/conversation/project":  # 대화를 프로젝트로 옮기기 (빈 값 = 프로젝트 없음)
                pid = str(body.get("project") or "") or None
                if pid and not projects.get(pid):
                    raise ValueError("프로젝트를 찾을 수 없습니다.")
                self.send_json({"meta": store._public_meta(store.update_meta(cid(), project=pid))})
            elif path == "/api/projects/order":  # ↕ 프로젝트 순서 (목록에서 끌어 옮김)
                projects.reorder([str(x) for x in (body.get("ids") or [])][:500])
                self.send_json({"projects": projects.list()})
            elif path == "/api/conversations/order":  # ↕ 대화 순서: 받은 차례대로 0,1,2… (그 묶음 안에서)
                ids = [str(x) for x in (body.get("ids") or [])][:2000]
                for i, x in enumerate(ids):
                    store.update_meta(store.check_id(x), order=i)
                self.send_json({"ok": True})
            elif path == "/api/conversation/crossref":  # 🔗 이 대화에서 다른 대화 참고 켬/끔
                self.send_json({"meta": store._public_meta(store.update_meta(cid(), cross_ref=bool(body.get("on", True))))})
            elif path == "/api/update/apply":
                with _busy_lock:
                    if _busy:
                        raise RuntimeError("답변을 생성하는 중에는 업데이트할 수 없습니다. 완료되거나 중지한 뒤 다시 시도하세요.")
                try:
                    result = council_update.apply(VERSION)
                except council_update.UpdateError as exc:
                    self.send_json({"error": str(exc)}, 409)
                    return
                restart = result["status"] == "updated" or result.get("version") != VERSION
                result["restarting"] = restart
                self.send_json(result)
                if restart:  # 새 서버가 뜨면서 이 서버를 종료시키고 포트를 넘겨받는다
                    threading.Timer(0.5, council_update.restart_detached).start()
            elif path == "/api/cli/update":
                name = str(body.get("name", ""))
                if name not in ("codex", "claude"):
                    raise ValueError("알 수 없는 CLI 입니다.")
                with _busy_lock:
                    if _busy:
                        raise RuntimeError("답변을 생성하는 중에는 업데이트할 수 없습니다. 완료되거나 중지한 뒤 다시 시도하세요.")
                    if _cli_updating:
                        raise RuntimeError("이미 업데이트가 진행 중입니다. 잠시 기다려 주세요.")
                    _cli_updating.add(name)
                try:
                    result = council_versions.update_cli(name)
                    if result.get("after") and result.get("after") != result.get("before"):  # 새 CLI 는 기본·최신 모델이 다를 수 있음
                        cli_state.forget_default("gpt" if name == "codex" else "claude")
                    self.send_json(result)
                finally:
                    with _busy_lock:
                        _cli_updating.discard(name)
            elif path == "/api/debate/open":
                # 토론 기록 폴더를 탐색기로 연다 (data/debates 아래만)
                rel = str(body.get("dir", "")).replace("\\", "/")
                base = (store.data_dir / "debates").resolve()
                target = (store.data_dir / rel).resolve()
                if not rel.startswith("debates/") or base not in target.parents or not target.is_dir():
                    raise ValueError("토론 기록 폴더를 찾을 수 없습니다.")
                opened = False
                if os.name == "nt":
                    os.startfile(str(target))  # noqa: S606 — 로컬 탐색기 열기
                    opened = True
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(target)])  # Finder 로 열기
                    opened = True
                self.send_json({"opened": opened, "path": str(target)})
            elif path == "/api/settings":
                if "image_dir" in body:
                    settings.set_image_dir(str(body.get("image_dir") or ""))
                if "window_mode" in body:
                    settings.set_window_mode(str(body.get("window_mode") or ""))
                if "features" in body:
                    settings.set_features(body.get("features"))
                if "work_limit_min" in body:
                    settings.set_work_limit(body.get("work_limit_min"))
                if "gpt_fallback" in body:
                    settings.set_gpt_fallback(body.get("gpt_fallback"))
                self.send_json(settings.state())
            elif path == "/api/shortcuts":  # 🖥 실행 바로가기 만들기 (Windows: 바탕화면·시작 메뉴, Mac: 응용 프로그램)
                try:
                    made = council_app.install_shortcuts()
                except RuntimeError as exc:
                    raise ValueError(f"바로가기를 만들지 못했습니다: {exc}") from None
                self.send_json({"paths": made})
            elif path == "/api/folder/open":
                # 🎨 이미지 저장 폴더를 탐색기로 연다 (대화 기록에 저장된 폴더만)
                items = store.visible_messages(cid())  # 화면 순서(지운 오류 제외)의 번호
                idx = int(body.get("index", -1))
                saved = str(items[idx].get("save_dir") or "") if 0 <= idx < len(items) else ""
                folder = Path(saved) if saved else None
                if not folder or not folder.is_dir():
                    raise ValueError("저장 폴더를 찾을 수 없습니다.")
                self.send_json({"opened": open_folder(folder), "path": str(folder)})
            elif path == "/api/conversation/reveal":  # 💾 이 대화 기록 파일을 탐색기에서 보여 주기
                log = Path(store.detail(cid())["log_path"])
                self.send_json({"opened": reveal_file(log), "path": str(log)})
            elif path == "/api/command/explain":
                # 🪟 막힌 명령 → 이 PC 에서 직접 붙여 넣을 수 있는 명령(PowerShell/cmd) + 멈춘 단계 + 실행하면 바뀌는 것.
                # 도구 없는 Chat 호출이라 아무것도 실행하지 않는다. 같은 명령은 data/cmd_explain.json 에 기억.
                def _ask(which: str, prompt: str) -> str:
                    return call_model(which, ACCOUNT_DEFAULT, prompt, "chat", timeout=150)
                acts = [str(a)[:300] for a in (body.get("activity") or [])[-12:]]
                self.send_json(council_explain.explain(
                    _ask, store.data_dir, str(body.get("command", ""))[:6000], str(body.get("reason", ""))[:800],
                    str(body.get("workdir", ""))[:500], acts, "en" if self.lang == "en" else "ko"))
            elif path == "/api/reveal":  # 📂 답변 속 PC 경로의 폴더 열기 (파일은 선택만, 실행하지 않음)
                self.send_json(reveal_path(str(body.get("path", ""))))
            elif path == "/api/settings/open":  # ⚙ 환경설정의 이미지 저장 폴더 열기
                folder = settings.image_dir()
                self.send_json({"opened": open_folder(folder), "path": str(folder)})
            elif path == "/api/edit/status":
                self.send_json(council_edit.status(check_workdir(str(body.get("workdir", "")))))
            elif path == "/api/edit/checkpoint":
                self.send_json(council_edit.checkpoint(check_workdir(str(body.get("workdir", "")))))
            elif path == "/api/edit/apply":
                # 수정 결과 확정(커밋) 또는 되돌리기 — 사용자가 화면에서 누른 경우에만
                conversation_id = cid()
                self.ensure_idle(conversation_id)
                ref, action = str(body.get("ref", "")), str(body.get("action", ""))
                if action not in ("commit", "revert"):
                    raise ValueError("알 수 없는 작업입니다.")
                items = store.load_messages(conversation_id)
                rec = next((i for i in items if i.get("id") == ref and i.get("role") == "edit" and i.get("action") == "pending"), None)
                if rec is None:
                    raise ValueError("변경 기록을 찾을 수 없습니다.")
                if any(i.get("role") == "edit" and i.get("ref") == ref for i in items):
                    raise RuntimeError("이미 확정하거나 되돌린 변경입니다.")
                folder = check_workdir(rec["workdir"])
                if action == "commit":
                    head = council_edit.commit(folder, str(body.get("message") or "")[:200] or f"AI Council: {rec['content'][:80]}")
                    text = f"변경을 확정했습니다 (커밋 {head})."
                else:
                    council_edit.revert(folder, [f["path"] for f in rec.get("files", []) if f.get("status") == "new"])
                    text = "변경을 되돌렸습니다 (수정 전 상태로 복구)."
                done = store.append_message(conversation_id, "edit", text, "변경", ref=ref, action=action)
                self.send_json({"ok": True, "item": done})
            elif path == "/api/commands/allow":
                prefix = str(body.get("prefix", "")).strip()
                if not council_commands.valid_prefix(prefix):
                    raise ValueError("명령 접두어가 올바르지 않습니다.")
                cmd_store.set_allowed(prefix, bool(body.get("allowed", True)))
                self.send_json(cmd_store.state())
            elif path == "/api/handoff/export":
                # Chat 모드 답변·토론 결론 → Claude 앱에 붙여넣을 문서 (클립보드용 본문 + exports/handoff/ 파일)
                conversation_id = store.check_id(str(body.get("conversation_id", "")))
                items = store.load_messages(conversation_id)
                ref = str(body.get("item_id", ""))
                index = next((i for i, x in enumerate(items) if x.get("id") == ref and x.get("role") == "assistant"), None)
                if index is None:
                    raise ValueError("가져갈 답변을 찾을 수 없습니다.")
                meta = store.get_meta(conversation_id)
                q_index = next((i for i in range(index, -1, -1) if items[i].get("role") == "user"), 0)
                # 질문 이전까지의 맥락 (장기 요약 + 최근 대화, 짧게)
                from council_context import COMPACT_BUDGET_CHARS as _CB, mark_skipped, select_recent
                marked = mark_skipped(items[:q_index])
                blocks, _ = select_recent(marked, min(int(meta.get("summarized_through") or 0), len(marked)), _CB * 2)
                summary = (meta.get("summary") or "").strip()
                context = "\n\n".join(([summary] if summary else []) + blocks)
                text = council_handoff.build_export(self.lang, meta.get("title", ""), conversation_id, items, index, context)
                saved = council_handoff.save_export(store.export_dir, meta.get("title", ""), text)
                self.send_json({"text": text, "path": str(saved), "chars": len(text)})
            elif path == "/api/handoff/setup":
                # CLAUDE.md 만들기(없으면 틀) / 인수인계 규칙 덧붙이기 — 사용자가 버튼을 누른 경우만
                self.send_json(council_handoff.setup(check_workdir(str(body.get("workdir", ""))), self.lang))
            elif path == "/api/commands/preset":
                name = str(body.get("name") or "dev")
                if name not in council_commands.PRESETS:
                    raise ValueError("알 수 없는 명령 묶음입니다.")
                for prefix in council_commands.PRESETS[name]:  # 명령 묶음 한 번에 허용 (사용자가 버튼을 누른 경우만)
                    cmd_store.set_allowed(prefix, True)
                self.send_json(cmd_store.state())
            elif path == "/api/commands/reset":
                cmd_store.reset()
                self.send_json(cmd_store.state())
            elif path == "/api/mcp/refresh":
                self.send_json(mcp_store.refresh())
            elif path == "/api/mcp/allow":
                tool = body.get("tool")
                if not valid_tool(tool):
                    raise ValueError("도구 이름이 올바르지 않습니다.")
                mcp_store.set_allowed(tool, bool(body.get("allowed", True)))
                self.send_json(mcp_store.state())
            elif path == "/api/cli/login":
                name = str(body.get("name", ""))
                if name not in ("codex", "claude"):
                    raise ValueError("알 수 없는 CLI 입니다.")
                switch = bool(body.get("switch"))
                if switch:
                    with _busy_lock:
                        if _busy:
                            raise RuntimeError("답변 생성 중에는 계정을 바꿀 수 없습니다. 끝나거나 중지한 뒤 다시 시도하세요.")
                result = council_versions.open_login(name, switch=switch)
                if switch:
                    cli_state.forget_default("gpt" if name == "codex" else "claude")
                self.send_json(result)
            elif path == "/api/chat/interject":
                # ↪ 진행 중에 보낸 메시지: Claude 단독 작업이면 그 작업에 바로 전달 (데스크톱 앱처럼),
                # GPT·토론은 공식 방식대로 끝난 뒤 보내도록 화면 대기열로 (state: delivered | queue | idle)
                conversation_id = cid()
                text = str(body.get("text", "")).strip()
                if not text:
                    raise ValueError("질문을 입력하세요.")
                with _busy_lock:
                    busy = conversation_id in _busy
                    inbox = _inboxes.get(conversation_id)
                if not busy:
                    self.send_json({"state": "idle"})
                elif inbox is not None and inbox.open:
                    item = store.append_message(conversation_id, "user", text, "사용자", interject=True, target="claude")
                    with _busy_lock:
                        _inbox_ids.setdefault(conversation_id, []).append((item["id"], text))
                    if inbox.put(text):
                        self.send_json({"state": "delivered", "item": item})
                    else:
                        store.hide_ids(conversation_id, [item["id"]])
                        self.send_json({"state": "queue"})
                else:
                    self.send_json({"state": "queue"})
            elif path == "/api/chat/stop":
                with _busy_lock:
                    tok = _tokens.get(cid())
                if tok is None:
                    self.send_json({"ok": False, "message": "진행 중인 답변이 없습니다."})
                else:
                    tok.reason = {"esc": "Esc 키", "button": "■ 중지 버튼"}.get(str(body.get("reason")), "중지 요청")
                    tok.cancel()
                    self.send_json({"ok": True})
            elif path == "/api/conversation/full-access":
                # 전체 권한 모드: 이 대화에만 저장 (data/ — Git 제외). 새 대화·새 대화로 이어가기·다른 PC 로 넘어가지 않음.
                conversation_id = cid()
                enabled = bool(body.get("enabled"))
                if enabled and body.get("confirm") != "full-access":
                    raise ValueError("전체 권한 모드를 켜려면 화면의 확인 창에서 동의해야 합니다.")
                self.ensure_idle(conversation_id)
                meta = store.update_meta(conversation_id, full_access=enabled, full_access_changed_at=time.time())
                self.send_json({"meta": store._public_meta(meta)})
            elif path == "/api/conversation/rename":
                self.send_json({"meta": store.rename(cid(), str(body.get("title", "")))})
            elif path == "/api/conversation/errors/delete":
                # 🗑 오류 기록(과 오류로만 끝난 질문)을 화면에서 지우기 — 원문 JSONL 은 그대로, 메타에 숨김 표시
                conversation_id = cid()
                self.ensure_idle(conversation_id)
                n = store.hide_errors(conversation_id, str(body.get("message_id") or "") or None)
                self.send_json({"removed": n, "detail": store.detail(conversation_id)})
            elif path == "/api/conversation/archive":
                self.send_json({"meta": store.set_archived(cid(), bool(body.get("archived", True)))})
            elif path == "/api/conversation/delete":
                conversation_id = cid()
                self.ensure_idle(conversation_id)
                store.delete(conversation_id)
                self.send_json({"ok": True})
            elif path == "/api/conversation/restore":
                self.send_json({"meta": store.restore(cid())})
            elif path == "/api/conversation/purge":
                store.purge(cid())
                self.send_json({"ok": True})
            elif path == "/api/history/clear":
                conversation_id = cid()
                self.ensure_idle(conversation_id)
                self.send_json({"ok": True, "backup": store.clear(conversation_id)})
            elif path == "/api/conversation/continue":
                # 긴 대화를 요약해 새 대화로 이어가기: 이전 대화 전체를 요약 → 새 대화가 그 요약을 맥락으로 시작
                old = cid()
                self.ensure_idle(old)
                prefer = "gpt" if body.get("prefer") == "gpt" else "claude"
                result = maybe_summarize(store, old, prefer, force=True, everything=True)
                meta = store.get_meta(old)
                if result.get("status") == "failed" and not meta.get("summary"):
                    raise RuntimeError("대화를 요약하지 못했습니다. 잠시 후 다시 시도하세요.")
                new = store.create(meta.get("project") if projects.get(meta.get("project")) else None)  # 같은 프로젝트에
                title = (meta.get("title") or "새 대화")[:52] + " (이어서)"
                store.update_meta(new["id"], summary=meta.get("summary", ""), summary_model=meta.get("summary_model", ""),
                                  summary_updated_at=meta.get("summary_updated_at"), summarized_through=0,
                                  continued_from=old, title=title, title_source="user")
                store.update_meta(old, continued_to=new["id"])
                self.send_json({"id": new["id"], "result": result})
            elif path == "/api/conversation/summarize":
                conversation_id = cid()
                self.ensure_idle(conversation_id)
                prefer = "gpt" if body.get("prefer") == "gpt" else "claude"
                result = maybe_summarize(store, conversation_id, prefer, force=True)
                self.send_json({"result": result, "meta": store.detail(conversation_id)["meta"]})
            elif path == "/api/export":
                file_path, markdown = store.export_markdown(cid(), lang=self.lang)
                self.send_json({"path": str(file_path), "filename": file_path.name, "markdown": markdown})
            elif path == "/api/shutdown":
                self.send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_error(404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except council_edit.EditError as exc:
            self.send_json({"error": str(exc)}, 409)
        except RuntimeError as exc:
            self.send_json({"error": str(exc)}, 409)
        except (OSError, json.JSONDecodeError) as exc:
            self.send_json({"error": f"처리 실패: {exc}"}, 500)

    def handle_upload(self) -> None:
        """이미지·영상 원본 업로드 (본문 = 파일 바이트). 쿼리: conversation_id, name"""
        query = parse_qs(urlparse(self.path).query)
        try:
            conversation_id = store.check_id(query.get("conversation_id", [""])[0])
            if not store.exists(conversation_id):
                raise ValueError("대화를 찾을 수 없습니다.")
            length = int(self.headers.get("Content-Length", "0") or 0)
            info = council_attach.save_upload(store.data_dir, conversation_id,
                                              query.get("name", ["file"])[0], self.rfile, length)
        except ValueError as exc:
            self.close_connection = True  # 남은 본문을 읽지 않았으므로 연결을 닫는다
            self.send_json({"error": str(exc)}, 400)
            return
        except OSError as exc:
            self.close_connection = True
            self.send_json({"error": f"저장 실패: {exc}"}, 500)
            return
        self.send_json(info)

    def send_attachment(self, conversation_id: str, rel: str, download: bool = False) -> None:
        """대화에 첨부된 이미지·영상 프레임을 화면에 보여주기 위한 읽기 전용 엔드포인트."""
        try:
            base = council_attach.attach_dir(store.data_dir, store.check_id(conversation_id)).resolve()
            path = (base / rel).resolve()
            if base not in path.parents or not path.is_file():
                raise ValueError
        except ValueError:
            self.send_error(404)
            return
        self.send_file(path, download)

    def send_file(self, path: Path, download: bool = False) -> None:
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                 ".gif": "image/gif", ".bmp": "image/bmp", ".mp4": "video/mp4", ".webm": "video/webm",
                 ".mov": "video/quicktime"}.get(path.suffix.lower(), "application/octet-stream")
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "private, max-age=3600")
        if download:  # ⬇ 다운로드: 파일 이름 그대로 저장 (한글 이름은 RFC 5987)
            from urllib.parse import quote
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(path.name)}")
        self.end_headers()
        try:
            with path.open("rb") as fh:
                while chunk := fh.read(1024 * 1024):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    @staticmethod
    def ensure_idle(conversation_id: str) -> None:
        with _busy_lock:
            if conversation_id in _busy:
                raise RuntimeError("이 대화는 답변을 생성하는 중입니다. 완료 후 다시 시도하세요.")

    # ---------- 채팅 ----------
    def handle_chat(self) -> None:
        try:
            body = self.read_json()
            question = str(body.get("question", "")).strip()
            target = str(body.get("target", "both")).strip().lower()
            gpt_model = str(body.get("gpt_model", "")).strip()[:100]
            claude_model = str(body.get("claude_model", "")).strip()[:100]
            conversation_id = store.check_id(str(body.get("conversation_id", "")).strip())
            if not store.exists(conversation_id):
                raise ValueError("대화를 찾을 수 없습니다. 목록을 새로고침하세요.")
            mode = str(body.get("mode", "chat")).strip().lower()
            if mode not in MODES or mode == "read":
                raise ValueError("지원하지 않는 모드입니다.")
            if mode == "edit":
                mode = "work"  # 예전 수정 모드 = Work 모드
            legacy_image = mode == "image"
            if legacy_image:  # 예전 🎨 이미지 모드 = Chat 모드 + 🎨 대화 중 이미지 (GPT)
                mode, target = "chat", "gpt"
            workdir = check_workdir(str(body.get("workdir", ""))) if mode in FOLDER_MODES else None
            # 🛠 Work 모드의 추가 폴더 (선택): 기준은 작업 폴더(실행 위치·HANDOFF·저장점), 추가 폴더는 --add-dir
            self.extra_dirs = check_extra_dirs(body.get("extra_dirs"), workdir) if mode == "work" else []
            self.image_opts = {"ratio": council_image.norm_ratio(body.get("image_ratio")),
                               "count": max(1, min(council_image.MAX_COUNT, int(body.get("image_count") or 1)))}
            files = council_attach.validate(body.get("attachments"), store.data_dir, conversation_id)
            web = bool(body.get("web"))
            # 💰 절약 모드는 V0.30.0 에서 없앰 (모델은 각 CLI 기본 동작 그대로, 예전 요청의 "saver" 값은 무시)
            # 🎨 대화 중 이미지 생성 (Chat 모드 + GPT 대상일 때만)
            # 저장 폴더는 ⚙ 환경설정 (기본 = Council 폴더의 image)
            self.chat_image = (bool(body.get("chat_image")) or legacy_image) and mode == "chat" and target == "gpt"
            self.chat_image_dir = settings.image_dir() if self.chat_image else None
            self.handoff = bool(body.get("handoff"))  # Work 모드가 끝나면 작업 폴더 HANDOFF.md 에 인수인계 기록
            mcp = bool(body.get("mcp_claude", body.get("mcp")))  # Claude MCP (예전 이름: mcp)
            mcp_gpt = bool(body.get("mcp_gpt"))                     # GPT(Codex) MCP
            resume = str(body.get("resume") or "")[:100]           # 승인 후 이어서 실행할 Claude 세션
            self.resume = resume if (mode == "work" and target == "claude" and re.match(r"^[A-Za-z0-9-]{8,100}$", resume)) else ""
            self.resume_reason = str(body.get("resume_reason") or "") if body.get("resume_reason") in ("timeout", "review") else ""
            self.approved_names = [str(x)[:60] for x in (body.get("approved_names") or [])[:20] if council_commands.valid_prefix(str(x))]
            self.blocked_cmds = [" ".join(str(x).split())[:300] for x in (body.get("blocked_cmds") or [])[:10]]
            self.review_ref = str(body.get("review_ref") or "")[:80] if mode == "work" else ""  # 🔧 지적 반영하기: 검토 답변 ID
            executor = "gpt" if str(body.get("executor", "")).lower() == "gpt" else "claude"  # 토론+작업에서 실행할 모델
            allow_once = [t for t in body.get("allow_once") or [] if valid_tool(t)][:20] if mcp else []
            cmd_once = [c.strip() for c in body.get("allow_cmds_once") or []
                        if council_commands.valid_prefix(c)][:20] if mode == "work" else []
            if not question and files:
                question = "첨부한 파일을 분석해줘."
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc) or "잘못된 요청입니다."}, 400)
            return
        if not question:
            self.send_json({"error": "질문을 입력하세요."}, 400)
            return
        if target not in {"gpt", "claude", "both"}:
            self.send_json({"error": "지원하지 않는 답변 모델입니다."}, 400)
            return
        with _busy_lock:
            if _cli_updating:
                self.send_json({"error": "GPT/Claude 프로그램을 업데이트하는 중입니다. 끝난 뒤 다시 보내 주세요."}, 409)
                return
            if conversation_id in _busy:
                self.send_json({"error": "이 대화는 이미 답변을 생성하는 중입니다."}, 409)
                return
            _busy.add(conversation_id)
            if target == "claude":  # ↪ Claude 단독: 진행 중 끼어들기 통로 (맥락 준비 중에 보낸 것도 시작할 때 전달)
                _inboxes[conversation_id] = _core.Inbox()
                _inboxes[conversation_id].start()
                _inbox_ids[conversation_id] = []
            self.cancel = _tokens[conversation_id] = CancelToken()
            self.live = _live[conversation_id] = {"stage": "", "started": time.time(), "log": [], "answers": 0}
        beat = threading.Event()
        try:
            self.start_stream()

            def heartbeat() -> None:
                # 출력 없이 오래 작업할 때 회사 보안 프로그램·프록시가 '쉬는 연결'로 보고 끊지 않도록 15초마다 신호
                while not beat.wait(HEARTBEAT_SECONDS):
                    self.emit("ping")
            threading.Thread(target=heartbeat, daemon=True).start()
            try:
                self.run_chat(conversation_id, question, target, gpt_model, claude_model, mode, workdir, files, web,
                              mcp, allow_once, cmd_once, mcp_gpt, executor)
            except Exception as exc:  # 예상 못 한 오류도 화면에 정확히 보이게
                self.emit("error", text=f"서버 내부 오류: {type(exc).__name__}: {exc}")
            finally:
                inbox = _inboxes.get(conversation_id)
                if inbox is not None:
                    left = inbox.close()  # Claude 에게 전하지 못한 끼어들기 → 기록에서 빼고 화면 대기열로 (끝난 뒤 보냄)
                    if left:
                        with _busy_lock:
                            pairs = list(_inbox_ids.get(conversation_id) or [])
                        ids = []
                        for text in left:
                            hit = next((p for p in pairs if p[1] == text and p[0] not in ids), None)
                            if hit:
                                ids.append(hit[0])
                        if ids:
                            store.hide_ids(conversation_id, ids)
                        self.emit("interject_left", texts=left)
        finally:
            beat.set()
            with _busy_lock:
                _inboxes.pop(conversation_id, None)
                _inbox_ids.pop(conversation_id, None)
                _busy.discard(conversation_id)
                _tokens.pop(conversation_id, None)
                _live.pop(conversation_id, None)

    def run_chat(self, conversation_id: str, question: str, target: str, gpt_model: str, claude_model: str,
                 mode: str = "chat", workdir=None, files: list | None = None, web: bool = False,
                 mcp: bool = False, allow_once: list | None = None, cmd_once: list | None = None,
                 mcp_gpt: bool = False, executor: str = "claude") -> None:
        # 1) 필요할 때만 장기 요약 갱신 (실패해도 채팅은 계속)
        started_at = time.time()
        self.emit("stage", step=0, text="대화 맥락을 준비하는 중")
        prefer = "gpt" if target == "gpt" else "claude"
        token = getattr(self, "cancel", None) or CancelToken()
        resuming = bool(getattr(self, "resume", "")) and target == "claude"
        # 승인 후 이어서 실행: Claude 세션이 이미 전체 맥락을 갖고 있으므로 요약·맥락·이미지 재전송을 하지 않는다 (토큰 절약)
        result = {"status": "skipped"} if resuming else maybe_summarize(store, conversation_id, prefer, gpt_model, claude_model, cancel=token)
        if result["status"] == "updated":
            self.emit("summary", text=f"오래된 대화를 장기 요약으로 정리했습니다 ({result['model']}).")
        elif result["status"] == "failed":
            self.emit("warning", text="장기 요약 갱신에 실패했습니다. 원문은 그대로이며 최근 대화만으로 답변합니다.\n" + result["error"][:800])

        # 2) 컨텍스트는 질문 저장 전에 만든다 (질문은 별도 섹션으로 전달)
        # 전체 권한 모드: 이 대화에 켜져 있고 Work 모드일 때만 (요청 값이 아니라 저장된 대화 설정을 따른다)
        full_access = mode == "work" and bool(store.get_meta(conversation_id).get("full_access"))
        mcp_ask: list[str] = []
        context, info = build_context(store, conversation_id, RECENT_BUDGET_CHARS)
        # 📁🔗 프로젝트 지침·공유 메모 + 다른 대화 현황·언급된 대화 발췌 (Claude·GPT 앱처럼). 맥락 창 시작(캐시)은 그대로 두고 뒤에 붙인다
        if not resuming:
            try:
                cross = council_projects.cross_context(store, projects, conversation_id, question)
            except Exception as exc:  # 참고 정보가 실패해도 답변은 계속
                cross = ""
                print("cross_context failed:", exc)
            if cross:
                context = (context + "\n\n" if context else "") + cross
        # 🔎 모델이 직접 다른 대화를 찾아 읽는 도구 (읽기 전용 MCP, V0.31.1). 🔗 다른 대화 참고를 끈 대화에는 주지 않음
        _cm = store.get_meta(conversation_id)
        history_mcp = None if _cm.get("cross_ref") is False else {
            "data_dir": str(store.data_dir.resolve()), "current": conversation_id, "project": _cm.get("project") or ""}
        attached = []
        previous = store.load_messages(conversation_id)
        if files:
            has_video = any(f.get("kind") == "video" for f in files)
            has_zip = any(f.get("kind") == "zip" for f in files)
            self.emit("stage", step=0, text="영상에서 프레임을 뽑는 중" if has_video else
                      "ZIP 파일을 푸는 중" if has_zip else "첨부 파일을 분석하는 중")
            attached = council_attach.process(files, store.data_dir, conversation_id)
        attach_block = council_attach.prompt_block(attached)
        images = council_attach.images_for(attached)
        if not images and not resuming:  # 새 이미지가 없으면 최근에 첨부한 이미지·영상 프레임을 다시 보여준다
            resent = council_attach.recent_media(previous, question)
            if resent:
                images = council_attach.images_for(resent)
                attach_block += council_attach.prompt_block(resent, resent=True)
        has_archive = any(it.get("folder") for it in attached)  # 풀린 ZIP 폴더도 읽을 수 있게 (Work 모드)
        image_dir = council_attach.attach_dir(store.data_dir, conversation_id) if (images or has_archive) else None
        failed_media = [it for it in attached if it.get("error")]
        if failed_media:
            # 영상을 못 읽었는데 모델을 부르면 사용량만 쓰고 "못 봤다"는 답만 온다 → 여기서 멈춘다
            lead = ("ZIP 파일을 풀지 못해 모델에 보내지 않았습니다." if all(it["kind"] == "zip" for it in failed_media)
                    else "영상 분석을 준비하지 못해 모델에 보내지 않았습니다.")
            text = lead + "\n\n" + "\n".join(
                f"- {it['name']}: {it['error']}" for it in failed_media)
            user_item = store.append_message(conversation_id, "user", question, "사용자", target=target,
                                             mode=mode, workdir=str(workdir) if workdir else None,
                                             attachments=council_attach.history_records(attached) or None)
            self.emit("saved", item=user_item, context=info)
            store.append_message(conversation_id, "error", text, "오류", failed_message_id=user_item["id"])
            self.emit("error", text=text)
            self.emit("done", meta=store.detail(conversation_id)["meta"], errors={})
            return
        timeout = ATTACH_TIMEOUT if (attached or images or mode in FOLDER_MODES) else TIMEOUT_SECONDS
        if mode == "work":
            timeout = max(timeout, WORK_TIMEOUT)
        if mode == "image" or getattr(self, "chat_image", False):
            timeout = max(timeout, 600)  # 이미지 1장 30초~1분, 여러 장이면 더
        if web or mcp or mcp_gpt:
            timeout = max(timeout, WEB_TIMEOUT)
        # MCP: 사용자가 "항상 허용"한 도구 + 이번 질문에서만 허용한 도구
        mcp_allow = sorted(set(mcp_store.allowed()) | set(allow_once or [])) if mcp else None
        if full_access and mcp:
            # 전체 권한이어도 MCP 는 '항상 허용'(+ 이번만 허용)한 도구만: 나머지는 ask 규칙으로 → 승인 카드
            st = mcp_store.state()
            if not st.get("servers") and not st.get("tools"):
                try:
                    st = mcp_store.refresh()  # 도구 목록을 한 번도 확인하지 않았으면 먼저 확인 (모델 답변 전 종료, 사용량 거의 없음)
                except Exception:  # noqa: BLE001 — 확인 실패 시에도 아래에서 전체 MCP 를 묻도록 처리
                    pass
            st = {**st, "allowed": sorted(set(st.get("allowed") or []) | set(allow_once or []))}
            mcp_ask = council_mcp.ask_rules(st) or (["mcp__*"] if not st.get("allowed") else [])
        # Work 모드 명령: 허용 목록 + 이번 질문에서만 허용한 명령 접두어
        cmd_allow = sorted(set(cmd_store.allowed()) | set(cmd_once or [])) if mode == "work" else None
        # 작업 폴더가 깨끗한 Git 저장소면 끝난 뒤 바뀐 파일을 보여 주고 확정/되돌리기 (아니면 건너뜀)
        track_git = False
        if mode == "work":
            try:
                st = council_edit.status(workdir)
                track_git = bool(st["repo"] and st["clean"])
            except council_edit.EditError:
                track_git = False
        user_item = store.append_message(conversation_id, "user", question, "사용자", target=target,
                                         mode=mode, workdir=str(workdir) if workdir else None, web=web or None,
                                         extra_dirs=[str(d) for d in getattr(self, "extra_dirs", None) or []] or None,
                                         mcp=mcp or None, mcp_gpt=mcp_gpt or None, allow_once=allow_once or None,
                                         executor=executor if (mode == "work" and target == "both") else None,
                                         allow_cmds_once=cmd_once or None,
                                         review_ref=getattr(self, "review_ref", "") or None,
                                         full_access=True if full_access else None,
                                         attachments=council_attach.history_records(attached) or None)
        self.emit("saved", item=user_item, context=info)

        models = {"gpt": ("GPT", "codex", gpt_model), "claude": ("Claude", "claude", claude_model)}
        answers: dict[str, str] = {}
        produced: list[dict] = []  # 이번 질문에서 저장된 답변들 (HANDOFF.md 기록용)
        errors: dict[str, str] = {}
        stopped = token.cancelled
        discussion = target == "both"
        turn_images: dict[str, list] = {}  # 토론 중 GPT 가 만든 이미지 → 결론 카드에도 함께 표시

        def base_prompt(which: str, phase: str = "") -> str:
            label, name, model = models[which]
            prompt = CHAT_PROMPT.format(me=label, context=context, question=question, attachments=attach_block)
            if mode == "work":
                note = PLAN_NOTE if phase == "plan" else READ_NOTE if phase == "review" else WORK_NOTE
                prompt += note.format(workdir=workdir)
                if note is WORK_NOTE and which == "claude":  # 진행 기록이 실시간으로 보이는 Claude 만 (GPT 는 보이지 않음)
                    prompt += PROGRESS_NOTE
                extra = getattr(self, "extra_dirs", None) or []
                if extra:
                    prompt += EXTRA_DIRS_NOTE.format(
                        dirs="\n".join(f"- {d}" for d in extra),
                        access="In this round you can only read them." if phase in ("plan", "review")
                        else "You can read, create and modify files in them, the same as in the working folder.")
            selected = model_label(name, model) or (codex_default_model() if which == "gpt" else "")
            if selected:
                prompt += MODEL_NOTE.format(model=selected, source="selected in the app" if model_label(name, model) else "from the CLI default config")
            if web:
                prompt += debate.WEB_ON_NOTE
            elif discussion:
                prompt += debate.WEB_OFF_NOTE
            return prompt

        def ask(which: str, prompt: str, round_no: int | None = None, call_mode: str | None = None,
                post=None, resume: str | None = None, wd=None) -> tuple[str, dict]:
            """모델 1회 호출 + 기록. 성공하면 (답변, 저장된 항목). 실패하면 CliFailure."""
            label, name, model = models[which]
            started = time.time()
            activity: list[dict] = []

            def on_progress(ev: dict) -> None:
                # Claude 가 지금 쓰는 도구·명령을 실시간으로 화면에 (끝나면 답변의 '작업 기록'으로 저장)
                entry = {"t": round(time.time() - started, 1), "kind": ev.get("kind", ""), "text": str(ev.get("text", ""))[:600]}
                if len(activity) < 200:
                    activity.append(entry)
                self.emit("progress", model=label, item=entry)

            run_info: dict = {"on_progress": on_progress}
            if history_mcp:
                run_info["history_mcp"] = history_mcp
            # 전체 권한은 Claude 의 작업 실행에만 (토론의 계획·검토 = read, 대화·이미지 모드, GPT 는 그대로)
            fa = full_access and which == "claude" and (call_mode or mode) == "work"
            if which == "claude" and not discussion and conversation_id in _inboxes:
                run_info["inbox"] = _inboxes[conversation_id]  # ↪ 진행 중 끼어들기 (Claude 단독만 — 토론은 두 모델이 같은 정보로 답하도록 대기열)
            if (call_mode or mode) in ("work", "edit"):
                lim = settings.work_limit()  # ⏱ 환경설정: None = 기본(WORK_HARD_LIMIT), 0 = 전체 제한 없음
                run_info["hard_limit"] = WORK_HARD_LIMIT if lim is None else lim * 60
            call_mode = call_mode or mode
            # 🎨 토론 중 GPT 가 이미지 도구로 만든 이미지도 단독 대화처럼 화면 표시 + 저장 폴더로
            img_watch = discussion and which == "gpt" and call_mode not in ("work", "edit")  # 토론·작성(초안→검토) 모두
            img_before = council_image.snapshot(council_image.codex_image_dir()) if img_watch else None
            try:
                def _run(m: str) -> str:
                    return call_model(which, m, prompt, call_mode, wd or workdir, timeout=timeout, info=run_info, cancel=token,
                                      images=images, image_dir=image_dir, web=web,
                                      mcp_allow=mcp_allow if which == "claude" else None, cmd_allow=cmd_allow,
                                      codex_mcp=mcp_gpt and which == "gpt", resume=resume if which == "claude" else None,
                                      full_access=fa, mcp_ask=mcp_ask if fa else None, settings_dir=store.data_dir,
                                      extra_dirs=getattr(self, "extra_dirs", None) if call_mode in ("work", "edit", "read") else None)
                fallback_from = None
                if which == "gpt":
                    # 🔁 Codex 앱처럼: 사용 한도에 닿으면 예비 모델로 자동 전환 (한도가 풀릴 때까지는 바로 예비 모델부터)
                    answer, used, fallback_from = gpt_with_fallback(_run, model, settings.gpt_fallback(),
                                                                   lambda m: self.emit("stage", text=f"GPT 사용 한도 도달 → {m} 로 자동 전환해 다시 답하는 중"))
                    if fallback_from is not None:
                        model = used
                else:
                    answer = _run(model)
            except Cancelled:
                raise
            except CliFailure as exc:
                if is_auth_error(f"{exc.stderr}\n{exc.stdout}"):
                    council_versions.mark_expired(name)  # 왼쪽 아래에 '로그인 필요 · 로그인하기' 표시
                raise
            council_versions.clear_expired(name)
            if which == "gpt" and fallback_from is not None:
                until = gpt_limited(fallback_from).get("until_text") or ""
                self.emit("warning", text=f"GPT 사용 한도에 도달해 {model} 로 자동 전환해 답했습니다"
                          + (f" (원래 모델은 {until} 이후 다시 사용)" if until else "") + ".")
            real = actual_model(which, run_info)
            tokens = token_usage(which, run_info)
            cli_state.record(which, model, real, tokens.get("total", 0))
            if run_info.get("extra_dirs_dropped"):
                self.emit("warning", text=f"{label} CLI가 추가 폴더(--add-dir)를 지원하지 않아 작업 폴더만 사용했습니다. "
                                          "왼쪽 아래에서 CLI를 업데이트하세요.")
            if run_info.get("web_fallback"):
                self.emit("warning", text=f"{label} CLI가 웹 검색을 지원하지 않아 검색 없이 답했습니다. "
                                          "왼쪽 아래에서 CLI를 업데이트하세요.")
            selected = model_label(name, model) or (codex_default_model() if which == "gpt" else "")
            img_extra: dict = {}
            if img_before is not None:
                try:
                    made = council_image.new_images(img_before, council_image.snapshot(council_image.codex_image_dir()))
                    made = council_image.claim(made, answer)
                    saved = council_image.collect(made, settings.image_dir(), council_attach.attach_dir(store.data_dir, conversation_id)
                                                  / "generated", "council_" + time.strftime("%Y%m%d_%H%M%S")) if made else []
                except OSError:
                    saved = []
                if saved:
                    img_extra = {"gen_images": [x["shown"] for x in saved], "saved_files": [x["saved"] for x in saved],
                                 "gen_sizes": [x["dims"] for x in saved] if any(x["dims"] for x in saved) else None,
                                 "save_dir": str(settings.image_dir()), "chat_image": True}
                    with _busy_lock:
                        for k in ("gen_images", "saved_files", "gen_sizes"):
                            turn_images.setdefault(k, []).extend(img_extra.get(k) or [""] * len(saved))
                    answer = council_image.strip_local_links(answer, self.lang)
            item = store.append_message(
                conversation_id, "assistant", answer, label,
                cli_model=real or model_label(name, model) or (f"기본값 {selected}" if selected else ""),
                elapsed=round(time.time() - started, 1), mode=call_mode, round=round_no, tokens=tokens or None,
                web=(web and not run_info.get("web_fallback")) or None,
                mcp=(mcp if which == "claude" else mcp_gpt) or None,
                activity=[a for a in activity if a["kind"] != "text" or len(activity) < 60] or None,
                # 허용되지 않아 막힌 MCP 호출 → 화면에서 허용 여부를 묻는다
                mcp_denials=[{"tool": d["tool"], "input": json.dumps(d["input"], ensure_ascii=False)[:600]}
                             for d in run_info.get("permission_denials", []) if d["tool"].startswith("mcp__")][:10] or None,
                # 허용 목록에 없어 막힌 명령 → 화면에서 허용 여부를 묻는다
                cmd_denials=[{**_cmd_denial(d, cmd_allow), **({"still_blocked": True} if fa else {})}
                             for d in run_info.get("permission_denials", []) if d["tool"] == "Bash"][:10] or None,
                full_access=True if fa else None,
                claude_session=run_info.get("claude_session") if which == "claude" and call_mode in ("work",) else None,
                resumed=True if resume else None,
                paused=run_info.get("paused") or None,  # True: 승인이 필요해 멈춤 · "timeout": 시간 제한으로 멈춤 (둘 다 이어서 진행 가능)
                **{**img_extra, **(post(answer) if post else {})},
            )
            produced.append(item)
            return answer, item

        def run_parallel(jobs: dict[str, str], round_no: int, on_done) -> dict[str, str]:
            """두 모델을 동시에 호출한다. jobs: which → prompt. 반환: which → 답변 (성공한 것만)."""
            results: dict[str, str] = {}

            def work(which: str, prompt: str) -> None:
                label = models[which][0]
                try:
                    answer, item = ask(which, prompt, round_no, "read" if mode == "work" else None)
                except Cancelled:
                    return
                except CliFailure as exc:
                    key = label if round_no == 1 else f"{label} 교차 검토"
                    errors[key] = exc.details()
                    self.emit("model_error", model=key, text=errors[key])
                    return
                except Exception as exc:  # 예상 못 한 오류도 다른 모델 진행은 막지 않음
                    key = label if round_no == 1 else f"{label} 교차 검토"
                    errors[key] = f"{type(exc).__name__}: {exc}"
                    self.emit("model_error", model=key, text=errors[key])
                    return
                results[which] = answer
                on_done(which, answer, item)
                self.emit("answer", item=item)

            threads = [threading.Thread(target=work, args=(w, p), daemon=True) for w, p in jobs.items()]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return results

        if not discussion:
            which = target
            label = models[which][0]
            self.emit("stage", step=1, text=f"{label}가 답변하는 중" + (" (웹 검색 사용)" if web else ""))
            try:
                resume_id = getattr(self, "resume", "") if which == "claude" else ""
                review_item = next((x for x in previous if x.get("id") == getattr(self, "review_ref", "") and x.get("round") == 4), None)
                if review_item is not None:
                    # 🔧 지적 반영하기: 검토 내용을 실행했던 모델에게 (Claude 는 구현 세션을 이어서 → 파일을 다시 읽지 않음)
                    reviewer = str(review_item.get("model") or "")
                    fix = FIX_NOTE.format(reviewer=reviewer, review=review_item.get("content", ""))
                    self.emit("stage", step=1, text=f"{reviewer} 검토 지적을 {label}가 반영하는 중")
                    answer, item = ask(which, (RESUME_REVIEW_NOTE + fix) if resume_id else base_prompt(which) + fix,
                                       round_no=5, resume=resume_id or None, post=lambda a: {"review_ref": review_item.get("id")})
                elif resume_id:
                    # 승인 후: 새로 처음부터 하지 않고 멈춘 Claude 세션을 이어서 실행
                    approved = (cmd_once or []) + [t for t in (allow_once or [])]
                    approved += [a for a in getattr(self, "approved_names", []) if a not in approved]  # '항상 허용'으로 저장한 것도 알림
                    blocked = getattr(self, "blocked_cmds", [])
                    note = (RESUME_NOTE.format(approved=": " + ", ".join(approved)) if approved or getattr(self, "resume_reason", "") != "timeout"
                            else RESUME_TIMEOUT_NOTE)
                    if blocked:
                        note += "\nThe blocked command(s) were:\n" + "\n".join(f"- {c}" for c in blocked) + "\n"
                    self.emit("stage", step=1, text="승인한 내용으로 Claude가 이어서 작업하는 중")
                    answer, item = ask(which, note, resume=resume_id)
                elif which == "gpt" and getattr(self, "chat_image", False):
                    # 🎨 대화 중 이미지: 대화하다가 요청하면 GPT 가 이미지 생성 도구로 만든다 → 화면에 표시 + 저장 폴더
                    out_dir = self.chat_image_dir
                    prefix = "council_" + time.strftime("%Y%m%d_%H%M%S")
                    watch = (council_image.codex_image_dir(), out_dir)
                    before = council_image.snapshot(*watch)
                    refs = ("The attached image(s) are the latest images in this chat (generated earlier or attached by the user). "
                            "If the user asks to change \"it\", edit from them and keep what they did not ask to change.\n") if images else ""

                    def collect_chat(_answer: str) -> dict:
                        made = council_image.new_images(before, council_image.snapshot(*watch))
                        made = council_image.claim(made, _answer, out_dir, prefix)
                        saved = council_image.collect(made, out_dir, council_attach.attach_dir(store.data_dir, conversation_id)
                                                      / "generated", prefix, expected=opts["count"])
                        if not saved:
                            return {}
                        return {"gen_images": [x["shown"] for x in saved], "saved_files": [x["saved"] for x in saved],
                                "gen_sizes": [x["dims"] for x in saved] if any(x["dims"] for x in saved) else None,
                                "save_dir": str(out_dir), "chat_image": True,
                                "image_ratio": opts["ratio"]}
                    opts = getattr(self, "image_opts", {"ratio": council_image.DEFAULT_RATIO, "count": 1})
                    self.emit("stage", step=1, text="GPT가 답변하는 중 (이미지를 요청하면 생성, 장당 30초~1분)")
                    answer, item = ask(which, base_prompt(which) + council_image.CHAT_IMAGE_NOTE.format(
                                           refs=refs, prefix=prefix, count=opts["count"], ratio_rule=council_image.ratio_rule(opts["ratio"])),
                                       None, "image", post=collect_chat, wd=out_dir)
                else:
                    answer, item = ask(which, base_prompt(which))
                answers[label] = answer
                self.emit("answer", item=item)
            except Cancelled:
                stopped = True
            except CliFailure as exc:
                errors[label] = exc.details()
                self.emit("model_error", model=label, text=errors[label])
        else:
            try:
                folder = debate.turn_dir(store, conversation_id)
            except OSError:
                folder = None
            debate.write_log(folder, "질문.md", "질문", question + (f"\n\n(첨부: {', '.join(a['name'] for a in attached)})" if attached else "")
                             + ("\n\n- 웹 검색: 사용" if web else "") + (f"\n- 작업 폴더: {workdir}" if workdir else "")
                             + "".join(f"\n- 추가 폴더: {d}" for d in getattr(self, "extra_dirs", None) or []))
            # ---- V0.28.0 토론: 작성 요청이면 초안 → 검토, 아니면 1라운드 → 쟁점 정리 → (쟁점만) 2·3라운드 → 결론 카드 ----
            turn_no = sum(1 for x in previous if x.get("role") == "user")
            moderator = "claude" if turn_no % 2 == 0 else "gpt"  # 사회자는 질문마다 교대
            other_of = {"gpt": "claude", "claude": "gpt"}
            attach_summary = ("\n\n".join(f"### {a['name']}\n{a['summary']}" for a in attached if a["summary"])
                              or ("Attached: " + ", ".join(a["name"] for a in attached) if attached else "(none)"))
            short_context = None

            def mod_context() -> str:
                nonlocal short_context
                if short_context is None:  # 사회자는 두 답만 비교하면 되므로 맥락은 짧게
                    short_context = build_context(store, conversation_id, COMPACT_BUDGET_CHARS, sticky=False)[0]
                return short_context

            def moderate(prompt: str, stage: str, step_no: int) -> str:
                """사회자 호출. 이름을 가린(모델 A/B) 결과를 그대로 돌려준다 — 실제 이름으로는 호출한 쪽이 unblind. 실패하면 CliFailure."""
                self.emit("stage", step=step_no, text=stage)
                info: dict = {}
                label, name, model = models[moderator]
                text = call_model(moderator, model, prompt, "chat", timeout=timeout, cancel=token, info=info)
                tk = token_usage(moderator, info)
                cli_state.record(moderator, model, actual_model(moderator, info), tk.get("total", 0))
                mod_tokens.append(tk)
                return text

            mod_tokens: list[dict] = []

            def save_conclusion(card: dict | None, raw: str, extra: dict | None = None, by: str = "") -> None:
                label, name, model = models[moderator]
                text = debate.card_markdown(card, self.lang) if card else raw
                imgs: dict = {}
                if turn_images.get("gen_images"):
                    text = council_image.strip_local_links(text, self.lang)
                    card = council_image.strip_links_deep(card, self.lang) if card else card
                    imgs = {"gen_images": turn_images["gen_images"], "saved_files": turn_images["saved_files"],
                            "gen_sizes": turn_images["gen_sizes"] if any(turn_images.get("gen_sizes") or []) else None,
                            "save_dir": str(settings.image_dir()), "chat_image": True}
                total = sum(t.get("total", 0) for t in mod_tokens)
                item = store.append_message(
                    conversation_id, "assistant", text, "Council",
                    cli_model=by or (f"중립 정리(이름 가림) · {label}" + (f" · {model}" if model_label(name, model) else "")),
                    debate_dir=str(folder.relative_to(store.data_dir)) if folder else None,
                    tokens={"total": total} if total else None, card=card, **imgs, **(extra or {}))
                answers["Council"] = text
                debate.write_log(folder, "결론.md", "Council 최종 결론", text)
                self.emit("answer", item=item)

            flow = debate.classify(question) if mode == "chat" else "discuss"
            if flow == "write":
                # ✍️ 작성 요청: 한 모델이 초안 → 다른 모델이 고친 최종본 (방향이 틀렸다고 하면 그때만 토론)
                drafter = other_of[moderator]
                reviewer = moderator
                d_label, r_label = models[drafter][0], models[reviewer][0]
                self.emit("stage", step=1, text=f"✍️ 작성 요청 · {d_label}가 초안을 쓰는 중")
                try:
                    draft, _ = ask(drafter, base_prompt(drafter) + debate.WRITE_DRAFT_NOTE.format(other=r_label), 1,
                                   post=lambda a: {"flow": "write"})
                    debate.write_log(folder, f"1_{d_label}_초안.md", f"{d_label} · 초안", draft)
                    answers[d_label] = draft
                    self.emit("answer", item=produced[-1])
                    self.emit("stage", step=2, text=f"✍️ {r_label}가 초안을 검토하고 다듬는 중")
                    review, _ = ask(reviewer, base_prompt(reviewer) + debate.WRITE_REVIEW_NOTE.format(other=d_label, draft=draft), 2,
                                    post=lambda a: {"flow": "write"})
                    debate.write_log(folder, f"2_{r_label}_검토.md", f"{r_label} · 검토·개선", review)
                    answers[r_label] = review
                    self.emit("answer", item=produced[-1])
                    final_text, changes, verdict, issue = debate.parse_review(review)
                    if verdict != "major" or token.cancelled:
                        card = {"conclusion": (f"{d_label}의 초안을 {r_label}가 검토해 다듬은 최종본입니다." if self.lang != "en"
                                               else f"Final version: {d_label}'s draft, reviewed and improved by {r_label}."),
                                "confidence": "높음", "deliverable": final_text, "actions": [], "decisions": [], "checks": [],
                                "agreed": changes, "disputed": []}
                        save_conclusion(card, final_text, {"flow": "write"}, by=f"✍️ {d_label} 초안 → {r_label} 검토")
                    else:
                        # 방향이 갈림 → 초안 작성자가 답하고, 사회자가 고른다 (자연스럽게 토론으로)
                        self.emit("stage", step=3, text=f"✍️ 방향이 갈려 {d_label}가 검토에 답하는 중")
                        reply, _ = ask(drafter, base_prompt(drafter) + debate.WRITE_RESPOND_NOTE.format(
                            other=r_label, issue=issue or "-", draft=draft, theirs=final_text), 6, post=lambda a: {"flow": "write"})
                        debate.write_log(folder, f"3_{d_label}_답변.md", f"{d_label} · 검토에 대한 답변", reply)
                        self.emit("answer", item=produced[-1])
                        va, vb, mapping = debate._blind(random.SystemRandom(),
                                                        reply if drafter == "gpt" else review, reply if drafter == "claude" else review)
                        raw = debate.unblind(moderate(debate.WRITE_FINAL_PROMPT.format(context=mod_context(), question=question,
                                                                                       a=debate.blind_names(va, mapping), b=debate.blind_names(vb, mapping)),
                                                      "두 버전 중 더 나은 쪽으로 최종본을 정리하는 중", 4), mapping)
                        save_conclusion(debate.parse_card(raw), raw, {"flow": "write"})
                except Cancelled:
                    stopped = True
                except CliFailure as exc:
                    errors["작성"] = exc.details()
                    self.emit("model_error", model="Council", text=errors["작성"])
            else:
                # 1라운드: 서로의 답을 보지 않고 동시에
                self.emit("stage", step=1, text="1라운드 · GPT와 Claude가 각자 독립적으로 답변하는 중" + (" (웹 검색 사용)" if web else ""))
                first = run_parallel({w: base_prompt(w, "plan") + debate.ROUND1_NOTE for w in ("gpt", "claude")}, 1,
                                     lambda w, a, it: debate.write_log(folder, f"1_{models[w][0]}.md", f"{models[w][0]} · 1차 의견", a, it.get("cli_model", "")))
                for w, a in first.items():
                    answers[models[w][0]] = a
                stopped = token.cancelled
                if len(first) == 2 and not token.cancelled:
                    try:
                        # 쟁점 정리: 합의면 이 호출이 바로 결론 (절약 모드는 쟁점이 있어도 여기서 결론)
                        prompt, mapping = debate.analyze_prompt(random.SystemRandom(), context=mod_context(), question=question,
                                                                attachments=attach_summary, gpt1=first["gpt"], claude1=first["claude"],
                                                                work=mode == "work")
                        blind = moderate(prompt, "두 답변을 비교해 합의점과 쟁점을 정리하는 중", 2)
                        raw = debate.unblind(blind, mapping)
                        status, disputes_blind, _ = debate.parse_analysis(blind)
                        _, disputes, card = debate.parse_analysis(raw)
                        if status != "disputed" or not disputes:
                            # 합의 → 결론. 형식이 틀렸으면 받은 글을 그대로 결론으로
                            save_conclusion(card, raw, {"agreement": status or None})
                        else:
                            names = {"A": mapping["A"], "B": mapping["B"]}
                            dtext = debate.disputes_text(disputes, names)
                            ana = store.append_message(conversation_id, "assistant", dtext, "Moderator", round=7,
                                                       cli_model=f"쟁점 정리 · {models[moderator][0]}", disputes=disputes,
                                                       names=names)
                            debate.write_log(folder, "쟁점.md", "쟁점 정리", dtext)
                            self.emit("answer", item=ana)
                            # 2라운드: 쟁점만 교차 반박
                            self.emit("stage", step=3, text=f"2라운드 · 쟁점 {len(disputes)}개만 서로 반박하는 중")
                            jobs = {w: base_prompt(w, "plan") + debate.ROUND2_NOTE.format(other=models[other_of[w]][0], disputes=dtext)
                                    for w in ("gpt", "claude")}
                            second = run_parallel(jobs, 2, lambda w, a, it: debate.write_log(
                                folder, f"2_{models[w][0]}_반박.md", f"{models[w][0]} · 쟁점 반박", a, it.get("cli_model", "")))
                            replies = {w: second.get(w, "(답변 실패)") for w in ("gpt", "claude")}
                            left = debate.unresolved(second.get("gpt", ""), second.get("claude", ""), len(disputes)) if len(second) == 2 else []
                            if left and not token.cancelled:
                                # 3라운드: 둘 다 입장을 유지한 쟁점만 마지막 반박
                                rest = [disputes[i - 1] for i in left]
                                rtext = debate.disputes_text(rest, names)
                                self.emit("stage", step=4, text=f"3라운드 · 아직 갈린 쟁점 {len(rest)}개만 마지막으로 반박하는 중")
                                jobs = {w: base_prompt(w, "plan") + debate.ROUND3_NOTE.format(
                                            other=models[other_of[w]][0], disputes=rtext, theirs=second[other_of[w]])
                                        for w in ("gpt", "claude")}
                                third = run_parallel(jobs, 6, lambda w, a, it: debate.write_log(
                                    folder, f"3_{models[w][0]}_최종반박.md", f"{models[w][0]} · 마지막 반박", a, it.get("cli_model", "")))
                                for w in ("gpt", "claude"):
                                    if w in third:
                                        replies[w] += "\n\n--- round 3 (final) ---\n" + third[w]
                            if not token.cancelled:
                                raw = moderate(debate.final_prompt(mapping, context=mod_context(), question=question,
                                                                   attachments=attach_summary, gpt1=first["gpt"], claude1=first["claude"],
                                                                   disputes=debate.disputes_text(disputes_blind),
                                                                   gpt2=debate.blind_names(replies["gpt"], mapping),
                                                                   claude2=debate.blind_names(replies["claude"], mapping),
                                                                   work=mode == "work"),
                                               "토론 내용을 최종 결론으로 정리하는 중", 5)
                                raw = debate.unblind(raw, mapping)
                                save_conclusion(debate.parse_card(raw), raw, {"agreement": "disputed", "rounds": 3 if left else 2})
                    except Cancelled:
                        stopped = True
                    except CliFailure as exc:
                        errors["Council"] = exc.details()
                        self.emit("model_error", model="Council", text=errors["Council"])
                    stopped = stopped or token.cancelled
            if mode == "work" and "Council" in answers and not token.cancelled:
                # Work 모드 토론: 둘 다 읽기만 하며 분석 → 토론 → 합의된 작업 명세 → 한 모델이 실행하고 스스로 확인 → 끝.
                # (V0.29.0: 구현 뒤 다른 모델 검토 → 지적 반영으로 같은 일을 두 번 하던 단계를 없앰. 고칠 점은 실행 전에 합의)
                doer = executor
                d_label = models[doer][0]
                self.emit("stage", step=6, text=f"합의된 내용대로 {d_label}가 작업하는 중")
                try:
                    report, item = ask(doer, base_prompt(doer) + IMPLEMENT_NOTE.format(conclusion=answers["Council"])
                                       + (PROGRESS_NOTE if doer == "claude" else ""), 3)
                    debate.write_log(folder, f"3_{d_label}_구현.md", f"{d_label} · 구현", report, item.get("cli_model", ""))
                    self.emit("answer", item=item)
                except Cancelled:
                    stopped = True
                except CliFailure as exc:
                    key = f"{d_label} 구현"
                    errors[key] = exc.details()
                    self.emit("model_error", model=key, text=errors[key])

        if mode == "work" and workdir and getattr(self, "handoff", False):
            # 인수인계 기록: 실제로 무언가를 한 작업만 (파일을 읽기만 한 질문은 남기지 않음)
            work_items = [it for it in produced if it.get("mode") in ("work", "edit")]
            if work_items:
                try:
                    changed = []
                    if track_git:
                        try:
                            changed = [f["path"] for f in council_edit.changes(workdir)["files"]]
                        except council_edit.EditError:
                            changed = []
                    did = (changed or council_handoff.files_from_activity(work_items) or council_handoff.used_shell(work_items)
                           or any(it.get("paused") for it in work_items) or any(it.get("model") == "GPT" for it in work_items))
                    if did:
                        council_handoff.append_entry(workdir, self.lang, question, work_items, changed or None)
                        self.emit("summary", text="작업 폴더의 HANDOFF.md 에 인수인계 기록을 남겼습니다.")
                except OSError as exc:
                    self.emit("warning", text=f"HANDOFF.md 에 기록하지 못했습니다: {exc}")

        if track_git:
            # 끝나면 바뀐 파일·내용을 기록 → 화면에서 확정(커밋) 또는 되돌리기
            try:
                ch = council_edit.changes(workdir)
                if ch["files"]:
                    names = ", ".join(f["path"] for f in ch["files"][:8]) + (" …" if len(ch["files"]) > 8 else "")
                    rec = store.append_message(conversation_id, "edit", f"변경된 파일 {len(ch['files'])}개: {names}", "변경",
                                               workdir=str(workdir), files=ch["files"], diff=ch["diff"], action="pending")
                    self.emit("answer", item=rec)
            except council_edit.EditError as exc:
                self.emit("warning", text=f"변경 내용을 확인하지 못했습니다: {exc}")

        if stopped or token.cancelled:
            done_part = f" 완료된 답변: {', '.join(answers)}." if answers else ""
            elapsed = int(time.time() - started_at)
            detail = [f"방법: {token.reason}" if token.reason else "",
                      f"중지 시점: {getattr(self, 'last_stage', '') or '-'}", f"경과 {elapsed // 60}분 {elapsed % 60}초"]
            text = "사용자가 답변 생성을 중지했습니다 (" + " · ".join(d for d in detail if d) + ")." + done_part
            if answers:
                store.append_message(conversation_id, "error", text, "오류")
            else:  # 답이 하나도 없으면 질문을 다음 맥락에서 제외
                store.append_message(conversation_id, "error", text, "오류", failed_message_id=user_item["id"])
            self.emit("stopped", text=text)
        elif not answers:
            text = "모든 모델 호출이 실패했습니다.\n\n" + "\n\n".join(errors.values())
            # 질문은 원문에 남기되, 실패 기록을 붙여 다음 질문의 모델 컨텍스트에서는 제외한다.
            store.append_message(conversation_id, "error", text, "오류", failed_message_id=user_item["id"])
            self.emit("error", text=text)
        elif errors:
            # 일부만 실패: 화면을 새로고침해도 실패 사실이 보이도록 기록 (모델 컨텍스트에서는 제외)
            text = "일부 모델 호출이 실패했습니다.\n\n" + "\n\n".join(errors.values())
            store.append_message(conversation_id, "error", text, "오류")
        meta = store.detail(conversation_id)["meta"]
        self.emit("done", meta=meta, errors=errors)


def open_browser() -> None:
    """앱 창(Edge/Chrome --app, 기본) 또는 브라우저 탭 — ⚙ 환경설정의 '창 열기'."""
    time.sleep(0.8)
    council_app.open_window(f"http://{HOST}:{PORT}", settings.window_mode())


def stop_old_server() -> str:
    """같은 포트에서 돌고 있는 이전 AI Council 서버를 종료시킨다. 반환: 이전 버전 문자열 또는 ''."""
    import urllib.request

    base = f"http://{HOST}:{PORT}"
    try:
        with urllib.request.urlopen(base + "/api/status", timeout=3) as res:
            status = json.loads(res.read().decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(status, dict) or not status.get("ok"):
        return ""
    old = str(status.get("version", "?"))
    try:
        req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass
    return old


def running_version() -> str:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/api/status", timeout=3) as res:
            status = json.loads(res.read().decode("utf-8"))
        return str(status.get("version", "")) if isinstance(status, dict) and status.get("ok") else ""
    except Exception:
        return ""


class AlreadyRunning(Exception):
    pass


class CouncilServer(ThreadingHTTPServer):
    """포트를 이 서버 하나만 쓰도록 연다.
    Windows 에서는 기본 설정(SO_REUSEADDR)이면 이미 켜진 서버가 있어도 같은 포트를 또 열 수 있어서,
    업데이트 후 새 서버가 뜨더라도 요청은 계속 예전 서버로 가는 문제가 있었다 (V0.9.5 까지)."""
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


# aicouncil:// 링크로 켜짐 (council_app.register_link): 창을 열지 않고, 이미 켜진 Council 은 버전이 달라도 끄지 않는다
FROM_LINK = any(a == "--from-link" or a.lower().startswith(council_app.LINK_SCHEME + ":") for a in sys.argv[1:])


def bind_server() -> ThreadingHTTPServer:
    # 먼저 이미 켜진 Council 이 있는지 확인한다 (포트를 열 수 있는지로만 판단하면 Windows 에서 겹쳐 뜰 수 있음)
    running = running_version()
    if running and FROM_LINK:
        raise AlreadyRunning()
    if running == VERSION and not os.environ.get("AI_COUNCIL_NO_BROWSER"):
        raise AlreadyRunning()  # 같은 버전이 켜져 있으면 새로 띄우지 않고 브라우저만 연다
    if running:
        print(f"이미 실행 중이던 AI Council V{running} 서버를 종료하고 새 버전으로 다시 시작합니다...", flush=True)
        # 예전 버전 문제로 여러 개가 겹쳐 떠 있을 수 있으므로 응답이 없을 때까지 모두 종료
        for _ in range(40):
            if not running_version():
                break
            stop_old_server()
            time.sleep(0.5)
    for attempt in range(20):
        try:
            return CouncilServer((HOST, PORT), Handler)
        except OSError:
            if FROM_LINK and running_version():
                raise AlreadyRunning()  # 링크를 여러 번 눌러 거의 동시에 켜진 경우: 먼저 뜬 쪽을 그대로 씀
            time.sleep(0.5)
    raise SystemExit(
        f"포트 {PORT}을(를) 사용할 수 없습니다. 다른 프로그램이 사용 중이거나 이전 서버가 응답하지 않습니다.\n"
        + ("작업 관리자에서 python.exe / pythonw.exe 를 종료한 뒤 다시 실행하세요." if os.name == "nt"
           else "활성 상태 보기(Activity Monitor)에서 Python 을 종료한 뒤 다시 실행하세요.")
    )


LOG_MAX_BYTES = 1_000_000


def use_log_file() -> Path | None:
    """창 없이(pythonw) 실행되면 출력할 곳이 없으므로 data/logs/server.log 로 보낸다."""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    log_dir = store.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / "server.log"
    if log.exists() and log.stat().st_size > LOG_MAX_BYTES:
        os.replace(log, log.with_suffix(".log.1"))
    handle = open(log, "a", encoding="utf-8", buffering=1)
    handle.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 시작 =====\n")
    sys.stdout = sys.stderr = handle
    return log


def show_error(message: str) -> None:
    """창 없이 실행 중일 때 시작 오류를 알림 창으로 보여 준다."""
    print(message, flush=True)
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, "AI Council", 0x10)
        except Exception:
            pass


def main() -> None:
    if FROM_LINK:
        os.environ["AI_COUNCIL_NO_BROWSER"] = "1"  # 화면은 링크를 연 쪽(FlowX 등)이 보여 준다
    log = use_log_file()
    try:
        run(log)
    except AlreadyRunning:
        if os.environ.get("AI_COUNCIL_NO_BROWSER"):
            print("이미 실행 중 → 그대로 둡니다.", flush=True)
        else:
            print("이미 실행 중 → 창만 엽니다.", flush=True)
            council_app.open_window(f"http://{HOST}:{PORT}", settings.window_mode())
    except SystemExit as exc:
        if log is not None and exc.code not in (None, 0):
            show_error(str(exc.code))
        raise
    except Exception as exc:
        if log is None:
            raise
        import traceback
        traceback.print_exc()
        show_error(f"AI Council을 시작하지 못했습니다.\n\n{type(exc).__name__}: {exc}\n\n자세한 내용: {log}")
        raise SystemExit(1)


def _register_link() -> None:
    """aicouncil:// 등록(Windows). 실패해도 Council 실행에는 영향 없음."""
    try:
        if council_app.register_link():
            print("aicouncil:// 링크 등록 확인", flush=True)
    except Exception as exc:
        print(f"aicouncil:// 링크 등록 실패: {exc}", flush=True)


def run(log: Path | None) -> None:
    if not INDEX.exists():
        raise SystemExit(f"Missing UI file: {INDEX}")
    server = bind_server()
    print(f"AI Council V{VERSION}: http://{HOST}:{PORT}  (종료: 화면의 '앱 종료' 또는 Ctrl+C)")
    threading.Thread(target=_register_link, daemon=True).start()
    if not os.environ.get("AI_COUNCIL_NO_BROWSER"):  # 업데이트 후 재시작 때는 브라우저를 새로 열지 않음
        threading.Thread(target=open_browser, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
