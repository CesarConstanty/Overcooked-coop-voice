"""Moteurs LLM interchangeables. Contrat : `complete(system, user, timeout_s, cancel) -> (texte, métriques)`."""
import json
import threading
import time
from dataclasses import replace

import httpx

from .schema import llm_json_schema

# Modèles candidats, du plus léger au plus lourd, avec leur gabarit de prompt :
#   chatml : prompt rendu par le service, point de sauvegarde posé juste avant la phrase (prime).
#            OBLIGATOIRE pour Qwen3.5, architecture récurrente : sans lui, tout le prompt est relu à chaque phrase.
#   auto   : gabarit d'Ollama ; modèles à attention classique, dont Ollama réutilise seul le début commun.
# Comparer : python -m voice_service.scripts.compare_llm (implémentation features/pipeline_vocal.md § 4).
CANDIDATES = {
    "qwen3.5:0.8b": "chatml",
    "qwen3.5:2b": "chatml",
    "qwen3:4b-instruct": "auto",
    "ministral-3:3b": "auto",
    "gemma4:e2b": "auto",
    "qwen3.5:4b": "chatml",
    "ministral-3:8b": "auto",
    "gemma4:e4b": "auto",
    "qwen3.5:9b": "chatml",
}


def template_for(model):
    """Gabarit adapté à un modèle Ollama : celui du catalogue, sinon chatml pour Qwen3.5 seulement."""
    name = model if ":" in model else model + ":latest"
    if name in CANDIDATES:
        return CANDIDATES[name]
    return "chatml" if model.startswith("qwen3.5") else "auto"


# Échantillonnage déterministe. Les pénalités livrées avec le modèle (presence_penalty 1.5) sont
# faites pour la conversation.
SAMPLING = {"temperature": 0, "seed": 0, "presence_penalty": 0, "repeat_penalty": 1}
NUM_PREDICT = 40                 # jetons de réponse au plus (codes courts, cf. schema.CODES)


class LlmError(Exception):
    """LLM injoignable, trop lent, annulé ou en erreur. Ne modifie jamais l'état du jeu."""


class Cancel:
    """Annulation d'un appel en cours, depuis un autre fil : ferme la connexion, ce qui interrompt
    aussi la génération côté Ollama (lecture du prompt comprise)."""

    def __init__(self):
        self._event, self._lock, self._closers = threading.Event(), threading.Lock(), []

    def is_set(self):
        return self._event.is_set()

    def set(self):
        with self._lock:
            self._event.set()
            closers, self._closers = self._closers, []
        for close in closers:
            try:
                close()
            except Exception:            # noqa: BLE001 — connexion déjà fermée
                pass

    def attach(self, close):
        """Enregistre de quoi couper l'appel ; False s'il est déjà annulé."""
        with self._lock:
            if self._event.is_set():
                return False
            self._closers.append(close)
            return True

    def detach(self, close):
        with self._lock:
            if close in self._closers:
                self._closers.remove(close)


