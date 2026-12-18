"""
Speaker identification on AMI (PARTE2.md, sections 11.1, 11.3, 11.4 and 11.6), on top of the
diarization saved by run_diarization.py (it never runs pyannote again).

Steps (`all` runs them in order; each one reuses what the previous saved):

  embed      enrollment and cluster vectors with the production ECAPA (gravai.speakers.embedding):
             - enrollment, as in the SGL: from meeting "a" of each series, for each speaker,
               3 samples of up to 30 s taken from the three thirds of the meeting, made of the
               speaker's turns of 2 s or more with nobody else talking (oracle, from the
               reference RTTM); each sample trimmed of silence and embedded as production
               does with an uploaded sample; the person's vector is their mean;
             - clusters of meetings b, c and d: cluster_embeddings() of production on the
               exclusive diarization (one speaker per instant).
  calibrate  dev only: sweeps tau and keeps the one with the fewest wrong names while at most
             20% of the speech of enrolled people stays "Não identificado"; also the EER of the
             cluster x enrollment scores. -> threshold.json
  evaluate   test only, with the tau of threshold.json:
             B0   today's GravAI: everything under one name (the person who speaks the most:
                  the best case for B0)
             B0'  diarization without enrollment: anonymous labels, no name ever matches
             B1   oracle: each cluster gets the person it overlaps most: the best any naming
                  of this diarization can do
             B2   diarization + enrollment + identify() of production (tau, margin, merge)
             V4   B2 with one enrolled person removed per meeting: their speech should come
                  out as "Não identificado" (correct rejection)
             -> results.json and table.md

Measures, inside the UEM:
  IER  pyannote.metrics IdentificationErrorRate (collar 0, overlap counted), names must match;
       people without enrollment and every "Não identificado" are the label UNKNOWN, so
       rejecting a person without enrollment counts as right.
  Time split, over the instants where exactly one person speaks: % with the right name,
       a wrong name, "Não identificado", or no speaker at all (missed by the diarization).

Example (inside the GravAI image, after run_diarization.py; see experiments/speakers/README.md):
  uv run --extra speakers python experiments/speakers/identify_ami.py all
"""

import argparse
import json
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))
sys.path.insert(0, HERE)

from run_diarization import DEV_SERIES, RESULTS, STREAM, meetings_of  # noqa: E402
from spike import read_uem, to_annotation  # noqa: E402

UNKNOWN = "UNKNOWN"
FRAME_S = 0.01
SAMPLES_PER_PERSON = 3
SAMPLE_S = 30.0
MIN_PIECE_S = 2.0
MIN_SAMPLE_S = 10.0  # as SPEAKERS_MIN_SAMPLE_S: a shorter sample is not enrolled
TAU_GRID = [round(0.01 * i, 2) for i in range(0, 96)]
MAX_UNKNOWN_ENROLLED = 0.20


# ------------------------------------------------------------------ paths and files


class Paths:
    def __init__(self, ami: str, model: str, kind: str):
        self.ami = ami
        self.kind = kind
        self.diar = os.path.normpath(os.path.join(RESULTS, model.split("/")[-1], kind))
        self.out = os.path.join(self.diar, "ident")

    def wav(self, meeting: str) -> str:
        return os.path.join(self.ami, "audio", f"{meeting}.{STREAM[self.kind]}.16k.wav")

    def ref_rttm(self, split: str, meeting: str) -> str:
        return os.path.join(self.ami, "rttm", split, f"{meeting}.rttm")

    def uem(self, split: str, meeting: str) -> str:
        return os.path.join(self.ami, "uem", split, f"{meeting}.uem")

    def excl_rttm(self, split: str, meeting: str) -> str:
        return os.path.join(self.diar, split, f"{meeting}.excl.rttm")

    def enroll(self, series: str) -> str:
        return os.path.join(self.out, "enroll", f"{series}.json")

    def clusters(self, meeting: str) -> str:
        return os.path.join(self.out, "clusters", f"{meeting}.json")


