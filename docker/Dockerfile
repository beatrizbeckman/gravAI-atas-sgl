FROM python:3.12-slim-trixie

WORKDIR /app

# ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update &&\
    apt-get install -y --no-install-recommends curl\
        ca-certificates gcc libasound-dev portaudio19-dev\
        libportaudio2 libportaudiocpp0 build-essential\
        libcap2-bin pulseaudio ffmpeg &&\
    rm -rf /var/lib/apt/lists/*

# Fix dumpcap capabilities to run in unprivileged docker environments - required by tshark
# RUN setcap -r /usr/bin/dumpcap && chmod 755 /usr/bin/dumpcap

# RUN pulseaudio --start

RUN apt-get update && apt-get install -y git

# PDF of the minutes (GET /minutes/jobs/{id}/download?format=pdf): LibreOffice converts the .docx.
# Liberation and Carlito/Caladea have the same widths as Arial/Times and Calibri/Cambria, so pages break as in Word.
RUN apt-get update &&\
    apt-get install -y --no-install-recommends libreoffice-writer-nogui\
        fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea &&\
    rm -rf /var/lib/apt/lists/*

RUN mkdir -p /run/dbus

ADD https://astral.sh/uv/install.sh /uv-installer.sh

# Run the installer then remove it
RUN sh /uv-installer.sh && rm /uv-installer.sh

ENV PATH="/root/.local/bin/:$PATH"
ENV PATH="/app/.venv/bin:${PATH}"

COPY pyproject.toml uv.lock /app/

# --extra speakers: torch (CPU wheels), pyannote and speechbrain for the speaker identification.
# Every later `uv run` must repeat --extra speakers: without it uv re-syncs and removes torch.
RUN uv sync --extra speakers

COPY . /app

# Run this after container finished building
RUN uv run --extra speakers playwright install-deps chromium
RUN uv run --extra speakers playwright install chromium
