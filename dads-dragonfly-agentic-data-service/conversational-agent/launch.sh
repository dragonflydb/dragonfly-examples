#!/bin/bash
# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0

# Configuration Variables
# Configuration for the local model server (actually VLLM))
MLX_PORT=6060
#MODEL="mlx-community/gemma-2-27b-4bit"
#MODEL="mlx-community/LFM2.5-8B-A1B-MLX-8bit"
#MODEL="mlx-community/MiniCPM5-1B-OptiQ-4bit"
#MODEL="mlx-community/Phi-3.5-MoE-instruct-8bit"
#MODEL="mlx-community/Qwen3-14B-4bit"
#MODEL="mlx-community/Qwen2.5-Coder-7B-Instruct-4bit"
MODEL="mlx-community/Qwen3.8-27B-4bit"
#MODEL="mlx-community/c4ai-command-r-v01-4bit"
#MODEL="veeceey/Huihui-Devstral-Small-2-24B-Instruct-2512-abliterated-mlx-4bit"
#MODEL="veeceey/Huihui-Qwen3-32B-abliterated-mlx-4bit"
PYTHON_BIN="venv/bin/python"
SERVER_URL="http://localhost:$MLX_PORT/v1/models"
APP_SCRIPT="app.py"

# 1. Define default values for dragonfly and the conversational agent app
WEB_PORT="9026"
DRAGONFLY_URI="redis://localhost:6379"  # use rediss:// instead of redis:// for TLS
LOG_TOOL_CALLS="true"  # set to "true" to print every agent tool call/result to the shell
DFLY_TOOL_MAX_ROUNDS="5"  # max tool-call rounds the agent may take per user turn -- keep in sync with settings.py's default
TOKEN_LIMIT="16384"  # max tokens per LLM response (cut from 24576 -- see REPETITION_PENALTY below)
REPETITION_PENALTY="1.15"  # mitigates greedy-decoding repetition loops on repetitive tool output (e.g. INFO)
TOOL_JSON_NUDGE_ENABLED="false"  # some models fake tool calls as plain-text JSON and need this nudge (web UI "Tool On"); others have solid native tool-calling and don't — depends on MODEL above

# launch.sh -U rediss://user:mypass@mydata.dragonflydb.cloud:6385
# 2. Parse command-line arguments to override defaults
while [[ $# -gt 0 ]]; do
case "$1" in
    --web-port)
      WEB_PORT="$2"
      shift 2
      ;;  # <--- Must have this
    -U)
      DRAGONFLY_URI="$2"
      shift 2
      ;;  # <--- Must have this
    *)
      echo "Unknown argument: $1"
      exit 1
      ;;  # <--- Good practice to have this here too
  esac    # <--- Check that this is spelled correctly
done

# 3. Construct the final APP_ARGS variable
APP_ARGS="--web-port $WEB_PORT -U $DRAGONFLY_URI"

#APP_ARGS="--web-port 9026 -U redis://localhost:7900" # Change this to agent.py if needed
#APP_ARGS="--web-port 9026 -U rediss://user:<giveit>@mydata.dragonflydb.cloud:6385"

export TOOL_CALL_STDOUT_LOG="$LOG_TOOL_CALLS"
export DFLY_TOOL_MAX_ROUNDS
export TOKEN_LIMIT
export REPETITION_PENALTY
export TOOL_JSON_NUDGE_ENABLED


echo "⏳ Waiting for $MODEL to initialize on port $MLX_PORT..."
echo "📊 (You can tail logs via: tail -f vllm_server.log)"

# 2. Health check loop: wait for the server endpoint to become active
while ! curl -s "$SERVER_URL" > /dev/null; do
    sleep 2
done

echo "✅ VLLM - (Model Server) is online and responsive!"

# 3. Launch your primary application code
echo "⚙️ Executing application pipeline: $APP_SCRIPT..."
$PYTHON_BIN "$APP_SCRIPT" $APP_ARGS

# 4. Clean up background services automatically upon application exit
echo "🛑 if running, you may want to shut down background model processes..."
kill $SERVER_PID

