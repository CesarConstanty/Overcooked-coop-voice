"""Archive vocale : dossiers, fichiers, suivi de l'agent, et aucune perte silencieuse."""
import json
import os
from time import time

import pytest

import voice_archive
from voice_archive import VoiceTrialArchive, save_orphan


class Game:
    """Partie minimale : ce que l'archive lit."""

    def __init__(self, trial_id="u1_1_0"):
        self.trial_id, self._is_active, self.curr_tick, self.start_time = trial_id, True, 0, time()
        self.participant_uid, self.step, self.curr_trial_in_game = "u1", 1, 0
        self.bloc_key, self.curr_condition, self.curr_layout = "2", {"recipe_hud": True}, "test12_90C"
        self.config = {"config_id": "cfg", "voice": {"enabled": True}, "qpb": {"x": 1}, "player_commands": "all",
                       "condition_labels": {"2": "VHa"}}

    def voice_agent_snapshot(self, joint_action=None):
        snap = {"tick": self.curr_tick, "position": (1, 2), "intentions": {"recipe": ("onion",), "goal": "O"}}
        if joint_action is not None:
            snap["action"] = joint_action[0]
        return snap

    def tick(self, n=1):
        for _ in range(n):
            self.curr_tick += 1
            self.archive.on_tick(self, ((0, 1), "interact"))


def open_archive(tmp_path, game=None):
    game = game or Game()
    game.archive = VoiceTrialArchive.for_game(game, root=str(tmp_path))
    return game, game.archive


def folder(tmp_path):
    return tmp_path / "cfg" / "u1" / "Voice" / "bloc_1" / "essai_0"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def history(tmp_path):
    return read(folder(tmp_path) / "u1_1_0_historique_vocal.json")


TRACE = {
    "timeline": {"asr_sent": {"tick": 3}, "asr_done": {"tick": 5}},
    "asr": {"text": "sers la soupe", "audio": {"duration_s": 1.4}, "segments": [{"text": "sers la soupe", "kept": True}],
            "engine": {"initial_prompt": "Consignes de cuisine"}},
    "interpretation": {"request": {"text": "sers la soupe", "context": {}, "rules_first": True},
                       "response": {"status": "accepted", "trace": {"llms": []}}},
    "game": {"applied": True, "reason": "ok", "commands": [{"section": "proximal", "action": "set", "subtasks": ["serve"]}]},
}
ACCEPTED = {"status": "accepted", "reason": "ok", "message": "Compris : servir.", "commands": []}


def full_vocal(game, archive, request_id="req-00001", audio=b"webm-bytes"):
    archive.press(request_id, game)
    game.tick(2)
    archive.receive(request_id, game, audio, "audio/webm;codecs=opus", "submitted", 1500)
    game.tick(3)
    archive.answered(request_id, game, json.loads(json.dumps(TRACE)), ACCEPTED, True)


