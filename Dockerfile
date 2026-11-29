FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# pvlogger is read-only FC03; no privileged access is needed by design.
EXPOSE 9999
ENTRYPOINT ["python", "-m", "pvlogger", "serve"]
# $DEYE_PORT and $OTLP_ENDPOINT are injected by docker-compose.yml
CMD ["--port", "/dev/ttyUSB0", "--hot", "5", "--cold", "60", "--metrics-port", "9999"]
