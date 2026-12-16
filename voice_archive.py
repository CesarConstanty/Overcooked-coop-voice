"""Archive des commandes vocales d'un participant : un dossier par essai.

    trajectories/{config_id}/{uid}/Voice/bloc_{step}/essai_{n}/
        {trial_id}_historique_vocal.json    historique de l'essai : configuration, prompts, liste des vocaux
        {trial_id}_voix_01.wav              enregistrement tel que reçu du navigateur (= ce qu'a reçu Whisper) ;
                                            .wav (PCM 16 kHz) en principe, .webm si le navigateur ne permet
                                            pas la capture directe. Commence `client.preroll_ms` AVANT l'appui.
        {trial_id}_voix_01.json             tout ce qui a suivi cet appui (voir RECORD ci-dessous)
        ...

`step` et `n` sont ceux du trial_id ({uid}_{step}_{n}) : ordre de passage du bloc, rang de l'essai
dans le bloc. Un vocal = un appui sur la touche vocale, annulé ou non.

Contenu d'un JSON de vocal :
    timeline        instants clés (heure murale, temps de l'essai, tick) : appui, réception,
                    transcription, interprétation, application à l'agent, réponse au joueur
    asr             ce que Whisper a compris (texte, segments et scores, réglages, prompt initial)
    interpretation  contexte envoyé, règles, puis chaque LLM : pré-prompt, message, sortie brute,
                    analyse, conclusion ; et le chemin qui a tranché
    game            commandes appliquées (ou motif du refus), consignes avant/après, primitives de l'agent
    result          ce que le participant a vu (statut, message)
    agent_at_press, agent_at_answer   état de l'agent à l'appui et à la réponse
    agent_behaviour l'agent tick par tick, de la réponse au joueur jusqu'au vocal suivant ou la fin
                    de l'essai : action, position, objet tenu, intentions, consignes actives

Règle du projet : aucune donnée d'essai n'est perdue en silence. Chaque fichier est écrit de façon
atomique (fichier temporaire puis remplacement) ; si le dossier normal est inaccessible, le fichier
va dans trajectories/_backup/Voice/{uid}/ et l'échec est journalisé. Aucune méthode publique ne
lève : une panne d'écriture ne doit jamais interrompre l'essai. Stdlib uniquement.
"""
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import threading
import time
import wave
from copy import deepcopy
from datetime import datetime

logger = logging.getLogger("overcooked.voice_archive")

ROOT = "trajectories"
HISTORY_SCHEMA = "overcooked.voice_history/1"
RECORD_SCHEMA = "overcooked.voice_record/1"
HISTORY_SUFFIX = "_historique_vocal.json"

# Issue d'un enregistrement côté navigateur. Seul « submitted » est traité (ASR + LLM).
SUBMITTED = "submitted"
CLIENT_OUTCOMES = {
    SUBMITTED,
    "cancelled",          # Échap pendant l'enregistrement
    "game_ended",         # l'essai s'est terminé pendant l'enregistrement
    "disconnected",       # connexion au jeu perdue pendant l'enregistrement
    "too_short",          # moins de 800 octets : rien d'exploitable
    "empty",              # aucun son produit par l'enregistreur (pas de fichier)
    "recorder_error",     # erreur de l'enregistreur du navigateur
    "mic_lost",           # micro débranché pendant l'enregistrement
}
AUDIO_EXTENSIONS = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/mpeg": "mp3",
                    "audio/wav": "wav", "audio/x-wav": "wav"}
_UNSAFE = re.compile(r"[^\w.\- ]")


def now_iso():
    """Heure murale locale avec fuseau, à la milliseconde. Hors ligne (Jetson), l'horloge peut
    dériver : le tick et le temps de l'essai restent les repères fiables."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def timepoint(game=None):
    """Instant d'un événement : heure murale, temps écoulé dans l'essai, tick du jeu."""
    point = {"wall": now_iso(), "time_elapsed": None, "tick": None}
    if game is not None:
        start = getattr(game, "start_time", None)
        if start:
            point["time_elapsed"] = round(time.time() - start, 3)
        point["tick"] = getattr(game, "curr_tick", None)
    return point


def plain(value):
    """Copie JSON pure (tuples -> listes, scalaires numpy -> Python, le reste -> str)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((plain(v) for v in value), key=str)
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:      # noqa: BLE001
            pass
    if hasattr(value, "tolist"):
        return plain(value.tolist())
    return str(value)


