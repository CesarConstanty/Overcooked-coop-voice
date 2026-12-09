// Commande vocale joueur -> IA (config.bidirectionnelle + config.voice.enabled).
// Chargé APRÈS planning.js, dont il utilise la variable globale `socket`.
//
// L'audio part en HTTP (/voice/submit), jamais par le socket du jeu : un message trop gros le
// fermerait et interromprait l'essai. La réponse revient par `voice_status` / `voice_result`.
//
// Archive (voice_archive.py) : chaque appui est signalé au serveur (`voice_record_start`), et tout
// enregistrement lui est envoyé, même annulé ou trop court (X-Voice-Outcome ≠ submitted : archivé,
// jamais interprété). Un enregistrement sans aucun son est signalé par `voice_record_end`.
$(function () {          // script chargé dans <head> : #config n'existe qu'une fois la page lue
    'use strict';

    var config = getConfigParams();
    var options = config.voice || {};
    if (config.bidirectionnelle !== true || options.enabled !== true) { return; }

    var HOTKEY = String(options.hotkey || 'v').toLowerCase();
    var MAX_MS = Math.min(Math.max(Number(options.max_record_s) || 8, 1), 12) * 1000;
    var RESULT_TIMEOUT_MS = 35000;
    var DEVICE_KEY = 'voice.deviceId';
    var STEPS = { ingredient: 'apporter', chop: 'découper', pot: 'marmite', serve: 'servir' };
    var INGREDIENTS = { onion: 'oignons', tomato: 'tomates' };
    // État -> [libellé, classe bootstrap]. Les réponses gardent le message du serveur.
    var STATES = {
        unavailable: ['Commande vocale indisponible', 'secondary'],
        idle: ['Prêt', 'light'],
        recording: ['J\'écoute…', 'danger'],
        sending: ['Envoi…', 'info'],
        transcribing: ['Transcription…', 'info'],
        interpreting: ['Interprétation…', 'info'],
        accepted: ['Compris', 'success'],
        clarification_required: ['À préciser', 'warning'],
        rejected: ['Impossible', 'warning'],
        no_command: ['Pas de consigne', 'secondary'],
        error: ['Problème', 'secondary']
    };

    var stream = null, recorder = null, chunks = [], stopTimer = null, resultTimer = null;
    var current = null;          // identifiant de la demande en attente de réponse
    var discard = false;         // enregistrement annulé
    var discardReason = null;    // motif de l'annulation, archivé avec l'enregistrement
    var recording = null;        // enregistrement en cours : {id, start, stop} (performance.now())
    var KEEPALIVE_MAX = 60000;   // au-delà, `keepalive` est refusé par le navigateur (64 Ko en tout)
    var inGame = false, serviceReady = false, state = 'idle';
    var audioContext = null, meterId = null;

    function el(id) { return document.getElementById(id); }

    function storage(key, value) {
        try {
            if (value === undefined) { return window.localStorage.getItem(key); }
            window.localStorage.setItem(key, value);
        } catch (e) { /* stockage interdit : le choix du micro n'est pas mémorisé */ }
        return null;
    }

    function newId() {
        if (window.crypto && crypto.randomUUID) { return crypto.randomUUID(); }
        return 'r' + Date.now().toString(36) + Math.random().toString(36).slice(2, 12);
    }

    function setState(name, message, transcription) {
        state = name;
        var info = STATES[name] || STATES.error;
        var badge = el('voice-state');
        badge.textContent = info[0];
        badge.className = 'badge mr-2 badge-' + info[1];
        el('voice-message').textContent = message || '';
        if (transcription !== undefined) {
            el('voice-transcription').textContent = transcription ? '« ' + transcription + ' »' : '';
        }
        el('voice-button').textContent = name === 'recording' ? '■ Terminer' : '🎤 Parler';
        el('voice-button').disabled = !(inGame && serviceReady && stream);
    }

    function describe(d) {
        if (!d) { return ''; }
        var parts = [];
        function recipe(r) {
            var n = { onion: 0, tomato: 0 };
            r.forEach(function (i) { n[i] += 1; });
            return [n.onion ? n.onion + ' oignon' + (n.onion > 1 ? 's' : '') : '',
                    n.tomato ? n.tomato + ' tomate' + (n.tomato > 1 ? 's' : '') : ''].filter(Boolean).join(' + ');
        }
        function names(list, dict) { return list.map(function (k) { return dict[k]; }).join(', '); }
        if (d.recipe) { parts.push('IA : soupe ' + recipe(d.recipe)); }
        if (d.steps.length) {
            parts.push('IA : ' + names(d.steps, STEPS) + (d.ingredients.length ? ' (' + names(d.ingredients, INGREDIENTS) + ')' : ''));
        }
        if (d.avoided_recipe) { parts.push('toi : soupe ' + recipe(d.avoided_recipe)); }
        if (d.avoided_steps.length) { parts.push('toi : ' + names(d.avoided_steps, STEPS)); }
        if (d.avoided_ingredients.length) { parts.push('toi : ' + names(d.avoided_ingredients, INGREDIENTS)); }
        if (d.excluded_recipe) { parts.push('IA : autre soupe que ' + recipe(d.excluded_recipe)); }
        return parts.join(' · ');
    }

    // --- Service ------------------------------------------------------------------------------

    function checkService() {
        fetch('voice/health', { credentials: 'same-origin' })
            .then(function (r) { return r.ok ? r.json() : {}; })
            .catch(function () { return {}; })
            .then(function (h) {
                serviceReady = h.enabled === true && h.asr === true;
                var text = !serviceReady ? 'Service vocal : non démarré ou en chargement. Les boutons restent utilisables.'
                    : h.llm ? 'Service vocal : prêt.'
                    : 'Service vocal : phrases simples seulement (modèle de langue en chargement).';
                el('voice-service').textContent = text;
                if (state === 'idle' || state === 'unavailable') { refreshIdle(); }
                setTimeout(checkService, serviceReady && h.llm ? 15000 : 4000);
            });
    }

    function refreshIdle() {
        if (!serviceReady) { setState('unavailable', 'Utilise les boutons.'); }
        else if (!stream) { setState('unavailable', 'Micro non autorisé. Utilise les boutons.'); }
        else { setState('idle', 'Appuie sur ' + HOTKEY.toUpperCase() + ' pour parler, puis de nouveau pour terminer.'); }
    }

    // --- Micro --------------------------------------------------------------------------------

    function micError(error) {
        var name = error && error.name;
        var text = name === 'NotAllowedError' ? 'Accès au micro refusé. Autorise-le dans le navigateur.'
            : name === 'NotFoundError' ? 'Aucun micro détecté.'
            : name === 'NotReadableError' ? 'Micro déjà utilisé par une autre application.'
            : 'Micro inaccessible.';
        el('voice-mic-message').textContent = text;
        stream = null;
        refreshIdle();
    }

    function closeMic() {
        if (meterId) { cancelAnimationFrame(meterId); meterId = null; }
        if (audioContext) { audioContext.close(); audioContext = null; }
        if (stream) { stream.getTracks().forEach(function (t) { t.stop(); }); stream = null; }
    }

    function openMic(deviceId) {
        if (!navigator.mediaDevices || !window.MediaRecorder) {
            el('voice-mic-message').textContent = window.isSecureContext
                ? 'Ce navigateur ne permet pas l\'enregistrement.'
                : 'Le micro exige une adresse https:// ou localhost.';
            return Promise.resolve(false);
        }
        closeMic();
        var audio = { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true };
        if (deviceId) { audio.deviceId = { exact: deviceId }; }
        return navigator.mediaDevices.getUserMedia({ audio: audio }).then(function (s) {
            stream = s;
            var track = s.getAudioTracks()[0];
            track.addEventListener('ended', function () {      // micro débranché
                if (stream === s) { cancelRecording('mic_lost'); closeMic(); micError({ name: 'NotFoundError' }); }
            });
            storage(DEVICE_KEY, track.getSettings().deviceId || '');
            el('voice-mic-message').textContent = 'Parle : la barre doit bouger.';
            startMeter(s);
            refreshIdle();
            return listDevices(track.getSettings().deviceId).then(function () { return true; });
        }).catch(function (error) {
            if (deviceId && error && error.name === 'OverconstrainedError') { return openMic(''); }
            micError(error);
            return false;
        });
    }

    function listDevices(selected) {
        return navigator.mediaDevices.enumerateDevices().then(function (devices) {
            var list = el('voice-device');
            list.innerHTML = '';
            devices.filter(function (d) { return d.kind === 'audioinput'; }).forEach(function (d, i) {
                var option = document.createElement('option');
                option.value = d.deviceId;
                option.textContent = d.label || ('Micro ' + (i + 1));
                option.selected = d.deviceId === selected;
                list.appendChild(option);
            });
            list.style.display = '';
        });
    }

    function startMeter(s) {
        var Context = window.AudioContext || window.webkitAudioContext;
        audioContext = new Context();
        var analyser = audioContext.createAnalyser();
        analyser.fftSize = 512;
        audioContext.createMediaStreamSource(s).connect(analyser);
        var data = new Uint8Array(analyser.fftSize);
        (function draw() {
            analyser.getByteTimeDomainData(data);
            var sum = 0;
            for (var i = 0; i < data.length; i++) { sum += Math.pow((data[i] - 128) / 128, 2); }
            var level = Math.min(100, Math.round(Math.sqrt(sum / data.length) * 400));
            ['voice-meter', 'voice-meter-game'].forEach(function (id) { el(id).style.width = level + '%'; });
            meterId = requestAnimationFrame(draw);
        })();
    }

    // En jeu, le micro est muet hors enregistrement : rien n'est capté entre deux phrases.
    function mute(muted) {
        if (stream) { stream.getAudioTracks().forEach(function (t) { t.enabled = !muted; }); }
    }

    // --- Enregistrement -----------------------------------------------------------------------

    function startRecording() {
        if (!inGame || !serviceReady || !stream || recorder) { return; }
        dropRequest();                                          // une nouvelle phrase remplace la précédente
        var types = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'];
        var type = types.find(function (t) { return MediaRecorder.isTypeSupported(t); });
        chunks = [];
        discard = false;
        discardReason = null;
        try {
            mute(false);
            recorder = new MediaRecorder(stream, Object.assign({ audioBitsPerSecond: 32000 }, type ? { mimeType: type } : {}));
            recorder.ondataavailable = function (e) { if (e.data && e.data.size) { chunks.push(e.data); } };
            recorder.onstop = finishRecording;
            recorder.onerror = function () { cancelRecording('recorder_error'); setState('error', 'L\'enregistrement a échoué.'); };
            recorder.start();
        } catch (error) {
            recorder = null;
            mute(true);
            setState('error', 'L\'enregistrement a échoué.');
            return;
        }
        // L'identifiant naît à l'appui : le serveur horodate l'appui au tick près.
        recording = { id: newId(), start: performance.now(), stop: null };
        socket.emit('voice_record_start', { request_id: recording.id });
        stopTimer = setTimeout(stopRecording, MAX_MS);
        setState('recording', HOTKEY.toUpperCase() + ' pour terminer, Échap pour annuler.', '');
    }

    function stopRecording() {
        clearTimeout(stopTimer);
        if (recording && recording.stop === null) { recording.stop = performance.now(); }
        if (recorder && recorder.state !== 'inactive') { recorder.stop(); }
    }

    // reason : cancelled (Échap) | game_ended | disconnected | mic_lost | recorder_error
    function cancelRecording(reason) {
        if (recorder) { discardReason = discardReason || reason || 'cancelled'; }
        discard = true;
        stopRecording();
    }

    function headers(id, mime, outcome, durationMs) {
        return { 'Content-Type': 'application/octet-stream', 'X-Voice-Request-Id': id, 'X-Voice-Outcome': outcome,
                 'X-Voice-Mime': mime, 'X-Voice-Duration-Ms': durationMs === null ? '' : String(durationMs) };
    }

    // Enregistrement non interprété : envoyé pour l'archive seulement, sans rien montrer au joueur.
    function archiveOnly(rec, blob, mime, outcome, durationMs) {
        if (!rec) { return; }
        if (!blob.size) {
            socket.emit('voice_record_end', { request_id: rec.id, outcome: outcome === 'too_short' ? 'empty' : outcome,
                                              duration_ms: durationMs, mime: mime });
            return;
        }
        // keepalive : l'envoi survit au changement de page de fin d'essai.
        fetch('voice/submit', {
            method: 'POST', credentials: 'same-origin', body: blob, keepalive: blob.size < KEEPALIVE_MAX,
            headers: headers(rec.id, mime, outcome, durationMs)
        }).catch(function () { /* archive seulement : rien à montrer au joueur */ });
    }

    function finishRecording() {
        var mime = (recorder && recorder.mimeType) || 'audio/webm';
        var blob = new Blob(chunks, { type: mime });
        var rec = recording;
        var durationMs = rec ? Math.round((rec.stop === null ? performance.now() : rec.stop) - rec.start) : null;
        recorder = null;
        recording = null;
        chunks = [];
        mute(true);
        if (discard || !inGame) { archiveOnly(rec, blob, mime, discardReason || 'game_ended', durationMs); refreshIdle(); return; }
        if (blob.size < 800) { archiveOnly(rec, blob, mime, 'too_short', durationMs); setState('no_command', 'Je n\'ai rien entendu.'); return; }
        submit(rec ? rec.id : newId(), blob, mime, durationMs);
    }

    function submit(id, blob, mime, durationMs) {
        current = id;
        setState('sending', '');
        resultTimer = setTimeout(function () {
            if (current === id) { dropRequest(); setState('error', 'Pas de réponse. Réessaie ou utilise les boutons.'); }
        }, RESULT_TIMEOUT_MS);
        fetch('voice/submit', {
            method: 'POST', credentials: 'same-origin', body: blob,
            headers: headers(id, mime, 'submitted', durationMs)
        }).then(function (r) {
            if (r.status === 202 || current !== id) { return; }
            dropRequest();
            setState('error', r.status === 413 ? 'Enregistrement trop long.'
                : r.status === 503 ? 'Service vocal occupé, réessaie.' : 'Envoi impossible. Utilise les boutons.');
        }).catch(function () {
            if (current !== id) { return; }
            dropRequest();
            setState('error', 'Envoi impossible. Utilise les boutons.');
        });
    }

    function dropRequest() {
        clearTimeout(resultTimer);
        if (current) { socket.emit('voice_cancel', { request_id: current }); }
        current = null;
    }

    function toggle() {
        if (recorder) { stopRecording(); } else { startRecording(); }
    }

    // --- Événements ---------------------------------------------------------------------------

    socket.on('voice_status', function (data) {
        if (data.request_id !== current) { return; }
        setState(data.state, '', data.transcription === undefined ? '' : data.transcription);
    });

    socket.on('voice_result', function (data) {
        if (data.request_id !== current) { return; }            // réponse tardive ou remplacée
        clearTimeout(resultTimer);
        current = null;
        setState(data.status, data.message, data.transcription || '');
        if (data.status === 'accepted' && data.directives) {
            el('voice-directives').textContent = describe(data.directives);
            if (window.applyExternalIntention) { window.applyExternalIntention(data.directives); }
        }
    });

    function leaveGame(reason) {
        inGame = false;
        cancelRecording(typeof reason === 'string' ? reason : 'game_ended');
        dropRequest();
        el('voice-directives').textContent = '';
        el('voice-panel').style.display = 'none';
    }

    socket.on('start_game', function () {
        if (window.spectating) { return; }
        inGame = true;
        mute(true);
        if (document.activeElement) { document.activeElement.blur(); }   // Espace reste réservé au jeu
        el('voice-panel').style.display = '';
        refreshIdle();
    });
    socket.on('reset_game', function () { cancelRecording('game_ended'); dropRequest(); el('voice-directives').textContent = ''; });
    socket.on('end_game', function () { leaveGame(); closeMic(); });
    socket.on('end_lobby', leaveGame);
    socket.on('disconnect', function () { leaveGame('disconnected'); });
    window.addEventListener('pagehide', closeMic);

    // addEventListener natif : disable_key_listener() retire TOUS les keydown jQuery du document.
    window.addEventListener('keydown', function (e) {
        if (!inGame || e.repeat || e.ctrlKey || e.metaKey || e.altKey) { return; }
        if (e.key && e.key.toLowerCase() === HOTKEY) {
            e.preventDefault();
            toggle();
        } else if (e.key === 'Escape') {
            if (recorder) { cancelRecording('cancelled'); }
            else if (current) { dropRequest(); refreshIdle(); }
        }
    });

    // --- Initialisation -----------------------------------------------------------------------

    el('voice-setup').style.display = '';
    var button = el('voice-button');
    // Jamais de focus sur le bouton : Espace (= INTERACT) le déclencherait.
    button.addEventListener('mousedown', function (e) { e.preventDefault(); });
    button.addEventListener('click', toggle);
    el('voice-test').addEventListener('click', function () { openMic(storage(DEVICE_KEY) || ''); });
    el('voice-device').addEventListener('change', function (e) { openMic(e.target.value); });
    checkService();
    // Autorisation déjà donnée (essai précédent) : le micro est rouvert sans nouvelle question.
    if (navigator.permissions && navigator.permissions.query) {
        navigator.permissions.query({ name: 'microphone' }).then(function (p) {
            if (p.state === 'granted') { openMic(storage(DEVICE_KEY) || ''); }
        }).catch(function () { /* navigateur sans cette permission : clic sur « Tester » */ });
    }
});
