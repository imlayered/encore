FROM python:3.13-slim

ARG INSTALL_NODE=true
# The browser agents use (headless Chromium, about 300 MB). Build with --build-arg INSTALL_BROWSER=false to leave it out.
ARG INSTALL_BROWSER=true

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ENCORE_HOST=0.0.0.0 \
    ENCORE_PORT=8080 \
    TZ=UTC \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates \
 && if [ "$INSTALL_NODE" = "true" ]; then apt-get install -y --no-install-recommends nodejs npm git; fi \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt \
 && if [ "$INSTALL_BROWSER" = "true" ]; then apt-get update \
      && apt-get install -y --no-install-recommends libatomic1 \
      && python -m playwright install --with-deps --only-shell chromium \
      && rm -rf /var/lib/apt/lists/*; fi

COPY server.py .
COPY backend ./backend
COPY web ./web
COPY agent ./agent

RUN useradd --create-home --uid 1000 encore \
 && mkdir -p /app/data /mcp \
 && chown -R encore:encore /app/data /mcp
USER encore

VOLUME ["/app/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"ENCORE_PORT\",\"8080\")}/api/auth/status', timeout=4)" || exit 1

CMD ["python", "server.py"]
