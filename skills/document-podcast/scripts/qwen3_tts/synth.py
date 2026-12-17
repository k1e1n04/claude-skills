"""Qwen3-TTS (MLX) で台本のセリフを 1 つずつ WAV に書き出す。make_podcast.py から呼ばれる。

usage:
    uv run --project <this dir> --frozen python synth.py \
        --jobs jobs.json --voices <skill>/assets/voices/voices.json --out-dir <dir> --language japanese

jobs.json: [{"speaker": "A", "text": "..."}, ...]
出力: <out-dir>/seg_0001.wav ...（16bit / mono / 24000Hz）。進捗は標準エラーに出す。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import wave
from pathlib import Path

import numpy as np

MODEL_REPO = "mlx-community/Qwen3-TTS-12Hz-1.7B-Base-8bit"
# サプライチェーン対策でモデルのリビジョンを固定する（2026-01-25 公開）
MODEL_REVISION = "e7dd0585652209fa0d7783659aad4e8a324de11c"


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def write_wav(path: Path, audio: np.ndarray, sample_rate: int) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", required=True, type=Path)
    parser.add_argument("--voices", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--language", default="auto")
    args = parser.parse_args()

    jobs = json.loads(args.jobs.read_text(encoding="utf-8"))
    voices = json.loads(args.voices.read_text(encoding="utf-8"))
    refs = {}
    for speaker, voice in voices.items():
        ref_path = (args.voices.parent / voice["file"]).resolve()
        if not ref_path.exists():
            log(f"参照音声が見つかりません: {ref_path}")
            return 1
        refs[speaker] = (str(ref_path), voice["text"])

    from huggingface_hub import snapshot_download
    from mlx_audio.tts.utils import load_model

    started = time.time()
    log(f"Qwen3-TTS のモデルを準備しています（初回は約 3GB をダウンロード）: {MODEL_REPO}")
    model_path = snapshot_download(MODEL_REPO, revision=MODEL_REVISION)
    model = load_model(model_path)
    sample_rate = int(model.sample_rate)
    log(f"モデル読み込み完了（{time.time() - started:.0f}秒）")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    total = len(jobs)
    audio_seconds = 0.0
    for index, job in enumerate(jobs, 1):
        speaker = job["speaker"]
        if speaker not in refs:
            log(f"話者 {speaker} の参照音声がありません")
            return 1
        ref_audio, ref_text = refs[speaker]
        results = model.generate(
            text=job["text"],
            ref_audio=ref_audio,
            ref_text=ref_text,
            lang_code=args.language,
        )
        parts = [np.array(result.audio, dtype=np.float32).reshape(-1) for result in results]
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        if audio.size == 0 or float(np.max(np.abs(audio))) < 1e-3:
            log(f"[{index}/{total}] 無音の音声が生成されました: {job['text'][:40]!r}")
            return 1
        write_wav(args.out_dir / f"seg_{index:04d}.wav", audio, sample_rate)
        seconds = audio.size / sample_rate
        audio_seconds += seconds
        elapsed = time.time() - started
        log(f"[{index}/{total}] {speaker} {seconds:.1f}秒（経過 {elapsed / 60:.1f}分 / 音声 {audio_seconds / 60:.1f}分）")

    print(json.dumps({"sample_rate": sample_rate, "count": total}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
