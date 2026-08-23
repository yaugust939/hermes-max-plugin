"""
qwen-image generation tool (DashScope MaaS) for Hermes.

Overrides the FAL-based ``image_generate`` tool to route through
Alibaba Cloud qwen-image via the workspace MaaS endpoint.

Endpoint (Singapore):
  POST https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation
Body:
  {"model": "qwen-image-3.0",
   "input": {"messages": [{"role": "user", "content": [{"text": "<prompt>"}]}]},
   "parameters": {"size": "1024*1024", "prompt_extend": true, "watermark": false}}
Result:
  output.choices[0].message.content[0].image  -> image URL
"""

from __future__ import annotations

import json
import logging
import ssl
from typing import Any, Dict, Optional

import aiohttp

from gateway.platforms.base import cache_image_from_bytes

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen-image-3.0"
DEFAULT_SIZE = "1024*1024"


def _get_qwen_image_config() -> tuple:
    """Resolve qwen-image API key + base URL.

    Priority:
      1. Env vars: QWEN_IMAGE_API_KEY / QWEN_IMAGE_BASE_URL
      2. config.yaml ``providers.qwen_maas`` block (any provider name that
         carries ``api_key`` + ``base_url`` for DashScope compatible-mode).
    """
    import os

    api_key = os.getenv("QWEN_IMAGE_API_KEY", "").strip()
    base_url = os.getenv("QWEN_IMAGE_BASE_URL", "").strip()
    if api_key and base_url:
        return api_key, base_url

    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        providers = cfg.get("providers") or {}
        for name in ("qwen_maas", "qwen-maas", "alibaba", "dashscope"):
            provider = providers.get(name) or {}
            if isinstance(provider, dict):
                api_key = str(provider.get("api_key", "") or "").strip()
                base_url = str(provider.get("base_url", "") or "").strip()
                if api_key and base_url:
                    return api_key, base_url
    except Exception:
        pass
    return "", ""


def _image_endpoint(base_url: str) -> str:
    """Derive the multimodal-generation endpoint from the compatible-mode base URL."""
    base = str(base_url or "").strip()
    for suffix in ("/compatible-mode/v1", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    base = base.rstrip("/")
    return base + "/api/v1/services/aigc/multimodal-generation/generation"


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def _generate_image(
    session: aiohttp.ClientSession,
    api_key: str,
    base_url: str,
    prompt: str,
    size: str = DEFAULT_SIZE,
    model: str = DEFAULT_MODEL,
) -> str:
    """Call qwen-image multimodal-generation, return image URL."""
    url = _image_endpoint(base_url)
    body: Dict[str, Any] = {
        "model": model,
        "input": {
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
        },
        "parameters": {"size": size, "prompt_extend": True, "watermark": False},
    }
    headers = {"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}
    async with session.post(
        url,
        json=body,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=180),
    ) as resp:
        data = await resp.json()
        if resp.status != 200:
            raise RuntimeError(
                f"qwen-image HTTP {resp.status}: {json.dumps(data, ensure_ascii=False)[:300]}"
            )
        choices = data.get("output", {}).get("choices", [])
        if not choices:
            raise RuntimeError("qwen-image: no choices in response")
        content = choices[0].get("message", {}).get("content", [])
        for item in content:
            if isinstance(item, dict) and item.get("image"):
                return str(item["image"])
        raise RuntimeError("qwen-image: no image URL in response")


async def _download_image(
    session: aiohttp.ClientSession,
    url: str,
    api_key: Optional[str] = None,
) -> bytes:
    headers: Dict[str, str] = {}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    async with session.get(
        url,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=120),
    ) as resp:
        resp.raise_for_status()
        return await resp.read()


async def qwen_image_generate_handler(args: dict, **kw: Any) -> str:
    """Handler for the overridden ``image_generate`` tool."""
    prompt = str(args.get("prompt", "") or "").strip()
    if not prompt:
        return json.dumps({"success": False, "error": "Prompt is required"})

    size = str(args.get("size", DEFAULT_SIZE) or DEFAULT_SIZE)
    model = str(args.get("model", DEFAULT_MODEL) or DEFAULT_MODEL)

    api_key, base_url = _get_qwen_image_config()
    if not api_key or not base_url:
        return json.dumps(
            {"success": False, "error": "qwen-maas provider not configured (api_key/base_url missing in config.yaml)"}
        )

    connector = aiohttp.TCPConnector(ssl=_ssl_context())
    try:
        async with aiohttp.ClientSession(connector=connector) as session:
            image_url = await _generate_image(session, api_key, base_url, prompt, size=size, model=model)
            data = await _download_image(session, image_url, api_key)
            path = cache_image_from_bytes(data, ".png")
            return json.dumps(
                {
                    "success": True,
                    "image": path,
                    "host_image": path,
                    "agent_visible_image": path,
                    "model": model,
                    "url": image_url,
                }
            )
    except Exception as e:
        logger.error("qwen-image generation failed: %s", e, exc_info=True)
        return json.dumps({"success": False, "error": str(e)})


def check_qwen_image_requirements() -> bool:
    """Requirements met when qwen-maas provider (api_key + base_url) is configured."""
    api_key, base_url = _get_qwen_image_config()
    return bool(api_key and base_url)


def qwen_image_tool_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Text prompt describing the image to generate (Russian or English).",
            },
            "size": {
                "type": "string",
                "description": "Image size as WxH, e.g. 1024*1024, 1536*2688, 2048*2048.",
                "enum": ["512*512", "1024*1024", "1536*2688", "2688*1536", "2048*2048"],
                "default": DEFAULT_SIZE,
            },
            "model": {
                "type": "string",
                "description": "qwen-image model to use.",
                "enum": ["qwen-image-3.0", "qwen-image-3.0-pro"],
                "default": DEFAULT_MODEL,
            },
        },
        "required": ["prompt"],
    }


def qwen_image_tool_description() -> str:
    return (
        "Generate an image from a text prompt using qwen-image (Alibaba Cloud DashScope). "
        "Supports text rendering, realistic detail. Returns the generated image which is "
        "automatically delivered to the user."
    )
