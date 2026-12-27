#!/usr/bin/env bash
# Launch the game-profiler web UI (http://127.0.0.1:8766) on macOS / Linux.
# First run creates .venv, installs requirements and downloads scc and svn into .tools (if not on PATH, no admin).
# Python 3.10+ is used if found, else a pinned standalone Python is downloaded into .tools/python (no admin).
# For Plastic SCM it offers to install Unity's client (cm). SETUP_PLASTIC=1 installs it without asking, 0 never asks.
# For Perforce it downloads Perforce's client (p4 r25.2, checked against its SHA-256) into .tools/bin, no admin.
# For Mercurial it installs the pinned release (requirements-hg.txt, every file's SHA-256 checked) into .venv, no admin.
set -euo pipefail
cd "$(dirname "$0")"

# A clean Linux may lack curl or shasum.
download() {  # url file
  if command -v curl >/dev/null; then curl -fsSL "$1" -o "$2"
  elif command -v wget >/dev/null; then wget -qO "$2" "$1"
  else echo "Neither curl nor wget is installed; install one of them and re-run."; return 1; fi
}
sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

PY_TAG=20261201; PY_VER=3.12.16
pyok() { "$1" -c 'import sys,venv; sys.exit(sys.version_info<(3,10))' >/dev/null 2>&1; }

find_python() {
  local c
  [[ -x .tools/python/bin/python3 ]] && pyok .tools/python/bin/python3 && { echo "$PWD/.tools/python/bin/python3"; return; }
  for c in "${PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3; do
    [[ -n $c ]] && command -v "$c" >/dev/null || continue
    c=$(command -v "$c")
    # macOS /usr/bin/python3 is a stub that pops up an Xcode installer when the tools are missing
    [[ $c == /usr/bin/python3 && $(uname -s) == Darwin ]] && ! xcode-select -p >/dev/null 2>&1 && continue
    pyok "$c" && { echo "$c"; return; }
  done
}

fetch_python() {
  local os arch triple file sum
  os=$(uname -s); arch=$(uname -m)
  [[ $arch == arm64 ]] && arch=aarch64
  case "$os-$arch" in
    Darwin-aarch64) triple=aarch64-apple-darwin; sum=36a3944fac60849b70a557f7b3ae6bbe71ffd8776a903b836e9517067de83f65;;
    Darwin-x86_64)  triple=x86_64-apple-darwin; sum=67787e702e1deee0e5b718668371b122ae3df669298890c47a5a1b03874b1607;;
    Linux-aarch64)  triple=aarch64-unknown-linux-gnu; sum=75e8448caee1ad84d8ed3b923e7f48046da746b5f944acc9ff0834b5d27d4f67;;
    Linux-x86_64)   triple=x86_64-unknown-linux-gnu; sum=9c494efad4224aa6f6ed2e0083ff26abd2a743c6698451fd99758974b453a617;;
    *) echo "No bundled Python for $os-$arch. Install Python 3.10+ and re-run."; exit 1;;
  esac
  file="cpython-${PY_VER}+${PY_TAG}-${triple}-install_only_stripped.tar.gz"
  echo "Python 3.10+ not found - downloading standalone Python ${PY_VER} (one time, ~20 MB)..."
  mkdir -p .tools
  download "https://github.com/astral-sh/python-build-standalone/releases/download/${PY_TAG}/${file}" .tools/python.tgz \
    || { echo "Python download failed. Install Python 3.10+ and re-run."; exit 1; }
  local got; got=$(sha256 .tools/python.tgz)
  [[ $got == "$sum" ]] || { rm -f .tools/python.tgz; echo "Python download checksum mismatch."; exit 1; }
  rm -rf .tools/python && tar -xzf .tools/python.tgz -C .tools && rm -f .tools/python.tgz
}

if [[ ! -x .venv/bin/python ]]; then
  PYBIN=$(find_python || true)
  if [[ -z $PYBIN ]]; then fetch_python; PYBIN=$PWD/.tools/python/bin/python3; fi
  echo "creating .venv with $PYBIN ..."
  "$PYBIN" -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -r requirements.txt || { rm -rf .venv; echo "pip install failed."; exit 1; }
