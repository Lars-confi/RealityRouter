"""
Core routing logic implementing Expected Utility Theory framework
"""

import ast
import asyncio
import datetime
import hashlib
import json
import math
import re
import statistics
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Union

import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.config.settings import get_settings, load_models_from_config
from src.router.sso import get_reality_check_token, note_auth_failure
from src.models.database import RoutingLog, SessionLocal, get_db, init_db
from src.models.routing import RoutingRequest, RoutingResponse
from src.router.agent_detector import (
    TrajectoryTracker,
    classify_observation,
    detect_interaction_mode,
)
from src.router.load_balancer import load_balancer
from src.router.metrics import metrics_collector
from src.utils.capability_tester import capability_manager
from src.utils.keyword_manager import keyword_manager
from src.utils.logger import setup_logger
from src.utils.pricing import pricing_manager

logger = setup_logger(__name__)

router = APIRouter()

# Curated fallbacks for providers whose /models endpoint may not be reachable
# (regional gateways, or plans that don't expose model listing). Discovery tries
# the live endpoint first and only falls back to these. Costs are USD per 1K
# tokens (prompt, completion), matching the units used elsewhere in this module.
#
# Sourced from LiteLLM's canonical pricing table. If a model is missing here,
# pricing_manager is still consulted first, so this is a floor, not a ceiling.
MOONSHOT_FALLBACK_MODELS: Dict[str, tuple] = {
    "kimi-k2.7-code": (0.00095, 0.00400),
    "kimi-k2.6": (0.00095, 0.00400),
    "kimi-k2.5": (0.00060, 0.00300),
    "kimi-k2-thinking": (0.00060, 0.00250),
    "kimi-k3": (0.00300, 0.01500),
    "kimi-latest": (0.00200, 0.00500),
}

ZAI_FALLBACK_MODELS: Dict[str, tuple] = {
    # glm-4.7-flash and glm-4.5-flash are listed at $0 upstream. Treat as a
    # promotional tier rather than a guarantee; pricing_manager wins if it
    # knows better.
    "glm-4.7-flash": (0.0, 0.0),
    "glm-4.7": (0.00060, 0.00220),
    "glm-4.6": (0.00060, 0.00220),
    "glm-5": (0.00100, 0.00320),
    "glm-5-code": (0.00120, 0.00500),
    "glm-5.3": (0.00140, 0.00440),
    "glm-5.3-flash": (0.00015, 0.00050),
}

XAI_FALLBACK_MODELS: Dict[str, tuple] = {
    "grok-code-fast": (0.00100, 0.00200),
    "grok-4.3": (0.00125, 0.00250),
    "grok-4.5": (0.00200, 0.00600),
    "grok-4.6": (0.00200, 0.00600),
}

DASHSCOPE_FALLBACK_MODELS: Dict[str, tuple] = {
    # qwen-flash and qwen-plus-latest are listed at $0 upstream, which looks
    # like missing data rather than a real free tier, so they are left out of
    # the fallback. Live discovery will still pick them up if they exist.
    "qwen-turbo": (0.00005, 0.00020),
    "qwen-coder": (0.00030, 0.00150),
    "qwen-plus": (0.00040, 0.00120),
    "qwen-max": (0.00160, 0.00640),
    "qwen3.7-max": (0.00250, 0.00750),
}

# OpenRouter is an aggregator: one key, ~450 models resold from every vendor.
# We therefore treat it as a *gap-filler* rather than a firehose -- see
# RouterCore._discover_openrouter for the selection rule. This fallback list is
# only used when the live /models endpoint is unreachable, which is rare since
# it needs no authentication. Costs are USD per 1K tokens (prompt, completion).
OPENROUTER_FALLBACK_MODELS: Dict[str, tuple] = {
    "meta-llama/llama-4-maverick": (0.00020, 0.00060),
    "nvidia/nemotron-nano-12b-v2": (0.00002, 0.00010),
    "minimax/minimax-m2": (0.00030, 0.00120),
}

# OpenRouter vendor prefixes that map onto a provider we discover first-party.
# When the matching first-party key is configured, those models are skipped so
# the same model does not appear twice with two different prices.
OPENROUTER_VENDOR_TO_SETTING: Dict[str, str] = {
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "google": "gemini_api_key",
    "mistralai": "mistral_api_key",
    "deepseek": "deepseek_api_key",
    "moonshotai": "moonshot_api_key",
    "z-ai": "zai_api_key",
    "x-ai": "xai_api_key",
    "qwen": "dashscope_api_key",
}


def resolve_agent_id(
    request_body_agent_id: Optional[str],
    headers: Any,
    messages: List[Dict] = None,
    prompt: str = None,
) -> str:
    """Resolve agent_id from body, headers, or heuristic prompt scanning"""
    if request_body_agent_id and request_body_agent_id != "default":
        return request_body_agent_id

    # Check for identifying headers
    header_val = None
    for header in ["X-Agent-ID", "X-Client-ID", "User-Agent"]:
        val = headers.get(header)
        if val:
            # If it's not a generic library name, return it immediately
            generic_libs = [
                "openai-",
                "openai/",
                "python-requests",
                "axios",
                "undici",
                "node-fetch",
            ]
            if not any(x in val.lower() for x in generic_libs):
                return val
            header_val = val

    # Heuristic scanning of the system prompt or raw prompt if we only found generic headers
    heuristic_context = ""
    if messages and len(messages) > 0:
        # The system message is usually the first one
        first_msg = messages[0]
        if isinstance(first_msg, dict) and first_msg.get("role") == "system":
            content = first_msg.get("content", "")
            if isinstance(content, list):
                heuristic_context = " ".join(
                    [
                        str(c.get("text", ""))
                        for c in content
                        if isinstance(c, dict) and "text" in c
                    ]
                ).lower()
            else:
                heuristic_context = str(content).lower()
    elif prompt:
        heuristic_context = str(prompt).lower()

    if heuristic_context:
        if "openclaw" in heuristic_context:
            return "OpenClaw"
        if "hermes" in heuristic_context:
            return "Hermes"
        if "aider" in heuristic_context:
            return "Aider"
        if "roo code" in heuristic_context.replace(" ", "").replace("-", ""):
            return "RooCode"

    return header_val if header_val else "default"


# Reality Router API Configuration - Hardcoded per v1.0.0.0 Spec
def get_routing_url() -> str:
    """Get dynamic Reality Routing URL from settings"""
    return get_settings().reality_routing_url


def get_rerouting_url() -> str:
    """Get dynamic Reality Rerouting URL from settings"""
    return get_settings().reality_rerouting_url

# Infrastructure failure detection patterns
INFRA_FAILURE_PATTERNS = [
    "service_unavailable",
    "overloaded",
    "rate_limit",
    "connection error",
    "timeout",
    "503",
    "429",
    "high demand",
]


class ModelMetrics(BaseModel):
    """Model performance metrics"""

    model_id: str
    cost: float  # Cost per million tokens
    time: float  # Average response time in seconds
    probability: float  # Success probability (0-1)
    name: str


class RoutingDecision(BaseModel):
    """Routing decision with expected utility"""

    model_id: str
    expected_utility: float
    cost: float
    time: float
    probability: float
    uncertainty: float = 0.0
    name: str
    reality_check_id: Optional[Union[int, str]] = None
    feedback_required: bool = False
    is_random_exploration: bool = False


class ExpectedUtilityCalculator:
    """Calculator for Expected Utility Theory implementation"""

    def __init__(
        self,
        reward: float = 100.0,
        cost_sensitivity: float = 0.5,
        time_sensitivity: float = 0.5,
    ):
        self.reward = reward
        self.cost_sensitivity = cost_sensitivity
        self.time_sensitivity = time_sensitivity

        if time_sensitivity is None:
            self.time_sensitivity = 1.0 - cost_sensitivity

    def calculate_expected_utility(
        self, cost: float, time: float, probability: float, preference: float = 100.0
    ) -> float:
        preference_penalty = (100.0 - preference) * 10.0
        # Scale cost by 1000.0 to bring it to the same order of magnitude as latency in seconds
        scaled_cost = cost * 1000.0
        return (
            probability * self.reward
            - self.cost_sensitivity * scaled_cost
            - self.time_sensitivity * time
            - preference_penalty
        )


