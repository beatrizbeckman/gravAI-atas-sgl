"""
Diarization of the AMI evaluation meetings (PARTE2.md, sections 11.1 and 11.3), with the
production code (gravai.speakers.diarization.diarize), one pipeline load for all meetings.

Per meeting, in <results>/<model>/<audio>/<set>/:
  <meeting>.rttm        turns with overlap (speaker_diarization): what the DER scores
  <meeting>.excl.rttm   one speaker per instant (exclusive): what the identification and the minutes use
  <meeting>.json        time, RTF, speakers found, peak RAM, DER (collar 0 and 0.25) with the UEM

A meeting whose JSON already exists is skipped, so a run that stops (SSH, restart,
OOM) continues where it was. At the end (and with --summary-only) the totals of each
set are written to summary.json: the DER of the whole set is accumulated over the
meetings (total errors / total speech), as pyannote.metrics does, not the mean of
the meetings.

As in production, max_speakers = people in the meeting + 1 (here: speakers of the
reference + 1) and min_speakers = 1.

Sets (lists of BUTSpeechFIT/AMI-diarization-setup, prepared by prepare_ami.py):
  test  16 meetings: ES2004, TS3003, IS1009, EN2002 (a-d)
  dev   the plan uses 12 of them: ES2011, IS1008, TS3004 (a-d); --dev-series changes it

Example (inside the GravAI image, see experiments/speakers/README.md):
  uv run --extra speakers python experiments/speakers/run_diarization.py --sets test dev
"""

import argparse
import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))
sys.path.insert(0, HERE)

from spike import peak_ram_mb, read_uem, to_annotation, versions  # noqa: E402

RESULTS = os.path.join(HERE, "..", "results", "speakers", "ami")
STREAM = {"sdm": "Array1-01", "ihm": "Mix-Headset"}
DEV_SERIES = ["ES2011", "IS1008", "TS3004"]
COLLARS = (0.0, 0.25)


def meetings_of(ami: str, split: str, dev_series: list[str]) -> list[str]:
    with open(os.path.join(ami, "lists", f"{split}.meetings.txt"), encoding="utf-8") as f:
        meetings = [line.strip() for line in f if line.strip()]
    if split == "dev":
        meetings = [m for m in meetings if m[:6] in dev_series]
    return meetings


def reference(ami: str, split: str, meeting: str):
    from gravai.speakers.diarization import read_rttm

    turns = next(iter(read_rttm(os.path.join(ami, "rttm", split, f"{meeting}.rttm")).values()))
    uem = read_uem(os.path.join(ami, "uem", split, f"{meeting}.uem"))
    return turns, uem


def der_detail(ref_turns, hyp_turns, uem, uri: str, collar: float) -> dict:
    """Seconds of each error and of reference speech: summable over meetings."""
    from pyannote.metrics.diarization import DiarizationErrorRate

    metric = DiarizationErrorRate(collar=collar, skip_overlap=False)
    d = metric(to_annotation(ref_turns, uri), to_annotation(hyp_turns, uri), uem=uem, detailed=True)
    return {
        "total": round(d["total"], 3),
        "false_alarm": round(d["false alarm"], 3),
        "missed": round(d["missed detection"], 3),
        "confusion": round(d["confusion"], 3),
    }


def rates(detail: dict) -> dict:
    total = detail["total"] or 1.0
    fa, miss, conf = (detail[k] / total for k in ("false_alarm", "missed", "confusion"))
    return {
        "der": round(fa + miss + conf, 4),
        "false_alarm": round(fa, 4),
        "missed": round(miss, 4),
        "confusion": round(conf, 4),
    }


def run_meeting(ami: str, split: str, meeting: str, kind: str, out: str) -> dict:
    from gravai.speakers import diarization

    wav = os.path.join(ami, "audio", f"{meeting}.{STREAM[kind]}.16k.wav")
    if not os.path.isfile(wav):
        raise FileNotFoundError(f"{wav} (run prepare_ami.py --sets {split} --audio {kind})")
    ref_turns, uem = reference(ami, split, meeting)
    n_ref = len({t.label for t in ref_turns})

    result = diarization.diarize(wav, min_speakers=1, max_speakers=n_ref + 1)
    diarization.write_rttm(result, os.path.join(out, f"{meeting}.rttm"), uri=meeting)
    diarization.write_rttm(result, os.path.join(out, f"{meeting}.excl.rttm"), uri=meeting, exclusive=True)

    report = {
        "meeting": meeting,
        "set": split,
        "audio": kind,
        "model": result.model,
        "audio_s": round(result.audio_seconds, 1),
        "diarization_s": round(result.seconds, 1),
        "rtf": round(result.seconds / max(result.audio_seconds, 1e-9), 4),
        "reference_speakers": n_ref,
        "speakers_found": len(result.labels),
        "turns": len(result.turns),
        "kwargs": result.extra.get("kwargs"),
        "peak_ram_mb": peak_ram_mb(),
        "der_seconds": {},
        "der": {},
    }
    for collar in COLLARS:
        detail = der_detail(ref_turns, result.turns, uem, meeting, collar)
        report["der_seconds"][f"collar_{collar}"] = detail
        report["der"][f"collar_{collar}"] = rates(detail)
    return report


