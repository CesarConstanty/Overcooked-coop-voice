"""Service HTTP local ASR + interprétation.

    python -m voice_service.server

Processus distinct du jeu : les calculs natifs (CTranslate2) ne peuvent pas bloquer sa boucle
eventlet. Aucun fichier audio n'est écrit sur disque ici : c'est le jeu qui archive les
enregistrements du participant (voice_archive.py), avec la trace que renvoie ce service.
"""
import hashlib
import logging
import platform
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .asr import INITIAL_PROMPT, AsrError, build_asr
from .interpreter import SYSTEM_PROMPT, USER_PREFIX, interpret
from .llm import LlmError, build_confirm_llm, build_llm
from .schema import InterpretRequest
from .settings import Settings

logger = logging.getLogger("voice_service")
PRIME_RETRY_S = 5
CLIENT_HEADER = "x-voice-client"     # en-tête non standard : interdit l'appel direct par un site tiers


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _describe(engine):
    """Réglages d'un moteur, sans jamais lever (moteur de test, Ollama absent...)."""
    try:
        return engine.describe() if engine is not None and hasattr(engine, "describe") else None
    except Exception as exc:                 # noqa: BLE001 — description seulement, jamais bloquante
        return {"error": type(exc).__name__}


def _versions():
    versions = {"python": platform.python_version()}
    for name in ("faster_whisper", "ctranslate2", "fastapi", "pydantic"):
        try:
            versions[name] = __import__(name).__version__
        except Exception:                    # noqa: BLE001 — module absent ou sans version
            versions[name] = None
    return versions


class Gate:
    """Un seul calcul à la fois ; au-delà de `max_waiting` en attente, refus immédiat."""

    def __init__(self, max_waiting):
        self._lock, self._count_lock = threading.Lock(), threading.Lock()
        self._waiting, self._max = 0, max_waiting

    def __enter__(self):
        with self._count_lock:
            if self._waiting > self._max:
                raise HTTPException(503, "busy")
            self._waiting += 1
        self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()
        with self._count_lock:
            self._waiting -= 1


