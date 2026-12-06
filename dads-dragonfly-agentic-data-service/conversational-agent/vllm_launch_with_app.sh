#!/bin/bash
# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0

# Configuration Variables
MLX_PORT=6060
MODEL="mlx-community/Qwen3.8-27B-4bit"
#MODEL="mlx-community/gemma-2-27b-4bit"
#MODEL="mlx-community/LFM2.5-8B-A1B-MLX-8bit"
#MODEL="mlx-community/MiniCPM5-1B-OptiQ-4bit"
#MODEL="mlx-community/Phi-3.5-MoE-instruct-8bit"
#MODEL="mlx-community/Qwen3-14B-4bit"
#MODEL="mlx-community/Qwen2.5-Coder-7B-Instruct-4bit"
#MODEL="mlx-community/c4ai-command-r-v01-4bit"
#MODEL="veeceey/Huihui-Devstral-Small-2-24B-Instruct-2512-abliterated-mlx-4bit"
#MODEL="veeceey/Huihui-Qwen3-32B-abliterated-mlx-4bit"
PYTHON_BIN="venv/bin/python"
SERVER_URL="http://localhost:$MLX_PORT/v1/models"

# Trap handler for graceful shutdown
cleanup() {
    echo -e "\n🛑 Catching exit signal... Shutting down background model processes..."
    if [ -n "$SERVER_PID" ]; then
        kill $SERVER_PID 2>/dev/null
    fi
    exit 0
}
trap cleanup SIGINT SIGTERM

echo "🚀 Starting Native Apple Silicon Stack..."

# 1. Spin up the vllm server in the background
#source ./venv//bin/activate  

uvx --with vllm-mlx vllm-mlx serve "$MODEL"  --port "$MLX_PORT" --prefill-step-size 2048 --cache-memory-percent 0.45 --max-kv-size 65536 --enable-auto-tool-choice --tool-call-parser qwen --continuous-batching > vllm_server.log 2>&1 &

SERVER_PID=$!

echo "⏳ Waiting for $MODEL to initialize on port $MLX_PORT..."
echo "📊 (You can tail logs via: tail -f vllm_server.log)"

# 2. Health check loop: wait for the server endpoint to become active
while ! curl -s "$SERVER_URL" > /dev/null; do
    # Check if the process died unexpectedly mid-boot
    if ! kill -0 $SERVER_PID 2>/dev/null; then
        echo "❌ Error: Server failed to start. Check vllm_server.log for details."
        exit 1
    fi
    sleep 2
done

echo "✅ Server is online and responsive!"
# 4. Clean up background services automatically upon application exit
read -p  "hit enter to shutdown the vllm-mlx server ..."

echo "🛑 Shutting down background model processes..."
kill $SERVER_PID

