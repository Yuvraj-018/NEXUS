#!/bin/sh
set -e

ollama serve &
SERVER_PID=$!

until ollama list > /dev/null 2>&1; do
  sleep 1
done

ollama pull "${EMBEDDING_MODEL:-nomic-embed-text}"

if [ "${OLLAMA_PULL_LLM:-true}" = "true" ]; then
  ollama pull "${OLLAMA_LLM_MODEL:-qwen2.5:7b}"
fi

wait "$SERVER_PID"
