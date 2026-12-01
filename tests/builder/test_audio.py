"""The audio path without game files: FSB5 banks, the HEVAG codec, the importer's conversions."""

import numpy as np
import pytest

from vitakit.builder import audio, fsb5, hevag


def importer(**over):
    base = {
        'loadType': '0',
        'sampleRateSetting': audio.PRESERVE_RATE,
        'sampleRateOverride': '44100',
        'conversionMode': '0',
        'compressionFormat': str(audio.HEVAG_FORMAT),
        'forceToMono': '0',
        'normalize': '0',
        'preloadAudioData': '1',
        'loadInBackground': '0',
        'ambisonic': '0',
        '3D': '1',
    }
    return {**base, **over}


@pytest.mark.parametrize(
    ('rate', 'channels', 'codec'),
    [(44100, 1, fsb5.CODEC_HEVAG), (48000, 2, fsb5.CODEC_HEVAG), (37800, 1, fsb5.CODEC_HEVAG), (22050, 2, 2)],
)
def test_bank_round_trip(rate, channels, codec):
    data = bytes(range(256)) * 3
    bank = fsb5.bank('clip', rate, channels, 1234, data, codec=codec)
    assert len(bank) % fsb5.ALIGN == 0
    info = fsb5.parse(bank)
    assert info['codec'] == codec
    assert info['rate'] == rate
    assert info['channels'] == channels
    assert info['samples'] == 1234
    assert info['data'][: len(data)] == data
    assert info['data_size'] % fsb5.ALIGN == 0


def test_pcm_banks_take_eight_samples_per_channel_more():
    # Unity's PCM banks pad 16 bytes (8 samples) more per channel before alignment.
    mono = fsb5.parse(fsb5.bank('a', 44100, 1, 32, bytes(64), codec=fsb5.CODEC_PCM16))
    stereo = fsb5.parse(fsb5.bank('a', 44100, 2, 16, bytes(64), codec=fsb5.CODEC_PCM16))
    assert mono['data_size'] == fsb5.align(64 + 16)
    assert stereo['data_size'] == fsb5.align(64 + 32)


def test_hevag_round_trip_keeps_a_tone():
    t = np.arange(hevag.FRAME * 200)
    tone = (np.sin(t * 2 * np.pi * 440 / 44100) * 12000).astype(np.float32)[None, :]
    clip = hevag.stretch(tone, hevag.frames_for(tone.shape[1]))
    (data,) = hevag.encode([clip])
    assert len(data) == hevag.frames_for(tone.shape[1]) * hevag.FRAME_BYTES
    (decoded,) = hevag.decode([(data, 1)])
    assert hevag.snr(clip[0], decoded[0]) > 20


def test_stretch_to_whole_frames():
    pcm = np.linspace(-1000, 1000, 100, dtype=np.float32)[None, :]
    out = hevag.stretch(pcm, hevag.frames_for(100))
    assert out.shape == (1, 4 * hevag.FRAME)
    assert out[0, 0] == -1000
    same = hevag.stretch(np.full((2, 56), 3.4, np.float32), 2)
    assert (same == 3).all()


def test_force_to_mono_truncates_the_mean():
    pcm = np.array([[3.0, -3.0, 10.0], [0.0, 0.0, 1.0]], np.float32)
    out, rate = audio.convert(pcm, 44100, importer(forceToMono='1'))
    assert rate == 44100
    assert out.tolist() == [[1.0, -1.0, 5.0]]


def test_sample_rate_override_only_where_measured():
    assert audio.output_rate(44100, importer()) == 44100
    over = importer(sampleRateSetting=audio.OVERRIDE_RATE, sampleRateOverride='32000')
    assert audio.check_rate(44100, over) == 32000
    out, rate = audio.convert(np.zeros((1, 44100), np.float32), 44100, over)
    assert (rate, out.shape) == (32000, (1, 32000))
    with pytest.raises(NotImplementedError):
        audio.check_rate(48000, over)


def test_frequency_outside_fmods_table_rounds_up():
    assert audio.frequency(44100) == 44100
    assert audio.frequency(37800) == 44100
