#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
model_dir="$project_dir/.models"
mkdir -p "$model_dir"

qwen_file="$model_dir/Qwen_Qwen3-1.7B-Q4_K_M.gguf"
qwen_url='https://huggingface.co/bartowski/Qwen_Qwen3-1.7B-GGUF/resolve/main/Qwen_Qwen3-1.7B-Q4_K_M.gguf'
qwen_sha='72c5c3cb38fa32d5256e2fe30d03e7a64c6c79e668ad84057e3bd66e250b24fb'
bge_file="$model_dir/bge-m3-Q5_K_M.gguf"
bge_url='https://huggingface.co/smarttasks/bge-m3-GGUF/resolve/main/bge-m3-Q5_K_M.gguf'
bge_sha='147a7599401886abb7e2b97994e71daebe7116cc793dd8522eb796b3d89294fb'

download_one() {
    local dest="$1" url="$2" expected="$3" actual
    if [[ -f "$dest" ]]; then
        actual="$(shasum -a 256 "$dest" | awk '{print $1}')"
        if [[ "$actual" == "$expected" ]]; then
            echo "Verified $(basename "$dest")"
            return
        fi
        echo "Checksum mismatch for $dest" >&2
        exit 1
    fi
    if [[ -f "$dest.part" ]]; then
        actual="$(shasum -a 256 "$dest.part" | awk '{print $1}')"
        if [[ "$actual" == "$expected" ]]; then
            mv "$dest.part" "$dest"
            echo "Verified $(basename "$dest")"
            return
        fi
    fi
    curl --fail --location --retry 4 --retry-delay 2 --continue-at - --output "$dest.part" "$url"
    actual="$(shasum -a 256 "$dest.part" | awk '{print $1}')"
    if [[ "$actual" != "$expected" ]]; then
        echo "Checksum mismatch for downloaded $dest.part" >&2
        exit 1
    fi
    mv "$dest.part" "$dest"
    echo "Verified $(basename "$dest")"
}

wait_ready() {
    local port="$1" key="$2" tries
    for tries in {1..120}; do
        if curl --silent --fail --max-time 2 --header "Authorization: Bearer $key" "http://127.0.0.1:$port/health" >/dev/null; then
            return
        fi
        sleep 1
    done
    echo "Model server on port $port did not become ready; inspect .models/*.log" >&2
    exit 1
}

start_one() {
    local name="$1" port="$2" model="$3" alias="$4" key="$5"
    shift 5
    local pid_file="$model_dir/$name.pid"
    if [[ -f "$pid_file" ]] && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
        echo "$name already running"
    else
        nohup llama-server --model "$model" --alias "$alias" --host 0.0.0.0 --port "$port" \
            --parallel 1 --threads 2 --api-key "$key" --no-webui "$@" \
            >"$model_dir/$name.log" 2>&1 &
        echo $! > "$pid_file"
    fi
    wait_ready "$port" "$key"
    echo "$name ready on $port"
}

case "${1:-}" in
    download)
        download_one "$qwen_file" "$qwen_url" "$qwen_sha"
        download_one "$bge_file" "$bge_url" "$bge_sha"
        ;;
    up|run)
        command -v llama-server >/dev/null || { echo 'Install llama.cpp first' >&2; exit 1; }
        [[ -f "$project_dir/.env" ]] || { echo 'Run make env first' >&2; exit 1; }
        # Файл .env создается локально и содержит безопасные для оболочки значения token_urlsafe.
        set -a
        source "$project_dir/.env"
        set +a
        download_one "$qwen_file" "$qwen_url" "$qwen_sha"
        download_one "$bge_file" "$bge_url" "$bge_sha"
        start_one qwen 8081 "$qwen_file" qwen3-1.7b-q4 "$LLM_API_KEY" \
            --ctx-size 8192 --reasoning-budget 0
        start_one bge 8082 "$bge_file" bge-m3-q5 "$EMBEDDING_API_KEY" \
            --embedding --pooling cls --ctx-size 2048
        if [[ "$1" == run ]]; then wait; fi
        ;;
    down)
        for name in qwen bge; do
            pid_file="$model_dir/$name.pid"
            if [[ -f "$pid_file" ]]; then
                kill "$(cat "$pid_file")" 2>/dev/null || true
                rm -f "$pid_file"
            fi
        done
        ;;
    status)
        for name in qwen bge; do
            pid_file="$model_dir/$name.pid"
            if [[ -f "$pid_file" ]] && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
                echo "$name running (pid $(cat "$pid_file"))"
            else
                echo "$name stopped"
            fi
        done
        ;;
    *)
        echo "Usage: bash tools/local_models.sh {download|up|run|down|status}" >&2
        exit 2
        ;;
esac
