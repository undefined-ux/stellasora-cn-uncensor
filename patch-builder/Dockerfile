# syntax=docker/dockerfile:1.7

# Stage 1: Build the native Rust PyO3 extension (stella_bsmerge) as a wheel
FROM rust:1.90-bookworm AS native-builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /build/native

ENV UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy

COPY native/Cargo.toml native/Cargo.lock native/pyproject.toml ./
COPY native/src ./src

RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    --mount=type=cache,target=/build/native/target \
    --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --python 3.12 --out-dir /wheels .


# Stage 2: Production runtime with uv, production Python dependencies, and native extension
FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends aria2 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"

# Install third-party production dependencies first for better layer caching
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Copy application source and install the project itself
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# Install the prebuilt native Rust extension wheel from stage 1
COPY --from=native-builder /wheels /tmp/wheels
RUN uv pip install --python /app/.venv/bin/python --no-deps /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels \
    && /app/.venv/bin/python -c "from stella_bsmerge import Merger, rgba_diff_stats; assert Merger(1).merge_many([]) == []; assert rgba_diff_stats(bytes(4), bytes(4), 1, 8, 12)[0] == 0"

ENTRYPOINT ["stella-builder"]
CMD ["--help"]
