"""Local interference reduction for a single voice request, mono PCM at 16 kHz."""
import numpy as np

RATE = 16000
MAX_REFERENCE = 20 * RATE
MAX_INPUT = 10 * RATE


def append_speech(previous, pcm, rate):
    """Keep the beginning of a queued reply, including pauses between sentences."""
    if not isinstance(pcm, np.ndarray) or pcm.ndim != 1 or rate <= 0:
        return None
    joined = previous is not None
    remaining = MAX_REFERENCE - (len(previous) + 1280 if joined else 0)
    if remaining <= 0:
        return previous
    size = min(remaining, round(len(pcm) * RATE / rate))
    pcm = pcm[:20 * rate]
    samples = np.interp(np.arange(size) * (rate / RATE), np.arange(len(pcm)), pcm).astype('f')
    if not joined:
        return samples
    return np.concatenate((previous, np.zeros(1280, 'f'), samples))


def remove_echo(pcm, reference):
    """Match an arbitrary playback offset before VAD trimming. None means no match."""
    n = len(pcm)
    if reference is None or min(len(reference), n) < RATE // 4 or n > MAX_INPUT:
        return None
    # Ignore trailing digital silence when the station has cut off playback.
    active = np.flatnonzero(abs(pcm) > max(1e-7, abs(pcm).max() * .004))
    if not len(active):
        return None
    end = int(active[-1]) + 1
    fft_size = 1 << (len(reference) + end - 1).bit_length()
    spectrum = np.fft.rfft(reference, fft_size)
    x = pcm[:end]
    corr = np.fft.irfft(spectrum * np.fft.rfft(x[::-1], fft_size))
    lag = int(abs(corr).argmax()) - end + 1
    start, stop = max(0, -lag), min(end, len(reference) - lag)
    if stop - start < RATE // 4:
        return None
    r = np.zeros(end, 'f')
    r[start:stop] = reference[start + lag:stop + lag]
    power = np.sum(x * x)
    if abs(np.sum(x * r)) < .38 * np.sqrt(power * np.sum(r * r)) or power < 1e-10:
        return None
    # A short regularized filter for the speaker and microphone response.
    taps = np.lib.stride_tricks.sliding_window_view(np.pad(r, 8), 17)
    gram = np.einsum('ij,ik->jk', taps, taps, dtype=np.float64)
    if gram[8, 8] < 1e-10:
        return None
    weights = np.linalg.solve(gram + np.eye(17) * gram[8, 8] * .001,
                              np.einsum('ij,i->j', taps, x))
    predicted = np.einsum('ij,j->i', taps, weights).astype('f')
    residual = x - predicted
    # Fit only strong, delayed copies of this same waveform (early reflections).
    for _ in range(2):
        corr = np.fft.irfft(np.fft.rfft(residual, fft_size) * np.fft.rfft(predicted, fft_size).conj())
        delay = 16 + int(abs(corr[16:800]).argmax())
        gain = corr[delay] / max(1e-12, np.sum(predicted[:-delay] ** 2))
        if not .05 <= abs(gain) < .6:
            break
        residual[delay:] -= gain * predicted[:-delay]
    # A nearly exact linear path needs no further spectral attenuation.
    # Require at least one strong interval with a very small residual.
    whole = end // 3200 * 3200
    signal = np.sum(x[:whole].reshape(-1, 3200) ** 2, axis=1)
    noise = np.sum(residual[:whole].reshape(-1, 3200) ** 2, axis=1)
    if np.any((signal > .04 * power) & (noise < .001 * signal)):
        clean = np.zeros_like(pcm)
        if np.sum(residual ** 2) > 1e-4 * power:
            clean[:end] = residual
        return clean
    # Opus and the station's dynamics leave audible fragments even when the
    # delay is exact. Suppress bins dominated by the aligned far-end voice.
    size, hop = 512, 128
    window = np.hanning(size)
    def spectrum_of(a):
        frames = np.lib.stride_tricks.sliding_window_view(np.pad(a, size), size)[::hop]
        return np.fft.rfft(frames * window)
    near = spectrum_of(residual)
    far = abs(spectrum_of(predicted))
    envelope = np.maximum.reduce([far, np.roll(far, 1, 0), np.roll(far, -1, 0)])
    weight = abs(near) ** 2 / (abs(near) ** 2 + .75 * envelope ** 2 + 1e-14)
    out = np.zeros(end + size * 2, 'f')
    for i, frame in enumerate(np.fft.irfft(near * weight ** 2) * window):
        out[i * hop:i * hop + size] += frame / 1.5
    clean = np.zeros_like(pcm)
    clean[:end] = out[size:-size]
    # A quiet command after a loud echo still has independent energy in
    # local windows. Avoid normalizing the codec residue into a new command.
    block = 1600
    count = (end + block - 1) // block
    def energy(a):
        return np.sum(np.pad(a[:end], (0, count * block - end)).reshape(count, block) ** 2, axis=1)
    original, remaining = energy(x), energy(clean)
    speech = remaining > .045 * original + .00025 * power
    # Isolated transients from a hard playback cut must not sound like
    # a one-word confirmation. Keep a quiet but independent late syllable.
    if not speech.any() or (speech.sum() == 1 and remaining[speech].sum() < power * .015
                            and original[speech].sum() > remaining[speech].sum() * 1.25):
        clean.fill(0)
    else:
        keep = np.convolve(speech, [1, 1, 1], mode='same') > 0
        clean[:end] *= np.repeat(keep, block)[:end]
    return clean


def reduce_music(pcm):
    """Attenuate sustained notes, preserving short consonants and onset timing."""
    if not RATE // 2 <= len(pcm) <= MAX_INPUT:
        return None
    size, hop = 1024, 256
    padded = np.pad(pcm, size)
    frames = np.lib.stride_tricks.sliding_window_view(padded, size)[::hop]
    window = np.hanning(size)
    spec = np.fft.rfft(frames * window)
    mag = abs(spec)
    # Require a persistent bass or chord component before filtering.
    low = mag[:, 2:30].max(axis=1)
    if np.median(low) < max(.0001, .14 * mag.max()):
        return None
    # About 300 ms of local context, so a change of chord follows the music.
    context = np.lib.stride_tricks.sliding_window_view(np.pad(mag, ((9, 9), (0, 0))), 19, axis=0)
    floor = np.median(context, axis=-1)
    mask = np.clip(1 - 1.35 * floor / (mag + 1e-10), .06, 1)
    mask[:, :6] *= .1
    out = np.zeros_like(padded)
    for i, frame in enumerate(np.fft.irfft(spec * mask) * window):
        out[i * hop:i * hop + size] += frame / 1.5
    return out[size:-size]


def clean(pcm, reference, playing):
    result = remove_echo(pcm, reference)
    if playing:
        filtered = reduce_music(pcm if result is None else result)
        if filtered is not None:
            return filtered, result is not None
    return result, result is not None
