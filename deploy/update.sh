#!/usr/bin/env bash
set -Eeuo pipefail

base=/opt/oracle-automations
cd "$base"
exec 9>"$base/update.lock"
flock -n 9 || exit 0

reapply=${1:-}
if [[ -n "$reapply" && "$reapply" != --reapply ]]; then
  echo 'Usage: update.sh [--reapply]' >&2
  exit 2
fi
git -C repo fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
revision=$(git -C repo rev-parse refs/remotes/origin/main)
previous=$(readlink current 2>/dev/null || true)
if [[ "$previous" == "releases/$revision" && -z "$reapply" ]]; then
  exit 0
fi
if [[ -f failed-revision && $(<failed-revision) == "$revision" && -z "$reapply" ]]; then
  exit 0
fi

release="releases/$revision"
stage=''
trap 'if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi' EXIT

compose() {
  local commit=$1
  shift
  HUB_REVISION="$commit" docker compose --project-name oracle-automations \
    --env-file "$base/runtime.env" --file "$base/releases/$commit/compose.yaml" "$@"
}

prepare() {
  if [[ ! -d "$release" ]]; then
    stage=$(mktemp -d "$base/releases/.stage.XXXXXXXX") || return 1
    git -C repo archive "$revision" | tar -x -C "$stage" || return 1
    mv -- "$stage" "$release" || return 1
    stage=''
  fi
  compose "$revision" config --quiet || return 1
  if ! docker image inspect "oracle-automations:$revision" >/dev/null 2>&1; then
    docker build --tag "oracle-automations:$revision" "$release" || return 1
  fi
  docker run --rm --network none "oracle-automations:$revision" validate
}

echo "Preparing $revision"
if ! prepare; then
  echo "Validation or build failed for $revision. The active containers were left running." >&2
  printf '%s\n' "$revision" > failed-revision
  exit 1
fi

if compose "$revision" up -d --wait --wait-timeout 65; then
  next_link="$base/.current-$$"
  ln -s -- "$release" "$next_link"
  mv -Tf -- "$next_link" current
  rm -f -- failed-revision
  echo "Deployed $revision"
  exit 0
fi

printf '%s\n' "$revision" > failed-revision
echo "Deployment failed for $revision." >&2
compose "$revision" logs --tail 30 >&2 || true
if [[ -n "$previous" && "$previous" != "$release" ]]; then
  echo "Restoring ${previous#releases/}" >&2
  compose "${previous#releases/}" up -d --wait --wait-timeout 65
elif [[ -z "$previous" ]]; then
  compose "$revision" down
fi
exit 1
