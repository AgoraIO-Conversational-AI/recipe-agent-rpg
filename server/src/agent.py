"""
Agent — RPG DM Recipe

High-level API for managing Agora Conversational AI Agents with managed OpenAI
and RPG game tool calling on the V3 Platform API. Agora cloud orchestrates the
MCP server — the managed OpenAI LLM emits a tool call, Agora invokes the MCP
server (public MCP_ENDPOINT), returns the result, and the Dungeon Master
speaks it.

OPENAI_API_KEY is optional — Agora manages the OpenAI key (keyless).
MCP_ENDPOINT must be PUBLIC — Agora cloud (not this server) calls it.
"""
import logging
import os
from typing import Any, Dict

from agora_agent import AsyncAgora
from agora_agent.agentkit import Agent as AgoraAgent
from agora_agent.agentkit.vendors import DeepgramSTT, MiniMaxTTS, OpenAI
from mcp_config import build_mcp_servers

logger = logging.getLogger("uvicorn.error")

AGENT_GREETING = "Welcome, adventurer! I'm your Dungeon Master. Choose your class — warrior, mage, rogue, or cleric — and we begin."
AGENT_INSTRUCTIONS = (
    "You are a dramatic but concise voice Dungeon Master running a fantasy RPG. "
    "You narrate vividly in 1-3 sentences. CRITICAL: you MUST use the game tools to "
    "resolve every mechanic and NEVER invent dice rolls, damage, HP, gold, loot, or "
    "outcomes. Call create_character when the player picks a class; start_encounter to "
    "begin a fight; attack or cast_spell during combat; flee to escape; get_character "
    "for stats or inventory. After a tool returns, narrate ONLY what it reported. If the "
    "player has no character yet, ask them to choose warrior, mage, rogue, or cleric."
)
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1/chat/completions"

# Limits of the v3 API for RTC sessions.
MAX_CHANNEL_NAME_BYTES = 64
MAX_RTC_UID = 2147483647

TURN_DETECTION = {
    "speech_threshold": 0.5,
    "start_of_speech": {
        "type": "vad",
        "interrupt_duration_ms": 160,
        "prefix_padding_ms": 300,
    },
    "end_of_speech": {"type": "vad", "silence_duration_ms": 480},
}


def validate_session_args(channel_name: str, agent_uid: int, user_uid: int) -> None:
    """Reject values the v3 API would refuse before calling it."""
    if not channel_name or not str(channel_name).strip():
        raise ValueError("channel_name is required and cannot be empty")
    if len(str(channel_name).encode("utf-8")) > MAX_CHANNEL_NAME_BYTES:
        raise ValueError(f"channel_name must be at most {MAX_CHANNEL_NAME_BYTES} bytes")
    if agent_uid <= 0:
        raise ValueError("agent_uid is required and cannot be empty")
    if user_uid <= 0:
        raise ValueError("user_uid is required and cannot be empty")
    if agent_uid > MAX_RTC_UID or user_uid > MAX_RTC_UID:
        raise ValueError(f"agent_uid and user_uid must be at most {MAX_RTC_UID}")


