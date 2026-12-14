"""Real-time inference gateway for Triton and vLLM."""
from __future__ import annotations

import asyncio
import io
import json
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import jwt
import numpy as np
import tritonclient.http.aio as triton_http
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from PIL import Image, UnidentifiedImageError
from prometheus_fastapi_instrumentator import Instrumentator

app = FastAPI(title="Real-time Inference Gateway")
Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)

TIMEOUT = float(os.getenv("GATEWAY_TIMEOUT", "5"))
CHAT_TIMEOUT = float(os.getenv("CHAT_TIMEOUT", "120"))
CV_MODEL = os.getenv("CV_MODEL", "")
LLM_MODEL = os.getenv("LLM_MODEL", "Qwen2.5-1.5B-Instruct")
# В данном compose vLLM запускается с
# --served-model-name Qwen/${LLM_MODEL}, поэтому API ожидает имя с префиксом.
VLLM_SERVED_MODEL = LLM_MODEL if LLM_MODEL.startswith("Qwen/") else f"Qwen/{LLM_MODEL}"
TRITON_URL = os.getenv("TRITON_URL", "http://triton:8000").rstrip("/")
VLLM_URL = os.getenv("VLLM_URL", "http://vllm:8000").rstrip("/")
VLLM_API_URL = VLLM_URL if VLLM_URL.endswith("/v1") else f"{VLLM_URL}/v1"
VLLM_ROOT_URL = VLLM_URL[:-3] if VLLM_URL.endswith("/v1") else VLLM_URL
TRITON_METRICS_URL = os.getenv("TRITON_METRICS_URL", "http://triton:8002/metrics")
VLLM_METRICS_URL = os.getenv("VLLM_METRICS_URL", f"{VLLM_ROOT_URL}/metrics")
NODE_METRICS_URL = os.getenv(
    "NODE_METRICS_URL",
    os.getenv("NODE_EXPORTER_URL", "http://node-exporter:9100/metrics"),
)
JWT_SECRET = os.getenv("JWT_SECRET", "")

_bearer = HTTPBearer(auto_error=False)
IMAGENET_LABELS = Path(__file__).with_name("imagenet_classes.txt").read_text(encoding="utf-8").splitlines()
_PREPROCESS = {
    "resnet50": (256, Image.Resampling.BILINEAR),
    "efficientnet_b0": (256, Image.Resampling.BICUBIC),
    "mobilenet_v3_large": (232, Image.Resampling.BILINEAR),
    "convnext_tiny": (236, Image.Resampling.BICUBIC),
}
_MEAN = np.asarray([0.485, 0.456, 0.406], dtype=np.float32)[:, None, None]
_STD = np.asarray([0.229, 0.224, 0.225], dtype=np.float32)[:, None, None]