def safe_name(value):
    """Composant de chemin sûr : identique pour un identifiant ordinaire, jamais « .. » ni « / »."""
    text = _UNSAFE.sub("_", str(value)).strip() or "_"
    return "_" + text if text in (".", "..") else text


def audio_extension(mime):
    return AUDIO_EXTENSIONS.get(str(mime or "").split(";")[0].strip().lower(), "bin")


def _atomic_write(path, data):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _fingerprint(data):
    if data is None:
        return None
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _json_bytes(data):
    return json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8")


_CODE_VERSION = None


def code_version():
    """Commit git du jeu au démarrage (None hors dépôt), calculé une seule fois."""
    global _CODE_VERSION
    if _CODE_VERSION is None:
        _CODE_VERSION = {"commit": None, "dirty": None}
        here = os.path.dirname(os.path.abspath(__file__))
        try:
            commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=here, capture_output=True,
                                    text=True, timeout=5)
            if commit.returncode == 0:
                status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                                        cwd=here, capture_output=True, text=True, timeout=5)
                _CODE_VERSION = {"commit": commit.stdout.strip(),
                                 "dirty": bool(status.stdout.strip()) if status.returncode == 0 else None}
        except (OSError, subprocess.SubprocessError):
            pass
    return _CODE_VERSION


def trial_config(config):
    """Configuration de l'essai telle que sauvegardée avec la trajectoire (sans les textes de
    questionnaires, volumineux et sans rapport)."""
    cfg = plain(deepcopy(config)) if isinstance(config, dict) else {}
    cfg.pop("qpb", None)
    cfg.pop("hoffman", None)
    return cfg


