"""AI Council 공용 코드: CLI 탐색·호출, 공용 상수, 예외.

웹 서버(ai_council_web.py)와 저장 계층이 함께 사용한다.
API 키를 사용하지 않으며, CLI 실패 시 다른 경로로 우회하지 않는다.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"
SETUP_NAME = "Setup.cmd" if IS_WINDOWS else "Setup-mac.command"  # 화면 안내에 쓰는 설치 도우미 이름

if not IS_WINDOWS:
    # Finder 에서 실행하면 터미널 설정(PATH)이 안 읽혀 brew·npm·claude 를 못 찾을 수 있어 흔한 위치를 더한다
    _extra = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin"),
              str(Path.home() / ".npm-global" / "bin"), str(Path.home() / ".claude" / "local")]
    _path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(_path + [d for d in _extra if d not in _path and os.path.isdir(d)])

ACCOUNT_DEFAULT = "account default"
# 이전 버전과의 호환용 이름
GPT_MODEL_LABEL = ACCOUNT_DEFAULT

TIMEOUT_SECONDS = 180
SUMMARY_TIMEOUT_SECONDS = 180


LOGIN_HINT = {"claude": "claude auth login", "codex": "codex login"}
_AUTH_WORDS = ("not logged in", "failed to authenticate", "oauth session expired", "session expired", "could not be refreshed",
               "invalid api key", "please run /login", "authentication_error", "login required",
               "please log in", "please login", "token expired", "refresh token")


def is_auth_error(text: str) -> bool:
    """CLI 출력이 로그인 만료·미로그인 오류인지 (Claude: OAuth session expired, Codex: 401 등)."""
    low = (text or "").lower()
    return any(w in low for w in _AUTH_WORDS)


class CliFailure(RuntimeError):
    def __init__(self, name: str, message: str, stdout: str = "", stderr: str = ""):
        super().__init__(message)
        self.name = name
        self.stdout = stdout
        self.stderr = stderr

    def hint(self) -> str:
        blob = f"{self.stderr}\n{self.stdout}".lower()
        tips = []
        if "model metadata for" in blob and "not found" in blob:
            tips.append("설치된 Codex CLI가 이 모델을 모릅니다(구버전 가능성). 터미널에서 "
                        "'npm i -g @openai/codex@latest' 로 업데이트한 뒤 AI Council을 다시 시작하세요.")
        if self.name == "claude" and ("or newer is required" in blob or "update claude code" in blob
                                      or "unrecognized_model" in blob):
            tips.append("설치된 Claude Code가 이 모델을 지원하지 않는 구버전입니다. 터미널에서 'claude update' 를 "
                        "실행한 뒤 AI Council을 다시 시작하세요. 그 전까지는 모델을 '계정 기본값'으로 두세요.")
        if "not supported when using codex with a chatgpt account" in blob:
            tips.append("이 GPT 모델은 ChatGPT 구독 계정의 Codex에서 거절되었습니다. '계정 기본값'에서도 같은 오류라면 "
                        "%USERPROFILE%\\.codex\\config.toml 의 model 설정 때문이니, 그 값을 바꾸거나 "
                        "'모델 설정 → 직접 입력'으로 동작하는 모델을 지정하세요.")
        if is_auth_error(blob):
            tips.append(f"{self.name} 로그인이 만료되었거나 필요합니다. Council 왼쪽 아래 '버전 다시 확인' → 빨간 '로그인하기'를 누르거나, "
                        f"터미널에서 '{LOGIN_HINT.get(self.name, self.name + ' login')}' 를 실행한 뒤 다시 보내세요.")
        if is_capacity_error(blob):
            tips.append("모델 서버가 일시적으로 붐벼 요청이 거절되었습니다 (사용량 한도 초과가 아님). 잠시 후 다시 보내거나, "
                        "'모델 설정'에서 다른 모델(또는 계정 기본값)을 고르세요. Chat 모드에서는 한 번 자동으로 다시 시도합니다.")
        if "rate limit" in blob or "usage limit" in blob:
            tips.append("구독 사용량 한도에 도달했을 수 있습니다. 잠시 후 다시 시도하거나 다른 모델을 선택하세요.")
        return "\n→ ".join(tips)

    def details(self) -> str:
        text = f"{self.name}: {self}"
        hint = self.hint()
        if hint:
            text += f"\n→ {hint}"
        if self.stderr:
            text += f"\n\nstderr:\n{trim_log(self.stderr)}"
        if self.stdout:
            text += f"\n\nstdout:\n{self.stdout[-2000:]}"
        return text


_CAPACITY = ("at capacity", "overloaded", "server is busy", "temporarily unavailable", "try a different model", "529")


def is_capacity_error(blob: str) -> bool:
    """모델 서버 혼잡으로 거절됨 (Codex: 'Selected model is at capacity', Claude: 'Overloaded')."""
    b = (blob or "").lower()
    return any(k in b for k in _CAPACITY[:5]) or ("529" in b and "overload" in b)


CAPACITY_RETRY_DELAY = 15  # 혼잡 오류면 이만큼 기다렸다가 한 번 다시 시도 (대화·읽기 전용 모드만)


def trim_log(text: str, limit: int = 3000) -> str:
    """CLI 로그에서 프롬프트 에코 등은 빼고 오류·경고 줄 위주로 보여준다."""
    keys = ("error", "warning", "fail", "denied", "invalid", "not found", "unauthorized", "limit", "required", "not support",
            "capacity", "overloaded")
    lines = [l for l in text.splitlines() if any(k in l.lower() for k in keys)]
    picked = "\n".join(dict.fromkeys(lines)) if lines else text
    return picked[-limit:]


def decode_output(data: bytes) -> str:
    """CLI 출력은 UTF-8, Windows 명령 프롬프트(cmd) 오류는 한글 코드페이지(cp949)일 수 있어 둘 다 처리."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        import locale
        for enc in (locale.getpreferredencoding(False), "cp949"):
            try:
                return data.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        return data.decode("utf-8", errors="replace")


def win_cmdline(command: list[str]) -> list[str] | str:
    """.cmd 프로그램(npm.cmd, codex.cmd 등)을 cmd.exe /s /c 로 실행할 때 쓸 명령줄.
    cmd 의 /s 는 명령 전체의 첫·마지막 따옴표를 벗기므로, 경로에 공백이 있으면
    ("C:\\Program Files\\nodejs\\npm.cmd") 'C:\\Program' 을 찾을 수 없다는 오류가 난다 (V0.12.1 까지).
    → .cmd 이하 전체를 한 번 더 따옴표로 감싼 문자열로 넘긴다. 그 외에는 목록 그대로."""
    if len(command) >= 5 and [c.lower() for c in command[1:4]] == ["/d", "/s", "/c"]:
        return subprocess.list2cmdline(command[:4]) + ' "' + subprocess.list2cmdline(command[4:]) + '"'
    return command


