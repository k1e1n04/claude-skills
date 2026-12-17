#!/usr/bin/env python3
"""台本 Markdown を音声合成で読み上げ、1 本の m4a にまとめる。

エンジン:
    qwen3 … Qwen3-TTS（MLX・Apple Silicon）。自然な対話音声。初回に約 3GB のモデルを取得する
    say   … macOS の say（Siri プレミアム音声など）。速いが機械的
    auto  … Apple Silicon で uv があれば qwen3、なければ say（既定）

台本の形式:
    # 見出し        … 読み上げない章区切り（次のセリフの前に長めの無音）
    [A] セリフ      … 話者 A
    [B] セリフ      … 話者 B
    ---             … 場面転換（無音）

このスクリプトは標準ライブラリと macOS 標準の swift / say / afconvert だけを使う。
qwen3 は scripts/qwen3_tts/（uv でバージョン固定した別環境）をサブプロセスで呼ぶ。
"""

from __future__ import annotations

import argparse
import array
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
QWEN3_DIR = SCRIPT_DIR / "qwen3_tts"
QWEN3_VOICES = SCRIPT_DIR.parent / "assets" / "voices" / "voices.json"
QWEN3_VENV = Path.home() / "Library" / "Caches" / "document-podcast" / "qwen3-venv"
ENGINES = ("auto", "qwen3", "say")

SAY_SAMPLE_RATE = 22050
CHANNELS = 1
SAMPWIDTH = 2
MAX_CHUNK_CHARS = 900
# Qwen3-TTS は長い入力で崩れやすいので、文の切れ目で短く分ける
MAX_CHUNK_CHARS_QWEN3 = 150
DEFAULT_RATE = 180
AAC_BITRATE = 64000

GAP_SAME_SPEAKER = 0.45
GAP_SPEAKER_CHANGE = 0.6
GAP_HEADING = 0.9
GAP_BREAK = 1.2
GAP_CHUNK = 0.12

# --estimate 用の読み上げ速度（1 秒あたりの文字数）。実測から較正した目安値。
# say は --rate 180 での値。qwen3 は同じ台本で say より約 8% 速い。
CHARS_PER_SEC_CJK = 5.7
CHARS_PER_SEC_OTHER = 16.5
QWEN3_SPEED_RATIO = 1.08
CJK_LANG_PREFIXES = ("ja", "zh", "ko")

QWEN3_LANGUAGES = {
    "ja": "japanese",
    "en": "english",
    "zh": "chinese",
    "ko": "korean",
    "de": "german",
    "fr": "french",
    "ru": "russian",
    "pt": "portuguese",
    "es": "spanish",
    "it": "italian",
}

SPEAKER_RE = re.compile(r"^\[([AB])\]\s*(.*)$")


class PodcastError(Exception):
    """ユーザーにそのまま見せてよいエラー。"""


@dataclass
class Event:
    kind: str  # "segment" | "heading" | "break"
    speaker: str = ""
    text: str = ""


@dataclass
class Group:
    speaker: str
    chunks: list[str]
    gap_before: float


@dataclass
class Job:
    speaker: str
    text: str
    gap_before: float


def normalize_language(language: str) -> str:
    return language.strip().replace("_", "-").lower()


def parse_script(path: Path) -> list[Event]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise PodcastError(f"台本が見つかりません: {path}")
    except OSError as exc:
        raise PodcastError(f"台本を読めません: {path} ({exc})")

    events: list[Event] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            events.append(Event(kind="heading", text=line.lstrip("#").strip()))
            continue
        if line in ("---", "***", "___"):
            events.append(Event(kind="break"))
            continue
        match = SPEAKER_RE.match(line)
        if not match:
            snippet = line if len(line) <= 40 else line[:40] + "…"
            raise PodcastError(
                f"{path}:{lineno}: セリフの行は [A] または [B] で始めてください: {snippet!r}"
            )
        speaker, utterance = match.group(1), match.group(2).strip()
        if not utterance:
            raise PodcastError(f"{path}:{lineno}: [{speaker}] のセリフが空です")
        events.append(Event(kind="segment", speaker=speaker, text=utterance))

    if not any(event.kind == "segment" for event in events):
        raise PodcastError(f"{path}: 読み上げるセリフが 1 つもありません")
    return events


