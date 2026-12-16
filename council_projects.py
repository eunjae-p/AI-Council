"""📁 프로젝트와 🔗 다른 대화 참고 (V0.31.0) — Claude·GPT 앱처럼 대화끼리 서로의 맥락을 알게 한다.

- 프로젝트 (`data/projects.json`): 대화 묶음. 이름 · 지침(모든 대화에 적용) · 공유 메모. 대화 메타의 `project` 에 id.
- 대화 상태 카드: 대화마다 최근 질문 3개 · 마지막 답변·결론 · 작업 폴더를 메타에 쌓아 둔다
  (council_store.append_message 가 갱신, 모델 호출 없음). 질문마다 "다른 대화 현황" 으로 짧게 넣는다.
  - 프로젝트 안 대화 → 같은 프로젝트 대화만 (자세히), 프로젝트 밖 대화 → 최근 대화 몇 개 (짧게).
- 다른 대화 언급: 질문에 다른 대화 제목이 나오면 그 대화의 요약·최근 메시지를 붙이고,
  "다른 대화·지난 대화" 같은 말이 있으면 기록을 검색해 관련 부분을 붙인다.
- 대화별로 끌 수 있다 (메타 `cross_ref` = False). 프로젝트 지침은 꺼도 적용.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

NAME_MAX = 60
TEXT_MAX = 20_000          # 지침·공유 메모 최대 길이
LIST_BUDGET_PROJECT = 9_000
LIST_BUDGET_GLOBAL = 3_500
GLOBAL_COUNT = 8           # 프로젝트 밖 대화에 보여 줄 최근 대화 수
PROJECT_COUNT = 25
MENTION_BUDGET = 7_000     # 이름이 나온 대화에서 가져올 분량
SEARCH_BUDGET = 3_500
GENERIC_REF = re.compile(r"다른\s*대화|지난\s*대화|이전\s*대화|예전\s*대화|다른\s*채팅|다른\s*창|other (chat|conversation)|previous (chat|conversation)", re.I)
_lock = threading.Lock()


class Projects:
    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / "projects.json"

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [p for p in data.get("projects", []) if isinstance(p, dict) and p.get("id")]
        except (OSError, ValueError, AttributeError):
            return []

    def _save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"projects": items}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def list(self) -> list[dict]:
        # ↕ 끌어서 정한 순서가 먼저, 나머지는 이름 순
        return sorted(self._load(), key=lambda p: (p.get("order") is None, p.get("order") or 0, str(p.get("name", "")).casefold()))

    def reorder(self, ids: list[str]) -> None:
        with _lock:
            items = self._load()
            pos = {pid: i for i, pid in enumerate(ids)}
            for p in items:
                if p["id"] in pos:
                    p["order"] = pos[p["id"]]
            self._save(items)

    def get(self, project_id: str | None) -> dict | None:
        if not project_id:
            return None
        return next((p for p in self._load() if p["id"] == project_id), None)

    @staticmethod
    def _name(name: object) -> str:
        name = re.sub(r"\s+", " ", str(name or "")).strip()[:NAME_MAX]
        if not name:
            raise ValueError("프로젝트 이름을 입력하세요.")
        return name

    def create(self, name: object) -> dict:
        with _lock:
            items = self._load()
            p = {"id": uuid.uuid4().hex[:12], "name": self._name(name), "instructions": "", "notes": "", "created_at": time.time()}
            items.append(p)
            self._save(items)
            return p

    def update(self, project_id: str, **changes: object) -> dict:
        with _lock:
            items = self._load()
            p = next((x for x in items if x["id"] == project_id), None)
            if not p:
                raise ValueError("프로젝트를 찾을 수 없습니다.")
            if "name" in changes:
                p["name"] = self._name(changes["name"])
            for k in ("instructions", "notes"):
                if k in changes and changes[k] is not None:
                    p[k] = str(changes[k])[:TEXT_MAX]
            p["updated_at"] = time.time()
            self._save(items)
            return p

    def delete(self, project_id: str) -> None:
        with _lock:
            items = [x for x in self._load() if x["id"] != project_id]
            self._save(items)


# ---------- 대화 상태 카드 ----------
def _clip(text: object, n: int) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def note_message(meta: dict, item: dict) -> None:
    """메시지가 추가될 때 대화 상태 카드 정보를 메타에 쌓는다 (council_store.append_message 에서 호출)."""
    role, model = item.get("role"), item.get("model")
    if role == "user":
        meta["recent_q"] = (list(meta.get("recent_q") or []) + [_clip(item.get("content"), 160)])[-3:]
        if item.get("workdir"):
            meta["last_workdir"] = str(item["workdir"])
        if item.get("mode"):
            meta["last_mode"] = str(item["mode"])
    elif role == "assistant" and model not in ("", None):
        card = item.get("card") if isinstance(item.get("card"), dict) else None
        text = card.get("conclusion") if card and card.get("conclusion") else item.get("content")
        text = re.sub(r"^#+\s*", "", str(text or "").replace("<<<FINAL>>>", ""), flags=re.M)
        if text.strip():
            meta["last_answer"] = _clip(text, 300)
            meta["last_answer_by"] = str(model)


def backfill(store, conversation_id: str, meta: dict) -> dict:
    """예전 대화(상태 카드 정보가 없는 대화)는 원문에서 한 번 계산해 메타에 저장."""
    if "recent_q" in meta:
        return meta
    tmp: dict = {}
    for item in store.visible_messages(conversation_id)[-60:]:
        note_message(tmp, item)
    tmp.setdefault("recent_q", [])
    try:
        return store.update_meta(conversation_id, **tmp)
    except ValueError:
        return {**meta, **tmp}


def _when(ts: object) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "-"


def brief(meta: dict, detail: bool = True) -> str:
    head = f"- \"{meta.get('title') or '새 대화'}\" ({_when(meta.get('updated_at'))}, {meta.get('message_count', 0)} messages"
    if meta.get("last_mode") == "work" and meta.get("last_workdir"):
        head += f", Work in {meta['last_workdir']}"
    head += ")"
    lines = [head]
    qs = meta.get("recent_q") or []
    if qs:
        lines.append("  recent asks: " + " / ".join(qs[-(3 if detail else 1):]))
    if meta.get("last_answer"):
        lines.append(f"  latest answer ({meta.get('last_answer_by', '')}): " + _clip(meta["last_answer"], 300 if detail else 140))
    return "\n".join(lines)


# ---------- 프롬프트에 넣을 "다른 대화" 부분 ----------
def _active_metas(store) -> list[dict]:
    out = []
    for m in store.list("all"):
        if m.get("archived"):
            continue
        out.append(m)
    return out


def _full_meta(store, cid: str) -> dict:
    return backfill(store, cid, store.get_meta(cid))


def _mentioned(question: str, metas: list[dict], current: str) -> list[dict]:
    q = question.casefold()
    hits = []
    for m in metas:
        title = str(m.get("title") or "").strip()
        if m["id"] == current or len(title) < 3 or title in ("새 대화",):
            continue
        core = title.rstrip("…").strip()
        if len(core) >= 3 and core.casefold() in q:
            hits.append(m)
    return sorted(hits, key=lambda m: -len(str(m.get("title"))))[:2]


def _excerpt(store, cid: str, budget: int) -> str:
    meta = store.get_meta(cid)
    parts = []
    if meta.get("summary"):
        parts.append("Summary: " + _clip(meta["summary"], budget // 3))
    tail = []
    used = sum(len(p) for p in parts)
    for item in reversed(store.visible_messages(cid)):
        if item.get("role") not in ("user", "assistant"):
            continue
        who = "user" if item["role"] == "user" else str(item.get("model") or "assistant")
        line = f"[{who}] {_clip(item.get('content'), 700)}"
        if used + len(line) > budget:
            break
        tail.append(line)
        used += len(line)
    return "\n".join(parts + list(reversed(tail)))


def _keywords(question: str) -> list[str]:
    words = re.findall(r"[0-9A-Za-z가-힣_.\-]{3,}", GENERIC_REF.sub(" ", question))
    stop = {"대화에서", "대화", "채팅", "했던", "그거", "이거", "저거", "알려줘", "해줘", "뭐였지", "어떻게", "있잖아"}
    seen, out = set(), []
    for w in sorted(words, key=len, reverse=True):
        if w in stop or w.casefold() in seen:
            continue
        seen.add(w.casefold())
        out.append(w)
    return out[:4]


def cross_context(store, projects: Projects, conversation_id: str, question: str) -> str:
    """질문 프롬프트에 붙일 프로젝트 지침·공유 메모 + 다른 대화 현황 + 언급된 대화 발췌. 없으면 ''."""
    meta = store.get_meta(conversation_id)
    proj = projects.get(meta.get("project"))
    out: list[str] = []
    if proj:
        out.append(f"## Project: {proj['name']}\nThis chat belongs to the user's project \"{proj['name']}\" in Council.")
        if proj.get("instructions", "").strip():
            out.append("### Project instructions (follow them in every chat of this project)\n" + proj["instructions"].strip())
        if proj.get("notes", "").strip():
            out.append("### Shared project notes\n" + proj["notes"].strip())
    if meta.get("cross_ref") is False:
        return "\n\n".join(out)
    metas = [m for m in _active_metas(store) if m["id"] != conversation_id]
    if proj:
        pool = [m for m in metas if m.get("project") == proj["id"]][:PROJECT_COUNT]
        budget, detail = LIST_BUDGET_PROJECT, True
        title = f"## Other chats in this project ({len(pool)})"
    else:
        pool = metas[:GLOBAL_COUNT]
        budget, detail = LIST_BUDGET_GLOBAL, False
        title = "## The user's other recent chats in Council"
    lines, used = [], 0
    for m in pool:
        b = brief(_full_meta(store, m["id"]), detail)
        if used + len(b) > budget:
            break
        lines.append(b)
        used += len(b)
    if lines:
        out.append(title + "\n(Background only: what the user is doing in other chats. Use it when relevant — e.g. the user "
                   "refers to other work — and otherwise ignore it. It may be outdated; do not mention this list unless useful.)\n"
                   + "\n".join(lines))
    named = _mentioned(question, metas, conversation_id)
    for m in named:
        ex = _excerpt(store, m["id"], MENTION_BUDGET // max(1, len(named)))
        if ex:
            out.append(f"## Excerpt from the chat \"{m['title']}\" (the user referred to it)\n{ex}")
    if not named and GENERIC_REF.search(question):
        hits, used = [], 0
        for kw in _keywords(question):
            for r in store.search(kw, limit=12, include_archived=False):
                if r["conversation_id"] == conversation_id or r.get("kind") != "message":
                    continue
                line = f"- \"{r['title']}\" [{r['speaker']}] {r['snippet']}"
                if line in hits or used + len(line) > SEARCH_BUDGET:
                    continue
                hits.append(line)
                used += len(line)
        if hits:
            out.append("## Search results from the user's other chats (matched words from the question)\n" + "\n".join(hits))
    return "\n\n".join(out)
