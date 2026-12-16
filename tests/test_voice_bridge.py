import threading
from time import time

import pytest
import requests

from voice_bridge import VoiceBridge

OK = {"status": "accepted", "reason": "ok", "message": "Compris.", "source": "llm", "llm_model": "qwen3.5:4b",
      "commands": [{"section": "proximal", "action": "set", "subtasks": ["serve"]}], "timings_ms": {}}


class Response:
    def __init__(self, data=None, status=200, text=""):
        self.status_code, self._data, self.text = status, data, text

    def json(self):
        if self._data is None:
            raise ValueError
        return self._data


class Http:
    def __init__(self, asr=None, interpret=None, during=None):
        self.replies = {"/asr": asr or Response({"text": "sers", "ms": 5, "audio": {}, "reason": "ok", "model": "small"}),
                        "/interpret": interpret or Response(OK)}
        self.during = during or {}
        self.calls = []

    def post(self, url, **kw):
        path = "/" + url.rsplit("/", 1)[1]
        self.calls.append((path, kw))
        if path in self.during:
            self.during[path]()
        reply = self.replies[path]
        if isinstance(reply, Exception):
            raise reply
        return reply


class Game:
    def __init__(self):
        self.lock, self.voice_events, self.applied = threading.Lock(), [], []
        self.start_time, self._is_active, self.trial_id = time(), True, "u_0_0"
        self.config, self.answer = {"voice": {"rules_first": False}}, (True, "ok")

    def voice_context(self):
        assert self.lock.locked()
        return {"orders": [], "subtasks": ["serve"]}

    def public_directives(self):
        return {"steps": ["serve"]}

    def apply_voice_commands(self, commands, request_id):
        assert self.lock.locked()           # jamais hors du verrou de la partie
        if self.answer[0]:
            self.applied.append(commands)
        return self.answer


def run(http, game=None, current=None, before=None):
    game, sent = game or Game(), []
    bridge = VoiceBridge(lambda uid: current["game"] if current else game,
                         lambda uid, event, payload: sent.append((event, payload)), http=http)
    assert bridge.begin("u", "req-00001")
    if before:
        before(bridge)
    bridge.run("u", "req-00001", game, "u_0_0", b"audio")
    assert bridge._running == 0
    return game, sent, bridge


def result(sent):
    results = [p for e, p in sent if e == "voice_result"]
    assert len(results) <= 1
    return results[0] if results else None


def test_command_is_applied_and_logged():
    http = Http()
    game, sent, _ = run(http)
    assert [e for e, _ in sent] == ["voice_status", "voice_status", "voice_result"]
    assert result(sent)["status"] == "accepted" and game.applied == [OK["commands"]]
    event = game.voice_events[0]
    assert event["status"] == "accepted" and event["transcription"] == "sers" and event["request_id"] == "req-00001"
    assert event["asr_model"] == "small" and event["llm_model"] == "qwen3.5:4b"
    assert http.calls[1][1]["json"]["rules_first"] is False


@pytest.mark.parametrize("http,status,reason", [
    (Http(asr=requests.ConnectionError()), "error", "unavailable"),
    (Http(asr=requests.Timeout()), "error", "unavailable"),
    (Http(asr=Response(status=503, text='{"detail":"busy"}')), "error", "busy"),
    (Http(asr=Response(status=422, text='{"detail":"bad_audio"}')), "error", "bad_audio"),
    (Http(asr=Response(status=422, text='{"detail":"too_long"}')), "error", "too_long"),
    (Http(asr=Response(status=500)), "error", "unavailable"),
    (Http(asr=Response(None)), "error", "unavailable"), (Http(asr=Response(["x"])), "error", "unavailable"),
    (Http(asr=Response({"text": "  "})), "no_command", "empty"),
    (Http(interpret=requests.ConnectionError()), "error", "unavailable"),
    (Http(interpret=Response(None)), "error", "unavailable"),
    # Contexte refusé par un service vocal plus ancien que le jeu : ce n'est pas l'audio.
    (Http(interpret=Response(status=422, text='{"detail":[{"type":"extra_forbidden"}]}')), "error", "unavailable"),
    (Http(interpret=Response({"status": "no_command", "reason": "no_command", "message": "m"})), "no_command", "no_command"),
    (Http(interpret=Response({})), "error", ""),
])
def test_failures_never_touch_the_game(http, status, reason):
    game, sent, _ = run(http)
    assert (result(sent)["status"], result(sent)["reason"]) == (status, reason)
    assert game.applied == [] and game.voice_events[0]["status"] == status


def test_refused_by_the_game():
    game = Game()
    game.answer = (False, "recipe_not_ordered")
    _, sent, _ = run(Http(), game)
    assert result(sent)["status"] == "rejected" and result(sent)["reason"] == "recipe_not_ordered"


@pytest.mark.parametrize("change", [
    lambda g, c: setattr(g, "trial_id", "u_0_1"), lambda g, c: setattr(g, "_is_active", False),
    lambda g, c: c.update(game=Game()),
])
def test_late_answer_is_never_applied(change):
    game = Game()
    current = {"game": game}
    _, sent, _ = run(Http(during={"/interpret": lambda: change(game, current)}), game, current)
    assert game.applied == [] and result(sent)["reason"] == "stale"


@pytest.mark.parametrize("path", ["/asr", "/interpret"])
def test_cancelled_request_is_silent_and_logged(path):
    http, box = Http(), {}
    http.during = {path: lambda: box["b"].cancel("u", "req-00001")}
    game, sent, _ = run(http, before=lambda b: box.update(b=b))
    assert game.applied == [] and result(sent) is None and game.voice_events[0]["status"] == "cancelled"


