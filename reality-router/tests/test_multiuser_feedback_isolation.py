"""Deterministic multi-user feedback isolation regression tests (rr-multiuser-01b).

These lock in the conversation-scoped feedback attribution introduced in
rr-multiuser-01a: sentiment, tool-observation feedback and sticky sessions
must never cross user/conversation boundaries even when clients send
identical headers (User-Agent, Authorization) and identical prompts.

All tests run fully offline against the global `router_core` with simulated
adapters and a mocked RealitySignal (Snap/Ladder) endpoint, following the
pattern established by `test_positive_feedback.py`.
"""

import hashlib
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from src.config.settings import get_settings
from src.main import app
from src.models.database import Base, RoutingLog, SessionLocal, init_db, utcnow
from src.models.routing import RoutingRequest
from src.router.core import RouterCore, router_core
from tests.conftest import MockHTTPXResponse

client = TestClient(app)

USER_AGENT = "isolation-sim-agent/1.0"
AUTH_HEADER = "Bearer isolation-sim-key"

RUN_TESTS_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "run_tests",
            "description": "Run unit tests",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
        },
    }
]


def _delete_logs_for_model(model_id: str) -> None:
    db = SessionLocal()
    try:
        db.query(RoutingLog).filter(RoutingLog.model_id == model_id).delete()
        db.commit()
    finally:
        db.close()


def _snapshot_router_state():
    settings = get_settings()
    return {
        "models": dict(router_core.models),
        "adapters": dict(router_core.adapters),
        "is_model_healthy": router_core.load_balancer.is_model_healthy,
        "reality_routing_url": settings.reality_routing_url,
        "reality_rerouting_url": settings.reality_rerouting_url,
        "reality_check_token": settings.reality_check_token,
        "reality_check_provider": settings.reality_check_provider,
        "default_strategy": settings.default_strategy,
        "sentiment_model_id": settings.sentiment_model_id,
        "enable_sticky_sessions": settings.enable_sticky_sessions,
    }


def _restore_router_state(snap):
    settings = get_settings()
    router_core.models = snap["models"]
    router_core.adapters = snap["adapters"]
    router_core.load_balancer.is_model_healthy = snap["is_model_healthy"]
    settings.reality_routing_url = snap["reality_routing_url"]
    settings.reality_rerouting_url = snap["reality_rerouting_url"]
    settings.reality_check_token = snap["reality_check_token"]
    settings.reality_check_provider = snap["reality_check_provider"]
    settings.default_strategy = snap["default_strategy"]
    settings.sentiment_model_id = snap["sentiment_model_id"]
    settings.enable_sticky_sessions = snap["enable_sticky_sessions"]
    router_core.trajectory_tracker.reset()


def _make_feedback_mock(decision_ids, feedback_posts):
    """Return an httpx.AsyncClient.post side effect.

    /decide returns the next decision id, /feedback records payloads.
    """
    remaining = iter(list(decision_ids))
    fallback = decision_ids[-1]

    async def mock_httpx_post(url, json=None, headers=None, timeout=None, **kwargs):
        if url.endswith("/decide"):
            decision_id = next(remaining, fallback)
            return MockHTTPXResponse({"prob_true": 0.9, "decision_id": decision_id})
        if url.endswith("/feedback"):
            feedback_posts.append((url, json))
            return MockHTTPXResponse({"status": "ok"})
        return MockHTTPXResponse({})

    return mock_httpx_post


def _logs_for_model(model_id):
    db = SessionLocal()
    try:
        return (
            db.query(RoutingLog)
            .filter(RoutingLog.model_id == model_id)
            .order_by(RoutingLog.id.asc())
            .all()
        )
    finally:
        db.close()


def _chat_side_effect(responses):
    return [
        {
            "text": text,
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
        }
        if isinstance(text, str)
        else text
        for text in responses
    ]