def create_app(settings=None, asr=None, llm=None, confirm=None):
    settings = settings or Settings()
    state = {"asr": asr, "llm": llm or build_llm(settings), "asr_ready": asr is not None,
             "confirm": confirm if confirm is not None else build_confirm_llm(settings)}
    state["llm_ready"] = state["llm_warned"] = False
    prime_lock, stop = threading.Lock(), threading.Event()
    # Une file par modèle : chacun a son propre exécuteur dans Ollama, les deux calculent en même temps.
    asr_gate, llm_gate, confirm_gate = (Gate(settings.max_waiting) for _ in range(3))

    def load():
        try:
            if state["asr"] is None:
                engine = build_asr(settings)
                engine.warmup()
                state["asr"], state["asr_ready"] = engine, True
                logger.info("ASR prêt : %s", settings.asr_model)
        except Exception:
            logger.exception("chargement ASR impossible (%s)", settings.asr_model)
        load_llm()

    def load_llm():
        while not prime():                       # Ollama peut démarrer (ou revenir) après ce service
            if stop.wait(PRIME_RETRY_S):
                return

    def prime():
        """Charge le modèle et lit la partie fixe du prompt (une minute environ sur CPU)."""
        if not prime_lock.acquire(blocking=False):
            return state["llm_ready"]
        try:
            with llm_gate:
                state["llm"].prime(SYSTEM_PROMPT, USER_PREFIX)
            if state["confirm"] is not None:
                with confirm_gate:
                    state["confirm"].prime(SYSTEM_PROMPT, USER_PREFIX)
            logger.info("LLM prêt : %s%s", settings.llm_model, " (confirmé par %s)"
                        % settings.llm_confirm_model if state["confirm"] is not None else "")
            state["llm_ready"], state["llm_warned"] = True, False
        except (LlmError, HTTPException) as exc:
            if not state["llm_warned"]:          # une seule fois : on réessaie toutes les quelques secondes
                logger.warning("préchauffage LLM impossible (%s) : seules les règles répondent pour l'instant", exc)
            state["llm_warned"] = True
        finally:
            prime_lock.release()
        return state["llm_ready"]

    @asynccontextmanager
    async def lifespan(app):
        threading.Thread(target=load, daemon=True).start()
        yield
        stop.set()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    def check_client(request):
        if CLIENT_HEADER not in request.headers:
            raise HTTPException(403, "missing client header")

    @app.get("/health")
    def health():
        confirm = state["confirm"]
        return {"asr": state["asr_ready"],
                "llm": state["llm_ready"] and state["llm"].available() and (confirm is None or confirm.available()),
                "asr_model": settings.asr_model, "llm_model": settings.llm_model,
                "llm_confirm_model": settings.llm_confirm_model if confirm is not None else None}

    @app.get("/info")
    def info(request: Request):
        """Configuration complète en vigueur (réglages, prompts, versions) : l'archive vocale du jeu
        la copie dans l'historique de chaque essai."""
        check_client(request)
        return {"settings": asdict(settings), "asr_ready": state["asr_ready"], "llm_ready": state["llm_ready"],
                "asr": _describe(state["asr"]), "llm": _describe(state["llm"]),
                "confirm": _describe(state["confirm"]),
                "prompts": {"asr_initial_prompt": INITIAL_PROMPT, "llm_system_prompt": SYSTEM_PROMPT,
                            "llm_user_prefix": USER_PREFIX,
                            "sha256": {"asr_initial_prompt": _sha256(INITIAL_PROMPT),
                                       "llm_system_prompt": _sha256(SYSTEM_PROMPT)}},
                "versions": _versions()}

    @app.post("/asr")
    async def asr_route(request: Request):
        check_client(request)
        data = bytearray()
        async for chunk in request.stream():     # borne appliquée pendant la lecture
            data += chunk
            if len(data) > settings.max_audio_bytes:
                raise HTTPException(413, "audio too large")
        if not state["asr_ready"]:
            raise HTTPException(503, "asr not ready")

        def work():
            with asr_gate:
                return state["asr"].transcribe(bytes(data))
        try:
            t = await run_in_threadpool(work)
        except AsrError as exc:
            raise HTTPException(422, exc.code)
        return {"text": t.text[:settings.max_text_chars], "reason": t.reason, "audio": t.audio, "ms": t.ms,
                "model": settings.asr_model, "segments": t.segments, "speech_s": t.speech_s,
                "path": t.path, "timings_ms": t.timings_ms, "engine": _describe(state["asr"])}

    @app.post("/interpret")
    def interpret_route(request: Request, body: InterpretRequest):
        check_client(request)

        class GatedLlm:
            def __init__(self, key, gate):
                self.key, self.gate = key, gate

            def complete(self, *args):
                with self.gate:       # les règles, elles, n'attendent jamais le LLM
                    return state[self.key].complete(*args)
        confirm = GatedLlm("confirm", confirm_gate) if state["confirm"] is not None else None
        response = interpret(body.text[:settings.max_text_chars], body.context, GatedLlm("llm", llm_gate),
                             body.rules_first, settings.llm_timeout_s, confirm)
        if response.source == "llm":
            response.llm_model = settings.llm_model      # tracé dans l'essai : le modèle peut changer
            if confirm is not None:
                response.confirm_model = settings.llm_confirm_model
        for entry in response.trace.get("llms", []):
            key = "llm" if entry["role"] == "main" else "confirm"
            entry["model"] = settings.llm_model if key == "llm" else settings.llm_confirm_model
            entry["template"] = getattr(state[key], "template", None)
        if response.reason in ("timeout", "unavailable") and state["llm_ready"]:
            # Point de sauvegarde perdu (Ollama arrêté, redémarré, autre modèle chargé) : on le
            # reconstruit, sinon toutes les phrases suivantes dépasseraient aussi le délai.
            state["llm_ready"] = False
            threading.Thread(target=load_llm, daemon=True).start()
        return response

    return app


if __name__ == "__main__":
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _s = Settings()
    uvicorn.run(create_app(_s), host=_s.host, port=_s.port, log_level="warning")
