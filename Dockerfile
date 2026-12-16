FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY llm_gateway ./llm_gateway
RUN pip install --no-cache-dir .

COPY config ./config

RUN useradd --create-home --uid 10001 gateway && mkdir -p /app/data && chown gateway /app/data
USER gateway

ENV GATEWAY_CONFIG=/app/config/gateway.fake.yaml GATEWAY_HOST=0.0.0.0 GATEWAY_PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["llm-gateway", "serve"]
