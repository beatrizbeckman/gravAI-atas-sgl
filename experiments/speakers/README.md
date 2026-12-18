# Speaker experiments

Evaluation of the speaker identification (Part 2). Everything runs in a separate
container made from the GravAI image (`docker-app`), so it uses the same
torch/pyannote/speechbrain and the models already in `tmp/hf_cache`, and does not touch
the running `gravai-app`.

| Script | Does |
|---|---|
| `prepare_ami.py` | AMI lists, RTTM and UEM (BUTSpeechFIT setup) + audio as 16 kHz mono WAV, from Hugging Face (`diarizers-community/ami`) or the Edinburgh mirror; `--concat` joins meetings into one long WAV. |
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