def resolve_command(name: str) -> list[str]:
    exe = shutil.which(f"{name}.exe")
    if exe:
        return [exe]

    cmd = shutil.which(f"{name}.cmd")
    if cmd:
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", cmd]

    if os.name != "nt":  # 개발·테스트 환경(리눅스/맥)용
        plain = shutil.which(name)
        if plain:
            return [plain]

    raise CliFailure(name, f"{name} CLI를 찾을 수 없습니다. PATH 설정을 확인하세요.")


def codex_args(model: str = "", web: bool = False, disable_mcp: list[str] | tuple = (), write: bool = False) -> list[str]:
    args = ["--search"] if web else []  # --search, -c 는 exec 앞에 오는 전체 옵션
    if write:  # Work 모드: 샌드박스 안에서 인터넷 허용 (npm·pip 설치 등). 쓰기는 여전히 작업 폴더 안만
        args += ["-c", "sandbox_workspace_write.network_access=true"]
    for server in disable_mcp:  # Codex 에 등록된 MCP 서버는 이번 실행에서 끈다 (GPT 쪽 MCP 는 아직 미지원)
        args += ["-c", f"mcp_servers.{server}.enabled=false"]
    args.append("exec")
    if model and model != ACCOUNT_DEFAULT:
        args += ["--model", model]
    # Work 모드: 작업 폴더 안에서만 쓰기·명령 실행이 되는 샌드박스 (인터넷은 위 설정으로 허용). 그 외에는 읽기 전용
    args += ["--ephemeral", "--skip-git-repo-check", "--sandbox", "workspace-write" if write else "read-only", "--color", "never"]
    return args


def claude_args(model: str = "", stream: bool = False, persist: bool = False) -> list[str]:
    # JSON 출력: 답변 본문(result)과 실제로 쓴 모델(modelUsage)을 함께 받는다
    # stream: 도구를 쓰는 실행은 한 줄씩(stream-json) 받아 진행 상황(어떤 도구·명령을 쓰는지)을 화면에 보여 준다
    # persist: Work 모드는 세션을 남겨, 승인 후 같은 세션을 이어서(--resume) 실행한다 (처음부터 다시 하지 않게)
    keep = [] if persist else ["--no-session-persistence"]
    args = ["-p", *keep, "--output-format", "stream-json", "--verbose"] if stream else \
        ["-p", *keep, "--output-format", "json"]
    if model and model != ACCOUNT_DEFAULT:
        args += ["--model", model]
    return args


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
            timeout=15,
        )
    else:
        # Mac·Linux: CLI(codex 등)는 자식 프로세스를 띄우므로 같은 프로세스 그룹 전체를 종료
        import signal
        try:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if process.poll() is None:
        process.kill()


class Cancelled(CliFailure):
    """사용자가 중지 버튼을 눌러 CLI 호출이 취소됨."""

    def __init__(self, name: str):
        super().__init__(name, "사용자가 답변 생성을 중지했습니다.")


