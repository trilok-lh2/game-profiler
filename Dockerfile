FROM python:3.11-slim-bookworm

ARG TARGETARCH=amd64
ARG SCC_VERSION=3.7.0

RUN apt-get update && apt-get install -y --no-install-recommends \
        subversion ca-certificates curl tar \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    case "${TARGETARCH}" in \
      arm64) SCC_ARCH=arm64 ;; \
      amd64) SCC_ARCH=x86_64 ;; \
      *) SCC_ARCH=x86_64 ;; \
    esac; \
    #added a retry loop for curl for SSL issues 
    for attempt in 1 2 3; do \
      curl -fsSL "https://github.com/boyter/scc/releases/download/v${SCC_VERSION}/scc_Linux_${SCC_ARCH}.tar.gz" \
        -o /tmp/scc.tgz && break || ([ $attempt -eq 3 ] && exit 1); \
      sleep 2; \
    done; \
    tar -xzf /tmp/scc.tgz -C /usr/local/bin scc; \
    rm /tmp/scc.tgz; \
    scc --version

# Plastic SCM / Unity Version Control command-line client (`cm`), used by the "Plastic SCM (server)" mode.
# Plastic's apt repository refuses its index (403), so the pinned package is fetched directly and checked against its
# known SHA-256. It exists for amd64 only: an arm64 image is built without `cm`, and that mode says so.
ARG PLASTIC_VERSION=11.0.16.10371
ARG PLASTIC_SHA256=f273cb607362165b4de489af3aa116d62f38ff3f3773cc481de1f8d188d2c524
RUN set -eux; \
    if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      for attempt in 1 2 3; do \
        curl -fsSL "https://www.plasticscm.com/plasticrepo/stable/debian/amd64/plasticscm-client-core_${PLASTIC_VERSION}_amd64.deb" \
          -o /tmp/plastic.deb && break || ([ $attempt -eq 3 ] && exit 1); \
        sleep 2; \
      done; \
      echo "${PLASTIC_SHA256}  /tmp/plastic.deb" | sha256sum -c -; \
      apt-get update; \
      apt-get install -y --no-install-recommends /tmp/plastic.deb; \
      rm -rf /tmp/plastic.deb /var/lib/apt/lists/*; \
      cm version; \
    else \
      echo "no Plastic client for this architecture; the Plastic mode is unavailable in this image"; \
    fi

# Perforce command-line client (`p4`), used by the "Perforce (server)" mode, for amd64 and arm64. Pinned to r25.2 and
# checked against its known SHA-256: Perforce publishes these files at a fixed address, so a changed checksum means
# the file there was replaced.
ARG P4_VERSION=r25.2
ARG P4_SHA256_AMD64=8fdaee81e28b5a46e0c241acd97ddeceea388af374cadd57221c2e01b4cb0489
ARG P4_SHA256_ARM64=b533066632ba80a7a39699d698b89e114af86805c4f3a6c6b40242c5afabdbe3
RUN set -eux; \
    case "$(dpkg --print-architecture)" in \
      amd64) P4_ARCH=linux26x86_64; P4_SHA256="${P4_SHA256_AMD64}" ;; \
      arm64) P4_ARCH=linux26aarch64; P4_SHA256="${P4_SHA256_ARM64}" ;; \
      *) echo "no Perforce client for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    for attempt in 1 2 3; do \
      curl -fsSL "https://cdist2.perforce.com/perforce/${P4_VERSION}/bin.${P4_ARCH}/p4" -o /usr/local/bin/p4 && break \
        || ([ $attempt -eq 3 ] && exit 1); \
      sleep 2; \
    done; \
    if ! echo "${P4_SHA256}  /usr/local/bin/p4" | sha256sum -c -; then \
      echo "ERROR: the downloaded Perforce ${P4_VERSION} client (bin.${P4_ARCH}/p4) does not match its pinned SHA-256." \
           "Perforce may have replaced the file on cdist2.perforce.com. Do not use it unchecked: verify the new file" \
           "with Perforce, then update the P4_SHA256_AMD64 / P4_SHA256_ARM64 build args." >&2; \
      exit 1; \
    fi; \
    chmod +x /usr/local/bin/p4; \
    p4 -V | tail -1

WORKDIR /app

COPY requirements.txt requirements-hg.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# Mercurial, for the "Mercurial (local)" mode: the pinned release, every file checked against its SHA-256.
RUN pip install --no-cache-dir --require-hashes -r requirements-hg.txt && python -c "import mercurial.util"

COPY profiler_config.py game_profiler.py game_ui.py embedded_data.py openai_loc.py game_metrics.py game_sources.py ai_evidence.py svn_metrics.py plastic_metrics.py progress.py summary_xlsx.py LH2-DataLabs.svg ./
COPY p4_metrics.py hg_metrics.py ./

RUN mkdir -p /app/outputs/raw-extracts /data/svn-workingcopies /data/plastic-workspaces /data/p4-workspaces /data/hg-repos

ENV EXTRACT_UI_DOCKER=1 \
    DEFAULT_SVN_WORKINGCOPIES_DIR=/data/svn-workingcopies \
    DEFAULT_PLASTIC_WORKSPACES_DIR=/data/plastic-workspaces \
    DEFAULT_P4_WORKSPACES_DIR=/data/p4-workspaces \
    DEFAULT_HG_REPOS_DIR=/data/hg-repos \
    HOST_OUTPUT_HINT=./outputs/raw-extracts \
    PYTHONUNBUFFERED=1

EXPOSE 8766

CMD ["python", "game_profiler.py", "--ui", "--ui-host", "0.0.0.0", "--ui-port", "8766"]
