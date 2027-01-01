FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# libGL/libglib are required by the OpenCV wheels, libgomp by torch.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-cpu.txt ./
RUN pip install --upgrade pip && pip install -r requirements-cpu.txt

COPY . .

# Fail fast with an actionable message if weights are missing from the build
# context.  Set --build-arg DOWNLOAD_MODELS=1 to fetch them during the build.
ARG DOWNLOAD_MODELS=0
RUN if [ "$DOWNLOAD_MODELS" = "1" ]; then \
        python scripts/download_models.py --model yolo11m; \
    fi \
    && python scripts/download_models.py --check

RUN mkdir -p data data/violations logs uploads output models \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin traffic \
    && chown -R traffic:traffic data logs uploads output models

USER traffic

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=3).status == 200 else 1)"]

# A single worker is required: the live capture worker, signal state and rate
# limiter are in-process.  Scale inference with threads, or move the worker out
# of the web tier before running multiple containers.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "16", "--timeout", "120", "--access-logfile", "-", "wsgi:app"]
