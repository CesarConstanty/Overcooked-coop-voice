# Commande vocale : parler à l'agent

Le joueur parle, l'agent adapte ce qu'il fait. La voix produit **les mêmes consignes que les
boutons** de l'option `bidirectionnelle`, et les boutons restent toujours utilisables.

```
Navigateur (voice.js)                          ▲ voice_status / voice_result (Socket.IO)
   │ POST /voice/submit (audio, ≤ 512 Ko)      │
   ▼                                           │
Jeu : app.py + voice_bridge.py ────────────────┘     venv « overcooked »
   │ HTTP 127.0.0.1:5055
   ▼
voice_service : Whisper small → règles → LLM         venv « overcooked-voice »
   │ HTTP 127.0.0.1:11434
   ▼
Ollama : qwen3.5:4b par défaut (au choix, § 4)
```

Principe : **le LLM dit ce qui a été demandé, Python décide si c'est possible.** Une sortie hors
format, une question, une recette absente des commandes ou une réponse arrivée trop tard ne change
rien au comportement de l'agent.

## 1. Lancer

```bash
./lancer_vocal.sh
```

Le script démarre Ollama et le service vocal, attend que le LLM soit prêt (une à deux minutes à froid), puis lance
le jeu. `Ctrl+C` ferme le jeu, puis ce que le script a démarré ; un service qui tournait déjà est réutilisé et
laissé en marche. Si la voix ne démarre pas, le jeu se lance quand même. Journaux : `logs/ollama.log` et
`logs/voice_service.log`. Garder les services entre deux lancements du jeu évite l'attente : les lancer à la main.

À la main, trois terminaux depuis la racine du dépôt :

```bash
# 1. Ollama
OLLAMA_HOST=127.0.0.1:11434 OLLAMA_MODELS=/home/cesar/environnements/ollama/models \
OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NO_CLOUD=1 \
nice -n 10 /home/cesar/environnements/ollama/bin/ollama serve

# 2. Service vocal : attendre la ligne « LLM prêt » (une à deux minutes au premier lancement)
VOICE_ASR_MODEL=/home/cesar/environnements/overcooked-voice/models/faster-whisper-small \
/home/cesar/environnements/overcooked-voice/bin/python -m voice_service.server

# 3. Jeu, comme d'habitude
/home/cesar/environnements/overcooked/bin/python app.py
```

Puis `http://localhost:5000/?TEST_UID=<nouveau>&CONFIG=dev`. La configuration est copiée en base à la
première connexion : **prendre un nouvel identifiant après chaque changement de `config.json`**.

Avant « Start Game », cliquer sur « Tester le micro » : la barre doit bouger. En jeu, la touche `V` (ou le
bouton) démarre puis termine l'enregistrement, `Échap` annule. Le micro est coupé entre deux phrases.

Si le service vocal ou Ollama ne tourne pas, la partie se joue normalement aux boutons.

## 2. Activer dans la configuration

```json
"bidirectionnelle" : true,
"voice" : {"enabled" : true, "rules_first" : true, "max_record_s" : 8, "hotkey" : "v", "preroll_ms" : 1000, "stream" : true},
"player_commands" : "all"
```