def read_turns(path: str):
    from gravai.speakers.diarization import read_rttm

    by_uri = read_rttm(path)
    return next(iter(by_uri.values())) if by_uri else []


def load_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(obj, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def series_plan(ami: str, split: str, dev_series: list[str]) -> dict[str, list[str]]:
    """series -> its meetings (a first), for the series whose meeting "a" is in the set."""
    plan: dict[str, list[str]] = {}
    for m in meetings_of(ami, split, dev_series):
        plan.setdefault(m[:6], []).append(m)
    return {s: sorted(ms) for s, ms in plan.items() if any(m.endswith("a") for m in ms)}


# ------------------------------------------------------------------ embed


def solo_pieces(turns, min_s: float = MIN_PIECE_S) -> dict[str, list[tuple[float, float]]]:
    """For each speaker, the parts of their turns where nobody else speaks, of at least min_s."""
    pieces: dict[str, list[tuple[float, float]]] = {}
    for t in turns:
        others = sorted((o.start, o.end) for o in turns if o.label != t.label and o.end > t.start and o.start < t.end)
        cur = t.start
        free = []
        for s, e in others:
            if s > cur:
                free.append((cur, min(s, t.end)))
            cur = max(cur, e)
            if cur >= t.end:
                break
        if cur < t.end:
            free.append((cur, t.end))
        pieces.setdefault(t.label, []).extend((s, e) for s, e in free if e - s >= min_s)
    return {k: sorted(v) for k, v in pieces.items()}


def enrollment_samples(turns, end: float) -> dict[str, list[list[tuple[float, float]]]]:
    """speaker -> up to 3 samples (lists of segments), each from one third of the meeting, up to SAMPLE_S."""
    out: dict[str, list[list[tuple[float, float]]]] = {}
    thirds = [(end * i / 3, end * (i + 1) / 3) for i in range(SAMPLES_PER_PERSON)]
    for speaker, pieces in solo_pieces(turns).items():
        samples = []
        for a, b in thirds:
            sample, total = [], 0.0
            for s, e in pieces:
                s, e = max(s, a), min(e, b)
                if e - s < MIN_PIECE_S:
                    continue
                take = min(e - s, SAMPLE_S - total)
                sample.append((s, s + take))
                total += take
                if total >= SAMPLE_S:
                    break
            if total >= MIN_SAMPLE_S:
                samples.append(sample)
        out[speaker] = samples
    return out


def embed_series(paths: Paths, split: str, series: str, meetings: list[str], encoder, load_wave) -> None:
    import numpy as np

    from gravai.speakers import audio
    from gravai.speakers.diarization import DiarizationResult, labels_in_order
    from gravai.speakers.embedding import mean_embedding, normalize
    from gravai.speakers.identification import cluster_embeddings

    first = meetings[0]
    if not os.path.isfile(paths.enroll(series)):
        turns = read_turns(paths.ref_rttm(split, first))
        end = max(seg.end for seg in read_uem(paths.uem(split, first)))
        wave = load_wave(paths.wav(first))
        people = {}
        for speaker, samples in enrollment_samples(turns, end).items():
            vectors, seconds = [], []
            for sample in samples:
                clip = np.concatenate([np.asarray(audio.crop(wave, s, e), dtype=np.float32) for s, e in sample])
                voice = audio.trim_silence(clip)
                if len(voice) == 0:
                    continue
                vectors.append(normalize(encoder.embed(voice)))
                seconds.append(round(len(voice) / audio.SAMPLE_RATE, 1))
            if vectors:
                people[speaker] = {"vector": mean_embedding(vectors), "samples": len(vectors), "seconds": seconds}
        save_json({"series": series, "from": first, "people": people}, paths.enroll(series))
        print(f"  {series}: enrolled {sorted(people)} from {first}", flush=True)

    for m in meetings[1:]:
        if os.path.isfile(paths.clusters(m)):
            continue
        excl = read_turns(paths.excl_rttm(split, m))
        if not excl:
            print(f"  {m}: no diarization ({paths.excl_rttm(split, m)}), skipped", flush=True)
            continue
        result = DiarizationResult(turns=excl, exclusive=excl, labels=labels_in_order(excl), model="")
        t = time.perf_counter()
        clusters = cluster_embeddings(load_wave(paths.wav(m)), result, encoder)
        save_json(
            {
                "meeting": m,
                "clusters": {
                    label: {"vector": None if v is None else list(v), "seconds": round(s, 2)}
                    for label, (v, s) in clusters.items()
                },
            },
            paths.clusters(m),
        )
        print(f"  {m}: {len(clusters)} clusters embedded in {time.perf_counter() - t:.0f} s", flush=True)


def step_embed(paths: Paths, sets: list[str], dev_series: list[str], encoder=None, load_wave=None) -> None:
    from gravai.speakers import audio, embedding

    encoder = encoder or embedding.get_encoder()
    load_wave = load_wave or audio.load_wave
    for split in sets:
        for series, meetings in series_plan(paths.ami, split, dev_series).items():
            print(f"[embed {split}] {series}: {' '.join(meetings)}", flush=True)
            embed_series(paths, split, series, meetings, encoder, load_wave)


# ------------------------------------------------------------------ scoring


class Meeting:
    """Reference and diarization of one test meeting on a 10 ms grid, with the cluster vectors."""

    def __init__(self, paths: Paths, split: str, meeting: str):
        import numpy as np

        self.name = meeting
        self.ref_turns = read_turns(paths.ref_rttm(split, meeting))
        self.uem = read_uem(paths.uem(split, meeting))
        self.excl = read_turns(paths.excl_rttm(split, meeting))
        data = load_json(paths.clusters(meeting))["clusters"]
        self.cluster_labels = list(data)
        self.clusters = {k: (v["vector"], v["seconds"]) for k, v in data.items()}

        end = max(seg.end for seg in self.uem)
        n = math.ceil(end / FRAME_S)
        in_uem = np.zeros(n, dtype=bool)
        for seg in self.uem:
            in_uem[int(seg.start / FRAME_S) : int(seg.end / FRAME_S)] = True
        self.ref_labels = sorted({t.label for t in self.ref_turns})
        count = np.zeros(n, dtype=np.int16)
        who = np.full(n, -1, dtype=np.int16)
        for t in self.ref_turns:
            a, b = int(t.start / FRAME_S), min(n, int(t.end / FRAME_S))
            count[a:b] += 1
            who[a:b] = self.ref_labels.index(t.label)
        hyp = np.full(n, -1, dtype=np.int16)
        for t in self.excl:
            if t.label in self.cluster_labels:
                hyp[int(t.start / FRAME_S) : min(n, int(t.end / FRAME_S))] = self.cluster_labels.index(t.label)
        solo = in_uem & (count == 1)
        # contingency[h + 1][r]: single-speaker frames of reference r under cluster h (h = -1: no speaker)
        self.contingency = np.zeros((len(self.cluster_labels) + 1, len(self.ref_labels)), dtype=np.int64)
        np.add.at(self.contingency, (hyp[solo] + 1, who[solo]), 1)
        self.overlap_frames = int((in_uem & (count > 1)).sum())
        totals = self.contingency.sum(axis=0)
        self.top_speaker = self.ref_labels[int(totals.argmax())]

    def majority(self, label: str) -> str | None:
        """Reference speaker a cluster overlaps most (single-speaker frames)."""
        row = self.contingency[self.cluster_labels.index(label) + 1]
        return self.ref_labels[int(row.argmax())] if row.sum() else None


def split_time(m: Meeting, naming: dict[str, str | None], enrolled: set[str]) -> dict:
    """
    Frames of single-speaker reference speech by outcome. naming: cluster -> name, or None for
    "Não identificado"; clusters missing from it count as unnamed.
    """
    out = dict.fromkeys(("right", "wrong", "unknown", "missed", "rej_right", "rej_wrong", "rej_missed"), 0)
    for r, ref in enumerate(m.ref_labels):
        col = m.contingency[:, r]
        if ref in enrolled:
            out["missed"] += int(col[0])
        else:
            out["rej_missed"] += int(col[0])
        for h, label in enumerate(m.cluster_labels):
            frames = int(col[h + 1])
            if not frames:
                continue
            name = naming.get(label)
            if ref in enrolled:
                key = "unknown" if name is None else ("right" if name == ref else "wrong")
            else:
                key = "rej_right" if name is None else "rej_wrong"
            out[key] += frames
    return out


def ier(m: Meeting, naming: dict[str, str | None], enrolled: set[str]) -> dict:
    """IER inside the UEM (collar 0, overlap counted), in seconds, summable over meetings."""
    from pyannote.metrics.identification import IdentificationErrorRate

    from gravai.speakers.diarization import Turn

    ref = [Turn(t.start, t.end, t.label if t.label in enrolled else UNKNOWN) for t in m.ref_turns]
    hyp = [Turn(t.start, t.end, naming.get(t.label) or UNKNOWN) for t in m.excl]
    metric = IdentificationErrorRate(collar=0.0, skip_overlap=False)
    d = metric(to_annotation(ref, m.name), to_annotation(hyp, m.name), uem=m.uem, detailed=True)
    return {
        "total": d["total"],
        "false_alarm": d["false alarm"],
        "missed": d["missed detection"],
        "confusion": d["confusion"],
    }


def add(acc: dict, part: dict) -> dict:
    for k, v in part.items():
        acc[k] = acc.get(k, 0) + v
    return acc


def rates(split: dict) -> dict:
    enrolled = split["right"] + split["wrong"] + split["unknown"] + split["missed"]
    rejected = split["rej_right"] + split["rej_wrong"] + split["rej_missed"]
    all_named = enrolled + rejected
    out = {
        "enrolled_seconds": round(enrolled * FRAME_S, 1),
        "right": split["right"] / enrolled if enrolled else None,
        "wrong": split["wrong"] / enrolled if enrolled else None,
        "unknown": split["unknown"] / enrolled if enrolled else None,
        "missed": split["missed"] / enrolled if enrolled else None,
        "wrong_all": (split["wrong"] + split["rej_wrong"]) / all_named if all_named else None,
    }
    if rejected:
        out.update(
            {
                "not_enrolled_seconds": round(rejected * FRAME_S, 1),
                "correct_rejection": split["rej_right"] / rejected,
                "not_enrolled_named": split["rej_wrong"] / rejected,
            }
        )
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in out.items()}