class VoiceTrialArchive:
    """Archive vocale d'une tentative d'essai. Un essai rejoué (après interruption) réutilise le
    même dossier : les vocaux de chaque tentative sont gardés et numérotés à la suite."""

    def __init__(self, uid, config_id, trial_id, step, trial_index, bloc_key=None, condition=None,
                 layout=None, config=None, root=ROOT):
        self.uid, self.trial_id = uid, trial_id
        labels = (config or {}).get("condition_labels") or {}
        self.trial = {"trial_id": trial_id, "bloc_index": step, "bloc_key": bloc_key,
                      "condition_label": labels.get(str(bloc_key)), "condition": plain(condition),
                      "trial_index": trial_index, "layout": layout}
        self.participant = {"uid": uid, "config_id": config_id}
        self.prefix = safe_name(trial_id)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        self.backup_folder = os.path.join(root, "_backup", "Voice", safe_name(uid), "%s_%s" % (self.prefix, stamp))
        if config_id and uid and trial_id:
            self.folder = os.path.join(root, safe_name(config_id), safe_name(uid), "Voice",
                                       "bloc_%s" % safe_name(step), "essai_%s" % safe_name(trial_index))
        else:
            logger.warning("[VOICE_ARCHIVE] config_id/uid/trial_id manquant (%r, %r, %r) : archive de secours %s",
                           config_id, uid, trial_id, self.backup_folder)
            self.folder = self.backup_folder
        self.config = trial_config(config)
        self.service_info = None
        self.records, self.order, self.paths = {}, [], {}
        self.window = None                  # request_id dont on suit le comportement de l'agent
        self.closed = False
        self._lock = threading.RLock()
        self._tick_failed = False
        self.previous, attempts, used = self._load_previous()
        self.attempt = {"attempt": len(attempts) + 1, "started_at": now_iso(), "ended_at": None,
                        "status": "in_progress"}
        self.attempts = attempts + [self.attempt]
        self.next_index = used + 1

    @classmethod
    def for_game(cls, game, root=ROOT):
        config = getattr(game, "config", None) or {}
        return cls(uid=getattr(game, "participant_uid", None), config_id=config.get("config_id"),
                   trial_id=getattr(game, "trial_id", None), step=getattr(game, "step", None),
                   trial_index=getattr(game, "curr_trial_in_game", None),
                   bloc_key=getattr(game, "bloc_key", None), condition=getattr(game, "curr_condition", None),
                   layout=getattr(game, "curr_layout", None), config=config, root=root)

    # --- Événements -----------------------------------------------------------------------------

    def set_service_info(self, info):
        """Description du service vocal (/info) : réglages, prompts, versions."""
        with self._lock:
            self.service_info = plain(info)
            self.attempt["voice_service"] = self.service_info
            self._guard(self._save_history)

    def press(self, request_id, game):
        """Appui sur la touche vocale : début d'un vocal, fin du suivi du précédent."""
        with self._lock:
            try:
                record = self._record(request_id)
                if "press" in record["timeline"]:
                    return
                record["timeline"]["press"] = timepoint(game)
                record["agent_at_press"] = self._snapshot(game)
                self._close_window(game, "next_vocal")
                self._save(record)
                self._save_history()
            except Exception:      # noqa: BLE001
                logger.exception("[VOICE_ARCHIVE] appui non archivé uid=%s request=%s", self.uid, request_id)

    def receive(self, request_id, game, audio, mime=None, outcome=SUBMITTED, client_duration_ms=None,
                client_extra=None):
        """Fin de l'enregistrement : l'audio est écrit tout de suite, avant tout traitement.
        `client_extra` : capture (pcm | mediarecorder), preroll_ms (audio gardé AVANT l'appui, au
        début du fichier), streamed (envoyé aussi par morceaux pendant l'enregistrement)."""
        with self._lock:
            try:
                record = self._record(request_id)
                record["timeline"]["received"] = timepoint(game)
                record["client"] = {"outcome": outcome, "duration_ms": client_duration_ms, "mime": mime,
                                    **(client_extra or {})}
                if audio:
                    name = "%s.%s" % (self.paths[request_id], audio_extension(mime))
                    path = self._write(name, bytes(audio), overwrite=False)
                    record["audio"] = {"file": os.path.basename(path) if path else None, "path": path,
                                       "mime": mime, "bytes": len(audio),
                                       "sha256": hashlib.sha256(audio).hexdigest(),
                                       "client_duration_ms": client_duration_ms}
                if outcome == SUBMITTED:
                    record["status"] = "processing"
                else:
                    record["status"] = outcome      # jamais traité : le suivi de l'agent part d'ici
                    self._open_window(record, game)
                self._save(record)
                self._save_history()
            except Exception:      # noqa: BLE001
                logger.exception("[VOICE_ARCHIVE] réception non archivée uid=%s request=%s", self.uid, request_id)

    def refuse(self, request_id, game, status, message=""):
        """Vocal refusé par le serveur avant traitement (service occupé, essai terminé...)."""
        with self._lock:
            try:
                record = self._record(request_id)
                record["status"] = status
                record["result"] = {"status": status, "message": message, "delivered": True}
                record["timeline"]["answered"] = timepoint(game)
                self._open_window(record, game)
                self._save(record)
                self._save_history()
            except Exception:      # noqa: BLE001
                logger.exception("[VOICE_ARCHIVE] refus non archivé uid=%s request=%s", self.uid, request_id)

    def answered(self, request_id, game, trace, result, delivered):
        """Fin du traitement (VoiceBridge, sous le verrou de la partie) : trace complète, puis suivi
        de l'agent à partir de cet instant si la réponse a bien été montrée au joueur."""
        with self._lock:
            try:
                record = self._record(request_id)
                trace = plain(trace or {})
                record["timeline"].update(trace.pop("timeline", {}))
                record["timeline"]["answered"] = timepoint(game)
                for key in ("asr", "interpretation", "game"):
                    if key in trace:
                        record[key] = trace[key]
                record["result"] = {**plain(result), "delivered": bool(delivered)}
                # Non montrée : le joueur a annulé (Échap) ou reparlé pendant le traitement.
                record["status"] = result.get("status", "error") if delivered else "not_delivered"
                record["agent_at_answer"] = self._snapshot(game)
                if delivered:
                    self._open_window(record, game)
                else:
                    later = self.order[-1] if self.order and self.order[-1] != request_id else None
                    record["agent_behaviour"] = ({**self._no_window("superseded"), "superseded_by": later}
                                                 if later else self._no_window("not_delivered"))
                self._save(record)
                self._save_history()
            except Exception:      # noqa: BLE001
                logger.exception("[VOICE_ARCHIVE] résultat non archivé uid=%s request=%s", self.uid, request_id)

    def on_tick(self, game, joint_action=None):
        """Appelé à chaque tick de jeu : ajoute l'état de l'agent au vocal suivi. Ne lève jamais."""
        if self.window is None or self.closed or getattr(game, "trial_id", None) != self.trial_id:
            return
        with self._lock:
            try:
                record = self.records.get(self.window)
                if record is not None:
                    record["agent_behaviour"]["ticks"].append(self._snapshot(game, joint_action))
                    record["_dirty"] = True
            except Exception:      # noqa: BLE001
                if not self._tick_failed:          # une seule trace : on est dans la boucle de jeu
                    logger.exception("[VOICE_ARCHIVE] suivi de l'agent interrompu uid=%s", self.uid)
                self._tick_failed = True

    def checkpoint(self):
        """Écrit le vocal suivi s'il a changé (appel périodique : borne la perte en cas de panne)."""
        with self._lock:
            record = self.records.get(self.window) if self.window else None
            if record is not None and record.get("_dirty"):
                self._guard(self._save, record)

    def close(self, game, completed):
        """Fin de l'essai (terminé ou interrompu) : clôt le suivi et écrit tout."""
        with self._lock:
            if self.closed:
                return
            try:
                self._close_window(game, "trial_end" if completed else "trial_interrupted")
                for request_id in self.order:
                    record = self.records[request_id]
                    if record["status"] == "recording":
                        record["status"] = "no_audio_received"
                        record["agent_behaviour"] = self._no_window("no_audio_received")
                        self._save(record)
                self.attempt.update(ended_at=now_iso(), status="completed" if completed else "interrupted")
                self.closed = True
                self._save_history()
            except Exception:      # noqa: BLE001
                self.closed = True
                logger.exception("[VOICE_ARCHIVE] clôture incomplète uid=%s trial=%s", self.uid, self.trial_id)

    # --- Interne --------------------------------------------------------------------------------

    def _guard(self, fn, *args):
        try:
            fn(*args)
        except Exception:      # noqa: BLE001
            logger.exception("[VOICE_ARCHIVE] écriture impossible uid=%s trial=%s", self.uid, self.trial_id)

    def _record(self, request_id):
        record = self.records.get(request_id)
        if record is None:
            index = self.next_index
            self.next_index += 1
            self.paths[request_id] = "%s_voix_%02d" % (self.prefix, index)
            record = {"schema": RECORD_SCHEMA, "index": index, "request_id": request_id,
                      "attempt": self.attempt["attempt"], "participant": self.participant, "trial": self.trial,
                      "status": "recording", "audio": None, "client": None, "timeline": {},
                      "asr": None, "interpretation": None, "game": None, "result": None,
                      "agent_at_press": None, "agent_at_answer": None, "agent_behaviour": None}
            self.records[request_id] = record
            self.order.append(request_id)
        return record

    @staticmethod
    def _snapshot(game, joint_action=None):
        if game is None or not hasattr(game, "voice_agent_snapshot"):
            return None
        return plain(game.voice_agent_snapshot(joint_action))

    @staticmethod
    def _no_window(reason):
        return {"start": None, "end": None, "end_reason": reason, "ticks": []}

    def _active(self, game):
        return (not self.closed and game is not None and getattr(game, "_is_active", False)
                and getattr(game, "trial_id", None) == self.trial_id)

    def _open_window(self, record, game):
        """Suivi de l'agent à partir de maintenant, si ce vocal est le dernier en date."""
        request_id = record["request_id"]
        latest = self.order[-1] if self.order else None
        if latest != request_id:
            record["agent_behaviour"] = {**self._no_window("superseded"), "superseded_by": latest}
        elif not self._active(game):
            record["agent_behaviour"] = self._no_window("trial_ended_before_answer")
        else:
            self._close_window(game, "next_vocal")
            record["agent_behaviour"] = {"start": timepoint(game), "end": None, "end_reason": None, "ticks": []}
            self.window = request_id

    def _close_window(self, game, reason):
        if self.window is None:
            return
        record = self.records[self.window]
        self.window = None
        record["agent_behaviour"].update(end=timepoint(game), end_reason=reason)
        self._save(record)

    def _write(self, name, data, overwrite=True):
        """Écrit dans le dossier normal, sinon dans le dossier de secours. Chemin écrit ou None."""
        for folder in (self.folder, self.backup_folder):
            path = os.path.join(folder, name)
            if not overwrite and os.path.exists(path):
                root, ext = os.path.splitext(name)
                path = os.path.join(folder, "%s_%s%s" % (root, time.strftime("%Y%m%dT%H%M%S"), ext))
            try:
                _atomic_write(path, data)
            except Exception:      # noqa: BLE001
                logger.exception("[VOICE_ARCHIVE] écriture impossible : %s", path)
                continue
            if folder != self.folder:
                logger.warning("[VOICE_ARCHIVE_BACKUP] %s écrit en secours (dossier normal %s inaccessible)",
                               path, self.folder)
            return path
        logger.critical("[VOICE_ARCHIVE_LOST] %s non écrit (uid=%s trial=%s)", name, self.uid, self.trial_id)
        return None

    def _save(self, record):
        record.pop("_dirty", None)
        path = self._write(self.paths[record["request_id"]] + ".json", _json_bytes(record))
        if path is None:
            record["_dirty"] = True

    def _summary(self, record):
        timeline, audio = record["timeline"], record.get("audio") or {}
        press, received = timeline.get("press") or {}, timeline.get("received") or {}
        asr, result = record.get("asr") or {}, record.get("result") or {}
        game = record.get("game") or {}
        decoded = (asr.get("audio") or {}).get("duration_s")
        return {
            "index": record["index"], "request_id": record["request_id"], "attempt": record["attempt"],
            "status": record["status"],
            "audio_file": audio.get("file"), "record_file": self.paths[record["request_id"]] + ".json",
            "recorded_at": press.get("wall") or received.get("wall"), "received_at": received.get("wall"),
            "duration_s": decoded, "client_duration_ms": (record.get("client") or {}).get("duration_ms"),
            "tick_press": press.get("tick"), "time_elapsed_press": press.get("time_elapsed"),
            "tick_received": received.get("tick"), "time_elapsed_received": received.get("time_elapsed"),
            "tick_answered": (timeline.get("answered") or {}).get("tick"),
            "transcription": asr.get("text"), "applied": bool(game.get("applied")),
            "commands": game.get("commands") if game.get("applied") else [],
            "message": result.get("message"),
        }

    def _prompts(self):
        prompts = (self.service_info or {}).get("prompts")
        if prompts:
            return prompts
        for request_id in reversed(self.order):           # service sans /info : déduits des traces
            record = self.records[request_id]
            llms = ((record.get("interpretation") or {}).get("response") or {}).get("trace", {}).get("llms") or []
            engine = (record.get("asr") or {}).get("engine") or {}
            if llms or engine:
                return {"asr_initial_prompt": engine.get("initial_prompt"),
                        "llm_system_prompt": llms[0]["system_prompt"] if llms else None}
        return None

    def _attempts_view(self):
        """Tentatives pour l'historique : la description du service vocal n'y est recopiée que si
        elle diffère de celle de la tentative en cours (en tête de fichier) ; sinon son empreinte."""
        latest = _fingerprint(self.service_info)
        view = []
        for attempt in self.attempts:
            attempt = dict(attempt)
            info = attempt.pop("voice_service", None)
            if info is not None:
                attempt["voice_service_sha256"] = _fingerprint(info)
                if attempt["voice_service_sha256"] != latest:
                    attempt["voice_service"] = info
            view.append(attempt)
        return view

    def _save_history(self):
        history = {
            "schema": HISTORY_SCHEMA, "participant": self.participant, "trial": self.trial,
            "folder": self.folder, "updated_at": now_iso(), "code_version": code_version(),
            "attempts": self._attempts_view(), "config": self.config,
            "voice_service": self.service_info, "prompts": self._prompts(),
            "recordings": self.previous + [self._summary(self.records[r]) for r in self.order],
        }
        self._write(self.prefix + HISTORY_SUFFIX, _json_bytes(history))

    def _load_previous(self):
        """(vocaux des tentatives précédentes, tentatives, plus grand numéro déjà pris)."""
        used = 0
        try:
            names = os.listdir(self.folder)
        except OSError:
            names = []
        pattern = re.compile(re.escape(self.prefix) + r"_voix_(\d+)")
        for name in names:
            match = pattern.match(name)
            if match:
                used = max(used, int(match.group(1)))
        path = os.path.join(self.folder, self.prefix + HISTORY_SUFFIX)
        if not os.path.exists(path):
            return [], [], used
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            recordings, attempts = list(data.get("recordings") or []), list(data.get("attempts") or [])
            # Description du service d'une tentative précédente, stockée en tête de fichier.
            previous_info = data.get("voice_service")
            for attempt in attempts:
                if ("voice_service" not in attempt and previous_info is not None
                        and attempt.get("voice_service_sha256") == _fingerprint(previous_info)):
                    attempt["voice_service"] = previous_info
        except Exception:      # noqa: BLE001 — illisible : mis de côté, jamais effacé
            aside = "%s.illisible-%s" % (path, time.strftime("%Y%m%dT%H%M%S"))
            logger.exception("[VOICE_ARCHIVE] historique illisible, renommé %s", aside)
            try:
                os.replace(path, aside)
            except OSError:
                pass
            return [], [], used
        for attempt in attempts:
            if attempt.get("status") == "in_progress":       # serveur arrêté pendant cette tentative
                attempt["status"] = "unterminated"
        used = max([used] + [r.get("index") or 0 for r in recordings])
        return recordings, attempts, used


