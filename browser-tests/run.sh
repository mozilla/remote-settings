#!/usr/bin/env bash
set -eo pipefail

pytest --browser firefox --timeout=120 -v \
  --tracing=retain-on-failure --screenshot=only-on-failure "$@"
