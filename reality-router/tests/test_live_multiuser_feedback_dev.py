"""Live dev-environment multi-user feedback isolation probe (rr-multiuser-01b).

Runs against a REAL local RealityRouter instance (default
http://127.0.0.1:18080, overridable via RR_DEV_URL -- never port 8000) with
the local immutable RealitySignal fixtures. Skipped in offline CI unless
RR_LIVE_DEV_TEST=1.

Scenario:
  1. User A Turn 1 and User B Turn 1 with identical User-Agent, identical
     Authorization and identical system prompt (unique per-run nonces keep
     the two conversations distinct at the prompt level too). Each user is
     pinned to a distinct model id so their routing-log rows are
     individually identifiable in /metrics/history.
  2. Verify distinct conversation_keys and unrated rows in /metrics/history.
  3. User A Turn 2 sends unambiguous praise -> ONLY User A Turn 1 becomes
     "happy"; User B Turn 1 stays None.
  4. User B Turn 2 sends unambiguous rejection -> ONLY User B Turn 1 becomes
     "unhappy"; User A Turn 1 remains "happy".
  5. Print a summary of row IDs, conversation keys, reality check ids and
     user sentiments.
"""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import pytest

RR_DEV_URL = os.environ.get("RR_DEV_URL", "http://127.0.0.1:18080").rstrip("/")
if urllib.parse.urlparse(RR_DEV_URL).port == 8000:
    raise RuntimeError(
        "RR_DEV_URL must never point at production RealityRouter (port 8000)"
    )
RR_DEV_API_KEY = os.environ.get("RR_DEV_API_KEY", "rr-dev-live-test")
USER_AGENT = "rr-live-multiuser-probe/1.0"
SHARED_SYSTEM = {"role": "system", "content": "You are a concise live-test assistant."}
TIMEOUT_SECONDS = 120


def _live_enabled():
    return os.environ.get("RR_LIVE_DEV_TEST") == "1"


def _http_json(method, path, body=None, headers=None, timeout=TIMEOUT_SECONDS):
    url = f"{RR_DEV_URL}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    if headers:
        for key, val in headers.items():
            req.add_header(key, val)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _dev_reachable():
    try:
        _http_json("GET", "/health", timeout=5)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _live_enabled(),
    reason="Set RR_LIVE_DEV_TEST=1 to run the live dev-environment probe",
)


@pytest.fixture(scope="module")
def dev_base_url():
    if not _dev_reachable():
        pytest.skip(
            f"Local dev RealityRouter unreachable at {RR_DEV_URL}/health "
            "(start it with the repo dev command, e.g. port 18080)"
        )
    return RR_DEV_URL


def _auth_headers():
    return {
        "Authorization": f"Bearer {RR_DEV_API_KEY}",
        "User-Agent": USER_AGENT,
    }


def _post_turn(model, messages, extra_body=None):
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if extra_body:
        body.update(extra_body)
    return _http_json("POST", "/v1/chat/completions", body=body, headers=_auth_headers())


def _row_by_id(history, row_id):
    """Find a specific routing-log row by primary-key id."""
    for row in history:
        if row.get("id") == row_id:
            return row
    return None


# The router advertises itself in /v1/models as a pseudo-model; it is not a
# routable backend and cannot be pinned. Filter such self-referential ids out.
NON_ROUTABLE_MODEL_IDS = {"RealityRouter", "reality-router", "auto"}


