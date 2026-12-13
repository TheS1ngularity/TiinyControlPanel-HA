#!/usr/bin/env bash
# Tell Home Assistant something about this repository: tools/notify_ha.sh TITLE MESSAGE [LINK]
#
# Posts {"title", "message", "url"} as JSON to the webhook address in $HA_WEBHOOK_URL (a GitHub secret).
# Without that secret it only prints a warning, so the workflows also run in forks and before it is set up.
# A webhook that can't be reached fails the step, and GitHub then e-mails the repository owner about the failed run.
set -euo pipefail

title="${1:?title}" message="${2:?message}" link="${3:-}"
if [ -z "${HA_WEBHOOK_URL:-}" ]; then
  echo "::warning::HA_WEBHOOK_URL is not set, so Home Assistant was not told: $title"
  exit 0
fi
jq -n --arg title "$title" --arg message "$message" --arg url "$link" '{title: $title, message: $message, url: $url}' |
  curl --fail --silent --show-error --max-time 20 --retry 2 \
       -H "Content-Type: application/json" --data-binary @- "$HA_WEBHOOK_URL" > /dev/null
echo "Home Assistant told: $title"