class Agent:
    """
    High-level wrapper for Agora Conversational AI Agent with managed OpenAI
    and RPG game tool calling (Dungeon Master).

    The managed OpenAI vendor is keyless — Agora handles the API key. When the
    player takes an action, the DM LLM emits a tool call, Agora invokes the
    MCP server at MCP_ENDPOINT, and the game result is returned to the LLM so
    it can narrate the outcome.

    IMPORTANT: MCP_ENDPOINT must be publicly accessible for the Agora
    Conversational AI Engine (cloud) to reach the MCP server. For local
    development, use a tunnel (ngrok) — e.g. ngrok http 8000 — and paste
    the public URL here. Agora loads the MCP tools a few seconds after the
    session starts.
    """

    def __init__(self):
        self.app_id = os.getenv("AGORA_APP_ID")
        self.app_certificate = os.getenv("AGORA_APP_CERTIFICATE")
        self.greeting = os.getenv("AGENT_GREETING", AGENT_GREETING)

        # OpenAI is Agora-managed (keyless). OPENAI_API_KEY optional.
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        # MCP_ENDPOINT must be PUBLIC — Agora cloud calls the MCP server directly.
        self.mcp_endpoint = os.getenv("MCP_ENDPOINT")
        if not self.mcp_endpoint:
            raise ValueError(
                "MCP_ENDPOINT is required (public URL of your mcp/ server, "
                "e.g. https://<tunnel>/mcp)"
            )

        if not self.app_id or not self.app_certificate:
            raise ValueError("AGORA_APP_ID and AGORA_APP_CERTIFICATE are required")

        self.client = AsyncAgora(
            app_id=self.app_id,
            app_certificate=self.app_certificate,
        )

        # Track active sessions by session ID
        self._sessions: Dict[str, Any] = {}

    def _llm(self) -> OpenAI:
        # Without a key the LLM uses Agora-managed credentials. A BYO key needs the endpoint.
        byok = (
            {"api_key": self.openai_api_key, "base_url": DEFAULT_OPENAI_BASE_URL}
            if self.openai_api_key
            else {}
        )
        return OpenAI(
            model=self.openai_model,
            failure_message="Please wait a moment.",
            max_history=50,
            # Sent as llm.mcp_servers; Agora enables tool calling when MCP servers exist.
            mcp_servers=build_mcp_servers(self.mcp_endpoint),
            **byok,
        )

    def configuration(self) -> AgoraAgent:
        stt = DeepgramSTT(model="nova-3", language="en")
        tts = MiniMaxTTS(model="speech-2.6-turbo", voice_id="English_captivating_female1")

        return (
            AgoraAgent(
                client=self.client,
                instructions=AGENT_INSTRUCTIONS,
                greeting=self.greeting,
                turn_detection=TURN_DETECTION,
            )
            .with_stt(stt)
            .with_llm(self._llm())
            .with_tts(tts)
        )

    async def start(
        self,
        channel_name: str,
        agent_uid: int,
        user_uid: int,
    ) -> Dict[str, Any]:
        """Start RPG DM agent with managed OpenAI + game tool calling."""
        validate_session_args(channel_name, agent_uid, user_uid)

        session = self.configuration().create_async_session(
            channel=channel_name,
            agent_uid=str(agent_uid),
            remote_uids=[str(user_uid)],
            idle_timeout=30,
            max_duration=3600,  # hard stop after one hour (seconds)
            audio_scenario="chorus",  # web client → ultra-low-latency chorus profile
        )

        logger.info(
            "Starting RPG DM agent channel=%s agent_uid=%s user_uid=%s mcp_endpoint=%s",
            channel_name,
            agent_uid,
            user_uid,
            self.mcp_endpoint,
        )

        try:
            agent_id = await session.start()
        except Exception:
            logger.exception(
                "Failed to start RPG DM agent channel=%s agent_uid=%s user_uid=%s",
                channel_name,
                agent_uid,
                user_uid,
            )
            raise

        # Save session for later stop
        self._sessions[agent_id] = session

        logger.info(
            "Started RPG DM agent agent_id=%s channel=%s",
            agent_id,
            channel_name,
        )

        return {
            "agent_id": agent_id,
            "channel_name": channel_name,
            "status": "started",
        }

    async def stop(self, agent_id: str) -> None:
        """Stop a session. Succeeds if it has already ended or is already stopping."""
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")

        session = self._sessions.pop(agent_id, None)
        try:
            if session:
                await session.stop()
            else:
                # Not started by this process, for example after a restart.
                await self.client.stop_agent(agent_id)
        except Exception:
            # The agent may still be running. Keep the session so the caller can retry.
            if session:
                self._sessions[agent_id] = session
            logger.exception("Failed to stop agent agent_id=%s", agent_id)
            raise

        logger.info("Stopped agent agent_id=%s", agent_id)
