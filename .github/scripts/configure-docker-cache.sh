#!/usr/bin/env bash
# Run only on an ephemeral GitHub-hosted CI runner before using Docker.
set -euo pipefail

daemon_config=/etc/docker/daemon.json
updated_config=$(mktemp)
trap 'rm -f "$updated_config"' EXIT

if sudo test -f "$daemon_config"; then
    sudo cat "$daemon_config"
else
    printf '{}\n'
fi | jq '
    .["registry-mirrors"] |= (
        ["https://mirror.gcr.io"] + ((. // []) | map(select(. != "https://mirror.gcr.io")))
    )
' > "$updated_config"

sudo dockerd --validate --config-file "$updated_config"
sudo install -m 0600 "$updated_config" "$daemon_config"
sudo systemctl restart docker
docker info --format '{{json .RegistryConfig.Mirrors}}'
