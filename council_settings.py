"""⚙ 환경설정 (이 PC 에만 저장: data/settings.json, Git 제외).

- image_dir: 🎨 대화 중 이미지 저장 폴더. 비우면 기본값 = Council 폴더의 image (예: D:\\AI-Council\\image)
- window_mode: 🖥 Council 을 열 때 app(앱 창, 기본) | browser(브라우저 탭)
- features: 기본 기능 켬/끔 (GPT·Claude 앱처럼 기본은 모두 켬) — image(🎨 대화 중 이미지), web(🌐 웹 검색),
  mcp_claude(🔌 Claude MCP), mcp_gpt(🔌 GPT MCP). 입력창 위 버튼 대신 ⚙ 환경설정에서 바꾼다.
"""
from __future__ import annotations

import json
import re
import os
import sys
import threading
from pathlib import Path

from council_core import ROOT

_lock = threading.Lock()


def default_image_dir() -> Path:
    return Path(os.environ.get("AI_COUNCIL_IMAGE_DIR") or (ROOT / "image"))


class Settings:
    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / "settings.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def image_dir(self) -> Path:
        """저장 폴더 (없으면 만든다)."""
        custom = str(self._load().get("image_dir") or "").strip()
        path = Path(custom) if custom else default_image_dir()
        path.mkdir(parents=True, exist_ok=True)
        return path

    def window_mode(self) -> str:
        return "browser" if self._load().get("window_mode") == "browser" else "app"

    def set_window_mode(self, value: str) -> None:
        with _lock:
            data = self._load()
            data["window_mode"] = "browser" if value == "browser" else "app"
            self._save(data)

    GPT_FALLBACK_DEFAULT = ["gpt-reserve", "gpt-6-luna"]  # gpt-reserve = Codex 앱의 Luna Reserve (한도 뒤 따로 주는 사용량)

    def gpt_fallback(self) -> list[str]:
        """🔁 GPT 사용 한도에 닿았을 때 차례로 바꿔 쓸 예비 모델 (Codex 앱처럼 자동 전환). 빈 목록 = 끔."""
        saved = self._load().get("gpt_fallback")
        if not isinstance(saved, list):
            return list(self.GPT_FALLBACK_DEFAULT)
        return [str(x).strip() for x in saved if str(x).strip()][:5]

    def set_gpt_fallback(self, value: object) -> None:
        items = value.split(",") if isinstance(value, str) else value
        if not isinstance(items, list):
            raise ValueError("예비 모델 목록 형식이 올바르지 않습니다.")
        clean = []
        for x in items:
            x = str(x).strip()
            if x and re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", x) and x not in clean:
                clean.append(x)
            elif x:
                raise ValueError("예비 모델 이름에는 영문·숫자·.-_: 만 쓸 수 있습니다.")
        with _lock:
            data = self._load()
            data["gpt_fallback"] = clean[:5]
            self._save(data)

    WORK_LIMITS = (60, 120, 180, 360, 0)  # 분. 0 = 전체 시간 제한 없음 (진행이 15분 동안 없을 때 멈추는 것은 그대로)

    def work_limit(self) -> int | None:
        """⏱ Work 모드 전체 시간 상한(분). None = 저장 안 함(기본 60분), 0 = 제한 없음."""
        v = self._load().get("work_limit_min")
        return v if isinstance(v, int) and v in self.WORK_LIMITS else None

    def set_work_limit(self, value: object) -> None:
        try:
            v = int(value)
        except (TypeError, ValueError):
            raise ValueError("작업 시간 제한 값이 올바르지 않습니다.") from None
        if v not in self.WORK_LIMITS:
            raise ValueError("작업 시간 제한 값이 올바르지 않습니다.")
        with _lock:
            data = self._load()
            data["work_limit_min"] = v
            self._save(data)

    FEATURES = ("image", "web", "mcp_claude", "mcp_gpt")

    def features(self) -> dict:
        saved = self._load().get("features")
        saved = saved if isinstance(saved, dict) else {}
        return {k: bool(saved.get(k, True)) for k in self.FEATURES}

    def set_features(self, value: dict) -> None:
        if not isinstance(value, dict):
            raise ValueError("기본 기능 설정 형식이 올바르지 않습니다.")
        with _lock:
            data = self._load()
            cur = data.get("features") if isinstance(data.get("features"), dict) else {}
            for k in self.FEATURES:
                if k in value:
                    cur[k] = bool(value[k])
            data["features"] = cur
            self._save(data)

    def state(self) -> dict:
        from council_app import find_app_browser
        custom = str(self._load().get("image_dir") or "").strip()
        exe = find_app_browser()
        return {"image_dir": custom or str(default_image_dir()), "image_dir_default": str(default_image_dir()),
                "image_dir_custom": bool(custom), "window_mode": self.window_mode(), "features": self.features(), "gpt_fallback": self.gpt_fallback(), "work_limit_min": 60 if self.work_limit() is None else self.work_limit(),
                "app_browser": Path(exe).stem if exe else "",
                "shortcuts_supported": os.name == "nt" or sys.platform == "darwin"}

    def set_image_dir(self, value: str) -> dict:
        text = str(value or "").strip().strip('"').strip()
        with _lock:
            data = self._load()
            if not text:
                data.pop("image_dir", None)  # 기본값으로
            else:
                path = Path(text).expanduser()
                if not path.is_absolute():
                    raise ValueError("이미지 저장 폴더는 전체 경로로 입력하세요 (예: D:\\images).")
                try:
                    path.mkdir(parents=True, exist_ok=True)
                except OSError:
                    raise ValueError(f"이미지 저장 폴더를 만들 수 없습니다: {path}") from None
                if not path.is_dir():
                    raise ValueError(f"이미지 저장 폴더를 만들 수 없습니다: {path}")
                data["image_dir"] = str(path.resolve())
            self._save(data)
        return self.state()
