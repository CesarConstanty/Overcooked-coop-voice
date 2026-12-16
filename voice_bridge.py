"""Pont entre le jeu et le service vocal local (voice_service).

Stdlib + requests uniquement. Tourne dans la boucle eventlet du jeu : `requests` y est coopératif,
aucun calcul n'est fait ici. Règle absolue : une panne du service vocal devient un message au
joueur, jamais une exception vers le jeu.

Pendant l'enregistrement, les morceaux d'audio reçus du navigateur sont relayés au service vocal
(`stream_chunk`), avec le contexte de la partie : il transcrit et interprète dès la fin de la parole.
La requête finale (`run`, `streamed=True`) lui permet de reprendre ce travail s'il porte exactement
sur le même audio et le même texte. Le relais n'est qu'une avance : en cas d'échec, rien ne change.
"""
import base64
import hashlib
import logging
import os
import re
import threading
from time import time

import requests

from voice_archive import timepoint

logger = logging.getLogger("overcooked.voice")

REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_AUDIO_BYTES = int(os.getenv("VOICE_MAX_AUDIO_BYTES", str(512 * 1024)))
MAX_PARALLEL = int(os.getenv("VOICE_MAX_PARALLEL", "4"))
MAX_CHUNK_BYTES = 64 * 1024     # morceau d'enregistrement en cours : 2 s de PCM 16 kHz

MESSAGES = {
    "unavailable": "La commande vocale est indisponible. Utilise les boutons.",
    "busy": "Le service vocal est occupé, réessaie.",
    "bad_audio": "L'enregistrement est illisible, réessaie.",
    "too_long": "L'enregistrement est trop long, réessaie plus court.",
    "empty": "Je n'ai rien entendu.",
    "stale": "La situation a changé, la consigne n'a pas été appliquée.",
    "recipe_not_ordered": "Cette soupe n'est plus dans les commandes.",
    "subtask_unavailable": "Cette étape n'existe pas dans cette partie.",
    "nothing_left": "Il ne me resterait plus rien à faire.",
    "not_allowed": "Cette consigne n'est pas disponible dans cette partie.",
    "agent_unsupported": "Cet agent ne suit pas les consignes vocales.",
    "disabled": "La commande vocale est désactivée.",
    "invalid": "Je n'ai pas réussi à interpréter la phrase, peux-tu reformuler ?",
}
HEADERS = {"X-Voice-Client": "overcooked"}


def stream_id(uid, request_id):
    """Identifiant de l'enregistrement pour le service vocal, propre au participant."""
    return "s" + hashlib.sha256(("%s:%s" % (uid, request_id)).encode("utf-8")).hexdigest()[:40]


