"""Transcription et interprétation pendant l'enregistrement (spéculatives).

Le navigateur envoie l'audio (PCM 16 bits, 16 kHz) par morceaux pendant que le participant parle ;
le jeu les relaie ici avec le contexte de la partie. Dès que le filtre de voix voit la parole
s'arrêter (dernière parole + VOICE_ASR_TAIL_S), la phrase est transcrite, puis interprétée, sans
attendre l'appui de fin. À l'appui, la requête finale apporte l'enregistrement complet :

  - transcription : reprise seulement si l'audio coupé de la requête finale est identique,
    échantillon pour échantillon, à celui de la transcription spéculative (même entrée, même
    calcul : même résultat). Sinon (le participant a repris la parole, morceau perdu, coupure
    différente) elle est refaite.
  - interprétation : reprise seulement pour le même texte, le même contexte de jeu et le même
    mode ; sinon l'interprétation spéculative est annulée (connexion à Ollama coupée) et refaite.

Rien de spéculatif n'est jamais appliqué au jeu : seule la requête finale répond. Une panne ici
ne fait que ramener au calcul après l'appui (comportement sans flux).
"""
import json
import logging
import threading
import time

import numpy as np

from .asr import SAMPLE_RATE, pcm16_to_float
from .llm import Cancel

logger = logging.getLogger("voice_service.stream")

MAX_SESSIONS = 8           # enregistrements suivis en même temps (un par participant, en pratique)
IDLE_S = 20                # session abandonnée (ni fin ni annulation) : oubliée, calculs annulés
WAIT_S = 15                # attente maximale d'un calcul spéculatif déjà lancé


def interpret_key(text, context, rules_first):
    """Ce qui détermine une interprétation : texte, contexte de jeu (canonique), mode."""
    return text.strip(), json.dumps(context, sort_keys=True, ensure_ascii=False), bool(rules_first)


class Job:
    """Calcul spéculatif : terminé (`done`) avec un résultat, ou None en cas d'échec."""

    def __init__(self):
        self.done, self.result = threading.Event(), None
        self.started, self.finished, self.ms = time.monotonic(), None, None

    def finish(self, result):
        self.finished = time.monotonic()
        self.result, self.ms = result, round((self.finished - self.started) * 1000)
        self.done.set()


class Session:
    def __init__(self, sid):
        self.id, self.pcm = sid, bytearray()
        self.context, self.rules_first = None, True
        self.created = self.updated = time.monotonic()
        self.dirty = self.closed = False
        self.broken = None                  # gap | too_long : plus aucune spéculation
        self.asr = None                     # {"end", "input", "job"}
        self.interp = None                  # {"key", "job", "cancel"}
        self.endpoints = []                 # fins de parole vues pendant l'enregistrement (archive)

    def samples(self):
        return pcm16_to_float(bytes(self.pcm))


