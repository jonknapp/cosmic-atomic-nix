#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: IMAGE_REPO=ghcr.io/you/cosmic-atomic-nix $0 [--no-push]" >&2
}

push=1
for arg in "$@"; do
  case "${arg}" in
    --no-push) push=0 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 1 ;;
  esac
done

# Full image reference the build is published to.
image_repo="${IMAGE_REPO:-ghcr.io/CHANGE_ME/cosmic-atomic-nix}"
tag="${TAG:-latest}"
image="${image_repo}:${tag}"

if [[ "${image_repo}" == *CHANGE_ME* ]]; then
  echo "Set IMAGE_REPO, e.g. IMAGE_REPO=ghcr.io/you/cosmic-atomic-nix $0" >&2
  exit 1
fi

# The build copies container/cosign.pub into the image, so it is always needed.
if [[ ! -f container/cosign.pub ]]; then
  echo "Missing container/cosign.pub. Run 'nix run .#cosign -- generate-key-pair', then copy cosign.pub to container/." >&2
  exit 1
fi

if [[ "${push}" -eq 1 && ! -f cosign.key ]]; then
  echo "Missing cosign.key in the project root (needed to sign). Use --no-push to build only." >&2
  exit 1
fi

# Both are needed to verify the base image below, even with --no-push.
for tool in cosign skopeo; do
  if ! command -v "${tool}" >/dev/null; then
    echo "${tool} is not on PATH. Run this from 'nix develop'." >&2
    exit 1
  fi
done

# Check the upstream base image is signed by Fedora's unofficial Atomic
# Desktops CI before building on it, exactly as CI does. The tag is resolved
# to a digest once and the build is pinned to it: verifying the tag and then
# letting the build resolve the tag again would check one image and build
# another, because the tag is mutable and upstream republishes it.
#
# The digest is taken from the raw manifest the tag points to, which is what
# cosign resolves a tag to. `podman image inspect --format '{{.Digest}}'` is
# not used: for a multi-arch tag it can report the per-platform manifest
# rather than the manifest list the signature is attached to.
base_repo="${BASE_REPO:-quay.io/fedora-ostree-desktops/cosmic-atomic}"
base_tag="${BASE_TAG:-45}"
base_digest="sha256:$(skopeo inspect --raw "docker://${base_repo}:${base_tag}" \
  | sha256sum | cut -d' ' -f1)"
base_pinned="${base_repo}@${base_digest}"
cosign verify --key container/quay-fedora-ostree-desktops.pub "${base_pinned}"

# Pull the verified digest itself, into root storage where the build runs.
sudo podman pull "${base_pinned}"

# sudo is needed so rpm-ostree can use the image from root's container storage.
# --pull=never: base_pinned was just pulled and verified, so pulling again
# here could only replace it with something unverified.
sudo podman build --pull=never \
  --build-arg "BASE_IMAGE=${base_pinned}" \
  --build-arg "IMAGE_REPO=${image_repo}" \
  -t "${image}" container/

# Copy the package list into a label for cosmic-atomic-nix-diff. Runs before
# the push so the signed digest covers the label.
sudo "$(dirname "$0")/add-package-label.sh" "${image}"

if [[ "${push}" -eq 0 ]]; then
  printf '\nBuilt %s (not pushed or signed)\n' "${image}"
  printf 'Rebase the host with:\n  rpm-ostree rebase ostree-unverified-image:containers-storage:%s\n' "${image}"
  exit 0
fi

digestfile="$(mktemp)"
trap 'rm -f "${digestfile}"' EXIT

# Log in first, once: sudo podman login ghcr.io
sudo podman push "${image}" --digestfile "${digestfile}"
digest="$(cat "${digestfile}")"

# Signs the pushed digest and records the signature in the public Rekor
# transparency log, so every use of the key is auditable. --yes accepts
# Rekor's immutable-record terms non-interactively (the entry contains the
# image digest and public key, nothing personal). Log in first, once:
# cosign login ghcr.io
#
# cosign 3 turned on the new bundle format and the TUF signing config by
# default. Both are turned back off here: the signature has to be a legacy
# `sha256-<digest>.sig` attachment for skopeo/bootc to find it. CI runs this
# same cosign (from the flake) with the same flags.
cosign sign --yes --key cosign.key \
  --use-signing-config=false --new-bundle-format=false \
  "${image_repo}@${digest}"
cosign verify --key container/cosign.pub "${image_repo}@${digest}"

printf '\nSigned %s@%s\n' "${image_repo}" "${digest}"
printf 'Rebase the host with:\n  rpm-ostree rebase ostree-image-signed:docker://%s:%s\n' "${image_repo}" "${tag}"
