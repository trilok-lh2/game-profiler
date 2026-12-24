# Test image: everything the test suite needs, including a Perforce server (p4d) for the throw-away test depots
# and the pinned Mercurial (requirements-hg.txt).
# It is never shipped to clients; the product image is Dockerfile.
# The sources are mounted, not copied (.dockerignore keeps the tests out of every image):
#   docker build -f test.Dockerfile -t game-profiler-test .
#   docker run --rm -v "$PWD:/src:ro" game-profiler-test
FROM python:3.11-slim-bookworm

ARG SCC_VERSION=3.7.0
ARG P4_VERSION=r25.2
ARG P4_SHA256_AMD64=8fdaee81e28b5a46e0c241acd97ddeceea388af374cadd57221c2e01b4cb0489
ARG P4D_SHA256_AMD64=75b2ddeb99c6b5658f9ec15b1f4b350a1e4a52df604a2b7058db046024d32a61
ARG P4_SHA256_ARM64=b533066632ba80a7a39699d698b89e114af86805c4f3a6c6b40242c5afabdbe3
ARG P4D_SHA256_ARM64=69bd3ed077ff15aa16cabb1f28a8837db1bbce868cb00be931c46ce9e7d35438

RUN apt-get update && apt-get install -y --no-install-recommends \
        subversion ca-certificates curl tar procps \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    case "$(uname -m)" in aarch64|arm64) SCC_ARCH=arm64 ;; *) SCC_ARCH=x86_64 ;; esac; \
    curl -fsSL --retry 3 "https://github.com/boyter/scc/releases/download/v${SCC_VERSION}/scc_Linux_${SCC_ARCH}.tar.gz" -o /tmp/scc.tgz; \
    tar -xzf /tmp/scc.tgz -C /usr/local/bin scc; rm /tmp/scc.tgz; scc --version

RUN set -eux; \
    case "$(uname -m)" in \
      aarch64|arm64) P4_ARCH=linux26aarch64; SUM_P4=${P4_SHA256_ARM64}; SUM_P4D=${P4D_SHA256_ARM64} ;; \
      *) P4_ARCH=linux26x86_64; SUM_P4=${P4_SHA256_AMD64}; SUM_P4D=${P4D_SHA256_AMD64} ;; \
    esac; \
    for b in p4 p4d; do \
      curl -fsSL --retry 3 "https://cdist2.perforce.com/perforce/${P4_VERSION}/bin.${P4_ARCH}/$b" -o /usr/local/bin/$b; \
    done; \
    if ! echo "${SUM_P4}  /usr/local/bin/p4" | sha256sum -c - || ! echo "${SUM_P4D}  /usr/local/bin/p4d" | sha256sum -c -; then \
      echo "ERROR: the downloaded Perforce ${P4_VERSION} binaries do not match the pinned SHA-256. Perforce may have" \
           "replaced the files on cdist2.perforce.com; verify the new files and update the P4*_SHA256_* build args." >&2; \
      exit 1; \
    fi; \
    chmod +x /usr/local/bin/p4 /usr/local/bin/p4d; p4 -V | tail -1; p4d -V | tail -1

WORKDIR /app
COPY requirements.txt requirements-hg.txt ./
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir --require-hashes -r requirements-hg.txt
RUN useradd -m tester && chown -R tester /app
USER tester
CMD ["sh", "-c", "cp -r /src/. /app/ && rm -rf /app/outputs/* && python -m unittest"]