class RouterCore:
    """Main router core implementing Expected Utility Theory"""

    _ENGLISH_CODE_MARKERS = frozenset({
        "the", "and", "for", "with", "this", "that", "from", "have", "are", "you",
        "how", "what", "why", "fix", "add", "update", "test", "code", "error", "return",
        "is", "to", "in", "of", "on", "it", "not", "be", "can", "please", "def",
        "class", "import", "function", "const", "var", "let", "true", "false", "none",
        "null", "print", "select", "where", "file"
    })

    def __init__(self):
        self.models = {}
        self.all_discovered_models = []
        self.all_discovered_models = []
        self.metrics = {}
        self.models_to_probe = []
        self.translated_languages = set(["english"])
        self._language_check_in_flight = False
        settings = get_settings()
        self.utility_calculator = ExpectedUtilityCalculator(
            reward=100.0,
            cost_sensitivity=settings.cost_sensitivity,
            time_sensitivity=settings.time_sensitivity,
        )
        self.adapters = {}
        self.load_balancer = load_balancer
        self.concurrency_limits = {}  # Map of model_id to asyncio.Semaphore
        self._rc_http_client: Optional[httpx.AsyncClient] = None
        self._rc_http_client_loop = None
        self.active_sessions: OrderedDict[str, str] = OrderedDict()
        self._active_session_timestamps: Dict[str, float] = {}
        self._active_session_ttl_seconds: float = 3600.0
        self._active_session_max_entries: int = 1000
        self.trajectory_tracker = TrajectoryTracker()

        init_db()
        self.load_configured_models()

        logger.info("Router core initialized with Expected Utility Theory framework")

    def _get_rc_http_client(self) -> httpx.AsyncClient:
        """Return a pooled httpx.AsyncClient bound to the current running event loop."""
        loop = asyncio.get_running_loop()
        client = getattr(self, "_rc_http_client", None)
        client_loop = getattr(self, "_rc_http_client_loop", None)
        if client is None or client.is_closed or client_loop is not loop:
            client = httpx.AsyncClient(
                http2=False,
                trust_env=False,
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=50,
                    keepalive_expiry=30.0,
                ),
            )
            self._rc_http_client = client
            self._rc_http_client_loop = loop
        return client

    async def close_http_client(self) -> None:
        """Close and reset the pooled RealitySignal HTTP client."""
        client = getattr(self, "_rc_http_client", None)
        self._rc_http_client = None
        self._rc_http_client_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    @asynccontextmanager
    async def _rc_client(self):
        """Yield pooled client in production (and .post mocks); honour class-level AsyncClient patches."""
        if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
            async with httpx.AsyncClient(http2=False, trust_env=False) as client:
                yield client
            return
        yield self._get_rc_http_client()

    def _prune_active_sessions(self, now: Optional[float] = None) -> None:
        sessions = getattr(self, "active_sessions", None)
        if not sessions:
            return
        timestamps = getattr(self, "_active_session_timestamps", None)
        if timestamps is None:
            timestamps = {}
            self._active_session_timestamps = timestamps
        ttl = getattr(self, "_active_session_ttl_seconds", 3600.0)
        now = time.time() if now is None else now
        expired = [sid for sid, ts in list(timestamps.items()) if (now - ts) > ttl]
        for sid in expired:
            sessions.pop(sid, None)
            timestamps.pop(sid, None)
        for sid in list(timestamps.keys()):
            if sid not in sessions:
                timestamps.pop(sid, None)

    def _get_active_session(self, session_id: str) -> Optional[str]:
        sessions = getattr(self, "active_sessions", None)
        if sessions is None:
            return None
        now = time.time()
        self._prune_active_sessions(now)
        if session_id not in sessions:
            return None
        timestamps = getattr(self, "_active_session_timestamps", None)
        if timestamps is None:
            timestamps = {}
            self._active_session_timestamps = timestamps
        timestamps[session_id] = now
        if isinstance(sessions, OrderedDict):
            sessions.move_to_end(session_id)
        return sessions[session_id]

    def _set_active_session(self, session_id: str, model_id: str) -> None:
        sessions = getattr(self, "active_sessions", None)
        if sessions is None:
            sessions = OrderedDict()
            self.active_sessions = sessions
        now = time.time()
        self._prune_active_sessions(now)
        timestamps = getattr(self, "_active_session_timestamps", None)
        if timestamps is None:
            timestamps = {}
            self._active_session_timestamps = timestamps
        sessions[session_id] = model_id
        timestamps[session_id] = now
        if isinstance(sessions, OrderedDict):
            sessions.move_to_end(session_id)
        max_entries = getattr(self, "_active_session_max_entries", 1000)
        while len(sessions) > max_entries:
            if isinstance(sessions, OrderedDict):
                evicted_id, _ = sessions.popitem(last=False)
            else:
                evicted_id = next(iter(sessions))
                sessions.pop(evicted_id, None)
            timestamps.pop(evicted_id, None)

    def _compute_conversation_key(self, request: RoutingRequest) -> str:
        """Stable 32-hex conversation scope key so feedback never crosses users/chats.

        An explicit client session (X-Session-ID / X-Conversation-ID surfaced via
        session_hint) is hashed alone. Otherwise the key mixes scope, a hash of
        the authorization header, user/session hint, agent_id and the first
        system/user texts. Raw tokens are never stored.
        """
        try:
            settings = get_settings()
            routing_url = getattr(settings, "reality_routing_url", None)
            rerouting_url = getattr(settings, "reality_rerouting_url", None)
            snap_url = getattr(settings, "snap_url", None)
            ladder_url = getattr(settings, "ladder_url", None)
            scope = "|".join(
                str(u) for u in (routing_url, rerouting_url, snap_url, ladder_url) if u
            )
        except Exception:
            scope = "reality-router"
        messages = (request.parameters or {}).get("messages") or []
        first_system = ""
        first_user = ""
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    str(b.get("text", "")) for b in content if isinstance(b, dict) and "text" in b
                )
            role = msg.get("role")
            if role == "system" and not first_system:
                first_system = str(content)[:200].strip()
            elif role == "user" and not first_user:
                first_user = str(content)[:200].strip()
            if first_system and first_user:
                break

        auth_hash = ""
        if request.authorization:
            auth_hash = hashlib.sha256(
                request.authorization.encode("utf-8")
            ).hexdigest()[:16]

        explicit_session = getattr(request, "session_hint", None)
        parts = [scope, auth_hash, explicit_session or "", request.agent_id or "default",
                 first_system, first_user]
        joined = "\x1f".join(str(p) for p in parts)
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _compute_response_fingerprint(response: Any) -> Optional[str]:
        """32-hex fingerprint of an assistant turn's normalized text + tool calls."""
        if not isinstance(response, dict):
            return None
        text = (response.get("text") or "").strip()
        tool_calls = []
        for tc in response.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            tc_id = str(tc.get("id") or "")
            if "__thought__" in tc_id:
                tc_id = tc_id.split("__thought__")[0]
            fn = tc.get("function") or {}
            fn_name = fn.get("name") if isinstance(fn, dict) else None
            tool_calls.append((tc_id, fn_name))
        if not text and not tool_calls:
            return None
        normalized = json.dumps(
            {"text": text, "tool_calls": [list(t) for t in tool_calls]},
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _extract_prev_turn_fingerprint(request: RoutingRequest) -> Optional[str]:
        """Fingerprint of the last assistant message already in the request, if any."""
        messages = (request.parameters or {}).get("messages") or []
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = "".join(
                        str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"
                    )
                return RouterCore._compute_response_fingerprint(
                    {"text": str(content or ""), "tool_calls": msg.get("tool_calls") or []}
                )
        return None

    def _find_previous_log(
        self, db: Session, agent_id: str, conversation_key: str, prev_turn_fingerprint: Optional[str]
    ) -> Optional[RoutingLog]:
        """Locate the unrated successful log the sentiment/observation belongs to.

        Lookup order: (conversation_key, fingerprint), then conversation_key,
        then a unique (agent_id, fingerprint) match. Never falls back to bare
        agent_id, which would misattribute feedback across users/chats.
        """
        def _base_query(db):
            return (
                db.query(RoutingLog)
                .filter(RoutingLog.success.is_(True))
                .filter(RoutingLog.user_sentiment.is_(None))
            )

        if conversation_key:
            if prev_turn_fingerprint:
                match = (
                    _base_query(db)
                    .filter(RoutingLog.conversation_key == conversation_key)
                    .filter(RoutingLog.turn_fingerprint == prev_turn_fingerprint)
                    .order_by(RoutingLog.timestamp.desc())
                    .first()
                )
                if match:
                    return match
            match = (
                _base_query(db)
                .filter(RoutingLog.conversation_key == conversation_key)
                .order_by(RoutingLog.timestamp.desc())
                .first()
            )
            if match:
                return match
        if prev_turn_fingerprint:
            matches = (
                _base_query(db)
                .filter(RoutingLog.agent_id == agent_id)
                .filter(RoutingLog.turn_fingerprint == prev_turn_fingerprint)
                .order_by(RoutingLog.timestamp.desc())
                .all()
            )
            if len(matches) == 1:
                return matches[0]
        return None

    def _discover_openai_compatible(
        self,
        *,
        settings,
        provider: str,
        models_url: str,
        api_key: str,
        keep_tokens: tuple,
        fallback_models: Dict[str, tuple],
        default_cost: tuple,
    ):
        """Discover and register models from one OpenAI-protocol provider.

        Shared by the Moonshot / Z.ai / xAI / DashScope blocks below. The
        providers above them predate this helper and still inline the same
        logic; they can be migrated separately.

        Model ids are registered as ``{provider}/{raw_id}``, which is what
        LiteLLM expects for routing. Only ids containing one of ``keep_tokens``
        are kept, so a provider that also resells other vendors' models does
        not duplicate entries we already discover first-party.

        If the live ``/models`` endpoint is unreachable, ``fallback_models``
        supplies the ids instead. ``pricing_manager`` is always consulted
        first; ``fallback_models`` and ``default_cost`` are only a floor, in
        USD per 1K tokens.
        """
        raw_ids = []
        try:
            resp = httpx.get(
                models_url,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=3,
            )
            if resp.status_code == 200:
                raw_ids = [
                    m.get("id") for m in resp.json().get("data", []) if m.get("id")
                ]
        except Exception as e:
            logger.info(f"{provider}: live discovery unavailable ({e})")

        if not raw_ids:
            raw_ids = list(fallback_models)
            logger.info(
                f"{provider}: using curated fallback list ({len(raw_ids)} models)"
            )

        for raw in raw_ids:
            low = raw.lower()
            if not any(tok in low for tok in keep_tokens):
                continue
            name = f"{provider}/{raw}"

            if not any(d.get("id") == name for d in self.all_discovered_models):
                self.all_discovered_models.append(
                    {
                        "id": name,
                        "name": name,
                        "provider": provider,
                        "enabled": (settings.is_model_enabled(name) if hasattr(settings, "is_model_enabled") else (name not in getattr(settings, "disabled_models", []))),
                    }
                )

            if name in self.models or not (settings.is_model_enabled(name) if hasattr(settings, "is_model_enabled") else (name not in getattr(settings, "disabled_models", []))):
                continue
            if name not in self.adapters:
                from src.adapters.litellm_adapter import LiteLLMAdapter

                self.adapters[name] = LiteLLMAdapter(model_name=name, api_key=api_key)

            (
                p_cost,
                c_cost,
                supports_function_calling,
                max_input_tokens,
                max_tokens,
            ) = pricing_manager.get_model_pricing(name)
            if p_cost is None or c_cost is None:
                fb_p, fb_c = fallback_models.get(raw, default_cost)
                p_cost = p_cost if p_cost is not None else fb_p
                c_cost = c_cost if c_cost is not None else fb_c
            supports_function_calling = True
            cost = (p_cost + c_cost) / 2
            self.add_model(
                name,
                name,
                cost,
                0.6,
                0.88,
                None,
                p_cost,
                c_cost,
                supports_function_calling,
                max_input_tokens,
                max_tokens,
            )
            self.load_balancer.add_model(name, name, 1.0)

    def _discover_openrouter(self, *, settings, api_key: str):
        """Register OpenRouter models, filling gaps rather than duplicating.

        OpenRouter resells ~450 models from every major vendor behind one key.
        Registering all of them would bury the models you actually chose, and
        would price the same model twice when you also hold a direct key. So by
        default we keep only what you cannot already reach first-party:

        * vendors whose own key is configured are skipped (``openai/*`` is
          dropped when ``OPENAI_API_KEY`` is set, and so on);
        * anything priced at $0 is skipped -- the ``:free`` variants, and the
          unlabelled stealth/preview models that are also $0. Zero cost wins
          every routing decision outright, and these are rate limited hard
          enough that winning is exactly what you do not want. This is a
          default, not a ban: naming a model in ``OPENROUTER_MODELS`` is an
          explicit choice and overrides it, and ``OPENROUTER_ALLOW_FREE=true``
          lifts it for the default and ``all`` modes too;
        * models that cannot emit text, or cannot call tools, are skipped;
        * at most ``OPENROUTER_MAX_PER_VENDOR`` models per vendor (default 2),
          newest first, so one prolific vendor cannot flood the pool. Without
          this the default still lands around 250 models.

        ``OPENROUTER_MODELS`` overrides all of that: a comma-separated list of
        substrings keeps only matching ids, and the single value ``all`` keeps
        everything except the $0 and non-text exclusions above.

        Unlike the other providers, pricing is taken from OpenRouter's own
        response rather than a curated table, so costs are exact and stay
        current. ``pricing_manager`` is still consulted first.
        """
        raw: List[Dict[str, Any]] = []
        try:
            resp = httpx.get(
                "https://openrouter.ai/api/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=5,
            )
            if resp.status_code == 200:
                raw = [m for m in resp.json().get("data", []) if m.get("id")]
        except Exception as e:
            logger.info(f"openrouter: live discovery unavailable ({e})")

        allowlist = (getattr(settings, "openrouter_models", "") or "").strip()
        keep_all = allowlist.lower() == "all"
        wanted = (
            []
            if keep_all
            else [t.strip().lower() for t in allowlist.split(",") if t.strip()]
        )

        # Newest first, so a per-vendor cap keeps the current generation.
        raw.sort(key=lambda m: m.get("created") or 0, reverse=True)

        try:
            per_vendor_cap = int(
                getattr(settings, "openrouter_max_per_vendor", 2) or 2
            )
        except (TypeError, ValueError):
            per_vendor_cap = 2

        allow_free = str(
            getattr(settings, "openrouter_allow_free", "") or ""
        ).strip().lower() in ("1", "true", "yes", "on")

        selected: List[Dict[str, Any]] = []
        per_vendor: Dict[str, int] = {}
        for m in raw:
            mid = m["id"]
            low = mid.lower()
            # OpenRouter also publishes a "~vendor" alias namespace whose ids
            # point at that vendor's current model (~openai/gpt-sol-latest).
            # Strip the tilde so the dedupe map and the per-vendor cap treat
            # it as the vendor it is, rather than as a vendor of its own.
            vendor = mid.split("/", 1)[0].lower().lstrip("~")

            # $0 covers both the ":free" variants and the unlabelled stealth
            # models; see the docstring for why free is a hazard here. Naming a
            # model in OPENROUTER_MODELS is an explicit choice, so it overrides
            # this -- as does OPENROUTER_ALLOW_FREE for the broader modes.
            price = m.get("pricing") or {}
            try:
                is_free = float(price.get("prompt") or 0) <= 0
            except (TypeError, ValueError):
                is_free = True
            if is_free and not (wanted or allow_free):
                continue

            # OpenRouter's ":batch" ids are asynchronous endpoints with a long
            # turnaround, priced below the synchronous model of the same name.
            # EU ranks on cost, so left in the pool they outrank the model you
            # actually wanted and an interactive request lands in a batch queue.
            # Same shape as the $0 rule: asking for one by name overrides it.
            if low.endswith(":batch") and not any("batch" in tok for tok in wanted):
                continue

            arch = m.get("architecture") or {}
            if arch.get("output_modalities") and "text" not in arch["output_modalities"]:
                continue

            if wanted:
                if not any(tok in low for tok in wanted):
                    continue
            elif not keep_all:
                # Default: gap-filler. Skip vendors we already reach directly,
                # and skip anything that cannot call tools -- an agent pool
                # full of chat-only models is not useful.
                setting_name = OPENROUTER_VENDOR_TO_SETTING.get(vendor)
                if setting_name:
                    own_key = getattr(settings, setting_name, None)
                    if own_key and own_key != "dummy":
                        continue
                if "tools" not in (m.get("supported_parameters") or []):
                    continue
                if per_vendor.get(vendor, 0) >= per_vendor_cap:
                    continue
                per_vendor[vendor] = per_vendor.get(vendor, 0) + 1

            selected.append(m)

        if not raw:
            selected = [
                {"id": k, "_fallback": True} for k in OPENROUTER_FALLBACK_MODELS
            ]
            logger.info(
                f"openrouter: using curated fallback list ({len(selected)} models)"
            )

        logger.info(
            f"openrouter: registering {len(selected)} of {len(raw) or 'n/a'} models"
            + (f" (allowlist: {allowlist})" if allowlist else " (gap-filler default)")
        )

        for m in selected:
            raw_id = m["id"]
            name = f"openrouter/{raw_id}"

            if not any(d.get("id") == name for d in self.all_discovered_models):
                self.all_discovered_models.append(
                    {
                        "id": name,
                        "name": name,
                        "provider": "openrouter",
                        "enabled": (settings.is_model_enabled(name) if hasattr(settings, "is_model_enabled") else (name not in getattr(settings, "disabled_models", []))),
                    }
                )

            if name in self.models or not (settings.is_model_enabled(name) if hasattr(settings, "is_model_enabled") else (name not in getattr(settings, "disabled_models", []))):
                continue
            if name not in self.adapters:
                from src.adapters.litellm_adapter import LiteLLMAdapter

                self.adapters[name] = LiteLLMAdapter(model_name=name, api_key=api_key)

            (
                p_cost,
                c_cost,
                supports_function_calling,
                max_input_tokens,
                max_tokens,
            ) = pricing_manager.get_model_pricing(name)

            if p_cost is None or c_cost is None:
                # OpenRouter quotes USD per token; the rest of this module works
                # in USD per 1K tokens.
                live = m.get("pricing") or {}
                try:
                    fb_p = float(live.get("prompt")) * 1000
                    fb_c = float(live.get("completion")) * 1000
                except (TypeError, ValueError):
                    fb_p, fb_c = OPENROUTER_FALLBACK_MODELS.get(
                        raw_id, (0.00050, 0.00150)
                    )
                p_cost = p_cost if p_cost is not None else fb_p
                c_cost = c_cost if c_cost is not None else fb_c

            if max_input_tokens is None:
                max_input_tokens = m.get("context_length")

            supports_function_calling = "tools" in (
                m.get("supported_parameters") or ["tools"]
            )
            cost = (p_cost + c_cost) / 2
            self.add_model(
                name,
                name,
                cost,
                0.6,
                0.88,
                None,
                p_cost,
                c_cost,
                supports_function_calling,
                max_input_tokens,
                max_tokens,
            )
            self.load_balancer.add_model(name, name, 1.0)

    def _discover_lm_studio(self, *, settings, base_url: str, api_key: str):
        """Register models served by a local LM Studio instance.

        LM Studio speaks the OpenAI protocol on ``http://localhost:1234/v1`` by
        default, so this mirrors the Ollama path: route through LiteLLM's
        ``openai/`` prefix with an explicit ``base_url``, and treat the models
        as free, because locally served tokens cost nothing per request.

        Ids are registered as ``lmstudio/{raw}`` so that loading the same GGUF
        in both LM Studio and Ollama does not collide in the model table.
        """
        base = base_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"

        raw_ids: List[str] = []
        try:
            resp = httpx.get(
                f"{base}/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=3,
            )
            if resp.status_code == 200:
                raw_ids = [
                    m.get("id") for m in resp.json().get("data", []) if m.get("id")
                ]
        except Exception as e:
            logger.info(f"lmstudio: no instance reachable at {base} ({e})")
            return

        logger.info(f"lmstudio: found {len(raw_ids)} models at {base}")

        for raw in raw_ids:
            name = f"lmstudio/{raw}"

            if not any(d.get("id") == name for d in self.all_discovered_models):
                self.all_discovered_models.append(
                    {
                        "id": name,
                        "name": name,
                        "provider": "lmstudio",
                        "enabled": (settings.is_model_enabled(name) if hasattr(settings, "is_model_enabled") else (name not in getattr(settings, "disabled_models", []))),
                    }
                )

            if name in self.models or not (settings.is_model_enabled(name) if hasattr(settings, "is_model_enabled") else (name not in getattr(settings, "disabled_models", []))):
                continue
            if name not in self.adapters:
                from src.adapters.litellm_adapter import LiteLLMAdapter

                self.adapters[name] = LiteLLMAdapter(
                    model_name=f"openai/{raw}",
                    api_key=api_key,
                    base_url=base,
                )

            (
                p_cost,
                c_cost,
                supports_function_calling,
                max_input_tokens,
                max_tokens,
            ) = pricing_manager.get_model_pricing(name)
            # Local inference is free at the margin, which is the same treatment
            # Ollama gets above.
            p_cost = p_cost if p_cost is not None else 0.0
            c_cost = c_cost if c_cost is not None else 0.0
            supports_function_calling = True
            cost = (p_cost + c_cost) / 2
            self.add_model(
                name,
                name,
                cost,
                1.0,
                0.8,
                None,
                p_cost,
                c_cost,
                supports_function_calling,
                max_input_tokens,
                max_tokens,
            )
            self.load_balancer.add_model(name, name, 1.0)

    def load_configured_models(self):
        """Load models from configuration and dynamically discover them"""
        self.all_discovered_models = []
        self.models = {}
        self.load_balancer.models = {}
        try:
            settings = get_settings()

            # Load static user models if any
            config_models = load_models_from_config()
            for model_id, model_info in config_models.items():
                self.all_discovered_models.append(
                    {
                        "id": model_id,
                        "name": model_info.get("name", model_id),
                        "provider": "config",
                        "enabled": settings.is_model_enabled(model_id),
                    }
                )
                if not settings.is_model_enabled(model_id):
                    continue
                (
                    p_cost,
                    c_cost,
                    supports_function_calling,
                    max_input_tokens,
                    max_tokens,
                ) = pricing_manager.get_model_pricing(model_id)
                self.add_model(
                    model_id=model_id,
                    model_name=model_info.get("name", model_id),
                    cost=model_info.get(
                        "cost", (p_cost + c_cost) / 2 if (p_cost is not None and c_cost is not None) else 0.0
                    ),
                    time=model_info.get("time", 1.0),
                    probability=model_info.get("probability", 0.8),
                    concurrency_limit=model_info.get("concurrency_limit")
                    or model_info.get("thread_limit"),
                    prompt_cost=(
                        model_info.get("prompt_cost")
                        if model_info.get("prompt_cost") is not None
                        else p_cost
                    ),
                    completion_cost=(
                        model_info.get("completion_cost")
                        if model_info.get("completion_cost") is not None
                        else c_cost
                    ),
                    supports_function_calling=supports_function_calling,
                    max_input_tokens=model_info.get("max_input_tokens")
                    or max_input_tokens,
                    max_tokens=model_info.get("max_tokens") or max_tokens,
                )
                self.load_balancer.add_model(
                    model_id, model_info.get("name", model_id), 1.0
                )
                base_url = model_info.get("base_url", "")

                from src.adapters.litellm_adapter import LiteLLMAdapter

                model_name_for_adapter = model_info.get("model", model_id)

                if "gemini" in model_id.lower() or "generativelanguage" in base_url:
                    if model_name_for_adapter.startswith("models/"):
                        model_name_for_adapter = model_name_for_adapter[7:]
                    if model_name_for_adapter.startswith("gemini/"):
                        model_name_for_adapter = model_name_for_adapter[7:]
                    if not model_name_for_adapter.startswith("openai/"):
                        model_name_for_adapter = f"openai/{model_name_for_adapter}"
                    if not base_url:
                        base_url = (
                            "https://generativelanguage.googleapis.com/v1beta/openai/"
                        )
                elif (
                    "11434" in base_url
                    or "localhost" in base_url
                    or "127.0.0.1" in base_url
                ):
                    if not model_name_for_adapter.startswith("openai/"):
                        model_name_for_adapter = f"openai/{model_name_for_adapter}"

                self.adapters[model_id] = LiteLLMAdapter(
                    model_name=model_name_for_adapter,
                    api_key=model_info.get("api_key"),
                    base_url=base_url if base_url else None,
                )

            # Auto-Discover Dynamic Models
            if not settings.enable_auto_discovery:
                logger.info("Auto-discovery is disabled.")
                return

            logger.info("Auto-discovering models from configured providers...")

            sentiment_model_id = settings.sentiment_model_id

            # 1. Custom/Local Models (Ollama or Generic)
            custom_url = settings.custom_llm_base_url
            custom_key = settings.custom_llm_api_key or "dummy"
            if custom_url:
                try:
                    if "11434" in custom_url:  # Ollama
                        ollama_url = (
                            custom_url.replace("/v1", "/api/tags")
                            if custom_url.endswith("/v1")
                            else f"{custom_url}/api/tags"
                        )
                        resp = httpx.get(ollama_url, timeout=3)
                        if resp.status_code == 200:
                            ollama_models = resp.json().get("models", [])
                            logger.info(
                                f"Ollama discovery: found {len(ollama_models)} models"
                            )
                            for m in ollama_models:
                                name = m.get("name")
                                if name and not any(
                                    d.get("id") == name
                                    for d in self.all_discovered_models
                                ):
                                    self.all_discovered_models.append(
                                        {
                                            "id": name,
                                            "name": name,
                                            "provider": "ollama",
                                            "enabled": settings.is_model_enabled(name),
                                        }
                                    )
                                if (
                                    name
                                    and name not in self.models
                                    and (
                                        settings.is_model_enabled(name)
                                        or name == sentiment_model_id
                                    )
                                ):
                                    base = (
                                        custom_url
                                        if custom_url.endswith("/v1")
                                        else f"{custom_url}/v1"
                                    )
                                    from src.adapters.litellm_adapter import (
                                        LiteLLMAdapter,
                                    )

                                    self.adapters[name] = LiteLLMAdapter(
                                        model_name=f"openai/{name}",
                                        api_key=custom_key,
                                        base_url=base,
                                    )
                                    if not settings.is_model_enabled(name):
                                        continue
                                    (
                                        p_cost,
                                        c_cost,
                                        supports_function_calling,
                                        max_input_tokens,
                                        max_tokens,
                                    ) = pricing_manager.get_model_pricing(name)
                                    if p_cost is None or c_cost is None:
                                        p_cost = p_cost if p_cost is not None else 0.0
                                        c_cost = c_cost if c_cost is not None else 0.0
                                    supports_function_calling = True
                                    cost = (p_cost + c_cost) / 2
                                    self.add_model(
                                        name,
                                        name,
                                        cost,
                                        1.0,
                                        0.8,
                                        None,
                                        p_cost,
                                        c_cost,
                                        supports_function_calling,
                                        max_input_tokens,
                                        max_tokens,
                                    )
                                    self.load_balancer.add_model(name, name, 1.0)
                    else:
                        resp = httpx.get(
                            f"{custom_url}/models",
                            headers={"Authorization": f"Bearer {custom_key}"},
                            timeout=3,
                        )
                        if resp.status_code == 200:
                            for m in resp.json().get("data", []):
                                name = m.get("id")
                                if name and not any(
                                    d.get("id") == name
                                    for d in self.all_discovered_models
                                ):
                                    self.all_discovered_models.append(
                                        {
                                            "id": name,
                                            "name": name,
                                            "provider": "custom",
                                            "enabled": settings.is_model_enabled(name),
                                        }
                                    )
                                if (
                                    name
                                    and name not in self.models
                                    and (
                                        settings.is_model_enabled(name)
                                        or name == sentiment_model_id
                                    )
                                ):
                                    if name not in self.adapters:
                                        base = (
                                            custom_url
                                            if custom_url.endswith("/v1")
                                            else f"{custom_url}/v1"
                                        )
                                        from src.adapters.litellm_adapter import (
                                            LiteLLMAdapter,
                                        )

                                        self.adapters[name] = LiteLLMAdapter(
                                            model_name=f"openai/{name}",
                                            api_key=custom_key,
                                            base_url=base,
                                        )
                                    if not settings.is_model_enabled(name):
                                        continue
                                    (
                                        p_cost,
                                        c_cost,
                                        supports_function_calling,
                                        max_input_tokens,
                                        max_tokens,
                                    ) = pricing_manager.get_model_pricing(name)
                                    if p_cost is None or c_cost is None:
                                        p_cost = p_cost if p_cost is not None else 0.001
                                        c_cost = c_cost if c_cost is not None else 0.001
                                    supports_function_calling = True
                                    cost = (p_cost + c_cost) / 2
                                    self.add_model(
                                        name,
                                        name,
                                        cost,
                                        1.0,
                                        0.8,
                                        None,
                                        p_cost,
                                        c_cost,
                                        supports_function_calling,
                                        max_input_tokens,
                                        max_tokens,
                                    )
                                    self.load_balancer.add_model(name, name, 1.0)
                except Exception as e:
                    logger.warning(
                        f"Auto-discovery failed for custom URL {custom_url}: {e}"
                    )

            # 2. OpenAI
            openai_key = settings.openai_api_key
            if openai_key and openai_key != "dummy":
                try:
                    resp = httpx.get(
                        "https://api.openai.com/v1/models",
                        headers={"Authorization": f"Bearer {openai_key}"},
                        timeout=3,
                    )
                    if resp.status_code == 200:
                        for m in resp.json().get("data", []):
                            name = m.get("id")
                            if name and (
                                "gpt" in name
                                or "o1" in name
                                or name == sentiment_model_id
                            ):
                                if name and not any(
                                    d.get("id") == name
                                    for d in self.all_discovered_models
                                ):
                                    self.all_discovered_models.append(
                                        {
                                            "id": name,
                                            "name": name,
                                            "provider": "openai",
                                            "enabled": settings.is_model_enabled(name),
                                        }
                                    )
                                if name not in self.models and (
                                    settings.is_model_enabled(name)
                                    or name == sentiment_model_id
                                ):
                                    if name not in self.adapters:
                                        from src.adapters.litellm_adapter import (
                                            LiteLLMAdapter,
                                        )

                                        self.adapters[name] = LiteLLMAdapter(
                                            model_name=name, api_key=openai_key
                                        )
                                    if not settings.is_model_enabled(name):
                                        continue
                                    (
                                        p_cost,
                                        c_cost,
                                        supports_function_calling,
                                        max_input_tokens,
                                        max_tokens,
                                    ) = pricing_manager.get_model_pricing(name)
                                    if p_cost is None or c_cost is None:
                                        if "gpt-4o-mini" in name:
                                            p_cost = p_cost if p_cost is not None else 0.00015
                                            c_cost = c_cost if c_cost is not None else 0.0006
                                        elif "gpt-4o" in name:
                                            p_cost = p_cost if p_cost is not None else 0.0025
                                            c_cost = c_cost if c_cost is not None else 0.005
                                        elif "gpt-4" in name:
                                            p_cost = p_cost if p_cost is not None else 0.03
                                            c_cost = c_cost if c_cost is not None else 0.06
                                        elif "gpt-3.5" in name:
                                            p_cost = p_cost if p_cost is not None else 0.0005
                                            c_cost = c_cost if c_cost is not None else 0.0015
                                        else:
                                            p_cost = p_cost if p_cost is not None else 0.002
                                            c_cost = c_cost if c_cost is not None else 0.002
                                    supports_function_calling = True
                                    cost = (p_cost + c_cost) / 2
                                    self.add_model(
                                        name,
                                        name,
                                        cost,
                                        0.5,
                                        0.9,
                                        None,
                                        p_cost,
                                        c_cost,
                                        supports_function_calling,
                                        max_input_tokens,
                                        max_tokens,
                                    )
                                    self.load_balancer.add_model(name, name, 1.0)
                    else:
                        logger.warning(
                            f"OpenAI discovery returned status {resp.status_code}: {resp.text}"
                        )
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for OpenAI: {e}")
                    if hasattr(e, "response") and e.response:
                        logger.warning(f"OpenAI error response: {e.response.text}")

            # 3. Anthropic
            anthropic_key = settings.anthropic_api_key
            if anthropic_key and anthropic_key != "dummy":
                try:
                    resp = httpx.get(
                        "https://api.anthropic.com/v1/models",
                        headers={
                            "x-api-key": anthropic_key,
                            "anthropic-version": "2023-06-01",
                        },
                        timeout=5,
                    )
                    if resp.status_code == 200:
                        for m in resp.json().get("data", []):
                            name = m.get("id")
                            if name and not any(
                                d.get("id") == name for d in self.all_discovered_models
                            ):
                                self.all_discovered_models.append(
                                    {
                                        "id": name,
                                        "name": name,
                                        "provider": "anthropic",
                                        "enabled": settings.is_model_enabled(name),
                                    }
                                )
                            if name not in self.models and (
                                settings.is_model_enabled(name)
                                or name == sentiment_model_id
                            ):
                                if name not in self.adapters:
                                    from src.adapters.litellm_adapter import (
                                        LiteLLMAdapter,
                                    )

                                    self.adapters[name] = LiteLLMAdapter(
                                        model_name=f"anthropic/{name}",
                                        api_key=anthropic_key,
                                    )
                                if not settings.is_model_enabled(name):
                                    continue
                                (
                                    p_cost,
                                    c_cost,
                                    supports_function_calling,
                                    max_input_tokens,
                                    max_tokens,
                                ) = pricing_manager.get_model_pricing(name)
                                if p_cost is None or c_cost is None:
                                    if "sonnet" in name:
                                        p_cost = p_cost if p_cost is not None else 0.003
                                        c_cost = c_cost if c_cost is not None else 0.015
                                    elif "opus" in name:
                                        p_cost = p_cost if p_cost is not None else 0.015
                                        c_cost = c_cost if c_cost is not None else 0.075
                                    else:
                                        p_cost = p_cost if p_cost is not None else 0.00025
                                        c_cost = c_cost if c_cost is not None else 0.00125
                                supports_function_calling = True
                                cost = (p_cost + c_cost) / 2
                                self.add_model(
                                    name,
                                    name,
                                    cost,
                                    1.2,
                                    0.95,
                                    None,
                                    p_cost,
                                    c_cost,
                                    supports_function_calling,
                                    max_input_tokens,
                                    max_tokens,
                                )
                                self.load_balancer.add_model(name, name, 1.0)
                    else:
                        logger.warning(
                            f"Anthropic discovery returned status {resp.status_code}: {resp.text}"
                        )
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for Anthropic: {e}")

            # 4. Mistral
            mistral_key = settings.mistral_api_key
            if mistral_key and mistral_key != "dummy":
                try:
                    resp = httpx.get(
                        "https://api.mistral.ai/v1/models",
                        headers={"Authorization": f"Bearer {mistral_key}"},
                        timeout=3,
                    )
                    if resp.status_code == 200:
                        for m in resp.json().get("data", []):
                            name = m.get("id")
                            if name and not any(
                                d.get("id") == name for d in self.all_discovered_models
                            ):
                                self.all_discovered_models.append(
                                    {
                                        "id": name,
                                        "name": name,
                                        "provider": "mistral",
                                        "enabled": settings.is_model_enabled(name),
                                    }
                                )
                            if name not in self.models and (
                                settings.is_model_enabled(name)
                                or name == sentiment_model_id
                            ):
                                if name not in self.adapters:
                                    from src.adapters.litellm_adapter import (
                                        LiteLLMAdapter,
                                    )

                                    self.adapters[name] = LiteLLMAdapter(
                                        model_name=f"mistral/{name}",
                                        api_key=mistral_key,
                                    )
                                if not settings.is_model_enabled(name):
                                    continue
                                (
                                    p_cost,
                                    c_cost,
                                    supports_function_calling,
                                    max_input_tokens,
                                    max_tokens,
                                ) = pricing_manager.get_model_pricing(name)
                                if p_cost is None or c_cost is None:
                                    if "large" in name:
                                        p_cost = p_cost if p_cost is not None else 0.002
                                        c_cost = c_cost if c_cost is not None else 0.006
                                    else:
                                        p_cost = p_cost if p_cost is not None else 0.0001
                                        c_cost = c_cost if c_cost is not None else 0.0003
                                supports_function_calling = True
                                cost = (p_cost + c_cost) / 2
                                self.add_model(
                                    name,
                                    name,
                                    cost,
                                    0.8,
                                    0.85,
                                    None,
                                    p_cost,
                                    c_cost,
                                    supports_function_calling,
                                    max_input_tokens,
                                    max_tokens,
                                )
                                self.load_balancer.add_model(name, name, 1.0)
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for Mistral: {e}")

            # 5. Gemini
            gemini_key = settings.gemini_api_key
            if gemini_key and gemini_key != "dummy":
                gemini_discovered = []
                # A. Compat API
                try:
                    resp1 = httpx.get(
                        "https://generativelanguage.googleapis.com/v1beta/openai/models",
                        headers={"Authorization": f"Bearer {gemini_key}"},
                        timeout=3,
                    )
                    if resp1.status_code == 200:
                        for m in resp1.json().get("data", []):
                            name = m.get("id")
                            if name and name.startswith("models/"):
                                name = name[7:]
                            if (
                                name
                                and ("gemini" in name or "gemma" in name)
                                and "embedding" not in name
                            ):
                                if name not in gemini_discovered:
                                    gemini_discovered.append(name)
                except Exception as e:
                    logger.warning(f"Gemini Compat discovery failed: {e}")

                # B. Native API
                try:
                    resp2 = httpx.get(
                        f"https://generativelanguage.googleapis.com/v1beta/models?key={gemini_key}",
                        timeout=3,
                    )
                    if resp2.status_code == 200:
                        for m in resp2.json().get("models", []):
                            name = m.get("name")
                            if name and name.startswith("models/"):
                                name = name[7:]
                            if (
                                name
                                and ("gemini" in name or "gemma" in name)
                                and "embedding" not in name
                            ):
                                if name not in gemini_discovered:
                                    gemini_discovered.append(name)
                except Exception as e:
                    logger.warning(f"Gemini Native discovery failed: {e}")

                try:
                    for name in gemini_discovered:
                        if name and not any(
                            d.get("id") == name for d in self.all_discovered_models
                        ):
                            self.all_discovered_models.append(
                                {
                                    "id": name,
                                    "name": name,
                                    "provider": "gemini",
                                    "enabled": settings.is_model_enabled(name),
                                }
                            )
                        if name not in self.models and (
                            settings.is_model_enabled(name)
                            or name == sentiment_model_id
                        ):
                            if name not in self.adapters:
                                from src.adapters.litellm_adapter import LiteLLMAdapter

                                self.adapters[name] = LiteLLMAdapter(
                                    model_name=f"openai/{name}",
                                    api_key=gemini_key,
                                    base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                                )
                            if not settings.is_model_enabled(name):
                                continue
                            (
                                p_cost,
                                c_cost,
                                supports_function_calling,
                                max_input_tokens,
                                max_tokens,
                            ) = pricing_manager.get_model_pricing(name)
                            if p_cost is None or c_cost is None:
                                if "flash" in name:
                                    p_cost = p_cost if p_cost is not None else 0.000075
                                    c_cost = c_cost if c_cost is not None else 0.0003
                                elif "pro" in name:
                                    p_cost = p_cost if p_cost is not None else 0.00125
                                    c_cost = c_cost if c_cost is not None else 0.005
                                else:
                                    p_cost = p_cost if p_cost is not None else 0.00035
                                    c_cost = c_cost if c_cost is not None else 0.00035
                            supports_function_calling = True
                            cost = (p_cost + c_cost) / 2
                            self.add_model(
                                name,
                                name,
                                cost,
                                0.4,
                                0.88,
                                None,
                                p_cost,
                                c_cost,
                                supports_function_calling,
                                max_input_tokens,
                                max_tokens,
                            )
                            self.load_balancer.add_model(name, name, 1.0)
                except Exception as e:
                    logger.warning(f"Gemini model registration failed: {e}")

            # 6. DeepSeek
            deepseek_key = settings.deepseek_api_key
            if deepseek_key and deepseek_key != "dummy":
                try:
                    resp = httpx.get(
                        "https://api.deepseek.com/v1/models",
                        headers={"Authorization": f"Bearer {deepseek_key}"},
                        timeout=3,
                    )
                    if resp.status_code == 200:
                        for m in resp.json().get("data", []):
                            raw = m.get("id")
                            if not raw or "deepseek" not in raw.lower():
                                continue
                            name = f"deepseek/{raw}"

                            # Add to discovered models list
                            if not any(
                                d.get("id") == name for d in self.all_discovered_models
                            ):
                                self.all_discovered_models.append(
                                    {
                                        "id": name,
                                        "name": name,
                                        "provider": "deepseek",
                                        "enabled": settings.is_model_enabled(name),
                                    }
                                )

                            if name in self.models or not settings.is_model_enabled(name):
                                continue
                            if name not in self.adapters:
                                from src.adapters.litellm_adapter import LiteLLMAdapter

                                self.adapters[name] = LiteLLMAdapter(
                                    model_name=name, api_key=deepseek_key
                                )
                            (
                                p_cost,
                                c_cost,
                                supports_function_calling,
                                max_input_tokens,
                                max_tokens,
                            ) = pricing_manager.get_model_pricing(name)
                            if p_cost is None or c_cost is None:
                                low = raw.lower()
                                if "reasoner" in low or "r1" in low:
                                    p_cost = p_cost if p_cost is not None else 0.00055
                                    c_cost = c_cost if c_cost is not None else 0.00219
                                elif "coder" in low:
                                    p_cost = p_cost if p_cost is not None else 0.00014
                                    c_cost = c_cost if c_cost is not None else 0.00028
                                else:
                                    p_cost = p_cost if p_cost is not None else 0.00028
                                    c_cost = c_cost if c_cost is not None else 0.00042
                            supports_function_calling = True
                            cost = (p_cost + c_cost) / 2
                            self.add_model(
                                name,
                                name,
                                cost,
                                0.6,
                                0.88,
                                None,
                                p_cost,
                                c_cost,
                                supports_function_calling,
                                max_input_tokens,
                                max_tokens,
                            )
                            self.load_balancer.add_model(name, name, 1.0)
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for DeepSeek: {e}")

            # 7. Moonshot (Kimi) / 8. Z.ai (GLM) / 9. xAI (Grok) /
            # 10. Alibaba Qwen (DashScope)
            #
            # All four are OpenAI-protocol compatible and routed natively by
            # LiteLLM, so they need discovery only -- no adapter work. Each
            # falls back to a curated model list when its /models endpoint is
            # unreachable: these providers run regional gateways and do not all
            # expose listing on every plan.
            for _prov, _key, _url, _tokens, _fallback, _default in (
                (
                    "moonshot",
                    settings.moonshot_api_key,
                    "https://api.moonshot.ai/v1/models",
                    ("kimi", "moonshot"),
                    MOONSHOT_FALLBACK_MODELS,
                    (0.00095, 0.00400),
                ),
                (
                    "zai",
                    settings.zai_api_key,
                    "https://api.z.ai/api/paas/v4/models",
                    ("glm",),
                    ZAI_FALLBACK_MODELS,
                    (0.00060, 0.00220),
                ),
                (
                    "xai",
                    settings.xai_api_key,
                    "https://api.x.ai/v1/models",
                    ("grok",),
                    XAI_FALLBACK_MODELS,
                    (0.00125, 0.00250),
                ),
                # DashScope also resells DeepSeek, GLM and Kimi. Restricting to
                # "qwen" keeps those from being registered twice, since we
                # discover them first-party above.
                (
                    "dashscope",
                    settings.dashscope_api_key,
                    "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/models",
                    ("qwen",),
                    DASHSCOPE_FALLBACK_MODELS,
                    (0.00040, 0.00120),
                ),
            ):
                if not _key or _key == "dummy":
                    continue
                try:
                    self._discover_openai_compatible(
                        settings=settings,
                        provider=_prov,
                        models_url=_url,
                        api_key=_key,
                        keep_tokens=_tokens,
                        fallback_models=_fallback,
                        default_cost=_default,
                    )
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for {_prov}: {e}")

            # OpenRouter: one key, many vendors. Registered last so that the
            # first-party discovery above has already claimed the models it
            # can reach directly -- the gap-filler rule reads those keys.
            openrouter_key = settings.openrouter_api_key
            if openrouter_key and openrouter_key != "dummy":
                try:
                    self._discover_openrouter(
                        settings=settings, api_key=openrouter_key
                    )
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for openrouter: {e}")

            # LM Studio: local, optional, off unless a base URL is set.
            lm_studio_url = settings.lm_studio_base_url
            if lm_studio_url:
                try:
                    self._discover_lm_studio(
                        settings=settings,
                        base_url=lm_studio_url,
                        api_key=settings.lm_studio_api_key or "lm-studio",
                    )
                except Exception as e:
                    logger.warning(f"Auto-discovery failed for lmstudio: {e}")

            logger.info(f"Total configured and discovered models: {len(self.models)}")

            # Ensure sentiment model adapter is loaded even if the model is disabled for routing
            if sentiment_model_id and sentiment_model_id not in self.adapters:
                logger.info(
                    f"Force-loading adapter for sentiment model: {sentiment_model_id}"
                )
                # We need to find the credentials for this model.
                # It could be in the static config or be a discoverable model.
                config_models = load_models_from_config()
                model_info = config_models.get(sentiment_model_id)

                api_key = None
                base_url = None
                model_name_for_adapter = sentiment_model_id

                if model_info:
                    api_key = model_info.get("api_key")
                    base_url = model_info.get("base_url")
                    model_name_for_adapter = model_info.get("model", sentiment_model_id)
                else:
                    # Attempt to infer from provider-specific env vars if not in static config
                    if "gpt" in sentiment_model_id:
                        api_key = settings.openai_api_key
                    elif "gemini" in sentiment_model_id:
                        api_key = settings.gemini_api_key
                        model_name_for_adapter = f"openai/{sentiment_model_id}"
                        if not base_url:
                            base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
                    # Add other providers as necessary

                if api_key:
                    from src.adapters.litellm_adapter import LiteLLMAdapter

                    self.adapters[sentiment_model_id] = LiteLLMAdapter(
                        model_name=model_name_for_adapter,
                        api_key=api_key,
                        base_url=base_url,
                    )
                    logger.info(
                        f"Successfully loaded adapter for sentiment model: {sentiment_model_id}"
                    )
                else:
                    logger.warning(
                        f"Could not find credentials to load sentiment model: {sentiment_model_id}"
                    )

        except Exception as e:
            logger.error(f"Error loading models: {str(e)}")

    def reload(self):
        """Reload models and settings"""
        from src.config.settings import reload_settings

        reload_settings()
        self.models = {}
        self.adapters = {}
        self.load_balancer.models = {}
        self.concurrency_limits = {}
        self.load_configured_models()
        import asyncio

        try:
            asyncio.get_running_loop()
            asyncio.create_task(self.run_capability_probes())
        except RuntimeError:
            pass

    def add_model(
        self,
        model_id: str,
        model_name: str,
        cost: float,
        time: float,
        probability: float,
        concurrency_limit: Optional[int] = None,
        prompt_cost: Optional[float] = None,
        completion_cost: Optional[float] = None,
        supports_function_calling: bool = False,
        max_input_tokens: Optional[int] = None,
        max_tokens: Optional[int] = None,
    ):
        """Add a model to the router"""
        self.models[model_id] = {
            "name": model_name,
            "cost": cost,
            "prompt_cost": prompt_cost if prompt_cost is not None else cost,
            "completion_cost": completion_cost if completion_cost is not None else cost,
            "time": time,
            "probability": probability,
            "concurrency_limit": concurrency_limit,
            "supports_function_calling": supports_function_calling,
            "max_input_tokens": max_input_tokens,
            "max_tokens": max_tokens,
        }
        self.metrics[model_id] = {
            "requests": 0,
            "total_cost": 0.0,
            "total_time": 0.0,
            "success_rate": 0.0,
        }
        logger.info(f"Added model {model_name} ({model_id}) to router")

    def _get_semaphore(self, model_id: str) -> Optional[asyncio.Semaphore]:
        """Get or create an asyncio Semaphore for the given model_id based on configuration"""
        if model_id not in self.concurrency_limits:
            limit = self.models.get(model_id, {}).get("concurrency_limit")
            if limit and limit > 0:
                self.concurrency_limits[model_id] = asyncio.Semaphore(limit)
                logger.info(f"Created semaphore for {model_id} with limit {limit}")
            else:
                return None
        return self.concurrency_limits.get(model_id)

    def extract_coding_features(self, request: RoutingRequest, model_id: str, response: Optional[Dict[str, Any]] = None, *, base_features: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        features = dict(base_features) if base_features is not None else self._extract_request_features(request, response=response)
        features["model_id"] = model_id
        # Model Capabilities
        m_info = self.models.get(model_id, {})
        features["model_supports_tools"] = (
            1.0 if m_info.get("supports_function_calling") else 0.0
        )
        features["model_context_window"] = float(m_info.get("max_input_tokens") or 8192)
        features["model_max_output"] = float(m_info.get("max_tokens") or 4096)

        # Pricing/Tier Indicators (Cost correlates with reasoning power)
        features["model_prompt_cost"] = float(
            m_info.get("prompt_cost", m_info.get("cost", 0.0))
        )
        features["model_completion_cost"] = float(
            m_info.get("completion_cost", m_info.get("cost", 0.0))
        )

        # Additional probed capabilities
        features["model_supports_logprobs"] = (
            1.0 if m_info.get("supports_logprobs") else 0.0
        )

        # Provider and Locality
        is_local = 0.0
        provider = "unknown"
        adapter = self.adapters.get(model_id)
        if adapter:
            adapter_name = type(adapter).__name__
            if adapter_name == "LiteLLMAdapter":
                provider_str = getattr(adapter, "model_name", "")
                base_url = getattr(adapter, "base_url", "") or ""
                if (
                    "11434" in base_url
                    or "localhost" in base_url
                    or "127.0.0.1" in base_url
                ):
                    is_local = 1.0
                    provider = "ollama"
                elif provider_str.startswith("openai/"):
                    provider = "openai"
                elif provider_str.startswith("anthropic/"):
                    provider = "anthropic"
                elif provider_str.startswith("gemini/"):
                    provider = "gemini"
                elif provider_str.startswith("mistral/"):
                    provider = "mistral"
                elif provider_str.startswith("ollama/"):
                    provider = "ollama"
                    is_local = 1.0
                else:
                    provider = "custom_litellm"

        features["model_is_local"] = is_local
        features["model_provider"] = provider

        return features

    def _extract_request_features(self, request: RoutingRequest, response: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        query = request.query or ""
        agent_id = request.agent_id or "default"
        settings = get_settings()
        features = {
            "model_id": "unknown",
            "agent_id": "default",
            "user_id": "anonymous",
            "user_location": "unknown",
            "sso_email": "anonymous",
            "model_provider": "unknown",
            "struct_nodes": 0.0,
            "struct_height": 0.0,
            "struct_loop_dens": 0.0,
            "struct_logic_dens": 0.0,
            "struct_func_dens": 0.0,
            "struct_dep_count": 0.0,
            "trace_iter_idx": 0.0,
            "trace_iter_ratio": 0.0,
            "trace_err_flag": 0.0,
            "trace_read_freq": 0.0,
            "trace_write_freq": 0.0,
            "trace_exec_freq": 0.0,
            "trace_search_freq": 0.0,
            "meta_pos_con": 0.0,
            "meta_neg_con": 0.0,
            "meta_id_dens": 0.0,
            "meta_grounding": 0.0,
            "sem_gen": 0.0,
            "sem_fix": 0.0,
            "sem_refactor": 0.0,
            "sem_docs": 0.0,
            "lex_ttr": 0.0,
            "lex_avg_word_len": 0.0,
            "char_digit_ratio": 0.0,
            "char_symbol_ratio": 0.0,
            "intent_math": 0.0,
            "intent_summarize": 0.0,
            "intent_roleplay": 0.0,
            "format_json": 0.0,
            "format_table": 0.0,
            "question_count": 0.0,
            "is_analytical": 0.0,
            "script_latin": 0.0,
            "script_latin_ext": 0.0,
            "script_cyrillic": 0.0,
            "script_cjk": 0.0,
            "script_arabic": 0.0,
            "char_entropy": 0.0,
            "has_code_blocks": 0.0,
            "has_url": 0.0,
            "density_braces": 0.0,
            "tele_p_len": float(len(query)),
            "tele_hist_depth": 0.0,
            "tele_ctx_pressure": 0.0,
            "tele_avg_msg": 0.0,
            "confidence": 0.0,
            "entropy": 0.0,
            "logprobs_mean": 0.0,
            "logprobs_std": 0.0,
            "first_token_logprob": 0.0,
            "second_token_logprob": 0.0,
            "is_empty": 0.0,
            "is_truncated": 0.0,
            "is_malformed": 0.0,
            "is_lazy": 0.0,
            "is_refusal": 0.0,
        }

        # Categorical Features
        features["agent_id"] = agent_id
        features["user_id"] = settings.user_email
        features["user_location"] = settings.user_location
        features["sso_email"] = settings.sso_email

        # Structural analysis if code
        try:
            tree = ast.parse(query)
            nodes = list(ast.walk(tree))
            features["struct_nodes"] = float(len(nodes))

            def get_h(node):
                ch = list(ast.iter_child_nodes(node))
                return 1 + max([get_h(c) for c in ch], default=0)

            features["struct_height"] = float(get_h(tree))
            features["struct_loop_dens"] = len(
                [n for n in nodes if isinstance(n, (ast.For, ast.While))]
            ) / max(1, len(nodes))
            features["struct_logic_dens"] = len(
                [n for n in nodes if isinstance(n, (ast.If, ast.BoolOp, ast.Compare))]
            ) / max(1, len(nodes))
            features["struct_func_dens"] = len(
                [n for n in nodes if isinstance(n, (ast.FunctionDef, ast.ClassDef))]
            ) / max(1, len(nodes))
            features["struct_dep_count"] = float(
                len(re.findall(r"^(import|from)\s", query, re.M))
            )
        except Exception:
            pass

        # Trace analysis from messages
        params = request.parameters or {}
        msgs = params.get("messages", [])
        it = params.get("iteration", 1)
        mx = params.get("max_iterations", 10)
        features["trace_iter_idx"] = float(it)
        features["trace_iter_ratio"] = it / mx if mx > 0 else 0.0
        features["tele_hist_depth"] = float(len(msgs))
        for m in msgs:
            content = str(m.get("content", "")).lower()
            if "error" in content or "exception" in content:
                features["trace_err_flag"] = 1.0
            if "read" in content or "file" in content:
                features["trace_read_freq"] += 1.0
            if "write" in content or "save" in content:
                features["trace_write_freq"] += 1.0
            if "execute" in content or "run" in content:
                features["trace_exec_freq"] += 1.0
            if "search" in content or "find" in content:
                features["trace_search_freq"] += 1.0

        for k in [
            "trace_read_freq",
            "trace_write_freq",
            "trace_exec_freq",
            "trace_search_freq",
        ]:
            if len(msgs) > 0:
                features[k] /= float(len(msgs))

        # Metadata & Lexical Complexity
        q_low = query.lower()
        words = q_low.split()
        num_words = max(1, len(words))
        features["lex_ttr"] = len(set(words)) / num_words
        features["lex_avg_word_len"] = sum(len(w) for w in words) / num_words
        features["char_digit_ratio"] = sum(c.isdigit() for c in query) / max(
            1, len(query)
        )
        features["char_symbol_ratio"] = len(re.findall(r"[^\w\s]", query)) / max(
            1, len(query)
        )

        features["meta_pos_con"] = float(
            len(re.findall(keyword_manager.get_regex("meta_pos_con"), q_low))
        )
        features["meta_neg_con"] = float(
            len(re.findall(keyword_manager.get_regex("meta_neg_con"), q_low))
        )
        ids = re.findall(r"[a-zA-Z_]\w*", query)
        features["meta_id_dens"] = (
            len(ids) / len(query.split()) if query.split() else 0.0
        )
        features["meta_grounding"] = (
            1.0 if re.search(r"(/|\\|\.\w{2,4})", query) else 0.0
        )

        # Semantic Intent
        features["sem_gen"] = (
            1.0 if re.search(keyword_manager.get_regex("gen"), q_low) else 0.0
        )
        features["sem_fix"] = (
            1.0 if re.search(keyword_manager.get_regex("fix"), q_low) else 0.0
        )
        features["sem_refactor"] = (
            1.0 if re.search(keyword_manager.get_regex("refactor"), q_low) else 0.0
        )
        features["sem_docs"] = (
            1.0 if re.search(keyword_manager.get_regex("docs"), q_low) else 0.0
        )

        # General Intents
        features["intent_math"] = (
            1.0
            if re.search(
                keyword_manager.get_regex("math") + r"|\d+\s*[\+\-\*\/]\s*\d+", q_low
            )
            else 0.0
        )
        features["intent_summarize"] = (
            1.0 if re.search(keyword_manager.get_regex("summarize"), q_low) else 0.0
        )
        features["intent_roleplay"] = (
            1.0 if re.search(keyword_manager.get_regex("roleplay"), q_low) else 0.0
        )

        # Format Constraints
        features["format_json"] = 1.0 if "json" in q_low else 0.0
        features["format_table"] = (
            1.0 if re.search(keyword_manager.get_regex("format_table"), q_low) else 0.0
        )

        # Question Typology
        features["question_count"] = float(query.count("?"))
        features["is_analytical"] = (
            1.0 if re.search(keyword_manager.get_regex("analytical"), q_low) else 0.0
        )

        # Cross-Lingual Script Detection
        text_len = max(1, len(query))
        features["script_latin"] = len(re.findall(r"[\u0000-\u007F]", query)) / text_len
        features["script_latin_ext"] = (
            len(re.findall(r"[\u0080-\u024F]", query)) / text_len
        )
        features["script_cyrillic"] = (
            len(re.findall(r"[\u0400-\u04FF]", query)) / text_len
        )
        features["script_cjk"] = (
            len(re.findall(r"[\u4E00-\u9FFF\u3040-\u30FF\u31F0-\u31FF]", query))
            / text_len
        )
        features["script_arabic"] = (
            len(re.findall(r"[\u0600-\u06FF]", query)) / text_len
        )

        # Character Entropy (Information Density)
        from collections import Counter

        char_counts = Counter(query)
        entropy_val = 0.0
        for count in char_counts.values():
            p = count / text_len
            entropy_val -= p * math.log2(p)
        features["char_entropy"] = entropy_val

        # Cross-lingual Formatting Markers
        features["has_code_blocks"] = 1.0 if "```" in query else 0.0
        features["has_url"] = 1.0 if "http://" in query or "https://" in query else 0.0
        features["density_braces"] = len(re.findall(r"[\{\}]", query)) / text_len

        # Telemetry
        features["tele_ctx_pressure"] = min(1.0, len(str(msgs)) / 128000)
        features["tele_avg_msg"] = (
            statistics.mean([len(str(m.get("content", ""))) for m in msgs])
            if msgs
            else 0.0
        )

        # Query Signature Hash
        q_hs = hashlib.md5(query.encode()).hexdigest()
        for i in range(min(6, len(q_hs) // 2)):
            features[f"query_hash_{i}"] = int(q_hs[i * 2 : i * 2 + 2], 16) / 255.0

        # Post-response metrics
        if response:
            features["confidence"] = response.get("confidence", 0.0)
            features["entropy"] = response.get("entropy", 0.0)
            features["logprobs_mean"] = response.get("logprobs_mean", 0.0)
            features["logprobs_std"] = response.get("logprobs_std", 0.0)
            features["first_token_logprob"] = response.get("first_token_logprob", 0.0)
            features["second_token_logprob"] = response.get("second_token_logprob", 0.0)
            features["is_empty"] = 1.0 if response.get("is_empty") else 0.0
            features["is_truncated"] = 1.0 if response.get("is_truncated") else 0.0
            features["is_malformed"] = 1.0 if response.get("is_malformed") else 0.0
            features["is_lazy"] = 1.0 if response.get("is_lazy") else 0.0
            features["is_refusal"] = 1.0 if response.get("is_refusal") else 0.0

        return features

    def _estimate_tokens(self, request: RoutingRequest) -> int:
        """Estimate the number of tokens in the request."""
        total_chars = 0
        if request.query:
            total_chars += len(request.query)

        if request.parameters and "messages" in request.parameters:
            for msg in request.parameters["messages"]:
                content = msg.get("content", "")
                if isinstance(content, str):
                    total_chars += len(content)
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            total_chars += len(item.get("text", ""))

        return total_chars // 4

    async def get_ranked_models(
        self, request: RoutingRequest, strategy: str = "expected_utility"
    ) -> List[RoutingDecision]:
        """Select models and rank them using Reality Router calibration"""
        settings = get_settings()
        logger.info(f"Ranking models using strategy: {strategy}")
        if not self.models:
            raise HTTPException(
                status_code=500, detail="No models available for routing"
            )

        db = SessionLocal()
        try:
            # Estimate prompt tokens (roughly 4 chars per token)
            total_estimated_tokens = self._estimate_tokens(request)

            if strategy == "load_balanced":
                model_id = self.load_balancer.get_next_model("weighted", db)
                if model_id is None:
                    raise HTTPException(
                        status_code=500, detail="No suitable model found"
                    )
                m = self.models[model_id]
                p_cost = m.get("prompt_cost", m["cost"])
                c_cost = m.get("completion_cost", m["cost"])
                estimated_cost = (total_estimated_tokens * p_cost / 1000.0) + (
                    500 * c_cost / 1000.0
                )
                return [
                    RoutingDecision(
                        model_id=model_id,
                        expected_utility=0.0,
                        cost=estimated_cost,
                        time=m["time"],
                        probability=m["probability"],
                        name=m["name"],
                    )
                ]

            # Check for vision-modality requests
            has_images = False
            if request.parameters:
                def _has_image_url(data) -> bool:
                    if isinstance(data, dict):
                        if data.get("type") == "image_url":
                            return True
                        return any(_has_image_url(v) for v in data.values())
                    elif isinstance(data, list):
                        return any(_has_image_url(item) for item in data)
                    return False
                has_images = _has_image_url(request.parameters)

            tools_requested = bool(
                request.parameters and request.parameters.get("tools")
            )

            # Check for model pinning & tier-biasing
            model_param = request.parameters.get("model") if request.parameters else None
            candidate_models = self.models
            if model_param and model_param != "auto":
                if model_param in self.models:
                    candidate_models = {model_param: self.models[model_param]}
                elif model_param == "tier:cheap":
                    costs = [info.get("cost", 0.0) for info in self.models.values()]
                    if costs:
                        median_cost = statistics.median(costs)
                        candidate_models = {mid: info for mid, info in self.models.items() if info.get("cost", 0.0) <= median_cost}
                elif model_param == "tier:flagship":
                    costs = [info.get("cost", 0.0) for info in self.models.values()]
                    if costs:
                        median_cost = statistics.median(costs)
                        candidate_models = {mid: info for mid, info in self.models.items() if info.get("cost", 0.0) > median_cost}

            # If tools are requested, prefer models that support function calling.
            # If no model in the pool natively supports function calling, allow all eligible models
            # (line 2818 injects a system prompt nudge for local/text models).
            has_tool_capable_model = any(
                info.get("supports_function_calling", False)
                for mid, info in candidate_models.items()
                if settings.is_model_enabled(mid)
            )

            eligible_models = []
            for mid, info in candidate_models.items():
                if not settings.is_model_enabled(mid):
                    logger.info(f"Skipping model {mid} (disabled in settings)")
                    continue

                # If vision is detected, only include models that strictly support it
                if has_images:
                    caps = pricing_manager.get_model_capabilities(mid)
                    if not caps.get("supports_vision", False):
                        logger.info(f"Skipping model {mid} for vision request (no vision support)")
                        continue

                # If tools are requested and tool-capable models exist, filter for tool support
                if tools_requested and has_tool_capable_model and not info.get("supports_function_calling", False):
                    continue

                if (
                    info.get("max_input_tokens")
                    and total_estimated_tokens > info["max_input_tokens"]
                ):
                    continue
                # Do NOT compare input tokens against max_tokens (output limit)
                # Only check max_input_tokens
                # if (
                #     info.get("max_tokens")
                #     and total_estimated_tokens > info["max_tokens"]
                # ):
                #     continue
                eligible_models.append((mid, info))

            recent_by_model: Dict[str, list] = {}
            base_features: Optional[Dict[str, Any]] = None
            if eligible_models:
                eligible_ids = [mid for mid, _ in eligible_models]
                rn = func.row_number().over(partition_by=RoutingLog.model_id, order_by=RoutingLog.timestamp.desc()).label("rn")
                subq = select(RoutingLog.model_id.label("model_id"), RoutingLog.time.label("time"), RoutingLog.completion_tokens.label("completion_tokens"), rn).where(RoutingLog.model_id.in_(eligible_ids), RoutingLog.time != None).subquery()
                for row in db.query(subq.c.model_id, subq.c.time, subq.c.completion_tokens).filter(subq.c.rn <= 20).all() or []:
                    if row is not None and getattr(row, "model_id", None) is not None:
                        recent_by_model.setdefault(row.model_id, []).append(row)
                base_features = self._extract_request_features(request)

            model_tasks = []
            for mid, info in eligible_models:
                recent = recent_by_model.get(mid, [])
                recent_times = [l.time for l in recent if l and getattr(l, "time", None) is not None] if recent else []
                time_val = (
                    statistics.mean(recent_times)
                    if recent_times
                    else info["time"]
                )

                p_cost = info.get("prompt_cost", info["cost"])
                c_cost = info.get("completion_cost", info["cost"])
                completion_tokens_list = [
                    l.completion_tokens for l in recent if l and getattr(l, "completion_tokens", None)
                ] if recent else []
                avg_completion = (
                    statistics.mean(completion_tokens_list)
                    if completion_tokens_list
                    else 500
                )
                estimated_cost = (total_estimated_tokens * p_cost / 1000.0) + (
                    avg_completion * c_cost / 1000.0
                )

                features = self.extract_coding_features(request, mid, base_features=base_features)
                model_tasks.append(
                    {
                        "id": mid,
                        "name": info["name"],
                        "cost": estimated_cost,
                        "time": time_val,
                        "features": features,
                    }
                )

            async def call_rc(m):
                # Initial model ranking always uses the Snap endpoint
                url = get_routing_url()
                try:
                    # Use stored token from settings or forwarded header
                    auth_token = get_reality_check_token()
                    logger.info(f"RC Call Token source: settings")
                    if auth_token:
                        logger.info("RC Call Token is configured/attached securely")

                    headers = {
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Expect": "",
                        "User-Agent": "curl/7.68.0",
                        "Connection": "close",
                    }
                    if auth_token and auth_token != "local_unauthenticated":
                        # Ensure token has Bearer/Basic prefix as required by backend SSO
                        full_token = (
                            auth_token
                            if (
                                auth_token.startswith("Bearer ")
                                or auth_token.startswith("Basic ")
                            )
                            else f"Bearer {auth_token}"
                        )
                        # Always use bypass header as standard Authorization is stripped by Azure
                        headers["X-Reality-Check-Token"] = full_token
                        logger.info(
                            f"Attaching headers: {list(headers.keys())} for provider: {settings.reality_check_provider} (Token is configured/attached securely)"
                        )
                    else:
                        logger.warning(
                            "Reality Router token is missing in settings or unauthenticated! Authentication will be anonymous."
                        )

                    # Match curl behavior: fresh connection per request, no HTTP/1.1
                    async with self._rc_client() as client:
                        logger.info(f"Reality Router POST starting for {m['id']}...")
                        resp = await client.post(
                            f"{url}/decide",
                            json={"features": m["features"]},
                            headers=headers,
                            timeout=60.0,
                        )
                        logger.info(f"Reality Router POST finished for {m['id']}.")
                    if resp.status_code == 200:
                        r = resp.json()
                        # Support multiple possible keys for probability and uncertainty
                        # Support multiple possible keys for probability and uncertainty from Reality Router API
                        prob = r.get("prob_true")
                        if prob is None:
                            prob = r.get("probability")
                        if prob is None:
                            prob = r.get("p")
                        if prob is None:
                            prob = r.get("prob")
                        if prob is None:
                            prob = 0.5

                        uncertainty = r.get("uncertainty", 0.0)

                        logger.info(
                            f"Reality Router calibration for {m['id']}: prob={prob:.4f}, uncert={uncertainty:.4f}, id={r.get('decision_id')}"
                        )
                        return {
                            **m,
                            "prob": prob,
                            "uncertainty": uncertainty,
                            "rc_id": r.get("decision_id"),
                            "fb_req": r.get("feedback_requested", False),
                        }
                    else:
                        error_body = resp.text
                        logger.warning(
                            f"Reality Router API ERROR {resp.status_code} for model {m['id']} at {url}. Response: {error_body}"
                        )
                        if resp.status_code == 401:
                            # Expiry we did not predict: revoked, clock skew, or
                            # a token minted before expiries were recorded. Ask
                            # for a refresh rather than 401ing for the life of
                            # the process -- which is how a router ends up
                            # serving a flat 0.5 for months without a word.
                            note_auth_failure()
                except Exception as e:
                    logger.exception(
                        f"Reality Router call failed for {m['id']} at {url}: {repr(e)}"
                    )

                return {
                    **m,
                    "prob": 0.5,
                    "uncertainty": 0.5,
                    "rc_id": None,
                    "fb_req": False,
                }

            import time

            async def timed_call_rc(m):
                start_rc = time.time()
                res = await call_rc(m)
                duration = time.time() - start_rc
                logger.info(
                    f"Reality Router total call time for {m['id']}: {duration:.4f}s"
                )
                return res

            results = await asyncio.gather(*[timed_call_rc(m) for m in model_tasks])

            decisions = []
            feedback_candidates = []
            for r in results:
                preference = getattr(settings, "model_preferences", {}).get(
                    r["id"], 100.0
                )
                utility = self.utility_calculator.calculate_expected_utility(
                    r["cost"], r["time"], r["prob"], preference
                )
                is_zed = request.agent_id and "zed" in request.agent_id.lower()
                if (
                    is_zed
                    and "claude-3" in r["id"].lower()
                    and "sonnet" in r["id"].lower()
                ):
                    utility *= 1.20

                d = RoutingDecision(
                    model_id=r["id"],
                    expected_utility=utility,
                    cost=r["cost"],
                    time=r["time"],
                    probability=r["prob"],
                    uncertainty=r.get("uncertainty", 0.0),
                    name=r["name"],
                    reality_check_id=r["rc_id"],
                    feedback_required=r["fb_req"],
                )
                decisions.append(d)
                if r["fb_req"]:
                    feedback_candidates.append(d)

            import random

            # Filter out circuit-tripped models before final ranking
            original_decisions = list(decisions)
            decisions = [
                d for d in decisions if self.load_balancer.is_model_healthy(d.model_id)
            ]

            if not decisions:
                # If all healthy models are gone, fallback to full list to avoid empty routing
                decisions = original_decisions

            # Also ensure feedback candidates only include healthy models
            feedback_candidates = [
                d
                for d in feedback_candidates
                if self.load_balancer.is_model_healthy(d.model_id)
            ]

            if strategy == "tiered_assessment":
                # Start with cheapest models first for tiered escalation
                decisions.sort(key=lambda x: (x.cost, x.time))
            else:
                # Group by utility to break ties randomly
                utility_groups = {}
                for d in decisions:
                    rounded_utility = round(d.expected_utility, 4)
                    if rounded_utility not in utility_groups:
                        utility_groups[rounded_utility] = []
                    utility_groups[rounded_utility].append(d)

                shuffled_decisions = []
                for util in sorted(utility_groups.keys(), reverse=True):
                    group = utility_groups[util]
                    if len(group) > 1:
                        random.shuffle(group)
                        for d in group:
                            d.is_random_exploration = True
                    shuffled_decisions.extend(group)
                decisions = shuffled_decisions

            if feedback_candidates and strategy != "tiered_assessment":
                winner = random.choice(feedback_candidates)
                for i, d in enumerate(decisions):
                    if d.model_id == winner.model_id:
                        decisions.insert(0, decisions.pop(i))
                        break

            return decisions
        finally:
            db.close()

    def log_routing_decision(
        self,
        decision: RoutingDecision,
        request: RoutingRequest,
        response: Dict[str, Any],
        db: Session,
        routing_context: str = None,
        features: Dict[str, Any] = None,
        user_sentiment: str = None,
    ):
        try:
            prompt_tokens = (
                response.get("usage", {}).get("prompt_tokens", 0)
                if response.get("usage")
                else 0
            )
            completion_tokens = (
                response.get("usage", {}).get("completion_tokens", 0)
                if response.get("usage")
                else 0
            )
            total_tokens = (
                response.get("usage", {}).get("total_tokens", 0)
                if response.get("usage")
                else 0
            )

            # Fallback estimation for missing completion tokens
            if (
                completion_tokens == 0
                and response
                and (response.get("text") or response.get("tool_calls"))
            ):
                text_len = len(response.get("text") or "")
                tool_calls_len = len(json.dumps(response.get("tool_calls") or []))
                completion_tokens = max(1, int((text_len + tool_calls_len) / 4))
                if prompt_tokens > 0:
                    total_tokens = prompt_tokens + completion_tokens

            req_payload = json.dumps(request.parameters) if request.parameters else "{}"
            resp_payload = json.dumps(response) if response else "{}"
            is_success = bool(response) and "error" not in response

            actual_cost = decision.cost
            if decision.model_id in self.models:
                m_info = self.models[decision.model_id]
                p_cost = m_info.get("prompt_cost", m_info["cost"])
                c_cost = m_info.get("completion_cost", m_info["cost"])
                actual_cost = (prompt_tokens * p_cost / 1000.0) + (
                    completion_tokens * c_cost / 1000.0
                )
            elif prompt_tokens > 0 or completion_tokens > 0:
                actual_cost = (total_tokens * decision.cost) / 1000.0

            potential_max_cost = actual_cost
            if self.models and (prompt_tokens > 0 or completion_tokens > 0):
                for model_config in self.models.values():
                    p_c = model_config.get("prompt_cost", model_config.get("cost", 0.0))
                    c_c = model_config.get(
                        "completion_cost", model_config.get("cost", 0.0)
                    )
                    if p_c is None:
                        p_c = model_config.get("cost", 0.0)
                    if c_c is None:
                        c_c = model_config.get("cost", 0.0)
                    m_potential = (prompt_tokens * p_c / 1000.0) + (
                        completion_tokens * c_c / 1000.0
                    )
                    if m_potential > potential_max_cost:
                        potential_max_cost = m_potential

            # Determine the strategy for metrics logging
            log_strategy = (
                request.parameters.get("strategy") if request.parameters else None
            )
            if not log_strategy:
                # Fallback to local default if not in request
                log_strategy = get_settings().default_strategy

            log_entry = metrics_collector.collect_routing_metrics(
                db=db,
                model_id=decision.model_id,
                model_name=decision.name,
                expected_utility=decision.expected_utility,
                cost=actual_cost,
                time=decision.time,
                probability=decision.probability,
                success=is_success,
                query=request.query,
                strategy=log_strategy,
                agent_id=request.agent_id or "default",
                conversation_key=self._compute_conversation_key(request),
                turn_fingerprint=self._compute_response_fingerprint(response),
                response_text=response.get("text", ""),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                request_payload=req_payload,
                response_payload=resp_payload,
                routing_context=routing_context,
                confidence=response.get("confidence"),
                entropy=response.get("entropy"),
                logprobs_mean=response.get("logprobs_mean"),
                logprobs_std=response.get("logprobs_std"),
                first_token_logprob=response.get("first_token_logprob"),
                first_token_top_logprobs=(
                    json.dumps(response.get("first_token_top_logprobs"))
                    if response.get("first_token_top_logprobs")
                    else None
                ),
                second_token_logprob=response.get("second_token_logprob"),
                second_token_top_logprobs=(
                    json.dumps(response.get("second_token_top_logprobs"))
                    if response.get("second_token_top_logprobs")
                    else None
                ),
                potential_cost=potential_max_cost,
            )

            if log_entry:
                if features:
                    log_entry.features_json = json.dumps(features)
                if user_sentiment:
                    log_entry.user_sentiment = user_sentiment
                if decision.reality_check_id:
                    log_entry.reality_check_id = str(decision.reality_check_id)
                db.commit()
                logger.info(f"Updated log entry {log_entry.id} with RC ID and features")

            logger.info(f"Logged routing decision for model {decision.model_id}")
        except Exception as e:
            logger.error(f"Error logging routing decision: {str(e)}")

    @staticmethod
    def _parse_sentiment_label(raw_text: str, reasoning_content: str = "") -> str:
        """Parse happy/unhappy/indeterminate safely from normal or reasoning-model output."""
        raw = (raw_text or "").strip()
        reasoning = (reasoning_content or "").strip()
        if not raw:
            return "indeterminate"

        is_reasoning_fallback = bool(reasoning and raw == reasoning)
        cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.IGNORECASE | re.DOTALL)
        cleaned = re.sub(r"<think>.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
        cleaned = cleaned.replace("'", "").replace('"', "").replace("`", "").replace("*", "").strip().lower()
        if not cleaned:
            return "indeterminate"

        verdict_re = re.compile(
            r"^(?:(?:sentiment|answer|verdict|final|classification|result)\s*[:=-]\s*)?"
            r"(happy|unhappy|indeterminate)[.!]?$"
        )
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        if lines:
            m_last = verdict_re.match(lines[-1])
            if m_last:
                return m_last.group(1)

        if is_reasoning_fallback:
            return "indeterminate"

        normalized = re.sub(r"\bnot\s+unhappy\b", "happy", cleaned)
        matches = re.findall(r"\b(happy|unhappy|indeterminate)\b", normalized)
        unique_matches = set(matches)
        if unique_matches == {"happy"}:
            return "happy"
        if unique_matches == {"unhappy"}:
            return "unhappy"
        if unique_matches == {"indeterminate"}:
            return "indeterminate"
        if matches and len(normalized) <= 120:
            return matches[-1]
        return "indeterminate"

    async def assess_user_sentiment(self, request: RoutingRequest) -> Optional[str]:
        """Assess user sentiment based on conversation history for feedback"""
        try:
            messages = (request.parameters or {}).get("messages", [])
            # Limit context to last 5 messages to avoid blowing up context window and cost
            messages = messages[-5:]

            logger.info(
                f"Assessing sentiment for interaction with {len(messages)} messages. Agent: {request.agent_id}"
            )
            if len(messages) < 2:
                return None

            def _get_text(msg):
                content = msg.get("content", "")
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list) and content:
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            text = item.get("text", "")
                            break
                    if not text:
                        text = str(content[0].get("text", ""))

                # If there's no textual content, check if it's a tool call and summarize it
                if not text:
                    tool_calls = msg.get("tool_calls", [])
                    if tool_calls:
                        tool_names = [
                            tc.get("function", {}).get("name", "unknown")
                            for tc in tool_calls
                        ]
                        text = f"[Invoked Tools: {', '.join(tool_names)}]"
                return text.strip()

            # Filter messages to find those with actual content
            contentful_messages = []
            for msg in messages:
                role = msg.get("role", "")
                text = _get_text(msg)
                if text:
                    # We store a cleaned up version of the message for sentiment context
                    contentful_messages.append(
                        {"role": role, "content": text, "raw_msg": msg}
                    )

            if len(contentful_messages) < 2:
                logger.info("Not enough contentful messages for sentiment assessment")
                return None

            # Get the most recent contentful message
            curr_msg_data = contentful_messages[-1]
            curr_role = curr_msg_data["role"]
            curr_content = curr_msg_data["content"]

            # Get the previous contentful message
            prev_msg_data = contentful_messages[-2]
            prev_role = prev_msg_data["role"]
            prev_content = prev_msg_data["content"]

            # Sentiment assessment is only meaningful when a human user follows up on an assistant response.
            # Running sentiment checks on agent/assistant/tool messages wastes model calls and overloads local providers.
            if prev_role != "assistant" or curr_role != "user":
                logger.info(
                    f"Skipping sentiment assessment: interaction ({prev_role} -> {curr_role}) is not a user follow-up to an assistant response"
                )
                return None

            prompt = (
                f"Analyze the following interaction to see if the user was satisfied with the assistant's last response.\n\n"
                f'Assistant\'s Response: "{prev_content}"\n'
                f'User\'s Follow-up: "{curr_content}"\n\n'
                f"Determine if the user's follow-up indicates they were 'happy' with the previous answer, "
                f"'unhappy' (e.g., they corrected it, complained, or asked for a redo), or if it's 'indeterminate'.\n"
                f"Respond with EXACTLY one word: happy, unhappy, or indeterminate."
            )
            logger.info("Analyzing user follow-up to assistant response")

            # Use the configured sentiment model, or fall back to the cheapest available model
            settings = get_settings()
            sentiment_id = settings.sentiment_model_id

            # Allow using a model from adapters even if it is disabled for general routing
            if not sentiment_id or sentiment_id not in self.adapters:
                if not self.models:
                    return None
                sentiment_id = min(
                    self.models.keys(), key=lambda m: self.models[m].get("cost", 0)
                )

            adapter = self.adapters.get(sentiment_id)
            if not adapter:
                return None

            resp = await adapter.forward_request(
                RoutingRequest(
                    query="",
                    parameters={
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": 256,
                    },
                    authorization=request.authorization,
                )
            )

            sentiment = self._parse_sentiment_label(
                str(resp.get("text", "") or ""),
                str(resp.get("reasoning_content", "") or ""),
            )

            logger.info(f"Assessed user sentiment: {sentiment}")
            return sentiment
        except Exception as e:
            logger.error(f"Sentiment assessment failed: {e}")
            return "indeterminate"

    async def _send_observation_feedback(
        self,
        obs_state: str,
        session_id: str,
        db: Session,
        strategy: str,
        conversation_key: Optional[str] = None,
        prev_turn_fingerprint: Optional[str] = None,
    ):
        """Automatically send ground-truth feedback to RealitySignal for tool observation outcomes."""
        try:
            settings = get_settings()
            last_log = self._find_previous_log(
                db, session_id, conversation_key, prev_turn_fingerprint
            )

            if last_log:
                sentiment_tag = f"observation_{obs_state}"
                last_log.user_sentiment = sentiment_tag
                db.commit()

                if not last_log.reality_check_id:
                    return

                rc_id_str = str(last_log.reality_check_id)
                fb_strategy = last_log.strategy or strategy or "expected_utility"
                url = (
                    get_routing_url()
                    if fb_strategy == "expected_utility"
                    else get_rerouting_url()
                )

                feedback_val = 1 if obs_state in ["success", "progress"] else 0
                fb_payload = {
                    "decision_id": int(rc_id_str),
                    "feedback": feedback_val,
                    "reason": sentiment_tag,
                }

                logger.info(
                    f"Sending automatic observation feedback ({obs_state}) to Reality Router ({fb_strategy}) for decision {rc_id_str}: {fb_payload}"
                )

                auth_token = get_reality_check_token()
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Expect": "",
                    "User-Agent": "curl/7.68.0",
                    "Connection": "close",
                }
                if auth_token and auth_token != "local_unauthenticated":
                    full_token = (
                        auth_token
                        if (
                            auth_token.startswith("Bearer ")
                            or auth_token.startswith("Basic ")
                        )
                        else f"Bearer {auth_token}"
                    )
                    headers["X-Reality-Check-Token"] = full_token

                async with self._rc_client() as client:
                    fb_resp = await client.post(
                        f"{url}/feedback",
                        json=fb_payload,
                        headers=headers,
                        timeout=60.0,
                    )
                    logger.info(
                        f"Reality Router observation feedback response: {fb_resp.status_code}"
                    )
        except Exception as e:
            logger.error(f"Failed to send observation feedback to Reality Router: {e}")

    def _needs_language_detection(self, query: Optional[str]) -> bool:
        """Determine if the query requires a background language detection call."""
        if not query or len(query.strip()) <= 5:
            return False
        
        sample = query[:500]
        # Non-ASCII letters trigger detection
        if any(ord(ch) > 127 and ch.isalpha() for ch in sample):
            return True
        
        # For pure-ASCII, check for code markers or high English commonality
        code_markers = ["```", "http://", "https://", "def ", "class ", "import ", "{", "}", "=>", "=="]
        if any(marker in sample for marker in code_markers):
            return False
        
        words = re.findall(r"[A-Za-z]+", sample.lower())
        if len(words) < 4:
            return False
        
        if any(word in self._ENGLISH_CODE_MARKERS for word in words):
            return False
            
        return True

    async def route_request(
        self, request: RoutingRequest, strategy: Optional[str] = None
    ) -> RoutingResponse:
        settings = get_settings()
        if strategy is None:
            strategy = settings.default_strategy

        logger.info(f"Routing request with strategy: {strategy}")

        # Detect interaction mode and track trajectory
        interaction_mode, agent_confidence = detect_interaction_mode(request, settings)
        logger.info(
            f"Detected interaction mode: {interaction_mode} (confidence={agent_confidence:.2f})"
        )

        session_id = request.agent_id or "default"
        conversation_key = self._compute_conversation_key(request)
        prev_turn_fingerprint = self._extract_prev_turn_fingerprint(request)
        obs_state = "unknown"
        if (
            request.parameters
            and "messages" in request.parameters
            and request.parameters["messages"]
        ):
            # Classify incoming observation if messages contain tool feedback
            messages = request.parameters.get("messages", [])
            obs_state = classify_observation(messages)
            if obs_state != "unknown":
                self.trajectory_tracker.record_observation(obs_state, conversation_key)
                logger.info(
                    f"Classified observation for session {session_id}: {obs_state}"
                )

        db = SessionLocal()
        try:
            if obs_state != "unknown":
                await self._send_observation_feedback(
                    obs_state,
                    session_id,
                    db,
                    strategy,
                    conversation_key=conversation_key,
                    prev_turn_fingerprint=prev_turn_fingerprint,
                )
            # Language detection and keyword translation in background
            async def check_language_and_translate():
                try:
                    sentiment_model_id = settings.sentiment_model_id
                    if sentiment_model_id in self.adapters:
                        adapter = self.adapters[sentiment_model_id]
                        lang_req = RoutingRequest(
                            query="",
                            parameters={
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": f"Identify the primary language of this text. Respond with ONLY the English name of the language (e.g., 'Spanish', 'Japanese', 'English'):\n\n{request.query[:500]}",
                                    }
                                ],
                                "max_tokens": 15,
                                "temperature": 0.1,
                            },
                        )
                        lang_resp = await adapter.forward_request(lang_req)
                        lang = str(lang_resp.get("text", "")).strip().lower()
                        lang = re.sub(r"[^a-z]", "", lang)
                        if (
                            lang
                            and len(lang) < 20
                            and lang not in self.translated_languages
                        ):
                            try:
                                await keyword_manager.translate_and_add_keywords(
                                    adapter, lang.capitalize()
                                )
                                self.translated_languages.add(lang)
                            except Exception:
                                if lang == "english":
                                    self.translated_languages.add(lang)
                                raise
                except Exception as e:
                    logger.debug(f"Language check/translate failed: {e}")
                finally:
                    self._language_check_in_flight = False

            if self._needs_language_detection(request.query) and not self._language_check_in_flight:
                self._language_check_in_flight = True
                asyncio.create_task(check_language_and_translate())

            # Strip fragile thought signatures from incoming messages to prevent Google 400 errors
            if request.parameters and "messages" in request.parameters:
                for msg in request.parameters["messages"]:
                    if isinstance(msg, dict):
                        if msg.get("tool_calls"):
                            for tc in msg["tool_calls"]:
                                if (
                                    isinstance(tc, dict)
                                    and "id" in tc
                                    and isinstance(tc["id"], str)
                                    and "__thought__" in tc["id"]
                                ):
                                    tc["id"] = tc["id"].split("__thought__")[0]
                        if (
                            msg.get("tool_call_id")
                            and isinstance(msg["tool_call_id"], str)
                            and "__thought__" in msg["tool_call_id"]
                        ):
                            msg["tool_call_id"] = msg["tool_call_id"].split(
                                "__thought__"
                            )[0]

            # Check for sticky session
            if (
                settings.enable_sticky_sessions
                and request.agent_id
                and request.parameters
                and "messages" in request.parameters
                and request.parameters["messages"]
            ):

                first_msg_str = json.dumps(
                    request.parameters["messages"][0], sort_keys=True
                )
                session_str = f"{request.agent_id}_{conversation_key}_{first_msg_str}"
                session_hash = hashlib.sha256(session_str.encode("utf-8")).hexdigest()
                session_id = f"zed_{session_hash}"

                sticky_model_id = self._get_active_session(session_id)
                if sticky_model_id is not None:
                    model_id = sticky_model_id
                    if model_id not in self.models:
                        raise HTTPException(
                            status_code=503, detail="Sticky model unavailable"
                        )

                    adapter = self.adapters.get(model_id)
                    if adapter:
                        response = await adapter.forward_request(request)
                        if (
                            response
                            and isinstance(response, dict)
                            and response.get("tool_calls")
                        ):
                            for tc in response["tool_calls"]:
                                if (
                                    isinstance(tc, dict)
                                    and "id" in tc
                                    and isinstance(tc["id"], str)
                                    and "__thought__" in tc["id"]
                                ):
                                    tc["id"] = tc["id"].split("__thought__")[0]
                        model_info = self.models[model_id]
                        actual_cost = (
                            response.get("cost", model_info.get("cost", 0.0))
                            if isinstance(response, dict) and response.get("cost")
                            else model_info.get("cost", 0.0)
                        )
                        return RoutingResponse(
                            model_id=model_id,
                            model_name=model_info.get("name", model_id),
                            expected_utility=10.0,
                            cost=actual_cost,
                            time=model_info.get("time", 0.0),
                            probability=model_info.get("probability", 1.0),
                            response=response,
                            decision_log={},
                        )
            ranked_decisions = await self.get_ranked_models(request, strategy)
            sentiment = await self.assess_user_sentiment(request)

            if sentiment in ["happy", "unhappy"]:
                try:
                    last_log = self._find_previous_log(
                        db,
                        request.agent_id or "default",
                        conversation_key,
                        prev_turn_fingerprint,
                    )

                    if last_log:
                        last_log.user_sentiment = sentiment
                        db.commit()
                        logger.info(
                            f"Updated log entry {last_log.id} sentiment to {sentiment}"
                        )

                        if last_log.reality_check_id is not None:
                            try:
                                # Use string ID for feedback as expected by Reality Router API
                                rc_id_str = str(last_log.reality_check_id)

                                # Determine correct URL based on the log's original strategy
                                fb_strategy = (
                                    last_log.strategy or strategy or "expected_utility"
                                )
                                url = (
                                    get_routing_url()
                                    if fb_strategy == "expected_utility"
                                    else get_rerouting_url()
                                )

                                feedback_val = 1 if sentiment == "happy" else 0
                                fb_payload = {
                                    "decision_id": int(rc_id_str),
                                    "feedback": feedback_val,
                                }

                                logger.info(
                                    f"Sending feedback to Reality Router ({fb_strategy}) for decision {rc_id_str}: {sentiment} (Payload: {fb_payload})"
                                )
                                # Use stored token from settings or forwarded header
                                auth_token = get_reality_check_token()
                                headers = {
                                    "Content-Type": "application/json",
                                    "Accept": "application/json",
                                    "Expect": "",
                                    "User-Agent": "curl/7.68.0",
                                    "Connection": "close",
                                }
                                if auth_token and auth_token != "local_unauthenticated":
                                    # Ensure token has Bearer/Basic prefix as required by backend SSO
                                    full_token = (
                                        auth_token
                                        if (
                                            auth_token.startswith("Bearer ")
                                            or auth_token.startswith("Basic ")
                                        )
                                        else f"Bearer {auth_token}"
                                    )
                                    # Always use bypass header as standard Authorization is stripped by Azure
                                    headers["X-Reality-Check-Token"] = full_token
                                    logger.info(
                                        f"Attaching headers: {list(headers.keys())} for provider: {settings.reality_check_provider} (Token is configured/attached securely)"
                                    )
                                else:
                                    logger.warning(
                                        "Reality Router token is missing in settings or unauthenticated! Authentication will be anonymous."
                                    )

                                async with self._rc_client() as client:
                                    fb_resp = await client.post(
                                        f"{url}/feedback",
                                        json=fb_payload,
                                        headers=headers,
                                        timeout=60.0,
                                    )
                                    fb_status = fb_resp.status_code
                                    fb_text = fb_resp.text
                                    logger.info(
                                        f"Reality Router feedback response: {fb_status}"
                                    )
                                    if fb_status != 200:
                                        logger.warning(f"Feedback error detail: {fb_text}")
                            except ValueError:
                                logger.error(
                                    f"Invalid reality_check_id format: {last_log.reality_check_id}"
                                )
                except Exception as e:
                    logger.error(f"Error sending feedback to Reality Router: {e}")

            if ranked_decisions:
                title = (
                    " REALITY ROUTER: RANKING MODELS "
                    if strategy == "expected_utility"
                    else " REALITY REROUTER: RANKING MODELS "
                )
                logger.info("=" * 116)
                logger.info(title.center(116, "="))
                logger.info("-" * 116)
                logger.info(
                    f"{'  Model Name (ID)':<42} | {'Utility':>10} | {'Prob':>8} | {'Uncert':>8} | {'Cost':>8} | {'Time':>6} | {'Info':>10}"
                )
                logger.info("-" * 116)
                for d in ranked_decisions:
                    marker = ">>" if d == ranked_decisions[0] else "  "
                    label = f"{d.name} ({d.model_id})"
                    if len(label) > 40:
                        label = label[:37] + "..."
                    info_tags = []
                    if getattr(d, "feedback_required", False):
                        info_tags.append("FB_Req")
                    elif getattr(d, "is_random_exploration", False):
                        info_tags.append("Random")
                    info_str = ",".join(info_tags)
                    logger.info(
                        f"{marker} {label:<39} | {d.expected_utility:>10.4f} | {d.probability:>8.4f} | {d.uncertainty:>8.4f} | {d.cost:>8.4f} | {d.time:>6.2f} | {info_str:>10}"
                    )
                logger.info("=" * 116)

            routing_context = json.dumps([d.model_dump() for d in ranked_decisions])
            last_error = None

            for decision in ranked_decisions:
                adapter = self.adapters.get(decision.model_id)
                if not adapter:
                    continue

                semaphore = self._get_semaphore(decision.model_id)

                try:
                    start_time = time.time()

                    # Create a deep copy of the request for each model attempt to avoid
                    # in-place modification leakage between models (especially for tool-stripping)
                    current_request = request.model_copy(deep=True)
                    if current_request.parameters:
                        # Strictly enforce stream=False internally so we can evaluate full response
                        current_request.parameters["stream"] = False

                        # Clamp max_tokens and max_completion_tokens to the model's known output cap
                        model_info = self.models.get(decision.model_id, {})
                        max_out_cap = model_info.get("max_tokens")
                        if max_out_cap:
                            for key in ["max_tokens", "max_completion_tokens"]:
                                if key in current_request.parameters and current_request.parameters[key] is not None:
                                    original_val = current_request.parameters[key]
                                    if original_val > max_out_cap:
                                        current_request.parameters[key] = max_out_cap
                                        logger.info(
                                            f"Clamped {key} from {original_val} to model's max cap {max_out_cap} for {decision.model_id}"
                                        )

                    has_tools = bool(
                        current_request.parameters
                        and current_request.parameters.get("tools")
                    )
                    if has_tools:
                        # Inject a system override that forces models into standard OpenAI tool format.
                        # Most modern models (like DeepSeek) switch to raw JSON when they see
                        # tools/tool_choice parameters combined with a forceful system nudge.
                        tools_schema = current_request.parameters.get("tools")
                        format_nudge = {
                            "role": "system",
                            "content": (
                                "COMMAND: You MUST use the standard OpenAI tool-calling JSON format for all tool usage. "
                                "Do NOT use internal tags like <｜tool calls begin｜> or custom XML-like syntax. "
                                "Respond with valid tool calls using the 'tool_calls' field if available. "
                                f"Available tools:\n{json.dumps(tools_schema, indent=2)}"
                            ),
                        }

                        if (
                            current_request.parameters
                            and "messages" in current_request.parameters
                        ):
                            # Prepend nudge to message history
                            current_request.parameters["messages"] = [
                                format_nudge
                            ] + list(current_request.parameters["messages"])

                        if not self.models[decision.model_id].get(
                            "supports_function_calling"
                        ):
                            # Even if the model metadata suggests no native support, we keep tools
                            # in the request for custom/local providers (vLLM/Ollama) to handle,
                            # while relying on the system nudge for pure text models.
                            pass

                    # Check if model is healthy (circuit breaker check)
                    if not self.load_balancer.is_model_healthy(decision.model_id):
                        logger.warning(
                            f"Model {decision.model_id} is currently circuit-tripped. Skipping..."
                        )
                        continue

                    if semaphore:
                        if semaphore.locked():
                            logger.warning(
                                f"Model {decision.model_id} is at its concurrency limit. Skipping..."
                            )
                            continue

                        async with semaphore:
                            response = await adapter.forward_request(current_request)
                    else:
                        response = await adapter.forward_request(current_request)
                    elapsed_time = time.time() - start_time

                    # --- HEURISTIC TOOL RESCUE ---
                    # Some models (like Nemotron or DeepSeek) might output tool calls as JSON text
                    # in the content block instead of using the API correctly. We try to rescue these.
                    if (
                        response
                        and isinstance(response, dict)
                        and not response.get("tool_calls")
                    ):
                        resp_text = str(response.get("text", "")).strip()
                        rescued_calls = []

                        # 1. Look for DeepSeek-style tags
                        if (
                            "<｜tool call begin｜>" in resp_text
                            or "<｜tool calls begin｜>" in resp_text
                        ):
                            ds_blocks = re.findall(
                                r"<｜tool call begin｜>(.*?)<｜tool call end｜>",
                                resp_text,
                                re.DOTALL,
                            )
                            if not ds_blocks and "<｜tool call begin｜>" in resp_text:
                                ds_blocks = [
                                    resp_text.split("<｜tool call begin｜>")[-1]
                                ]

                            for i, block in enumerate(ds_blocks):
                                parts = block.split("<｜tool sep｜>")
                                t_type, t_name, t_args = "function", "", "{}"
                                if len(parts) >= 3:
                                    t_type, t_name, t_args = (
                                        parts[0].strip() or "function",
                                        parts[1].strip(),
                                        parts[2].strip(),
                                    )
                                elif len(parts) == 2:
                                    p1, p2 = parts[0].strip(), parts[1].strip()
                                    if p1 == "function":
                                        t_name = p2
                                    else:
                                        t_name, t_args = p1, p2
                                elif len(parts) == 1:
                                    t_name = parts[0].strip()

                                if t_name:
                                    rescued_calls.append(
                                        {
                                            "id": f"rescued_ds_{int(time.time())}_{i}",
                                            "type": t_type,
                                            "function": {
                                                "name": t_name,
                                                "arguments": t_args,
                                            },
                                        }
                                    )

                        # 2. Look for markdown JSON blocks
                        json_blocks = re.findall(
                            r"```json\s*\n?(.*?)\n?```", resp_text, re.DOTALL
                        )

                        # 3. Look for custom Action-style blocks, e.g. [Action: terminal({"command": "..."})]
                        action_blocks = re.findall(
                            r"\[Action:\s*([a-zA-Z0-9_-]+)\((.*?)\)\]", resp_text, re.DOTALL
                        )
                        for a_name, a_args in action_blocks:
                            clean_args = a_args.strip()
                            # Strip outer quotes if wrapped
                            if (clean_args.startswith("'") and clean_args.endswith("'")) or (clean_args.startswith('"') and clean_args.endswith('"')):
                                clean_args = clean_args[1:-1]
                            
                            rescued_calls.append(
                                {
                                    "id": f"rescued_action_{int(time.time())}_{len(rescued_calls)}",
                                    "type": "function",
                                    "function": {
                                        "name": a_name,
                                        "arguments": clean_args
                                    }
                                }
                            )

                        # 4. Look for bare JSON objects (balanced braces)
                        if (
                            not json_blocks
                            and not rescued_calls
                            and "{" in resp_text
                            and "}" in resp_text
                        ):
                            for i in range(len(resp_text)):
                                if resp_text[i] == "{":
                                    balance = 0
                                    for j in range(i, len(resp_text)):
                                        if resp_text[j] == "{":
                                            balance += 1
                                        elif resp_text[j] == "}":
                                            balance -= 1
                                        if balance == 0:
                                            json_blocks.append(resp_text[i : j + 1])
                                            break

                        for block in json_blocks:
                            try:
                                data = json.loads(block.strip())
                                if isinstance(data, dict):
                                    # Handle various common pseudo-JSON formats
                                    name = (
                                        data.get("name")
                                        or data.get("action")
                                        or data.get("tool")
                                        or data.get("function")
                                    )
                                    args = (
                                        data.get("parameters")
                                        or data.get("arguments")
                                        or data.get("args")
                                        or data.get("input")
                                    )

                                    # Support specific "tool": "name" format
                                    if not name and "tool" in data:
                                        name = data["tool"]

                                    if name:
                                        rescued_calls.append(
                                            {
                                                "id": f"rescued_{int(time.time())}_{len(rescued_calls)}",
                                                "type": "function",
                                                "function": {
                                                    "name": str(name),
                                                    "arguments": (
                                                        json.dumps(args)
                                                        if isinstance(
                                                            args, (dict, list)
                                                        )
                                                        else str(args or "{}")
                                                    ),
                                                },
                                            }
                                        )
                            except Exception:
                                continue

                        if rescued_calls:
                            logger.info(
                                f"Rescued {len(rescued_calls)} tool calls from text in model {decision.model_id}"
                            )
                            response["tool_calls"] = rescued_calls
                            # Clear leaked syntax from text so it doesn't trigger "Content Leak" validation
                            response["text"] = ""
                            response["finish_reason"] = "tool_calls"

                    # --- RESPONSE VALIDATION (STRICT GATEWAY) ---
                    is_valid = True
                    failure_reason = None

                    if not response or not isinstance(response, dict):
                        is_valid = False
                        failure_reason = "Empty or malformed response object"
                    else:
                        # Rule 1: Content Leak Check
                        # Models must not leak raw tool syntax into the standard content block
                        resp_text = str(response.get("text", "")).strip()
                        # Strict patterns that indicate native tag hallucinations instead of API usage
                        leak_patterns = [r"<｜tool", r"<function", r"✿", r"<tool_call>", r"\[Action:"]
                        for pattern in leak_patterns:
                            if re.search(pattern, resp_text):
                                is_valid = False
                                failure_reason = (
                                    f"Content leak detected: hallucinated {pattern}"
                                )
                                break

                        # Rule 2 & 3: JSON Arguments & Ghost Tool Check
                        if is_valid and response.get("tool_calls"):
                            # Get expected tool names from original request to ensure strict adherence
                            requested_tool_names = []
                            if request.parameters and request.parameters.get("tools"):
                                for t in request.parameters["tools"]:
                                    name = t.get("function", {}).get("name")
                                    if name:
                                        requested_tool_names.append(name)

                            for tc in response["tool_calls"]:
                                # Rule 3: Ghost Tool Check
                                tool_name = tc.get("function", {}).get("name")
                                if tool_name not in requested_tool_names:
                                    is_valid = False
                                    failure_reason = f"Ghost tool called: {tool_name}"
                                    break

                                # Rule 2: JSON Arguments Check
                                # The arguments field must be a perfectly parseable JSON string
                                args = tc.get("function", {}).get("arguments")
                                try:
                                    if isinstance(args, str):
                                        json.loads(args)
                                except (json.JSONDecodeError, TypeError):
                                    is_valid = False
                                    failure_reason = (
                                        f"Malformed tool arguments for {tool_name}"
                                    )
                                    break

                    if not is_valid:
                        logger.warning(
                            f"Model {decision.model_id} failed strict validation: {failure_reason}. Escalating..."
                        )
                        self.load_balancer.record_failure(decision.model_id)

                        # Silently send negative feedback to Reality Router for the hallucination
                        if decision.reality_check_id:
                            try:
                                rc_id_str = str(decision.reality_check_id)
                                # Match sequential curl behavior with fresh connection
                                async with self._rc_client() as client:
                                    url = (
                                        get_routing_url()
                                        if strategy == "expected_utility"
                                        else get_rerouting_url()
                                    )
                                    auth_token = get_reality_check_token()
                                    headers = {
                                        "Content-Type": "application/json",
                                        "Accept": "application/json",
                                        "Expect": "",
                                        "User-Agent": "curl/7.68.0",
                                        "Connection": "close",
                                    }
                                    if auth_token and auth_token != "local_unauthenticated":
                                        # Ensure token has Bearer/Basic prefix as required by backend SSO
                                        full_token = (
                                            auth_token
                                            if (
                                                auth_token.startswith("Bearer ")
                                                or auth_token.startswith("Basic ")
                                            )
                                            else f"Bearer {auth_token}"
                                        )
                                        # Always use bypass header as standard Authorization is stripped by Azure
                                        headers["X-Reality-Check-Token"] = full_token
                                        logger.info(
                                            f"Attaching headers: {list(headers.keys())} for provider: {settings.reality_check_provider} (Token is configured/attached securely)"
                                        )
                                    else:
                                        logger.warning(
                                            "Reality Router token is missing in settings or unauthenticated! Authentication will be anonymous."
                                        )

                                    status = failure_reason or "validation_failure"
                                    await client.post(
                                        f"{url}/feedback",
                                        json={
                                            "decision_id": int(rc_id_str),
                                            "feedback": 0,
                                            "reason": status,
                                            "failure_type": status,
                                        },
                                        headers=headers,
                                        timeout=60.0,
                                    )
                            except Exception as fe:
                                logger.error(f"Auto-negative feedback failed: {fe}")

                        continue

                    # Record success in circuit breaker
                    self.load_balancer.record_success(decision.model_id)

                    # --- STRIP FRAGILE THOUGHT SIGNATURES ---
                    if response.get("tool_calls"):
                        for tc in response["tool_calls"]:
                            if (
                                isinstance(tc, dict)
                                and "id" in tc
                                and isinstance(tc["id"], str)
                                and "__thought__" in tc["id"]
                            ):
                                tc["id"] = tc["id"].split("__thought__")[0]

                    # --- RESPONSE VALIDATION & SMART CONTINUATION ---
                    resp_text = str(response.get("text", "")).strip()
                    finish_reason = response.get("finish_reason")

                    # A client that sets max_tokens is asking for a capped
                    # answer. Hitting that cap is the request being honoured,
                    # so continuing past it both breaks the contract and, when
                    # the continuations also cap out, escalates through the
                    # whole pool -- four calls per model, then the next model,
                    # for a response that was already correct. Only repair a
                    # truncation we caused ourselves.
                    client_capped = bool(
                        (request.parameters or {}).get("max_tokens")
                    )

                    # Attempt continuation if truncated
                    continuation_count = 0
                    max_continuations = 4

                    while (
                        finish_reason == "length"
                        and not client_capped
                        and continuation_count < max_continuations
                    ):
                        logger.info(
                            f"Model {decision.model_id} truncated output. Attempting continuation {continuation_count + 1}/{max_continuations}..."
                        )

                        # Prepare continuation request
                        cont_messages = []
                        if request.parameters and "messages" in request.parameters:
                            cont_messages = list(request.parameters["messages"])
                        else:
                            cont_messages = [{"role": "user", "content": request.query}]

                        # Add the partial response so far and the continuation prompt
                        # If the model natively started a tool call, we need to pass the partial JSON
                        partial_content = response.get("text", "")
                        if not partial_content and response.get("tool_calls"):
                            # This was a partial native tool call that hit max_tokens
                            try:
                                tc = response["tool_calls"][0]
                                args = tc.get("function", {}).get("arguments", "")
                                partial_content = f"```json\n{args}"
                            except Exception:
                                pass

                        cont_messages.append(
                            {"role": "assistant", "content": partial_content}
                        )
                        cont_messages.append(
                            {
                                "role": "user",
                                "content": "Continue exactly where you left off.",
                            }
                        )

                        cont_request = RoutingRequest(
                            query="Continue",
                            agent_id=request.agent_id,
                            parameters=(
                                {
                                    **request.parameters,
                                    "messages": cont_messages,
                                }
                                if request.parameters
                                else {"messages": cont_messages}
                            ),
                            authorization=request.authorization,
                        )

                        try:
                            cont_response = await adapter.forward_request(cont_request)

                            # Stitch results
                            response["text"] = response.get(
                                "text", ""
                            ) + cont_response.get("text", "")
                            if "usage" in response and "usage" in cont_response:
                                response["usage"]["completion_tokens"] += cont_response[
                                    "usage"
                                ].get("completion_tokens", 0)
                                response["usage"]["total_tokens"] += cont_response[
                                    "usage"
                                ].get("total_tokens", 0)

                            finish_reason = cont_response.get("finish_reason")
                            response["finish_reason"] = finish_reason
                            resp_text = str(response["text"]).strip()
                            continuation_count += 1
                        except Exception as ce:
                            logger.error(f"Continuation failed: {ce}")
                            # Record failure for circuit breaker
                            self.load_balancer.record_failure(decision.model_id)
                            break

                    if has_tools and not response.get("tool_calls"):
                        import json as _json
                        import re as _re
                        import uuid as _uuid

                        # Try to parse the interceptor's JSON back into a tool_call
                        text_to_parse = response.get("text", "")
                        json_match = _re.search(
                            r"```(?:json)?\s*(\{.*?\})\s*```", text_to_parse, _re.DOTALL
                        )
                        if json_match:
                            json_str = json_match.group(1)
                        else:
                            json_str = text_to_parse.strip()
                            # Find first { and last }
                            start = json_str.find("{")
                            end = json_str.rfind("}")
                            if start != -1 and end != -1:
                                json_str = json_str[start : end + 1]

                        try:
                            if json_str:
                                parsed_args = _json.loads(json_str)
                                tool_name = "unknown"
                                if "tools_schema" in locals() and tools_schema:
                                    tool_name = tools_schema[0]["function"]["name"]

                                # Sometimes models include function name in JSON
                                if "name" in parsed_args and "arguments" in parsed_args:
                                    tool_name = parsed_args["name"]
                                    parsed_args = parsed_args["arguments"]

                                response["tool_calls"] = [
                                    {
                                        "id": f"call_{_uuid.uuid4().hex[:8]}",
                                        "type": "function",
                                        "function": {
                                            "name": tool_name,
                                            "arguments": _json.dumps(parsed_args),
                                        },
                                    }
                                ]
                                response["finish_reason"] = "tool_calls"
                                # We can optionally clear the text if we successfully parsed tools
                                response["text"] = ""
                                resp_text = ""
                        except Exception as e:
                            pass

                    is_empty = not resp_text and not response.get("tool_calls")
                    # A client that set max_tokens asked for a capped answer, so
                    # finish_reason == "length" is the contract being honoured,
                    # not damage to repair. See the continuation loop above.
                    is_truncated = finish_reason == "length" and not client_capped

                    # --- FORMATTING & SYNTAX VALIDATION ---
                    is_malformed = False
                    is_lazy = False
                    is_refusal = False

                    # 1. Unclosed Markdown code blocks (odd number of ```)
                    if resp_text.count("```") % 2 != 0:
                        is_malformed = True

                    # Extract JSON blocks and validate
                    json_blocks = re.findall(
                        r"```json\s*(.*?)\s*```", resp_text, re.DOTALL
                    )
                    for block in json_blocks:
                        try:
                            json.loads(block)
                        except json.JSONDecodeError:
                            is_malformed = True

                    # 2. Unclosed diff/search/XML blocks
                    has_search = "<<<<<<<" in resp_text
                    has_replace = "=======" in resp_text
                    has_end = ">>>>>>>" in resp_text
                    if (has_search or has_replace or has_end) and not (
                        has_search and has_replace and has_end
                    ):
                        is_malformed = True

                    tags = re.findall(r"<([a-zA-Z0-9_-]+)[^>]*>", resp_text)
                    for tag in set(tags):
                        if tag.lower() in [
                            "thought",
                            "command",
                            "invoke",
                            "action",
                            "tool_call",
                            "function",
                            "answer",
                            "search",
                        ]:
                            open_count = len(
                                re.findall(rf"<{tag}\b[^>]*>", resp_text, re.IGNORECASE)
                            )
                            close_count = len(
                                re.findall(rf"</{tag}>", resp_text, re.IGNORECASE)
                            )
                            if open_count != close_count:
                                is_malformed = True

                    if "<search>" in resp_text and "</search>" not in resp_text:
                        is_malformed = True

                    # 3. Laziness detection
                    lazy_patterns = [
                        "// ...",
                        "# ...",
                        "<!-- ...",
                        "... existing",
                        "... rest",
                        "... remaining",
                    ]
                    lower_resp = resp_text.lower()
                    if any(p in lower_resp for p in lazy_patterns):
                        is_lazy = True

                    # 4. Refusal detection
                    refusal_patterns = [
                        "i'm sorry",
                        "i am sorry",
                        "as an ai",
                        "as a language model",
                        "i cannot fulfill",
                        "i can't fulfill",
                        "i cannot execute",
                        "i am unable to",
                    ]
                    if (
                        any(p in lower_resp for p in refusal_patterns)
                        and len(resp_text) < 500
                    ):
                        is_refusal = True

                    # 5. Tool Call Validation
                    if response.get("tool_calls"):
                        for tc in response["tool_calls"]:
                            if "function" in tc and "arguments" in tc["function"]:
                                try:
                                    json.loads(tc["function"]["arguments"])
                                except json.JSONDecodeError:
                                    is_malformed = True

                    # 6. Additional Truncation Check: Check for partial code blocks at the very end
                    if (resp_text.endswith("`") and not resp_text.endswith("```")) or (
                        resp_text.endswith("``") and not resp_text.endswith("```")
                    ):
                        is_truncated = True

                    # 7. Check for partial JSON/XML structures at the end
                    if not is_malformed:
                        if re.search(r"[{\[]\s*$", resp_text):
                            is_malformed = True
                        if re.search(r"<\w+[^>]*$", resp_text) or re.search(
                            r'"\w+"\s*:\s*$', resp_text
                        ):
                            is_malformed = True

                        # 8. Abrupt Ending Detection: Check for trailing conjunctions or punctuation
                        if re.search(
                            r"\b(and|the|a|an|of|to|with|for|in|on|at|by|from|but|or)\.?\s*$",
                            lower_resp,
                        ):
                            is_truncated = True

                    response["is_malformed"] = is_malformed
                    response["is_lazy"] = is_lazy
                    response["is_refusal"] = is_refusal

                    if (
                        is_empty
                        or is_truncated
                        or is_malformed
                        or is_lazy
                        or is_refusal
                    ):
                        if is_empty:
                            status = "empty"
                        elif is_truncated:
                            status = "still truncated after continuation"
                        elif is_malformed:
                            status = "malformed"
                        elif is_lazy:
                            status = "lazy"
                        else:
                            status = "refusal"

                        logger.warning(
                            f"Model {decision.model_id} returned {status} response. Escalating..."
                        )

                        # Send immediate negative feedback for poor quality
                        if decision.reality_check_id:
                            try:
                                rc_id_str = str(decision.reality_check_id)
                                logger.info(
                                    f"Sending auto-negative feedback for {status} response (decision {rc_id_str})"
                                )
                                # Match sequential curl behavior with fresh connection
                                async with self._rc_client() as client:
                                    url = (
                                        get_routing_url()
                                        if strategy == "expected_utility"
                                        else get_rerouting_url()
                                    )
                                    auth_token = get_reality_check_token()
                                    headers = {
                                        "Content-Type": "application/json",
                                        "Accept": "application/json",
                                        "Expect": "",
                                        "User-Agent": "curl/7.68.0",
                                        "Connection": "close",
                                    }
                                    if auth_token and auth_token != "local_unauthenticated":
                                        # Ensure token has Bearer/Basic prefix as required by backend SSO
                                        full_token = (
                                            auth_token
                                            if (
                                                auth_token.startswith("Bearer ")
                                                or auth_token.startswith("Basic ")
                                            )
                                            else f"Bearer {auth_token}"
                                        )
                                        # Always use bypass header as standard Authorization is stripped by Azure
                                        headers["X-Reality-Check-Token"] = full_token
                                        logger.info(
                                            f"Attaching headers: {list(headers.keys())} for provider: {settings.reality_check_provider} (Token is configured/attached securely)"
                                        )
                                    else:
                                        logger.warning(
                                            "Reality Router token is missing in settings or unauthenticated! Authentication will be anonymous."
                                        )

                                    fb_resp = await client.post(
                                        f"{url}/feedback",
                                        json={
                                            "decision_id": int(rc_id_str),
                                            "feedback": 0,
                                            "reason": status,
                                            "failure_type": status,
                                        },
                                        headers=headers,
                                        timeout=60.0,
                                    )
                                    fb_status = fb_resp.status_code
                                    fb_text = fb_resp.text
                                    logger.info(
                                        f"Auto-feedback (quality) response: {fb_status}"
                                    )
                                    if fb_status != 200:
                                        logger.warning(
                                            f"Auto-feedback error body: {fb_text}"
                                        )
                            except Exception as fe:
                                logger.error(f"Auto-feedback failed: {fe}")

                        self.load_balancer.update_metrics(
                            decision.model_id, success=False
                        )
                        # Log the failure and continue to next model in ranked list
                        actual_cost = (
                            response.get("cost", decision.cost)
                            if isinstance(response, dict) and response.get("cost")
                            else decision.cost
                        )
                        self.log_routing_decision(
                            decision.model_copy(
                                update={"time": elapsed_time, "cost": actual_cost}
                            ),
                            request,
                            response,
                            db,
                            routing_context,
                            self.extract_coding_features(
                                request, decision.model_id, response
                            ),
                            "unhappy",
                        )
                        continue

                    self.load_balancer.update_metrics(decision.model_id, success=True)

                    # --- TIERED ASSESSMENT LOGIC ---
                    if strategy == "tiered_assessment" and response:
                        # Check tool-call short circuit
                        has_valid_tool_call = bool(
                            response.get("tool_calls")
                            and not is_malformed
                            and not is_truncated
                            and not is_refusal
                            and not is_empty
                        )

                        # Check if session has repeated observation failures that require escalation
                        has_repeated_failures = self.trajectory_tracker.should_escalate(
                            session_id
                        )

                        # Tool-Call Short-Circuit:
                        # If interaction_mode == "tool_agent" and response contains a valid,
                        # well-formed tool call, accept immediately without calling further models.
                        if (
                            interaction_mode == "tool_agent"
                            and has_valid_tool_call
                            and not has_repeated_failures
                        ):
                            logger.info(
                                f"Model {decision.model_id} produced valid tool call in tool_agent mode. Short-circuiting ladder escalation."
                            )
                            self.trajectory_tracker.record_tool_call(session_id)
                        else:
                            # Extract full set of features including logprobs and confidence
                            final_features = self.extract_coding_features(
                                request, decision.model_id, response
                            )
                            logger.debug(
                                f"Extracted post-hoc features for {decision.model_id}: {final_features}"
                            )
                            try:
                                # 0. Fast local confidence check
                                local_confidence = final_features.get("confidence", 0.0)
                                if local_confidence > 0.90 and not has_repeated_failures:
                                    logger.info(
                                        f"Model {decision.model_id} high confidence ({local_confidence:.4f}). Stopping tiered assessment early."
                                    )
                                else:
                                    p_actual = local_confidence

                                    # 1. Calculate p_actual via /decide endpoint (Expert Mode)
                                    # Match sequential curl behavior with fresh connection
                                    async with self._rc_client() as client:
                                        # Post-hoc assessment for tiered rerouting always uses get_rerouting_url()
                                        auth_token = get_reality_check_token()
                                        headers = {
                                            "Content-Type": "application/json",
                                            "Accept": "application/json",
                                            "Expect": "",
                                            "User-Agent": "curl/7.68.0",
                                            "Connection": "close",
                                        }
                                        if auth_token and auth_token != "local_unauthenticated":
                                            # Ensure token has Bearer/Basic prefix as required by backend SSO
                                            full_token = (
                                                auth_token
                                                if (
                                                    auth_token.startswith("Bearer ")
                                                    or auth_token.startswith("Basic ")
                                                )
                                                else f"Bearer {auth_token}"
                                            )
                                            # Always use bypass header as standard Authorization is stripped by Azure
                                            headers["X-Reality-Check-Token"] = full_token
                                            logger.info(
                                                f"Attaching headers: {list(headers.keys())} for provider: {settings.reality_check_provider} (Token is configured/attached securely)"
                                            )
                                        else:
                                            logger.warning(
                                                "Reality Router token is missing in settings or unauthenticated! Authentication will be anonymous."
                                            )

                                        logger.debug(
                                            f"Sending post-hoc features to ladder API ({get_rerouting_url()}/decide): {final_features}"
                                        )
                                        rc_resp = await client.post(
                                            f"{get_rerouting_url()}/decide",
                                            json={"features": final_features},
                                            headers=headers,
                                            timeout=60.0,
                                        )
                                        if rc_resp.status_code == 200:
                                            rc_data = rc_resp.json()
                                            p_actual = rc_data.get("prob_true", 0.5)
                                            # Update decision with the post-hoc assessment ID for accurate feedback loop
                                            decision.reality_check_id = rc_data.get(
                                                "decision_id"
                                            )

                                            # In tool_agent mode, treat strong structural validation (valid tool schema, parseable AST) as primary evidence over uninformative 0.5 cloud priors
                                            has_strong_structural_validation = (
                                                (has_valid_tool_call or final_features.get("struct_nodes", 0.0) > 0)
                                                and not is_malformed
                                                and not is_truncated
                                                and not is_refusal
                                                and not is_empty
                                            )
                                            if (
                                                interaction_mode == "tool_agent"
                                                and has_strong_structural_validation
                                                and not has_repeated_failures
                                                and abs(p_actual - 0.5) <= 0.05
                                            ):
                                                logger.info(
                                                    f"Overriding uninformative cloud prior ({p_actual:.2f}) with strong structural validation for {decision.model_id}"
                                                )
                                                p_actual = 0.95

                                            logger.info(
                                                f"Post-hoc assessment for {decision.model_id}: p_actual={p_actual:.4f}, id={decision.reality_check_id}"
                                            )
                                        else:
                                            error_body = rc_resp.text
                                            logger.warning(
                                                f"Post-hoc assessment ERROR {rc_resp.status_code} at {get_rerouting_url()}. Response: {error_body}"
                                            )

                                    # 2. Check if we should stop vs escalate
                                    current_idx = ranked_decisions.index(decision)
                                    if current_idx < len(ranked_decisions) - 1:
                                        next_best = ranked_decisions[current_idx + 1]

                                        # Incremental Escalation Formula:
                                        # EU_escalate = (p_next - p_actual) * reward - alpha * c_next * 1000.0 - beta * t_next
                                        p_next = 1.0
                                        reward = self.utility_calculator.reward
                                        alpha = self.utility_calculator.cost_sensitivity
                                        beta = self.utility_calculator.time_sensitivity
                                        c_next = next_best.cost
                                        t_next = next_best.time

                                        eu_escalate = (
                                            (p_next - p_actual) * reward
                                            - alpha * c_next * 1000.0
                                            - beta * t_next
                                        )
                                        threshold = getattr(
                                            settings, "ladder_escalation_threshold", 10.0
                                        )

                                        should_escalate = eu_escalate > threshold

                                        if should_escalate:
                                            logger.info(
                                                f"Escalating from {decision.model_id}: eu_escalate({eu_escalate:.4f}) > threshold({threshold:.4f}) (repeated_failures={has_repeated_failures})"
                                            )
                                            # Log this attempt before moving to next model
                                            actual_cost = (
                                                response.get("cost", decision.cost)
                                                if isinstance(response, dict)
                                                and response.get("cost") is not None
                                                else decision.cost
                                            )
                                            self.log_routing_decision(
                                                decision.model_copy(
                                                    update={
                                                        "time": elapsed_time,
                                                        "cost": actual_cost,
                                                    }
                                                ),
                                                request,
                                                response,
                                                db,
                                                routing_context,
                                                final_features,
                                                None,
                                            )
                                            continue

                                        logger.info(
                                            f"Stopping at {decision.model_id}: eu_escalate({eu_escalate:.4f}) <= threshold({threshold:.4f})"
                                        )

                            except Exception as e:
                                logger.exception(
                                    f"Post-hoc tiered assessment failed for {decision.model_id} at {get_rerouting_url()}: {repr(e)}"
                                )

                        # If we reached here, this model is deemed sufficient, stop escalation.
                        pass

                    # Automatically give happy feedback to successful tool calls
                    if response.get("tool_calls") and decision.reality_check_id:
                        try:
                            rc_id_str = str(decision.reality_check_id)
                            # Match sequential curl behavior with fresh connection
                            async with self._rc_client() as client:
                                url = (
                                    get_routing_url()
                                    if strategy == "expected_utility"
                                    else get_rerouting_url()
                                )
                                auth_token = get_reality_check_token()
                                headers = {
                                    "Content-Type": "application/json",
                                    "Accept": "application/json",
                                    "Expect": "",
                                    "User-Agent": "curl/7.68.0",
                                    "Connection": "close",
                                }
                                if auth_token and auth_token != "local_unauthenticated":
                                    # Ensure token has Bearer/Basic prefix as required by backend SSO
                                    full_token = (
                                        auth_token
                                        if (
                                            auth_token.startswith("Bearer ")
                                            or auth_token.startswith("Basic ")
                                        )
                                        else f"Bearer {auth_token}"
                                    )
                                    # Always use bypass header as standard Authorization is stripped by Azure
                                    headers["X-Reality-Check-Token"] = full_token
                                    logger.info(
                                        f"Attaching headers: {list(headers.keys())} for provider: {settings.reality_check_provider} (Token is configured/attached securely)"
                                    )
                                else:
                                    logger.warning(
                                        "Reality Router token is missing in settings or unauthenticated! Authentication will be anonymous."
                                    )

                                await client.post(
                                    f"{url}/feedback",
                                    json={
                                        "decision_id": int(rc_id_str),
                                        "feedback": 1,
                                    },
                                    headers=headers,
                                    timeout=60.0,
                                )
                        except Exception as fe:
                            logger.error(f"Auto-positive feedback failed: {fe}")

                    # Log successful decision
                    actual_cost = (
                        response.get("cost", decision.cost)
                        if isinstance(response, dict) and response.get("cost")
                        else decision.cost
                    )
                    self.log_routing_decision(
                        decision.model_copy(
                            update={"time": elapsed_time, "cost": actual_cost}
                        ),
                        request,
                        response,
                        db,
                        routing_context,
                        self.extract_coding_features(
                            request, decision.model_id, response
                        ),
                        None,
                    )
                    
                    # Register sticky session for multi-turn agent stickiness
                    if (
                        settings.enable_sticky_sessions
                        and request.agent_id
                        and request.parameters
                        and "messages" in request.parameters
                        and request.parameters["messages"]
                    ):
                        first_msg_str = json.dumps(
                            request.parameters["messages"][0], sort_keys=True
                        )
                        session_str = (
                            f"{request.agent_id}_{conversation_key}_{first_msg_str}"
                        )
                        session_hash = hashlib.sha256(session_str.encode("utf-8")).hexdigest()
                        s_id = f"zed_{session_hash}"
                        self._set_active_session(s_id, decision.model_id)
                        logger.info(f"Registered sticky session {s_id} for model {decision.model_id}")

                    if not self.models[decision.model_id].get("supports_function_calling"):
                        if request.parameters:
                            request.parameters.pop("tools", None)
                            request.parameters.pop("tool_choice", None)
                            if "messages" in request.parameters:
                                mcp_msg = {
                                    "role": "system",
                                    "content": "The user has MCP tools available.",
                                }
                                request.parameters["messages"] = [mcp_msg] + list(request.parameters["messages"])

                    return RoutingResponse(
                        model_id=decision.model_id,
                        model_name=decision.name,
                        expected_utility=decision.expected_utility,
                        cost=actual_cost,
                        time=elapsed_time,
                        probability=decision.probability,
                        response=response,
                        decision_log={},
                    )

                except Exception as e:
                    logger.error(f"Error calling model {decision.model_id}: {e}")
                    last_error = str(e)
                    self.load_balancer.record_failure(decision.model_id)
                    
                    # Log the failed routing attempt to the database for the dashboard
                    try:
                        self.log_routing_decision(
                            decision.model_copy(
                                update={"time": time.time() - start_time, "cost": 0.0}
                            ),
                            request,
                            {"error": str(e), "text": ""},
                            db,
                            routing_context,
                            self.extract_coding_features(request, decision.model_id, {}),
                            None,
                        )
                    except Exception as log_err:
                        logger.error(f"Failed to log failed routing decision: {log_err}")
                        
                    continue

            raise HTTPException(
                status_code=500,
                detail=f"All models failed. Last error: {last_error or 'Unknown'}",
            )

        finally:
            db.close()

    async def run_capability_probes(self):
        """Background task to probe model capabilities and update local cache."""
        logger.info(f"Starting capability probes for {len(self.adapters)} models...")
        for model_id, adapter in self.adapters.items():
            if model_id not in self.models:
                continue

            try:
                # This will probe and update the capability_manager cache
                caps = await capability_manager.probe_model(model_id, adapter)

                # Update model info with discovered capabilities
                if model_id in self.models and caps:
                    self.models[model_id]["supports_function_calling"] = caps.get(
                        "supports_tools", False
                    )
                    self.models[model_id]["supports_logprobs"] = caps.get(
                        "supports_logprobs", False
                    )
                    logger.info(
                        f"Updated capabilities for {model_id}: tools={caps.get('supports_tools')}, logprobs={caps.get('supports_logprobs')}"
                    )
            except Exception as e:
                logger.error(f"Failed to probe capabilities for {model_id}: {e}")
        logger.info("Capability probing cycle complete.")


router_core = RouterCore()


class ChatCompletionRequest(BaseModel):
    model: str
    messages: List[Dict[str, Any]]
    stream: bool = False
    agent_id: Optional[str] = "default"
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    temperature: Optional[float] = 1.0
    top_p: Optional[float] = 1.0
    max_tokens: Optional[int] = None
    presence_penalty: Optional[float] = 0.0
    frequency_penalty: Optional[float] = 0.0
    stop: Optional[Union[str, List[str]]] = None
    response_format: Optional[Dict[str, Any]] = None
    user: Optional[str] = None


class CompletionRequest(BaseModel):
    model: str
    prompt: Union[str, List[str]]
    stream: bool = False
    agent_id: Optional[str] = "default"
    suffix: Optional[str] = None
    max_tokens: Optional[int] = 16
    temperature: Optional[float] = 1.0
    top_p: Optional[float] = 1.0
    n: Optional[int] = 1
    logprobs: Optional[int] = None
    stop: Optional[Union[str, List[str]]] = None
    user: Optional[str] = None


class ChatCompletionResponse(BaseModel):
    id: str
    choices: List[Dict[str, Any]]
    model: str
    usage: Dict[str, int]


@router.get("/models")
async def list_models():
    # Return available models
    models = [{"id": mid, "object": "model"} for mid in load_balancer.get_models()]

    # Identify as RealityRouter and expose aggregate capabilities
    all_caps = {"supports_tools": False, "supports_logprobs": False}
    for mid in load_balancer.get_models():
        caps = capability_manager.get_capabilities(mid)
        if caps:
            if caps.get("supports_tools"):
                all_caps["supports_tools"] = True
            if caps.get("supports_logprobs"):
                all_caps["supports_logprobs"] = True

    models.insert(
        0,
        {
            "id": "RealityRouter",
            "object": "model",
            "owned_by": "confidentia-ai",
            "capabilities": all_caps,
        },
    )

    return {"data": models}


@router.get("/.well-known/agent-card.json")
async def get_agent_card():
    """Expose RealityRouter capabilities for dynamic agent discovery"""
    discovered_models = load_balancer.get_models()
    supports_tools = any(
        capability_manager.get_capabilities(m).get("supports_tools", False)
        for m in discovered_models
        if capability_manager.get_capabilities(m)
    )

    contexts = []
    for m in discovered_models:
        tokens = router_core.models.get(m, {}).get("max_input_tokens")
        contexts.append(tokens if tokens is not None else 8192)
    max_context = max(contexts) if contexts else 8192

    return {
        "name": "RealityRouter",
        "description": "Intelligent routing system for LLM requests with MCP support",
        "version": "0.0.10",
        "max_input_tokens": max_context,
        "capabilities": {
            "routing_strategies": ["expected_utility", "round_robin", "weighted"],
            "mcp_translation": True,
            "dynamic_probing": True,
            "supported_features": {
                "tools": supports_tools,
                "sentiment_feedback": True,
            },
            "mcp_tools": [
                {
                    "name": "codebase-edit",
                    "description": "Edit codebase across multiple files",
                },
                {
                    "name": "filesystem-search",
                    "description": "Search for files and content in the filesystem",
                },
                {
                    "name": "mcp-proxy",
                    "description": "Proxy requests to other MCP servers",
                },
            ],
        },
        "endpoints": {
            "chat_completions": "/v1/chat/completions",
            "models": "/v1/models",
            "metrics": "/metrics",
        },
    }


def calculate_savings(core, chosen_model_id, usage):
    if not core.models:
        return 0.0, 0.0

    most_expensive_model_id = None
    max_cost_rate = -1.0
    for mid, info in core.models.items():
        cost_rate = info.get("cost", 0.0)
        if cost_rate > max_cost_rate:
            max_cost_rate = cost_rate
            most_expensive_model_id = mid

    if not most_expensive_model_id:
        return 0.0, 0.0

    prompt_tokens = usage.get("prompt_tokens", 0) if isinstance(usage, dict) else 0
    completion_tokens = usage.get("completion_tokens", 0) if isinstance(usage, dict) else 0

    def get_model_cost(info, p_tok, c_tok):
        p_cost = info.get("prompt_cost", info.get("cost", 0.0))
        c_cost = info.get("completion_cost", info.get("cost", 0.0))
        return (p_tok * p_cost / 1000.0) + (c_tok * c_cost / 1000.0)

    chosen_info = core.models.get(chosen_model_id)
    if not chosen_info:
        return 0.0, 0.0

    chosen_cost = get_model_cost(chosen_info, prompt_tokens, completion_tokens)

    flagship_info = core.models.get(most_expensive_model_id)
    flagship_cost = get_model_cost(flagship_info, prompt_tokens, completion_tokens)

    saved = max(0.0, flagship_cost - chosen_cost)
    return chosen_cost, saved


def _anthropic_adapter():
    """
    LiteLLM's Anthropic<->OpenAI adapter, imported on demand.

    Lazy on purpose: this is a LiteLLM internal rather than a stable public
    interface, so if a future release moves it only /v1/messages degrades to a
    501 instead of the router failing to start.
    """
    try:
        from litellm.llms.anthropic.messages.adapters.transformation import (
            LiteLLMAnthropicMessagesAdapter,
        )
    except ImportError:
        from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
            LiteLLMAnthropicMessagesAdapter,
        )
    return LiteLLMAnthropicMessagesAdapter()