def ier_rates(acc: dict) -> dict:
    total = acc["total"] or 1.0
    fa, miss, conf = acc["false_alarm"] / total, acc["missed"] / total, acc["confusion"] / total
    return {
        "ier": round(fa + miss + conf, 4),
        "false_alarm": round(fa, 4),
        "missed": round(miss, 4),
        "confusion": round(conf, 4),
    }


# ------------------------------------------------------------------ namings (baselines)


def candidates_of(people: dict, keep: set[str]):
    from gravai.speakers.identification import Candidate

    return [Candidate(p, p, p, d["vector"]) for p, d in sorted(people.items()) if p in keep]


def naming_b2(m: Meeting, people: dict, keep: set[str], tau: float, margin: float, min_s: float):
    from gravai.speakers.identification import identify

    clusters = {k: m.clusters[k] for k in m.cluster_labels}
    matches = identify(clusters, candidates_of(people, keep), tau, margin, min_seconds=min_s)
    return {label: (mt.external_id if mt.identified else None) for label, mt in matches.items()}


def naming_b0(m: Meeting, enrolled: set[str]):
    name = m.top_speaker if m.top_speaker in enrolled else None
    return dict.fromkeys(m.cluster_labels, name)


def naming_b0_anon(m: Meeting):
    return dict.fromkeys(m.cluster_labels, None)


