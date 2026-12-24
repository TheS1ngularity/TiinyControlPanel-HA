#!/usr/bin/env bash
# Tell Home Assistant something about this repository: tools/notify_ha.sh TITLE MESSAGE [LINK]
#
# Posts {"title", "message", "url"} as JSON to the webhook address in $HA_WEBHOOK_URL (a GitHub secret). The webhook must
# allow POST and calls from outside the local network ("Only accessible from the local network" switched off).
# Without the secret it only prints a warning, so the workflows also run in forks and before it is set up.
# A webhook that can't be reached fails the step, and GitHub then e-mails the repository owner about the failed run.
#
# The log of a public repository is public and GitHub hides only the complete address, so curl's own messages, which can
# name the host, are not shown. curl reads the address from standard input, which keeps it out of the process list.
set -euo pipefail

title="${1:?title}" message="${2:?message}" link="${3:-}"
address="${HA_WEBHOOK_URL:-}"
address="${address//[[:space:]]/}"
if [ -z "$address" ]; then
  echo "::warning::HA_WEBHOOK_URL is not set, so Home Assistant was not told: $title"
  exit 0
fi
payload="$(jq -n --arg title "$title" --arg message "$message" --arg url "$link" '{title: $title, message: $message, url: $url}')"
failed=0
status="$(printf 'url = "%s"\n' "$address" |
  curl --config - --fail --silent --max-time 20 --retry 2 --output /dev/null --write-out '%{http_code}' \
       -H "Content-Type: application/json" --data-binary "$payload" 2> /dev/null)" || failed=$?
if [ "$failed" != 0 ]; then
  echo "::error::Home Assistant was not told: $title (curl error $failed, HTTP status ${status:-none})"
  exit 1
fi
echo "Sent to Home Assistant: $title"
echo "It gives the same answer when the webhook is unknown or local only, so only the notification itself proves it arrived."
