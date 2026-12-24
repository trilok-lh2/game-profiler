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

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY game_profiler.py game_ui.py game_metrics.py game_sources.py ai_evidence.py svn_metrics.py plastic_metrics.py progress.py summary_xlsx.py LH2-DataLabs.svg ./

RUN mkdir -p /app/outputs/raw-extracts /data/svn-workingcopies /data/plastic-workspaces

ENV EXTRACT_UI_DOCKER=1 \
    DEFAULT_SVN_WORKINGCOPIES_DIR=/data/svn-workingcopies \
    DEFAULT_PLASTIC_WORKSPACES_DIR=/data/plastic-workspaces \
    HOST_OUTPUT_HINT=./outputs/raw-extracts \
    PYTHONUNBUFFERED=1

EXPOSE 8766

CMD ["python", "game_profiler.py", "--ui", "--ui-host", "0.0.0.0", "--ui-port", "8766"]