def require_auth(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> dict[str, Any]:
    """Validate signature, algorithm and standard claims (including exp)."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not JWT_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        return jwt.decode(credentials.credentials, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Unauthorized") from exc


def _prepare_image(raw: bytes) -> np.ndarray:
    if not raw:
        raise ValueError("Empty image")
    try:
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            image = source.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("Invalid image") from exc

    resize_size, interpolation = _PREPROCESS.get(CV_MODEL, (256, Image.Resampling.BILINEAR))
    width, height = image.size
    resized = ((resize_size, int(height * resize_size / width)) if width <= height
               else (int(width * resize_size / height), resize_size))
    image = image.resize(resized, interpolation)
    left, top = (image.width - 224) // 2, (image.height - 224) // 2
    image = image.crop((left, top, left + 224, top + 224))
    tensor = np.asarray(image, dtype=np.float32).transpose(2, 0, 1) / 255.0
    return np.ascontiguousarray((tensor - _MEAN) / _STD, dtype=np.float32)


def _top_five(logits: np.ndarray) -> list[dict[str, int | str | float]]:
    logits = np.asarray(logits, dtype=np.float64).reshape(-1)
    if logits.size != len(IMAGENET_LABELS):
        raise ValueError(f"Expected {len(IMAGENET_LABELS)} logits, got {logits.size}")
    probabilities = np.exp(logits - logits.max())
    probabilities /= probabilities.sum()
    indices = np.argsort(probabilities)[-5:][::-1]
    return [{"class_id": int(i), "label": IMAGENET_LABELS[i], "score": float(probabilities[i])} for i in indices]


async def _proxy_metrics(url: str) -> Response:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Backend unavailable") from exc
    return Response(content=response.content, media_type="text/plain")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/triton/health")
async def triton_health() -> dict[str, str | bool]:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.get(f"{TRITON_URL}/v2/health/ready")
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Triton is not ready") from exc
    return {"backend": "triton", "ready": True, "model": CV_MODEL}


@app.get("/vllm/health")
async def vllm_health() -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.get(f"{VLLM_API_URL}/models")
            response.raise_for_status()
            data = response.json()
        models = [str(item["id"]).rsplit("/", 1)[-1] for item in data["data"]]
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="vLLM is not ready") from exc
    return {"backend": "vllm", "ready": True, "models": models}


@app.get("/metrics/triton")
async def metrics_triton() -> Response:
    return await _proxy_metrics(TRITON_METRICS_URL)


@app.get("/metrics/vllm")
async def metrics_vllm() -> Response:
    return await _proxy_metrics(VLLM_METRICS_URL)


@app.get("/metrics/node")
async def metrics_node() -> Response:
    return await _proxy_metrics(NODE_METRICS_URL)


@app.get("/info")
async def info(_: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
    return {
        "student": {"name": os.getenv("STUDENT_NAME", ""), "email": os.getenv("STUDENT_EMAIL", "")},
        "models": {"vision": CV_MODEL, "llm": VLLM_SERVED_MODEL},
        "gpu": os.getenv("GPU_NAME", "Unknown GPU"),
        "version": "1.0",
    }


@app.post("/vision")
async def vision(file: UploadFile = File(...), _: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
    try:
        tensor = await asyncio.to_thread(_prepare_image, await file.read())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    started = time.perf_counter()
    triton_client: triton_http.InferenceServerClient | None = None
    try:
        secure = TRITON_URL.startswith("https://")
        server_url = TRITON_URL.removeprefix("http://").removeprefix("https://")
        triton_client = triton_http.InferenceServerClient(url=server_url, ssl=secure)
        infer_input = triton_http.InferInput("INPUT__0", [1, 3, 224, 224], "FP32")
        infer_input.set_data_from_numpy(tensor[None, ...], binary_data=True)
        output = triton_http.InferRequestedOutput("OUTPUT__0", binary_data=True)
        result = await asyncio.wait_for(
            triton_client.infer(CV_MODEL, [infer_input], outputs=[output]), timeout=TIMEOUT
        )
        predictions = _top_five(result.as_numpy("OUTPUT__0"))
    except (asyncio.TimeoutError, OSError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Triton inference failed") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Triton inference failed") from exc
    finally:
        if triton_client is not None:
            await triton_client.close()
    return {"model": CV_MODEL, "predictions": predictions,
            "latency_ms": (time.perf_counter() - started) * 1000}


@app.post("/chat")
async def chat(request: Request, _: dict[str, Any] = Depends(require_auth)) -> Response:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not body["messages"]:
        raise HTTPException(status_code=400, detail="messages is required")
    body["model"] = VLLM_SERVED_MODEL
    stream = bool(body.get("stream", True))
    body["stream"] = stream

    client = httpx.AsyncClient(timeout=httpx.Timeout(CHAT_TIMEOUT, connect=TIMEOUT))
    backend_request = client.build_request("POST", f"{VLLM_API_URL}/chat/completions", json=body)
    try:
        backend_response = await client.send(backend_request, stream=stream)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail="vLLM unavailable") from exc
    if backend_response.status_code >= 400:
        content = await backend_response.aread()
        code = 400 if backend_response.status_code < 500 else 502
        await backend_response.aclose()
        await client.aclose()
        try:
            detail: Any = json.loads(content)
        except (json.JSONDecodeError, UnicodeDecodeError):
            detail = content.decode("utf-8", errors="replace")
        raise HTTPException(status_code=code, detail=detail)
    if not stream:
        content = await backend_response.aread()
        await backend_response.aclose()
        await client.aclose()
        return Response(content=content, media_type="application/json")

    async def events() -> AsyncIterator[bytes]:
        try:
            async for chunk in backend_response.aiter_raw():
                yield chunk
        finally:
            await backend_response.aclose()
            await client.aclose()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