def summarize(out_root: str, split: str, meetings: list[str]) -> dict:
    rows, missing = [], []
    for m in meetings:
        path = os.path.join(out_root, split, f"{m}.json")
        if not os.path.isfile(path):
            missing.append(m)
            continue
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        if "error" in r:
            missing.append(m)
            continue
        rows.append(r)
    summary: dict = {"set": split, "meetings": len(rows), "missing": missing}
    if not rows:
        return summary
    for collar in COLLARS:
        key = f"collar_{collar}"
        acc = {k: sum(r["der_seconds"][key][k] for r in rows) for k in ("total", "false_alarm", "missed", "confusion")}
        summary[key] = rates(acc)
    audio_s = sum(r["audio_s"] for r in rows)
    diar_s = sum(r["diarization_s"] for r in rows)
    summary.update(
        {
            "audio_hours": round(audio_s / 3600, 2),
            "diarization_hours": round(diar_s / 3600, 2),
            "rtf": round(diar_s / audio_s, 4),
            "peak_ram_mb": max((r["peak_ram_mb"] or 0) for r in rows) or None,
            "speakers_found_vs_reference": {r["meeting"]: [r["speakers_found"], r["reference_speakers"]] for r in rows},
            "per_meeting_der_collar_0": {r["meeting"]: r["der"]["collar_0.0"]["der"] for r in rows},
        }
    )
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sets", nargs="+", default=["test", "dev"], choices=["test", "dev"])
    ap.add_argument("--audio", default="sdm", choices=list(STREAM))
    ap.add_argument("--model", default="pyannote/speaker-diarization-community-1")
    ap.add_argument("--meetings", nargs="*", help="only these meetings")
    ap.add_argument("--dev-series", nargs="+", default=DEV_SERIES)
    ap.add_argument("--ami", default="tmp/ami", help="folder made by prepare_ami.py")
    ap.add_argument("--threads", type=int, help="torch threads (default SPEAKERS_THREADS)")
    ap.add_argument("--redo", action="store_true", help="diarize again meetings that already have a JSON")
    ap.add_argument("--summary-only", action="store_true")
    args = ap.parse_args()

    os.environ["SPEAKERS_DIARIZATION_MODEL"] = args.model
    if args.threads:
        os.environ["SPEAKERS_THREADS"] = str(args.threads)
    out_root = os.path.normpath(os.path.join(RESULTS, args.model.split("/")[-1], args.audio))

    plan = {s: meetings_of(args.ami, s, args.dev_series) for s in args.sets}
    if args.meetings:
        plan = {s: [m for m in ms if m in args.meetings] for s, ms in plan.items()}

    if not args.summary_only:
        print(json.dumps({"model": args.model, "audio": args.audio, "versions": versions(), "plan": plan}, indent=2))
        started = time.time()
        for split, meetings in plan.items():
            out = os.path.join(out_root, split)
            os.makedirs(out, exist_ok=True)
            for i, m in enumerate(meetings, 1):
                path = os.path.join(out, f"{m}.json")
                if os.path.isfile(path) and not args.redo:
                    with open(path, encoding="utf-8") as f:
                        if "error" not in json.load(f):
                            print(f"[{split} {i}/{len(meetings)}] {m}: already done", flush=True)
                            continue
                print(f"[{split} {i}/{len(meetings)}] {m}: diarizing... ({time.strftime('%H:%M:%S')})", flush=True)
                try:
                    report = run_meeting(args.ami, split, m, args.audio, out)
                    d = report["der"]["collar_0.0"]
                    print(
                        f"    DER {d['der']:.1%} (FA {d['false_alarm']:.1%} miss {d['missed']:.1%} "
                        f"conf {d['confusion']:.1%}), {report['speakers_found']}/{report['reference_speakers']} "
                        f"speakers, RTF {report['rtf']:.2f}, {report['diarization_s'] / 60:.1f} min",
                        flush=True,
                    )
                except Exception as exc:  # one bad meeting must not stop the night run
                    report = {"meeting": m, "error": f"{exc.__class__.__name__}: {exc}"}
                    report["traceback"] = traceback.format_exc()[-3000:]
                    print(f"    ERROR {report['error']}", flush=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(report, f, indent=2, ensure_ascii=False)
        print(f"total {(time.time() - started) / 3600:.2f} h", flush=True)

    summaries = {s: summarize(out_root, s, ms) for s, ms in plan.items()}
    with open(os.path.join(out_root, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summaries, f, indent=2, ensure_ascii=False)
    for s, summ in summaries.items():
        line = {k: summ.get(k) for k in ("meetings", "missing", "collar_0.0", "collar_0.25", "rtf", "peak_ram_mb")}
        print(f"SUMMARY {s}: {json.dumps(line, ensure_ascii=False)}", flush=True)
    print(f"-> {os.path.join(out_root, 'summary.json')}")


if __name__ == "__main__":
    main()
