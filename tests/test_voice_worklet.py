"""Cœur de la capture audio du navigateur (static/js/voice-worklet.js), exécuté tel quel par
Duktape (paquet dukpy). Ignoré si dukpy est absent.

    python -m pytest tests/test_voice_worklet.py        (venv avec dukpy et numpy)
"""
import json
import re
from pathlib import Path

import numpy as np
import pytest

dukpy = pytest.importorskip("dukpy")

SOURCE = (Path(__file__).resolve().parents[1] / "static" / "js" / "voice-worklet.js").read_text(encoding="utf-8")
CORE = re.search(r"// ==== CŒUR.*?// ==== FIN DU CŒUR ====", SOURCE, re.S).group(0)


def js(body, **values):
    """Exécute `body` après le cœur ; `values` arrive dans dukpy.<nom>, le résultat repart en JSON."""
    return json.loads(dukpy.evaljs(CORE + "\n" + body, **values))


def resample(signal, rate, block=128):
    """Comme le fil audio : blocs de `block` échantillons."""
    return np.array(js("""
        var r = new Resampler(dukpy.rate), x = dukpy.x, out = [];
        for (var i = 0; i < x.length; i += dukpy.block) {
            out = out.concat(r.push(new Float32Array(x.slice(i, i + dukpy.block))));
        }
        JSON.stringify(out);""", rate=rate, x=[float(v) for v in signal], block=block))


def tone(freq, rate, seconds=0.5, amplitude=0.5):
    t = np.arange(int(rate * seconds)) / rate
    return amplitude * np.sin(2 * np.pi * freq * t)


def level(signal, freq, rate=16000):
    """Amplitude d'une fréquence (régime établi, bords écartés)."""
    x = signal[800:-800]
    t = np.arange(x.size) / rate
    return 2 * abs(np.mean(x * np.exp(-2j * np.pi * freq * t)))


@pytest.mark.parametrize("rate", [48000, 44100])
def test_speech_band_is_kept_and_aliasing_removed(rate):
    out = resample(tone(1000, rate) + tone(12000, rate), rate)
    assert abs(out.size - 8000) <= 30
    assert abs(level(out, 1000) - 0.5) < 0.01                 # parole : intacte
    assert level(out, 4000) < 0.5 * 10 ** (-40 / 20)            # 12 kHz replié sur 4 kHz : < -40 dB


def test_16k_input_is_passed_through_exactly():
    x = tone(440, 16000, 0.1)
    assert np.array_equal(resample(x, 16000), x.astype(np.float32))


def test_block_size_does_not_change_the_result():
    x = tone(700, 48000, 0.2) + tone(3000, 48000, 0.2, 0.2)
    assert np.allclose(resample(x, 48000, 128), resample(x, 48000, 1000), atol=1e-6)


def test_preroll_then_chunks_then_stop():
    messages = js("""
        var c = new Capture(16000, 100, 1000), msgs = [];   // 100 ms = 1600 échantillons gardés
        function feed(n, v) { var x = new Float32Array(n); for (var i = 0; i < n; i++) { x[i] = v; }
                              msgs = msgs.concat(c.process(x)); }
        feed(3000, 0.25);            // avant l'appui : seules les 1600 dernières valeurs restent
        msgs = msgs.concat(c.start());
        feed(2500, 0.5);             // 2 morceaux de 1000, reste 500
        msgs = msgs.concat(c.stop());
        feed(400, 0.75);             // après la fin : de nouveau dans la mémoire tampon
        msgs = msgs.concat(c.start(), c.stop());
        JSON.stringify(msgs.map(function (m) {
            return {type: m.type, n: m.samples && m.samples.length !== undefined ? m.samples.length : m.samples,
                    first: m.samples && m.samples.length ? m.samples[0] : null, preroll: m.preroll};
        }));""")
    assert messages == [
        {"type": "chunk", "n": 1600, "first": 8192, "preroll": True},
        {"type": "chunk", "n": 1000, "first": 16384, "preroll": False},
        {"type": "chunk", "n": 1000, "first": 16384, "preroll": False},
        {"type": "chunk", "n": 500, "first": 16384, "preroll": False},
        {"type": "stopped", "n": 4100, "first": None},
        {"type": "chunk", "n": 400, "first": 24576, "preroll": True},     # jamais l'audio d'avant
        {"type": "stopped", "n": 400, "first": None},
    ]


def test_no_preroll_when_disabled_and_clipping_is_bounded():
    messages = js("""
        var c = new Capture(16000, 0, 4), x = new Float32Array([2, -2, 0.5, -0.5]);
        c.process(x);
        var msgs = c.start().concat(c.process(x));
        JSON.stringify(msgs.map(function (m) { return Array.prototype.slice.call(m.samples); }));""")
    assert messages == [[32767, -32768, 16384, -16384]]