def test_interleaved_users_same_agent_id_isolated_sentiment_feedback():
    """Identical headers/prompts from two users: praise/rejection credit only
    each user's own Turn 1 row, and /metrics/history shows distinct scopes."""
    model_id = "sim-iso-sentiment-model"
    agent_id = "sim-iso-sentiment-agent"
    sentiment_model_id = "sim-iso-sentiment-sentiment"
    _delete_logs_for_model(model_id)
    snap = _snapshot_router_state()

    try:
        settings = get_settings()
        settings.reality_routing_url = "http://127.0.0.1:18081"
        settings.reality_rerouting_url = "http://127.0.0.1:18082"
        settings.reality_check_token = "local_unauthenticated"
        settings.reality_check_provider = "Enterprise"
        settings.default_strategy = "expected_utility"
        settings.sentiment_model_id = sentiment_model_id
        settings.enable_sticky_sessions = False

        router_core.models = {
            model_id: {
                "name": "Simulated Isolation Model",
                "cost": 0.001,
                "time": 0.5,
                "probability": 0.85,
                "supports_function_calling": True,
            }
        }
        chat_adapter = AsyncMock()
        chat_adapter.forward_request.side_effect = _chat_side_effect(
            [
                "Turn 1 reply alpha!",
                "Turn 1 reply beta!",
                "Glad that helped!",
                "Working on it!",
            ]
        )
        sentiment_adapter = AsyncMock()
        sentiment_adapter.forward_request.side_effect = [
            {"text": "happy"},
            {"text": "unhappy"},
        ]
        router_core.adapters = {
            model_id: chat_adapter,
            sentiment_model_id: sentiment_adapter,
        }
        router_core.load_balancer.is_model_healthy = MagicMock(return_value=True)

        feedback_posts = []
        mock_post = _make_feedback_mock([901, 902], feedback_posts)

        common_headers = {"User-Agent": USER_AGENT, "Authorization": AUTH_HEADER}
        shared_system = {"role": "system", "content": "You are a helpful assistant."}

        with patch("httpx.AsyncClient.post", side_effect=mock_post):
            # Turn 1: User A (session-hinted scope A)
            r_a1 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-A",
                    "messages": [shared_system, {"role": "user", "content": "How do I sort a list?"}],
                },
                headers=common_headers,
            )
            assert r_a1.status_code == 200

            # Turn 1: User B (different user scope, same headers/prompt)
            r_b1 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-B",
                    "messages": [shared_system, {"role": "user", "content": "How do I sort a list?"}],
                },
                headers=common_headers,
            )
            assert r_b1.status_code == 200

            # Turn 2: User A positive follow-up
            r_a2 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-A",
                    "messages": [
                        shared_system,
                        {"role": "user", "content": "How do I sort a list?"},
                        {"role": "assistant", "content": "Turn 1 reply alpha!"},
                        {"role": "user", "content": "Thanks, that worked perfectly!"},
                    ],
                },
                headers=common_headers,
            )
            assert r_a2.status_code == 200

            # Turn 2: User B negative follow-up
            r_b2 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-B",
                    "messages": [
                        shared_system,
                        {"role": "user", "content": "How do I sort a list?"},
                        {"role": "assistant", "content": "Turn 1 reply beta!"},
                        {"role": "user", "content": "No, that is wrong, please redo it."},
                    ],
                },
                headers=common_headers,
            )
            assert r_b2.status_code == 200

        logs = _logs_for_model(model_id)
        assert len(logs) == 4

        # Turn 1 rows: A first, B second; both unrated so far.
        a1, b1, a2, b2 = logs
        assert a1.reality_check_id == "901"
        assert b1.reality_check_id == "902"

        # The positive follow-up credits ONLY user A's turn; the negative
        # follow-up credits ONLY user B's turn.
        assert a1.user_sentiment == "happy"
        assert b1.user_sentiment == "unhappy"
        # Turn 2 rows themselves never inherit feedback.
        assert a2.user_sentiment is None
        assert b2.user_sentiment is None

        # Distinct conversation scopes for the two users on Turn 1. Follow-up
        # turns legitimately re-scope (the key includes the first user text),
        # so we assert cross-user distinctness rather than turn-to-turn equality.
        assert a1.conversation_key and b1.conversation_key
        assert a1.conversation_key != b1.conversation_key
        assert a2.conversation_key != b1.conversation_key
        assert b2.conversation_key != a1.conversation_key

        # Feedback payloads target exactly the right decisions.
        assert any(
            payload == {"decision_id": 901, "feedback": 1}
            for _, payload in feedback_posts
        )
        assert any(
            payload == {"decision_id": 902, "feedback": 0}
            for _, payload in feedback_posts
        )
        assert len(feedback_posts) == 2

        # /metrics/history exposes the distinct scopes and matching RC ids.
        hist = client.get("/metrics/history", params={"limit": 100})
        assert hist.status_code == 200
        rows = {
            r["id"]: r
            for r in hist.json()
            if r["model_id"] == model_id
        }
        assert rows[a1.id]["conversation_key"] == a1.conversation_key
        assert rows[b1.id]["conversation_key"] == b1.conversation_key
        assert rows[a1.id]["conversation_key"] != rows[b1.id]["conversation_key"]
        assert rows[a1.id]["reality_check_id"] == "901"
        assert rows[b1.id]["reality_check_id"] == "902"
    finally:
        _restore_router_state(snap)
        _delete_logs_for_model(model_id)