elif ! .venv/bin/python -c "import tree_sitter" 2>/dev/null; then
  .venv/bin/python -m pip install -q -r requirements.txt || exit 1
fi

if ! command -v scc >/dev/null; then
  if [[ ! -x .tools/scc ]]; then
    echo "downloading scc..."
    os=$(uname -s); arch=$(uname -m)
    [[ $arch == aarch64 ]] && arch=arm64
    mkdir -p .tools
    download "https://github.com/boyter/scc/releases/download/v3.7.0/scc_${os}_${arch}.tar.gz" .tools/scc.tgz \
      && tar -xzf .tools/scc.tgz -C .tools scc \
      || { echo "scc download failed. Install it from https://github.com/boyter/scc"; exit 1; }
    rm -f .tools/scc.tgz
  fi
  export PATH="$PWD/.tools:$PATH"
fi

# svn: there is no official portable build, so take conda-forge's with micromamba (a single file). Only .tools changes.
fetch_svn() {
  local plat sum mm=.tools/micromamba
  case "$(uname -s)-$(uname -m)" in
    Darwin-arm64)  plat=osx-arm64; sum=488515013ecdeb3756bb81439a58d612866abecd0b3f3bbbc69de5e31a04efff;;
    Darwin-x86_64) plat=osx-64; sum=0d6a447ffb45a422089b10da0ee284a975e3c511e8445d561ce527626c542324;;
    Linux-aarch64) plat=linux-aarch64; sum=5f052d6b83c48b49cadd4a1819600835e8d9d33052879a9b68c9880de90e4b07;;
    Linux-x86_64)  plat=linux-64; sum=73ffc9f5294c552c6abf3c647a014e3076a19e6dccd01286302e923a1cba9d1d;;
    *) return 1;;
  esac
  echo "downloading svn (one time)..."
  mkdir -p .tools/bin
  download "https://github.com/mamba-org/micromamba-releases/releases/download/2.10.0-1/micromamba-${plat}" "$mm" || return 1
  [[ $(sha256 "$mm") == "$sum" ]] || { rm -f "$mm"; echo "micromamba download checksum mismatch."; return 1; }
  chmod +x "$mm"
  rm -rf .tools/svn
  "$mm" create -y -q --no-rc -r "$PWD/.tools/mamba" -p "$PWD/.tools/svn" --override-channels -c conda-forge subversion=1.14.5 \
    || { rm -rf .tools/svn .tools/mamba "$mm"; return 1; }
  rm -rf .tools/mamba "$mm"
  # only svn goes on PATH, not the other programs that came with it
  printf '%s\n' '#!/bin/sh' 'exec "$(dirname "$0")/../svn/bin/svn" "$@"' > .tools/bin/svn
  chmod +x .tools/bin/svn
}
have_svn() { svn --version --quiet >/dev/null 2>&1; }
if ! have_svn; then
  export PATH="$PWD/.tools/bin:$PATH"
  have_svn || fetch_svn || true
  hash -r
  have_svn || echo "note: svn could not be set up, so Subversion projects cannot be read. Check the internet connection and re-run."
fi

# p4 (Perforce): Perforce's own client is one file. Only .tools changes; without it the page still opens.
fetch_p4() {
  local dir sum
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)  dir=linux26x86_64; sum=8fdaee81e28b5a46e0c241acd97ddeceea388af374cadd57221c2e01b4cb0489;;
    Linux-aarch64) dir=linux26aarch64; sum=b533066632ba80a7a39699d698b89e114af86805c4f3a6c6b40242c5afabdbe3;;
    Darwin-arm64)  dir=macosx12arm64; sum=1e7a08f69ac5e73dc765ea6956684b6a85c54e30222a596693c9b643ea6846d3;;
    *) echo "Perforce publishes no p4 r25.2 for $(uname -s) $(uname -m). Install p4 yourself, or use run-docker."; return 1;;
  esac
  echo "downloading p4, the Perforce client r25.2 (one time, ~12 MB)..."
  mkdir -p .tools/bin
  download "https://cdist2.perforce.com/perforce/r25.2/bin.${dir}/p4" .tools/bin/p4.download || {
    rm -f .tools/bin/p4.download
    echo "p4 could not be downloaded: cdist2.perforce.com is blocked or this computer is offline."
    return 1; }
  [[ $(sha256 .tools/bin/p4.download) == "$sum" ]] || {
    rm -f .tools/bin/p4.download
    echo "The downloaded p4 does not match the SHA-256 it should have, so it was not used. Perforce may have replaced the file."
    return 1; }
  chmod +x .tools/bin/p4.download && mv .tools/bin/p4.download .tools/bin/p4
}
have_p4() { p4 -V >/dev/null 2>&1; }
if ! have_p4; then
  export PATH="$PWD/.tools/bin:$PATH"
  hash -r
  have_p4 || fetch_p4 || true
  hash -r
  have_p4 || echo "note: p4 is missing, so Perforce projects cannot be read. Allow cdist2.perforce.com, or install p4, and re-run."
