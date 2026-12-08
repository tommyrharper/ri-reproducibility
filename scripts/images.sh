#!/usr/bin/env bash
# Make the images' SIF files, and carry them to a site without Docker.
#
#   scripts/images.sh sif [NAME...]  # Docker host: this tree's images -> SIF_DIR/<name>-<inputs>.sif
#   scripts/images.sh push SITE      # those SIFs -> the site's images/ (its [link])
#   scripts/images.sh export [DIR]   # Docker host: docker save -> DIR/<name>.tar
#   scripts/images.sh import [DIR]   # cluster:     DIR/<name>.tar -> images/<name>.sif
#
# `sif` and `push` name a SIF by what it is built from (ns_sif, defaults.sh),
# so the far side picks it up by name; export/import is the same journey by
# hand, for a host with no link.
#
# The cluster has no Docker, so the Dockerfiles are built elsewhere and their
# images travel as plain `docker save` archives (rsync them into DIR). Apptainer
# builds a SIF from such an archive as an ordinary user; the ENTRYPOINT, ENV
# and labels come across, so `apptainer run wsclean.sif --version` behaves like
# the container did. See docs/cluster.md.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

# shellcheck source=scripts/lib/defaults.sh
source "${REPO_ROOT}/scripts/lib/defaults.sh"

ACTION="${1:-}"
DIR="${2:-${REPO_ROOT}/images/archives}"

# Docker tags as scripts/build.sh names them.
NAMES=(wsclean r2d2 meqtrees polychord)
# Carried when present, skipped when not: only a GPU run needs it.
OPTIONAL_NAMES=(r2d2-cuda)
tag_of() {
  case "$1" in
    wsclean) echo ri-reproducibility/wsclean:v3.7 ;;
    r2d2) echo ri-reproducibility/r2d2:cpu ;;
    r2d2-cuda) echo ri-reproducibility/r2d2:cuda ;;
    meqtrees) echo ri-reproducibility/meqtrees:kern-10 ;;
    polychord) echo ri-reproducibility/polychord:lite ;;
  esac
}

is_optional() {
  local optional
  for optional in "${OPTIONAL_NAMES[@]}"; do
    [ "$1" = "${optional}" ] && return 0
  done
  return 1
}

# The SIF this tree's <name> image becomes, whatever the site's setting.
hashed_sif() { NS_IMAGES_FROM_DOCKER=1 ns_sif "$1"; }