def naming_b1(m: Meeting, enrolled: set[str]):
    """Each cluster gets the person it overlaps most (several clusters may get the same person, as identify() merges)."""
    naming = {}
    for label in m.cluster_labels:
        ref = m.majority(label)
        naming[label] = ref if ref in enrolled else None
    return naming


def removed_person(meeting: str, enrolled: list[str]) -> str:
    """V4: the enrolled person taken out of a meeting, rotating over b, c, d."""
    return sorted(enrolled)[("bcd".index(meeting[-1]) if meeting[-1] in "bcd" else 0) % len(enrolled)]


def load_meetings(paths: Paths, split: str, dev_series: list[str]):
    out = []
    for series, meetings in series_plan(paths.ami, split, dev_series).items():
        if not os.path.isfile(paths.enroll(series)):
            print(f"  {series}: no enrollment, skipped (run the embed step)", flush=True)
            continue
        people = load_json(paths.enroll(series))["people"]
        for m in meetings[1:]:
            if os.path.isfile(paths.clusters(m)):
                out.append((series, people, Meeting(paths, split, m)))
            else:
                print(f"  {m}: no cluster vectors, skipped", flush=True)
    return out


# ------------------------------------------------------------------ calibrate


def eer(targets: list[float], nontargets: list[float]) -> tuple[float | None, float | None]:
    """Equal error rate and its threshold, by sweeping the observed scores."""
    if not targets or not nontargets:
        return None, None
    best = (2.0, None, None)
    for t in sorted(set(targets) | set(nontargets)):
        frr = sum(s < t for s in targets) / len(targets)
        far = sum(s >= t for s in nontargets) / len(nontargets)
        gap = abs(frr - far)
        if gap < best[0]:
            best = (gap, (frr + far) / 2, t)
    return round(best[1], 4), round(best[2], 4)