def split_chunks(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    normalized = re.sub(r"\s+", " ", text).strip()
    if not normalized:
        return []
    if len(normalized) <= limit:
        return [normalized]

    chunks: list[str] = []
    remaining = normalized
    sentence_re = re.compile(r"[。！？!?]")
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = -1

        for match in sentence_re.finditer(window):
            if match.end() >= limit * 0.4:
                cut = match.end()
        # 英語の ". " も文末として使う
        period = window.rfind(". ")
        if period != -1 and period + 1 >= limit * 0.4 and period + 1 > cut:
            cut = period + 1

        if cut == -1:
            for ch in "、,;；":
                pos = window.rfind(ch)
                if pos + 1 >= limit * 0.4:
                    cut = max(cut, pos + 1)
        if cut == -1:
            cut = limit

        chunk = remaining[:cut].strip()
        if not chunk:
            cut = limit
            chunk = remaining[:cut].strip()
        chunks.append(chunk)
        remaining = remaining[cut:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def group_events(events: list[Event], chunk_limit: int = MAX_CHUNK_CHARS) -> list[Group]:
    groups: list[Group] = []
    pending_pause = 0.0
    previous_speaker: str | None = None

    for event in events:
        if event.kind == "heading":
            pending_pause = max(pending_pause, GAP_HEADING)
            continue
        if event.kind == "break":
            pending_pause = max(pending_pause, GAP_BREAK)
            continue

        chunks = split_chunks(event.text, chunk_limit)
        if not chunks:
            continue
        if not groups:
            gap_before = 0.0
        elif pending_pause > 0:
            gap_before = pending_pause
        elif event.speaker != previous_speaker:
            gap_before = GAP_SPEAKER_CHANGE
        else:
            gap_before = GAP_SAME_SPEAKER

        groups.append(Group(speaker=event.speaker, chunks=chunks, gap_before=gap_before))
        pending_pause = 0.0
        previous_speaker = event.speaker

    return groups


def build_jobs(groups: list[Group]) -> list[Job]:
    jobs: list[Job] = []
    for group in groups:
        for index, chunk in enumerate(group.chunks):
            gap_before = group.gap_before if index == 0 else GAP_CHUNK
            jobs.append(Job(speaker=group.speaker, text=chunk, gap_before=gap_before))
    return jobs


def list_voices() -> list[dict]:
    swift_script = SCRIPT_DIR / "list_voices.swift"
    if not swift_script.exists():
        raise PodcastError(f"音声一覧スクリプトが見つかりません: {swift_script}")
    try:
        proc = subprocess.run(
            ["swift", str(swift_script)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except FileNotFoundError:
        raise PodcastError("swift コマンドが見つかりません。Xcode Command Line Tools を入れてください。")
    except subprocess.TimeoutExpired:
        raise PodcastError("音声一覧の取得がタイムアウトしました。")
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise PodcastError(f"音声一覧の取得に失敗しました:\n{detail}")
    try:
        voices = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise PodcastError(f"音声一覧を JSON として読めませんでした: {exc}")
    if not isinstance(voices, list) or not voices:
        raise PodcastError("利用できる音声が見つかりませんでした。")
    return voices


def _voice_str(voice: dict, key: str) -> str:
    value = voice.get(key, "")
    return str(value) if value is not None else ""


def voice_rank(voice: dict) -> tuple:
    """小さいほど優先。プレミアム/ニューラル → 標準系 → レガシー系の順。"""
    identifier = _voice_str(voice, "identifier").lower()
    name = _voice_str(voice, "name").strip()
    return (
        -int(voice.get("quality", 0) or 0),
        0 if "gryphon" in identifier or ".natural." in identifier else 1,
        0 if ".eloquence." not in identifier else 1,
        0 if identifier.startswith("com.apple.voice.") or "gryphon" in identifier else 1,
        1 if "super-compact" in identifier else 0,
        0 if int(voice.get("traits", 0) or 0) == 0 else 1,
        name.casefold(),
        identifier,
    )


def resolve_voice(spec: str, voices: list[dict], role: str) -> dict:
    wanted = spec.strip().casefold()
    by_identifier = [v for v in voices if _voice_str(v, "identifier").casefold() == wanted]
    if by_identifier:
        return sorted(by_identifier, key=voice_rank)[0]
    by_name = [v for v in voices if _voice_str(v, "name").strip().casefold() == wanted]
    if by_name:
        return sorted(by_name, key=voice_rank)[0]
    raise PodcastError(
        f"--voice-{role.lower()} の声が見つかりません: {spec!r}。"
        "`swift scripts/list_voices.swift` で名前（例: 声1, Kyoko）を確認してください。"
    )


def usable_auto_voice(voice: dict) -> bool:
    name = _voice_str(voice, "name").strip()
    if not any(ch.isalnum() for ch in name):
        return False
    if int(voice.get("traits", 0) or 0) != 0:
        return False
    if ".eloquence." in _voice_str(voice, "identifier").lower():
        return False
    return True


def unique_by_name(voices: list[dict]) -> list[dict]:
    seen: set[str] = set()
    result: list[dict] = []
    for voice in voices:
        key = _voice_str(voice, "name").strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(voice)
    return result


def select_voices(
    voices: list[dict],
    language: str,
    voice_a_spec: str | None,
    voice_b_spec: str | None,
) -> tuple[dict, dict]:
    target = normalize_language(language)
    family = target.split("-")[0]

    def pool(exact_only: bool) -> list[dict]:
        result = []
        for voice in voices:
            lang = normalize_language(_voice_str(voice, "language"))
            if exact_only:
                if lang != target:
                    continue
            elif lang.split("-")[0] != family:
                continue
            if usable_auto_voice(voice):
                result.append(voice)
        return sorted(result, key=voice_rank)

    exact = unique_by_name(pool(exact_only=True))
    same_language = unique_by_name(pool(exact_only=False))
    if not exact and not same_language:
        raise PodcastError(
            f"言語 {language} に使える音声がありません。"
            "システム設定 > アクセシビリティ > 読み上げ内容 > システム音声 から音声を追加してください。"
        )

    if voice_a_spec:
        voice_a = resolve_voice(voice_a_spec, voices, "A")
    else:
        voice_a = (exact or same_language)[0]

    if voice_b_spec:
        voice_b = resolve_voice(voice_b_spec, voices, "B")
    else:
        a_name = _voice_str(voice_a, "name").strip().casefold()
        candidates = exact + same_language
        voice_b = next(
            (v for v in candidates if _voice_str(v, "name").strip().casefold() != a_name),
            voice_a,
        )
    return voice_a, voice_b


def synthesize_chunk(
    text: str,
    voice_name: str,
    rate: int,
    wav_path: Path,
    txt_path: Path,
) -> float:
    txt_path.write_text(text + "\n", encoding="utf-8")
    cmd = [
        "say",
        "-v",
        voice_name,
        "-r",
        str(rate),
        "--file-format=WAVE",
        f"--data-format=LEI16@{SAY_SAMPLE_RATE}",
        "-f",
        str(txt_path),
        "-o",
        str(wav_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise PodcastError("say コマンドが見つかりません（macOS 標準のコマンドです）。")
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise PodcastError(f"say が失敗しました（voice={voice_name!r}）: {detail}")

    if not wav_path.exists() or wav_path.stat().st_size <= 44:
        raise PodcastError(f"say の音声出力が空です（voice={voice_name!r}）。別の声を試してください。")

    try:
        with wave.open(str(wav_path), "rb") as wav:
            channels = wav.getnchannels()
            sampwidth = wav.getsampwidth()
            framerate = wav.getframerate()
            frames = wav.getnframes()
            data = wav.readframes(frames)
    except wave.Error as exc:
        raise PodcastError(f"say の出力 WAV を読めませんでした（voice={voice_name!r}）: {exc}")

    if channels != CHANNELS or sampwidth != SAMPWIDTH or framerate != SAY_SAMPLE_RATE:
        raise PodcastError(
            f"想定外の音声形式です（voice={voice_name!r}）: "
            f"{channels}ch / {sampwidth * 8}bit / {framerate}Hz"
        )
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples or max(abs(value) for value in samples) < 16:
        raise PodcastError(f"無音の音声が生成されました（voice={voice_name!r}）。別の声を試してください。")
    return frames / SAY_SAMPLE_RATE


def qwen3_unavailable_reason() -> str | None:
    """qwen3 が使えない理由。使えるなら None。"""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        return "Qwen3-TTS は Apple Silicon の Mac でだけ動きます"
    if shutil.which("uv") is None:
        return "uv が見つかりません（brew install uv で入れられます）"
    if not (QWEN3_DIR / "synth.py").exists() or not (QWEN3_DIR / "uv.lock").exists():
        return f"Qwen3-TTS のスクリプトが見つかりません: {QWEN3_DIR}"
    if not QWEN3_VOICES.exists():
        return f"Qwen3-TTS の参照音声が見つかりません: {QWEN3_VOICES}"
    return None


def resolve_engine(spec: str) -> str:
    reason = qwen3_unavailable_reason()
    if spec == "qwen3":
        if reason:
            raise PodcastError(f"--engine qwen3 は使えません: {reason}。--engine say を使ってください。")
        return "qwen3"
    if spec == "say":
        return "say"
    if reason:
        print(f"注意: {reason}。say で読み上げます。", file=sys.stderr)
        return "say"
    return "qwen3"


def qwen3_language(language: str) -> str:
    return QWEN3_LANGUAGES.get(normalize_language(language).split("-")[0], "auto")


def synthesize_qwen3(jobs: list[Job], language: str, work: Path) -> tuple[list[Path], int]:
    """Qwen3-TTS で全セリフを合成し、(WAV のリスト, サンプルレート) を返す。"""
    jobs_path = work / "jobs.json"
    jobs_path.write_text(
        json.dumps([{"speaker": j.speaker, "text": j.text} for j in jobs], ensure_ascii=False),
        encoding="utf-8",
    )
    seg_dir = work / "qwen3"
    env = dict(os.environ)
    env["UV_PROJECT_ENVIRONMENT"] = str(QWEN3_VENV)
    cmd = [
        "uv",
        "run",
        "--project",
        str(QWEN3_DIR),
        "--frozen",
        "--quiet",
        "--python",
        "3.12",
        "python",
        str(QWEN3_DIR / "synth.py"),
        "--jobs",
        str(jobs_path),
        "--voices",
        str(QWEN3_VOICES),
        "--out-dir",
        str(seg_dir),
        "--language",
        qwen3_language(language),
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, env=env)
    except FileNotFoundError:
        raise PodcastError("uv が見つかりません。--engine say を使ってください。")
    if proc.returncode != 0:
        raise PodcastError("Qwen3-TTS の合成に失敗しました（詳細は上の標準エラー出力）。")
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        sample_rate = int(result["sample_rate"])
    except (IndexError, ValueError, KeyError, TypeError):
        raise PodcastError(f"Qwen3-TTS の出力を読めませんでした: {proc.stdout.strip()[:200]!r}")
    paths = [seg_dir / f"seg_{i:04d}.wav" for i in range(1, len(jobs) + 1)]
    missing = [p.name for p in paths if not p.exists()]
    if missing:
        raise PodcastError(f"Qwen3-TTS の出力が足りません: {', '.join(missing[:5])}")
    return paths, sample_rate


def write_silence(wav: wave.Wave_write, seconds: float, sample_rate: int) -> None:
    if seconds <= 0:
        return
    frame_count = int(round(sample_rate * seconds))
    if frame_count > 0:
        wav.writeframes(b"\x00" * (frame_count * SAMPWIDTH * CHANNELS))


def append_wav(wav_path: Path, out: wave.Wave_write, sample_rate: int) -> int:
    with wave.open(str(wav_path), "rb") as source:
        if (
            source.getnchannels() != CHANNELS
            or source.getsampwidth() != SAMPWIDTH
            or source.getframerate() != sample_rate
        ):
            raise PodcastError(f"想定外の音声形式です: {wav_path.name}")
        frames = source.getnframes()
        while True:
            chunk = source.readframes(65536)
            if not chunk:
                break
            out.writeframes(chunk)
    return frames


def estimate_seconds(jobs: list[Job], language: str, rate: int, engine: str = "say") -> float:
    """合成せずに、台本の文字数と無音から再生時間を見積もる。"""
    lang = normalize_language(language)
    base = CHARS_PER_SEC_CJK if lang.startswith(CJK_LANG_PREFIXES) else CHARS_PER_SEC_OTHER
    if engine == "qwen3":
        chars_per_sec = base * QWEN3_SPEED_RATIO
    else:
        chars_per_sec = base * rate / DEFAULT_RATE
    chars = sum(len(job.text) for job in jobs)
    gaps = sum(job.gap_before for job in jobs)
    return chars / chars_per_sec + gaps


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}時間{minutes}分{secs}秒"
    return f"{minutes}分{secs}秒"


def encode_m4a(wav_path: Path, m4a_path: Path) -> None:
    if m4a_path.exists():
        m4a_path.unlink()
    cmd = [
        "afconvert",
        "-f",
        "m4af",
        "-d",
        "aac",
        "-c",
        str(CHANNELS),
        "-b",
        str(AAC_BITRATE),
        str(wav_path),
        str(m4a_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise PodcastError("afconvert コマンドが見つかりません（macOS 標準のコマンドです）。")
    if proc.returncode != 0 or not m4a_path.exists() or m4a_path.stat().st_size == 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise PodcastError(f"m4a への変換に失敗しました: {detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="台本 Markdown を音声合成で読み上げ、1 本の m4a ポッドキャストを作る。"
    )
    parser.add_argument("--script", required=True, type=Path, help="台本ファイル (.md)")
    parser.add_argument("--out", type=Path, help="出力する音声ファイル (.m4a)。--estimate 以外では必須")
    parser.add_argument("--language", default="ja-JP", help="言語 (既定: ja-JP)")
    parser.add_argument(
        "--engine",
        choices=ENGINES,
        default="auto",
        help="読み上げエンジン。auto は Apple Silicon で uv があれば qwen3、なければ say（既定: auto）",
    )
    parser.add_argument("--voice-a", help="say のみ: 話者 A の声（表示名か識別子）")
    parser.add_argument("--voice-b", help="say のみ: 話者 B の声（表示名か識別子）")
    parser.add_argument("--rate", type=int, help=f"say のみ: 読み上げ速度（既定: {DEFAULT_RATE}）")
    parser.add_argument(
        "--estimate",
        action="store_true",
        help="合成せずに台本の文字数と見積もり再生時間だけを表示する",
    )
    parser.add_argument("--keep-work", action="store_true", help="中間ファイルを作業ディレクトリに残す")
    parser.add_argument("--work-dir", type=Path, help="中間ファイルの出力先（指定すると削除しない）")
    args = parser.parse_args(argv)

    rate = args.rate if args.rate is not None else DEFAULT_RATE
    if not (80 <= rate <= 300):
        print("エラー: --rate は 80〜300 の範囲で指定してください。", file=sys.stderr)
        return 1
    script_path = args.script.expanduser().resolve()

    try:
        engine = resolve_engine(args.engine)
    except PodcastError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1
    if engine == "qwen3" and (args.rate is not None or args.voice_a or args.voice_b):
        print("注意: --rate / --voice-a / --voice-b は say 専用のため、qwen3 では無視します。", file=sys.stderr)
    chunk_limit = MAX_CHUNK_CHARS_QWEN3 if engine == "qwen3" else MAX_CHUNK_CHARS

    if args.estimate:
        try:
            groups = group_events(parse_script(script_path), chunk_limit)
            if not groups:
                raise PodcastError("読み上げるセリフがありません。")
            jobs = build_jobs(groups)
        except PodcastError as exc:
            print(f"エラー: {exc}", file=sys.stderr)
            return 1
        seconds = estimate_seconds(jobs, args.language, rate, engine)
        print(f"engine: {engine}")
        print(f"lines: {len(groups)}")
        print(f"chars: {sum(len(job.text) for job in jobs)}")
        print(f"estimated_seconds: {seconds:.0f}")
        print(f"estimated_label: 約{format_duration(seconds)}")
        return 0

    if args.out is None:
        print("エラー: --out を指定してください。", file=sys.stderr)
        return 1
    if args.out.suffix.lower() != ".m4a":
        print("エラー: --out の拡張子は .m4a にしてください。", file=sys.stderr)
        return 1
    out_path = args.out.expanduser().resolve()

    temp_work: Path | None = None
    keep_work = False
    try:
        events = parse_script(script_path)
        groups = group_events(events, chunk_limit)
        if not groups:
            raise PodcastError("読み上げるセリフがありません。")
        jobs = build_jobs(groups)
        print(
            f"台本: {len(groups)} セリフ / {sum(len(j.text) for j in jobs)} 文字 / エンジン: {engine}",
            file=sys.stderr,
        )

        if args.work_dir:
            work = args.work_dir.expanduser().resolve()
            work.mkdir(parents=True, exist_ok=True)
            keep_work = True
        else:
            temp_work = Path(tempfile.mkdtemp(prefix="document-podcast-"))
            work = temp_work
            keep_work = args.keep_work

        if engine == "qwen3":
            segment_paths, sample_rate = synthesize_qwen3(jobs, args.language, work)
            voices_label = "A=Qwen3-TTS 男性（進行役）, B=Qwen3-TTS 女性（聞き手）"
        else:
            voices = list_voices()
            voice_a, voice_b = select_voices(voices, args.language, args.voice_a, args.voice_b)
            names = {
                "A": _voice_str(voice_a, "name").strip(),
                "B": _voice_str(voice_b, "name").strip(),
            }
            voices_label = (
                f"A={names['A']} ({_voice_str(voice_a, 'language')}), "
                f"B={names['B']} ({_voice_str(voice_b, 'language')})"
            )
            print(f"声: {voices_label}", file=sys.stderr)
            sample_rate = SAY_SAMPLE_RATE
            segment_paths = []
            elapsed = 0.0
            for index, job in enumerate(jobs, 1):
                seg_wav = work / f"seg_{index:04d}.wav"
                seg_txt = work / f"seg_{index:04d}.txt"
                duration = synthesize_chunk(job.text, names[job.speaker], rate, seg_wav, seg_txt)
                seg_txt.unlink(missing_ok=True)
                segment_paths.append(seg_wav)
                elapsed += job.gap_before + duration
                print(
                    f"[{index}/{len(jobs)}] {job.speaker} ({names[job.speaker]}) {duration:.1f}秒 "
                    f"(累計 {format_duration(elapsed)})",
                    file=sys.stderr,
                    flush=True,
                )

        merged_path = work / "merged.wav"
        with wave.open(str(merged_path), "wb") as merged:
            merged.setnchannels(CHANNELS)
            merged.setsampwidth(SAMPWIDTH)
            merged.setframerate(sample_rate)
            for job, seg_wav in zip(jobs, segment_paths):
                write_silence(merged, job.gap_before, sample_rate)
                append_wav(seg_wav, merged, sample_rate)
            total_frames = merged.getnframes()

        total_duration = total_frames / sample_rate
        if total_duration <= 0:
            raise PodcastError("生成された音声の長さが 0 秒です。")

        encoded_path = work / "podcast.m4a"
        encode_m4a(merged_path, encoded_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(encoded_path, out_path)

        speaker_counts = {"A": 0, "B": 0}
        for group in groups:
            speaker_counts[group.speaker] += 1

        print(f"output: {out_path}")
        print(f"engine: {engine}")
        print(f"duration_seconds: {total_duration:.1f}")
        print(f"duration_label: {format_duration(total_duration)}")
        print(f"voices: {voices_label}")
        print(
            f"segments: {len(groups)} "
            f"(A: {speaker_counts['A']}, B: {speaker_counts['B']})"
        )
        return 0
    except PodcastError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1
    finally:
        if temp_work is not None:
            if keep_work:
                print(f"work_dir: {temp_work}", file=sys.stderr)
            else:
                shutil.rmtree(temp_work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
