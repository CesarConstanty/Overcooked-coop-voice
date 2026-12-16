"""Paramètres du service vocal, lus dans l'environnement (aucun secret requis)."""
import os
from dataclasses import dataclass, field


def _int(name, default):
    return int(os.getenv(name, str(default)))


def _float(name, default):
    return float(os.getenv(name, str(default)))


@dataclass(frozen=True)
class Settings:
    # Réseau : boucle locale uniquement, le service n'a pas d'authentification.
    host: str = field(default_factory=lambda: os.getenv("VOICE_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _int("VOICE_PORT", 5055))

    # ASR : nom faster-whisper OU chemin d'un modèle CTranslate2 local.
    asr_engine: str = field(default_factory=lambda: os.getenv("VOICE_ASR_ENGINE", "faster-whisper"))
    asr_model: str = field(default_factory=lambda: os.getenv("VOICE_ASR_MODEL", "small"))
    asr_device: str = field(default_factory=lambda: os.getenv("VOICE_ASR_DEVICE", "cpu"))
    asr_compute: str = field(default_factory=lambda: os.getenv("VOICE_ASR_COMPUTE", "int8"))
    asr_threads: int = field(default_factory=lambda: _int("VOICE_ASR_THREADS", 3))
    asr_beam: int = field(default_factory=lambda: _int("VOICE_ASR_BEAM", 1))
    # Fenêtre de l'encodeur (s) : 8 s mesuré 3,4 fois plus rapide que 30 s, transcriptions identiques
    # ou meilleures ; ne pas descendre sous 8 s sans nouveau banc. 0 = fenêtre de 30 s d'origine.
    # La parole plus longue que la fenêtre passe automatiquement par la fenêtre de 30 s.
    asr_window_s: float = field(default_factory=lambda: _float("VOICE_ASR_WINDOW_S", 8))
    # Plafond de jetons générés : 16 + n par seconde de parole (garde-fou contre les boucles). 0 = aucun.
    asr_tokens_per_s: float = field(default_factory=lambda: _float("VOICE_ASR_TOKENS_PER_S", 12))
    # Coupe de fin : audio transcrit jusqu'à la dernière parole + n s. C'est elle qui permet de transcrire
    # pendant l'enregistrement ; plus courte, la transcription anticipée démarre plus tôt. Mesuré sur 26
    # phrases : de 0,1 à 0,3 s, 25 identiques à « sans coupe » ; 0,05 s en dégrade une. Négatif = pas de coupe.
    asr_tail_s: float = field(default_factory=lambda: _float("VOICE_ASR_TAIL_S", 0.2))
    # Transcription et interprétation pendant l'enregistrement (stream.py) : 0 = désactivé.
    stream_enabled: bool = field(default_factory=lambda: os.getenv("VOICE_STREAM", "1") == "1")

    # LLM
    llm_engine: str = field(default_factory=lambda: os.getenv("VOICE_LLM_ENGINE", "ollama"))
    llm_model: str = field(default_factory=lambda: os.getenv("VOICE_LLM_MODEL", "qwen3.5:4b"))
    # Second modèle qui doit confirmer toute consigne du premier avant qu'elle soit appliquée
    # (vide = désactivé). Ollama doit alors garder deux modèles chargés (OLLAMA_MAX_LOADED_MODELS=2).
    llm_confirm_model: str = field(default_factory=lambda: os.getenv("VOICE_LLM_CONFIRM_MODEL", ""))
    ollama_url: str = field(default_factory=lambda: os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"))
    llm_threads: int = field(default_factory=lambda: _int("VOICE_LLM_THREADS", 3))
    llm_timeout_s: float = field(default_factory=lambda: _float("VOICE_LLM_TIMEOUT_S", 10))
    llm_num_ctx: int = field(default_factory=lambda: _int("VOICE_LLM_NUM_CTX", 2048))
    # chatml = prompt rendu ici, partie fixe lue une seule fois (famille Qwen3.5) ;
    # auto = gabarit d'Ollama, pour tout autre modèle. Vide = choisi d'après le modèle (llm.CANDIDATES).
    llm_template: str = field(default_factory=lambda: os.getenv("VOICE_LLM_TEMPLATE", ""))
    # 1 = passer le schéma JSON à Ollama (`format`) ; 0 = consigne seule + rejet Pydantic
    # (repli si le moteur ignore `format` quand la réflexion est coupée, cf. ollama#14645).
    llm_use_format: bool = field(default_factory=lambda: os.getenv("VOICE_LLM_USE_FORMAT", "1") == "1")

    # Bornes de sécurité
    max_audio_bytes: int = field(default_factory=lambda: _int("VOICE_MAX_AUDIO_BYTES", 512 * 1024))
    max_audio_s: float = field(default_factory=lambda: _float("VOICE_MAX_AUDIO_S", 12))
    max_text_chars: int = field(default_factory=lambda: _int("VOICE_MAX_TEXT_CHARS", 400))
    max_waiting: int = field(default_factory=lambda: _int("VOICE_MAX_WAITING", 4))