def pcm_wav(pcm, rate=16000):
    """PCM 16 bits mono -> WAV (format envoyé par le navigateur)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(pcm))
    return buffer.getvalue()


class ChunkBackup:
    """Copie de secours des morceaux relayés PENDANT l'enregistrement (/voice/chunk).

    Normalement l'enregistrement complet arrive ensuite (/voice/submit) et la copie est jetée. Si
    l'essai se ferme avant (page quittée en pleine phrase à la fin du chrono : l'envoi d'un WAV de
    plus de 64 Ko ne survit pas au changement de page), `flush` archive ces morceaux en WAV partiel
    (fin manquante, < 0,2 s en général) au lieu de laisser l'appui sans audio."""

    def __init__(self, max_bytes, kept=3):
        self._chunks, self._max, self._kept, self._lock = {}, max_bytes, kept, threading.Lock()

    def add(self, uid, request_id, offset, pcm):
        """Morceau à la suite des précédents seulement ; borné en taille et en nombre."""
        key = (uid, request_id)
        with self._lock:
            if key not in self._chunks:
                if offset != 0:
                    return
                mine = [k for k in self._chunks if k[0] == uid]
                for old in mine[:max(0, len(mine) - self._kept + 1)]:
                    del self._chunks[old]
                self._chunks[key] = bytearray()
            kept = self._chunks[key]
            if offset == len(kept) // 2 and len(kept) + len(pcm) <= self._max:
                kept += pcm

    def discard(self, uid, request_id):
        with self._lock:
            self._chunks.pop((uid, request_id), None)

    def flush(self, uid, archive, game, call=lambda fn, *args: fn(*args)):
        """Archive en WAV partiel les enregistrements de cet essai restés sans audio. `call(fn, *args)` :
        appel sous le verrou de la partie. Renvoie les request_id archivés ainsi."""
        with self._lock:
            mine = {k[1]: self._chunks.pop(k) for k in list(self._chunks) if k[0] == uid}
        saved = []
        for request_id, pcm in mine.items():
            record = archive.records.get(request_id)
            if not pcm or record is None or record.get("status") != "recording":
                continue
            call(archive.receive, request_id, game, pcm_wav(pcm), "audio/wav", "game_ended", None,
                 {"capture": "pcm", "source": "stream_chunks", "partial": True})
            saved.append(request_id)
        return saved