def test_same_opening_prompt_disambiguated_by_auth_and_turn_fingerprint():
    """(a) Same prompt with different auth/session hints -> distinct keys.
    (b) Same prompt+headers with distinct replies -> fingerprint links turns."""
    model_id = "sim-iso-fingerprint-model"
    agent_id = "sim-iso-fingerprint-agent"
    sentiment_model_id = "sim-iso-fingerprint-sentiment"
    _delete_logs_for_model(model_id)
    snap = _snapshot_router_state()

    try:
        settings = get_settings()
        settings.reality_routing_url = "http://127.0.0.1:18081"
        settings.reality_rerouting_url = "http://127.0.0.1:18082"
        settings.reality_check_token = "local_unauthenticated"
        settings.reality_check_provider = "Enterprise"
        settings.default_strategy = "expected_utility"
        settings.sentiment_model_id = sentiment_model_id
        settings.enable_sticky_sessions = False

        router_core.models = {
            model_id: {
                "name": "Simulated Fingerprint Model",
                "cost": 0.001,
                "time": 0.5,
                "probability": 0.85,
                "supports_function_calling": True,
            }
        }
        chat_adapter = AsyncMock()
        chat_adapter.forward_request.side_effect = _chat_side_effect(
            [
                "Reply A variant",          # r1: different auth
                "Reply B variant",          # r2: different auth
                "Reply A user hint",        # r3: different user hint
                "Reply B user hint",        # r4: different user hint
                "Thanks again for the quicksort explanation!",  # r5: follow-up reply
            ]
        )
        sentiment_adapter = AsyncMock()
        sentiment_adapter.forward_request.return_value = {"text": "happy"}
        router_core.adapters = {
            model_id: chat_adapter,
            sentiment_model_id: sentiment_adapter,
        }
        router_core.load_balancer.is_model_healthy = MagicMock(return_value=True)

        feedback_posts = []
        mock_post = _make_feedback_mock([811, 812, 813, 814, 815], feedback_posts)

        shared_system = {"role": "system", "content": "You are a helpful assistant."}
        opening = {"role": "user", "content": "Explain quicksort."}

        with patch("httpx.AsyncClient.post", side_effect=mock_post):
            # (a) Same opening prompt, different Authorization -> distinct key.
            r1 = client.post(
                "/v1/chat/completions",
                json={"model": model_id, "agent_id": agent_id, "messages": [shared_system, opening]},
                headers={"User-Agent": USER_AGENT, "Authorization": "Bearer user-one-key"},
            )
            assert r1.status_code == 200

            r2 = client.post(
                "/v1/chat/completions",
                json={"model": model_id, "agent_id": agent_id, "messages": [shared_system, opening]},
                headers={"User-Agent": USER_AGENT, "Authorization": "Bearer user-two-key"},
            )
            assert r2.status_code == 200

            # Same opening prompt, same auth, different OpenAI `user` -> distinct key.
            r3 = client.post(
                "/v1/chat/completions",
                json={"model": model_id, "agent_id": agent_id, "user": "chat-A", "messages": [shared_system, opening]},
                headers={"User-Agent": USER_AGENT, "Authorization": AUTH_HEADER},
            )
            assert r3.status_code == 200

            r4 = client.post(
                "/v1/chat/completions",
                json={"model": model_id, "agent_id": agent_id, "user": "chat-B", "messages": [shared_system, opening]},
                headers={"User-Agent": USER_AGENT, "Authorization": AUTH_HEADER},
            )
            assert r4.status_code == 200

            # (b) Identical prompt AND auth, distinct replies: the follow-up
            # arrives in its own (new) conversation scope, so conversation-key
            # lookup finds nothing; the unique assistant-reply fingerprint of
            # "Reply A variant" must link Turn 2 back to Turn 1 A.
            r5 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "messages": [
                        {"role": "system", "content": "A different system prompt for scope isolation."},
                        {"role": "user", "content": "Explain quicksort."},
                        {"role": "assistant", "content": "Reply A variant"},
                        {"role": "user", "content": "Thanks, that worked!"},
                    ],
                },
                headers={"User-Agent": USER_AGENT, "Authorization": AUTH_HEADER},
            )
            assert r5.status_code == 200

        logs = _logs_for_model(model_id)
        assert len(logs) == 5

        a_auth, b_auth, a_user, b_user, a_follow = logs

        # (a) Authorization-distinguished rows have distinct conversation keys
        # even though prompt, agent_id and headers are otherwise identical.
        assert a_auth.conversation_key != b_auth.conversation_key
        # Session/user-hint-distinguished rows likewise.
        assert a_user.conversation_key != b_user.conversation_key
        # And all four opening rows differ pairwise.
        keys = {a_auth.conversation_key, b_auth.conversation_key, a_user.conversation_key, b_user.conversation_key}
        assert len(keys) == 4

        # (b) The Turn 2 follow-up lands in a brand-new conversation scope
        # (different system prompt), so the conversation-key lookup finds
        # nothing. Attribution succeeds ONLY via the unique assistant-reply
        # fingerprint: "Reply A variant" was produced once, so Turn 1 A is
        # credited (decision 811) and nothing else.
        assert a_follow.reality_check_id == "815"
        assert a_follow.conversation_key not in {
            a_auth.conversation_key,
            b_auth.conversation_key,
            a_user.conversation_key,
            b_user.conversation_key,
        }
        assert a_auth.user_sentiment == "happy"
        assert b_auth.user_sentiment is None
        assert a_user.user_sentiment is None
        assert b_user.user_sentiment is None
        assert feedback_posts == [
            ("http://127.0.0.1:18081/feedback", {"decision_id": 811, "feedback": 1})
        ]

        # Sanity: the fingerprint machinery itself is deterministic and
        # reply-dependent.
        fp_a = RouterCore._compute_response_fingerprint({"text": "Reply A variant", "tool_calls": []})
        fp_b = RouterCore._compute_response_fingerprint({"text": "Reply B variant", "tool_calls": []})
        assert fp_a and fp_b and fp_a != fp_b
        assert RouterCore._extract_prev_turn_fingerprint(
            RoutingRequest(query="x", parameters={"messages": [{"role": "assistant", "content": "Reply A variant"}]})
        ) == fp_a
    finally:
        _restore_router_state(snap)
        _delete_logs_for_model(model_id)


