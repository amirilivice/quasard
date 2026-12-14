"""Acoustic evidence for low-level speech. One row per 32 ms of 16 kHz audio."""
import numpy as np

_WINDOW = np.hanning(512).astype(np.float32)
# Power bands start at 0, 94, 188, 312, 500, 812, 1250, 2000, 3125 and 5000 Hz.
_BINS = (0, 3, 6, 10, 16, 26, 40, 64, 100, 160)


def features(frames):
    spectrum = np.fft.rfft(frames * _WINDOW)
    power = spectrum.real ** 2 + spectrum.imag ** 2
    bands = np.add.reduceat(power, _BINS, axis=1)
    total = np.maximum(bands.sum(axis=1, keepdims=True), 1e-16)
    levels = np.log(1e-6 + bands / total)
    # Speech has pitch structure, but a single steady tone is not evidence of speech.
    corr = np.fft.irfft(power)
    pitch = corr[:, 40:200].max(axis=1) / np.maximum(corr[:, 0], 1e-16)
    tone = power.max(axis=1, keepdims=True) / total
    crest = np.max(np.abs(frames), axis=1) / np.sqrt(np.mean(frames ** 2, axis=1) + 1e-16)
    return np.column_stack((levels, pitch, tone, crest))

# Trained on synthetic Russian speech and noise with tools/train_quiet_speech.py.
_WEIGHTS = np.array((0.312598, 0.018796, 0.299892, -0.152837, -0.004682, -0.223551,
                     -0.138368, 0.229574, -0.21725, 0.026038, 8.956754, -11.259137,
                     0.257741, -1.233913))


def supported(frames):
    """Reject pure tones and clicks before voting for a low-level voice."""
    x = features(frames)
    high = np.exp(x[:, 5:10]).sum(axis=1)
    return (high > .015) & (x[:, -1] < 12) & (x @ _WEIGHTS[:-1] + _WEIGHTS[-1] > .4)


def continuous_tone(frames):
    """Recognize a sustained single carrier even when its frequency drifts."""
    if len(frames) < 12:
        return False
    power = np.abs(np.fft.rfft(frames * _WINDOW)) ** 2
    total = power.sum(axis=1)
    # A pure tone spreads over adjacent bins after windowing and Opus.
    # Allow one partial frame for codec priming. Even a short voice mixed
    # with it should break this pattern over multiple frames.
    bands = sum(power[:, i:i + power.shape[1] - 4] for i in range(5))
    narrow = (total > 1e-8) & (bands.max(axis=1) > .98 * total)
    return np.count_nonzero(~narrow) <= 1


class QuietSpeech:
    """Independent gain and recurrent state for the quiet path of one utterance."""

    def __init__(self, silero, threshold):
        self.model = silero
        self.state = silero.new_state()
        self.threshold = max(.76, threshold)
        self.recent = [False] * 15
        self.confident = [False] * 15
        self.syllable = [False] * 4
        self.hints = []

    def detect(self, block):
        frames = block.reshape(-1, 512)
        # Gain is only for the detector. Never alter the recognizer's PCM or
        # reuse the unamplified Silero state. The original path stays authoritative.
        p = self.model.probs(np.clip(block * 96, -1, 1), self.state)
        # These weaker hints may only protect syllables from trimming AFTER
        # a command is confirmed. They can never start recognition on their own.
        self.hints.extend((p >= .5).tolist())
        rms = np.sqrt(np.mean(frames ** 2, axis=1))
        votes = (p >= self.threshold) & (rms > 1.8e-5) & (rms < .004)
        # A short vowel may have only two strongly voiced frames. Require
        # three speech-like frames in 160 ms, all above the configured
        # confidence floor. Exclude slow hum and broadband crackle using
        # first-difference energy relative to the original signal.
        syllable = np.zeros_like(votes)
        if votes.any():
            candidates = frames[votes]
            change = np.sqrt(np.mean(np.diff(candidates, axis=1) ** 2, axis=1)) / rms[votes]
            syllable[votes] = (change > .12) & (change < .95)
            votes[votes] = supported(candidates)
        # Accept four matches in 224 ms, or in 512 ms for softer voices
        # when Silero also supports at least half the longer interval.
        extra = []
        for voice, confident, mid in zip(votes.tolist(), (p >= self.threshold).tolist(), syllable.tolist()):
            self.recent.append(voice)
            self.confident.append(confident)
            self.syllable.append(mid)
            brief = sum(self.syllable) >= 3 and sum(self.recent[-5:]) >= 2
            self.syllable.pop(0)
            sustained = sum(self.recent) >= 4 and sum(self.confident) >= 8
            extra.append(confident and (sum(self.recent[-7:]) >= 4 or sustained or brief))
            self.recent.pop(0)
            self.confident.pop(0)
        return extra
