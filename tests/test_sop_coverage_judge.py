from __future__ import annotations

import os

import pytest

from tools.sop_coverage.judge import (
    ChatError,
    HttpChatClient,
    ValidationError,
    normalize_no_proxy_env,
    normalize_ws,
    parse_json_object,
    validate_evidence,
)


def test_build_url_variants() -> None:
    expected = "http://localhost:8000/v1/chat/completions"
    assert HttpChatClient._build_url("http://localhost:8000") == expected
    assert HttpChatClient._build_url("http://localhost:8000/") == expected
    assert HttpChatClient._build_url("http://localhost:8000/v1") == expected
    assert (
        HttpChatClient._build_url("https://api.example.com/openai/v1/chat/completions")
        == "https://api.example.com/openai/v1/chat/completions"
    )


def test_build_url_requires_scheme() -> None:
    with pytest.raises(ChatError):
        HttpChatClient._build_url("localhost:8000")


def test_parse_json_object_plain_and_fenced() -> None:
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('说明文字\n{"a": 1}\n结束文字') == {"a": 1}


def test_parse_json_object_errors() -> None:
    with pytest.raises(ValidationError, match="没有找到"):
        parse_json_object("没有 JSON")
    with pytest.raises(ValidationError, match="解析失败"):
        parse_json_object('{"a": }')


def test_normalize_ws() -> None:
    assert normalize_ws(" 今天 \n 签到\t以后 ") == "今天签到以后"


def test_normalize_no_proxy_env(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1],192.168.0.0/16")
    normalize_no_proxy_env()
    value = os.environ["NO_PROXY"]
    assert value == "localhost,127.0.0.1,::1,192.168.0.0/16"


def test_evidence_validation() -> None:
    texts = {1: "今天签到以后统一做酒测"}
    assert validate_evidence({"seq": 1, "quote": "统一做酒测"}, texts) == {
        "seq": 1,
        "quote": "统一做酒测",
    }
    with pytest.raises(ValidationError, match="过短"):
        validate_evidence({"seq": 1, "quote": "酒测"}, texts)
    with pytest.raises(ValidationError, match="原文中"):
        validate_evidence({"seq": 1, "quote": "统一做核酸"}, texts)
    with pytest.raises(ValidationError, match="不存在"):
        validate_evidence({"seq": 9, "quote": "统一做酒测"}, texts)
