"""Tests for runtime legal URLs, Gemini's legal tool, and Discord legal embeds."""
from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest
from google.genai import types

from app.features.chat import commands as chat_commands
from app.features.chat.gemini_service import GeminiChatService, get_tos_policy_links
from app.features.chat.parser import ParsedResponse
from app.features.legal.urls import get_legal_urls


LEGAL_KEYS = ("toslinks", "legal", "terms", "policies", "guidelines")


def test_get_legal_urls_normalizes_base_and_reads_latest_environment(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "  https://dash.example.test///  ")
    first = get_legal_urls()
    assert first == {key: f"https://dash.example.test/{key}" for key in LEGAL_KEYS}

    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://next.example.test/")
    assert get_legal_urls()["toslinks"] == "https://next.example.test/toslinks"
    assert get_tos_policy_links() == get_legal_urls()


def test_get_legal_urls_does_not_invent_host_when_unconfigured(monkeypatch):
    monkeypatch.delenv("DASHBOARD_PUBLIC_URL", raising=False)
    assert get_legal_urls() == {key: f"/{key}" for key in LEGAL_KEYS}


def test_legal_embed_contains_five_current_dashboard_links(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://legal.example.test/")
    embed = chat_commands._build_legal_embed()

    assert isinstance(embed, discord.Embed)
    assert embed.color.value == 0x5865F2
    assert len(embed.fields) == 5
    for field, key in zip(embed.fields, LEGAL_KEYS):
        assert f"https://legal.example.test/{key}" in field.value


def test_response_legal_embed_flag_checks_automatic_function_call_history():
    called = SimpleNamespace(function_call=SimpleNamespace(name="get_tos_policy_links"))
    unrelated = SimpleNamespace(function_call=SimpleNamespace(name="other_tool"))
    assert chat_commands._response_triggered_legal_embed(
        SimpleNamespace(automatic_function_calling_history=[called])
    ) is True
    assert chat_commands._response_triggered_legal_embed(
        SimpleNamespace(automatic_function_calling_history=[unrelated])
    ) is False


@pytest.mark.asyncio
async def test_ask_reply_attaches_legal_embed_when_tool_was_called(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://reply.example.test")

    class Followup:
        def __init__(self):
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    followup = Followup()
    interaction = SimpleNamespace(followup=followup)
    parsed = ParsedResponse(
        text="Đây là nội dung chính sách.",
        thoughts="",
        sources=[],
        queries=[],
        finish="STOP",
        blocked=None,
        tokens=None,
    )
    await chat_commands._send_reply(
        interaction,
        parsed=parsed,
        tail="",
        acfg={},
        triggered_legal_embed=True,
    )

    assert len(followup.sent) == 1
    embed = followup.sent[0]["embed"]
    assert isinstance(embed, discord.Embed)
    assert len(embed.fields) == 5
    assert "https://reply.example.test/toslinks" in embed.fields[0].value


def test_system_instruction_requires_tool_for_legal_questions():
    system = chat_commands._build_system_instruction({}, ocr=False)
    assert "BẮT BUỘC gọi function tool get_tos_policy_links" in system
    assert "không dùng localhost" in system


def test_tool_triggered_answer_is_guaranteed_to_include_exact_tos_url(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://exact.example.test/")
    parsed = ParsedResponse(
        text="Nội dung ToS.",
        thoughts="",
        sources=[],
        queries=[],
        finish="STOP",
        blocked=None,
        tokens=None,
    )

    chat_commands._ensure_tos_link_in_answer(parsed)
    assert "https://exact.example.test/toslinks" in parsed.text


def test_reply_tail_omits_overlong_grounding_url_and_caps_maximal_source_footer():
    parsed = ParsedResponse(
        text="Answer",
        thoughts="",
        sources=[("Oversized", "https://example.test/" + "x" * 1000)] + [
            (f"Source {index}", f"https://example.test/{index}/" + "x" * 240)
            for index in range(100)
        ],
        queries=["search"],
        finish="STOP",
        blocked=None,
        tokens=None,
    )

    tail = chat_commands._build_reply_tail(
        model_label="Gemini",
        elapsed=1.0,
        use_web=True,
        thinking_used=None,
        ocr=False,
        parsed=parsed,
        turns=1,
        acfg={"show_sources": True},
        notes=[],
    )

    source_lines = [line for line in tail.splitlines() if line.startswith("-# 📚 Nguồn:")]
    assert "x" * 1000 not in tail
    assert len(tail) <= chat_commands.MAX_REPLY_TAIL_CHARS
    assert len(source_lines) == 1
    assert len(source_lines[0]) <= chat_commands.MAX_SOURCE_FOOTER_CHARS


@pytest.mark.asyncio
async def test_send_reply_never_emits_over_2000_chars_or_drops_answer_for_oversized_tail():
    class Followup:
        def __init__(self):
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    parsed = ParsedResponse(
        text="A" * 2200,
        thoughts="",
        sources=[],
        queries=[],
        finish="STOP",
        blocked=None,
        tokens=None,
    )
    followup = Followup()
    await chat_commands._send_reply(
        SimpleNamespace(followup=followup),
        parsed=parsed,
        tail="oversized footer " + "x" * 3000,
        acfg={"chunk_char_limit": 1900},
    )

    content = [item["content"] for item in followup.sent]
    assert content
    assert all(len(item) <= 2000 for item in content)
    assert "oversized footer" not in "\n".join(content)
    assert "A" in "\n".join(content)


@pytest.mark.asyncio
async def test_send_reply_never_renders_thought_text_even_when_present_in_parsed_response():
    class Followup:
        def __init__(self):
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)

    private_thought = "internal reasoning and opaque thought signature"
    followup = Followup()
    await chat_commands._send_reply(
        SimpleNamespace(followup=followup),
        parsed=ParsedResponse(
            text="Safe answer", thoughts=private_thought, sources=[], queries=[], finish="STOP", blocked=None, tokens=None,
        ),
        tail="",
        acfg={},
    )

    assert len(followup.sent) == 1
    assert followup.sent[0].get("embed") is None
    assert private_thought not in repr(followup.sent)
    assert "Safe answer" in followup.sent[0]["content"]


@pytest.mark.asyncio
async def test_gemini_config_includes_manual_legal_tool_and_keeps_search(app_container):
    captured = []

    async def generate_content(*, model, contents, config):
        captured.append((model, contents, config))
        return types.GenerateContentResponse(candidates=[types.Candidate(
            content=types.Content(role="model", parts=[types.Part(text="Done")]),
            finish_reason=types.FinishReason.STOP,
        )])

    app_container.gemini_client.aio.models.generate_content = generate_content
    service: GeminiChatService = app_container.gemini_service
    await service.call_model(
        "gemini-2.5-flash",
        [],
        system="legal instruction",
        thinking_level=None,
        web_search=True,
        max_retries=1,
        timeout_sec=1,
    )

    config = captured[0][2]
    declarations = [
        declaration
        for tool in config.tools
        for declaration in (getattr(tool, "function_declarations", None) or [])
    ]
    assert any(declaration.name == "get_tos_policy_links" for declaration in declarations)
    assert any(isinstance(tool, types.Tool) and tool.google_search is not None for tool in config.tools)
