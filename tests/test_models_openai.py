"""The OpenAI mock, driven by the real `openai` SDK (the client livekit-plugins-openai wraps)."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path

import openai
import pytest
from aiohttp.test_utils import TestServer
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from loadlab.audio import wav_bytes
from loadlab.corpus import Corpus, Role
from loadlab.models.app import build_app
from loadlab.models.engine import Engine
from loadlab.models.profiles import ProfileBook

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
async def client(engine: Engine) -> AsyncIterator[openai.AsyncOpenAI]:
    server = TestServer(build_app(engine))
    await server.start_server()
    async with openai.AsyncOpenAI(
        api_key="sk-x", base_url=str(server.make_url("/openai/v1")), max_retries=0
    ) as c:
        yield c
    await server.close()


def conversation(turns: int) -> list[ChatCompletionMessageParam]:
    msgs: list[ChatCompletionMessageParam] = [{"role": "system", "content": "You are a caller."}]
    for i in range(turns):
        msgs.append({"role": "user", "content": f"agent line {i}"})
        msgs.append({"role": "assistant", "content": f"caller line {i}"})
    return msgs + [{"role": "user", "content": "anything else?"}]


async def complete(client: openai.AsyncOpenAI, model: str, messages: list[ChatCompletionMessageParam]) -> str:
    stream = await client.chat.completions.create(model=model, messages=messages, stream=True)
    text = ""
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            text += chunk.choices[0].delta.content
    return text


async def test_chat_speaks_as_the_caller_or_as_the_agent(
    client: openai.AsyncOpenAI, models_corpus: Corpus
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
    assert models_corpus.by_text(Role.PERSONA, text) is not None
    assert usage is not None and usage.completion_tokens > 0
    agent_line = await complete(client, "loadlab-agent", conversation(1))
    assert models_corpus.by_text(Role.AUT, agent_line) is not None


async def test_end_call_tool_call_only_after_enough_turns(client: openai.AsyncOpenAI) -> None:
    async def tool_calls(messages: list[ChatCompletionMessageParam]) -> list[dict[str, str]]:
        stream = await client.chat.completions.create(
            model="ender", messages=messages, tools=[END_CALL_TOOL], stream=True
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

    assert await tool_calls(conversation(1)) == []
    calls = await tool_calls(conversation(3))
    assert [c["name"] for c in calls] == ["end_call"]
    args = json.loads(calls[0]["arguments"])
    assert isinstance(args["goal_achieved"], bool) and args["outcome"]
    tool_reply: ChatCompletionMessageParam = {"role": "tool", "tool_call_id": "x", "content": "Call ended."}
    done = await client.chat.completions.create(model="ender", messages=[*conversation(3), tool_reply])
    assert not done.choices[0].message.content


async def test_tts_sse_raw_and_wav(client: openai.AsyncOpenAI, models_corpus: Corpus) -> None:
    text = models_corpus.clips(Role.PERSONA)[0].text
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

    # An agent line has no pre-rendered MP3: encoded on the fly.
    agent_text = models_corpus.clips(Role.AUT)[0].text
    mp3 = await (await client.audio.speech.create(model="tts-1", voice="a", input=agent_text)).aread()
    assert mp3[0] == 0xFF

    async with client.audio.speech.with_streaming_response.create(
        model="tts-1",
        voice="alloy",
        input="A sentence that is not in the corpus at all.",
        response_format="pcm",
    ) as resp:
        assert resp.headers["content-type"] == "audio/pcm"
        pcm = await resp.read()
    assert len(pcm) > 24000

    with pytest.raises(openai.BadRequestError):
        await client.audio.speech.create(model="tts-1", voice="alloy", input="x", response_format="opus")


async def test_stt_hears_what_the_tts_said(client: openai.AsyncOpenAI, engine: Engine) -> None:
    line = await complete(client, "gpt-4o-mini", conversation(1))
    pcm = await (
        await client.audio.speech.create(model="tts-1", voice="a", input=line, response_format="pcm")
    ).aread()
    result = await client.audio.transcriptions.create(
        model="whisper-1",
        file=("speech.wav", wav_bytes(pcm, 24000), "audio/wav"),
        response_format="verbose_json",
    )
    assert result.text == line
    # Heard once: a second transcription of the same length falls back to some other corpus line.
    again = await client.audio.transcriptions.create(
        model="whisper-1", file=("speech.wav", wav_bytes(pcm, 24000), "audio/wav")
    )
    assert again.text and again.text != line
    short = await client.audio.transcriptions.create(
        model="whisper-1", file=("file.wav", wav_bytes(bytes(1000), 16000), "audio/wav")
    )
    assert short.text == ""


async def test_one_sentence_of_a_longer_reply_gets_its_part_of_the_clip(engine: Engine) -> None:
    clip = engine.corpus.clips(Role.PERSONA)[0]
    engine.spoken.add(clip.text, clip.duration_s)
    engine._replies.append((clip.text.lower(), clip))  # what `reply` records
    words = clip.text.split()
    half = " ".join(words[: len(words) // 2])
    utt = engine.speak(half)
    assert utt.clip == clip and utt.start == 0.0 and 0.0 < utt.end < 1.0
    assert len(engine.pcm(utt, 24000)) < len(engine.pcm(engine.speak(clip.text), 24000))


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
    events = [event async for event in stream]
    assert events[0].type == "response.created" and events[-1].type == "response.completed"
    # nva's persona (livekit-agents) needs this field; without it every LiveKit call fails on turn one.
    assert events[-1].response.usage.input_tokens_details.cache_write_tokens == 0


async def test_v1_alias_and_unknown_routes(engine: Engine) -> None:
    server = TestServer(build_app(engine))
    await server.start_server()
    try:
        async with openai.AsyncOpenAI(api_key="x", base_url=str(server.make_url("/v1")), max_retries=0) as c:
            assert (await c.models.list()).data
            with pytest.raises(openai.NotFoundError):
                await c.embeddings.create(model="text-embedding-3-small", input="x")
    finally:
        await server.close()


def test_profile_book_maps_models() -> None:
    book = ProfileBook.from_yaml(Path(__file__).parents[1] / "profiles" / "models.yaml")
    assert book.for_model("loadlab-fast").name == "fast"
    assert book.for_model("short-calls").name == "short-calls"
    assert book.for_model("gpt-4o-mini").name == "default"
    assert book.for_model(None).name == "default"
    with pytest.raises(ValueError):
        ProfileBook({}, {"m": "missing"})
