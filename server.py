# uvicorn server:app --host 127.0.0.1 --port 8000
# cloudflared tunnel --url http://127.0.0.1:8000

import asyncio
import base64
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

load_dotenv()
app = FastAPI()

API_TOKEN = os.environ["CODEX_API_TOKEN"]
IMAGE_GENERATION_TIMEOUT = 600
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
        usage = {k: sum(u[k] for u in usages) for k in fields}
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


@app.post("/generate", tags=["generation"])
async def generate(
    data: GenerateRequest,
    x_api_key: str | None = Header(default=None)
):
    # The client supplies all content instructions and context.
    return await analyze(Request(prompt=data.prompt, model=data.model), x_api_key)


@app.post("/generate-image", tags=["generation"])
async def generate_image(
    data: GenerateRequest,
    x_api_key: str | None = Header(default=None)
):
    """Generate one PNG through the logged-in Codex CLI and return its base64."""
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")
    if not data.prompt.strip():
        raise HTTPException(422, "Image prompt must not be blank")

    with tempfile.TemporaryDirectory() as workdir:
        output = Path(workdir) / "output.png"
        prompt = (
             "$imagegen\n"
            "Generate exactly one image using the image generation tool.\n"
            "Do not use SVG, HTML, or drawing code.\n"
            "Save the generated PNG as output.png in the current directory.\n"
            "If generation fails, do not create output.png.\n\n"
            f"Prompt: {data.prompt}\n"
        )
        try:
            process = await asyncio.create_subprocess_exec(
                resolve_codex_executable(),
                "--ask-for-approval", "never",
                "--enable", "image_generation",
                "exec", "--json", "--model", data.model,
                "--skip-git-repo-check",
                "--sandbox", "workspace-write", "-",
                cwd=workdir,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
        except OSError as exc:
            raise HTTPException(
                503, "Could not start Codex CLI; check CODEX_CLI_PATH or PATH"
            ) from exc

        try:
            stdout, _stderr = await asyncio.wait_for(
                process.communicate(input=prompt.encode("utf-8")),
                timeout=IMAGE_GENERATION_TIMEOUT
            )
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise HTTPException(504, "Codex image generation timed out") from exc

        _text, usage, failed = parse_codex_events(stdout)
        if process.returncode != 0 or failed:
            return generation_error(500, "Codex image generation failed", usage)

        # Only read the fixed artifact in this request's directory, never a path
        # supplied by the client or extracted from the model's response text.
        try:
            if output.is_symlink() or not output.is_file():
                return generation_error(502, "Codex did not produce a PNG image", usage)
            if output.stat().st_size > MAX_IMAGE_BYTES:
                return generation_error(502, "Generated image exceeds the 20 MiB limit", usage)
            image_bytes = output.read_bytes()
        except OSError:
            return generation_error(502, "Could not read the generated image", usage)
        if not image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return generation_error(502, "Codex did not produce a PNG image", usage)

        return {
            "success": True,
            "output_format": "png",
            "usage": usage,
            "data": [{"b64_json": base64.b64encode(image_bytes).decode("ascii")}]
        }


@app.post("/analyze")
async def analyze(
    data: Request,
    x_api_key: str | None = Header(default=None)
):
    if x_api_key != API_TOKEN:
        raise HTTPException(401, "Unauthorized")

    with tempfile.TemporaryDirectory() as workdir:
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