class OllamaEngine:
    def __init__(self, settings):
        self.s = settings
        self.template = settings.llm_template or template_for(settings.llm_model)
        # La fermeture de la connexion (délai dépassé) interrompt la génération côté Ollama.
        self._client = httpx.Client(base_url=settings.ollama_url, trust_env=False,
                                    timeout=httpx.Timeout(settings.llm_timeout_s, connect=2))

    @staticmethod
    def _render(system, user, complete):
        """Gabarit ChatML (famille Qwen), réflexion coupée. Incomplet : s'arrête à la partie fixe."""
        text = "<|im_start|>system\n" + system.strip() + "<|im_end|>\n<|im_start|>user\n" + user
        return text + "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n" if complete else text

    def _generate(self, system, user, timeout_s, num_predict, constrained, cancel=None):
        payload = {"model": self.s.llm_model, "stream": cancel is not None, "keep_alive": -1}
        chatml = self.template == "chatml"
        if chatml:
            # `raw` : il faut maîtriser le prompt au jeton près, voir prime().
            path = "/api/generate"
            payload.update(raw=True, prompt=self._render(system, user, complete=constrained))
        else:
            # Gabarit d'Ollama : convient à n'importe quel modèle, mais sans point de sauvegarde.
            path = "/api/chat"
            payload.update(think=False, messages=[{"role": "system", "content": system},
                                                  {"role": "user", "content": user}])
        payload["options"] = self.options(num_predict)
        if constrained and self.s.llm_use_format:
            payload["format"] = llm_json_schema()
        kwargs = {} if timeout_s is None else {"timeout": httpx.Timeout(timeout_s, connect=2)}
        try:
            if cancel is None:
                r = self._client.post(path, json=payload, **kwargs)
                r.raise_for_status()
                data = r.json()
                content = data["response"] if chatml else data["message"]["content"]
            else:
                data, content = self._stream(path, payload, kwargs, cancel, chatml, timeout_s)
        except httpx.TimeoutException as exc:
            raise LlmError("timeout") from exc
        except (httpx.HTTPError, httpx.StreamError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            if cancel is not None and cancel.is_set():
                raise LlmError("cancelled") from exc
            raise LlmError("unavailable: %s" % type(exc).__name__) from exc
        ms = lambda key: round(data.get(key, 0) / 1e6)
        return content, {
            "total_ms": ms("total_duration"), "load_ms": ms("load_duration"),
            "prompt_tokens": data.get("prompt_eval_count"), "prompt_ms": ms("prompt_eval_duration"),
            "out_tokens": data.get("eval_count"), "out_ms": ms("eval_duration"),
        }

    def _stream(self, path, payload, kwargs, cancel, chatml, timeout_s):
        """Même génération qu'en une seule réponse, lue jeton par jeton pour pouvoir l'annuler."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        parts = []
        with self._client.stream("POST", path, json=payload, **kwargs) as r:
            if not cancel.attach(r.close):
                raise LlmError("cancelled")
            try:
                r.raise_for_status()
                for line in r.iter_lines():
                    if cancel.is_set():
                        raise LlmError("cancelled")
                    if deadline is not None and time.monotonic() > deadline:
                        raise LlmError("timeout")
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    if data.get("error"):
                        raise LlmError("unavailable: %s" % data["error"])
                    parts.append(data.get("response", "") if chatml else (data.get("message") or {}).get("content", ""))
                    if data.get("done"):
                        return data, "".join(parts)
            finally:
                cancel.detach(r.close)
        raise LlmError("cancelled" if cancel.is_set() else "unavailable: réponse incomplète")

    def options(self, num_predict=NUM_PREDICT):
        return {**SAMPLING, "num_ctx": self.s.llm_num_ctx, "num_predict": num_predict,
                "num_thread": self.s.llm_threads}

    def describe(self):
        """Réglages effectifs et empreinte exacte du modèle (un nom comme « qwen3.5:4b » peut
        désigner des poids différents d'une machine à l'autre)."""
        info = {"engine": "ollama", "model": self.s.llm_model, "template": self.template,
                "options": self.options(), "timeout_s": self.s.llm_timeout_s,
                "json_schema": llm_json_schema() if self.s.llm_use_format else None,
                "digest": None, "details": None, "ollama_version": None}
        try:
            tags = self._client.get("/api/tags", timeout=2).json().get("models", [])
            names = {self.s.llm_model, self.s.llm_model + ":latest"}
            found = next((m for m in tags if m.get("name") in names), None)
            if found:
                info.update(digest=found.get("digest"), details=found.get("details"))
            info["ollama_version"] = self._client.get("/api/version", timeout=2).json().get("version")
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return info

    def prime(self, system, user_prefix, timeout_s=300):
        """Lit la partie fixe du prompt une fois pour toutes.

        Qwen3.5 est une architecture récurrente : llama.cpp ne sait reprendre qu'à un point de
        sauvegarde, posé en fin de prompt. Sans cet appel, qui en pose un juste avant la phrase,
        environ 500 jetons sont relus à chaque requête (25 s au lieu de 1,5 s, mesuré).
        """
        return self._generate(system, user_prefix, timeout_s, 1, False)[1]

    def complete(self, system, user, timeout_s=None, cancel=None):
        """`cancel` (Cancel) : appel interruptible (interprétation spéculative)."""
        return self._generate(system, user, timeout_s, NUM_PREDICT, True, cancel)

    def available(self):
        """True si Ollama répond et possède le modèle."""
        try:
            r = self._client.get("/api/tags", timeout=2)
            r.raise_for_status()
            names = {m.get("name") for m in r.json().get("models", [])}
        except (httpx.HTTPError, ValueError):
            return False
        return self.s.llm_model in names or self.s.llm_model + ":latest" in names

    def unload(self):
        """Libère la mémoire du modèle (bancs d'essai qui enchaînent plusieurs modèles)."""
        try:
            self._client.post("/api/generate", json={"model": self.s.llm_model, "keep_alive": 0}, timeout=30)
        except httpx.HTTPError:
            pass


class FakeLlm:
    """Moteur de test : réponse fixe, fonction, ou exception."""

    def __init__(self, reply='["rien"]'):
        self.reply, self.calls = reply, []

    def complete(self, system, user, timeout_s=None, cancel=None):
        self.calls.append((system, user))
        if cancel is not None and cancel.is_set():
            raise LlmError("cancelled")
        reply = self.reply(user) if callable(self.reply) else self.reply
        if isinstance(reply, Exception):
            raise reply
        return reply, {}

    def prime(self, *args):
        return {}

    def available(self):
        return True

    def describe(self):
        return {"engine": "fake"}


def build_confirm_llm(settings):
    """Moteur du modèle de confirmation, avec son propre gabarit ; None si désactivé."""
    if not settings.llm_confirm_model or settings.llm_engine != "ollama":
        return None
    return OllamaEngine(replace(settings, llm_model=settings.llm_confirm_model, llm_template=""))


def build_llm(settings):
    if settings.llm_engine == "ollama":
        return OllamaEngine(settings)
    if settings.llm_engine == "fake":
        return FakeLlm()
    raise ValueError("VOICE_LLM_ENGINE inconnu : %r" % settings.llm_engine)