class CancelToken:
    """진행 중인 CLI 프로세스를 중지하기 위한 토큰 (대화 하나당 하나).
    토론 모드에서는 GPT·Claude 가 동시에 돌기 때문에 여러 프로세스를 함께 관리한다."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._processes: set[subprocess.Popen] = set()
        self.reason = ""  # 중지 방법 (button | esc) — 기록용

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            processes = list(self._processes)
        for process in processes:
            _kill_tree(process)

    def attach(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.add(process)
        if self._event.is_set():  # 시작 직전에 중지된 경우
            _kill_tree(process)

    def detach(self, process: subprocess.Popen | None = None) -> None:
        with self._lock:
            if process is None:
                self._processes.clear()
            else:
                self._processes.discard(process)


class Inbox:
    """↪ 진행 중인 Claude 에게 사용자 메시지를 끼워 넣는 통로 (Claude Code --input-format stream-json, 데스크톱 앱처럼).
    put() 은 지금 실행 중인 Claude 가 받을 수 있을 때만 True. 받지 못하면 False → 화면이 대기열에 넣는다."""

    def __init__(self) -> None:
        import threading as _th
        self._lock = _th.Lock()
        self._event = _th.Event()
        self._items: list[str] = []
        self.open = False

    def start(self) -> None:
        with self._lock:
            self.open = True

    def put(self, text: str) -> bool:
        with self._lock:
            if not self.open:
                return False
            self._items.append(text)
        self._event.set()
        return True

    def take(self) -> list[str]:
        with self._lock:
            items, self._items = self._items, []
            self._event.clear()
            return items

    def close(self) -> list[str]:
        """더 받지 않음. 아직 Claude 에게 쓰지 못한 메시지를 돌려준다."""
        with self._lock:
            self.open = False
            items, self._items = self._items, []
            return items

    def wait(self, seconds: float) -> None:
        self._event.wait(seconds)


_RESULT_LINE = re.compile(rb'\s*\{\s*"type"\s*:\s*"result"')  # stream-json 의 한 차례 답 끝 줄


def _is_result_line(raw: bytes) -> bool:
    if _RESULT_LINE.match(raw):
        return True
    if b'"result"' not in raw:
        return False
    try:
        return json.loads(raw).get("type") == "result"
    except (ValueError, AttributeError):
        return False


INTERJECT_NOTE = "(The user sent this while you were working. Take it into account from here on.)\n"


def _user_line(text: str) -> bytes:
    return (json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
                       ensure_ascii=False) + "\n").encode("utf-8")


def _communicate_lines(process: subprocess.Popen[bytes], prompt: str, timeout: int, on_line,
                       hard_limit: int | None = None, inbox: "Inbox | None" = None) -> tuple[bytes, bytes]:
    """communicate() 와 같지만 stdout 을 한 줄씩 읽으며 on_line(줄) 을 부른다 (진행 상황 표시용).
    timeout 은 '출력이 없는 시간' 기준이다: 진행 상황이 계속 들어오면 기다리고, timeout 초 동안 아무 출력이 없을 때만 멈춘다.
    hard_limit: 출력이 있어도 넘지 않는 전체 상한 (초)."""
    import threading as _th
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    started = last = time.time()

    result_seen = _th.Event()  # stream-json 입력: 한 차례 답이 끝남 (끼어든 메시지가 없으면 입력을 닫아 Claude 를 끝낸다)

    def read_out() -> None:
        nonlocal last
        assert process.stdout is not None
        for raw in process.stdout:
            last = time.time()
            out_chunks.append(raw)
            if inbox is not None and _is_result_line(raw):
                result_seen.set()
                inbox._event.set()
            try:
                on_line(raw.decode("utf-8", "replace"))
            except Exception:
                pass  # 진행 표시 실패가 작업을 멈추면 안 된다

    def read_err() -> None:
        assert process.stderr is not None
        err_chunks.append(process.stderr.read())

    readers = [_th.Thread(target=read_out, daemon=True), _th.Thread(target=read_err, daemon=True)]
    for t in readers:
        t.start()
    def feed() -> None:  # 끼어든 메시지를 쓰고, 답이 끝났는데 더 쓸 것이 없으면 입력을 닫는다
        assert process.stdin is not None
        try:
            while process.poll() is None:
                inbox.wait(0.5)
                items = inbox.take()
                if items:
                    for text in items:
                        process.stdin.write(_user_line(INTERJECT_NOTE + text))
                    process.stdin.flush()
                    result_seen.clear()  # 새 메시지 → 그 답(result)을 다시 기다림
                    continue
                if result_seen.is_set():
                    left = inbox.close()
                    if left:  # 닫는 사이에 들어온 메시지 → 마저 쓰고 계속
                        inbox.open = True
                        for text in left:
                            process.stdin.write(_user_line(INTERJECT_NOTE + text))
                        process.stdin.flush()
                        result_seen.clear()
                        continue
                    break
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

    try:
        assert process.stdin is not None
        if inbox is not None:
            process.stdin.write(_user_line(prompt))
            process.stdin.flush()
            inbox.start()
            _th.Thread(target=feed, daemon=True).start()
        else:
            process.stdin.write(prompt.encode("utf-8"))
            process.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    limit = hard_limit or 0
    while True:
        try:
            process.wait(timeout=2)
            break
        except subprocess.TimeoutExpired:
            now_ = time.time()
            if now_ - last > timeout or (limit and now_ - started > limit):
                for t in readers:
                    t.join(0.2)
                raise subprocess.TimeoutExpired(process.args, int(now_ - started), b"".join(out_chunks), b"".join(err_chunks))
    for t in readers:
        t.join(10)
    return b"".join(out_chunks), b"".join(err_chunks)


def run_cli(name: str, arguments: list[str], prompt: str, timeout: int = TIMEOUT_SECONDS, cwd: Path | str | None = None,
            info: dict | None = None, cancel: CancelToken | None = None) -> str:
    """CLI에 prompt를 stdin으로 전달하고 stdout을 돌려준다. 실패하면 CliFailure."""
    if cancel is not None and cancel.cancelled:
        raise Cancelled(name)
    command = win_cmdline(resolve_command(name) + arguments)
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd or ROOT),
            creationflags=creation_flags,
            start_new_session=os.name != "nt",  # Mac·Linux: 중지할 때 자식 프로세스까지 함께 끄기 위해 그룹 분리
        )
    except OSError as exc:
        raise CliFailure(name, f"{name} 실행 실패: {exc}") from exc

    if cancel is not None:
        cancel.attach(process)
    if info is not None:
        info["_process"] = process  # 승인이 필요한 지점에서 멈추기 위해 (PermissionWatch)
    on_line = (info or {}).get("on_line")
    if not on_line and (info or {}).get("inbox") is not None:
        info["inbox"].open = False  # 스트리밍하지 않는 실행 (도구 없는 Chat 등) → 끼어들기 대신 대기열
    try:
        if on_line:
            inbox = (info or {}).get("inbox") if "--input-format" in arguments else None
            if inbox is None and (info or {}).get("inbox") is not None:
                info["inbox"].open = False  # 끼어들 수 없는 실행 → 이후 메시지는 대기열로
            try:
                stdout_bytes, stderr_bytes = _communicate_lines(process, prompt, timeout, on_line, (info or {}).get("hard_limit"), inbox)
            finally:
                if inbox is not None:
                    inbox.open = False  # 이 실행은 끝 — 전하지 못한 메시지는 inbox 에 남아 서버가 대기열로 돌린다
        else:
            stdout_bytes, stderr_bytes = process.communicate(input=prompt.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_tree(process)
        try:
            stdout_bytes, stderr_bytes = process.communicate(timeout=10)
        except Exception:
            stdout_bytes, stderr_bytes = b"", b""
        stdout_bytes = stdout_bytes or (exc.output or b"")
        stderr_bytes = stderr_bytes or (exc.stderr or b"")
        if info is not None:
            info["timed_out"] = True
        raise CliFailure(
            name,
            (f"{timeout}초 동안 진행이 없어 멈췄습니다." if on_line else f"{timeout}초 제한 시간을 초과했습니다."),
            stdout_bytes.decode("utf-8", errors="replace").strip(),
            stderr_bytes.decode("utf-8", errors="replace").strip(),
        )
    except (BrokenPipeError, OSError):
        # 중지로 프로세스가 먼저 종료되면 stdin 쓰기가 실패할 수 있음
        if cancel is not None and cancel.cancelled:
            raise Cancelled(name)
        raise
    finally:
        if cancel is not None:
            cancel.detach(process)
    if cancel is not None and cancel.cancelled:
        raise Cancelled(name)

    stdout = decode_output(stdout_bytes).strip()
    stderr = decode_output(stderr_bytes).strip()
    if info is not None:
        info["stderr"] = stderr
    if process.returncode != 0:
        raise CliFailure(name, f"종료 코드 {process.returncode}", stdout, stderr)
    if not stdout:
        raise CliFailure(name, "CLI가 빈 응답을 반환했습니다.", stdout, stderr)
    return stdout


# ---------- Chat 모드 / Work 모드 ----------
# chat: 도구 없음 · work: 작업 폴더에서 읽기·만들기·고치기·명령 실행(허용 목록 + 승인)
# read: 작업 폴더 읽기만 (토론 1·2라운드의 계획 단계에서 내부적으로 사용) · edit: 예전 이름 (= work)
# image: 🎨 이미지 생성 (GPT 가 Codex 이미지 생성 도구로 만들고, 작업 폴더 = 저장 폴더)
MODES = {"chat", "work", "edit", "read", "image"}
FOLDER_MODES = {"work", "edit", "read", "image"}
WRITE_MODES = {"work", "edit"}
CHAT_SYSTEM_PROMPT = (
    "You are a helpful, knowledgeable assistant in a chat app. Answer the user's question directly "
    "and conversationally. You have no tools and no file access in this mode."
)
CHAT_WEB_SYSTEM_PROMPT = (
    "You are a helpful, knowledgeable assistant in a chat app. You may use web search and web fetch to "
    "verify facts. Prefer official documentation and primary sources, cite the URLs you relied on, and "
    "clearly mark anything you could not verify. Do not read or modify local files."
)
WEB_TOOLS = "WebSearch,WebFetch"
HISTORY_SERVER = "council"
HISTORY_RULE = (
    "\n\n## Council chat history tools\n"
    "You have read-only tools from the `council` MCP server: list_projects, list_chats, search_chats, read_chat. They search "
    "and read the user's other chats in this Council app (GPT, Claude and the user's past messages). Use them when the "
    "question depends on earlier work in other chats or on details not in this conversation (e.g. \"what did we decide in the "
    "VQC chat\", \"the value from last week\"). Search with short distinctive words, then read the best chat around the hit. "
    "Do not call them for questions this conversation already answers. Say which chat you used.\n"
)


def _history_python() -> str:
    """MCP 서버를 실행할 Python — Windows 는 창 없는 pythonw 대신 python.exe (stdio 를 쓰므로 어느 쪽이든 동작)."""
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)


def _history_args(hist: dict) -> list[str]:
    args = [str(Path(__file__).resolve().with_name("council_history_mcp.py")), "--data", str(hist["data_dir"])]
    if hist.get("current"):
        args += ["--current", str(hist["current"])]
    if hist.get("project"):
        args += ["--project", str(hist["project"])]
    return args


def _history_mcp_config(hist: dict) -> Path:
    """Claude Code --mcp-config 파일 (대화마다 한 파일 — 동시에 여러 대화가 돌아도 섞이지 않게)."""
    cfg = {"mcpServers": {HISTORY_SERVER: {"type": "stdio", "command": _history_python(), "args": _history_args(hist)}}}
    path = chat_dir() / f"council_history_{hist.get('current') or 'all'}.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def _toml_str(value: str) -> str:
    # TOML 리터럴 문자열(작은따옴표): 역슬래시를 그대로 (Windows 경로). 작은따옴표가 들어 있으면 일반 문자열로
    return "'" + value + "'" if "'" not in value and "\n" not in value else json.dumps(value)


def _codex_history(args: list[str], hist: dict | None) -> list[str]:
    """Codex: -c 로 Council 대화 기록 MCP 서버를 이번 실행에만 붙인다 (config.toml 은 건드리지 않음).
    도구는 읽기 전용이라 승인 없이 실행 (default_tools_approval_mode)."""
    if not hist:
        return args
    i = args.index("exec") if "exec" in args else len(args)
    add = ["-c", f"mcp_servers.{HISTORY_SERVER}.command={_toml_str(_history_python())}",
           "-c", f"mcp_servers.{HISTORY_SERVER}.args=[{', '.join(_toml_str(a) for a in _history_args(hist))}]",
           "-c", f"mcp_servers.{HISTORY_SERVER}.default_tools_approval_mode='approve'",
           "-c", f"mcp_servers.{HISTORY_SERVER}.startup_timeout_sec=20"]
    return args[:i] + add + args[i:]


MCP_RULE = (
    "\n\n## Connected tools (MCP)\n"
    "You may use MCP tools connected to the user's account when they help answer the question. Some tools are "
    "pre-approved; if you call one that is not approved, it will be blocked and the user will be asked to approve it, "
    "so do not retry it — just explain what you wanted to look up and why. Never use tools to create, generate, "
    "modify, delete, send, publish, purchase or spend credits/money unless the user's newest message explicitly asks "
    "for that exact action. Say which tool results your answer relies on.\n"
)

# ---------- Codex 에 등록된 MCP 서버 목록 (GPT 실행 때 끄기 위해) ----------
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_codex_mcp_cache: list = [0.0, []]


_MCP_HEADER = re.compile(r"^\s*\[mcp_servers\.([A-Za-z0-9_-]+)\]\s*(#.*)?$")


def codex_mcp_servers(ttl: float = 300) -> list[str]:
    """~/.codex/config.toml 에 [mcp_servers.이름] 으로 직접 적힌 서버 이름.
    (`codex mcp list` 에는 설정 파일 밖에서 온 서버도 나오는데, 그런 서버에 -c 로 enabled=false 만 넣으면
     내용 없는 서버가 새로 생겨 Codex 가 "invalid transport" 오류로 시작하지 못한다 — V0.11.0 문제)"""
    import time as _time
    if _time.time() - _codex_mcp_cache[0] < ttl:
        return _codex_mcp_cache[1]
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    names: list[str] = []
    try:
        for line in (Path(home) / "config.toml").read_text(encoding="utf-8").splitlines():
            m = _MCP_HEADER.match(line)
            if m and m.group(1) not in names:
                names.append(m.group(1))
    except OSError:
        names = []
    _codex_mcp_cache[:] = [_time.time(), names]
    return names


CHAT_IMAGE_SYSTEM_PROMPT = (
    "You are a helpful, knowledgeable assistant in a chat app. The user attached images; open each listed "
    "image file with the Read tool and look at it before answering. Do not read any other files. "
    "Answer directly and conversationally."
)
_UNKNOWN_FLAG = ("unknown option", "unexpected argument", "unrecognized", "unknown argument", "invalid option")


def chat_dir() -> Path:
    """Chat 모드에서 CLI를 실행할 빈 폴더 (프로젝트 파일에 접근하지 않게)."""
    path = Path(tempfile.gettempdir()) / "ai-council-chat"
    path.mkdir(parents=True, exist_ok=True)
    return path


def check_workdir(workdir: str) -> Path:
    if not workdir or not workdir.strip():
        raise ValueError("Work 모드에서는 작업 폴더를 입력하세요.")
    path = Path(workdir.strip().strip('"')).expanduser()
    if not path.is_dir():
        raise ValueError(f"작업 폴더를 찾을 수 없습니다: {path}")
    return path.resolve()


MAX_EXTRA_DIRS = 10


def check_extra_dirs(value, workdir: Path | None) -> list[Path]:
    """Work 모드의 추가 폴더 (선택). 목록 또는 ';'·줄바꿈으로 구분한 문자열.
    작업 폴더 자신·그 안의 폴더·중복은 빼고, 없는 폴더는 오류. 기준(실행 위치·HANDOFF·저장점)은 작업 폴더 그대로."""
    if isinstance(value, str):
        raw = re.split(r"[;\r\n]+", value)
    elif isinstance(value, (list, tuple)):
        raw = [str(x) for x in value]
    else:
        raw = []
    items = [x.strip().strip('"').strip() for x in raw]
    items = [x for x in items if x]
    if len(items) > MAX_EXTRA_DIRS:
        raise ValueError(f"추가 폴더는 최대 {MAX_EXTRA_DIRS}개까지 지정할 수 있습니다.")
    out: list[Path] = []
    for item in items:
        path = Path(item).expanduser()
        if not path.is_dir():
            raise ValueError(f"추가 폴더를 찾을 수 없습니다: {path}")
        path = path.resolve()
        if workdir is not None and (path == workdir or workdir in path.parents):
            continue  # 작업 폴더 안이면 이미 접근 가능
        if path not in out:
            out.append(path)
    return out


def call_model(which: str, model: str, prompt: str, mode: str = "chat", workdir: Path | None = None,
               timeout: int = TIMEOUT_SECONDS, info: dict | None = None, cancel: CancelToken | None = None,
               images: list[str] | None = None, image_dir: Path | None = None, web: bool = False,
               mcp_allow: list[str] | None = None, cmd_allow: list[str] | None = None, codex_mcp: bool = False,
               resume: str | None = None, full_access: bool = False, mcp_ask: list[str] | None = None,
               settings_dir: Path | None = None, extra_dirs: list | None = None) -> str:
    """which: gpt | claude.  mode: chat(도구 없음, 빈 폴더) | work(작업 폴더 읽기 전용).
    images: 모델에 보여줄 이미지 파일 경로 (GPT: --image, Claude: 파일 읽기 도구).
    web: 웹 검색 허용 (GPT: codex --search, Claude: WebSearch·WebFetch 도구).
    CLI가 웹 검색 옵션을 모르면 웹 검색 없이 다시 시도하고 info["web_fallback"]=True 로 알린다.
    mcp_allow: None 이면 MCP 끔. 목록이면 Claude 의 MCP 를 켜고 그 도구들만 승인 없이 실행 허용
               (나머지 MCP 도구는 CLI 가 막고, 막힌 호출은 info["permission_denials"] 로 돌려준다).
    cmd_allow: Work 모드에서 묻지 않고 실행할 명령 접두어 (council_commands). 나머지 명령은 막히고 승인 요청.
    codex_mcp: GPT(Codex) 에 등록된 MCP 서버(블렌더 등)를 켠다. 끄면 이번 실행에서 모두 끈다.
    resume: Claude Work 모드에서 승인 후 이어서 실행할 세션 ID (--resume). info["claude_session"] 에 새 세션 ID.
    full_access: 전체 권한 모드 (사용자가 그 대화에서 켠 경우만). Claude 작업 실행(work)에만 --permission-mode bypassPermissions.
                 mcp_ask: 그때도 승인 카드로 묻게 할 MCP 도구(ask 규칙), settings_dir 에 설정 파일을 만들어 --settings 로 넘긴다.
    extra_dirs: Work 모드의 추가 폴더 (--add-dir). Claude 는 작업·읽기 단계 모두, Codex 는 쓰기 샌드박스(work)일 때만.
                Codex CLI 가 --add-dir 을 모르면 추가 폴더 없이 다시 시도하고 info["extra_dirs_dropped"]=True."""
    try:
        return _call_model_web(which, model, prompt, mode, workdir, timeout, info, cancel, images, image_dir, web,
                               mcp_allow, cmd_allow, codex_mcp, resume, full_access, mcp_ask, settings_dir, extra_dirs)
    except Cancelled:
        raise
    except CliFailure as exc:
        # 서버 혼잡: 파일을 고치지 않는 호출(대화·읽기 전용)만 잠시 뒤 한 번 다시 시도 (Work 모드는 중간까지 한 일을 반복할 수 있어 제외)
        if mode in WRITE_MODES or mode == "image" or not is_capacity_error(f"{exc.stderr}\n{exc.stdout}"):
            raise
        if info is not None:
            info["capacity_retry"] = True
        waited = 0.0
        while waited < CAPACITY_RETRY_DELAY:
            if cancel is not None and cancel.cancelled:
                raise Cancelled(which)
            time.sleep(0.5)
            waited += 0.5
        return _call_model_web(which, model, prompt, mode, workdir, timeout, info, cancel, images, image_dir, web,
                               mcp_allow, cmd_allow, codex_mcp, resume, full_access, mcp_ask, settings_dir, extra_dirs)


def _call_model_web(which, model, prompt, mode, workdir, timeout, info, cancel, images, image_dir, web,
                    mcp_allow, cmd_allow, codex_mcp, resume, full_access=False, mcp_ask=None, settings_dir=None,
                    extra_dirs=None) -> str:
    if web:
        try:
            return _call_model(which, model, prompt, mode, workdir, timeout, info, cancel, images, image_dir, True, mcp_allow,
                               cmd_allow, codex_mcp, resume, full_access, mcp_ask, settings_dir, extra_dirs)
        except Cancelled:
            raise
        except CliFailure as exc:
            if not any(k in f"{exc.stderr}\n{exc.stdout}".lower() for k in _UNKNOWN_FLAG):
                raise
            if info is not None:
                info["web_fallback"] = True
    return _call_model(which, model, prompt, mode, workdir, timeout, info, cancel, images, image_dir, False, mcp_allow,
                       cmd_allow, codex_mcp, resume, full_access, mcp_ask, settings_dir, extra_dirs)


def _call_model(which, model, prompt, mode, workdir, timeout, info, cancel, images, image_dir, web,
                mcp_allow=None, cmd_allow=None, codex_mcp=False, resume=None, full_access=False, mcp_ask=None,
                settings_dir=None, extra_dirs=None) -> str:
    from council_commands import rules as command_rules
    images = [str(p) for p in images or []]
    cwd = workdir if mode in FOLDER_MODES and workdir else chat_dir()
    extra_dirs = [str(d) for d in extra_dirs or []] if mode in FOLDER_MODES and mode != "image" and workdir else []
    hist = (info or {}).get("history_mcp")  # 🔎 Council 대화 기록 도구 (V0.31.1, 읽기 전용 MCP)
    if hist:
        prompt += HISTORY_RULE
    if which == "gpt":
        disabled = [] if codex_mcp else codex_mcp_servers()
        if codex_mcp:
            prompt += MCP_RULE
        name, base = "codex", codex_args(model, web, disabled, write=mode in WRITE_MODES or mode == "image")
        base = _codex_history(base, hist)
        extra: list[str] = []  # read-only 샌드박스는 기본 인수에 포함
        for path in images:  # 이미지는 재시도 때도 빠지지 않도록 기본 인수에 넣는다
            base += ["--image", path]
        if mode in WRITE_MODES:  # 추가 폴더도 쓰기 가능 (읽기 전용 샌드박스는 원래 어디든 읽을 수 있음)
            for d in extra_dirs:
                extra += ["--add-dir", d]
    else:
        disabled = []
        persist = mode in WRITE_MODES
        name, base = "claude", claude_args(model, persist=persist)
        if images:
            prompt += "\n\n## Image files to open with the Read tool (in this order)\n" + "\n".join(
                f"{i}. {p}" for i, p in enumerate(images, start=1))
        mcp = mcp_allow is not None
        if mcp:
            prompt += MCP_RULE
        builtin = ["Read", "Glob", "Grep"] if mode in FOLDER_MODES else (["Read"] if images else [])
        if mode in WRITE_MODES:
            # 파일 만들기·고치기 + 명령 실행. 명령은 허용 목록(접두어)만 바로 실행되고 나머지는 막혀 승인 요청으로 돌아온다
            builtin += ["Edit", "Write", "Bash"]
        if web:
            builtin += WEB_TOOLS.split(",")
        if mode not in FOLDER_MODES and images:
            cwd = image_dir or Path(images[0]).parent  # 이미지 폴더 안에서만 읽기 도구 사용
        if not builtin and not mcp and not hist:
            # 순수 대화: 도구·MCP 모두 없음
            extra = ["--disallowedTools", "*", "--strict-mcp-config", "--system-prompt", CHAT_SYSTEM_PROMPT]
        else:
            extra = ["--tools", ",".join(builtin)]  # 기본 도구는 읽기·웹 검색만 (빈 문자열이면 없음)
            if mode in FOLDER_MODES and image_dir:  # 첨부 이미지·풀린 ZIP 폴더 읽기
                extra += ["--add-dir", str(image_dir)]
            for d in extra_dirs:  # Work 모드의 추가 폴더 (작업 단계: 읽기·쓰기, 토론 계획·검토: 읽기)
                extra += ["--add-dir", d]
            approved = (WEB_TOOLS.split(",") if web else []) + [t for t in (mcp_allow or []) if t.startswith("mcp__")]
            if hist:  # Council 대화 기록 도구: 읽기 전용이라 묻지 않고 실행
                extra += ["--mcp-config", str(_history_mcp_config(hist))]
                approved.append("mcp__" + HISTORY_SERVER)
            if mode in WRITE_MODES:
                approved += command_rules(cmd_allow or [])
            if approved:
                extra += ["--allowedTools", ",".join(approved)]
            if mode in WRITE_MODES and full_access:
                # 전체 권한 모드 (사용자가 이 대화에서 확인 후 켬): 명령·파일·작업 폴더 밖 접근을 묻지 않고 실행.
                # MCP 는 '항상 허용'한 도구만 — 나머지는 ask 규칙(bypass 에서도 적용)으로 거절 → 승인 카드
                extra += ["--permission-mode", "bypassPermissions"]
                if mcp and mcp_ask:
                    extra += ["--settings", str(_full_access_settings(settings_dir or chat_dir(), mcp_ask))]
            elif mode in WRITE_MODES:
                extra += ["--permission-mode", "acceptEdits"]  # 작업 폴더 안 파일 편집만 자동 승인 (명령은 위 허용 목록만)
            if not mcp:  # 계정의 MCP 는 끔 (Council 대화 기록 도구만 --mcp-config 로 남음)
                extra += ["--strict-mcp-config"] + ([] if hist else ["--disallowedTools", "mcp__*"])
            if mode not in FOLDER_MODES:
                if images:
                    system = CHAT_IMAGE_SYSTEM_PROMPT + (" You may also search the web." if web else "")
                elif web:
                    system = CHAT_WEB_SYSTEM_PROMPT
                else:
                    system = CHAT_SYSTEM_PROMPT.replace("You have no tools and no file access in this mode.",
                                                        "You have no file access in this mode.")
                if mcp:
                    system += " You may use the MCP tools connected to the user's account, following the rules in the prompt."
                if hist:
                    system += " You can look up the user's other Council chats with the council tools when the question needs them."
                extra += ["--system-prompt", system]
    if name == "claude" and info is not None and info.get("on_progress") and extra[:2] != ["--disallowedTools", "*"] and (builtin or mcp):
        # (Council 기록 도구만 있는 대화는 스트리밍하지 않음 — 답변마다 '작업 기록'이 붙지 않게)
        # 도구를 쓰는 실행: 한 줄씩 받아 어떤 도구·명령을 쓰는지 바로 보여 준다
        base = claude_args(model, stream=True, persist=mode in WRITE_MODES)
        if info.get("inbox") is not None:  # ↪ 진행 중 끼어들기: 입력도 stream-json 으로 열어 둔다
            base = base + ["--input-format", "stream-json"]
        if mode in WRITE_MODES:
            # Work 모드: 허용 목록에 없는 명령·MCP 도구가 막히면 그 자리에서 멈춘다 (건너뛰고 다음 작업을 하지 않게)
            watch = PermissionWatch(info)
            info["_watch"] = watch
            info["on_line"] = lambda line, cb=info["on_progress"], w=watch: (w.feed(line), _claude_progress(line, cb))
        else:
            info["on_line"] = lambda line, cb=info["on_progress"]: _claude_progress(line, cb)
    if name == "claude" and resume and mode in WRITE_MODES:
        base = base + ["--resume", resume]  # 승인 후: 멈춘 세션에서 이어서 (읽은 파일·실행 결과를 다시 하지 않음)
    try:
        try:
            out = run_cli(name, base + extra, prompt, timeout, cwd, info, cancel)
        except Cancelled:
            raise
        except CliFailure as exc:
            if info is not None and info.get("permission_stop"):
                raise  # 승인 대기로 멈춘 것 → 다시 시도하지 않음
            blob = f"{exc.stderr}\n{exc.stdout}"
            if name == "codex" and (disabled or hist) and ("config.toml" in blob or "configuration field" in blob):
                # MCP 끄기·Council 기록 도구 설정이 이 Codex 와 맞지 않으면, 그 설정 없이 한 번 더 시도
                base = codex_args(model, web, write=mode in WRITE_MODES or mode == "image") + [x for path in images for x in ("--image", path)]
                if info is not None:
                    info["codex_mcp_not_disabled"] = bool(disabled)
                    info["history_dropped"] = bool(hist)
                out = run_cli(name, base + extra, prompt, timeout, cwd, info, cancel)
            elif extra and any(k in blob.lower() for k in _UNKNOWN_FLAG):
                # 설치된 CLI 버전이 옵션을 모르면 기본 인수로 한 번만 다시 시도
                if name == "codex" and "--add-dir" in extra and info is not None:
                    info["extra_dirs_dropped"] = True  # 오래된 Codex: 추가 폴더 없이 작업 폴더만
                out = run_cli(name, base, prompt, timeout, cwd, info, cancel)
            else:
                raise
    except CliFailure as exc:
        if name == "claude" and info is not None and info.get("permission_stop"):
            return info["permission_stop"].paused_text()  # 승인이 필요해 Council 이 멈춘 경우: 오류가 아님
        watch = (info or {}).get("_watch")
        if name == "claude" and info is not None and info.get("timed_out") and watch is not None and watch.session:
            # 시간 제한: 지금까지 한 작업(세션)을 버리지 않고 '이어서 진행' 할 수 있게 멈춤으로 처리
            text = watch.paused_text()
            info["paused"] = "timeout"
            return text
        if name == "claude" and not isinstance(exc, Cancelled) and _claude_json(exc.stdout) is None and '"type"' in (exc.stdout or ""):
            exc.stdout = _stream_texts(exc.stdout) or "(Claude 진행 기록만 있고 답변 본문은 없습니다)"  # 원본 JSON 대신 Claude 가 쓴 설명만
        if name == "claude" and not isinstance(exc, Cancelled):
            parsed = _claude_json(exc.stdout)
            if parsed:  # JSON 오류 응답이면 사람이 읽을 본문만 남긴다
                exc.stdout = str(parsed.get("result") or exc.stdout)
        raise
    if name == "claude":
        return _claude_result(out, info)
    return out


def _claude_json(text: str) -> dict | None:
    text = (text or "").strip()
    if not text.startswith("{"):
        return None
    if "\n" in text:  # stream-json: 마지막 result 줄
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and '"type"' in line:
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("type") == "result":
                    return data if "result" in data else None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) and "result" in data else None


def _tool_summary(name: str, data: dict) -> str:
    """도구 호출 한 건을 한 줄로: 'Bash: npm install' · 'Blender · execute_blender_code' · 'Write: app.py'"""
    data = data if isinstance(data, dict) else {}
    if name.startswith("mcp__"):
        _, _, rest = name.partition("__")
        server, _, tool = rest.partition("__")
        detail = data.get("code") or data.get("query") or data.get("prompt") or ""
        first = str(detail).strip().splitlines()[0][:120] if str(detail).strip() else ""
        return f"🔌 {server.replace('claude_ai_', '')} · {tool or rest}" + (f" — {first}" if first else "")
    if name == "Bash":
        return f"$ {str(data.get('command', ''))[:160]}"
    for key in ("file_path", "path", "pattern", "url", "query"):
        if data.get(key):
            return f"{name}: {str(data[key])[:160]}"
    return name


# Claude Code 가 막힌 도구에 돌려주는 문구 (셸의 일반 "Permission denied" 와는 구분: 반드시 'to use' 등이 함께 있음)
def _full_access_settings(folder: Path, ask: list[str]) -> Path:
    """전체 권한 모드에서 MCP 승인을 유지하기 위한 설정 파일 (ask 규칙). 실행마다 같은 내용이면 그대로 둔다."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "full_access_settings.json"
    data = json.dumps({"permissions": {"ask": sorted(set(ask))}}, ensure_ascii=False, indent=2)
    try:
        if path.read_text(encoding="utf-8") == data:
            return path
    except OSError:
        pass
    path.write_text(data, encoding="utf-8")
    return path


