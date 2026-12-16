// Capture audio de la commande vocale (AudioWorklet, fil audio du navigateur).
//
// Le micro est converti en PCM 16 bits mono 16 kHz (format de Whisper), sans compression :
//   - hors enregistrement, la dernière seconde (preroll) est gardée en mémoire, jamais envoyée ;
//     à l'appui, elle devient le début de l'enregistrement : un premier mot dit en même temps que
//     l'appui n'est plus coupé ;
//   - pendant l'enregistrement, l'audio part par morceaux (chunk) : le serveur transcrit et
//     interprète dès la fin de la parole, sans attendre l'appui de fin.
//
// Messages reçus : {cmd: 'start'} | {cmd: 'stop'} | {cmd: 'preroll', ms}.
// Messages émis : {type: 'chunk', samples: Int16Array, preroll: bool} | {type: 'stopped', samples}.

// ==== CŒUR (ES5 : testé tel quel par tests/test_voice_worklet.py, moteur Duktape) ====
var TARGET_RATE = 16000;

// Rééchantillonnage vers 16 kHz : sinus cardinal fenêtré (Blackman), coupure 7,2 kHz, 8 passages
// par zéro de chaque côté. Exact au passage (aucun calcul) si l'entrée est déjà à 16 kHz.
function Resampler(inRate) {
    this.ratio = inRate / TARGET_RATE;
    this.passthrough = Math.abs(this.ratio - 1) < 1e-9;
    this.fc = 0.45 * TARGET_RATE / inRate;              // coupure, en cycles par échantillon d'entrée
    this.half = Math.ceil(8 / (2 * this.fc));           // demi-largeur du noyau, en échantillons d'entrée
    this.buf = new Float32Array(4096);
    this.len = 0;
    this.start = 0;                                     // rang absolu de buf[0]
    this.next = 0;                                      // rang absolu du prochain échantillon de sortie
}

Resampler.prototype.kernel = function (x) {
    if (x === 0) { return 2 * this.fc; }
    var u = x / this.half;
    if (u <= -1 || u >= 1) { return 0; }
    var a = 2 * Math.PI * this.fc * x;
    var window = 0.42 + 0.5 * Math.cos(Math.PI * u) + 0.08 * Math.cos(2 * Math.PI * u);
    return Math.sin(a) / (Math.PI * x) * window;
};

// Float32Array en entrée, tableau de valeurs à 16 kHz en sortie.
Resampler.prototype.push = function (input) {
    var out = [], i;
    if (this.passthrough) {
        for (i = 0; i < input.length; i++) { out.push(input[i]); }
        return out;
    }
    if (this.len + input.length > this.buf.length) {
        var bigger = new Float32Array(Math.max(this.buf.length * 2, this.len + input.length));
        bigger.set(this.buf.subarray(0, this.len));
        this.buf = bigger;
    }
    this.buf.set(input, this.len);
    this.len += input.length;
    var end = this.start + this.len;                    // premier rang absolu non reçu
    while (true) {
        var t = this.next * this.ratio, center = Math.floor(t);
        if (center + this.half >= end) { break; }
        var sum = 0, norm = 0;
        for (var k = center - this.half + 1; k <= center + this.half; k++) {
            var w = this.kernel(t - k);
            if (k >= this.start) { sum += w * this.buf[k - this.start]; }
            norm += w;
        }
        out.push(sum / norm);
        this.next++;
    }
    var keep = Math.floor(this.next * this.ratio) - this.half + 1 - this.start;
    if (keep > 0) {
        this.buf.set(this.buf.subarray(keep, this.len));
        this.len -= keep;
        this.start += keep;
    }
    return out;
};

function toInt16(v) {
    var s = Math.round(v * 32768);
    return s > 32767 ? 32767 : (s < -32768 ? -32768 : s);
}

// prerollMs : audio gardé avant l'appui ; chunkSamples : taille des morceaux envoyés pendant l'enregistrement.
function Capture(inRate, prerollMs, chunkSamples) {
    this.resampler = new Resampler(inRate);
    this.chunkSamples = chunkSamples || 2560;           // 160 ms
    this.setPreroll(prerollMs || 0);
    this.recording = false;
    this.chunk = new Int16Array(this.chunkSamples);
    this.fill = 0;
    this.total = 0;
}

Capture.prototype.setPreroll = function (ms) {
    this.ring = new Int16Array(Math.max(0, Math.round(ms * TARGET_RATE / 1000)));
    this.ringPos = 0;
    this.ringFill = 0;
};

// Échantillons du micro -> messages à émettre.
Capture.prototype.process = function (input) {
    var values = this.resampler.push(input), messages = [];
    for (var i = 0; i < values.length; i++) {
        var s = toInt16(values[i]);
        if (this.recording) {
            this.chunk[this.fill++] = s;
            this.total++;
            if (this.fill === this.chunkSamples) {
                messages.push({ type: 'chunk', samples: this.chunk, preroll: false });
                this.chunk = new Int16Array(this.chunkSamples);
                this.fill = 0;
            }
        } else if (this.ring.length) {
            this.ring[this.ringPos] = s;
            this.ringPos = (this.ringPos + 1) % this.ring.length;
            if (this.ringFill < this.ring.length) { this.ringFill++; }
        }
    }
    return messages;
};

Capture.prototype.start = function () {
    var messages = [];
    if (this.ringFill) {
        var pre = new Int16Array(this.ringFill), first = (this.ringPos - this.ringFill + this.ring.length) % this.ring.length;
        for (var i = 0; i < this.ringFill; i++) { pre[i] = this.ring[(first + i) % this.ring.length]; }
        messages.push({ type: 'chunk', samples: pre, preroll: true });
        this.total = this.ringFill;
    } else {
        this.total = 0;
    }
    this.ringPos = this.ringFill = 0;                   // jamais deux fois le même audio
    this.recording = true;
    this.fill = 0;
    return messages;
};

Capture.prototype.stop = function () {
    var messages = [];
    if (this.recording && this.fill) {
        messages.push({ type: 'chunk', samples: new Int16Array(this.chunk.subarray(0, this.fill)), preroll: false });
        this.chunk = new Int16Array(this.chunkSamples);
    }
    this.recording = false;
    this.fill = 0;
    messages.push({ type: 'stopped', samples: this.total });
    return messages;
};
// ==== FIN DU CŒUR ====

if (typeof registerProcessor === 'function') {
    class VoiceCapture extends AudioWorkletProcessor {
        constructor(options) {
            super();
            var o = (options && options.processorOptions) || {};
            this.capture = new Capture(sampleRate, o.prerollMs || 0, o.chunkSamples || 2560);
            this.port.onmessage = (event) => {
                var cmd = event.data && event.data.cmd;
                if (cmd === 'start') { this.emit(this.capture.start()); }
                else if (cmd === 'stop') { this.emit(this.capture.stop()); }
                else if (cmd === 'preroll') { this.capture.setPreroll(event.data.ms || 0); }
            };
        }

        emit(messages) {
            messages.forEach((m) => {
                if (m.samples instanceof Int16Array) { this.port.postMessage(m, [m.samples.buffer]); }
                else { this.port.postMessage(m); }
            });
        }

        process(inputs) {
            var channel = inputs[0] && inputs[0][0];
            if (channel) { this.emit(this.capture.process(channel)); }
            return true;
        }
    }
    registerProcessor('voice-capture', VoiceCapture);
}
