"""Pont entre le jeu et le service vocal local (voice_service).

Stdlib + requests uniquement. Tourne dans la boucle eventlet du jeu : `requests` y est coopératif,
aucun calcul n'est fait ici. Règle absolue : une panne du service vocal devient un message au
joueur, jamais une exception vers le jeu.
"""
import logging
import os
import re
import threading
from time import time

import requests

logger = logging.getLogger("overcooked.voice")

REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_AUDIO_BYTES = int(os.getenv("VOICE_MAX_AUDIO_BYTES", str(512 * 1024)))
MAX_PARALLEL = int(os.getenv("VOICE_MAX_PARALLEL", "4"))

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


class VoiceBridge:
    """Une demande active par joueur : la nouvelle remplace l'ancienne."""

    def __init__(self, get_game, send, base_url=None, http=requests, asr_timeout=15, llm_timeout=15):
        self._get_game, self._send, self._http = get_game, send, http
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

    def run(self, uid, request_id, game, trial_id, audio):
        """Traite une demande réservée par `begin`. Ne lève jamais."""
        event = {"request_id": request_id, "time_submitted": self._elapsed(game),
                 "audio_bytes": len(audio), "status": "pending"}
        try:
            with game.lock:
                game.voice_events.append(event)     # visible dans l'essai même s'il finit avant la réponse
            result = self._process(uid, request_id, game, trial_id, audio, event)
        except Exception:
            logger.exception("[VOICE] échec inattendu uid=%s", uid)
            result = self._error("unavailable")
        finally:
            with self._lock:
                self._running -= 1
        current = self._is_current(uid, request_id)
        event.update(status=result["status"] if current else "cancelled", reason=result.get("reason", ""),
                     message=result.get("message", ""), time_done=self._elapsed(game))
        if current:
            self.cancel(uid, request_id)
            self._send(uid, "voice_result", {"request_id": request_id, **result})

    # --- interne -----------------------------------------------------------------------------

    @staticmethod
    def _elapsed(game):
        return round(time() - getattr(game, "start_time", time()), 3)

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

    def _process(self, uid, request_id, game, trial_id, audio, event):
        self._send(uid, "voice_status", {"request_id": request_id, "state": "transcribing"})
        asr, error = self._post("/asr", self._asr_timeout, data=audio,
                                headers={"Content-Type": "application/octet-stream"})
        if error:
            return self._error(error)
        text = str(asr.get("text") or "").strip()
        event.update(transcription=text, asr_ms=asr.get("ms"), audio=asr.get("audio"), asr_reason=asr.get("reason"),
                     asr_model=asr.get("model"))
        if not text:
            return self._error("empty", "no_command", transcription="")
        if not self._is_current(uid, request_id):
            return self._error("stale")
        self._send(uid, "voice_status", {"request_id": request_id, "state": "interpreting", "transcription": text})

        config = (getattr(game, "config", None) or {}).get("voice") or {}
        with game.lock:
            context = game.voice_context()
        data, error = self._post("/interpret", self._llm_timeout, json={
            "text": text, "context": context, "rules_first": bool(config.get("rules_first", True))})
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
                return self._error("stale", "rejected", transcription=text)
            applied, reason = game.apply_voice_commands(commands, request_id)
            directives = game.public_directives() if applied else None
        if not applied:
            return self._error(reason, "rejected", transcription=text)
        result.update(commands=commands, directives=directives)
        return result
