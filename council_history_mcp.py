"""🔎 Council 대화 기록 MCP 서버 (V0.31.1) — 모델이 필요할 때 다른 대화를 스스로 찾아 읽는 도구.

Claude Code(--mcp-config)·Codex(-c mcp_servers.council.*)가 이 파일을 stdio MCP 서버로 실행한다.
Python 표준 라이브러리만 쓰며, 대화 기록은 **읽기만** 한다 (메타 파일도 쓰지 않음).

도구
- list_projects                       : 프로젝트 목록과 대화 수
- list_chats(project, limit)          : 대화 목록 + 상태 카드 (최근 질문·마지막 결론·작업 폴더)
- search_chats(query, project, limit) : 모든 대화 원문에서 단어 검색 → 대화·메시지 위치·앞뒤 글
- read_chat(chat_id, around, max_chars): 대화 읽기 (around = 메시지 번호 주변, 없으면 최근부터)

실행: python council_history_mcp.py --data <data 폴더> [--current <대화 ID>] [--project <프로젝트 ID>]
Claude 데스크톱 앱(claude_desktop_config.json)에도 같은 명령으로 연결할 수 있다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import council_projects as cp  # noqa: E402
from council_store import ConversationStore  # noqa: E402

SERVER_NAME = "council"
PROTOCOL = "2025-06-18"
TOOLS = [
    {"name": "list_projects", "description": "List the user's Council projects (folders of related chats) with how many chats each has.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_chats",
     "description": "List the user's Council chats, newest first, with a status card each (recent asks, latest answer or conclusion, working folder). "
                    "Filter by project name or id. Use this to see what the user is doing in other chats.",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Project name or id. Empty = all chats. 'none' = chats without a project."},
         "limit": {"type": "integer", "description": "Max chats (default 30, max 100)."}}}},
    {"name": "search_chats",
     "description": "Search the full text of the user's Council chats (all past messages of GPT, Claude and the user). Returns chat id, title, "
                    "message number and a snippet. Use short distinctive words; try a few variants if nothing is found.",
     "inputSchema": {"type": "object", "required": ["query"], "properties": {
         "query": {"type": "string", "description": "Word or phrase to find (case-insensitive substring)."},
         "project": {"type": "string", "description": "Optional project name or id to limit the search."},
         "limit": {"type": "integer", "description": "Max results (default 20, max 60)."}}}},
    {"name": "read_chat",
     "description": "Read messages of one Council chat by id (from list_chats or search_chats). Without 'around' it returns the latest messages; "
                    "with 'around' it returns the messages near that message number.",
     "inputSchema": {"type": "object", "required": ["chat_id"], "properties": {
         "chat_id": {"type": "string"},
         "around": {"type": "integer", "description": "Message number to center on (from search_chats)."},
         "max_chars": {"type": "integer", "description": "Max characters to return (default 12000, max 40000)."}}}},
]


class History:
    def __init__(self, data_dir: Path, current: str = "", project: str = "") -> None:
        self.store = ConversationStore(Path(data_dir))
        self.store._write_meta = lambda *a, **k: None  # 읽기 전용: 메타 파일을 고치지 않음
        self.projects = cp.Projects(Path(data_dir))
        self.current, self.project = current, project

    # 프로젝트 이름·id → id ('' 전체, '__none__' 프로젝트 없음)
    def _pid(self, project: str) -> str:
        project = str(project or "").strip()
        if not project:
            return ""
        if project.casefold() in ("none", "no project", "프로젝트 없음"):
            return "__none__"
        for p in self.projects.list():
            if project in (p["id"], p["name"]) or project.casefold() == p["name"].casefold():
                return p["id"]
        raise ValueError(f"No project named {project!r}. Use list_projects.")

    def _pname(self, pid: str | None) -> str:
        p = self.projects.get(pid) if pid else None
        return p["name"] if p else ""

    def _metas(self, pid: str = "", archived: bool = False) -> list[dict]:
        out = []
        for m in self.store.list("all"):
            if m.get("archived") and not archived:
                continue
            if pid == "__none__" and m.get("project"):
                continue
            if pid and pid != "__none__" and m.get("project") != pid:
                continue
            out.append(m)
        return out

    def list_projects(self, _args: dict) -> str:
        metas = self._metas()
        rows = [f"- {p['name']} (id {p['id']}): {sum(1 for m in metas if m.get('project') == p['id'])} chats"
                + (f" — instructions: {cp._clip(p.get('instructions'), 160)}" if p.get("instructions") else "")
                for p in self.projects.list()]
        rows.append(f"- (no project): {sum(1 for m in metas if not m.get('project'))} chats")
        here = self._pname(self.project)
        return ("Current chat's project: " + (here or "none") + "\n" if self.current else "") + "\n".join(rows)

    def list_chats(self, args: dict) -> str:
        pid = self._pid(args.get("project", ""))
        limit = max(1, min(int(args.get("limit") or 30), 100))
        lines = []
        for m in self._metas(pid)[:limit]:
            full = self.store.get_meta(m["id"])
            if "recent_q" not in full:
                tmp: dict = {}
                for item in self.store.visible_messages(m["id"])[-60:]:
                    cp.note_message(tmp, item)
                full = {**full, **tmp}
            tag = " (this chat)" if m["id"] == self.current else ""
            proj = self._pname(m.get("project"))
            lines.append(f"[{m['id']}]{tag}" + (f" project: {proj}" if proj else "") + "\n" + cp.brief(full))
        return "\n".join(lines) or "No chats."

    def search_chats(self, args: dict) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        pid = self._pid(args.get("project", ""))
        limit = max(1, min(int(args.get("limit") or 20), 60))
        allowed = {m["id"] for m in self._metas(pid, archived=True)} if pid else None
        rows = []
        for r in self.store.search(query, limit=200):
            if allowed is not None and r["conversation_id"] not in allowed:
                continue
            tag = " (this chat)" if r["conversation_id"] == self.current else ""
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["time"])) if r.get("time") else "-"
            where = f"message #{r['message_index']}" if r.get("message_index") is not None else "title"
            rows.append(f"- [{r['conversation_id']}]{tag} \"{r['title']}\" {where} · {r.get('speaker', '')} · {when}\n  {r['snippet']}")
            if len(rows) >= limit:
                break
        return "\n".join(rows) or f"No matches for {query!r}. Try other words."

    def read_chat(self, args: dict) -> str:
        cid = self.store.check_id(str(args.get("chat_id") or "").strip())
        if not self.store.exists(cid):
            raise ValueError("Chat not found (it may be in the trash).")
        meta = self.store.get_meta(cid)
        items = self.store.visible_messages(cid)
        budget = max(1000, min(int(args.get("max_chars") or 12000), 40000))
        around = args.get("around")
        head = [f"Chat \"{meta.get('title')}\" [{cid}]" + (" (this chat)" if cid == self.current else "")
                + (f" · project: {self._pname(meta.get('project'))}" if meta.get("project") else "")
                + f" · {len(items)} messages"]
        if meta.get("summary") and around is None:
            head.append("Long-term summary of older messages:\n" + cp._clip(meta["summary"], budget // 4))

        def fmt(i: int, it: dict) -> str:
            who = "user" if it.get("role") == "user" else str(it.get("model") or it.get("role"))
            when = time.strftime("%m-%d %H:%M", time.localtime(it["time"])) if isinstance(it.get("time"), (int, float)) else ""
            text = str(it.get("content") or "")
            text = text if len(text) <= 2500 else text[:2500] + f"… (+{len(text) - 2500} chars)"
            return f"#{i} [{who} {when}] {text}"

        used = sum(len(h) for h in head)
        if around is not None:
            c = max(0, min(int(around), len(items) - 1))
            order = sorted(range(len(items)), key=lambda i: (abs(i - c), i))
        else:
            order = list(range(len(items) - 1, -1, -1))
        picked = []
        for i in order:
            if items[i].get("role") == "error":
                continue
            line = fmt(i, items[i])
            if used + len(line) > budget:
                break
            picked.append(i)
            used += len(line)
        body = [fmt(i, items[i]) for i in sorted(picked)]
        if picked and min(picked) > 0:
            body.insert(0, f"(… {min(picked)} earlier messages not shown — use around=<number> to read them)")
        return "\n\n".join(head + body)


def serve(history: History, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout

    def send(obj: dict) -> None:
        stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        stdout.flush()

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if mid is None:  # 알림 (notifications/initialized 등)
            continue
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                      "serverInfo": {"name": SERVER_NAME, "version": "1"},
                      "instructions": "Read-only access to the user's AI Council chat history (other chats, projects)."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            fn = getattr(history, name, None) if name in {t["name"] for t in TOOLS} else None
            if not fn:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool {name}"}})
                continue
            try:
                result = {"content": [{"type": "text", "text": fn(args)}], "isError": False}
            except Exception as exc:  # 도구 오류는 모델에게 글로 알려 준다
                result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
            continue
        send({"jsonrpc": "2.0", "id": mid, "result": result})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--current", default="")
    ap.add_argument("--project", default="")
    a = ap.parse_args()
    for s in (sys.stdin, sys.stdout):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    serve(History(Path(a.data), a.current, a.project))


if __name__ == "__main__":
    main()
