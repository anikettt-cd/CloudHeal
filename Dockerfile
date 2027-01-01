FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

FROM python:3.11-slim AS build

COPY --from=uv /uv /uvx /bin/

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /workspace

# uv needs metadata for every declared workspace member. Only the Control Plane
# and its dependencies are selected for installation; Node Agent source is omitted.
COPY pyproject.toml uv.lock ./
COPY control-plane/pyproject.toml control-plane/pyproject.toml
COPY cloudheal-engine/pyproject.toml cloudheal-engine/pyproject.toml
COPY cloudheal-ai/pyproject.toml cloudheal-ai/pyproject.toml
COPY infrastructure/node-agent/pyproject.toml infrastructure/node-agent/pyproject.toml

COPY control-plane/src/ control-plane/src/
COPY cloudheal-engine/src/ cloudheal-engine/src/
COPY cloudheal-ai/src/ cloudheal-ai/src/

RUN uv sync --frozen --no-dev \
    --package cloudheal-control-plane \
    --no-install-package cloudheal-node-agent

FROM python:3.11-slim AS runtime

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CLOUDHEAL_CONTROL_PLANE_HOST=0.0.0.0 \
    CLOUDHEAL_CONTROL_PLANE_PORT=9000 \
    CLOUDHEAL_DB_PATH=/var/lib/cloudheal/cloudheal.db \
    CLOUDHEAL_AI_ENABLED=false \
    CLOUDHEAL_AUTO_RECOVERY_ENABLED=false

RUN groupadd --gid 10001 cloudheal \
    && useradd --uid 10001 --gid cloudheal \
        --home-dir /home/cloudheal --create-home \
        --shell /usr/sbin/nologin cloudheal \
    && install -d -o cloudheal -g cloudheal \
        /var/lib/cloudheal /run/cloudheal

WORKDIR /workspace

COPY --from=build --chown=10001:10001 /opt/venv /opt/venv
COPY --from=build --chown=10001:10001 /workspace/control-plane/src/ \
    /workspace/control-plane/src/
COPY --from=build --chown=10001:10001 /workspace/cloudheal-engine/src/ \
    /workspace/cloudheal-engine/src/
COPY --from=build --chown=10001:10001 /workspace/cloudheal-ai/src/ \
    /workspace/cloudheal-ai/src/

USER 10001:10001

EXPOSE 9000

CMD ["cloudheal-control-plane"]