def _anthropic_query_text(messages: List[Dict[str, Any]]) -> str:
    """Text of the most recent user turn, used as the routing query.

    Skips turns that carry only tool_result blocks, which are machine output
    rather than a question worth routing on.
    """
    for msg in reversed(messages or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            if content.strip():
                return content
            continue
        if isinstance(content, list):
            text = "".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if text:
                return text
    return ""


def _extract_session_hint(fastapi_request: Request, user: Optional[str] = None) -> Optional[str]:
    """Client-side conversation/session identity for feedback isolation.

    Precedence: X-Session-ID / X-Conversation-ID headers, then the OpenAI
    `user` field, then Anthropic `metadata.user_id`.
    """
    for header in ("X-Session-ID", "X-Conversation-ID"):
        val = fastapi_request.headers.get(header)
        if val:
            return str(val)
    if user:
        return str(user)
    return None


def _anthropic_response_from_routing(adapter, routing_rsp, tool_name_mapping):
    """Convert the router's chat-completions style result into an Anthropic
    Messages response. Returns (response_dict, openai_style_usage)."""
    import litellm

    payload = routing_rsp.response if isinstance(routing_rsp.response, dict) else {}
    tool_calls = payload.get("tool_calls") or None

    message: Dict[str, Any] = {
        "role": "assistant",
        "content": payload.get("text", "") or payload.get("reasoning_content", "") or None,
    }
    if tool_calls:
        message["tool_calls"] = tool_calls

    usage = payload.get("usage", {}) or {}
    # A turn that produced tool calls must end as tool_use, or Anthropic clients
    # will not execute them -- some providers report "stop" alongside tool calls.
    finish_reason = "tool_calls" if tool_calls else (payload.get("finish_reason") or "stop")

    chat_completion = {
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": routing_rsp.model_id,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
        },
    }

    resp = adapter.translate_openai_response_to_anthropic(
        litellm.ModelResponse(**chat_completion),
        tool_name_mapping=tool_name_mapping or None,
    )
    out = resp.model_dump() if hasattr(resp, "model_dump") else dict(resp)
    for block in out.get("content") or []:
        if isinstance(block, dict) and block.get("provider_specific_fields") is None:
            block.pop("provider_specific_fields", None)
    # Report the model the router actually chose, not the requested alias.
    out["model"] = routing_rsp.model_id
    return out, usage