def save_orphan(uid, config_id, request_id, audio, mime, outcome, client_duration_ms, reason, root=ROOT):
    """Vocal reçu sans essai identifiable (arrivé après la fin de l'essai et inconnu de son archive) :
    gardé en secours avec ce qu'on en sait. Renvoie le dossier écrit, ou None."""
    folder = os.path.join(root, "_backup", "Voice", safe_name(uid or "UNKNOWN"))
    name = "orphelin_%s_%s" % (time.strftime("%Y%m%dT%H%M%S"), safe_name(request_id))
    meta = {"schema": RECORD_SCHEMA, "orphan": True, "reason": reason, "uid": uid, "config_id": config_id,
            "request_id": request_id, "received_at": now_iso(), "mime": mime, "client_outcome": outcome,
            "client_duration_ms": client_duration_ms, "bytes": len(audio or b""),
            "sha256": hashlib.sha256(audio).hexdigest() if audio else None}
    try:
        if audio:
            meta["audio_file"] = "%s.%s" % (name, audio_extension(mime))
            _atomic_write(os.path.join(folder, meta["audio_file"]), bytes(audio))
        _atomic_write(os.path.join(folder, name + ".json"), _json_bytes(meta))
    except Exception:      # noqa: BLE001
        logger.critical("[VOICE_ARCHIVE_LOST] vocal orphelin non écrit uid=%s request=%s", uid, request_id,
                        exc_info=True)
        return None
    logger.warning("[VOICE_ARCHIVE_ORPHAN] vocal sans essai (%s) gardé dans %s", reason, folder)
    return folder
