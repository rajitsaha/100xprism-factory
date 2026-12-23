# syntax=docker/dockerfile:1

FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# src/prism_factory/_prism_pricing.py links to this file.
COPY prism-ledger/src/prism_ledger/scanner/pricing.py ./prism-ledger/src/prism_ledger/scanner/pricing.py
RUN pip install --no-cache-dir build \
    && python -m build --wheel --outdir /dist

FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/rajitsaha/100xprism-factory" \
      org.opencontainers.image.description="Claude Code Factory: intake, approved plans, sandboxed workers, gates, and release evidence" \
      org.opencontainers.image.licenses="MIT"
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,from=build,source=/dist,target=/dist \
    pip install --no-cache-dir /dist/*.whl
RUN useradd --create-home factory \
    && mkdir /work \
    && chown factory:factory /work
USER factory
WORKDIR /work
ENTRYPOINT ["100xprism-factory"]
CMD ["--version"]