def test_interleaved_tool_agents_observation_and_trajectory_isolation():
    """Tool observation from Agent A credits A's decision only, and repeated
    failures escalate only A's conversation trajectory."""
    model_id = "sim-iso-tool-model"
    agent_id = "sim-iso-tool-agent"
    _delete_logs_for_model(model_id)
    snap = _snapshot_router_state()

    try:
        settings = get_settings()
        settings.reality_routing_url = "http://127.0.0.1:18081"
        settings.reality_rerouting_url = "http://127.0.0.1:18082"
        settings.reality_check_token = "local_unauthenticated"
        settings.reality_check_provider = "Enterprise"
        settings.default_strategy = "expected_utility"
        settings.enable_sticky_sessions = False

        router_core.models = {
            model_id: {
                "name": "Simulated Tool Isolation Model",
                "cost": 0.001,
                "time": 0.5,
                "probability": 0.9,
                "supports_function_calling": True,
            }
        }
        chat_adapter = AsyncMock()
        chat_adapter.forward_request.side_effect = _chat_side_effect(
            [
                # A turn 1: tool call (call_A1)
                {
                    "text": "",
                    "finish_reason": "tool_calls",
                    "tool_calls": [
                        {
                            "id": "call_A1",
                            "type": "function",
                            "function": {"name": "run_tests", "arguments": '{"target": "unit"}'},
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
                },
                # B turn 1: tool call (call_B1)
                {
                    "text": "",
                    "finish_reason": "tool_calls",
                    "tool_calls": [
                        {
                            "id": "call_B1",
                            "type": "function",
                            "function": {"name": "run_tests", "arguments": '{"target": "unit"}'},
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
                },
                # A observation turn: successful tool result
                {"text": "All tests passed, here is the summary.", "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}},
                # B turn 2: another tool call in B's own conversation
                {
                    "text": "",
                    "finish_reason": "tool_calls",
                    "tool_calls": [
                        {
                            "id": "call_B2",
                            "type": "function",
                            "function": {"name": "run_tests", "arguments": '{"target": "unit"}'},
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                },
            ]
        )
        router_core.adapters = {model_id: chat_adapter}
        router_core.load_balancer.is_model_healthy = MagicMock(return_value=True)

        feedback_posts = []
        decide_remaining = iter([701, 702, 702, 703])
        decide_fallback = 703

        async def mock_httpx_post(url, json=None, headers=None, timeout=None, **kwargs):
            if url.endswith("/decide"):
                decision_id = next(decide_remaining, decide_fallback)
                return MockHTTPXResponse({"prob_true": 0.9, "decision_id": decision_id})
            if url.endswith("/feedback"):
                feedback_posts.append((url, json))
                return MockHTTPXResponse({"status": "ok"})
            return MockHTTPXResponse({})

        common_headers = {"User-Agent": USER_AGENT}
        shared_system = {"role": "system", "content": "You are a coding agent."}

        with patch("httpx.AsyncClient.post", side_effect=mock_httpx_post):
            # A turn 1: tool call (decision 701)
            t_a1 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "agent-A",
                    "tools": RUN_TESTS_TOOL,
                    "messages": [shared_system, {"role": "user", "content": "Run the unit tests"}],
                },
                headers=common_headers,
            )
            assert t_a1.status_code == 200

            # B turn 1: tool call (decision 702)
            t_b1 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "agent-B",
                    "tools": RUN_TESTS_TOOL,
                    "messages": [shared_system, {"role": "user", "content": "Run the unit tests"}],
                },
                headers=common_headers,
            )
            assert t_b1.status_code == 200

            # A observation turn: successful tool result for A's tool call
            t_a2 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "agent-A",
                    "tools": RUN_TESTS_TOOL,
                    "messages": [
                        shared_system,
                        {"role": "user", "content": "Run the unit tests"},
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_A1",
                                    "type": "function",
                                    "function": {"name": "run_tests", "arguments": '{"target": "unit"}'},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call_A1", "content": "Exit code: 0\nAll tests passed"},
                    ],
                },
                headers=common_headers,
            )
            assert t_a2.status_code == 200

            # B turn 2: another tool call in B's own conversation
            t_b2 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "agent-B",
                    "tools": RUN_TESTS_TOOL,
                    "messages": [shared_system, {"role": "user", "content": "Run the unit tests again"}],
                },
                headers=common_headers,
            )
            assert t_b2.status_code == 200

        logs = _logs_for_model(model_id)
        assert len(logs) == 4
        a1, b1, a2, b2 = logs

        # A's tool call was credited to A's decision, not B's.
        assert a1.reality_check_id == "701"
        assert b1.reality_check_id == "702"
        assert a1.user_sentiment == "observation_success"
        assert b1.user_sentiment is None
        # A's observation follow-up shares A's conversation scope (same first
        # user text). B's later turn opens a differently-worded prompt, so it
        # lands in its own scope -- never A's, and never credited to A.
        assert a2.conversation_key == a1.conversation_key
        assert b2.conversation_key != a1.conversation_key
        assert b2.conversation_key != a2.conversation_key

        # Feedback attribution: each tool-call turn produces its own
        # auto-positive tool feedback for its own decision, and the
        # observation success is credited only to A's decision.
        # Every tool-call turn produces its own auto-positive tool feedback
        # (701: A's turn 1, 702: B's turn 1, 703: B's turn 2). The observation
        # success is additionally credited to A's decision 701 with the
        # observation reason. Crucially, no POST may attach the observation
        # reason to any decision other than A's own 701.
        assert any(
            payload == {
                "decision_id": 701,
                "feedback": 1,
                "reason": "observation_success",
            }
            for _, payload in feedback_posts
        )
        assert all(
            payload.get("reason") != "observation_success"
            or payload.get("decision_id") == 701
            for _, payload in feedback_posts
        )
        # A's unrated turn 1 was never credited to B: B's rows never carry the
        # observation reason.
        assert b1.user_sentiment is None

        # Trajectory isolation: record repeated failures directly under A's
        # conversation key (as route_request does) and check escalation.
        conv_a = a1.conversation_key
        conv_b = b1.conversation_key
        assert conv_a != conv_b
        tracker = router_core.trajectory_tracker
        tracker.record_observation("failure", conv_a)
        tracker.record_observation("failure", conv_a)
        assert tracker.should_escalate(conv_a) is True
        assert tracker.should_escalate(conv_b) is False
        # B's own conversation is untouched by A's failures.
        assert tracker.get_session_state(conv_b)["consecutive_failures"] == 0
    finally:
        _restore_router_state(snap)
        _delete_logs_for_model(model_id)