def step_calibrate(paths: Paths, dev_series: list[str], margin: float, min_s: float) -> dict:
    from gravai.speakers.embedding import cosine

    data = load_meetings(paths, "dev", dev_series)
    if not data:
        sys.exit("no dev meetings with enrollment and clusters: run run_diarization.py --sets dev and the embed step")

    curve = []
    for tau in TAU_GRID:
        acc: dict = {}
        for _, people, m in data:
            enrolled = set(people)
            add(acc, split_time(m, naming_b2(m, people, enrolled, tau, margin, min_s), enrolled))
            gone = removed_person(m.name, list(people))
            keep = enrolled - {gone}
            add(acc, split_time(m, naming_b2(m, people, keep, tau, margin, min_s), keep))
        curve.append({"tau": tau, **rates(acc)})
    allowed = [c for c in curve if c["unknown"] is not None and c["unknown"] <= MAX_UNKNOWN_ENROLLED]
    chosen = min(allowed, key=lambda c: (c["wrong_all"], c["tau"])) if allowed else None

    targets, same, other = [], [], []
    all_people = {s: p for s, p, _ in data}
    for series, people, m in data:
        for label in m.cluster_labels:
            vec, seconds = m.clusters[label]
            truth = m.majority(label)
            if vec is None or seconds < min_s or truth is None:
                continue
            for p, d in people.items():
                (targets if p == truth else same).append(cosine(vec, d["vector"]))
            for s2, people2 in all_people.items():
                if s2 != series:
                    other.extend(cosine(vec, d["vector"]) for d in people2.values())
    eer_all, eer_tau = eer(targets, same + other)
    eer_same, _ = eer(targets, same)
    eer_other, _ = eer(targets, other)

    report = {
        "rule": f"fewest wrong names (all speech, standard + one person removed per meeting) "
        f"with at most {MAX_UNKNOWN_ENROLLED:.0%} of the enrolled people's speech as Não identificado",
        "margin": margin,
        "min_cluster_s": min_s,
        "dev_meetings": [m.name for _, _, m in data],
        "tau": chosen["tau"] if chosen else None,
        "at_tau": chosen,
        "eer": {"all": eer_all, "tau_at_eer": eer_tau, "same_series": eer_same, "other_series": eer_other},
        "scores": {
            "targets": len(targets),
            "nontargets_same_series": len(same),
            "nontargets_other_series": len(other),
            "mean_target": round(sum(targets) / len(targets), 4) if targets else None,
            "mean_same": round(sum(same) / len(same), 4) if same else None,
            "mean_other": round(sum(other) / len(other), 4) if other else None,
        },
        "curve": curve,
    }
    save_json(report, os.path.join(paths.out, "threshold.json"))
    print(
        f"CALIBRATE tau={report['tau']} at_tau={json.dumps(chosen)} eer={json.dumps(report['eer'])}",
        flush=True,
    )
    return report