def _anthropic_sse_events(resp: Dict[str, Any]):
    """Replay a finished Anthropic response as the SSE sequence clients expect.

    The router resolves the whole answer before replying (it forces
    stream=False on the provider call so the routing logic can score the
    result), so there is no token stream to forward. This emits the ordered
    Messages event sequence over the completed object -- including tool_use
    blocks, as an input_json_delta, which the previous hand-written stream
    never emitted at all.
    """

    def ev(name: str, payload: Dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(payload)}\n\n"

    usage = resp.get("usage") or {}
    start = {
        **resp,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("input_tokens", 0), "output_tokens": 0},
    }
    yield ev("message_start", {"type": "message_start", "message": start})

    blocks = [
        b
        for b in (resp.get("content") or [])
        if isinstance(b, dict) and b.get("type") in ("text", "tool_use")
    ]
    for i, block in enumerate(blocks):
        if block["type"] == "text":
            yield ev(
                "content_block_start",
                {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
            )
            if block.get("text"):
                yield ev(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": block["text"]}},
                )
        else:
            yield ev(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "tool_use", "id": block.get("id"), "name": block.get("name"), "input": {}},
                },
            )
            yield ev(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})},
                },
            )
        yield ev("content_block_stop", {"type": "content_block_stop", "index": i})

    yield ev(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": resp.get("stop_reason"), "stop_sequence": None},
            "usage": {"output_tokens": usage.get("output_tokens", 0)},
        },
    )
    yield ev("message_stop", {"type": "message_stop"})


