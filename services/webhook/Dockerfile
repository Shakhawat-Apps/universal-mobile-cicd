# Stdlib-only receiver: no pip install, no wheel cache, no supply-chain surface
# beyond the base image. PyJWT/cryptography are needed only for the GitHub App
# token exchange, so they are installed from the platform's pinned manifest.
FROM python:3.12-slim

RUN useradd --create-home --uid 10001 webhook
WORKDIR /app

COPY requirements/validation.txt /app/requirements/validation.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
      -r /app/requirements/validation.txt \
      PyJWT==2.13.0 cryptography==48.0.1

COPY services/webhook/receiver.py /app/services/webhook/receiver.py
COPY scripts/ /app/scripts/

USER webhook
ENV PORT=8080 HOST=0.0.0.0 LOG_LEVEL=INFO PYTHONUNBUFFERED=1
EXPOSE 8080

# Health check uses the same endpoint an orchestrator would poll.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4).status==200 else 1)"

CMD ["python", "services/webhook/receiver.py"]
