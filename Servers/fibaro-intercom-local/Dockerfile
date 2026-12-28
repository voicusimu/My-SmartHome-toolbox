FROM debian:bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    baresip-core python3 alsa-utils && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY hillhouse-audio-auto.py entrypoint.sh /app/
RUN mkdir -m 700 /cfg && mkdir -m 700 /cfg/no-tones && chmod 755 /app/entrypoint.sh
ENTRYPOINT ["/app/entrypoint.sh"]
