#!/bin/sh
set -e

PUID=${PUID:-1000}
PGID=${PGID:-1000}

if ! getent group "$PGID" >/dev/null 2>&1; then
    groupadd -g "$PGID" musicmon
fi
GROUP_NAME=$(getent group "$PGID" | cut -d: -f1)

if ! getent passwd "$PUID" >/dev/null 2>&1; then
    useradd -u "$PUID" -g "$GROUP_NAME" -M -s /usr/sbin/nologin musicmon
fi
USER_NAME=$(getent passwd "$PUID" | cut -d: -f1)

DATA_DIR=${DATA_DIR:-/config}
mkdir -p "$DATA_DIR"
chown "$PUID:$PGID" "$DATA_DIR" 2>/dev/null || true

echo "Starting musicmon as ${USER_NAME}:${GROUP_NAME} (${PUID}:${PGID})"
exec gosu "$PUID":"$PGID" "$@"
