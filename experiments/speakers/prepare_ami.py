"""
Prepares the AMI corpus for the speaker experiments (PARTE2.md, sections 4.3 and 15.2).

Annotations: meeting lists, RTTM (only_words) and UEM of the standard setup of
BUTSpeechFIT/AMI-diarization-setup (the one pyannote reports its DER on).

Audio, 16 kHz mono WAV in <out>/audio/<meeting>.<Array1-01|Mix-Headset>.16k.wav:
  --source hf      (default) diarizers-community/ami on Hugging Face (parquet, already 16 kHz).
                   Its rows have no meeting name, so each row is matched to a meeting of the split
                   by the set of speakers and the duration (UEM end).
  --source mirror  the Edinburgh mirror (was answering 503 on 16-17/12/2026).

--concat joins meetings one after the other into one long WAV, to measure RAM and
time of a 2-3 h meeting (spike).

Examples (inside the GravAI image, see experiments/speakers/README.md):
  uv run --extra speakers --with pyarrow python experiments/speakers/prepare_ami.py --sets test --audio sdm
  uv run --extra speakers python experiments/speakers/prepare_ami.py --concat ES2004a ES2004b ES2004c ES2004d \
      TS3003a TS3003b --audio sdm --concat-out tmp/ami/long_2h30.16k.wav
"""

import argparse
import io
import os
import sys
import urllib.request
import wave

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from gravai.speakers import audio

BUT = "https://raw.githubusercontent.com/BUTSpeechFIT/AMI-diarization-setup/main"
MIRROR = "https://groups.inf.ed.ac.uk/ami/AMICorpusMirror/amicorpus/{m}/audio/{m}.{stream}.wav"
HF_REPO = "diarizers-community/ami"
STREAM = {"sdm": "Array1-01", "ihm": "Mix-Headset"}  # single distant microphone / headsets mixed
HF_SPLIT = {"train": "train", "dev": "validation", "test": "test"}
MAX_DURATION_GAP_S = 5.0  # audio length vs UEM end: above this the match is not trusted


def fetch(url: str, dst: str) -> str:
    if os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return dst
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".part"
    with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    os.replace(tmp, dst)
    return dst


def wav_path(out: str, meeting: str, kind: str) -> str:
    return os.path.join(out, "audio", f"{meeting}.{STREAM[kind]}.16k.wav")


# ------------------------------------------------------------------ annotations


def annotations(out: str, split: str) -> list[str]:
    """Downloads the list, the RTTMs and the UEMs of a split; returns its meetings."""
    lst = fetch(f"{BUT}/lists/{split}.meetings.txt", os.path.join(out, "lists", f"{split}.meetings.txt"))
    with open(lst, encoding="utf-8") as f:
        meetings = [line.strip() for line in f if line.strip()]
    for m in meetings:
        fetch(f"{BUT}/only_words/rttms/{split}/{m}.rttm", os.path.join(out, "rttm", split, f"{m}.rttm"))
        fetch(f"{BUT}/uems/{split}/{m}.uem", os.path.join(out, "uem", split, f"{m}.uem"))
    print(f"{split}: {len(meetings)} meetings, RTTM and UEM in {out}/rttm/{split} and {out}/uem/{split}")
    return meetings


def meeting_info(out: str, split: str, meeting: str) -> tuple[frozenset, float]:
    """Speakers of the reference and end of the scored region (UEM)."""
    speakers = set()
    with open(os.path.join(out, "rttm", split, f"{meeting}.rttm"), encoding="utf-8") as f:
        for line in f:
            fields = line.split()
            if len(fields) >= 8 and fields[0] == "SPEAKER":
                speakers.add(fields[7])
    with open(os.path.join(out, "uem", split, f"{meeting}.uem"), encoding="utf-8") as f:
        end = max(float(line.split()[3]) for line in f if line.strip())
    return frozenset(speakers), end


def match_meeting(
    speakers: set, seconds: float, path: str, candidates: dict[str, tuple[frozenset, float]]
) -> tuple[str | None, float]:
    """
    The meeting a HF row is: by name in the audio path when there is one; otherwise among the
    meetings with the same speakers (a series a-d shares them) the one whose UEM end is closest.
    Returns (meeting or None, gap in seconds).
    """
    for m, (_, end) in candidates.items():
        if m in (path or ""):
            return m, abs(seconds - end)
    same = [(abs(seconds - end), m) for m, (spk, end) in candidates.items() if spk == frozenset(speakers)]
    if not same:
        # the HF labels may differ slightly from only_words (vocal sounds): fall back to the most shared speakers
        best = max(len(spk & set(speakers)) for spk, _ in candidates.values())
        same = [(abs(seconds - end), m) for m, (spk, end) in candidates.items() if len(spk & set(speakers)) == best]
    gap, m = min(same)
    return (m if gap <= MAX_DURATION_GAP_S else None), gap


# ------------------------------------------------------------------ audio