# ------------------------------------------------------------------ evaluate


def pct(x) -> str:
    return "-" if x is None else f"{100 * x:.1f}%"


def step_evaluate(paths: Paths, dev_series: list[str], margin: float, min_s: float, tau: float | None) -> dict:
    if tau is None:
        th = os.path.join(paths.out, "threshold.json")
        if not os.path.isfile(th):
            sys.exit("no threshold.json: run the calibrate step (or pass --tau)")
        tau = load_json(th)["tau"]
    data = load_meetings(paths, "test", dev_series)
    if not data:
        sys.exit("no test meetings with enrollment and clusters: run the embed step")

    systems = ["B0", "B0'", "B1", "B2", "V4"]
    split_acc = {s: {} for s in systems}
    ier_acc = {s: {} for s in systems}
    per_meeting = []
    overlap_frames = 0
    for series, people, m in data:
        enrolled = set(people)
        gone = removed_person(m.name, list(people))
        namings = {
            "B0": (naming_b0(m, enrolled), enrolled),
            "B0'": (naming_b0_anon(m), enrolled),
            "B1": (naming_b1(m, enrolled), enrolled),
            "B2": (naming_b2(m, people, enrolled, tau, margin, min_s), enrolled),
            "V4": (naming_b2(m, people, enrolled - {gone}, tau, margin, min_s), enrolled - {gone}),
        }
        row = {"meeting": m.name, "series": series, "enrolled": sorted(enrolled), "removed_in_V4": gone}
        for s, (naming, keep) in namings.items():
            st = split_time(m, naming, keep)
            add(split_acc[s], st)
            part = ier(m, naming, keep)
            add(ier_acc[s], part)
            row[s] = {"ier": ier_rates(part)["ier"], **rates(st)}
        overlap_frames += m.overlap_frames
        per_meeting.append(row)
        print(
            f"  {m.name}: B2 right {pct(row['B2']['right'])} wrong {pct(row['B2']['wrong'])} "
            f"unknown {pct(row['B2']['unknown'])}; IER B2 {pct(row['B2']['ier'])}",
            flush=True,
        )

    totals = {s: {**ier_rates(ier_acc[s]), **rates(split_acc[s])} for s in systems}
    der_path = os.path.join(paths.diar, "summary.json")
    der = load_json(der_path).get("test") if os.path.isfile(der_path) else None
    th_path = os.path.join(paths.out, "threshold.json")
    calib = load_json(th_path) if os.path.isfile(th_path) else {}
    report = {
        "tau": tau,
        "margin": margin,
        "min_cluster_s": min_s,
        "test_meetings": [r["meeting"] for r in per_meeting],
        "overlap_seconds": round(overlap_frames * FRAME_S, 1),
        "diarization_test": der,
        "eer_dev": calib.get("eer"),
        "totals": totals,
        "per_meeting": per_meeting,
    }
    save_json(report, os.path.join(paths.out, "results.json"))
    table = make_table(report)
    with open(os.path.join(paths.out, "table.md"), "w", encoding="utf-8") as f:
        f.write(table)
    print(table, flush=True)
    return report


