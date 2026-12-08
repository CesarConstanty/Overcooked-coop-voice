#!/usr/bin/env bash
# Lance Ollama (LLM), le service vocal (Whisper + règles), puis le jeu.
#
#   ./lancer_vocal.sh          tout lancer ; Ctrl+C ferme le jeu et ce que ce script a démarré
#
# Un service déjà en marche est réutilisé et laissé en marche à la fin.
# Si la voix ne démarre pas, le jeu se lance quand même (boutons seuls).
# Chemins modifiables par variables d'environnement ; réglages : « implémentation features/pipeline_vocal.md ».
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

ENVS="${ENVS:-/home/cesar/environnements}"
PYTHON_JEU="${PYTHON_JEU:-$ENVS/overcooked/bin/python}"
PYTHON_VOIX="${PYTHON_VOIX:-$ENVS/overcooked-voice/bin/python}"
OLLAMA_BIN="${OLLAMA_BIN:-$ENVS/ollama/bin/ollama}"
export OLLAMA_MODELS="${OLLAMA_MODELS:-$ENVS/ollama/models}"
export OLLAMA_URL="${OLLAMA_URL:-http://127.0.0.1:11434}"
export VOICE_PORT="${VOICE_PORT:-5055}"
export VOICE_SERVICE_URL="${VOICE_SERVICE_URL:-http://127.0.0.1:$VOICE_PORT}"
if [ -z "$VOICE_ASR_MODEL" ] && [ -d "$ENVS/overcooked-voice/models/faster-whisper-small" ]; then
    export VOICE_ASR_MODEL="$ENVS/overcooked-voice/models/faster-whisper-small"
fi
PORT="${PORT:-5000}"; export PORT
ATTENTE_MAX="${ATTENTE_MAX:-240}"       # secondes laissées au LLM pour se préparer
JOURNAUX=logs
mkdir -p "$JOURNAUX"

demarres=()

# Chaque service a son propre groupe : Ctrl+C ne l'atteint pas, il n'est fermé qu'ici, après le jeu.
fermer() {
    trap '' INT TERM HUP
    for pid in "${demarres[@]}"; do kill -TERM -- "-$pid" 2>/dev/null; done
    for pid in "${demarres[@]}"; do
        for _ in $(seq 50); do kill -0 -- "-$pid" 2>/dev/null || break; sleep 0.1; done
        kill -KILL -- "-$pid" 2>/dev/null
    done
    [ ${#demarres[@]} -gt 0 ] && echo "Services vocaux démarrés ici : fermés."
}
trap fermer EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

repond() { curl -s -m 2 -o /dev/null "$1"; }
vivant() { kill -0 "$1" 2>/dev/null; }
sante() { curl -s -m 3 "$VOICE_SERVICE_URL/health"; }

if repond "http://127.0.0.1:$PORT/healthz"; then
    echo "Le jeu tourne déjà sur le port $PORT : ferme-le d'abord." >&2
    exit 1
fi

# 1. Ollama
pid_ollama=
if repond "$OLLAMA_URL/api/version"; then
    echo "Ollama : déjà en marche."
    [ -n "$VOICE_LLM_CONFIRM_MODEL" ] && echo "ATTENTION : confirmation par $VOICE_LLM_CONFIRM_MODEL : cet Ollama doit avoir été lancé avec OLLAMA_MAX_LOADED_MODELS=2, sinon chaque phrase recharge les modèles." >&2
elif [ ! -x "$OLLAMA_BIN" ]; then
    echo "ATTENTION : Ollama introuvable ($OLLAMA_BIN). Seules les phrases simples seront comprises." >&2
else
    echo "Ollama : démarrage (journal : $JOURNAUX/ollama.log)."
    # Deux modèles chargés si un second confirme les consignes du premier (VOICE_LLM_CONFIRM_MODEL).
    modeles_charges=1; [ -n "$VOICE_LLM_CONFIRM_MODEL" ] && modeles_charges=2
    OLLAMA_HOST="${OLLAMA_URL#http://}" OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=$modeles_charges OLLAMA_NO_CLOUD=1 \
        setsid nice -n 10 "$OLLAMA_BIN" serve </dev/null >"$JOURNAUX/ollama.log" 2>&1 &
    pid_ollama=$!
    demarres+=("$pid_ollama")
    for _ in $(seq 60); do
        repond "$OLLAMA_URL/api/version" && break
        vivant "$pid_ollama" || { echo "ATTENTION : Ollama s'est arrêté, voir $JOURNAUX/ollama.log" >&2; break; }
        sleep 0.5
    done
fi

# 2. Service vocal
pid_voix=
if sante | grep -q '"asr"'; then
    echo "Service vocal : déjà en marche."
elif [ ! -x "$PYTHON_VOIX" ]; then
    echo "ATTENTION : environnement vocal introuvable ($PYTHON_VOIX). Jeu aux boutons seulement." >&2
else
    echo "Service vocal : démarrage (journal : $JOURNAUX/voice_service.log)."
    setsid "$PYTHON_VOIX" -m voice_service.server </dev/null >"$JOURNAUX/voice_service.log" 2>&1 &
    pid_voix=$!
    demarres+=("$pid_voix")
fi

# 3. Attendre que le LLM ait lu la partie fixe du prompt
debut=$SECONDS
etat=
while [ $((SECONDS - debut)) -lt "$ATTENTE_MAX" ]; do
    etat=$(sante)
    case "$etat" in *'"asr":true'*'"llm":true'*) break ;; esac
    if [ -n "$pid_voix" ] && ! vivant "$pid_voix"; then break; fi
    if [ -z "$pid_voix" ] && [ -z "$etat" ]; then break; fi
    # Whisper prêt et LLM hors d'atteinte : inutile d'attendre.
    case "$etat" in *'"asr":true'*) repond "$OLLAMA_URL/api/version" || break ;; esac
    printf '\rPréparation de Whisper et du LLM… %3d s' $((SECONDS - debut))
    sleep 1
done
echo
case "$etat" in
    *'"asr":true'*'"llm":true'*) echo "Voix prête (Whisper + LLM)." ;;
    *'"asr":true'*) echo "ATTENTION : LLM pas prêt, seules les phrases simples sont comprises pour l'instant (voir $JOURNAUX/)." >&2 ;;
    *) echo "ATTENTION : commande vocale indisponible, jeu aux boutons (voir $JOURNAUX/voice_service.log)." >&2 ;;
esac

# 4. Jeu, au premier plan
echo "Jeu : http://localhost:$PORT/?TEST_UID=<nouvel identifiant>&CONFIG=dev   (Ctrl+C pour tout fermer)"
"$PYTHON_JEU" app.py