class VoiceBridge:
    """Une demande active par joueur : la nouvelle remplace l'ancienne.

    `on_answer(uid, game, request_id, trace, result, delivered)` (facultatif) est appelé sous le
    verrou de la partie juste avant la réponse au joueur, avec la trace complète du traitement :
    c'est ce qu'archive voice_archive.py."""

    def __init__(self, get_game, send, base_url=None, http=requests, asr_timeout=15, llm_timeout=15,
                 on_answer=None):
        self._get_game, self._send, self._http, self._on_answer = get_game, send, http, on_answer
        self._url = (base_url or os.getenv("VOICE_SERVICE_URL", "http://127.0.0.1:5055")).rstrip("/")
        self._asr_timeout, self._llm_timeout = (1.5, asr_timeout), (1.5, llm_timeout)
        self._active, self._lock, self._running = {}, threading.Lock(), 0

    def health(self):
        try:
            r = self._http.get(self._url + "/health", headers=HEADERS, timeout=(1, 2))
            data = r.json() if r.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            data = {}
        return {"asr": data.get("asr") is True, "llm": data.get("llm") is True}

    def info(self):
        """Configuration complète du service vocal (/info), ou {"error": ...}. Ne lève jamais."""
        try:
            r = self._http.get(self._url + "/info", headers=HEADERS, timeout=(1, 5))
            data = r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError) as exc:
            return {"error": type(exc).__name__}
        return data if isinstance(data, dict) else {"error": "http_%s" % r.status_code}

    def begin(self, uid, request_id):
        """Réserve une place. False si trop de demandes sont déjà en cours."""
        with self._lock:
            if self._running >= MAX_PARALLEL:
                return False
            self._running += 1
            self._active[uid] = request_id
            return True

    def cancel(self, uid, request_id=None):
        with self._lock:
            if request_id is None or self._active.get(uid) == request_id:
                self._active.pop(uid, None)

    def _is_current(self, uid, request_id):
        with self._lock:
            return self._active.get(uid) == request_id

    def stream_chunk(self, uid, request_id, game, offset, pcm):
        """Morceau d'un enregistrement en cours (PCM 16 bits 16 kHz), relayé avec le contexte de jeu.
        True si le service l'a pris. Ne lève jamais, ne journalise pas chaque échec (6 par seconde)."""
        try:
            config = (getattr(game, "config", None) or {}).get("voice") or {}
            with game.lock:
                context = game.voice_context()
            body = {"id": stream_id(uid, request_id), "offset": int(offset),
                    "pcm": base64.b64encode(pcm).decode("ascii"), "context": context,
                    "rules_first": bool(config.get("rules_first", True))}
            r = self._http.post(self._url + "/stream", headers=HEADERS, json=body, timeout=(0.5, 2))
            return r.status_code == 200 and r.json().get("accepted") is True
        except Exception:                        # noqa: BLE001 — service absent, réponse illisible...
            logger.debug("[VOICE] morceau non relayé uid=%s", uid, exc_info=True)
            return False

    def drop_stream(self, uid, request_id):
        """Enregistrement annulé : le service vocal oublie ce qu'il a commencé. Ne lève jamais."""
        try:
            self._http.post(self._url + "/stream/drop", headers=HEADERS, timeout=(0.5, 2),
                            json={"id": stream_id(uid, request_id)})
        except Exception:                        # noqa: BLE001
            logger.debug("[VOICE] abandon non relayé uid=%s", uid, exc_info=True)

    def run(self, uid, request_id, game, trial_id, audio, trace=None, streamed=False):
        """Traite une demande réservée par `begin`. Ne lève jamais.

        `trace` (dict, facultatif) reçoit tout le détail du traitement pour l'archive vocale.
        `streamed` : l'enregistrement a aussi été relayé par morceaux (stream_chunk)."""
        trace = {} if trace is None else trace
        trace.setdefault("timeline", {})
        trace["streamed"] = bool(streamed)
        event = {"request_id": request_id, "time_submitted": self._elapsed(game),
                 "audio_bytes": len(audio), "status": "pending"}
        try:
            with game.lock:
                game.voice_events.append(event)     # visible dans l'essai même s'il finit avant la réponse
            result = self._process(uid, request_id, game, trial_id, audio, event, trace, streamed)
        except Exception:
            logger.exception("[VOICE] échec inattendu uid=%s", uid)
            result = self._error("unavailable")
        finally:
            with self._lock:
                self._running -= 1
        current = self._is_current(uid, request_id)
        event.update(status=result["status"] if current else "cancelled", reason=result.get("reason", ""),
                     message=result.get("message", ""), time_done=self._elapsed(game))
        if self._on_answer is not None:
            try:
                with game.lock:
                    self._on_answer(uid, game, request_id, trace, result, current)
            except Exception:
                logger.exception("[VOICE] archivage du résultat impossible uid=%s", uid)
        if current:
            self.cancel(uid, request_id)
            self._send(uid, "voice_result", {"request_id": request_id, **result})

    # --- interne -----------------------------------------------------------------------------

    @staticmethod
    def _elapsed(game):
        return round(time() - getattr(game, "start_time", time()), 3)

    @staticmethod
    def _primitives(game):
        """Primitives effectivement poussées à l'agent (forced_recipe, forced_subtask...)."""
        try:
            return game.agent_primitives() if hasattr(game, "agent_primitives") else None
        except Exception:
            logger.exception("[VOICE] primitives de l'agent illisibles")
            return None

    @staticmethod
    def _error(reason, status="error", **extra):
        return {"status": status, "reason": reason, "message": MESSAGES.get(reason, MESSAGES["unavailable"]),
                "commands": [], **extra}

    def _post(self, path, timeout, **kw):
        """(json, None) ou (None, code d'erreur)."""
        headers = {**HEADERS, **kw.pop("headers", {})}
        try:
            r = self._http.post(self._url + path, headers=headers, timeout=timeout, **kw)
        except requests.RequestException as exc:
            logger.warning("[VOICE] %s injoignable : %s", path, type(exc).__name__)
            return None, "unavailable"
        if r.status_code == 200:
            try:
                data = r.json()
            except ValueError:
                data = None
            return (data, None) if isinstance(data, dict) else (None, "unavailable")
        if r.status_code == 503:
            return None, "busy" if "busy" in r.text else "unavailable"
        if r.status_code == 413:
            return None, "too_long"
        if r.status_code == 422 and path == "/asr":
            return None, "too_long" if "too_long" in r.text else "bad_audio"
        if r.status_code == 422:
            # Requête refusée par le service (ex. service lancé avant une mise à jour du jeu) :
            # ce n'est pas l'audio qui est en cause.
            logger.warning("[VOICE] %s refusé (422) : redémarrer le service vocal ?", path)
        return None, "unavailable"

    def _process(self, uid, request_id, game, trial_id, audio, event, trace, streamed=False):
        mark = lambda name: trace["timeline"].__setitem__(name, timepoint(game))
        stream = {"X-Voice-Stream": stream_id(uid, request_id)} if streamed else {}
        self._send(uid, "voice_status", {"request_id": request_id, "state": "transcribing"})
        mark("asr_sent")
        asr, error = self._post("/asr", self._asr_timeout, data=audio,
                                headers={"Content-Type": "application/octet-stream", **stream})
        mark("asr_done")
        trace["asr"] = asr if asr is not None else {"error": error}
        if error:
            return self._error(error)
        text = str(asr.get("text") or "").strip()
        event.update(transcription=text, asr_ms=asr.get("ms"), audio=asr.get("audio"), asr_reason=asr.get("reason"),
                     asr_model=asr.get("model"))
        if not text:
            return self._error("empty", "no_command", transcription="")
        if not self._is_current(uid, request_id):
            if streamed:
                self.drop_stream(uid, request_id)      # son interprétation spéculative ne servira plus
            return self._error("stale")
        self._send(uid, "voice_status", {"request_id": request_id, "state": "interpreting", "transcription": text})

        config = (getattr(game, "config", None) or {}).get("voice") or {}
        with game.lock:
            context = game.voice_context()
        body = {"text": text, "context": context, "rules_first": bool(config.get("rules_first", True))}
        trace["interpretation"] = {"request": body}
        mark("interpret_sent")
        data, error = self._post("/interpret", self._llm_timeout, json=body, headers=stream)
        mark("interpret_done")
        trace["interpretation"]["response"] = data if data is not None else {"error": error}
        if error:
            return self._error(error, transcription=text)
        commands = data.get("commands") or []
        event.update(source=data.get("source"), commands=commands, llm_raw=data.get("llm_raw"),
                     llm_model=data.get("llm_model"), confirm_model=data.get("confirm_model"),
                     confirm_raw=data.get("confirm_raw"), timings_ms=data.get("timings_ms"))
        result = {"status": data.get("status", "error"), "reason": data.get("reason", ""),
                  "message": data.get("message", ""), "commands": [], "transcription": text}
        if result["status"] != "accepted":
            return result

        with game.lock:
            # Réponse tardive : autre partie, essai terminé ou demande annulée -> rien n'est appliqué.
            if not (self._is_current(uid, request_id) and self._get_game(uid) is game
                    and getattr(game, "_is_active", False) and game.trial_id == trial_id):
                trace["game"] = {"applied": False, "reason": "stale", "commands": commands}
                return self._error("stale", "rejected", transcription=text)
            before = game.public_directives()
            mark("applied")
            applied, reason = game.apply_voice_commands(commands, request_id)
            directives = game.public_directives() if applied else None
            trace["game"] = {"applied": applied, "reason": reason, "commands": commands,
                             "directives_before": before, "directives_after": game.public_directives(),
                             "agent_primitives": self._primitives(game)}
        if not applied:
            return self._error(reason, "rejected", transcription=text)
        result.update(commands=commands, directives=directives)
        return result
