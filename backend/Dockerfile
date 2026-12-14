FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/backend
WORKDIR /app
COPY backend /app/backend
RUN pip install --no-cache-dir "/app/backend[postgres,server,docs]" && mkdir -p /var/lib/agent-runtime && chown 65534:65534 /var/lib/agent-runtime
ENV AGENT_DATA_DIR=/var/lib/agent-runtime
USER 65534:65534
EXPOSE 8000
CMD ["uvicorn", "agent_runtime.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

# Optional deployment target for an independently packaged customer extension.
FROM base AS with-extension
USER root
ARG EXTENSION_DIR
COPY ${EXTENSION_DIR}/ /tmp/runtime-extension/
RUN pip install --no-cache-dir /tmp/runtime-extension && rm -rf /tmp/runtime-extension
USER 65534:65534

FROM base AS runtime