def test_unmatched_foreign_followup_never_poisons_other_user_log():
    """A follow-up whose assistant turn is not in any log must not rate any
    other user's row on the same agent_id."""
    model_id = "sim-iso-unmatched-model"
    agent_id = "sim-iso-unmatched-agent"
    sentiment_model_id = "sim-iso-unmatched-sentiment"
    _delete_logs_for_model(model_id)
    snap = _snapshot_router_state()

    try:
        settings = get_settings()
        settings.reality_routing_url = "http://127.0.0.1:18081"
        settings.reality_rerouting_url = "http://127.0.0.1:18082"
        settings.reality_check_token = "local_unauthenticated"
        settings.reality_check_provider = "Enterprise"
        settings.default_strategy = "expected_utility"
        settings.sentiment_model_id = sentiment_model_id
        settings.enable_sticky_sessions = False

        router_core.models = {
            model_id: {
                "name": "Simulated Unmatched Model",
                "cost": 0.001,
                "time": 0.5,
                "probability": 0.85,
                "supports_function_calling": True,
            }
        }
        chat_adapter = AsyncMock()
        chat_adapter.forward_request.side_effect = _chat_side_effect(
            [
                # B turn 1
                "B's original reply",
                # A turn 1
                "A's own reply",
                # A foreign follow-up (unlogged assistant turn)
                "Handled follow-up",
            ]
        )
        sentiment_adapter = AsyncMock()
        sentiment_adapter.forward_request.return_value = {"text": "unhappy"}
        router_core.adapters = {
            model_id: chat_adapter,
            sentiment_model_id: sentiment_adapter,
        }
        router_core.load_balancer.is_model_healthy = MagicMock(return_value=True)

        feedback_posts = []
        mock_post = _make_feedback_mock([851, 852, 853], feedback_posts)

        shared_system = {"role": "system", "content": "You are a helpful assistant."}
        common_headers = {"User-Agent": USER_AGENT}

        with patch("httpx.AsyncClient.post", side_effect=mock_post):
            # User B turn 1: logged, will stay unrated.
            r_b1 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-B",
                    "messages": [shared_system, {"role": "user", "content": "B's question"}],
                },
                headers=common_headers,
            )
            assert r_b1.status_code == 200

            # User A turn 1: logged, also stays unrated (A has no follow-up here).
            r_a1 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-A",
                    "messages": [shared_system, {"role": "user", "content": "A's question"}],
                },
                headers=common_headers,
            )
            assert r_a1.status_code == 200

            # User A sends a follow-up referencing an assistant turn that was
            # never logged (a foreign conversation on the same agent_id).
            r_a2 = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "user-A",
                    "messages": [
                        shared_system,
                        {"role": "user", "content": "Some other conversation"},
                        {"role": "assistant", "content": "An assistant reply that was never logged by this router"},
                        {"role": "user", "content": "No, that is wrong, please redo it."},
                    ],
                },
                headers=common_headers,
            )
            assert r_a2.status_code == 200

        logs = _logs_for_model(model_id)
        assert len(logs) == 3
        b1, a1, a2 = logs

        # Neither of the pre-existing unrated rows may be credited.
        assert b1.user_sentiment is None
        assert a1.user_sentiment is None
        assert a2.user_sentiment is None

        # Zero feedback POSTs to RealitySignal: nothing matched, nothing sent.
        assert feedback_posts == []
    finally:
        _restore_router_state(snap)
        _delete_logs_for_model(model_id)