fi

# Mercurial: installed into .venv on its own (also into an existing .venv). Without it the page still opens.
have_hg() { .venv/bin/python -c 'import mercurial.util' >/dev/null 2>&1; }
if ! have_hg; then
  echo "installing Mercurial 7.2.6 into .venv (one time, every file checked against its SHA-256)..."
  .venv/bin/python -m pip install -q --disable-pip-version-check --require-hashes -r requirements-hg.txt || true
  have_hg || echo "note: Mercurial could not be installed (offline, or pypi.org blocked), so Mercurial repositories cannot be read. The page opens anyway; re-run to retry."
fi

# cm (Plastic): Unity's installer is large and needs admin rights, so ask first.
fetch_cm() {
  local ver=11.0.16.10371 dir rc=0
  dir=$(mktemp -d)
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)
      command -v apt-get >/dev/null || { echo "Unity's client is set up here only on Debian / Ubuntu. Use run-docker.sh for Plastic."; rm -rf "$dir"; return 1; }
      { download "https://www.plasticscm.com/plasticrepo/stable/debian/amd64/plasticscm-client-core_${ver}_amd64.deb" "$dir/plastic.deb" \
        && [[ $(sha256 "$dir/plastic.deb") == f273cb607362165b4de489af3aa116d62f38ff3f3773cc481de1f8d188d2c524 ]] \
        && chmod 755 "$dir" && sudo apt-get update -q && sudo apt-get install -y "$dir/plastic.deb"; } || rc=1;;
    Darwin-*)
      # no published checksum: macOS checks the maker's signature instead
      { download "https://www.plasticscm.com/download/downloadinstaller/${ver}/plasticscm/macosx/cloudedition" "$dir/plastic.zip" \
        && unzip -q "$dir/plastic.zip" -d "$dir" && pkgutil --check-signature "$dir"/*.pkg >/dev/null \
        && sudo installer -pkg "$dir"/*.pkg -target /; } || rc=1;;
    *) echo "Unity has no Plastic client for this computer."; rc=1;;
  esac
  rm -rf "$dir"
  return $rc
}
if ! command -v cm >/dev/null && [[ ${SETUP_PLASTIC:-} != 0 ]]; then
  answer=n
  if [[ ${SETUP_PLASTIC:-} == 1 ]]; then answer=y
  elif [[ ! -e .tools/no-plastic && -t 0 ]]; then
    echo "Plastic SCM projects need Unity's client (cm; 60 MB on Linux, 530 MB on macOS; asks for your password). Subversion does not."
    read -r -t 30 -p "Install it now? [y/N, N after 30 seconds] " answer || echo
    [[ $answer == [yY]* ]] || { mkdir -p .tools; echo "Delete this file to be asked about the Plastic client again." > .tools/no-plastic; }
  fi
  if [[ $answer == [yY]* ]]; then
    fetch_cm || echo "The Plastic client was not installed. Get it from https://www.plasticscm.com/download, or use run-docker."
    hash -r
  fi
fi

echo "starting UI  (Ctrl+C to stop)"
PYTHONUNBUFFERED=1 exec .venv/bin/python game_profiler.py --ui "$@"
