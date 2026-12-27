#!/usr/bin/env bash
# Launch the game-profiler web UI in Docker on macOS / Linux. The image holds every tool (p4 and Mercurial too; cm
# only on Intel/AMD). Mercurial repositories go in ./hg-repos (LOCAL_HG_REPOS_DIR), mounted read-only.
# Offers to install Docker when it is missing (needs admin rights).
set -euo pipefail
cd "$(dirname "$0")"
os=$(uname -s)

install_docker() {
  if [[ $os == Darwin ]]; then
    local arch=amd64 dmg rc=0
    [[ $(uname -m) == arm64 ]] && arch=arm64
    dmg=$(mktemp -d)/Docker.dmg
    curl -fL "https://desktop.docker.com/mac/main/${arch}/Docker.dmg" -o "$dmg" || return 1
    sudo hdiutil attach "$dmg" -nobrowse -quiet || return 1
    sudo /Volumes/Docker/Docker.app/Contents/MacOS/install || rc=1
    sudo hdiutil detach /Volumes/Docker -quiet || true
    rm -f "$dmg"
    return $rc
  fi
  local script rc=0
  script=$(mktemp)
  if command -v curl >/dev/null; then curl -fsSL https://get.docker.com -o "$script" || rc=1
  else wget -qO "$script" https://get.docker.com || rc=1; fi
  [[ $rc == 0 ]] && { sudo sh "$script" || rc=1; }
  rm -f "$script"
  return $rc
}

[[ $os == Darwin ]] && export PATH="$PATH:/usr/local/bin:/Applications/Docker.app/Contents/Resources/bin"
if ! command -v docker >/dev/null; then
  echo "Docker is not installed. It is a large download and asks for your password."
  [[ $os == Darwin ]] && echo "Docker Desktop has its own licence; larger companies need a paid plan (https://www.docker.com/pricing)."
  answer=n; read -r -p "Install it now? [y/N] " answer || true
  [[ $answer == [yY]* ]] || { echo "Nothing installed. Without Docker, use run.sh."; exit 1; }
  install_docker || { echo "Docker was not installed. See https://docs.docker.com/get-docker/"; exit 1; }
  hash -r
fi

docker=(docker)
if ! docker info >/dev/null 2>&1; then
  if [[ $os == Darwin ]]; then
    echo "starting Docker Desktop (accept its terms if it asks)..."
    open -a Docker || true
    for _ in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 3; done
  else
    docker=(sudo docker)  # not in the docker group, or the service is stopped
    "${docker[@]}" info >/dev/null 2>&1 || sudo systemctl start docker || true
  fi
  "${docker[@]}" info >/dev/null 2>&1 || { echo "Docker is not running. Start it, then run this file again."; exit 1; }
fi

"${docker[@]}" compose up -d --build
url="http://$("${docker[@]}" compose port game-profiler 8766)"
echo "UI is on $url  (stop it with: docker compose down)"
if [[ $os == Darwin ]]; then open "$url"; elif command -v xdg-open >/dev/null; then xdg-open "$url" >/dev/null 2>&1 || true; fi
