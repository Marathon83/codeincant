#!/bin/bash
# Kept for old instructions — the frontend deploy now lives in deploy.sh.
exec bash "$(dirname "$0")/deploy.sh" --frontend-only "$@"
