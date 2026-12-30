#!/bin/bash
set -eu
umask 077
exec python3 -I -B -S "$(dirname "$0")/installer.py" "$@"