def test_layout_and_names(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    names = sorted(os.listdir(folder(tmp_path)))
    assert names == ["u1_1_0_historique_vocal.json", "u1_1_0_voix_01.json", "u1_1_0_voix_01.webm"]
    assert (folder(tmp_path) / "u1_1_0_voix_01.webm").read_bytes() == b"webm-bytes"


def test_record_traces_everything_and_follows_the_agent_until_the_next_vocal(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    game.tick(4)
    archive.press("req-00002", game)                     # vocal suivant : fin du suivi du premier
    game.tick(2)                                         # n'appartient plus au premier vocal
    record = read(folder(tmp_path) / "u1_1_0_voix_01.json")
    assert record["status"] == "accepted" and record["asr"]["text"] == "sers la soupe"
    assert record["interpretation"]["request"]["text"] == "sers la soupe"
    assert record["game"]["applied"] and record["result"]["delivered"]
    assert record["audio"]["bytes"] == 10 and len(record["audio"]["sha256"]) == 64
    assert record["client"] == {"outcome": "submitted", "duration_ms": 1500, "mime": "audio/webm;codecs=opus"}
    assert set(record["timeline"]) == {"press", "received", "asr_sent", "asr_done", "answered"}
    assert record["timeline"]["press"]["tick"] == 0 and record["timeline"]["received"]["tick"] == 2
    behaviour = record["agent_behaviour"]
    assert behaviour["start"]["tick"] == 5 and behaviour["end"]["tick"] == 9 and behaviour["end_reason"] == "next_vocal"
    assert [t["tick"] for t in behaviour["ticks"]] == [6, 7, 8, 9]
    assert behaviour["ticks"][0]["action"] == [0, 1] and behaviour["ticks"][0]["intentions"]["recipe"] == ["onion"]
    assert record["agent_at_press"]["tick"] == 0 and record["agent_at_answer"]["tick"] == 5


def test_history_lists_dates_durations_ticks_config_and_prompts(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.set_service_info({"prompts": {"asr_initial_prompt": "A", "llm_system_prompt": "S"}, "settings": {"x": 1}})
    full_vocal(game, archive)
    h = history(tmp_path)
    assert h["trial"] == {"trial_id": "u1_1_0", "bloc_index": 1, "bloc_key": "2", "condition_label": "VHa",
                          "condition": {"recipe_hud": True}, "trial_index": 0, "layout": "test12_90C"}
    assert h["config"]["config_id"] == "cfg" and "qpb" not in h["config"]
    assert h["prompts"]["llm_system_prompt"] == "S" and h["voice_service"]["settings"] == {"x": 1}
    [entry] = h["recordings"]
    assert entry["audio_file"] == "u1_1_0_voix_01.webm" and entry["record_file"] == "u1_1_0_voix_01.json"
    assert entry["duration_s"] == 1.4 and entry["client_duration_ms"] == 1500 and entry["recorded_at"]
    assert (entry["tick_press"], entry["tick_received"], entry["tick_answered"]) == (0, 2, 5)
    assert entry["transcription"] == "sers la soupe" and entry["commands"] == TRACE["game"]["commands"]


def test_prompts_come_from_the_traces_without_service_info(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    assert history(tmp_path)["prompts"]["asr_initial_prompt"] == "Consignes de cuisine"


def test_cancelled_recording_is_kept_and_never_processed(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.press("req-00001", game)
    archive.receive("req-00001", game, b"abc", "audio/webm", "cancelled", 700)
    game.tick(2)
    record = read(folder(tmp_path) / "u1_1_0_voix_01.json")
    assert record["status"] == "cancelled" and record["asr"] is None
    assert (folder(tmp_path) / "u1_1_0_voix_01.webm").exists()
    archive.close(game, completed=True)
    record = read(folder(tmp_path) / "u1_1_0_voix_01.json")
    assert len(record["agent_behaviour"]["ticks"]) == 2 and record["agent_behaviour"]["end_reason"] == "trial_end"


def test_empty_recording_is_traced_without_audio(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.press("req-00001", game)
    archive.receive("req-00001", game, None, "audio/webm", "empty", 40)
    assert read(folder(tmp_path) / "u1_1_0_voix_01.json")["status"] == "empty"
    assert sorted(os.listdir(folder(tmp_path))) == ["u1_1_0_historique_vocal.json", "u1_1_0_voix_01.json"]


def test_answer_not_shown_is_superseded_by_the_next_press(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.press("req-00001", game)
    archive.receive("req-00001", game, b"a", "audio/webm", "submitted", 1)
    archive.press("req-00002", game)
    archive.answered("req-00001", game, {}, ACCEPTED, False)
    record = read(folder(tmp_path) / "u1_1_0_voix_01.json")
    assert record["status"] == "not_delivered"
    assert record["agent_behaviour"]["end_reason"] == "superseded" and record["agent_behaviour"]["superseded_by"] == "req-00002"


def test_refused_by_the_server(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.press("req-00001", game)
    archive.receive("req-00001", game, b"a", "audio/webm", "submitted", 1)
    archive.refuse("req-00001", game, "busy", "Service vocal occupé, réessaie.")
    record = read(folder(tmp_path) / "u1_1_0_voix_01.json")
    assert record["status"] == "busy" and record["result"]["message"].startswith("Service vocal")


def test_interrupted_trial_and_late_answer(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.press("req-00001", game)                     # audio jamais reçu
    archive.press("req-00002", game)
    archive.receive("req-00002", game, b"a", "audio/webm", "submitted", 1)
    game._is_active = False
    archive.close(game, completed=False)
    archive.answered("req-00002", game, json.loads(json.dumps(TRACE)), ACCEPTED, True)   # réponse après la fin
    h = history(tmp_path)
    assert h["attempts"][0]["status"] == "interrupted" and h["attempts"][0]["ended_at"]
    assert [r["status"] for r in h["recordings"]] == ["no_audio_received", "accepted"]
    late = read(folder(tmp_path) / "u1_1_0_voix_02.json")
    assert late["agent_behaviour"]["end_reason"] == "trial_ended_before_answer" and archive.window is None
    game.tick(3)                                         # plus aucun suivi après la clôture


def test_replayed_trial_keeps_previous_vocals_and_numbering(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive, "req-00001")
    full_vocal(game, archive, "req-00002")
    archive.close(game, completed=False)
    game2, archive2 = open_archive(tmp_path)
    full_vocal(game2, archive2, "req-00003")
    archive2.close(game2, completed=True)
    h = history(tmp_path)
    assert [a["status"] for a in h["attempts"]] == ["interrupted", "completed"]
    assert [(r["index"], r["attempt"]) for r in h["recordings"]] == [(1, 1), (2, 1), (3, 2)]
    assert read(folder(tmp_path) / "u1_1_0_voix_03.json")["attempt"] == 2


def test_attempt_stopped_by_a_crash_is_marked(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)                            # jamais clos : serveur arrêté brutalement
    _, archive2 = open_archive(tmp_path)
    assert [a["status"] for a in archive2.attempts] == ["unterminated", "in_progress"]


def test_other_trial_ticks_are_ignored(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    game.trial_id = "u1_1_1"
    game.tick(3)
    assert archive.records["req-00001"]["agent_behaviour"]["ticks"] == []


def test_checkpoint_writes_the_followed_vocal(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    game.tick(3)
    archive.checkpoint()
    assert len(read(folder(tmp_path) / "u1_1_0_voix_01.json")["agent_behaviour"]["ticks"]) == 3


def test_unwritable_folder_falls_back_to_backup(tmp_path, caplog):
    (tmp_path / "cfg" / "u1").mkdir(parents=True)
    (tmp_path / "cfg" / "u1" / "Voice").write_text("un fichier bloque le dossier")
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    backup = tmp_path / "_backup" / "Voice" / "u1"
    [sub] = os.listdir(backup)
    assert "u1_1_0_voix_01.webm" in os.listdir(backup / sub)
    assert "VOICE_ARCHIVE_BACKUP" in caplog.text


def test_missing_config_id_uses_backup(tmp_path):
    game = Game()
    game.config = {}
    game, archive = open_archive(tmp_path, game)
    full_vocal(game, archive)
    assert archive.folder.startswith(str(tmp_path / "_backup" / "Voice" / "u1"))
    assert "u1_1_0_voix_01.webm" in os.listdir(archive.folder)


def test_unreadable_history_is_put_aside_not_deleted(tmp_path):
    folder(tmp_path).mkdir(parents=True)
    (folder(tmp_path) / "u1_1_0_historique_vocal.json").write_text("{tronqué")
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    names = os.listdir(folder(tmp_path))
    assert any(n.startswith("u1_1_0_historique_vocal.json.illisible-") for n in names)
    assert history(tmp_path)["recordings"][0]["index"] == 1


def test_existing_files_are_never_overwritten(tmp_path):
    folder(tmp_path).mkdir(parents=True)
    (folder(tmp_path) / "u1_1_0_voix_01.webm").write_bytes(b"ancien")
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    assert (folder(tmp_path) / "u1_1_0_voix_01.webm").read_bytes() == b"ancien"
    assert read(folder(tmp_path) / "u1_1_0_voix_02.json")["audio"]["file"] == "u1_1_0_voix_02.webm"


def test_snapshot_failure_never_reaches_the_game(tmp_path):
    game, archive = open_archive(tmp_path)
    full_vocal(game, archive)
    game.voice_agent_snapshot = lambda joint_action=None: 1 / 0
    game.tick(2)                                         # ne lève pas
    assert archive._tick_failed


def test_unsafe_identifiers_stay_inside_the_root(tmp_path):
    game = Game("../../x_1_0")
    game.participant_uid = "../../x"
    _, archive = open_archive(tmp_path, game)
    assert os.path.realpath(archive.folder).startswith(os.path.realpath(tmp_path))


def test_orphan_is_kept(tmp_path):
    out = save_orphan("u1", "cfg", "req-00009", b"abc", "audio/ogg", "game_ended", 900, "test", root=str(tmp_path))
    names = sorted(os.listdir(out))
    assert names[0].endswith(".json") and names[1].endswith(".ogg")
    assert read(tmp_path / "_backup" / "Voice" / "u1" / names[0])["reason"] == "test"


@pytest.mark.parametrize("mime,ext", [("audio/webm;codecs=opus", "webm"), ("audio/ogg;codecs=opus", "ogg"),
                                      ("audio/mp4", "m4a"), (None, "bin")])
def test_audio_extension(mime, ext):
    assert voice_archive.audio_extension(mime) == ext


def test_real_game_snapshot_and_tick_hook(tmp_path):
    """Avec une vraie partie : instantané JSON pur, et la boucle de jeu alimente le suivi."""
    from test_game_voice import make_game
    g = make_game()
    g.players, g.participant_uid, g.step, g.curr_trial_in_game, g._is_active = ["Planning_0", "human"], "u1", 1, 0, True
    g.config["config_id"] = "cfg"
    g.voice_archive = VoiceTrialArchive.for_game(g, root=str(tmp_path))
    g.voice_archive.press("req-00001", g)
    g.voice_archive.receive("req-00001", g, b"a", "audio/webm", "cancelled", 10)
    snap = g.voice_agent_snapshot(((0, -1), "interact"))
    json.dumps(snap)
    assert snap["action"] == [0, -1] and set(snap) >= {"position", "orientation", "held", "intentions", "directives"}
    g.voice_archive.on_tick(g, ("interact", (0, 0)))
    assert g.voice_archive.records["req-00001"]["agent_behaviour"]["ticks"][0]["action"] == "interact"
    assert g.agent_primitives()["forced_recipe"] is None


def test_service_description_kept_per_attempt_without_duplicates(tmp_path):
    """Service relancé avec un autre modèle entre deux tentatives : chaque tentative garde le sien."""
    game, archive = open_archive(tmp_path)
    archive.set_service_info({"llm": {"model": "a"}})
    full_vocal(game, archive)
    archive.close(game, completed=False)
    h = history(tmp_path)
    assert h["voice_service"] == {"llm": {"model": "a"}} and "voice_service" not in h["attempts"][0]
    game2, archive2 = open_archive(tmp_path)
    archive2.set_service_info({"llm": {"model": "b"}})
    archive2.close(game2, completed=True)
    h = history(tmp_path)
    assert h["voice_service"] == {"llm": {"model": "b"}}
    assert h["attempts"][0]["voice_service"] == {"llm": {"model": "a"}} and "voice_service" not in h["attempts"][1]
    assert h["attempts"][0]["voice_service_sha256"] != h["attempts"][1]["voice_service_sha256"]
    game3, archive3 = open_archive(tmp_path)             # troisième tentative : rien n'est perdu
    archive3.set_service_info({"llm": {"model": "b"}})
    h = history(tmp_path)
    assert h["attempts"][0]["voice_service"] == {"llm": {"model": "a"}}
    assert "voice_service" not in h["attempts"][1] and "voice_service" not in h["attempts"][2]


def test_streamed_chunks_save_a_recording_cut_by_the_end_of_the_trial(tmp_path):
    """Page quittée en pleine phrase : les morceaux déjà relayés sont archivés (WAV partiel)."""
    import wave
    from voice_archive import ChunkBackup
    game, archive = open_archive(tmp_path)
    backup = ChunkBackup(max_bytes=1000)
    archive.press("req-00001", game)
    archive.press("req-00002", game)
    backup.add("u1", "req-00001", 0, b"\x01\x00" * 100)
    backup.add("u1", "req-00001", 100, b"\x02\x00" * 50)
    backup.add("u1", "req-00001", 999, b"\x03\x00")          # trou : ignoré
    backup.add("u1", "req-00002", 0, b"\x01\x00" * 10)
    archive.receive("req-00002", game, b"wav-complet", "audio/wav", "submitted", 900)   # arrivé normalement
    assert backup.flush("u1", archive, game) == ["req-00001"]
    record = read(folder(tmp_path) / "u1_1_0_voix_01.json")
    assert record["status"] == "game_ended" and record["client"]["partial"] is True
    with wave.open(str(folder(tmp_path) / record["audio"]["file"])) as w:
        assert (w.getframerate(), w.getnframes()) == (16000, 150)
    assert backup.flush("u1", archive, game) == []            # rien deux fois


def test_receive_keeps_capture_details(tmp_path):
    game, archive = open_archive(tmp_path)
    archive.press("req-00001", game)
    archive.receive("req-00001", game, b"wav", "audio/wav", "submitted", 1200,
                    {"capture": "pcm", "preroll_ms": 1000, "streamed": True})
    client = read(folder(tmp_path) / "u1_1_0_voix_01.json")["client"]
    assert client == {"outcome": "submitted", "duration_ms": 1200, "mime": "audio/wav", "capture": "pcm",
                      "preroll_ms": 1000, "streamed": True}
