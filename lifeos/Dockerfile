# glibc, so the uv-managed CPython the repo's .venv points at runs here too
FROM python:3.13.18-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client procps rsync \
 && rm -rf /var/lib/apt/lists/*
COPY --from=docker:29.1.3-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:29.1.3-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
COPY server.py index.html launch.sh askpass.sh /app/
CMD ["python3", "-u", "/app/server.py"]
