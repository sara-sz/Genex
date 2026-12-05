"""Parent -> Pilot cold-start tolerance (pre-Pilot hardening, Part 1).

The Pilot bootstrap and projection services scale to zero; a cold start takes
~17 s on staging. With a 10 s client timeout, the first claim / projection
after idle always failed with a retryable 503 — even though the Pilot went on
to commit. Both clients now wait 30 s.

These tests drive each client's REAL `requests` path (no injected poster)
against a local HTTP server that delays its answer. Only the URL is redirected
to the local server; the client's own `timeout` argument governs the wait, so
the timeout under test is the one production uses. Each slow case is real
elapsed time.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from api import parent_baseline_projection_v2_client as projection_v2
from api import parent_session_handoff_client as handoff

PAIRING = "parent-staging->pilot-staging"
BOOT_AUD = "https://pilot-bootstrap-staging-abc-uc.a.run.app"
PROJ_AUD = "https://pilot-projection-staging-abc-uc.a.run.app"
BOOT_ENV = {"GENEX_PILOT_PROJECTION_PAIRING": PAIRING,
            "PILOT_BOOTSTRAP_AUDIENCE": BOOT_AUD,
            "PILOT_BOOTSTRAP_URL": BOOT_AUD + handoff.BOOTSTRAP_PATH}
PROJ_ENV = {"GENEX_PILOT_PROJECTION_PAIRING": PAIRING,
            "PILOT_PROJECTION_AUDIENCE": PROJ_AUD,
            "PILOT_PROJECTION_V2_URL": PROJ_AUD + projection_v2.PROJECTION_V2_PATH}
RECORD = {"domain": "talking_and_communicating", "answers": ["yes", "sometimes"]}
PAYLOAD = {"summary": {"domain": "talking_and_communicating"}, "skills": [],
           "band_totals": []}
FETCH = lambda audience: "service-identity-token"  # noqa: E731


class FakePilot:
    """A Pilot that commits FIRST and answers after `delay` seconds — like a
    cold-started service whose caller may already have given up. Keyed exactly
    as the real services key their writes: claims by digest, projections by
    (session, digest)."""

    def __init__(self):
        self.delay = 0.0
        self.status = None              # force a status (e.g. 503); None = normal
        self.claims, self.projections = {}, {}
        self.lock = threading.Lock()
        pilot = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with pilot.lock:
                    if "claim_digest" in body:
                        created = body["claim_digest"] not in pilot.claims
                        pilot.claims.setdefault(body["claim_digest"],
                                                body["source_session_id"])
                        reply = {"created": created, "expires_at": "x"}
                    else:
                        key = (body["source_session_id"], body["source_record_digest"])
                        created = key not in pilot.projections
                        pilot.projections.setdefault(key, f"pbp2_{len(pilot.projections)}")
                        reply = {"projection_id": pilot.projections[key],
                                 "child_id": "chld_x", "created": created}
                time.sleep(pilot.delay)          # commit happened BEFORE the wait
                status = pilot.status or (201 if created else 200)
                raw = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture()
def pilot(monkeypatch):
    fake = FakePilot()
    real_post = requests.post

    def redirected(url, **kwargs):          # keep the client's own timeout
        assert url.startswith("https://"), url
        return real_post(fake.url + "/" + url.split("/", 3)[3], **kwargs)

    monkeypatch.setattr(requests, "post", redirected)
    yield fake
    fake.server.shutdown()


def _claim(**kw):
    return handoff.mint_session_claim(source_session_id="sess-cold", env=BOOT_ENV,
                                      fetcher=FETCH, **kw)


def _project(**kw):
    return projection_v2.project_baseline_v2(
        source_session_id="sess-cold", record=RECORD, payload=PAYLOAD,
        env=PROJ_ENV, fetcher=FETCH, **kw)


def test_both_clients_wait_30_seconds_by_default():
    assert handoff.DEFAULT_TIMEOUT_SECONDS == 30
    assert projection_v2.DEFAULT_TIMEOUT_SECONDS == 30
    seen = []
    handoff.mint_session_claim(
        source_session_id="s", env=BOOT_ENV, fetcher=FETCH,
        poster=lambda url, body, token, timeout: (seen.append(timeout), (201, {}))[1])
    projection_v2.project_baseline_v2(
        source_session_id="s", record=RECORD, payload=PAYLOAD, env=PROJ_ENV,
        fetcher=FETCH,
        poster=lambda url, body, token, timeout: (seen.append(timeout), (201, {}))[1])
    assert seen == [30, 30]


@pytest.mark.parametrize("call", [_claim, _project], ids=["claim", "projection"])
def test_a_cold_downstream_slower_than_10s_now_succeeds(pilot, call):
    pilot.delay = 12                     # > the old 10 s, < the new 30 s
    started = time.monotonic()
    result = call()                      # default timeout
    assert time.monotonic() - started >= 12
    assert result["created"] is True


@pytest.mark.parametrize("call,error", [
    (_claim, handoff.ClaimUnavailable),
    (_project, projection_v2.ProjectionUnavailable)], ids=["claim", "projection"])
def test_a_genuine_timeout_is_still_the_retryable_failure(pilot, call, error):
    pilot.delay = 2
    with pytest.raises(error):
        call(timeout=1)                  # the downstream outlives the client


@pytest.mark.parametrize("call,error", [
    (_claim, handoff.ClaimUnavailable),
    (_project, projection_v2.ProjectionUnavailable)], ids=["claim", "projection"])
def test_a_transient_503_is_still_retryable(pilot, call, error):
    pilot.status = 503
    with pytest.raises(error):
        call()


def test_a_projection_committed_after_the_timeout_converges_on_retry(pilot):
    pilot.delay = 2
    with pytest.raises(projection_v2.ProjectionUnavailable):
        _project(timeout=1)              # the Pilot stored it; the caller gave up
    time.sleep(1.5)
    pilot.delay = 0
    again = _project()
    assert again["created"] is False, "the stored projection, not a second one"
    assert len(pilot.projections) == 1


def test_a_claim_lost_after_commit_leaves_only_an_unusable_claim(pilot):
    pilot.delay = 2
    with pytest.raises(handoff.ClaimUnavailable):
        _claim(timeout=1)                # registered, but its token never returned
    time.sleep(1.5)
    pilot.delay = 0
    fresh = _claim()
    assert fresh["created"] is True and fresh["claim_token"]
    assert len(pilot.claims) == 2, "the orphan is registered but was never handed out"
    assert handoff.claim_digest(fresh["claim_token"]) in pilot.claims
