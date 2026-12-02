"""Обработать WAV голосовыми фильтрами live и сохранить моно PCM16 с частотой 24 кГц."""
from __future__ import annotations

import argparse
import sys
import wave
from pathlib import Path

import av

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alice_server.config import load_config
from alice_server.live import RATE, LiveVoiceFx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--config", type=Path, help="Путь к config.toml")
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve() or (
        args.output.exists() and args.input.samefile(args.output)
    ):
        parser.error("Входной и выходной файлы должны различаться")

    fx = LiveVoiceFx(load_config(args.config).live)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    chunk_samples = RATE // 10
    with av.open(str(args.input), format="wav") as source, wave.open(str(args.output), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(RATE)

        def write_frames(frames: list[av.AudioFrame]) -> None:
            for frame in frames:
                pcm = frame.to_ndarray().reshape(-1)
                for start in range(0, pcm.size, chunk_samples):
                    processed = fx.process(pcm[start:start + chunk_samples])
                    output.writeframesraw(processed.astype("<i2", copy=False).tobytes())

        for frame in source.decode(audio=0):
            write_frames(resampler.resample(frame))
        write_frames(resampler.resample(None))
        output.writeframesraw(fx.flush().astype("<i2", copy=False).tobytes())


if __name__ == "__main__":
    main()
