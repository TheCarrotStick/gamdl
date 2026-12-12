# syntax=docker/dockerfile:1
#
# Gamdl container image.
#
# Builds gamdl from the repository source (including its native Rust
# extension gamdl._native, via maturin/pyo3 + cmake) and installs it —
# with the `widevine` extra — into a standalone virtualenv that is
# copied into a slim runtime image. No uv/rust/cmake remain at runtime.
#
# Build from the repository root (context is narrowed by
# docker/Dockerfile.dockerignore):
#
#   docker build -f docker/Dockerfile -t gamdl-local:latest \
#     --build-arg UID=$(id -u) --build-arg GID=$(id -g) .
#
# All gamdl state (~/.gamdl: apple-auth.json, config.yml, media.sqlite3,
# logs) resolves under $HOME; the image sets HOME=/config so a mounted
# volume at /config persists everything across runs (dedupe database
# included). See README-docker.md.

FROM python:3.13-slim AS builder

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        cmake \
        curl \
        g++ \
        make \
    && rm -rf /var/lib/apt/lists/*

# Rust toolchain for the native extension (pyproject: edition 2024,
# maturin build backend; build.rs compiles the vendored apple-auth C SDK
# with cmake + static mbedTLS).
ENV CARGO_HOME=/opt/cargo \
    RUSTUP_HOME=/opt/rust
RUN curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --profile minimal --default-toolchain stable --no-modify-path
ENV PATH=/opt/cargo/bin:$PATH

# Pinned for reproducible builds (matches the host uv 0.8.17 era; bump
# deliberately, not with :latest).
COPY --from=ghcr.io/astral-sh/uv:0.8.17 /uv /usr/local/bin/uv

WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY build_support ./build_support
COPY native ./native
COPY vendor ./vendor
COPY src ./src

# uv.lock-pinned install; --no-editable copies the built package (incl.
# the compiled _native extension) into the venv so the source tree can be
# discarded in the runtime stage. The widevine extra pulls pywidevine;
# gamdl bundles a default Widevine L3 device (gamdl/drm/default_wvd.py),
# so no external CDM file is required.
ENV UV_PROJECT_ENVIRONMENT=/opt/gamdl/venv \
    UV_LINK_MODE=copy \
    UV_PYTHON=/usr/local/bin/python3.13
RUN uv sync --frozen --extra widevine --no-dev --no-editable

FROM python:3.13-slim AS runtime

# Safety net for compiled binaries (the Rust extension statically links
# stdc++, but bundled CDM libraries may want libstdc++ at runtime).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

# Match the host user so bind-mounted volumes (config/playlists/output)
# are writable. Override with --build-arg UID=... GID=...
ARG UID=1000
ARG GID=1000
RUN groupadd --gid "$GID" gamdl \
    && useradd --uid "$UID" --gid "$GID" --create-home gamdl

COPY --from=builder /opt/gamdl/venv /opt/gamdl/venv

ENV PATH=/opt/gamdl/venv/bin:$PATH \
    HOME=/config

# /config  -> persistent gamdl state volume (HOME=/config => /config/.gamdl)
# /playlists -> playlist URL list volume (read-only)
# /music   -> output volume (default host path: /mnt/e/gamdl == E:\gamdl)
RUN mkdir -p /config /playlists /music \
    && chown "$UID:$GID" /config /playlists /music

USER gamdl
WORKDIR /config

ENTRYPOINT ["gamdl"]
CMD ["--help"]