def write_wav16k(samples, rate: int, dst: str) -> None:
    import numpy as np

    x = np.asarray(samples, dtype=np.float32)
    if x.ndim == 2:  # (frames, channels)
        x = x.mean(axis=1)
    if rate != audio.SAMPLE_RATE:
        raise ValueError(f"expected {audio.SAMPLE_RATE} Hz in the HF dataset, got {rate}")
    pcm = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".part"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(audio.SAMPLE_RATE)
        w.writeframes(pcm)
    os.replace(tmp, dst)


def audio_hf(out: str, split: str, kind: str, wanted: list[str]) -> None:
    try:
        import pyarrow.parquet as pq
    except ImportError:
        sys.exit("pyarrow is needed for --source hf: run with `uv run --extra speakers --with pyarrow ...`")
    import soundfile as sf
    from huggingface_hub import hf_hub_download, list_repo_files

    todo = {m for m in wanted if not os.path.isfile(wav_path(out, m, kind))}
    if not todo:
        print(f"{split}/{kind}: audio already prepared")
        return
    candidates = {m: meeting_info(out, split, m) for m in annotations_meetings(out, split)}
    prefix = f"{kind}/{HF_SPLIT[split]}-"
    files = sorted(f for f in list_repo_files(HF_REPO, repo_type="dataset") if f.startswith(prefix))
    if not files:
        sys.exit(f"no parquet files {prefix}* in {HF_REPO}")
    seen = set()
    for name in files:
        print(f"downloading {name} (cached in HF_HOME after the first time)...", flush=True)
        local = hf_hub_download(HF_REPO, name, repo_type="dataset")
        for batch in pq.ParquetFile(local).iter_batches(batch_size=1, columns=["audio", "speakers"]):
            row = batch.to_pylist()[0]
            data, rate = sf.read(io.BytesIO(row["audio"]["bytes"]), dtype="float32")
            seconds = len(data) / rate
            meeting, gap = match_meeting(set(row["speakers"]), seconds, row["audio"].get("path") or "", candidates)
            if meeting is None:
                print(f"  ! row of {seconds:.0f} s with speakers {sorted(set(row['speakers']))} matched no meeting")
                continue
            if meeting in seen:
                print(f"  ! {meeting} matched twice (gap {gap:.1f} s): check the matching")
            seen.add(meeting)
            if meeting in todo:
                write_wav16k(data, rate, wav_path(out, meeting, kind))
                print(f"  {meeting}: {seconds / 60:.1f} min (UEM gap {gap:.2f} s) -> {wav_path(out, meeting, kind)}")
    missing = sorted(m for m in todo if not os.path.isfile(wav_path(out, m, kind)))
    if missing:
        sys.exit(f"not found in {HF_REPO} {kind}/{HF_SPLIT[split]}: {', '.join(missing)}")


def annotations_meetings(out: str, split: str) -> list[str]:
    with open(os.path.join(out, "lists", f"{split}.meetings.txt"), encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def audio_mirror(out: str, kind: str, wanted: list[str]) -> None:
    for m in wanted:
        dst = wav_path(out, m, kind)
        if os.path.isfile(dst):
            continue
        raw = fetch(MIRROR.format(m=m, stream=STREAM[kind]), os.path.join(out, "raw", f"{m}.{STREAM[kind]}.wav"))
        audio.to_wav16k_mono(raw, dst)
        audio.remove_file(raw)
        print(f"  {m}: {audio.wav_seconds(dst) / 60:.1f} min -> {dst}")


# ------------------------------------------------------------------ main


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sets", nargs="+", default=["test"], choices=["train", "dev", "test"])
    ap.add_argument("--audio", nargs="+", default=["sdm"], choices=list(STREAM))
    ap.add_argument("--source", default="hf", choices=["hf", "mirror"])
    ap.add_argument("--meetings", nargs="*", help="only these meetings (default: the whole set)")
    ap.add_argument("--out", default="tmp/ami")
    ap.add_argument("--concat", nargs="*", help="meetings to join into one long WAV (already prepared)")
    ap.add_argument("--concat-out", default="tmp/ami/long.16k.wav")
    args = ap.parse_args()

    if args.concat:
        kind = args.audio[0]
        paths = [wav_path(args.out, m, kind) for m in args.concat]
        missing = [p for p in paths if not os.path.isfile(p)]
        if missing:
            sys.exit(f"prepare these first: {', '.join(missing)}")
        audio.concat_audio(paths, args.concat_out)
        print(f"{args.concat_out}: {audio.wav_seconds(args.concat_out) / 3600:.2f} h from {len(paths)} meetings")
        return

    for split in args.sets:
        meetings = annotations(args.out, split)
        wanted = [m for m in meetings if not args.meetings or m in args.meetings]
        for kind in args.audio:
            print(f"{split}/{kind}: {len(wanted)} meetings, source {args.source}")
            if args.source == "hf":
                audio_hf(args.out, split, kind, wanted)
            else:
                audio_mirror(args.out, kind, wanted)


if __name__ == "__main__":
    main()