def test_sticky_sessions_isolated_with_shared_system_prompt():
    """Two users sharing the same system prompt and agent_id must not collide
    in the sticky-session registry."""
    model_id = "sim-iso-sticky-model"
    agent_id = "sim-iso-sticky-agent"
    _delete_logs_for_model(model_id)
    snap = _snapshot_router_state()

    try:
        settings = get_settings()
        settings.reality_routing_url = "http://127.0.0.1:18081"
        settings.reality_rerouting_url = "http://127.0.0.1:18082"
        settings.reality_check_token = "local_unauthenticated"
        settings.reality_check_provider = "Enterprise"
        settings.default_strategy = "expected_utility"
        settings.enable_sticky_sessions = True

        router_core.models = {
            model_id: {
                "name": "Simulated Sticky Model",
                "cost": 0.001,
                "time": 0.5,
                "probability": 0.9,
                "supports_function_calling": True,
            }
        }
        chat_adapter = AsyncMock()
        chat_adapter.forward_request.side_effect = _chat_side_effect(
            [
                "Sticky reply one!",
                "Sticky reply two!",
            ]
        )
        router_core.adapters = {model_id: chat_adapter}
        router_core.load_balancer.is_model_healthy = MagicMock(return_value=True)
        router_core.active_sessions = {}

        feedback_posts = []
        mock_post = _make_feedback_mock([881, 882], feedback_posts)

        shared_system = {"role": "system", "content": "You are a pair-programming assistant."}
        common_headers = {"User-Agent": USER_AGENT}

        with patch("httpx.AsyncClient.post", side_effect=mock_post):
            r_a = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "sticky-user-A",
                    "messages": [shared_system, {"role": "user", "content": "Same opener"}],
                },
                headers=common_headers,
            )
            assert r_a.status_code == 200

            r_b = client.post(
                "/v1/chat/completions",
                json={
                    "model": model_id,
                    "agent_id": agent_id,
                    "user": "sticky-user-B",
                    "messages": [shared_system, {"role": "user", "content": "Same opener"}],
                },
                headers=common_headers,
            )
            assert r_b.status_code == 200

        # Each user registered their own sticky session; the two keys differ.
        assert len(router_core.active_sessions) == 2
        conv_keys = {log.conversation_key for log in _logs_for_model(model_id)}
        assert len(conv_keys) == 2

        for user_hint in ("sticky-user-A", "sticky-user-B"):
            req = RoutingRequest(
                query="Same opener",
                agent_id=agent_id,
                parameters={
                    "messages": [shared_system, {"role": "user", "content": "Same opener"}]
                },
                session_hint=user_hint,
            )
            conversation_key = router_core._compute_conversation_key(req)
            first_msg_str = json.dumps(shared_system, sort_keys=True)
            session_str = f"{agent_id}_{conversation_key}_{first_msg_str}"
            session_id = f"zed_{hashlib.sha256(session_str.encode('utf-8')).hexdigest()}"
            assert session_id in router_core.active_sessions, f"missing sticky session for {user_hint}"
    finally:
        _restore_router_state(snap)
        _delete_logs_for_model(model_id)


