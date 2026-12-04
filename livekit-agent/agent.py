"""The mock LiveKit agent: a hotel front desk whose STT, LLM and TTS are the mock models.

The same shape as a customer's LiveKit pipeline agent (silero VAD + STT + LLM + TTS in an AgentSession), without
anything that needs LiveKit Cloud inference (turn detector, noise cancellation), so a call costs nothing but the
room. Netra dispatches it by name, as it does a customer's agent.

    MODELS_URL   root of the mock models (default http://localhost:8766; through the gateway: https://<host>/<secret>)
    AGENT_STT    openai | deepgram | cartesia | smallest   (default openai)
    AGENT_TTS    openai | deepgram | cartesia | smallest   (default openai)
    AGENT_NAME   dispatch name (default loadlab-agent)
    SPEAK_FIRST  agent | caller (default agent)
    LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET   the local server or a LiveKit Cloud project
"""

from __future__ import annotations

import logging
import os

from livekit.agents import Agent, AgentSession, JobContext, JobProcess, WorkerOptions, cli, stt, tts
from livekit.plugins import cartesia, deepgram, openai, silero, smallestai

logger = logging.getLogger("loadlab-agent")

ROOT = os.environ.get("MODELS_URL", "http://localhost:8766").rstrip("/")
AGENT_NAME = os.environ.get("AGENT_NAME", "loadlab-agent")
STT_VENDOR = os.environ.get("AGENT_STT", "openai")
TTS_VENDOR = os.environ.get("AGENT_TTS", "openai")
SPEAK_FIRST = os.environ.get("SPEAK_FIRST", "agent")
#: The models service answers this model with agent lines in the agent's voice.
AGENT_MODEL = "loadlab-agent"
KEY = "mock"
INSTRUCTIONS = (
    "You are the front desk of the Harbour View hotel. Answer the caller in one or two short sentences, "
    "ask one question at a time, and help with bookings, billing and requests."
)


def _ws(url: str) -> str:
    return url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)


def make_stt(vendor: str) -> stt.STT:
    if vendor == "deepgram":
        return deepgram.STT(api_key=KEY, base_url=f"{ROOT}/deepgram/v1/listen")
    if vendor == "cartesia":
        return cartesia.STT(api_key=KEY, model="ink-whisper", base_url=f"{ROOT}/cartesia")
    if vendor == "smallest":
        return smallestai.STT(api_key=KEY, base_url=f"{ROOT}/smallest/waves/v1")
    return openai.STT(model="whisper-1", base_url=f"{ROOT}/openai/v1", api_key=KEY)


def make_tts(vendor: str) -> tts.TTS:
    if vendor == "deepgram":
        return deepgram.TTS(api_key=KEY, model=AGENT_MODEL, base_url=f"{ROOT}/deepgram/v1/speak")
    if vendor == "cartesia":
        return cartesia.TTS(api_key=KEY, model="sonic-2", base_url=f"{ROOT}/cartesia")
    if vendor == "smallest":
        base = f"{ROOT}/smallest/waves/v1"
        return smallestai.TTS(api_key=KEY, base_url=base, ws_url=f"{_ws(base)}/tts/live")
    return openai.TTS(model=AGENT_MODEL, voice="alloy", base_url=f"{ROOT}/openai/v1", api_key=KEY)


def prewarm(proc: JobProcess) -> None:
    """Load the VAD once per job process, before a job arrives."""
    proc.userdata["vad"] = silero.VAD.load()


async def entrypoint(ctx: JobContext) -> None:
    """One call: join the room Netra created and talk to whoever calls."""
    await ctx.connect()
    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=make_stt(STT_VENDOR),
        llm=openai.LLM(model=AGENT_MODEL, base_url=f"{ROOT}/openai/v1", api_key=KEY),
        tts=make_tts(TTS_VENDOR),
    )
    await session.start(room=ctx.room, agent=Agent(instructions=INSTRUCTIONS))
    if SPEAK_FIRST == "agent":
        await session.generate_reply(instructions="Greet the caller and ask how you can help.")


if __name__ == "__main__":
    logger.info("models at %s, stt=%s tts=%s, agent name %s", ROOT, STT_VENDOR, TTS_VENDOR, AGENT_NAME)
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            agent_name=AGENT_NAME,
            # The default (0.7 of host CPU) refuses dispatches when the laptop is busy, which a load test would read
            # as nva failing. The agent is not what is being measured.
            load_threshold=float(os.environ.get("LOAD_THRESHOLD", "0.98")),
            num_idle_processes=int(os.environ.get("NUM_IDLE_PROCESSES", "4")),
        )
    )