def _stream_texts(stdout: str, keep: int = 3) -> str:
    """stream-json 출력에서 Claude 가 쓴 설명 글만 꺼낸다 (오류 화면에 원본 JSON 을 보이지 않게)."""
    texts = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("type") == "assistant":
            for b in (msg.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip():
                    texts.append(str(b["text"]).strip())
    return "\n\n".join(texts[-keep:])[:3000]


_PERMISSION_TEXT = re.compile(r"requested permissions? to use|haven'?t granted it yet|requires? (your |manual )?approval|"
                              r"permission to use \S+ (has been|was) denied", re.IGNORECASE)
_SHELL_DENIED = re.compile(r":\s*permission denied|eacces|operation not permitted", re.IGNORECASE)


def _is_permission_block(text: str) -> bool:
    """Claude Code 가 승인 없이 막은 도구 결과인가. 셸의 파일 권한 오류("…: Permission denied")와는 구분한다."""
    if _PERMISSION_TEXT.search(text):
        return True
    low = text.lower()
    if _SHELL_DENIED.search(text):
        return False
    return ("permission" in low or "approv" in low or "not allowed" in low) and len(text) < 600


PAUSE_DELAY = 0.5  # 거절 결과를 받은 뒤 세션 기록이 저장될 시간을 조금 두고 멈춘다


class PermissionWatch:
    """stream-json 을 보며, 허용되지 않은 Bash 명령·MCP 도구가 막히는 순간 Claude 를 멈춘다.
    Claude Code 는 막힌 도구가 있어도 계속 진행하기 때문에, 그대로 두면 막힌 단계를 건너뛰고 다음 작업을 하다가
    승인 후 다시 돌아가야 한다 (토큰·시간 낭비, 순서가 꼬일 위험). 멈춘 세션은 승인 후 --resume 으로 그 자리에서 이어 간다."""

    def __init__(self, info: dict):
        self.info = info
        self.uses: dict[str, tuple[str, dict]] = {}
        self.denials: list[dict] = []
        self.texts: list[str] = []
        self.session = ""
        self._timer: threading.Timer | None = None

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("session_id") and not self.session:
            self.session = str(msg["session_id"])
        content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if msg.get("type") == "assistant" and block.get("type") == "tool_use":
                self.uses[str(block.get("id", ""))] = (str(block.get("name", "")), block.get("input") or {})
            elif msg.get("type") == "assistant" and block.get("type") == "text" and str(block.get("text", "")).strip():
                self.texts.append(str(block["text"]).strip())
            elif msg.get("type") == "user" and block.get("type") == "tool_result" and block.get("is_error"):
                body = block.get("content")
                text = body if isinstance(body, str) else " ".join(
                    str(b.get("text", "")) for b in body or [] if isinstance(b, dict))
                tool, data = self.uses.get(str(block.get("tool_use_id", "")), ("", {}))
                if _is_permission_block(text or "") and (tool == "Bash" or tool.startswith("mcp__")):
                    self.denials.append({"tool": tool, "input": data if isinstance(data, dict) else {},
                                         "reason": " ".join(str(text).split())[:400]})  # Claude Code 가 막은 이유 (화면 표시용)
                    self._stop()

    def _stop(self) -> None:
        if self.info.get("permission_stop") is not None:
            return
        self.info["permission_stop"] = self
        process = self.info.get("_process")
        if process is not None:
            self._timer = threading.Timer(PAUSE_DELAY, _kill_tree, args=(process,))
            self._timer.daemon = True
            self._timer.start()

    def paused_text(self) -> str:
        """멈춘 뒤 화면에 남길 답변: Claude 가 그때까지 쓴 설명 (없으면 빈 칸 — 화면이 '승인 대기' 표시)."""
        self.info["permission_denials"] = self.denials
        self.info["paused"] = True
        if self.session:
            self.info["claude_session"] = self.session
        return "\n\n".join(self.texts[-3:])[:4000] or "…"


REPORT_MARK = "📍"  # 작업 중 중간 보고 글의 시작 표시 (ai_council_web.PROGRESS_NOTE 와 같게)


def _claude_progress(line: str, callback) -> None:
    """stream-json 한 줄 → 진행 상황 콜백 (도구 호출, 짧은 설명 글)."""
    line = line.strip()
    if not line.startswith("{"):
        return
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(msg, dict):
        return
    if msg.get("type") == "system" and msg.get("subtype") == "init":
        servers = [s.get("name", "") + ("" if s.get("status") in (None, "connected") else f"({s.get('status')})")
                   for s in msg.get("mcp_servers") or [] if isinstance(s, dict)]
        callback({"kind": "init", "text": "MCP: " + (", ".join(servers) if servers else "-")})
        return
    if msg.get("type") == "user":  # 도구 실행 오류·거절은 작업 기록에 짧게 남긴다 (원인 확인용)
        for block in (msg.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                body = block.get("content")
                text = body if isinstance(body, str) else " ".join(str(b.get("text", "")) for b in body or [] if isinstance(b, dict))
                text = " ".join(str(text).split())
                callback({"kind": "error", "text": "⚠ " + (text[:200] + ("…" if len(text) > 200 else ""))})
        return
    if msg.get("type") != "assistant":
        return
    for block in (msg.get("message") or {}).get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            callback({"kind": "tool", "text": _tool_summary(str(block.get("name", "")), block.get("input") or {})})
        elif block.get("type") == "text" and str(block.get("text", "")).strip():
            text = " ".join(str(block["text"]).split())
            if text.startswith(REPORT_MARK):  # 📍 중간 보고: 화면 위쪽에 고정 표시 (조금 더 길게)
                callback({"kind": "report", "text": text[:500] + ("…" if len(text) > 500 else "")})
            else:
                callback({"kind": "text", "text": text[:200] + ("…" if len(text) > 200 else "")})


def _claude_result(stdout: str, info: dict | None) -> str:
    """claude --output-format json 출력에서 답변과 실제 모델을 꺼낸다. JSON 이 아니면 그대로 (구버전 호환)."""
    data = _claude_json(stdout)
    if data is None:
        return stdout
    text = str(data.get("result") or "").strip()
    if data.get("is_error"):
        raise CliFailure("claude", "Claude가 오류를 반환했습니다.", text, "")
    if not text:
        raise CliFailure("claude", "CLI가 빈 응답을 반환했습니다.", stdout, "")
    denials = data.get("permission_denials") or []
    if info is not None and isinstance(denials, list):
        info["permission_denials"] = [
            {"tool": str(d.get("tool_name", "")), "input": d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}}
            for d in denials if isinstance(d, dict)
            and (str(d.get("tool_name", "")).startswith("mcp__") or d.get("tool_name") == "Bash")]
    if info is not None and data.get("session_id"):
        info["claude_session"] = str(data["session_id"])
    if info is not None:
        info["tokens"] = claude_tokens(data)
    usage = data.get("modelUsage") or {}
    if isinstance(usage, dict) and usage and info is not None:
        def score(item):
            name, u = item
            out = (u or {}).get("outputTokens", 0) if isinstance(u, dict) else 0
            return ("haiku" not in name.lower(), out)  # 보조로 쓰인 작은 모델보다 본 답변 모델 우선
        info["claude_model"] = max(usage.items(), key=score)[0]
    return text


# ---------- 토큰 사용량 ----------
def _int(v) -> int:
    try:
        return max(int(v or 0), 0)
    except (TypeError, ValueError):
        return 0


def claude_tokens(data: dict) -> dict:
    """claude JSON 결과의 usage → {input, cache_read, cache_write, output, total}. 없으면 {}.
    cache_read: 이전 호출과 앞부분이 같아 캐시에서 읽은 입력 (일반 입력보다 훨씬 싸게 계산됨)."""
    u = data.get("usage") if isinstance(data.get("usage"), dict) else None
    if u is None:  # 옛 형식: 모델별 modelUsage 합계
        mu = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
        if not mu:
            return {}
        u = {"input_tokens": sum(_int((v or {}).get("inputTokens")) for v in mu.values() if isinstance(v, dict)),
             "cache_read_input_tokens": sum(_int((v or {}).get("cacheReadInputTokens")) for v in mu.values() if isinstance(v, dict)),
             "cache_creation_input_tokens": sum(_int((v or {}).get("cacheCreationInputTokens")) for v in mu.values() if isinstance(v, dict)),
             "output_tokens": sum(_int((v or {}).get("outputTokens")) for v in mu.values() if isinstance(v, dict))}
    t = {"input": _int(u.get("input_tokens")), "cache_read": _int(u.get("cache_read_input_tokens")),
         "cache_write": _int(u.get("cache_creation_input_tokens")), "output": _int(u.get("output_tokens"))}
    t["total"] = sum(t.values())
    return t if t["total"] else {}


_CODEX_TOKENS = re.compile(r"tokens used[\s:]*([\d][\d,]*)", re.IGNORECASE)


def token_usage(which: str, info: dict | None) -> dict:
    """이번 호출의 토큰 사용량. Claude: JSON usage, Codex: 끝에 찍는 'tokens used N'. 모르면 {}."""
    if not info:
        return {}
    if which == "claude":
        return dict(info.get("tokens") or {})
    hits = _CODEX_TOKENS.findall(info.get("stderr", "") or "")
    if not hits:
        return {}
    total = _int(hits[-1].replace(",", ""))
    return {"total": total} if total else {}


# ---------- 실제 사용 모델 확인 ----------
def codex_default_model() -> str:
    """Codex 기본 모델 (~/.codex/config.toml 의 최상위 model 값). 없으면 빈 문자열."""
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    path = Path(home) / "config.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):  # 최상위 키만
            break
        m = re.match(r'model\s*=\s*["\']([^"\']+)["\']', stripped)
        if m:
            return m.group(1)
    return ""


def actual_model(which: str, info: dict | None) -> str:
    """CLI 로그에서 실제 사용된 모델명 추출 (Codex는 stderr 머리말에 'model: ...'을 찍음)."""
    if not info:
        return ""
    if which == "claude":
        return str(info.get("claude_model") or "")
    m = re.search(r"^model:\s*(\S+)", info.get("stderr", ""), re.MULTILINE)
    return m.group(1) if m else ""


def claude_default_model() -> str:
    """Claude Code 기본 모델 설정 (~/.claude/settings.json 의 model, 또는 ANTHROPIC_MODEL). 없으면 빈 문자열."""
    if os.environ.get("ANTHROPIC_MODEL"):
        return os.environ["ANTHROPIC_MODEL"]
    home = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    try:
        data = json.loads((Path(home) / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("model") or "") if isinstance(data, dict) else ""
