#!/usr/bin/env bash
# Compare, SUR CETTE MACHINE, les LLM installés (exactitude + latence) et la vitesse de Whisper.
#
#   ./comparer_modeles.sh                          tous les LLM candidats installés
#   ./comparer_modeles.sh qwen3.5:2b qwen3.5:4b    seulement ceux-là
#   BUDGET_MS=500 REPETITIONS=3 ./comparer_modeles.sh
#
# À lancer jeu fermé, dans l'état de la passation (Jetson : sudo nvpmodel -m 0 && sudo jetson_clocks).
# Ollama est démarré sur un port de test puis arrêté ; le service vocal en marche n'est pas touché.
# Rapport : logs/comparaison_llm/comparaison_<date>.md (+ détail .json). Lecture : pipeline_vocal.md § 4.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

ENVS="${ENVS:-/home/cesar/environnements}"
PYTHON_VOIX="${PYTHON_VOIX:-$ENVS/overcooked-voice/bin/python}"
OLLAMA_BIN="${OLLAMA_BIN:-$ENVS/ollama/bin/ollama}"
export OLLAMA_MODELS="${OLLAMA_MODELS:-$ENVS/ollama/models}"
PORT_TEST="${PORT_TEST:-11999}"
BUDGET_MS="${BUDGET_MS:-800}"           # latence LLM p90 admise pour la recommandation
REPETITIONS="${REPETITIONS:-1}"         # mesures de latence par phrase
FILS_ASR="${FILS_ASR:-3 4 6 8}"         # nombres de cœurs essayés pour Whisper
JOURNAUX=logs
mkdir -p "$JOURNAUX"

[ -x "$PYTHON_VOIX" ] || { echo "Environnement vocal introuvable : $PYTHON_VOIX (variable ENVS)" >&2; exit 1; }
[ -x "$OLLAMA_BIN" ] || { echo "Ollama introuvable : $OLLAMA_BIN (variable ENVS)" >&2; exit 1; }
if curl -s -m 2 -o /dev/null "http://127.0.0.1:${PORT:-5000}/healthz"; then
    echo "ATTENTION : le jeu tourne : les latences mesurées seront pessimistes." >&2
fi
if [ -f /etc/nv_tegra_release ]; then
    echo "Jetson : $(head -1 /etc/nv_tegra_release)"
    command -v nvpmodel >/dev/null && echo "Mode d'alimentation : $(nvpmodel -q 2>/dev/null | head -1)"
fi

pid=
arreter() {
    if [ -n "$pid" ]; then kill -TERM -- "-$pid" 2>/dev/null; wait "$pid" 2>/dev/null; fi
    return 0
}
trap arreter EXIT
trap 'exit 130' INT TERM

OLLAMA_HOST="127.0.0.1:$PORT_TEST" OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NO_CLOUD=1 \
    setsid nice -n 10 "$OLLAMA_BIN" serve </dev/null >"$JOURNAUX/ollama_comparaison.log" 2>&1 &
pid=$!
for _ in $(seq 60); do
    curl -s -m 2 -o /dev/null "http://127.0.0.1:$PORT_TEST/api/version" && break
    kill -0 "$pid" 2>/dev/null || { echo "Ollama ne démarre pas : $JOURNAUX/ollama_comparaison.log" >&2; exit 1; }
    sleep 0.5
done
calcul=$(grep -m1 "inference compute" "$JOURNAUX/ollama_comparaison.log" || true)
echo "Ollama : ${calcul##*msg=}"

echo
echo "== 1/2 LLM (budget p90 : $BUDGET_MS ms)"
OLLAMA_URL="http://127.0.0.1:$PORT_TEST" "$PYTHON_VOIX" -m voice_service.scripts.compare_llm "$@" \
    --budget-ms "$BUDGET_MS" --repeat "$REPETITIONS" --out "$JOURNAUX/comparaison_llm"
arreter; pid=

echo
echo "== 2/2 Whisper : durée de transcription selon le nombre de cœurs (fenêtre ${VOICE_ASR_WINDOW_S:-8} s)"
modele_asr="${VOICE_ASR_MODEL:-$ENVS/overcooked-voice/models/faster-whisper-small}"
if [ ! -d "voice file" ]; then
    echo "Pas d'enregistrements (dossier « voice file ») : étape ignorée."
else
    # shellcheck disable=SC2086
    VOICE_ASR_MODEL="$modele_asr" "$PYTHON_VOIX" -m voice_service.scripts.bench_asr "voice file" \
        --threads $FILS_ASR --repeat 2 --ref-from-name --quiet 2>&1 | grep -E "^modèle="
    echo "Retenir le plus petit nombre de cœurs proche du meilleur temps : VOICE_ASR_THREADS=<n> dans le lanceur."
fi