@router.post("/messages")
async def anthropic_messages(
    fastapi_request: Request,
    Authorization: str = Header(None),
):
    """Anthropic Messages API, used by Claude Code and the Anthropic SDKs.

    Request and response translation is delegated to LiteLLM's Anthropic
    adapter. The previous hand-written translation passed Anthropic-format tool
    definitions and tool_use / tool_result blocks straight through to providers
    that expect OpenAI format, and its streaming path emitted text only. Tool
    calls were therefore rejected (OpenAI: "Missing required parameter:
    'tools[0].type'"), leaked as raw provider markup (DeepSeek's DSML), or were
    silently dropped -- Claude Code could chat through the router but not use
    tools.
    """
    try:
        body = await fastapi_request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    try:
        adapter = _anthropic_adapter()
    except Exception as e:
        logger.error(f"Anthropic Messages API unavailable in this litellm build: {e}")
        raise HTTPException(
            status_code=501,
            detail="Anthropic Messages API support needs litellm's anthropic pass-through adapter",
        )

    try:
        stream = bool(body.get("stream", False))
        model = body.get("model", "auto")

        openai_req, tool_name_mapping = adapter.translate_anthropic_to_openai(body)
        openai_req = dict(openai_req)
        openai_messages = openai_req.get("messages", [])

        # Only what the client actually sent is forwarded. In particular there is
        # no invented temperature: the old default of 0.7 was rejected by GPT-5
        # family models, which accept only 1, and Anthropic's own default is 1.0.
        parameters: Dict[str, Any] = {
            "model": model,
            "messages": openai_messages,
            "stream": stream,
        }
        for key in ("tools", "tool_choice", "max_tokens", "temperature", "top_p", "stop"):
            if openai_req.get(key) is not None:
                parameters[key] = openai_req[key]

        routing_req = RoutingRequest(
            query=_anthropic_query_text(body.get("messages", [])),
            agent_id=resolve_agent_id(
                None,
                fastapi_request.headers,
                messages=openai_messages,
            ),
            parameters=parameters,
            authorization=Authorization,
            session_hint=_extract_session_hint(
                fastapi_request,
                user=(body.get("metadata") or {}).get("user_id"),
            ),
        )

        core = router_core
        settings = get_settings()
        strategy = body.get("strategy") or settings.default_strategy

        if stream:

            async def anthropic_stream_generator():
                routing_task = asyncio.create_task(core.route_request(routing_req))

                while not routing_task.done():
                    yield "event: ping\ndata: {}\n\n"
                    await asyncio.sleep(2)

                try:
                    routing_rsp = await routing_task
                    resp, _ = _anthropic_response_from_routing(
                        adapter, routing_rsp, tool_name_mapping
                    )
                except Exception as e:
                    err_event = {
                        "type": "error",
                        "error": {"type": "api_error", "message": f"Routing failed: {str(e)}"},
                    }
                    yield f"event: error\ndata: {json.dumps(err_event)}\n\n"
                    return

                for chunk in _anthropic_sse_events(resp):
                    yield chunk

            headers_dict = {
                "X-RR-Model": "auto",
                "X-RR-Strategy": strategy,
                "X-RR-Cost": "0.000000",
                "X-RR-Saved": "0.000000",
            }
            return StreamingResponse(
                anthropic_stream_generator(),
                media_type="text/event-stream",
                headers=headers_dict,
            )

        routing_rsp = await core.route_request(routing_req)
        response_body, usage = _anthropic_response_from_routing(
            adapter, routing_rsp, tool_name_mapping
        )

        chosen_cost, saved = calculate_savings(core, routing_rsp.model_id, usage)
        headers_dict = {
            "X-RR-Model": routing_rsp.model_id,
            "X-RR-Strategy": strategy,
            "X-RR-Cost": f"{chosen_cost:.6f}",
            "X-RR-Saved": f"{saved:.6f}",
        }
        return JSONResponse(content=response_body, headers=headers_dict)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/chat/completions")