def make_table(r: dict) -> str:
    t = r["totals"]
    lines = [
        f"AMI test, {len(r['test_meetings'])} meetings (b-d; enrollment from a), SDM, collar 0, overlap counted. "
        f"tau = {r['tau']} (dev), margin = {r['margin']}.",
        "",
    ]
    d = r.get("diarization_test")
    if d and "collar_0.0" in d:
        c = d["collar_0.0"]
        lines += [
            f"Diarization (all {d['meetings']} test meetings): DER {pct(c['der'])} "
            f"(FA {pct(c['false_alarm'])}, miss {pct(c['missed'])}, conf {pct(c['confusion'])}); "
            f"collar 0.25: {pct(d['collar_0.25']['der'])}; RTF {d.get('rtf')}",
            "",
        ]
    lines += [
        "| | IER | right name | wrong name | Não identificado | missed |",
        "|---|---|---|---|---|---|",
    ]
    names = {
        "B0": "B0 one name (today)",
        "B0'": "B0' diarization, no enrollment",
        "B1": "B1 oracle naming",
        "B2": "B2 enrollment (ours)",
    }
    for s, label in names.items():
        x = t[s]
        lines.append(
            f"| {label} | {pct(x['ier'])} | {pct(x['right'])} | {pct(x['wrong'])} | {pct(x['unknown'])} | {pct(x['missed'])} |"
        )
    v4 = t["V4"]
    lines += [
        "",
        f"V4 (one enrolled person removed per meeting): correct rejection {pct(v4.get('correct_rejection'))}, "
        f"named wrongly {pct(v4.get('not_enrolled_named'))}; enrolled people right {pct(v4['right'])}, "
        f"wrong {pct(v4['wrong'])}.",
    ]
    e = r.get("eer_dev")
    if e:
        lines.append(
            f"EER (dev, cluster x enrollment): {pct(e['all'])} at tau {e['tau_at_eer']} "
            f"(same series {pct(e['same_series'])}, other series {pct(e['other_series'])})."
        )
    lines.append(
        f"Time split over single-speaker speech; overlapped speech ({r['overlap_seconds'] / 60:.0f} min) "
        "is only in the IER. B2 - B1 = cost of naming by voice."
    )
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ main


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["embed", "calibrate", "evaluate", "all"])
    ap.add_argument("--ami", default="tmp/ami")
    ap.add_argument("--audio", default="sdm", choices=list(STREAM))
    ap.add_argument("--model", default="pyannote/speaker-diarization-community-1")
    ap.add_argument("--dev-series", nargs="+", default=DEV_SERIES)
    ap.add_argument("--margin", type=float, help="default SPEAKERS_MARGIN (0.05)")
    ap.add_argument("--min-cluster-s", type=float, help="default SPEAKERS_MIN_CLUSTER_S (3)")
    ap.add_argument("--tau", type=float, help="evaluate with this tau instead of threshold.json")
    args = ap.parse_args()

    from gravai.speakers.config import SpeakerSettings

    settings = SpeakerSettings()
    margin = settings.SPEAKERS_MARGIN if args.margin is None else args.margin
    min_s = settings.SPEAKERS_MIN_CLUSTER_S if args.min_cluster_s is None else args.min_cluster_s
    paths = Paths(args.ami, args.model, args.audio)

    if args.step in ("embed", "all"):
        step_embed(paths, ["dev", "test"], args.dev_series)
    if args.step in ("calibrate", "all"):
        step_calibrate(paths, args.dev_series, margin, min_s)
    if args.step in ("evaluate", "all"):
        step_evaluate(paths, args.dev_series, margin, min_s, args.tau)
    print(f"-> {paths.out}")


if __name__ == "__main__":
    main()