def test_init_db_migrates_legacy_routing_logs_idempotently(tmp_path):
    """A legacy DB without conversation_key/turn_fingerprint migrates cleanly
    across repeated init_db() calls and gains the composite index."""
    db_path = tmp_path / "legacy_migration.db"
    engine = create_engine(f"sqlite:///{db_path}")

    # Create a LEGACY routing_logs table (pre-rr-multiuser-01a schema).
    legacy_ddl = text(
        """
        CREATE TABLE routing_logs (
            id INTEGER NOT NULL,
            timestamp DATETIME,
            query TEXT NOT NULL,
            agent_id VARCHAR(100),
            model_id VARCHAR(100) NOT NULL,
            model_name VARCHAR(100) NOT NULL,
            expected_utility FLOAT NOT NULL,
            cost FLOAT NOT NULL,
            time FLOAT NOT NULL,
            probability FLOAT NOT NULL,
            success BOOLEAN,
            response_text TEXT,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            total_tokens INTEGER,
            request_payload TEXT,
            response_payload TEXT,
            routing_context TEXT,
            features_json TEXT,
            user_sentiment VARCHAR(20),
            strategy VARCHAR(50),
            reality_check_id VARCHAR(100),
            confidence FLOAT,
            entropy FLOAT,
            logprobs_mean FLOAT,
            logprobs_std FLOAT,
            first_token_logprob FLOAT,
            second_token_logprob FLOAT,
            first_token_top_logprobs TEXT,
            potential_cost FLOAT,
            PRIMARY KEY (id)
        )
        """
    )
    with engine.begin() as conn:
        conn.execute(legacy_ddl)
        conn.execute(
            text(
                "INSERT INTO routing_logs (query, model_id, model_name, expected_utility, "
                "cost, time, probability, success, timestamp) "
                "VALUES ('legacy row', 'legacy-model', 'Legacy', 1.0, 0.0, 0.1, 0.9, 1, :ts)"
            ),
            {"ts": utcnow().isoformat(sep=" ", timespec="microseconds")},
        )

    # First init_db: adds columns + composite index; legacy row survives.
    init_db(target_engine=engine)

    inspector = inspect(engine)
    columns = {c["name"] for c in inspector.get_columns("routing_logs")}
    assert "conversation_key" in columns
    assert "turn_fingerprint" in columns
    index_names = {idx["name"] for idx in inspector.get_indexes("routing_logs")}
    assert "ix_routing_logs_conv_turn_ts" in index_names

    with engine.begin() as conn:
        row = conn.execute(text("SELECT query, conversation_key FROM routing_logs")).fetchone()
        assert row[0] == "legacy row"
        assert row[1] is None

    # Second init_db must be a clean no-op (idempotent, no errors).
    init_db(target_engine=engine)
    columns = {c["name"] for c in inspect(engine).get_columns("routing_logs")}
    assert "conversation_key" in columns
    index_names = {idx["name"] for idx in inspect(engine).get_indexes("routing_logs")}
    assert "ix_routing_logs_conv_turn_ts" in index_names

    with engine.begin() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM routing_logs")).fetchone()[0]
        assert count == 1

    engine.dispose()