async def chat_completions(
    request: ChatCompletionRequest,
    fastapi_request: Request,
    Authorization: str = Header(None),
):
    try:
        # Map ChatCompletionRequest to RoutingRequest
        # Support agents that send messages as lists of content blocks
        last_msg = request.messages[-1] if request.messages else {"content": ""}
        content = last_msg.get("content", "")
        if isinstance(content, list):
            query_text = ""
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    query_text += block.get("text", "")
            if not query_text and content:
                query_text = str(content)
        else:
            query_text = str(content)

        routing_req = RoutingRequest(
            query=query_text,
            agent_id=resolve_agent_id(
                request.agent_id,
                fastapi_request.headers,
                messages=request.messages,
            ),
            # exclude_unset: forward only what the client actually sent. The
            # request models carry defaults (temperature=1.0, top_p=1.0,
            # presence_penalty=0.0, frequency_penalty=0.0) that were forwarded
            # to every provider as if the client had set them, and GPT-5
            # family models reject them -- so those models failed on every
            # request and the router fell through to its next choice.
            parameters=request.model_dump(exclude={"agent_id", "user"}, exclude_unset=True),
            authorization=Authorization,
            session_hint=_extract_session_hint(fastapi_request, user=request.user),
        )

        # Use the global router_core instance
        core = router_core

        # Streaming response handling (OpenAI SSE format)
        async def stream_generator():
            chunk_id = f"chatcmpl-{int(time.time())}"

            # Create a task for routing so we can send pings
            routing_task = asyncio.create_task(core.route_request(routing_req))

            while not routing_task.done():
                # Send a comment as keep-alive ping every 2 seconds
                # Some clients (like Hermes) use these to prevent timeouts
                yield ": ping\n\n"
                await asyncio.sleep(2)

            try:
                routing_rsp = await routing_task
            except Exception as e:
                error_chunk = {
                    "error": {
                        "message": f"Routing failed: {str(e)}",
                        "type": "server_error",
                        "param": None,
                        "code": None,
                    }
                }
                yield f"data: {json.dumps(error_chunk)}\n\n"
                yield "data: [DONE]\n\n"
                return

            # Extract content and tool calls
            content = (
                routing_rsp.response.get("text", "")
                if isinstance(routing_rsp.response, dict)
                else ""
            ) or (
                routing_rsp.response.get("reasoning_content", "")
                if isinstance(routing_rsp.response, dict)
                else ""
            )

            tool_calls = (
                routing_rsp.response.get("tool_calls")
                if isinstance(routing_rsp.response, dict)
                else None
            )

            finish_reason = (
                routing_rsp.response.get("finish_reason") or "stop"
                if isinstance(routing_rsp.response, dict)
                else "stop"
            )

            # Send the actual data chunk
            delta = {
                "role": "assistant",
                "content": content,
            }
            if tool_calls is not None:
                indexed_tool_calls = []
                for i, tc in enumerate(tool_calls):
                    tc_copy = tc.copy()
                    if "index" not in tc_copy:
                        tc_copy["index"] = i
                    indexed_tool_calls.append(tc_copy)
                delta["tool_calls"] = indexed_tool_calls

            logprobs = None
            if isinstance(routing_rsp.response, dict):
                raw_resp = routing_rsp.response.get("raw_response", {})
                if isinstance(raw_resp, dict):
                    choices = raw_resp.get("choices", [])
                    if isinstance(choices, list) and len(choices) > 0:
                        choice = choices[0]
                        if isinstance(choice, dict):
                            logprobs = choice.get("logprobs")

            chunk = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": routing_rsp.model_id,
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "logprobs": logprobs,
                        "finish_reason": finish_reason,
                    }
                ],
            }
            yield f"data: {json.dumps(chunk)}\n\n"

            usage = (
                routing_rsp.response.get("usage", {})
                if isinstance(routing_rsp.response, dict)
                else {}
            )
            if usage:
                if "prompt_tokens_details" not in usage:
                    usage["prompt_tokens_details"] = {"cached_tokens": 0}
                if "completion_tokens_details" not in usage:
                    usage["completion_tokens_details"] = {"reasoning_tokens": 0}
                usage_chunk = {
                    "id": chunk_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": routing_rsp.model_id,
                    "choices": [],
                    "usage": usage,
                }
                yield f"data: {json.dumps(usage_chunk)}\n\n"

            yield "data: [DONE]\n\n"

        if request.stream:
            return StreamingResponse(stream_generator(), media_type="text/event-stream")

        routing_rsp = await core.route_request(routing_req)

        # Ensure OpenAI compatibility for usage details
        usage = (
            routing_rsp.response.get("usage", {})
            if isinstance(routing_rsp.response, dict)
            else {}
        )
        if usage:
            if "prompt_tokens_details" not in usage:
                usage["prompt_tokens_details"] = {"cached_tokens": 0}
            if "completion_tokens_details" not in usage:
                usage["completion_tokens_details"] = {"reasoning_tokens": 0}

        message = {
            "role": "assistant",
            "content": (
                routing_rsp.response.get("text", "")
                if isinstance(routing_rsp.response, dict)
                else ""
            )
            or (
                routing_rsp.response.get("reasoning_content", "")
                if isinstance(routing_rsp.response, dict)
                else ""
            ),
        }
        tool_calls = (
            routing_rsp.response.get("tool_calls")
            if isinstance(routing_rsp.response, dict)
            else None
        )
        if tool_calls is not None:
            message["tool_calls"] = tool_calls

        logprobs = None
        if isinstance(routing_rsp.response, dict):
            raw_resp = routing_rsp.response.get("raw_response", {})
            if isinstance(raw_resp, dict):
                choices = raw_resp.get("choices", [])
                if isinstance(choices, list) and len(choices) > 0:
                    choice = choices[0]
                    if isinstance(choice, dict):
                        logprobs = choice.get("logprobs")

        chosen_cost, saved = calculate_savings(core, routing_rsp.model_id, usage)
        settings = get_settings()
        strategy = (request.parameters or {}).get("strategy") if hasattr(request, "parameters") else None
        if not strategy:
            strategy = (request.model_dump().get("strategy") if hasattr(request, "model_dump") else None)
        if not strategy:
            strategy = settings.default_strategy

        headers_dict = {
            "X-RR-Model": routing_rsp.model_id,
            "X-RR-Strategy": strategy,
            "X-RR-Cost": f"{chosen_cost:.6f}",
            "X-RR-Saved": f"{saved:.6f}",
        }

        return JSONResponse(
            content={
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": routing_rsp.model_id,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "logprobs": logprobs,
                        "finish_reason": (
                            routing_rsp.response.get("finish_reason") or "stop"
                            if isinstance(routing_rsp.response, dict)
                            else "stop"
                        ),
                    }
                ],
                "usage": usage,
            },
            headers=headers_dict
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/completions")
async def completions(
    request: CompletionRequest,
    fastapi_request: Request,
    Authorization: str = Header(None),
):
    try:
        # Map CompletionRequest to RoutingRequest
        prompt_text = (
            request.prompt
            if isinstance(request.prompt, str)
            else "\n".join(request.prompt)
        )
        routing_req = RoutingRequest(
            query=prompt_text,
            agent_id=resolve_agent_id(
                request.agent_id, fastapi_request.headers, prompt=prompt_text
            ),
            # Forward only what the client sent, as in /chat/completions --
            # except max_tokens, whose default of 16 is the OpenAI spec's own
            # default for this endpoint. Autocomplete-style clients rely on it;
            # dropping it would silently allow unbounded completions.
            parameters={
                "max_tokens": 16,
                **request.model_dump(
                    exclude={"agent_id", "user"}, exclude_unset=True
                ),
            },
            authorization=Authorization,
            session_hint=_extract_session_hint(fastapi_request, user=request.user),
        )

        core = router_core

        # Streaming response handling (OpenAI SSE format)
        async def stream_generator():
            chunk_id = f"cmpl-{int(time.time())}"

            # Send keep-alive pings during routing
            routing_task = asyncio.create_task(core.route_request(routing_req))

            while not routing_task.done():
                yield ": ping\n\n"
                await asyncio.sleep(2)

            try:
                routing_rsp = await routing_task
            except Exception as e:
                error_chunk = {
                    "error": {
                        "message": f"Routing failed: {str(e)}",
                        "type": "server_error",
                        "param": None,
                        "code": None,
                    }
                }
                yield f"data: {json.dumps(error_chunk)}\n\n"
                yield "data: [DONE]\n\n"
                return

            content = (
                routing_rsp.response.get("text", "")
                if isinstance(routing_rsp.response, dict)
                else ""
            ) or (
                routing_rsp.response.get("reasoning_content", "")
                if isinstance(routing_rsp.response, dict)
                else ""
            )

            finish_reason = (
                routing_rsp.response.get("finish_reason") or "stop"
                if isinstance(routing_rsp.response, dict)
                else "stop"
            )

            logprobs = None
            if isinstance(routing_rsp.response, dict):
                raw_resp = routing_rsp.response.get("raw_response", {})
                if isinstance(raw_resp, dict):
                    choices = raw_resp.get("choices", [])
                    if isinstance(choices, list) and len(choices) > 0:
                        choice = choices[0]
                        if isinstance(choice, dict):
                            logprobs = choice.get("logprobs")

            chunk = {
                "id": chunk_id,
                "object": "text_completion",
                "created": int(time.time()),
                "model": routing_rsp.model_id,
                "choices": [
                    {
                        "text": content,
                        "index": 0,
                        "logprobs": logprobs,
                        "finish_reason": finish_reason,
                    }
                ],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        if request.stream:
            return StreamingResponse(stream_generator(), media_type="text/event-stream")

        routing_rsp = await core.route_request(routing_req)

        # Ensure OpenAI compatibility for usage details
        usage = (
            routing_rsp.response.get("usage", {})
            if isinstance(routing_rsp.response, dict)
            else {}
        )
        if usage:
            if "prompt_tokens_details" not in usage:
                usage["prompt_tokens_details"] = {"cached_tokens": 0}
            if "completion_tokens_details" not in usage:
                usage["completion_tokens_details"] = {"reasoning_tokens": 0}

        logprobs = None
        if isinstance(routing_rsp.response, dict):
            raw_resp = routing_rsp.response.get("raw_response", {})
            if isinstance(raw_resp, dict):
                choices = raw_resp.get("choices", [])
                if isinstance(choices, list) and len(choices) > 0:
                    choice = choices[0]
                    if isinstance(choice, dict):
                        logprobs = choice.get("logprobs")

        return {
            "id": f"cmpl-{int(time.time())}",
            "object": "text_completion",
            "created": int(time.time()),
            "model": routing_rsp.model_id,
            "choices": [
                {
                    "text": (
                        routing_rsp.response.get("text", "")
                        if isinstance(routing_rsp.response, dict)
                        else ""
                    )
                    or (
                        routing_rsp.response.get("reasoning_content", "")
                        if isinstance(routing_rsp.response, dict)
                        else ""
                    ),
                    "index": 0,
                    "logprobs": logprobs,
                    "finish_reason": (
                        routing_rsp.response.get("finish_reason") or "stop"
                        if isinstance(routing_rsp.response, dict)
                        else "stop"
                    ),
                }
            ],
            "usage": usage,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- OpenAI Responses API ---------------------------------------------------
#
# Codex CLI and other current OpenAI clients speak the Responses API and no
# longer offer a chat-completions mode -- setting `wire_api = "chat"` is
# rejected outright by Codex 0.154. Without this endpoint those tools cannot
# use the router at all; they call /v1/responses and get a 404.
#
# This is purely additive. It reuses core.route_request() unchanged, so
# expected-utility scoring, cost accounting, agent detection and metrics
# behave exactly as they do for /chat/completions. No existing path is
# modified.
#
# The protocol translation is LiteLLM's. It ships a completion<->responses
# bridge precisely so a Responses API can be served on top of providers that
# only speak chat completions, which is every provider the router talks to --
# DeepSeek and Anthropic have no native Responses API, so proxying straight to
# litellm.aresponses() would not work here.
#
# The import is deliberately lazy. These are LiteLLM internals rather than a
# stable public interface, so if a future release moves them only this
# endpoint degrades to a 501 instead of the router failing to start.


class ResponsesRequest(BaseModel):
    """The part of an OpenAI Responses request the router acts on.

    Unknown fields are kept rather than rejected: clients send a long tail of
    optional parameters, and refusing them would break tools for no gain.
    """

    model: str = "auto"
    input: Union[str, List[Dict[str, Any]]] = ""
    instructions: Optional[str] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    stream: bool = False
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_output_tokens: Optional[int] = None
    previous_response_id: Optional[str] = None
    store: Optional[bool] = None
    metadata: Optional[Dict[str, Any]] = None
    agent_id: Optional[str] = "default"

    model_config = ConfigDict(extra="allow")


def _responses_transformer():
    """LiteLLM's responses<->completion bridge, imported on demand."""
    from litellm.responses.litellm_completion_transformation.transformation import (
        LiteLLMCompletionResponsesConfig,
    )

    return LiteLLMCompletionResponsesConfig


def _responses_query_text(messages: List[Dict[str, Any]]) -> str:
    """Text of the last user turn, used as the routing query."""
    for m in reversed(messages or []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            if content:
                return content
            continue
        if isinstance(content, list):
            text = " ".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("text")
            ).strip()
            if text:
                return text
    return ""


def _responses_sse_events(resp: Dict[str, Any]):
    """Replay a finished response as the SSE sequence a client expects.

    The router resolves the whole answer before replying -- it forces
    stream=False on the provider call so the routing logic can score the
    result -- so there is no token stream to forward. This emits the ordered
    event sequence over the completed object, the same approach
    /chat/completions already takes with its single synthetic chunk.
    """
    seq = 0

    def ev(name: str, payload: Dict[str, Any]) -> str:
        nonlocal seq
        body = {**payload, "type": name, "sequence_number": seq}
        seq += 1
        return f"event: {name}\ndata: {json.dumps(body)}\n\n"

    pending = {**resp, "status": "in_progress", "output": []}
    yield ev("response.created", {"response": pending})
    yield ev("response.in_progress", {"response": pending})

    for idx, item in enumerate(resp.get("output") or []):
        item_id = item.get("id") if isinstance(item, dict) else None
        item_type = item.get("type") if isinstance(item, dict) else None
        is_message = item_type == "message"
        is_call = item_type == "function_call"

        # Open every item in progress, as OpenAI does. A function call opens
        # with empty arguments; they arrive in the argument events below.
        opening = item
        if is_message or is_call:
            opening = {**item, "status": "in_progress"}
        if is_call:
            opening["arguments"] = ""
        yield ev("response.output_item.added", {"output_index": idx, "item": opening})

        if is_call:
            # Clients may build tool-call arguments only from these events.
            # OpenClaw's parser does: without them every call reached its
            # tools with {} arguments. Codex tolerated their absence.
            args = item.get("arguments") or ""
            base = {"item_id": item_id, "output_index": idx}
            if args:
                yield ev("response.function_call_arguments.delta", {**base, "delta": args})
            yield ev("response.function_call_arguments.done", {**base, "arguments": args})

        if is_message:
            for cidx, part in enumerate(item.get("content") or []):
                text = (part.get("text") or "") if isinstance(part, dict) else ""
                base = {
                    "item_id": item_id,
                    "output_index": idx,
                    "content_index": cidx,
                }
                yield ev(
                    "response.content_part.added",
                    {**base, "part": {"type": "output_text", "text": "", "annotations": []}},
                )
                if text:
                    yield ev("response.output_text.delta", {**base, "delta": text})
                yield ev("response.output_text.done", {**base, "text": text})
                yield ev("response.content_part.done", {**base, "part": part})

        yield ev("response.output_item.done", {"output_index": idx, "item": item})

    yield ev("response.completed", {"response": resp})


@router.post("/responses")
async def responses(
    request: ResponsesRequest,
    fastapi_request: Request,
    Authorization: str = Header(None),
):
    try:
        try:
            cfg = _responses_transformer()
        except Exception as e:
            logger.error(f"Responses API unavailable in this litellm build: {e}")
            raise HTTPException(
                status_code=501,
                detail=(
                    "Responses API support needs litellm's "
                    "responses/completion transformation module"
                ),
            )

        req_dict = request.model_dump(exclude_none=True)

        if request.previous_response_id:
            # The router keeps no server-side conversation store, so history
            # cannot be resumed by id. Clients that send the full input each
            # turn are unaffected; this is logged rather than rejected so a
            # stray id does not fail an otherwise valid request.
            logger.warning(
                "Responses: previous_response_id is not supported "
                "(no server-side conversation store); using supplied input only"
            )

        messages: List[Dict[str, Any]] = []
        if request.instructions:
            messages.append(
                cfg.transform_instructions_to_system_message(request.instructions)
            )
        messages.extend(
            cfg.transform_responses_api_input_to_messages(request.input, req_dict)
        )

        chat_tools = None
        if request.tools:
            chat_tools, _ = cfg.transform_responses_api_tools_to_chat_completion_tools(
                request.tools
            )

        params: Dict[str, Any] = {"messages": messages, "model": request.model}
        if chat_tools:
            params["tools"] = chat_tools
        if request.tool_choice is not None:
            params["tool_choice"] = request.tool_choice
        if request.temperature is not None:
            params["temperature"] = request.temperature
        if request.top_p is not None:
            params["top_p"] = request.top_p
        if request.max_output_tokens is not None:
            params["max_tokens"] = request.max_output_tokens

        routing_req = RoutingRequest(
            query=_responses_query_text(messages),
            agent_id=resolve_agent_id(
                request.agent_id, fastapi_request.headers, messages=messages
            ),
            parameters=params,
            authorization=Authorization,
            session_hint=_extract_session_hint(
                fastapi_request,
                user=(request.metadata or {}).get("user")
                or getattr(request, "user", None),
            ),
        )

        routing_rsp = await router_core.route_request(routing_req)
        payload = (
            routing_rsp.response if isinstance(routing_rsp.response, dict) else {}
        )

        message: Dict[str, Any] = {
            "role": "assistant",
            "content": payload.get("text", "") or payload.get("reasoning_content", ""),
        }
        if payload.get("tool_calls") is not None:
            message["tool_calls"] = payload["tool_calls"]

        chat_completion = {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": routing_rsp.model_id,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": payload.get("finish_reason") or "stop",
                }
            ],
            "usage": payload.get("usage", {}) or {},
        }

        responses_obj = cfg.transform_chat_completion_response_to_responses_api_response(
            request_input=request.input,
            responses_api_request=req_dict,
            chat_completion_response=chat_completion,
        )
        result = (
            responses_obj.model_dump()
            if hasattr(responses_obj, "model_dump")
            else dict(responses_obj)
        )
        # Report the model the router actually chose, not the requested alias.
        result["model"] = routing_rsp.model_id

        # A tool-call-only reply comes back from the conversion with an empty
        # message item (text None) ahead of the calls. OpenAI sends no such
        # item; clients render it as a blank assistant turn, so drop it.
        def _empty_message(item: Any) -> bool:
            return (
                isinstance(item, dict)
                and item.get("type") == "message"
                and not any(
                    isinstance(c, dict) and c.get("text")
                    for c in item.get("content") or []
                )
            )

        output_items = result.get("output") or []
        if any(not _empty_message(i) for i in output_items):
            result["output"] = [i for i in output_items if not _empty_message(i)]

        if not request.stream:
            return result

        async def stream_generator():
            for chunk in _responses_sse_events(result):
                yield chunk

        return StreamingResponse(
            stream_generator(), media_type="text/event-stream"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Responses API error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
