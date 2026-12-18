"""
Spike of the speaker identification (PARTE2.md, section 15.2): runs the diarization of
production (gravai.speakers.diarization.diarize) on one WAV and measures

  - versions of torch/torchaudio/torchcodec/pyannote/speechbrain, all imported in one process;
  - the ECAPA encoder loads next to pyannote and its vector size (expected 192);
  - processing time and real-time factor (RTF = processing / audio);
  - peak RAM of the process (ru_maxrss);
  - DER against an RTTM (+ UEM), with collar 0 (AMI standard) and 0.25 s.

One model per run: the pipeline is cached per process. Results go to
experiments/results/speakers/spike/<model>__<wav>.json and are printed.

Examples (inside the GravAI image, see experiments/speakers/README.md):
  uv run --extra speakers python experiments/speakers/spike.py --model pyannote/speaker-diarization-community-1 \
      --wav tmp/ami/audio/ES2004b.Array1-01.16k.wav --rttm tmp/ami/rttm/test/ES2004b.rttm --uem tmp/ami/uem/test/ES2004b.uem
  uv run --extra speakers python experiments/speakers/spike.py --model pyannote/speaker-diarization-3.1 ...
  uv run --extra speakers python experiments/speakers/spike.py --wav tmp/ami/long_2h30.16k.wav    # RAM and time only
"""

import argparse
import json
import os
import platform
import sys
import time
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

RESULTS = os.path.join(os.path.dirname(__file__), "..", "results", "speakers", "spike")


def peak_ram_mb() -> float | None:
    """Peak RAM of this process. Linux reports ru_maxrss in KB; None where there is no resource module (Windows)."""
    try:
        import resource
    except ImportError:
        return None
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def versions() -> dict:
    import pyannote.audio
    import speechbrain
    import torch
    import torchaudio

    try:
        import torchcodec

        codec = torchcodec.__version__
    except Exception as exc:  # torchcodec is optional for the in-memory path
        codec = f"not importable: {exc.__class__.__name__}"
    return {
        "python": platform.python_version(),
        "torch": torch.__version__,
        "torchaudio": torchaudio.__version__,
        "torchcodec": codec,
        "pyannote.audio": pyannote.audio.__version__,
        "speechbrain": speechbrain.__version__,
        "threads": torch.get_num_threads(),
        "cpus": os.cpu_count(),
    }


def to_annotation(turns, uri: str):
    from pyannote.core import Annotation, Segment

    ann = Annotation(uri=uri)
    for i, t in enumerate(turns):
        ann[Segment(t.start, t.end), i] = t.label
    return ann


def read_uem(path: str):
    from pyannote.core import Segment, Timeline

    segments = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            fields = line.split()
            if len(fields) >= 4:
                segments.append(Segment(float(fields[2]), float(fields[3])))
    return Timeline(segments)


def der(turns, rttm: str, uem: str | None) -> dict:
    from pyannote.metrics.diarization import DiarizationErrorRate

    from gravai.speakers.diarization import read_rttm

    refs = read_rttm(rttm)
    uri, ref_turns = next(iter(refs.items()))
    reference, hypothesis = to_annotation(ref_turns, uri), to_annotation(turns, uri)
    uem_tl = read_uem(uem) if uem else None
    out = {"reference_speakers": len({t.label for t in ref_turns})}
    for collar in (0.0, 0.25):
        metric = DiarizationErrorRate(collar=collar, skip_overlap=False)
        detail = metric(reference, hypothesis, uem=uem_tl, detailed=True)
        total = detail["total"] or 1.0
        out[f"collar_{collar}"] = {
            "der": round(detail["diarization error rate"], 4),
            "false_alarm": round(detail["false alarm"] / total, 4),
            "missed": round(detail["missed detection"] / total, 4),
            "confusion": round(detail["confusion"] / total, 4),
        }
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default="pyannote/speaker-diarization-community-1")
    ap.add_argument("--wav", required=True)
    ap.add_argument("--rttm", help="reference RTTM: computes the DER")
    ap.add_argument("--uem", help="scored region of the reference (AMI UEM)")
    ap.add_argument("--min-speakers", type=int, default=1)
    ap.add_argument("--max-speakers", type=int, help="as production: people + 1 (AMI: 5)")
    ap.add_argument("--threads", type=int, help="torch threads (default SPEAKERS_THREADS, 4)")
    ap.add_argument("--skip-ecapa", action="store_true")
    args = ap.parse_args()

    # Read by SpeakerSettings inside get_pipeline(): set before the first call.
    os.environ["SPEAKERS_DIARIZATION_MODEL"] = args.model
    if args.threads:
        os.environ["SPEAKERS_THREADS"] = str(args.threads)

    from gravai.speakers import audio, diarization, embedding

    report: dict = {
        "model": args.model,
        "wav": os.path.basename(args.wav),
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    report["audio_hours"] = round(audio.wav_seconds(args.wav) / 3600, 3)
    report["versions"] = versions()
    print(json.dumps(report, indent=2), flush=True)

    if not args.skip_ecapa:
        t = time.perf_counter()
        enc = embedding.get_encoder()
        report["ecapa"] = {"dim": enc.dim, "load_s": round(time.perf_counter() - t, 1), "ram_mb_after": peak_ram_mb()}
        print("ECAPA:", report["ecapa"], flush=True)

    try:
        t = time.perf_counter()
        diarization.get_pipeline()
        report["pipeline_load_s"] = round(time.perf_counter() - t, 1)
        result = diarization.diarize(args.wav, min_speakers=args.min_speakers, max_speakers=args.max_speakers)
    except Exception as exc:
        report["error"] = f"{exc.__class__.__name__}: {exc}"
        report["traceback"] = traceback.format_exc()[-3000:]
        report["peak_ram_mb"] = peak_ram_mb()
        save(report, args)
        sys.exit(1)

    report.update(
        {
            "diarization_s": result.seconds,
            "rtf": round(result.seconds / max(result.audio_seconds, 1e-9), 4),
            "speakers_found": len(result.labels),
            "turns": len(result.turns),
            "kwargs": result.extra.get("kwargs"),
            "peak_ram_mb": peak_ram_mb(),
        }
    )
    if args.rttm:
        report["der"] = der(result.turns, args.rttm, args.uem)
    save(report, args)

    os.makedirs(RESULTS, exist_ok=True)
    rttm_out = os.path.join(RESULTS, f"{slug(args)}.rttm")
    diarization.write_rttm(result, rttm_out, uri=os.path.basename(args.wav).split(".")[0])


def slug(args) -> str:
    return f"{args.model.split('/')[-1]}__{os.path.basename(args.wav).rsplit('.', 2)[0]}"


def save(report: dict, args) -> None:
    os.makedirs(RESULTS, exist_ok=True)
    path = os.path.join(RESULTS, f"{slug(args)}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    shown = {k: v for k, v in report.items() if k not in ("versions", "traceback")}
    print(json.dumps(shown, indent=2, ensure_ascii=False))
    print(f"-> {os.path.normpath(path)}")


if __name__ == "__main__":
    main()
