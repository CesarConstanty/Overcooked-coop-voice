"""Service HTTP local ASR + interprétation.

    python -m voice_service.server

Processus distinct du jeu : les calculs natifs (CTranslate2) ne peuvent pas bloquer sa boucle
eventlet. Aucun fichier audio n'est écrit sur disque.
"""
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .asr import AsrError, build_asr
from .interpreter import SYSTEM_PROMPT, USER_PREFIX, interpret
from .llm import LlmError, build_confirm_llm, build_llm
from .schema import InterpretRequest
from .settings import Settings

logger = logging.getLogger("voice_service")
PRIME_RETRY_S = 5
CLIENT_HEADER = "x-voice-client"     # en-tête non standard : interdit l'appel direct par un site tiers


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
                "model": settings.asr_model}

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
