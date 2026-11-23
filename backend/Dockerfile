ARG TECTONIC_VERSION=0.17.0

# One stage per architecture, each pinned to its release asset's digest; TARGETARCH picks one.
FROM python:3.13-slim AS tectonic-amd64
ARG TECTONIC_VERSION
ADD --checksum=sha256:8533d07f9ccbd7a65824b9e0459041bca34af1eb33daba48f59215593753a3b7 \
    https://github.com/tectonic-typesetting/tectonic/releases/download/tectonic%40${TECTONIC_VERSION}/tectonic-${TECTONIC_VERSION}-x86_64-unknown-linux-musl.tar.gz \
    /tmp/tectonic.tar.gz

FROM python:3.13-slim AS tectonic-arm64
ARG TECTONIC_VERSION
ADD --checksum=sha256:b10954a95404f3ab2328d2fa59a5ebab8e657f893fab096f98be8db7c0c979b8 \
    https://github.com/tectonic-typesetting/tectonic/releases/download/tectonic%40${TECTONIC_VERSION}/tectonic-${TECTONIC_VERSION}-aarch64-unknown-linux-musl.tar.gz \
    /tmp/tectonic.tar.gz

FROM tectonic-${TARGETARCH} AS tectonic
RUN tar -xzf /tmp/tectonic.tar.gz -C /usr/local/bin tectonic

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

FROM python:3.13-slim
# compose.prod.yaml keeps personal files in a volume at /data; an empty volume takes these
# directories and their owner on first mount, and the YAML writes don't create parents.
RUN useradd --create-home --uid 1000 teky \
    && install -d -o teky -g teky /app/var/artifacts \
        /data /data/resume /data/artifacts /data/sign-ins /pace \
    && install -d -m 700 -o teky -g teky /data/secrets
WORKDIR /app
COPY --from=tectonic /usr/local/bin/tectonic /usr/local/bin/tectonic
COPY --from=build --chown=teky:teky /app /app
COPY --chown=teky:teky alembic.ini ./
COPY --chown=teky:teky migrations ./migrations
# Only the shareable files: the personal master.yaml must never end up in an image layer.
COPY --from=resume --chown=teky:teky example.yaml ./resume/
COPY --from=resume --chown=teky:teky templates ./resume/templates
# Only for its version, which tells paired extensions an update is out.
COPY --from=extension --chown=teky:teky public/manifest.json ./extension/
# The source tree sits at /app/src, so paths the settings would take from the repo root are
# spelled out; compose mounts the personal files at these places.
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    TEKY_RESUME_PATH=/app/resume/master.yaml \
    TEKY_RESUME_TEMPLATE=/app/resume/templates/default.tex.j2 \
    TEKY_COPILOT_MANIFEST_PATH=/app/extension/manifest.json \
    TEKY_PROFILE_PATH=/app/profile.yaml \
    TEKY_PREFERENCES_PATH=/app/preferences.yaml \
    TEKY_GOOGLE_CLIENT_SECRETS=/app/secrets/google_client.json \
    TEKY_ARTIFACTS_DIR=/app/var/artifacts
# The worker fills forms in Chromium; the API never starts it. Playwright's bundled Node needs
# libatomic before it can install anything, and --with-deps doesn't bring it.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && playwright install --with-deps chromium
USER teky
# Compiling once fills the TeX bundle cache, so compiles at runtime never need the network.
RUN mkdir /tmp/prewarm \
    && teky render-resume --master resume/example.yaml > /tmp/prewarm/resume.tex \
    && tectonic -X compile --untrusted --outdir /tmp/prewarm /tmp/prewarm/resume.tex \
    && rm -rf /tmp/prewarm
EXPOSE 8000
CMD ["uvicorn", "teky.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
