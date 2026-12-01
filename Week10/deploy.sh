#!/usr/bin/env bash
set -Eeuo pipefail

sha=${1:-}
repository=${2:-${IMAGE_REPOSITORY:-}}
if [[ ! $sha =~ ^[0-9a-f]{40}$ || ! $repository =~ ^ghcr\.io/[a-z0-9_./-]+$ ]]; then
    echo "Usage: $0 <40-character Git SHA> <ghcr.io/owner/repo/image>" >&2
    exit 2
fi

image="$repository:$sha"
name=week10-social-api
previous="${name}-previous"
volume=week10-social-data
env_file=${WEEK10_ENV_FILE:-$HOME/.config/week10/api.env}
port=${WEEK10_PORT:-8000}
health_url="http://127.0.0.1:$port/healthz"

[[ -r $env_file ]] || { echo "Cannot read environment file: $env_file" >&2; exit 2; }
exec 9>"$HOME/.week10-deploy.lock"
flock -n 9 || { echo "Another deployment is running" >&2; exit 2; }

wait_for_health() {
    local attempt code
    for ((attempt = 1; attempt <= 30; attempt++)); do
        code=$(curl --silent --output /dev/null --max-time 2 --write-out '%{http_code}' "$health_url") || code=000
        [[ $code == 200 ]] && return 0
        sleep 1
    done
    return 1
}

if docker container inspect "$previous" >/dev/null 2>&1; then
    echo "Resolve the existing recovery container $previous before deploying." >&2
    exit 1
fi

docker pull "$image"
# Use the pulled ID even if the remote tag changes during this deployment.
image_id=$(docker image inspect --format '{{.Id}}' "$image")
docker volume create "$volume" >/dev/null
options=(--env-file "$env_file" --env APP_ENV=production --env FLASK_DEBUG=0
         --env DATABASE_URL=sqlite:////data/baseline.db
         --mount "type=volume,source=$volume,target=/data")

# A named volume receives the non-root ownership of /data on first mount.
docker run --rm "${options[@]}" "$image_id" python seed.py --init-db

candidate_started=0
previous_saved=0
rollback() {
    local status=$?
    trap - EXIT
    (( status != 0 )) || return 0
    if (( candidate_started )) && docker container inspect "$name" >/dev/null 2>&1; then
        docker rm -f "$name" >/dev/null || exit "$status"
    fi
    if (( previous_saved )); then
        if docker rename "$previous" "$name" && docker start "$name" >/dev/null && wait_for_health; then
            echo "Rollback restored the previous container." >&2
        else
            echo "Rollback could not restore health. Inspect $name and $previous." >&2
        fi
    fi
    exit "$status"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if docker container inspect "$name" >/dev/null 2>&1; then
    docker rename "$name" "$previous"
    previous_saved=1
    docker stop "$previous" >/dev/null
fi

candidate_started=1
docker run --detach --name "$name" --restart unless-stopped \
    --publish "127.0.0.1:$port:8000" "${options[@]}" "$image_id" >/dev/null
if ! wait_for_health; then
    echo "Health check failed for $image." >&2
    docker logs --tail 30 "$name" >&2 || true
    exit 1
fi

trap - EXIT INT TERM
if (( previous_saved )); then
    docker rm "$previous" >/dev/null
fi
echo "Deployed $image. GET /healthz returned HTTP 200."
