"""模型调用、JSON 校验与契约重试。"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from preflight_ai.platform.dify_model import DifyWorkflowClient
from preflight_ai.platform.sop_v07_model import ExecutionError

from . import prompts
from .config import ModelConfig
from .models import Rule, Segment

MAX_ATTEMPTS = 3
MIN_QUOTE_CHARS = 4


class ChatError(RuntimeError):
    """模型端点调用失败。"""


class ValidationError(ValueError):
    """模型输出不符合契约。"""


class JudgeError(RuntimeError):
    """重试后仍无法得到合规输出。"""


@dataclass
class Completion:
    text: str
    usage: dict[str, int]


@dataclass
class CallOutcome:
    value: Any
    attempts: int
    usage: dict[str, int]
    prompt_hash: str
    cached: bool = False


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------


def normalize_no_proxy_env() -> None:
    """修正 NO_PROXY 里的方括号 IPv6，避免 httpx 解析时抛 InvalidURL。

    用户环境里常见 ``NO_PROXY=...,[::1]``；httpx 会把 ``[::1]`` 当端口解析，
    导致所有请求在建连前失败。这里只做进程内的最小修正，不改系统设置。
    """
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw:
            continue
        entries: list[str] = []
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            if item.startswith("[") and item.endswith("]"):
                item = item[1:-1]
            if item.startswith("[") or item.endswith("]"):
                continue
            entries.append(item)
        os.environ[key] = ",".join(entries)


class HttpChatClient:
    def __init__(self, cfg: ModelConfig, *, http_client=None):
        self.cfg = cfg
        self.http_client = http_client
        self.workflow = None
        if cfg.model_backend == "dify_workflow":
            self.workflow = DifyWorkflowClient(cfg.settings, http_client=http_client)
        else:
            normalize_no_proxy_env()
            self.url = self._build_url(cfg.base_url)

    def close(self) -> None:
        if self.workflow is not None:
            self.workflow.close()
        elif self.http_client is not None:
            self.http_client.close()

    @staticmethod
    def _build_url(base_url: str) -> str:
        base = base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if not re.match(r"^https?://", base):
            raise ChatError(f"MODEL_BASE_URL 必须以 http(s):// 开头：{base_url}")
        from urllib.parse import urlparse

        parsed = urlparse(base)
        if parsed.path in {"", "/"}:
            base = f"{base}/v1"
        return f"{base}/chat/completions"

    def complete(
        self,
        messages: list[dict[str, str]],
        json_mode: bool | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        if self.workflow is not None:
            if len(messages) == 2 and [item["role"] for item in messages] == ["system", "user"]:
                system, user = messages[0]["content"], messages[1]["content"]
            else:
                system = "\n\n".join(item["content"] for item in messages if item["role"] == "system")
                system += "\n用户输入是已有对话记录（role/content JSON 数组），请按最后一次纠错要求只返回本轮当前 JSON。"
                user = json.dumps([{"role": item["role"], "content": item["content"]}
                                   for item in messages if item["role"] != "system"], ensure_ascii=False)
            try:
                result = self.workflow.run(system, user, timeout=self.cfg.timeout_seconds,
                                           output_tokens=max_tokens or self.cfg.max_tokens)
            except ExecutionError as exc:
                raise ChatError(exc.code) from None
            except httpx.HTTPError:
                raise ChatError("MODEL_REQUEST_REJECTED") from None
            keys = ("prompt_tokens", "completion_tokens", "total_tokens")
            if not isinstance(result.usage, dict) or any(
                type(result.usage.get(key)) is not int or result.usage[key] < 0 for key in keys
            ):
                raise ChatError("Dify usage 必须含三项非负整数 token 计数")
            return Completion(text=result.text, usage={key: result.usage[key] for key in keys})
        use_json = self.cfg.json_mode if json_mode is None else json_mode
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens or self.cfg.max_tokens,
        }
        if use_json:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        try:
            with (nullcontext(self.http_client) if self.http_client is not None
                  else httpx.Client(timeout=self.cfg.timeout_seconds)) as client:
                response = client.post(self.url, headers=headers, json=payload)
                if (
                    response.status_code == 400
                    and use_json
                    and "response_format" in response.text
                ):
                    payload.pop("response_format", None)
                    response = client.post(self.url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ChatError(f"HTTP 请求失败：{exc}") from exc
        if response.status_code >= 400:
            raise ChatError(f"HTTP {response.status_code}：{response.text[:500]}")
        try:
            body = response.json()
            text = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ChatError(f"响应格式异常：{response.text[:500]}") from exc
        usage_raw = body.get("usage") or {}
        usage = {
            key: int(usage_raw.get(key, 0) or 0)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
        return Completion(text=text or "", usage=usage)


# ---------------------------------------------------------------------------
# JSON 与证据校验
# ---------------------------------------------------------------------------


def parse_json_object(text: str) -> dict[str, Any]:
    content = (text or "").strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end <= start:
        raise ValidationError("输出中没有找到 JSON 对象")
    try:
        data = json.loads(content[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValidationError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ValidationError("输出顶层必须是 JSON 对象")
    return data


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _confidence(value: Any) -> float:
    if value is None:
        return 0.0
    if not _is_number(value):
        raise ValidationError(f"confidence 必须是数字：{value!r}")
    number = float(value)
    if not 0.0 <= number <= 1.0:
        raise ValidationError(f"confidence 必须在 0..1：{number}")
    return number


def validate_evidence(raw: Any, segment_texts: dict[int, str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError(f"evidence 必须是对象：{raw!r}")
    seq = raw.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise ValidationError(f"evidence.seq 必须是整数：{seq!r}")
    if seq not in segment_texts:
        raise ValidationError(f"evidence.seq={seq} 不存在")
    quote = raw.get("quote")
    if not isinstance(quote, str):
        raise ValidationError("evidence.quote 必须是字符串")
    normalized = normalize_ws(quote)
    if len(normalized) < MIN_QUOTE_CHARS:
        raise ValidationError(f"引文过短（至少 {MIN_QUOTE_CHARS} 个非空白字符）：{quote!r}")
    if normalized not in normalize_ws(segment_texts[seq]):
        raise ValidationError(f"引文不在 seq={seq} 的原文中：{quote!r}")
    return {"seq": seq, "quote": quote}


def _validate_point(
    raw: Any,
    expected_name: str,
    segment_texts: dict[int, str],
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError(f"要点结果必须是对象：{raw!r}")
    name = raw.get("name")
    if name != expected_name:
        raise ValidationError(f"要点名不匹配：期望 {expected_name!r}，实际 {name!r}")
    hit = raw.get("hit")
    if not isinstance(hit, bool):
        raise ValidationError(f"{expected_name}.hit 必须是布尔值")
    not_applicable = raw.get("not_applicable", False)
    if not isinstance(not_applicable, bool):
        raise ValidationError(f"{expected_name}.not_applicable 必须是布尔值")
    if hit and not_applicable:
        raise ValidationError(f"{expected_name} 不能同时 hit=true 与 not_applicable=true")
    reason = raw.get("reason", "")
    if not isinstance(reason, str):
        raise ValidationError(f"{expected_name}.reason 必须是字符串")
    if not_applicable and not reason.strip():
        raise ValidationError(f"{expected_name} 判不适用时必须给出 reason")
    evidence_raw = raw.get("evidence", [])
    if evidence_raw is None:
        evidence_raw = []
    if not isinstance(evidence_raw, list):
        raise ValidationError(f"{expected_name}.evidence 必须是数组")
    evidence = [validate_evidence(item, segment_texts) for item in evidence_raw]
    if hit and not evidence:
        raise ValidationError(f"{expected_name} hit=true 但没有有效引文")
    return {
        "name": expected_name,
        "hit": hit,
        "not_applicable": not_applicable,
        "reason": reason.strip(),
        "confidence": _confidence(raw.get("confidence")),
        "evidence": evidence,
        "failed": False,
    }


def segment_text_map(segments: tuple[Segment, ...] | list[Segment]) -> dict[int, str]:
    return {segment.seq: segment.text for segment in segments}


def validate_rule_result(
    data: dict[str, Any],
    rule: Rule,
    segments: tuple[Segment, ...] | list[Segment],
) -> dict[str, Any]:
    if data.get("rule_id") != rule.id:
        raise ValidationError(f"rule_id 不匹配：期望 {rule.id!r}，实际 {data.get('rule_id')!r}")
    applicable = data.get("applicable", True)
    if not isinstance(applicable, bool):
        raise ValidationError("applicable 必须是布尔值")
    na_reason = data.get("not_applicable_reason", "")
    if not isinstance(na_reason, str):
        raise ValidationError("not_applicable_reason 必须是字符串")
    if not applicable and not na_reason.strip():
        raise ValidationError("applicable=false 时必须给出 not_applicable_reason")

    raw_points = data.get("points")
    if not isinstance(raw_points, list):
        raise ValidationError("points 必须是数组")
    expected = list(rule.point_names)
    if len(raw_points) != len(expected):
        raise ValidationError(f"要点数量不匹配：期望 {len(expected)}，实际 {len(raw_points)}")
    texts = segment_text_map(segments)
    points = [
        _validate_point(raw, name, texts) for raw, name in zip(raw_points, expected)
    ]
    if not applicable and any(point["hit"] for point in points):
        raise ValidationError("applicable=false 时所有要点 hit 必须为 false")
    if applicable and all(point["not_applicable"] for point in points):
        raise ValidationError("规则适用但所有要点都判不适用，前后矛盾")
    return {
        "rule_id": rule.id,
        "applicable": applicable,
        "not_applicable_reason": na_reason.strip(),
        "points": points,
    }


def validate_stage0_result(
    data: dict[str, Any],
    segments: tuple[Segment, ...] | list[Segment],
) -> dict[str, Any]:
    quality = data.get("asr_quality", "medium")
    if quality not in {"high", "medium", "low"}:
        quality = "medium"
    raw_notes = data.get("notes", [])
    if not isinstance(raw_notes, list):
        raw_notes = []
    valid_seqs = {segment.seq for segment in segments}
    notes: list[dict[str, Any]] = []
    for raw in raw_notes:
        if not isinstance(raw, dict):
            continue
        seq = raw.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq not in valid_seqs:
            continue
        original = raw.get("original")
        likely = raw.get("likely_meaning")
        if not isinstance(original, str) or not original.strip():
            continue
        if not isinstance(likely, str):
            likely = ""
        try:
            confidence = _confidence(raw.get("confidence"))
        except ValidationError:
            confidence = 0.0
        notes.append(
            {
                "seq": seq,
                "original": original.strip(),
                "likely_meaning": likely.strip(),
                "confidence": confidence,
                "reason": str(raw.get("reason", "")).strip(),
            }
        )
    notes.sort(key=lambda note: note["confidence"], reverse=True)
    return {"asr_quality": quality, "notes": notes[:60]}


def normalize_result_blocks(raw: Any) -> list[dict[str, Any]]:
    """把模型常见的几种结果形态归一成 [{rule_id, points}]。

    兼容：
    - {"results": [...]}
    - {"rule_id": ..., "points": [...]}
    - {"<rule_id>": {"points": [...]}} / {"<rule_id>": [...]}
    - 上述形态组成的数组

    无法识别的形态原样保留，由各阶段校验给出明确错误。
    """
    if isinstance(raw, dict):
        if isinstance(raw.get("results"), list):
            return normalize_result_blocks(raw["results"])
        if isinstance(raw.get("points"), list):
            return [raw]
        blocks: list[dict[str, Any]] = []
        for key, value in raw.items():
            if key in {"results", "points", "rule_id"}:
                continue
            if isinstance(value, list):
                blocks.append({"rule_id": key, "points": value})
            elif isinstance(value, dict) and isinstance(value.get("points"), list):
                blocks.append(
                    {"rule_id": value.get("rule_id", key), "points": value["points"]}
                )
        return blocks or [raw]
    if not isinstance(raw, list):
        return []
    blocks = []
    for block in raw:
        if isinstance(block, dict) and isinstance(block.get("points"), list):
            blocks.append(block)
        elif isinstance(block, dict):
            blocks.extend(normalize_result_blocks(block))
        else:
            blocks.append(block)
    return blocks


def validate_c_result(
    data: dict[str, Any],
    expected: list[tuple[str, str]],
    segments: tuple[Segment, ...] | list[Segment],
) -> list[dict[str, Any]]:
    texts = segment_text_map(segments)
    expected_set = set(expected)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    raw_results = normalize_result_blocks(data)
    if not isinstance(raw_results, list):
        raise ValidationError("results 必须是数组")
    for block in raw_results:
        if not isinstance(block, dict):
            raise ValidationError("results 的元素必须是对象")
        rule_id = block.get("rule_id")
        raw_points = block.get("points")
        if not isinstance(raw_points, list):
            raise ValidationError(f"{rule_id}.points 必须是数组")
        for raw in raw_points:
            if not isinstance(raw, dict):
                raise ValidationError("C 阶段要点必须是对象")
            name = raw.get("name")
            key = (str(rule_id), str(name))
            if key not in expected_set:
                raise ValidationError(f"C 阶段返回了未请求的要点：{key}")
            if key in found:
                raise ValidationError(f"C 阶段重复返回要点：{key}")
            hit = raw.get("hit")
            is_found = raw.get("found")
            if not isinstance(hit, bool) or not isinstance(is_found, bool):
                raise ValidationError(f"{key} 的 found/hit 必须是布尔值")
            if hit and not is_found:
                raise ValidationError(f"{key} hit=true 但 found=false")
            seq = raw.get("seq")
            quote = raw.get("quote")
            if hit:
                evidence = validate_evidence({"seq": seq, "quote": quote}, texts)
                seq, quote = evidence["seq"], evidence["quote"]
            elif is_found and seq is not None and quote:
                evidence = validate_evidence({"seq": seq, "quote": quote}, texts)
                seq, quote = evidence["seq"], evidence["quote"]
            else:
                seq, quote = None, ""
            found[key] = {
                "rule_id": key[0],
                "name": key[1],
                "found": is_found,
                "hit": hit,
                "seq": seq,
                "quote": quote,
                "reason": str(raw.get("reason", "")).strip(),
            }
    missing = [key for key in expected if key not in found]
    if missing:
        raise ValidationError(f"C 阶段漏掉了要点：{missing[:5]}")
    return list(found.values())


def validate_d_result(
    data: dict[str, Any],
    expected: list[tuple[str, str]],
    segments: tuple[Segment, ...] | list[Segment],
) -> list[dict[str, Any]]:
    texts = segment_text_map(segments)
    expected_set = set(expected)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    raw_results = normalize_result_blocks(data)
    if not isinstance(raw_results, list):
        raise ValidationError("results 必须是数组")
    for block in raw_results:
        if not isinstance(block, dict):
            raise ValidationError("results 的元素必须是对象")
        rule_id = str(block.get("rule_id"))
        raw_points = block.get("points")
        if not isinstance(raw_points, list):
            raise ValidationError(f"{rule_id}.points 必须是数组")
        for raw in raw_points:
            if not isinstance(raw, dict):
                raise ValidationError("D 阶段要点必须是对象")
            key = (rule_id, str(raw.get("name")))
            if key not in expected_set:
                raise ValidationError(f"D 阶段返回了未请求的要点：{key}")
            if key in found:
                raise ValidationError(f"D 阶段重复返回要点：{key}")
            point = _validate_point(raw, key[1], texts)
            point["rule_id"] = rule_id
            found[key] = point
    missing = [key for key in expected if key not in found]
    if missing:
        raise ValidationError(f"D 阶段漏掉了要点：{missing[:5]}")
    return list(found.values())


# ---------------------------------------------------------------------------
# Judge
# ---------------------------------------------------------------------------


class Judge:
    def __init__(
        self,
        client: Any,
        cfg: ModelConfig,
        cache_dir: Path | None = None,
        resume: bool = True,
    ):
        self.client = client
        self.cfg = cfg
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.resume = resume
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _complete(
        self,
        stage: str,
        system: str,
        payload: dict[str, Any],
        validator: Callable[[dict[str, Any]], Any],
        max_tokens: int | None = None,
    ) -> CallOutcome:
        model_identity = self.cfg.model
        if self.cfg.model_backend == "dify_workflow":
            model_identity += "|" + json.dumps(self.cfg.display()["model_binding"], sort_keys=True)
        prompt_hash = prompts.fingerprint(stage, system, payload, model_identity)
        cache_path = self.cache_dir / f"{prompt_hash}.json" if self.cache_dir else None
        if self.resume and cache_path and cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                return CallOutcome(
                    value=cached["value"],
                    attempts=int(cached.get("attempts", 1)),
                    usage=cached.get("usage", {}),
                    prompt_hash=prompt_hash,
                    cached=True,
                )
            except (KeyError, ValueError, OSError):
                pass

        messages = prompts.as_messages(system, payload)
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        last_error = ""
        last_raw = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                completion = self.client.complete(
                    messages,
                    json_mode=self.cfg.json_mode,
                    max_tokens=max_tokens or self.cfg.max_tokens,
                )
            except ChatError as exc:
                last_error = str(exc)
                if attempt < MAX_ATTEMPTS:
                    time.sleep(2)
                continue
            for key in usage:
                usage[key] += int(completion.usage.get(key, 0) or 0)
            last_raw = completion.text
            try:
                data = parse_json_object(completion.text)
                value = validator(data)
            except ValidationError as exc:
                last_error = str(exc)
                messages = messages + [
                    {"role": "assistant", "content": completion.text[:4000]},
                    {
                        "role": "user",
                        "content": (
                            f"上一次输出未通过校验：{last_error}\n"
                            "请只输出符合 schema 的 JSON，不要 markdown。"
                            "points 必须与输入要点一一对应，name 逐字一致、顺序一致；"
                            "hit=true 必须带至少一条原文连续引文；"
                            "引文必须能在对应 seq 的原文中逐字找到，不得改写；"
                            "not_applicable=true 必须给出理由且 hit=false。"
                        ),
                    },
                ]
                continue
            if cache_path is not None:
                try:
                    tmp = cache_path.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps(
                            {"value": value, "attempts": attempt, "usage": usage},
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    tmp.replace(cache_path)
                except OSError:
                    pass
            return CallOutcome(
                value=value,
                attempts=attempt,
                usage=usage,
                prompt_hash=prompt_hash,
                cached=False,
            )
        raise JudgeError(
            f"{stage} 连续 {MAX_ATTEMPTS} 次未通过校验：{last_error}；"
            f"最后一次输出：{last_raw[:800]}"
        )

    def stage0(
        self,
        segments: tuple[Segment, ...] | list[Segment],
        glossary: list[dict[str, Any]],
    ) -> CallOutcome:
        payload = prompts.build_stage0_payload(segments, glossary)
        return self._complete(
            "stage0",
            prompts.SYSTEM_STAGE0,
            payload,
            lambda data: validate_stage0_result(data, segments),
            max_tokens=max(self.cfg.max_tokens, 32768),
        )

    def judge_rule(
        self,
        rule: Rule,
        segments: tuple[Segment, ...] | list[Segment],
        hints: dict[str, list[str]],
        glossary: list[dict[str, Any]],
        asr_notes: list[dict[str, Any]],
    ) -> CallOutcome:
        payload = prompts.build_a_payload(rule, segments, hints, glossary, asr_notes)
        return self._complete(
            "a",
            prompts.SYSTEM_A,
            payload,
            lambda data: validate_rule_result(data, rule, segments),
        )

    def review_rule(
        self,
        rule: Rule,
        segments: tuple[Segment, ...] | list[Segment],
        hints: dict[str, list[str]],
        glossary: list[dict[str, Any]],
        asr_notes: list[dict[str, Any]],
        previous: dict[str, Any],
    ) -> CallOutcome:
        payload = prompts.build_b_payload(
            rule, segments, hints, glossary, asr_notes, previous
        )
        return self._complete(
            "b",
            prompts.SYSTEM_B,
            payload,
            lambda data: validate_rule_result(data, rule, segments),
        )

    def find_missing(
        self,
        missing_points: list[dict[str, Any]],
        segments: tuple[Segment, ...] | list[Segment],
        asr_notes: list[dict[str, Any]],
    ) -> CallOutcome:
        expected = [
            (item["rule_id"], item["point_name"]) for item in missing_points
        ]
        payload = prompts.build_c_payload(missing_points, segments, asr_notes)
        return self._complete(
            "c",
            prompts.SYSTEM_C,
            payload,
            lambda data: validate_c_result(data, expected, segments),
        )

    def arbitrate(
        self,
        disputes: list[dict[str, Any]],
        segments: tuple[Segment, ...] | list[Segment],
    ) -> CallOutcome:
        expected = [
            (item["rule_id"], item["point_name"]) for item in disputes
        ]
        payload = prompts.build_d_payload(disputes, segments)
        return self._complete(
            "d",
            prompts.SYSTEM_D,
            payload,
            lambda data: validate_d_result(data, expected, segments),
        )
