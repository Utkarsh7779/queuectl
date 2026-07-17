# queuectl in a container: `docker build -t queuectl .`
#
# The queue is a CLI tool, so the image's entrypoint IS `queuectl`:
#   docker run --rm -v queue-data:/data queuectl enqueue --command "echo hi"
#   docker run --rm -v queue-data:/data queuectl status
#
# The volume matters. SQLite needs a filesystem with working POSIX locks, and
# the container's own layer is discarded on exit — mount /data or your jobs die
# with the container, which rather defeats the persistence requirement.

FROM python:3.12-slim

# bash + coreutils for scripts/demo.sh; procps so `ps` works when debugging
# workers inside the container. Nothing else is needed: queuectl has no deps.
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY queuectl/ ./queuectl/
COPY queuectl_web/ ./queuectl_web/
COPY tests/ ./tests/
COPY scripts/ ./scripts/

RUN pip install --no-cache-dir -e ".[dev]"

# Jobs execute arbitrary shell commands, so don't run them as root.
RUN useradd --create-home --uid 1000 queue \
    && mkdir -p /data \
    && chown -R queue:queue /data /app
USER queue

ENV QUEUECTL_HOME=/data \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]

# The dashboard. Bind 0.0.0.0 only because the container's own loopback is not
# reachable from the host -- publish it to 127.0.0.1 on the host side.
EXPOSE 8787

# `docker run queuectl <args>` reads naturally as `queuectl <args>`.
ENTRYPOINT ["queuectl"]
CMD ["--help"]