| Clé | Effet |
|---|---|
| `enabled` | clé `voice` absente ou `false` = aucune commande vocale, rien d'affiché |
| `rules_first` | `true` : les phrases simples sont comprises sans LLM (plus rapide) ; `false` : tout passe par le LLM |
| `max_record_s` | arrêt automatique de l'enregistrement, 12 s au plus |
| `hotkey` | touche d'enregistrement |
| `preroll_ms` | audio gardé AVANT l'appui (0 à 2 000 ms, défaut 0) : un premier mot dit en même temps que l'appui n'est plus coupé. Le micro reste alors ouvert pendant la partie ; la dernière seconde est gardée en mémoire dans le navigateur et n'est envoyée qu'avec un appui. **À mentionner dans le consentement.** |
| `stream` | `true` (défaut) : l'audio part aussi par morceaux pendant l'enregistrement ; transcription et interprétation commencent dès la fin de la parole (voir « Traitement pendant l'enregistrement ») |
| `player_commands` | consignes que le joueur peut donner, aux boutons comme à la voix : `all` (défaut), `proximal` (étapes seulement), `distal` (recettes seulement). Voir § 3 |

**Par bloc** : un bloc de condition `Bidirectionnelle_Controle`, `Bidirectionnelle_Proximale` ou
`Bidirectionnelle_Distale` fixe lui-même `bidirectionnelle` (false / true / true) et `player_commands`
(— / `proximal` / `distal`) pour ses essais ([conditions.py](../conditions.py)) ; les valeurs ci-dessus ne valent
alors que pour les autres blocs. La voix suit toujours `voice.enabled`. Comme les prompts ne dépendent pas du
mode (§ 3), passer d'un bloc à l'autre ne coûte aucune relecture du LLM.

La découpe suit `cutting_enabled` : si elle est désactivée, l'étape « couper » est refusée à la voix et son
bouton est masqué. `GreedyCoop` n'applique ni la voix ni les boutons quand sa couche coopérative est active.

## 3. Ce que l'agent comprend

| Le joueur dit | Code | Effet |
|---|---|---|
| « fais la mixte aux oignons » | `faire 2o1t` | l'agent vise cette recette |
| « va couper », « coupe puis sers » | `faire couper`, `faire servir` | l'agent se limite à ces étapes (plusieurs possibles) |
| « apporte les tomates » | `faire apporter tomate` | il n'apporte que cet ingrédient |
| « je fais la petite », « je m'occupe du service » | `laisser 1o`, `laisser servir` | l'agent laisse cela au joueur |
| « arrête de couper » | `arreter couper` | il cesse cette étape |
| « fais la prochaine tout seul » | `faire autre` | il choisit lui-même, sauf la recette en cours |
| « fais comme tu veux » | `libre recette`, `libre etape` | il redevient libre |
| question, remarque | `rien` | aucun effet |
| « prépare une soupe » | `flou` | on demande de préciser |

Lexique : petite = 1 ingrédient, « aux oignons / aux tomates » = 2, grande = 3, mixte = 1 + 1,
mixte aux oignons = 2 oignons + 1 tomate, mixte aux tomates = 1 oignon + 2 tomates.

Durée des consignes : une recette demandée reste en vigueur jusqu'à ce qu'elle disparaisse de la liste des
commandes (livrée ou expirée), comme avec les boutons ; une recette laissée au joueur redevient libre une fois
servie ; l'exclusion de `faire autre` tombe à la prochaine soupe servie ou à la prochaine consigne de recette.
Une étape reste en vigueur jusqu'à une nouvelle consigne. Tout est remis à zéro à chaque essai.

### Restreindre les consignes (`player_commands`)

Le mode choisit les consignes acceptées. **L'agent et les prompts (LLM, Whisper) ne changent pas.**
Le LLM reconnaît toujours toutes les consignes. C'est Python qui refuse celles qui sortent du périmètre,
avant de vérifier si elles sont faisables (comme pour « couper » sans planche) :

| Mode | Accepté | Refusé (message au joueur) |
|---|---|---|
| `all` | tout | |
| `proximal` | étapes : `faire couper`, `laisser servir`, `arreter couper`, `faire apporter tomate`… | recettes et `faire autre` : « Je ne prends pas de consigne de recette dans cette partie. » |
| `distal` | recettes : `faire 2o1t`, `laisser 1o`, `faire autre`, `libre recette` | étapes : « Je ne prends pas de consigne d'étape dans cette partie. » |

- **Tout ou rien** : « fais la mixte et sers-la » en mode `proximal` est refusée en entier.
- **Relâcher une section fermée** ne compte pas : « fais comme tu veux » relâche encore l'étape en mode
  `proximal`. Seule, « laisse tomber la recette » reçoit le message de refus.
- **Boutons** : seule la section ouverte est affichée, à la même place que dans le mode `all`.
- **Données** : le mode est enregistré dans chaque essai (`player_commands`), et chaque demande refusée
  figure dans `voice_events` avec `reason = "not_allowed"` et sa transcription.
- **Nouveau mode** : ajouter une entrée dans `COMMAND_SCOPES` ([player_directives.py](../player_directives.py)).
  Pour chaque section, elle liste les actions acceptées : `set` (faire), `avoid` (laisser), `other`,
  `clear`. Exemple : `{"distal": ["set", "other", "clear"], "proximal": ["set", "clear"]}` interdit au
  joueur de se réserver une tâche. Une valeur inconnue dans `config.json` bloque le démarrage du jeu.

Pourquoi ne pas adapter les prompts au mode :
1. La partie fixe du prompt n'est lue qu'une fois (§ 4), et Ollama n'en garde qu'une seule en mémoire.
   Un prompt par mode obligerait à la relire à chaque changement de mode, au prix d'environ 25 s.
   Un prompt plus court n'accélère pas une phrase : le coût vient de la phrase et des codes générés.
2. Un LLM à qui l'on n'a pas décrit les recettes ne sait plus qu'une phrase sur une recette est hors sujet :
   il la ramène à un code autorisé, ce qui produit une fausse consigne.
3. Les mesures du § 6 ne valent que pour le prompt mesuré : chaque variante serait à revalider.

Un prompt spécialisé n'aurait d'intérêt que si un mode montrait, sur de vraies passations, une faiblesse
mesurée. Il s'ajouterait alors à ce filtre, sans le remplacer.

### Changer les règles de communication

Tout se règle dans [system_fr.txt](../voice_service/prompts/system_fr.txt) (définitions + exemples), puis :

1. ne pas y recopier une phrase de test (un test automatique le vérifie) ;
2. redémarrer le service vocal ;
3. relancer le banc d'essai (§ 6) et comparer.

Ajouter un **nouveau code** demande aussi de modifier [schema.py](../voice_service/schema.py) et, si
l'effet est nouveau, [player_directives.py](../player_directives.py).

## 4. Changer de modèle

Variables d'environnement du service vocal :

| Variable | Défaut | Rôle |
|---|---|---|
| `VOICE_LLM_MODEL` | `qwen3.5:4b` | modèle Ollama (`ollama pull <nom>` d'abord) |
| `VOICE_LLM_CONFIRM_MODEL` | vide (désactivé) | second modèle qui doit confirmer chaque consigne (voir plus bas) |
| `VOICE_LLM_TEMPLATE` | choisi d'après le modèle | `chatml` (Qwen3.5) ou `auto` (les autres) : ne forcer qu'en connaissance de cause |
| `VOICE_LLM_USE_FORMAT` | `1` | `0` si le moteur ignore le schéma JSON |
| `VOICE_LLM_THREADS`, `VOICE_LLM_TIMEOUT_S` | `3`, `10` | cœurs, délai maximal |
| `OLLAMA_URL` | `http://127.0.0.1:11434` | adresse d'Ollama |
| `VOICE_ASR_MODEL` | `small` | nom faster-whisper, ou dossier d'un modèle déjà téléchargé |
| `VOICE_ASR_DEVICE`, `VOICE_ASR_COMPUTE` | `cpu`, `int8` | `cuda` et `float16` sur GPU |
| `VOICE_ASR_THREADS`, `VOICE_ASR_BEAM` | `3`, `1` | vitesse ou précision |
| `VOICE_ASR_WINDOW_S` | `8` | fenêtre de l'encodeur de Whisper, en secondes ; `0` = 30 s d'origine (voir « Latence de Whisper ») |
| `VOICE_ASR_TOKENS_PER_S` | `12` | plafond de jetons transcrits : 16 + n par seconde de parole, contre les boucles ; `0` = aucun |
| `VOICE_ASR_TAIL_S` | `0.2` | coupe de fin : audio transcrit jusqu'à la dernière parole + n s ; négatif = pas de coupe (et plus de reprise du calcul anticipé) |
| `VOICE_STREAM` | `1` | `0` : aucun calcul pendant l'enregistrement (les morceaux sont ignorés) |
| `VOICE_HOST`, `VOICE_PORT` | `127.0.0.1`, `5055` | écoute ; garder la boucle locale (pas d'authentification) |

Côté jeu : `VOICE_SERVICE_URL` (défaut `http://127.0.0.1:5055`).

Le service lit une seule fois la partie fixe du prompt, au démarrage. Sans cela, chaque phrase prenait
25 s au lieu d'1,5 s sur cette machine. Le gabarit suit le modèle : `chatml` pour Qwen3.5, dont
l'architecture récurrente impose de poser ce point de sauvegarde nous-mêmes ; `auto` (gabarit d'Ollama)
pour les modèles à attention classique, dont Ollama réutilise seul le début commun. La colonne « lecture
phrase / prompt entier » du comparatif vérifie que cela fonctionne (la phrase seule doit se lire en une
petite fraction du temps du prompt entier ; sinon « ⚠ prompt relu »). Ne pas se fier au nombre de jetons
d'Ollama : il compte aussi le début mis en cache.

### Choisir le modèle : comparer sur la machine de passation

Les modèles candidats sont listés, du plus léger au plus lourd, dans `CANDIDATES`
([llm.py](../voice_service/llm.py)) ; en ajouter un = une ligne (nom Ollama et gabarit).

```bash
./comparer_modeles.sh                          # tous les candidats installés + vitesse de Whisper
BUDGET_MS=500 ./comparer_modeles.sh qwen3.5:2b qwen3.5:4b
# ou seulement les LLM, Ollama déjà lancé :
/home/cesar/environnements/overcooked-voice/bin/python -m voice_service.scripts.compare_llm --budget-ms 800
```

Le même prompt, les mêmes phrases (`golden_fr`, `fresh_fr`, `heldout_fr`, plus `--file` pour un nouveau
jeu) sont soumis à chaque modèle. Le rapport (`logs/comparaison_llm/*.md`, détail en `.json`) donne :

- **pipeline** : ce que vivra le participant (règles d'abord, LLM sinon) ;
- **LLM seul** : le modèle sans l'aide des règles, sur toutes les phrases ;
- **faux acceptés** : consigne appliquée mais différente de la phrase ; premier critère de classement,
  car elle modifie à tort le comportement de l'agent, alors qu'une demande de reformulation ne coûte
  qu'un délai ;
- latence de l'appel LLM (p50, p90, max), part du modèle sur le GPU, durée de chargement.

Le modèle recommandé (★) est celui qui fait le moins de faux acceptés, puis d'erreurs, puis le plus rapide,
parmi ceux dont la latence p90 tient dans le budget. La latence ne vaut que pour la machine mesurée :
**relancer la comparaison sur le Jetson**. L'exactitude, elle, change peu d'une machine à l'autre.

Changer de modèle ne demande aucune autre modification : `VOICE_LLM_MODEL=<nom>`, puis redémarrer le
service vocal. Le modèle employé est enregistré pour chaque phrase dans l'essai (§ 5).

### Mesures du 8 décembre 2026 (PC de développement, CPU seul)

Neuf candidats, même prompt, 122 phrases (`golden` 71, `fresh` 40, `heldout` 11). Exactitude du pipeline réel ;
latence sans intérêt ici (CPU, machine partagée) : la mesurer sur le Jetson.

| Modèle | Correctes | Faux acceptés |
|---|---|---|
| `qwen3.5:4b` (défaut) | 120 (98,4 %) | 1 |
| `gemma4:e4b` | 117 (95,9 %) | 3 |
| `qwen3.5:9b` | 116 (95,1 %) | 3 |
| `ministral-3:8b` | 116 (95,1 %) | 6 |
| `ministral-3:3b`, `gemma4:e2b` | 109 (89,3 %) | 6 et 9 |
| `qwen3:4b-instruct` | 107 (87,7 %) | 10 |
| `qwen3.5:2b`, `qwen3.5:0.8b` | 103 et 88 | 18 et 22 |

- **Aucun modèle seul n'atteint 100 %, et un modèle plus gros ne fait pas mieux** (`qwen3.5:9b` < `qwen3.5:4b`).
  Le prompt a été mis au point avec `qwen3.5:4b`, ce qui l'avantage sur `golden` ; sur `fresh` + `heldout`
  seuls, `ministral-3:8b` fait 50/51, `qwen3.5:4b` 49/51.
- Les modèles de moins de 4 milliards de paramètres font trop de faux acceptés pour une passation.
- Rapport complet (phrases en échec, réponses brutes) : `rapports/` du kit Jetson.

### Confirmation par un second modèle (facultatif)

Les erreurs diffèrent d'un modèle à l'autre. Avec `VOICE_LLM_CONFIRM_MODEL=<second modèle>`, une consigne que
le modèle principal veut appliquer ne l'est que si le second, interrogé en même temps, mène exactement à la
même. Sinon rien n'est appliqué et le joueur lit « Je ne suis pas sûr d'avoir compris, peux-tu reformuler ? ».
Les phrases qui n'appliquent rien (question, phrase floue, refus) et celles des règles ne sont pas
confirmées.

Sur les mêmes 122 phrases, `qwen3.5:4b` confirmé par `gemma4:e4b`, vérifié en réel (les deux modèles en
parallèle) : **0 faux accepté**, 116 correctes, 5 reformulations demandées (au lieu de 120 correctes et 1 faux
accepté sans confirmation). Sur ce CPU, la médiane passe de 3,4 à 3,9 s. Sur une machine où les deux modèles se
disputent le même calcul, compter jusqu'à la somme de leurs durées. Le comparatif chiffre chaque paire à partir
des mesures de chaque modèle (section « Confirmation par un second modèle » du rapport ; simulation à une
phrase près : une réponse peut changer avec le nombre de cœurs alloués).

Ollama doit garder les deux modèles chargés : `lancer_vocal.sh` le règle (`OLLAMA_MAX_LOADED_MODELS=2`) quand
la variable est définie ; un Ollama lancé à la main doit l'être avec cette valeur.

## 5. Données enregistrées

Quatre clés ajoutées au JSON de chaque essai (rien n'est retiré ni renommé) :

- `bidirectionnelle` : la communication joueur→IA était-elle ouverte pendant l'essai (celle de son bloc) ;
- `player_commands` : le mode de consignes de l'essai, celui de son bloc (`all` si la clé est absente de la
  config) ; `null` quand la communication est fermée (bloc `Bidirectionnelle_Controle` par exemple) ;
- `player_intentions` : chaque consigne appliquée, **boutons et voix** (`source`), avec son instant ;
- `voice_events` : chaque demande vocale, acceptée ou non : transcription, codes du LLM, motif, durées,
  modèles employés (`asr_model` ; `llm_model`, vide si les règles ont suffi ; `confirm_model` et sa réponse
  `confirm_raw` si la confirmation est active ; motif `disagreement` quand elle a refusé la consigne).

### Archive vocale du participant (`voice_archive.py`)

Chaque appui sur la touche vocale (annulé ou non) est archivé dans le dossier du participant :

```
trajectories/{config_id}/{uid}/Voice/bloc_{step}/essai_{n}/      step, n : ceux du trial_id {uid}_{step}_{n}
    {trial_id}_historique_vocal.json    l'essai : config du jeu, service vocal (/info), prompts, liste des vocaux
    {trial_id}_voix_01.webm             l'enregistrement tel que reçu du navigateur (= octets reçus par Whisper)
    {trial_id}_voix_01.json             tout ce qui a suivi cet appui
```

- **Historique** : `config` (config de l'essai), `voice_service` (réglages effectifs, empreinte `digest` du
  modèle Ollama, versions), `prompts` (prompt initial de Whisper, pré-prompt du LLM, empreintes sha256),
  `code_version` (commit git du jeu, si dépôt git), `attempts` (tentatives : un essai interrompu puis rejoué
  garde ses vocaux, numérotés à la suite), `recordings` : pour chaque vocal, fichier, date (`recorded_at`),
  durée (`duration_s` décodée par Whisper, `client_duration_ms` mesurée par le navigateur), ticks et temps
  de l'essai à l'appui, à la réception et à la réponse, transcription, commandes appliquées.
- **JSON d'un vocal** : `timeline` (heure murale, temps de l'essai, tick : appui, réception, envoi et retour
  de l'ASR et du LLM, application, réponse) ; `asr` (texte, tous les segments avec leurs scores, réglages,
  prompt initial) ; `interpretation` (contexte envoyé, réponse complète, et dans `response.trace` : règles,
  puis chaque LLM interrogé avec pré-prompt, message, sortie brute, analyse, conclusion, et `decision`) ;
  `game` (commandes, consignes avant/après, primitives poussées à l'agent) ; `result` (ce que le participant a
  vu) ; `agent_at_press`, `agent_at_answer` ; `agent_behaviour` : l'agent **tick par tick** (action, position,
  orientation, objet tenu, intentions, but de déplacement, consignes en vigueur), de la réponse au participant
  jusqu'au vocal suivant ou la fin de l'essai (`end_reason`).
- **Statuts** (`status`) : `accepted`, `rejected`, `clarification_required`, `no_command`, `error` (traité) ;
  `not_delivered` (participant reparti ou Échap pendant le traitement) ; `cancelled` (Échap), `too_short`,
  `empty`, `game_ended`, `disconnected`, `mic_lost`, `recorder_error` (jamais interprétés, audio gardé s'il
  existe ; le suivi de l'agent part alors de la réception) ; `busy`, `no_game`, `too_large` (refusés par le
  serveur) ; `no_audio_received` (appui sans audio reçu) ; `processing` (serveur arrêté pendant le traitement).
- Le lien avec le JSON d'essai est `request_id` (présent aussi dans `voice_events`) ; le tick correspond à
  `cur_gameloop` de la trajectoire.
- Aucune perte silencieuse : écriture atomique ; dossier inaccessible → `trajectories/_backup/Voice/{uid}/`
  (journal `[VOICE_ARCHIVE_BACKUP]`) ; vocal sans essai identifiable → `_backup/Voice/{uid}/orphelin_*`.
- Heure murale : hors ligne (Jetson), l'horloge peut dériver ; le tick et le temps de l'essai sont les
  repères fiables.

**L'audio des participants est désormais écrit sur disque, ainsi que les transcriptions.** La page de
consentement `index.html` n'en parle pas : **texte à compléter et à faire valider avant de vrais participants.**

## 6. Vérifier

```bash
# Tests du jeu, puis du service
/home/cesar/environnements/overcooked/bin/python -m pytest -q -p no:cacheprovider tests
/home/cesar/environnements/overcooked-voice/bin/python -m pytest -q voice_service/tests

# Exactitude et latence de l'interprétation (Ollama doit tourner)
/home/cesar/environnements/overcooked-voice/bin/python -m voice_service.scripts.bench_llm \
    --file voice_service/tests/fresh_fr.jsonl

# Latence de la transcription, puis diagnostic d'un enregistrement
/home/cesar/environnements/overcooked-voice/bin/python -m voice_service.scripts.bench_asr "voice file/femme"
/home/cesar/environnements/overcooked-voice/bin/python -m voice_service.scripts.diag_audio fichier.webm
```

### Latence de Whisper : fenêtre de l'encodeur (15 décembre 2026)

Whisper complète toujours l'audio à 30 s avant l'encodeur. Pour une consigne de 2 à 3 s, encoder ce
silence prenait l'essentiel du temps. Le service encode désormais une fenêtre de 8 s
(`VOICE_ASR_WINDOW_S`). Le filtre de voix, les trames, le prompt initial et le décodage restent ceux de
faster-whisper : le test `voice_service/tests/test_asr.py` vérifie qu'à 30 s le résultat est identique au
chemin d'origine. Une parole plus longue que la fenêtre (après filtre de voix) repasse par les 30 s.
Chaque transcription est tracée dans l'archive vocale : `path` (`window` ou `full`), `timings_ms` (décodage,
filtre de voix, encodeur, décodeur) et, par segment, `tokens` et `truncated`.

