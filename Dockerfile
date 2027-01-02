FROM python:3.12-slim

WORKDIR /srv/lanehub

# ffmpeg evens out the volume of quiet voice messages before speech-to-text
# (HUB_STT_LOUDNORM). Build with --build-arg WITH_FFMPEG=0 to leave it out;
# the hub then sends audio unchanged.
ARG WITH_FFMPEG=1
RUN if [ "$WITH_FFMPEG" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends ffmpeg \
      && rm -rf /var/lib/apt/lists/*; \
    fi

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

ENV HUB_DB_PATH=/data/hub.db
EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
