FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM docker.io/oven/bun:1.5.0-slim@sha256:87bb0c95059d336a4f0eeb75385e4035a6027e7323ac0d91587c2fa83e44123d AS bun
FROM docker.io/library/golang:1.27.5-bookworm@sha256:d545147393d9f53226bb60624f0f53a6173493c9d3eb456ec800e15b9152036e AS golang

FROM registry.k8s.io/agent-sandbox/sandboxd:v1.0.15@sha256:07c096f2a246ed9ecac7af3311d6fe9d50faf3a9e654645abf1cbcce94fb471d

USER root

# renovate: datasource=github-releases depName=casey/just
ARG JUST_VERSION=1.60.0
ARG JUST_SHA256=c8f0c3c43a4ad4061857a491dce23427f2828f24cff2ebb6dd8d8024ba79a131

RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      bash \
      build-essential \
      ca-certificates \
      curl \
      dnsutils \
      fd-find \
      file \
      git \
      iputils-ping \
      jq \
      less \
      openssh-client \
      patch \
      pkg-config \
      procps \
      python-is-python3 \
      python3 \
      python3-venv \
      ripgrep \
      sqlite3 \
      tar \
      tree \
      unzip \
      xz-utils \
      zip; \
    ln -sf /usr/bin/fdfind /usr/local/bin/fd; \
    curl -fsSL "https://github.com/casey/just/releases/download/${JUST_VERSION}/just-${JUST_VERSION}-x86_64-unknown-linux-musl.tar.gz" -o /tmp/just.tar.gz; \
    echo "${JUST_SHA256}  /tmp/just.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/just.tar.gz -C /usr/local/bin just; \
    chmod 0755 /usr/local/bin/just; \
    rm -f /tmp/just.tar.gz; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    if ! id -u 1000 >/dev/null 2>&1; then \
      groupadd --gid 1000 sandbox; \
      useradd --uid 1000 --gid 1000 --home-dir /workspace --shell /bin/bash --no-create-home sandbox; \
    fi; \
    mkdir -p /workspace /tmp; \
    chown 1000:1000 /workspace; \
    chmod 1777 /tmp

COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
COPY --from=golang /usr/local/go /usr/local/go

RUN set -eux; \
    ln -sf /usr/local/bin/bun /usr/local/bin/bunx; \
    ln -sf /usr/local/go/bin/go /usr/local/bin/go; \
    ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt; \
    printf '%s\n' 'export PATH="/usr/local/go/bin:/tmp/go/bin:${PATH}"' > /etc/profile.d/sandbox-path.sh; \
    chmod 0644 /etc/profile.d/sandbox-path.sh

ENV PATH="/usr/local/go/bin:/tmp/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    HOME="/workspace" \
    TMPDIR="/tmp" \
    XDG_CACHE_HOME="/tmp/.cache" \
    XDG_CONFIG_HOME="/tmp/.config" \
    XDG_DATA_HOME="/tmp/.local/share" \
    UV_CACHE_DIR="/tmp/.cache/uv" \
    UV_PYTHON_INSTALL_DIR="/tmp/.local/share/uv/python" \
    BUN_INSTALL_CACHE_DIR="/tmp/.cache/bun" \
    BUN_RUNTIME_TRANSPILER_CACHE_PATH="0" \
    GOPATH="/tmp/go" \
    GOCACHE="/tmp/.cache/go-build" \
    GOMODCACHE="/tmp/go/pkg/mod" \
    PYTHONDONTWRITEBYTECODE="1"

WORKDIR /workspace
USER 1000:1000

EXPOSE 8080 9090

ENTRYPOINT ["/usr/local/bin/sandboxd"]