def test_live_interleaved_users_feedback_isolation(dev_base_url):
    """End-to-end interleaved multi-user sentiment isolation on a live dev router."""
    nonce = uuid.uuid4().hex[:10]

    # Discover routable model ids and pin two distinct models, one per user,
    # so each user's rows are individually identifiable in /metrics/history.
    models_resp = _http_json("GET", "/v1/models", headers=_auth_headers())
    models = models_resp.get("data") or models_resp.get("models") or []
    model_ids = [
        m.get("id") for m in models
        if m.get("id") and m.get("id") not in NON_ROUTABLE_MODEL_IDS
    ]
    assert len(model_ids) >= 2, "live dev router must expose >=2 routable models to pin one per user"
    model_a, model_b = model_ids[0], model_ids[1]

    def opener(user_tag):
        return f"live iso {user_tag} {nonce}: explain quicksort in one short sentence"

    def praiser():
        return f"Thanks, that worked perfectly! (praise {nonce})"

    def rejecter():
        return f"No, that is wrong and unhelpful, please redo it. (reject {nonce})"

    # Turn 1: User A and User B with identical headers/system prompt.
    resp_a1 = _post_turn(
        model_a,
        [SHARED_SYSTEM, {"role": "user", "content": opener("alpha")}],
        extra_body={"user": f"live-user-A-{nonce}"},
    )
    assert resp_a1.get("choices"), f"User A turn 1 failed: {resp_a1}"

    resp_b1 = _post_turn(
        model_b,
        [SHARED_SYSTEM, {"role": "user", "content": opener("beta")}],
        extra_body={"user": f"live-user-B-{nonce}"},
    )
    assert resp_b1.get("choices"), f"User B turn 1 failed: {resp_b1}"

    # Wait for the router to flush its log rows, then fetch history. Pinning a
    # concrete model means only this user's turns can carry that model_id, so
    # the newest such row is this user's Turn 1; remember its primary key so
    # later assertions track THAT row even after Turn 2 appends newer rows.
    time.sleep(1.5)
    history = _http_json("GET", "/metrics/history?limit=500", headers=_auth_headers())

    def _latest_row_for_model(hist, model_id):
        """Newest routing-log row for a pinned model (history is recency-sorted)."""
        for row in hist:
            if row.get("model_id") == model_id:
                return row
        return None

    row_a1 = _latest_row_for_model(history, model_a)
    row_b1 = _latest_row_for_model(history, model_b)
    assert row_a1 is not None, "User A Turn 1 row missing from /metrics/history"
    assert row_b1 is not None, "User B Turn 1 row missing from /metrics/history"
    row_a1_id, row_b1_id = row_a1["id"], row_b1["id"]

    # Distinct conversation scopes and both rows unrated.
    assert row_a1["conversation_key"], "User A Turn 1 has no conversation_key"
    assert row_b1["conversation_key"], "User B Turn 1 has no conversation_key"
    assert row_a1["conversation_key"] != row_b1["conversation_key"]
    assert row_a1["user_sentiment"] is None
    assert row_b1["user_sentiment"] is None

    # Turn 2: User A praises -> only A's Turn 1 becomes "happy".
    reply_a1 = (resp_a1.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    resp_a2 = _post_turn(
        model_a,
        [
            SHARED_SYSTEM,
            {"role": "user", "content": opener("alpha")},
            {"role": "assistant", "content": reply_a1},
            {"role": "user", "content": praiser()},
        ],
        extra_body={"user": f"live-user-A-{nonce}"},
    )
    assert resp_a2.get("choices"), f"User A turn 2 failed: {resp_a2}"

    time.sleep(1.5)
    history = _http_json("GET", "/metrics/history?limit=500", headers=_auth_headers())
    row_a1 = _row_by_id(history, row_a1_id)
    row_b1 = _row_by_id(history, row_b1_id)
    assert row_a1["user_sentiment"] == "happy", (
        f"User A Turn 1 should be 'happy', got {row_a1['user_sentiment']!r}"
    )
    assert row_b1["user_sentiment"] is None, (
        f"User B Turn 1 must stay unrated, got {row_b1['user_sentiment']!r}"
    )

    # Turn 2: User B rejects -> only B's Turn 1 becomes "unhappy";
    # A's Turn 1 remains "happy".
    reply_b1 = (resp_b1.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    resp_b2 = _post_turn(
        model_b,
        [
            SHARED_SYSTEM,
            {"role": "user", "content": opener("beta")},
            {"role": "assistant", "content": reply_b1},
            {"role": "user", "content": rejecter()},
        ],
        extra_body={"user": f"live-user-B-{nonce}"},
    )
    assert resp_b2.get("choices"), f"User B turn 2 failed: {resp_b2}"

    time.sleep(1.5)
    history = _http_json("GET", "/metrics/history?limit=500", headers=_auth_headers())
    row_a1 = _row_by_id(history, row_a1_id)
    row_b1 = _row_by_id(history, row_b1_id)
    assert row_b1["user_sentiment"] == "unhappy", (
        f"User B Turn 1 should be 'unhappy', got {row_b1['user_sentiment']!r}"
    )
    assert row_a1["user_sentiment"] == "happy", (
        f"User A Turn 1 must remain 'happy', got {row_a1['user_sentiment']!r}"
    )

    # Summary for operators.
    print("\n=== LIVE MULTI-USER FEEDBACK ISOLATION SUMMARY ===")
    print(f"dev URL:            {dev_base_url}")
    print(f"model A / B:        {model_a} / {model_b}")
    print(f"run nonce:          {nonce}")
    print(f"A Turn 1: id={row_a1['id']} conv_key={row_a1['conversation_key']} "
          f"rc_id={row_a1.get('reality_check_id')} sentiment={row_a1['user_sentiment']!r}")
    print(f"B Turn 1: id={row_b1['id']} conv_key={row_b1['conversation_key']} "
          f"rc_id={row_b1.get('reality_check_id')} sentiment={row_b1['user_sentiment']!r}")
    print("=== END SUMMARY ===")
