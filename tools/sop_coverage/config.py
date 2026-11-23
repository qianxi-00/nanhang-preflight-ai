"""运行配置：.env 加载、模型配置与运行目录。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_dotenv(path: Path | None = None) -> Path | None:
    """读取 KEY=VALUE 形式的 .env，不覆盖已存在的环境变量。"""
    env_path = path or (repo_root() / ".env")
    try:
        text = env_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
    return env_path


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    model: str
    api_key: str = ""
    timeout_seconds: float = 120.0
    concurrency: int = 5
    max_tokens: int = 16384
    json_mode: bool = True

    @classmethod
    def from_env(cls, json_mode: bool = True) -> "ModelConfig":
        base_url = os.getenv("MODEL_BASE_URL", "").strip()
        model = os.getenv("MODEL_NAME", "").strip()
        if not base_url or not model:
            raise RuntimeError(
                "未配置 MODEL_BASE_URL / MODEL_NAME；请在仓库根目录 .env 中填写"
                "（字段参考 .env.example），或先运行 validate-sop / preview 做离线检查。"
            )
        try:
            timeout_seconds = float(os.getenv("MODEL_TIMEOUT_SECONDS", "120") or 120)
        except ValueError:
            timeout_seconds = 120.0
        try:
            concurrency = int(os.getenv("SOP_COVERAGE_CONCURRENCY", "5") or 5)
        except ValueError:
            concurrency = 5
        try:
            max_tokens = int(os.getenv("SOP_COVERAGE_MAX_TOKENS", "16384") or 16384)
        except ValueError:
            max_tokens = 16384
        return cls(
            base_url=base_url,
            model=model,
            api_key=os.getenv("MODEL_API_KEY", "").strip(),
            timeout_seconds=max(1.0, timeout_seconds),
            concurrency=max(1, concurrency),
            max_tokens=max(256, max_tokens),
            json_mode=json_mode,
        )

    def display(self) -> dict[str, str]:
        return {"base_url": self.base_url, "model": self.model}


@dataclass(frozen=True)
class RunPaths:
    root: Path

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def stage0(self) -> Path:
        return self.root / "stage0"

    @property
    def a(self) -> Path:
        return self.root / "a"

    @property
    def b(self) -> Path:
        return self.root / "b"

    @property
    def c(self) -> Path:
        return self.root / "c"

    @property
    def d(self) -> Path:
        return self.root / "d"

    @property
    def merged(self) -> Path:
        return self.root / "merged"

    @property
    def calls_jsonl(self) -> Path:
        return self.root / "calls.jsonl"

    @property
    def run_json(self) -> Path:
        return self.root / "run.json"

    @property
    def report_xlsx(self) -> Path:
        return self.root / "report.xlsx"

    @property
    def summary_md(self) -> Path:
        return self.root / "summary.md"

    def ensure(self) -> None:
        for path in (
            self.root,
            self.cache,
            self.stage0,
            self.a,
            self.b,
            self.c,
            self.d,
            self.merged,
        ):
            path.mkdir(parents=True, exist_ok=True)
