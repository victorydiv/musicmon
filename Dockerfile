FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg gosu adduser \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY entrypoint.sh /entrypoint.sh
# Build context can arrive with restrictive host perms (e.g. via SMB); make the
# app readable/executable by the non-root user the entrypoint switches to.
RUN chmod +x /entrypoint.sh && chmod -R a+rX /app

ENV WATCH_DIR=/music \
    PYTHONUNBUFFERED=1

VOLUME ["/music"]
EXPOSE 8080

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