class Streams:
    """`get_asr()` : moteur ASR prêt ou None ; `asr_gate` : file du moteur ASR ;
    `run_interpret(text, context, rules_first, cancel)` : InterpretResponse ou None (annulé, erreur)."""

    def __init__(self, settings, get_asr, asr_gate, run_interpret):
        self.s, self._get_asr, self._gate, self._interpret = settings, get_asr, asr_gate, run_interpret
        self._sessions, self._lock = {}, threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._stopped = False
        self._max_bytes = int(settings.max_audio_s * SAMPLE_RATE) * 2
        self._thread = None                 # lancé au premier morceau reçu

    def stop(self):
        with self._lock:
            self._stopped = True
            sessions, self._sessions = list(self._sessions.values()), {}
            self._wake.notify_all()
        for session in sessions:
            self._cancel_interp(session)

    # --- Requêtes ---------------------------------------------------------------------------

    def add(self, sid, offset, pcm, context, rules_first):
        """Morceau d'enregistrement. `offset` : rang du premier échantillon. Refus (sans effet sur
        la requête finale) si un morceau manque : la session ne spécule plus."""
        drop = []
        with self._lock:
            drop = self._expire()
            session = self._sessions.get(sid)
            if session is None:
                if offset != 0:
                    return {"accepted": False, "reason": "gap"}
                if len(self._sessions) >= MAX_SESSIONS:
                    oldest = min(self._sessions.values(), key=lambda s: s.updated)
                    drop.append(self._sessions.pop(oldest.id))
                session = self._sessions[sid] = Session(sid)
            if session.closed or session.broken:
                return {"accepted": False, "reason": session.broken or "closed"}
            if offset != len(session.pcm) // 2 or len(pcm) % 2:
                session.broken = "gap"
            elif len(session.pcm) + len(pcm) > self._max_bytes:
                session.broken = "too_long"
            else:
                session.pcm += pcm
                session.context, session.rules_first = context, rules_first
                session.updated, session.dirty = time.monotonic(), True
                if self._thread is None:
                    self._thread = threading.Thread(target=self._run, name="voice-stream", daemon=True)
                    self._thread.start()
                self._wake.notify()
            reply = {"accepted": session.broken is None, "reason": session.broken,
                     "samples": len(session.pcm) // 2}
        for old in drop:
            self._cancel_interp(old)
        return reply

    def drop(self, sid):
        """Enregistrement annulé : oublié, interprétation en cours annulée."""
        with self._lock:
            session = self._sessions.pop(sid, None)
        if session is not None:
            self._cancel_interp(session)

    def reuse_asr(self, sid, samples):
        """Pour la requête finale : (Transcript | None, info). `samples` = audio final déjà coupé."""
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                return None, {"reused": False, "reason": "no_stream"}
            session.closed = True               # plus de spéculation : la requête finale décide
            asr, broken = session.asr, session.broken
            info = {"reused": False, "chunks_samples": len(session.pcm) // 2,
                    "endpoints": list(session.endpoints), "broken": broken}
        if asr is None:
            reason = "no_endpoint"
        elif asr["end"] != samples.size or not np.array_equal(asr["input"], samples):
            reason = "different_audio"          # parole reprise après la fin vue, ou autre coupe
        elif not asr["job"].done.wait(WAIT_S) or asr["job"].result is None:
            reason = "failed"
        else:
            # Avance : temps écoulé entre la fin du calcul anticipé et sa reprise
            # (~0 : la requête finale est arrivée avant la fin et a attendu ce calcul).
            info.update(reused=True, reason="same_audio", computed_ms=asr["job"].ms,
                        ready_ahead_ms=round((time.monotonic() - asr["job"].finished) * 1000))
            return asr["job"].result, info
        # L'interprétation spéculative continue : la transcription refaite peut donner le même texte
        # (« euh » final ignoré...). reuse_interpret l'annule si le texte final diffère.
        info["reason"] = reason
        return None, info

    def reuse_interpret(self, sid, text, context, rules_first):
        """Pour la requête finale : (InterpretResponse | None, info). La session est close ensuite."""
        with self._lock:
            session = self._sessions.pop(sid, None)
        if session is None or session.interp is None:
            return None, {"reused": False, "reason": "no_stream" if session is None else "none"}
        interp = session.interp
        if interp["key"] != interpret_key(text, context, rules_first):
            interp["cancel"].set()
            return None, {"reused": False, "reason": "different_text_or_context"}
        waited = time.monotonic()
        if not interp["job"].done.wait(WAIT_S) or interp["job"].result is None:
            interp["cancel"].set()
            return None, {"reused": False, "reason": "failed"}
        return interp["job"].result, {"reused": True, "reason": "same_text_and_context",
                                      "computed_ms": interp["job"].ms,
                                      "waited_ms": round((time.monotonic() - waited) * 1000)}

    # --- Fil de calcul ----------------------------------------------------------------------

    def _expire(self):
        """Sous verrou : retire les sessions abandonnées ; à annuler hors verrou."""
        now = time.monotonic()
        old = [sid for sid, s in self._sessions.items() if now - s.updated > IDLE_S]
        return [self._sessions.pop(sid) for sid in old]

    def _run(self):
        while True:
            with self._lock:
                while not self._stopped and not any(s.dirty for s in self._sessions.values()):
                    self._wake.wait(timeout=IDLE_S / 2)
                    expired = self._expire()
                    for old in expired:
                        threading.Thread(target=self._cancel_interp, args=(old,), daemon=True).start()
                if self._stopped:
                    return
                session = next(s for s in self._sessions.values() if s.dirty)
                session.dirty = False
                samples, context, rules_first = session.samples(), session.context, session.rules_first
            try:
                self._speculate(session, samples, context, rules_first)
            except Exception:                    # noqa: BLE001 — une spéculation ne doit rien casser
                logger.exception("transcription spéculative impossible")

    def _speculate(self, session, samples, context, rules_first):
        engine = self._get_asr()
        if engine is None or not hasattr(engine, "transcribe_samples"):
            return
        end, reliable = engine.speech_end(samples)
        if end is None or end > reliable:
            return                              # pas de parole, ou elle n'est pas (encore) finie
        cut = samples[:end]
        with self._gate:                        # même file que la requête finale : jamais deux calculs
            with self._lock:
                if session.closed or (session.asr is not None and session.asr["end"] == end):
                    return
                job = Job()
                session.asr = {"end": end, "input": cut, "job": job}
            try:
                result = engine.transcribe_samples(cut)
            except Exception:                    # noqa: BLE001
                logger.exception("transcription spéculative impossible")
                result = None
            job.finish(result)
            with self._lock:
                session.endpoints.append({"end_s": round(end / SAMPLE_RATE, 3),
                                          "received_s": round(samples.size / SAMPLE_RATE, 3),
                                          "text": result.text if result else None, "asr_ms": job.ms})
        if result is not None and result.text and context is not None:
            self._start_interpret(session, result.text, context, rules_first)

    def _start_interpret(self, session, text, context, rules_first):
        key = interpret_key(text, context, rules_first)
        with self._lock:
            old = session.interp
            if old is not None and old["key"] == key:
                return
            job, cancel = Job(), Cancel()
            session.interp = {"key": key, "job": job, "cancel": cancel}
        if old is not None:
            old["cancel"].set()

        def work():
            try:
                job.finish(self._interpret(text, context, rules_first, cancel))
            except Exception:                    # noqa: BLE001
                logger.exception("interprétation spéculative impossible")
                job.finish(None)
        threading.Thread(target=work, name="voice-interpret", daemon=True).start()

    @staticmethod
    def _cancel_interp(session):
        if session.interp is not None:
            session.interp["cancel"].set()