case "${ACTION}" in
  sif)
    [ -n "${APPTAINER}" ] || { echo "FATAL: neither apptainer nor singularity is on PATH" >&2; exit 1; }
    shift
    [ "$#" -gt 0 ] || set -- "${NAMES[@]}"
    mkdir -p "${SIF_DIR}"
    for name in "$@"; do
      [ -n "$(tag_of "${name}")" ] || { echo "FATAL: no image named '${name}'" >&2; exit 1; }
      out="$(hashed_sif "${name}")"
      [ -f "${out}" ] && continue
      # One build at a time per store: the Docker tag is shared by every
      # checkout, so the image must not change between its build and its copy.
      # ponytail: a `./ri build` elsewhere is not held off; lock build.sh too if that bites.
      (
        flock 9
        [ -f "${out}" ] && exit 0
        scripts/build.sh "${name}"
        echo "==> ${out} <- $(tag_of "${name}")"
        mkdir -p "${SIF_DIR}/.tmp"
        APPTAINER_TMPDIR="${SIF_DIR}/.tmp" "${APPTAINER}" build --force "${out}.$$.partial" "docker-daemon://$(tag_of "${name}")" >/dev/null
        mv -f "${out}.$$.partial" "${out}"
      ) 9>"${SIF_DIR}/.lock"
    done
    ;;
  push)
    site="${2:-}"
    link="$(uv run --no-project --python ">=3.11" python scripts/lib/sites.py --link "${site}")" \
      || exit 1
    read -r ssh_host repo <<<"${link}"
    files=()
    for name in "${NAMES[@]}" "${OPTIONAL_NAMES[@]}"; do
      [ ! -f "$(hashed_sif "${name}")" ] || files+=("$(hashed_sif "${name}")")
    done
    [ "${#files[@]}" -gt 0 ] || { echo "FATAL: no SIF of this tree in ${SIF_DIR} - ./ri images sif" >&2; exit 1; }
    rsync -av --partial "${files[@]}" "${ssh_host}:${repo}/images/"
    ;;
  export)
    mkdir -p "${DIR}"
    for name in "${NAMES[@]}" "${OPTIONAL_NAMES[@]}"; do
      if is_optional "${name}" && ! docker image inspect "$(tag_of "${name}")" >/dev/null 2>&1; then
        echo "==> $(tag_of "${name}") not built, skipping (./ri build ${name} for --device cuda)"
        continue
      fi
      # CSD3 is x86_64 throughout. An Apple Silicon host builds arm64 by
      # default (defaults.sh follows `uname -m`), and such a SIF only fails
      # once it is on the cluster; rebuild with DOCKER_DEFAULT_PLATFORM=linux/amd64.
      arch="$(docker image inspect -f '{{.Architecture}}' "$(tag_of "${name}")")"
      if [ "${arch}" != amd64 ] && [ -z "${RI_EXPORT_ANY_ARCH:-}" ]; then
        echo "FATAL: $(tag_of "${name}") is ${arch}, the cluster needs amd64 - DOCKER_DEFAULT_PLATFORM=linux/amd64 ./ri build (RI_EXPORT_ANY_ARCH=1 to export anyway)" >&2
        exit 1
      fi
      echo "==> ${DIR}/${name}.tar <- $(tag_of "${name}")"
      docker save "$(tag_of "${name}")" -o "${DIR}/${name}.tar"
    done
    echo "OK: rsync -avz ${DIR}/ <cluster>:$(realpath --relative-to="${REPO_ROOT}" "${DIR}" 2>/dev/null || echo "${DIR}")/ then ./ri images import"
    ;;
  import)
    [ -n "${APPTAINER}" ] || { echo "FATAL: neither apptainer nor singularity is on PATH" >&2; exit 1; }
    # Unpacking the r2d2 archive needs ~6GB of scratch; keep it beside the
    # output rather than trusting /tmp on a login node.
    export APPTAINER_TMPDIR="${APPTAINER_TMPDIR:-${SIF_DIR}/.tmp}"
    export APPTAINER_CACHEDIR="${APPTAINER_CACHEDIR:-${SIF_DIR}/.cache}"
    mkdir -p "${SIF_DIR}" "${APPTAINER_TMPDIR}" "${APPTAINER_CACHEDIR}"
    for name in "${NAMES[@]}" "${OPTIONAL_NAMES[@]}"; do
      archive="${DIR}/${name}.tar"
      if is_optional "${name}" && [ ! -f "${archive}" ]; then
        continue
      fi
      [ -f "${archive}" ] || { echo "FATAL: ${archive} not found - run 'images export' on the Docker host and rsync ${DIR}/" >&2; exit 1; }
      if [ -f "${SIF_DIR}/${name}.sif" ] && [ ! "${archive}" -nt "${SIF_DIR}/${name}.sif" ]; then
        echo "==> ${SIF_DIR}/${name}.sif is newer than its archive, skipping"
        continue
      fi
      echo "==> ${SIF_DIR}/${name}.sif <- ${archive}"
      # mksquashfs takes every core by default; a shared host (a login node)
      # allows about four, and a job may have its allocation.
      squash=()
      if site_shared_host; then
        squash=(--mksquashfs-args "-processors ${RI_IMPORT_PROCESSORS:-4}")
      fi
      nice "${APPTAINER}" build --force ${squash[@]+"${squash[@]}"} "${SIF_DIR}/${name}.sif" "docker-archive://${archive}"
    done
    rm -rf "${APPTAINER_TMPDIR}"
    echo "OK: images in ${SIF_DIR}"
    ;;
  *)
    echo "usage: $0 sif [NAME...] | push SITE | export [DIR] | import [DIR]" >&2
    exit 1
    ;;
esac
