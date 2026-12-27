FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1 \
    GITHUB_APP_ID_FILE=/run/secrets/github_app_id \
    GITHUB_INSTALLATION_ID_FILE=/run/secrets/github_installation_id \
    GITHUB_PRIVATE_KEY_FILE=/run/secrets/github_private_key

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    gh \
    curl \
    ca-certificates \
    gnupg \
    pre-commit \
    ripgrep \
    && rm -rf /var/lib/apt/lists/*

RUN gh config set git_protocol https --host github.com \
    && git config --system credential.https://github.com.helper '' \
    && git config --system --add credential.https://github.com.helper '!gh auth git-credential'

# Install uv / uvx
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app
COPY pyproject.toml .
RUN uv pip install --no-cache -r pyproject.toml

COPY factory_worker.py repos.yaml ./

# Isolated workspace where target repos are cloned per task
RUN mkdir -p /workspace

# Default Git identity for smithy[bot] (override via env in compose if desired)
ENV GIT_AUTHOR_NAME="smithy-ogg[bot]" \
    GIT_COMMITTER_NAME="smithy-ogg[bot]"

CMD ["python", "/app/factory_worker.py"]
