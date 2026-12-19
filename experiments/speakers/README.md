# Speaker experiments

Evaluation of the speaker identification (Part 2). Everything runs in a separate
container made from the GravAI image (`docker-app`), so it uses the same
torch/pyannote/speechbrain and the models already in `tmp/hf_cache`, and does not touch
the running `gravai-app`.

| Script | Does |
|---|---|
| `prepare_ami.py` | AMI lists, RTTM and UEM (BUTSpeechFIT setup) + audio as 16 kHz mono WAV, from Hugging Face (`diarizers-community/ami`) or the Edinburgh mirror; `--concat` joins meetings into one long WAV. |
| `run_diarization.py` | Diarization of the AMI evaluation meetings (test: 16; dev: ES2011, IS1008, TS3004) with one pipeline load: RTTM with overlap + exclusive RTTM + JSON (time, RTF, DER at collar 0 and 0.25) per meeting; resumes where it stopped; `summary.json` with the DER of each set accumulated over its meetings. |
| `identify_ami.py` | Identification on top of the saved diarization: `embed` (enrollment from meeting "a" of each series, 3 oracle samples of up to 30 s per person, and the cluster vectors of b-d, with the production ECAPA), `calibrate` (tau on dev: fewest wrong names with at most 20% of the enrolled speech unidentified; EER), `evaluate` (test: B0, B0', B1, B2 and V4, IER and time split) -> `ident/threshold.json`, `ident/results.json`, `ident/table.md`. `all` runs the three. |
| `spike.py` | One diarization run as production does it (`gravai.speakers.diarization.diarize`): versions, ECAPA size, time, RTF, peak RAM and DER. One model per run. |

Both `pyannote/speaker-diarization-community-1` (production) and `pyannote/speaker-diarization-3.1`
load with pyannote.audio 4.2, so no separate environment is needed for the comparison.

## Spike on the server

```bash
cd ~/gravAI-atas-sgl            # production folder
git pull                        # brings experiments/speakers
tmux new -s spike               # long runs survive a dropped SSH (Ctrl+B, D to leave)
sudo docker run --rm -it --name gravai-spike --cpus=4 --memory=12g \
  -v "$PWD/.env:/app/.env" -v "$PWD/tmp:/app/tmp" -v "$PWD/experiments:/app/experiments" \
  -e HF_HOME=/app/tmp/hf_cache --entrypoint bash docker-app

# inside the container (/app):
uv run --extra speakers --with pyarrow python experiments/speakers/prepare_ami.py --sets test --audio sdm
uv run --extra speakers python experiments/speakers/prepare_ami.py --audio sdm \
  --concat ES2004a ES2004b ES2004c ES2004d TS3003a --concat-out tmp/ami/long_2h40.16k.wav

S=experiments/speakers/spike.py
A="--wav tmp/ami/audio/ES2004b.Array1-01.16k.wav --rttm tmp/ami/rttm/test/ES2004b.rttm --uem tmp/ami/uem/test/ES2004b.uem --max-speakers 5"
nice -n 19 uv run --extra speakers python $S --model pyannote/speaker-diarization-community-1 $A
nice -n 19 uv run --extra speakers python $S --model pyannote/speaker-diarization-3.1 $A --skip-ecapa
nice -n 19 uv run --extra speakers python $S --model pyannote/speaker-diarization-community-1 \
  --wav tmp/ami/long_2h40.16k.wav --max-speakers 9 --skip-ecapa
```

Results: `experiments/results/speakers/spike/<model>__<wav>.json` (+ the hypothesis RTTM).
A run killed for lack of memory ends with exit code 137 and no JSON: that is a result too
(the long meeting needs the chunked diarization).

## AMI evaluation (night run)

One detached container: prepares the dev audio (the test audio is already there from the
spike), diarizes the 16 test + 12 dev meetings (~15 h of audio, ~8-9 h at 4 CPUs), then
runs the identification (`identify_ami.py all`, ~30-60 min). Everything goes to
`tmp/ami_eval.log`; the container is not removed at the end, so `docker logs` works too.
If it stops, `sudo docker rm gravai-ami` and run the same command again: finished
meetings and saved vectors are skipped.

```bash
cd ~/gravAI-atas-sgl && git pull
sudo docker run -d --name gravai-ami --cpus=4 --memory=12g \
  -v "$PWD/.env:/app/.env" -v "$PWD/tmp:/app/tmp" -v "$PWD/experiments:/app/experiments" \
  -e HF_HOME=/app/tmp/hf_cache --entrypoint bash docker-app -c '
  exec > tmp/ami_eval.log 2>&1
  uv run --extra speakers --with pyarrow python experiments/speakers/prepare_ami.py --sets dev --audio sdm \
    --meetings ES2011a ES2011b ES2011c ES2011d IS1008a IS1008b IS1008c IS1008d TS3004a TS3004b TS3004c TS3004d &&
  nice -n 19 uv run --extra speakers python experiments/speakers/run_diarization.py --sets test dev &&
  nice -n 19 uv run --extra speakers python experiments/speakers/identify_ami.py all'

tail -n 5 tmp/ami_eval.log                       # progress: one line per meeting
grep -c "DER" tmp/ami_eval.log                   # meetings diarized (of 28)
grep -E "SUMMARY|CALIBRATE" tmp/ami_eval.log     # at the end
cat experiments/results/speakers/ami/speaker-diarization-community-1/sdm/ident/table.md
```

Results: `experiments/results/speakers/ami/speaker-diarization-community-1/sdm/{test,dev}/`, `summary.json`
and `ident/`. Only the identification again (e.g. another `--margin`): `identify_ami.py calibrate`
and `evaluate` take seconds, `embed` reuses the saved vectors.
