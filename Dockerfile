FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# pvlogger is read-only FC03 by design.
EXPOSE 9999
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9999/healthz', timeout=4)" || exit 1
ENTRYPOINT ["python", "-m", "pvlogger", "serve"]
# $DEYE_PORT is passed as --port and $OTLP_ENDPOINT is read natively by pvlogger;
# both are injected by docker-compose.yml
CMD ["--port", "/dev/ttyUSB0", "--hot", "5", "--cold", "60", "--metrics-port", "9999"]
