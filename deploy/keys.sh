#!/usr/bin/env bash
# Put the server's own keys in .env. What you type is not shown. Press Enter to leave one as it is.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
for name in DEEPSEEK_API_KEY TAVILY_API_KEY; do
  read -rsp "Paste $name and press Enter: " value; echo
  value="$(printf %s "$value" | tr -d '[:space:]')"
  if [ -n "$value" ]; then
    { grep -v "^$name=" .env || true; echo "$name=$value"; } > .env.new && mv .env.new .env
    echo "  saved"
  else echo "  left as it was"; fi
done
sudo systemctl restart jarvis-cloud
echo "Done. Jarvis restarted in the cloud."
