#!/bin/bash
# Refreshes /run/mira-gpu/idle once a second only while the P40 runs nothing but Ollama and the Mira voice service.
# Any other GPU job (BlockCast voices, the local P40 worker, a benchmark) removes the marker, the voice service then
# refuses new work and nano falls back to Pocket. It never stops or touches another GPU user.
set -u
UUID="${MIRA_GPU_UUID:?}"
MARK=/run/mira-gpu/idle
while :; do
  ok=1
  if apps=$(nvidia-smi -i "$UUID" --query-compute-apps=pid,process_name --format=csv,noheader,nounits 2>/dev/null); then
    while IFS=, read -r pid name; do
      pid="${pid//[[:space:]]/}"
      [ -z "$pid" ] && continue
      base="$(basename "$(echo "$name" | xargs)")"
      case "$base" in
        ollama|ollama_llama_server|llama-server) ;;
        *) if ! tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q -- '-m speech.remote_server'; then ok=0; fi ;;
      esac
    done <<< "$apps"
  else
    ok=0
  fi
  if [ "$ok" = 1 ]; then touch "$MARK"; else rm -f "$MARK"; fi
  sleep 1
done