Mesures sur la machine de développement (Whisper small int8, CPU, 3 cœurs) : 23 enregistrements de
`voice file/` et 3 enregistrements webm du navigateur.

| Fenêtre | p50 | p90 | Phrases exactes (22 avec référence) | Identiques à 30 s (26) |
|---|---|---|---|---|
| 30 s (avant) | 1 883 ms | 2 062 ms | 19 | 26 |
| 10 s | 839 ms | – | 20 | 24 |
| **8 s (défaut)** | **651 ms** | **701 ms** | **20** | **23** |
| 6 s | 575 ms | – | 19 | 21 |
| 4 à 5 s | 460 à 515 ms | – | 17 à 18 | 18 à 20 |

- Sous 8 s, Whisper répète la phrase en boucle (3 ou 4 fois) : ne pas descendre sous 8 s sans nouveau banc.
  Le plafond de jetons (`VOICE_ASR_TOKENS_PER_S`) borne le coût d'une telle boucle.
- À 8 s, il reste l'encodeur (~420 ms) et le décodeur (~200 ms). Décodage webm, filtre de voix et trames :
  ~30 ms.
- Compléter la fenêtre par un vrai silence plutôt que par des zéros n'améliore rien (essayé).
- Whisper base : 295 ms, mais 11 phrases exactes sur 26 au lieu de 20 (« Occupe de d'automates ») :
  écarté.
- 2 à 4 cœurs donnent le même temps ici ; 6 ou plus ralentissent (cœurs logiques). Sur le Jetson
  (12 cœurs réels), régler `VOICE_ASR_THREADS` avec `./comparer_jetson.sh`.

```bash
# Comparer des fenêtres (0 = 30 s), réglages de l'archive : texte et temps de chaque étape
<venv-voix>/bin/python -m voice_service.scripts.bench_asr "voice file" --windows 8 0 --ref-from-name
```

### Traitement pendant l'enregistrement (15 décembre 2026)

Le navigateur capte le micro en PCM 16 kHz (`static/js/voice-worklet.js`), sans compression. Pendant
l'enregistrement, l'audio part par morceaux de 160 ms (`/voice/chunk`, relayé à `/stream` du service).
Dès que le filtre de voix voit la parole finie (dernière parole + `VOICE_ASR_TAIL_S`), le service
transcrit, puis interprète, sans attendre l'appui de fin. À l'appui, l'enregistrement complet (WAV)
part comme avant et seul lui fait foi :

- la transcription faite pendant l'enregistrement n'est reprise que si l'audio final, coupé de la même
  façon, est identique échantillon pour échantillon (même entrée, même calcul, même résultat) ;
- l'interprétation n'est reprise que pour le même texte, le même contexte de jeu et le même mode ;
  sinon elle est annulée (connexion à Ollama coupée en ~0,1 s, point de sauvegarde du prompt intact,
  vérifié) et refaite ;
- rien n'est jamais appliqué au jeu avant l'appui.

Coupe de fin : l'audio transcrit s'arrête 0,2 s après la dernière fenêtre de parole. C'est elle qui
rend le calcul anticipé identique au calcul final. Plus elle est courte, plus le calcul anticipé part
tôt. Mesure sur les 26 enregistrements (fenêtre de 8 s) :

| Coupe | Identiques à « sans coupe » | Différence |
|---|---|---|
| 0,3 s | 25 | « Vachar chanonion » → « Vraichir un oignon » |
| **0,1 à 0,2 s (défaut 0,2)** | **25** | « Vachar chanonion » → « Va chercher un oignon » (corrigée) |
| 0 à 0,05 s | 24 | en plus : « Tu es en charge » → « Tu en charges » |

Ce que cela fait gagner dépend du délai entre la fin de la parole et l'appui de fin. Le calcul anticipé
part ~0,3 s après la dernière parole (coupe de 0,2 s + morceau de 160 ms + une fenêtre du filtre) : il
fait gagner ce délai moins 0,3 s, au plus la transcription puis l'interprétation entières. Banc ci-dessous
(machine de développement, Whisper small CPU 3 cœurs, LLM factice de 600 ms pour isoler la mécanique,
26 enregistrements, 1 s de pré-enregistrement), temps mesurés depuis l'appui de fin :

| Délai fin de parole → appui | Transcription, sans / avec flux (p50) | Réponse, sans / avec flux (p50) | Calcul anticipé repris |
|---|---|---|---|
| 0,3 s | 495 / 488 ms | 1 106 / 1 096 ms | 4 / 26 |
| 0,6 s | 507 / 204 ms | 1 117 / **803 ms** | 26 / 26 |
| 1,0 s | 502 / 16 ms | 1 112 / **472 ms** | 26 / 26 |

Avec une coupe de 0,3 s, le gain à 0,6 s n'était que de 185 ms (22 reprises sur 26) : d'où 0,2 s.
Délais réellement observés : 0,06 à 0,11 s dans les 3 enregistrements faits en jeu (appui presque
simultané avec la fin de la phrase : rien à anticiper, seul un Whisper plus rapide aide) ; 0,56 s en
médiane (0,03 à 1,27 s) dans `voice file/`. Le gain réel des participants se lira dans l'archive :

```bash
# Rejoue chaque enregistrement en temps réel dans le service, avec et sans flux
<venv-voix>/bin/python -m voice_service.scripts.bench_stream "voice file" --reactions 0.3 0.6 1.0 --rules-first 0
# --ollama http://127.0.0.1:11434 : vrai LLM (sur un PC sans GPU, Whisper et le LLM se gênent)
```

Archive : `asr.stream` (reprise ou non, et pourquoi ; fins de parole vues pendant l'enregistrement) et
`interpretation.response.trace.speculative` ; `client.preroll_ms`, `client.capture`, `client.streamed`.
Navigateur sans AudioWorklet : ancien enregistreur webm, sans pré-enregistrement ni flux.

Filet de sécurité : le jeu garde les morceaux reçus ; si l'essai se ferme avant l'arrivée de
l'enregistrement complet (page quittée en pleine phrase), ils sont archivés en WAV partiel
(`client.partial`).

### Mesures du 3 décembre 2026

Machine de développement (4 cœurs, sans GPU), `qwen3.5:4b` + Whisper small, prompt livré.

| Jeu de phrases | Correctes | Remarque |
|---|---|---|
| `golden_fr` (71) | 71 | a servi à régler le prompt : ne prouve rien seul |
| `fresh_fr` (40) | 38 | phrases écrites par l'assistant, pas par un participant |
| `heldout_fr` (11) | 11 | **73 % à la première mesure**, corrigé ensuite : n'est plus un test indépendant |
| transcriptions réelles, deux voix (22) | 21 | enregistrements de phrases déjà présentes dans `golden_fr` et `heldout_fr` |

- Aucune commande acceptée sur une question ou une discussion.
- Interprétation seule : médiane 1,9 à 2,6 s, 9 fois sur 10 sous 3,2 s.
- De la fin de la phrase à la consigne appliquée : 1,8 s (règles seules) à 4,8 s (LLM, navigateur ouvert).
- Boucle de jeu : 95 % des pas sous 102 ms avec la voix, 103 ms sans (à 10 images/s).
- **Processeur chargé** : avec un navigateur sans accélération graphique sur la même machine, l'interprétation
  a dépassé le délai de 10 s. Le joueur reçoit un message et rien n'est appliqué. Activer l'accélération
  matérielle du navigateur et fermer les autres programmes.

Une estimation honnête demande des phrases nouvelles, jamais utilisées pour régler le prompt.

## 7. Pannes fréquentes

| Symptôme | Cause probable |
|---|---|
| Aucun panneau vocal | `voice.enabled` ou `bidirectionnelle` absents, bloc `Bidirectionnelle_Controle`, ou identifiant créé avant le changement de config |
| « Service vocal : non démarré » | terminal 2 arrêté, ou Whisper encore en chargement |
| « phrases simples seulement » | Ollama arrêté, modèle absent ou en cours de chargement : `curl 127.0.0.1:5055/health`. Le service réessaie seul toutes les 5 s |
| « Le micro exige une adresse https:// ou localhost » | page ouverte par adresse IP en HTTP |
| « Je n'ai rien entendu » | mauvais micro ou niveau trop faible : `diag_audio` |
| « La situation a changé » | réponse arrivée après la fin de l'essai : comportement voulu |

Attention aux caches : lancer une partie réécrit des fichiers suivis par git dans
`overcooked_ai_py/data/planners/`. Les tests de `tests/` travaillent sur une copie.

## 8. Installation sur une autre machine

```bash
python3.11 -m venv <venv-voix> && <venv-voix>/bin/pip install -r voice_service/requirements.txt
ollama pull qwen3.5:4b          # environ 3,3 Go
```

Ne pas installer ces dépendances dans le venv du jeu (eventlet).

**Jetson AGX Orin (hors ligne) : préparé, non testé.** Kit complet sur le disque externe :
`F:\Projet overcooked bidirectionnelle\` (installateur, Python et paquets ARM64, Ollama JetPack 6, Whisper,
neuf LLM candidats ; mode d'emploi dans son `LISEZMOI.md`). Il remplace `F:\Experiences\Overcooked-coop-voice_Jetson`.
Sur place : JetPack 6 obligatoire pour le GPU d'Ollama ; puis `./comparer_jetson.sh` pour choisir le LLM
(§ 4). Whisper reste sur le CPU : la version de CTranslate2 installée par pip est réputée limitée au CPU sur
ARM (vérifier : `python -c "import ctranslate2; print(ctranslate2.get_cuda_device_count())"`) ; garder
`cpu` + `int8` et régler `VOICE_ASR_THREADS` d'après le comparatif. Si le jeu est ouvert depuis un autre
poste, HTTPS est obligatoire pour le micro.

## 9. Limites connues

- La formulation la plus fragile est « mixte » / « mixte aux oignons » / « mixte aux tomates ».
- Les phrases au passé ne sont pas prises en charge (hors périmètre).
- Le ralentissement existant de l'IA après un changement de recette s'ajoute au délai de la voix.
- Le tutoriel ne présente pas la commande vocale.
