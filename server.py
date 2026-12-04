# uvicorn server:app --host 127.0.0.1 --port 8000
# cloudflared tunnel --url http://127.0.0.1:8000

import asyncio
import base64
import binascii
import json
import os
import shutil
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from template_service import load_config, load_template
from codex_image_service import ImageFailure, checked_png, generate_one

load_dotenv()
app = FastAPI()

API_TOKEN = os.environ["CODEX_API_TOKEN"]
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def resolve_codex_executable():
    configured = os.environ.get("CODEX_CLI_PATH")
    if configured:
        return configured

    command = "codex.cmd" if os.name == "nt" else "codex"
    executable = shutil.which(command)
    if executable:
        return executable
    raise HTTPException(503, "Codex CLI not found; set CODEX_CLI_PATH or PATH")


def parse_codex_events(stdout):
    """Read final agent text and measured usage, never return the event log."""
    messages = []
    usages = []
    failed = False
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        if event.get("type") == "turn.failed":
            failed = True
        if event.get("type") == "turn.completed":
            usages.append(event.get("usage"))
    usage = None
    fields = ("input_tokens", "cached_input_tokens", "output_tokens")
    if usages and all(isinstance(u, dict) and all(type(u.get(k)) is int and u[k] >= 0
                     for k in fields) and u["cached_input_tokens"] <= u["input_tokens"] for u in usages):
        # Codex reports cumulative usage for the current exec thread.
        # Repeated completion/snapshot events must not be summed.
        usage = {k: usages[-1][k] for k in fields}
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    return messages[-1] if messages else "", usage, failed


def generation_error(status, detail, usage):
    if usage is None:
        raise HTTPException(status, detail)
    return JSONResponse(status_code=status, content={"detail": detail, "usage": usage})


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1)
    model: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
    template: str | None = None


class GenerateRequest(BaseModel):
    """Content generation accepts the client's complete prompt and model."""
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1)
    model: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
    reference_images: list[str] = Field(default_factory=list, max_length=5)


class GenerateImageRequest(GenerateRequest):
    """Optional PNG data URLs, passed to Codex as actual image attachments."""
    reference_images: list[str] = Field(default_factory=list, max_length=5)
    size: tuple[int, int] | None = None
    quality: str = Field(default="medium", pattern=r"^(low|medium|high|auto)$")
    transparent: bool = False


def decode_reference_images(values):
    images = []
    total = 0
    prefix = "data:image/png;base64,"
    for value in values:
        if not value.startswith(prefix) or len(value) > MAX_IMAGE_BYTES * 4 // 3 + 64:
            raise HTTPException(422, "References must be PNG base64 data URLs, maximum 20 MiB total")
        try:
            data = base64.b64decode(value[len(prefix):], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "Invalid reference image base64") from exc
        total += len(data)
        if not data.startswith(b"\x89PNG\r\n\x1a\n") or total > MAX_IMAGE_BYTES:
            raise HTTPException(422, "References must be PNG images, maximum 20 MiB total")
        try:
            checked_png(data)
        except ImageFailure as exc:
            raise HTTPException(422, 'Reference image is not a valid static PNG') from exc
        images.append(data)
    return images


@app.post("/generate", tags=["generation"])
async def generate(
    data: GenerateRequest,
    x_api_key: str | None = Header(default=None)
):
    # The client supplies all content instructions and context.
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")
    references = decode_reference_images(data.reference_images)
    return await run_generation(Request(prompt=data.prompt, model=data.model), references)


@app.post("/generate-image", tags=["generation"])
async def generate_image(
    data: GenerateImageRequest,
    x_api_key: str | None = Header(default=None)
):
    """Generate one image without asking an agent to manage its output files."""
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")
    if not data.prompt.strip():
        raise HTTPException(422, "Image prompt must not be blank")
    if data.size and any(not 1 <= n <= 8192 for n in data.size):
        raise HTTPException(422, "Image dimensions must be 1..8192")
    references = decode_reference_images(data.reference_images)
    try:
        return await generate_one(data, references, resolve_codex_executable)
    except ImageFailure as error:
        return JSONResponse(status_code=error.status, content={
            "detail": str(error), "usage": error.usage, "metrics": error.metrics})


@app.post("/analyze")
async def analyze(
    data: Request,
    x_api_key: str | None = Header(default=None)
):
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")

    return await run_generation(data)


async def run_generation(data: Request, references=()):
    with tempfile.TemporaryDirectory() as workdir:
        attachments = []
        for index, raw in enumerate(references):
            path = Path(workdir) / f"reference_{index + 1}.png"
            path.write_bytes(raw)
            attachments.extend(["--image", str(path)])
        # Prompt chứa toàn bộ dữ liệu có thể vượt giới hạn đối số của hệ điều hành.
        prompt_input = data.prompt.encode("utf-8")
        try:
            process = await asyncio.create_subprocess_exec(
                resolve_codex_executable(),
                "--search",
                "exec",
                "--json",
                "--model",
                data.model,
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                *attachments,
                "-",
                cwd=workdir,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
        except OSError as exc:
            raise HTTPException(
                503, "Could not start Codex CLI; check CODEX_CLI_PATH or PATH"
            ) from exc

        stdout, _stderr = await process.communicate(input=prompt_input)

        result, usage, failed = parse_codex_events(stdout)
        if process.returncode != 0 or failed:
            return generation_error(500, "Codex execution failed", usage)
        if not result.strip():
            return generation_error(502, "Codex did not return a final message", usage)

        return {"success": True, "result": result, "usage": usage}

@app.get("/templates")
async def list_templates(
    x_api_key: str | None = Header(default=None)
):
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")

    config = load_config()
    return {"templates": [
        {"id": template_id, "name": info["name"], **({"navigation": info["navigation"], "description": info.get("description", "")} if info.get("navigation") else {})}
        for template_id, info in config["templates"].items()
    ]}


@app.get("/templates/{template_id}")
async def get_template(
    template_id: str,
    x_api_key: str | None = Header(default=None)
):
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")

    try:
        return load_template(template_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
