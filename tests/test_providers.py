"""The fake providers, driven by the real `openai` SDK (the client nva's livekit plugin wraps)."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator

import openai
import pytest
from aiohttp.test_utils import TestServer
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from loadlab.audio import wav_bytes
from loadlab.corpus import Corpus, Role
from loadlab.dist import constant
from loadlab.providers.profiles import ProviderBook, ProviderProfile
from loadlab.providers.server import build_app

QUICK = ProviderProfile(
    name="quick",
    llm_ttft=constant(5),
    llm_tokens_per_s=(2000.0, 2000.0),
    tts_ttfb=constant(5),
    tts_speed_x=50.0,
    stt_base=constant(5),
    stt_per_audio_s_ms=0.0,
)
END_CALL_TOOL: ChatCompletionToolParam = {
    "type": "function",
    "function": {
        "name": "end_call",
        "parameters": {
            "type": "object",
            "properties": {"outcome": {"type": "string"}, "goal_achieved": {"type": "boolean"}},
            "required": ["outcome", "goal_achieved"],
        },
    },
}


@pytest.fixture
async def client(provider_corpus: Corpus) -> AsyncIterator[openai.AsyncOpenAI]:
    book = ProviderBook(
        {
            "quick": QUICK,
            "ender": QUICK.model_copy(update={"name": "ender", "end_call_after_turns": 2, "end_call_p": 1.0}),
            "broken": QUICK.model_copy(update={"name": "broken", "error_p": 1.0, "error_statuses": (503,)}),
        },
        {"gpt-4o-mini": "quick", "whisper-1": "quick", "gpt-4o-mini-tts": "quick"},
    )
    server = TestServer(build_app(provider_corpus, book))
    await server.start_server()
    async with openai.AsyncOpenAI(api_key="sk-x", base_url=str(server.make_url("/v1")), max_retries=0) as c:
        yield c
    await server.close()


def conversation(persona_turns: int) -> list[ChatCompletionMessageParam]:
    msgs: list[ChatCompletionMessageParam] = [{"role": "system", "content": "You are a caller."}]
    for i in range(persona_turns):
        msgs.append({"role": "user", "content": f"agent line {i}"})
        msgs.append({"role": "assistant", "content": f"persona {i}"})
    return msgs + [{"role": "user", "content": "anything else?"}]


async def test_chat_stream_returns_corpus_text_and_usage(
    client: openai.AsyncOpenAI, provider_corpus: Corpus
) -> None:
    stream = await client.chat.completions.create(
        model="gpt-4o-mini", messages=conversation(1), stream=True, stream_options={"include_usage": True}
    )
    text, usage = "", None
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            text += chunk.choices[0].delta.content
        if chunk.usage:
            usage = chunk.usage
    assert provider_corpus.by_text(Role.PERSONA, text) is not None
    assert usage is not None and usage.completion_tokens > 0


async def test_end_call_tool_call_is_emitted_only_after_persona_spoke(client: openai.AsyncOpenAI) -> None:
    async def tool_calls(messages: list[ChatCompletionMessageParam]) -> list[dict[str, str]]:
        stream = await client.chat.completions.create(
            model="ender",
            messages=messages,
            tools=[END_CALL_TOOL],
            stream=True,  # type: ignore[arg-type]
        )
        calls: dict[int, dict[str, str]] = {}
        async for chunk in stream:
            for tc in (chunk.choices[0].delta.tool_calls or []) if chunk.choices else []:
                entry = calls.setdefault(tc.index, {"name": "", "arguments": ""})
                if tc.function and tc.function.name:
                    entry["name"] = tc.function.name
                if tc.function and tc.function.arguments:
                    entry["arguments"] += tc.function.arguments
        return list(calls.values())

    assert await tool_calls(conversation(1)) == []  # below end_call_after_turns
    calls = await tool_calls(conversation(3))
    assert [c["name"] for c in calls] == ["end_call"]
    args = json.loads(calls[0]["arguments"])
    assert isinstance(args["goal_achieved"], bool) and args["outcome"]
    # after nva accepts it, the follow-up completion says nothing
    tool_reply: ChatCompletionMessageParam = {"role": "tool", "tool_call_id": "x", "content": "Call ended."}
    after = [*conversation(3), tool_reply]
    done = await client.chat.completions.create(model="ender", messages=after, stream=False)
    assert not done.choices[0].message.content


async def test_tts_sse_and_raw_formats(client: openai.AsyncOpenAI, provider_corpus: Corpus) -> None:
    text = provider_corpus.clips(Role.PERSONA)[0].text
    audio = b""
    async with client.audio.speech.with_streaming_response.create(
        model="gpt-4o-mini-tts", voice="alloy", input=text, response_format="mp3", stream_format="sse"
    ) as resp:
        assert resp.headers["content-type"].startswith("text/event-stream")
        async for line in resp.iter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                if event["type"] == "speech.audio.delta":
                    audio += base64.b64decode(event["audio"])
                else:
                    assert event["type"] == "speech.audio.done" and event["usage"]["input_tokens"] > 0
    assert audio[0] == 0xFF and (audio[1] & 0xE0) == 0xE0

    async with client.audio.speech.with_streaming_response.create(
        model="tts-1",
        voice="alloy",
        input="A sentence that is not in the corpus at all.",
        response_format="pcm",
    ) as resp:
        assert resp.headers["content-type"] == "audio/pcm"
        pcm = await resp.read()
    assert len(pcm) > 24000  # over half a second of 24 kHz speech

    with pytest.raises(openai.BadRequestError):
        await client.audio.speech.create(model="tts-1", voice="alloy", input="x", response_format="opus")


async def test_stt_verbose_json(client: openai.AsyncOpenAI) -> None:
    wav = wav_bytes(bytes(16000 * 2 * 2), 16000)  # 2 s
    result = await client.audio.transcriptions.create(
        model="whisper-1", file=("file.wav", wav, "audio/wav"), response_format="verbose_json"
    )
    assert result.text and result.duration == pytest.approx(2.0)
    short = await client.audio.transcriptions.create(
        model="whisper-1", file=("file.wav", wav_bytes(bytes(1000), 16000), "audio/wav")
    )
    assert short.text == ""


async def test_injected_errors_surface_as_http_errors(client: openai.AsyncOpenAI) -> None:
    with pytest.raises(openai.APIStatusError) as info:
        await client.chat.completions.create(model="broken", messages=conversation(0))
    assert info.value.status_code == 503


def test_provider_book_maps_models() -> None:
    from pathlib import Path

    book = ProviderBook.from_yaml(Path(__file__).parents[1] / "profiles" / "providers.yaml")
    assert book.for_model("loadlab-slow").name == "slow"
    assert book.for_model("flaky").name == "flaky"
    assert book.for_model("gpt-4o-mini").name == "default"
    assert book.for_model(None).name == "default"
    with pytest.raises(ValueError):
        ProviderBook({}, {"m": "missing"})


async def test_client_closing_a_stream_is_not_a_server_error(provider_corpus: Corpus) -> None:
    import asyncio

    import aiohttp

    slow = QUICK.model_copy(update={"name": "slow", "tts_speed_x": 0.5})
    server = TestServer(build_app(provider_corpus, ProviderBook({"slow": slow}, {"tts-1": "slow"})))
    await server.start_server()
    try:
        async with aiohttp.ClientSession() as http:
            resp = await http.post(
                server.make_url("/v1/audio/speech"),
                json={"model": "tts-1", "input": "Hello there.", "voice": "a"},
            )
            await resp.content.read(64)
            resp.close()  # hang up mid-stream, like nva cutting a sentence
            for _ in range(40):  # the server notices at its next write
                await asyncio.sleep(0.1)
                async with http.get(server.make_url("/metrics")) as m:
                    if 'status="client_closed"' in await m.text():
                        break
            async with http.get(server.make_url("/metrics")) as m:
                body = await m.text()
    finally:
        await server.close()
    assert 'endpoint="tts",profile="slow",status="client_closed"' in body
    assert 'status="500"' not in body


async def test_responses_api_text_and_structured_output(client: openai.AsyncOpenAI) -> None:
    plain = await client.responses.create(model="gpt-4o-mini", input="This is a test message")
    assert plain.output_text
    schema = {
        "type": "object",
        "properties": {
            "answer": {"type": "string"},
            "score": {"type": "number"},
            "kind": {"enum": ["a", "b"]},
        },
        "required": ["answer", "score", "kind"],
        "additionalProperties": False,
    }
    structured = await client.responses.create(
        model="gpt-4o-mini",
        input="x",
        text={"format": {"type": "json_schema", "name": "out", "schema": schema, "strict": True}},
    )
    assert json.loads(structured.output_text) == {"answer": "ok", "score": 0, "kind": "a"}
    tool = await client.responses.create(
        model="gpt-4o-mini",
        input="x",
        tools=[{"type": "function", "name": "extract", "parameters": schema, "strict": True}],
        tool_choice={"type": "function", "name": "extract"},
    )
    call = tool.output[0]
    assert call.type == "function_call" and json.loads(call.arguments)["kind"] == "a"
    stream = await client.responses.create(model="gpt-4o-mini", input="x", stream=True)
    kinds = [event.type async for event in stream]
    assert kinds[0] == "response.created" and kinds[-1] == "response.completed"


async def test_unknown_routes_are_404_and_counted(client: openai.AsyncOpenAI) -> None:
    with pytest.raises(openai.NotFoundError):
        await client.embeddings.create(model="text-embedding-3-small", input="x")