def test_new_request_replaces_the_previous_one():
    http, box = Http(), {}
    http.during = {"/interpret": lambda: box["b"].begin("u", "req-00002")}
    game, sent, bridge = run_replaced(http, box)
    assert game.applied == [] and result(sent) is None and bridge._active["u"] == "req-00002"


def run_replaced(http, box):
    game, sent = Game(), []
    bridge = VoiceBridge(lambda uid: game, lambda uid, e, p: sent.append((e, p)), http=http)
    box["b"] = bridge
    bridge.begin("u", "req-00001")
    bridge.run("u", "req-00001", game, "u_0_0", b"audio")
    return game, sent, bridge


def test_parallel_requests_are_bounded():
    bridge = VoiceBridge(lambda uid: None, lambda *a: None, http=Http())
    assert [bridge.begin("u%d" % i, "req-0000%d" % i) for i in range(5)] == [True] * 4 + [False]


def test_unexpected_exception_is_contained():
    game = Game()
    game.voice_context = lambda: 1 / 0
    _, sent, _ = run(Http(), game)
    assert result(sent)["status"] == "error" and game.voice_events[0]["status"] == "error"


# --- Trace transmise à l'archive vocale ---------------------------------------------------------

def run_traced(http, game=None):
    game, answers = game or Game(), []
    game.curr_tick = 7
    game.agent_primitives = lambda: {"forced_subtask": "serve"}
    bridge = VoiceBridge(lambda uid: game, lambda *a: None, http=http,
                         on_answer=lambda *args: answers.append((args, game.lock.locked())))
    bridge.begin("u", "req-00001")
    trace = {}
    bridge.run("u", "req-00001", game, "u_0_0", b"audio", trace)
    return trace, answers


def test_trace_of_an_applied_command():
    trace, answers = run_traced(Http())
    [((uid, game, request_id, passed, result, delivered), locked)] = answers
    assert locked and passed is trace and delivered and result["status"] == "accepted"
    assert set(trace["timeline"]) == {"asr_sent", "asr_done", "interpret_sent", "interpret_done", "applied"}
    assert trace["timeline"]["applied"]["tick"] == 7
    assert trace["asr"]["text"] == "sers" and trace["interpretation"]["response"] == OK
    assert trace["interpretation"]["request"]["context"] == {"orders": [], "subtasks": ["serve"]}
    assert trace["game"]["applied"] and trace["game"]["commands"] == OK["commands"]
    assert trace["game"]["directives_after"] == {"steps": ["serve"]}
    assert trace["game"]["agent_primitives"] == {"forced_subtask": "serve"}


def test_trace_of_failures():
    trace, answers = run_traced(Http(asr=requests.ConnectionError()))
    assert trace["asr"] == {"error": "unavailable"} and "interpretation" not in trace
    assert answers[0][0][4]["reason"] == "unavailable"
    game = Game()
    game.answer = (False, "recipe_not_ordered")
    trace, _ = run_traced(Http(), game)
    assert trace["game"]["applied"] is False and trace["game"]["reason"] == "recipe_not_ordered"


def test_archive_failure_never_blocks_the_answer():
    game, sent = Game(), []
    bridge = VoiceBridge(lambda uid: game, lambda uid, e, p: sent.append((e, p)), http=Http(),
                         on_answer=lambda *a: 1 / 0)
    bridge.begin("u", "req-00001")
    bridge.run("u", "req-00001", game, "u_0_0", b"audio")
    assert result(sent)["status"] == "accepted" and not game.lock.locked()


def test_service_info():
    class Info(Http):
        def get(self, url, **kw):
            return Response({"settings": {"llm_model": "m"}}) if url.endswith("/info") else Response(status=500)
    assert VoiceBridge(lambda uid: None, lambda *a: None, http=Info()).info()["settings"]["llm_model"] == "m"

    class Down(Http):
        def get(self, url, **kw):
            raise requests.ConnectionError()
    assert VoiceBridge(lambda uid: None, lambda *a: None, http=Down()).info() == {"error": "ConnectionError"}


def test_streamed_request_names_its_stream_in_both_calls():
    http = Http()
    game, sent = Game(), []
    bridge = VoiceBridge(lambda uid: game, lambda uid, e, p: sent.append((e, p)), http=http)
    assert bridge.begin("u", "req-00001")
    bridge.run("u", "req-00001", game, "u_0_0", b"audio", streamed=True)
    ids = {kw["headers"].get("X-Voice-Stream") for path, kw in http.calls}
    assert len(ids) == 1 and None not in ids and result(sent)["status"] == "accepted"
    http = Http()
    run(http)
    assert all("X-Voice-Stream" not in kw["headers"] for path, kw in http.calls)


def test_chunks_are_relayed_with_game_context_and_never_raise():
    import base64

    class StreamHttp(Http):
        def __init__(self, reply):
            super().__init__()
            self.replies["/stream"] = reply
    http = StreamHttp(Response({"accepted": True}))
    bridge = VoiceBridge(lambda uid: None, lambda *a: None, http=http)
    assert bridge.stream_chunk("u", "req-00001", Game(), 2560, b"\x01\x00" * 10) is True
    body = http.calls[0][1]["json"]
    assert body["offset"] == 2560 and base64.b64decode(body["pcm"]) == b"\x01\x00" * 10
    assert body["context"] == {"orders": [], "subtasks": ["serve"]} and body["rules_first"] is False
    for reply in (requests.ConnectionError(), Response({"accepted": False}), Response(None, 500)):
        assert VoiceBridge(lambda uid: None, lambda *a: None, http=StreamHttp(reply)).stream_chunk(
            "u", "req-00001", Game(), 0, b"\x00\x00") is False
