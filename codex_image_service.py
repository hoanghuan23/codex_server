"""Single-image backends. No file operations are delegated to the model."""
import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import weakref

import httpx
from PIL import Image, ImageOps

MAX_BYTES = 20 * 1024 * 1024
INSTRUCTIONS = (
    'Generate exactly one image using the image generation tool, then finish. '
    'Pass the user prompt verbatim; preserve its visual style, quality and reference roles. '
    'Use attached images directly with referenced_image_paths when supplied. '
    'Do not read skills, browse, plan, run shell commands, resize, copy or inspect output files. '
    'For code-mode: await tools.image_gen__imagegen(args), then generatedImage(result). '
    'Use a code-mode exec yield_time_ms of 120000 to avoid model polling while the tool runs. '
    'Never print image_url, base64, or the full tool result. The server handles all files.'
)


class ImageFailure(Exception):
    def __init__(self, detail, *, usage=None, metrics=None, status=502):
        super().__init__(detail)
        self.status, self.usage, self.metrics = status, usage, metrics


def checked_png(data, size=None, transparent=False):
    if len(data) > MAX_BYTES or not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ImageFailure('Generated image is not a PNG within 20 MiB')
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        with Image.open(io.BytesIO(data)) as source:
            if source.is_animated or not all(1 <= n <= 8192 for n in source.size):
                raise ImageFailure('Invalid PNG dimensions or animation')
            source.load()
            alpha = source.convert('RGBA').getchannel('A')
            low, high = alpha.getextrema()
            if not high or (transparent and low != 0):
                raise ImageFailure('Image must contain visible content and the requested transparent alpha')
            if not size or list(source.size) == list(size):
                return data
            image = source.convert('RGBA' if transparent else 'RGB')
            image = (ImageOps.pad(image, tuple(size), method=Image.Resampling.LANCZOS, color=(0, 0, 0, 0))
                     if transparent else image.resize(tuple(size), Image.Resampling.LANCZOS))
            stream = io.BytesIO()
            image.save(stream, format='PNG')
            result = stream.getvalue()
            if len(result) > MAX_BYTES:
                raise ImageFailure('Resized PNG exceeds 20 MiB')
            return result
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageFailure('Could not decode generated PNG') from exc


class Meter:
    """App-server usage.total is cumulative. Replace snapshots, never add them."""
    def __init__(self):
        self.usage = None
        self.steps = 0
        self.image_ids = set()
        self.tool_ids = set()
        self.completed_image = None

    def observe(self, event):
        method, params = event.get('method'), event.get('params', {})
        if method == 'thread/tokenUsage/updated':
            total = params.get('tokenUsage', {}).get('total', {})
            fields = {'input_tokens': 'inputTokens', 'cached_input_tokens': 'cachedInputTokens',
                      'output_tokens': 'outputTokens'}
            if all(type(total.get(key)) is int and total[key] >= 0 for key in fields.values()):
                usage = {key: total[value] for key, value in fields.items()}
                if usage['cached_input_tokens'] > usage['input_tokens']:
                    return
                usage['total_tokens'] = usage['input_tokens'] + usage['output_tokens']
                if self.usage and usage['total_tokens'] <= self.usage['total_tokens']:
                    return
                if usage['total_tokens']:
                    self.steps += 1
                self.usage = usage
        if method in ('item/started', 'item/completed'):
            item = params.get('item', {})
            kind, identity = item.get('type'), item.get('id')
            if kind == 'imageGeneration' and identity:
                self.image_ids.add(identity)
                if method == 'item/completed' and item.get('status') == 'completed':
                    self.completed_image = item
            if kind in ('mcpToolCall', 'dynamicToolCall', 'commandExecution', 'webSearch') and identity:
                self.tool_ids.add(identity)

    def metrics(self):
        return {'backend': 'codex', 'model_steps': self.steps if self.usage else None,
                'image_tool_calls': len(self.image_ids) if self.image_ids else None,
                'usage_scope': 'orchestrator', 'other_tool_calls': len(self.tool_ids),
                'tool_calls': len(self.tool_ids) + len(self.image_ids)}


async def codex_image(data, references, executable, timeout=600):
    """Fresh ephemeral thread with a small base prompt and no shell/apps/skills."""
    meter = Meter()
    max_steps = int(os.getenv('IMAGE_MAX_MODEL_STEPS', '3'))
    if not 1 <= max_steps <= 8:
        raise ImageFailure('IMAGE_MAX_MODEL_STEPS must be 1..8', status=503)
    with tempfile.TemporaryDirectory(prefix='codex-image-') as workdir:
        paths = []
        for index, image in enumerate(references):
            path = Path(workdir) / f'reference_{index + 1}.png'
            path.write_bytes(image)
            paths.append(str(path))
        overrides = {
            'features.image_generation': True, 'features.shell_tool': False,
            'features.apps': False, 'features.multi_agent': False,
            'web_search': 'disabled', 'skills.bundled.enabled': False,
            'skills.include_instructions': False, 'mcp_servers': {},
            'model_reasoning_effort': 'low', 'developer_instructions': '',
        }
        args = [executable, 'app-server']
        for key, value in overrides.items():
            # CLI accepts TOML scalars. JSON objects are not TOML inline tables.
            args += ['-c', key + '=' + ('{}' if value == {} else json.dumps(value))]
        try:
            process = await asyncio.create_subprocess_exec(
                *args, cwd=workdir, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=MAX_BYTES * 2)
        except OSError as exc:
            raise ImageFailure('Could not start Codex app-server', status=503) from exc
        # Drain stderr concurrently so a full pipe can never deadlock the worker.
        async def drain():
            while await process.stderr.read(65536):
                pass
        stderr_task = asyncio.create_task(drain())
        sequence = 0
        thread_id = None
        pending = []

        def generated_artifact():
            item = meter.completed_image or {}
            if item.get('result'):
                return base64.b64decode(item['result'], validate=True)
            if not thread_id:
                raise ImageFailure('Codex did not produce an image thread')
            root = Path(os.getenv('CODEX_HOME', str(Path.home() / '.codex'))) / 'generated_images' / thread_id
            candidates = list(root.glob('*.png'))
            if len(candidates) != 1:
                raise ImageFailure('Codex did not produce exactly one generated PNG')
            target = candidates[0]
            if target.is_symlink() or target.stat().st_size > MAX_BYTES:
                raise ImageFailure('Invalid generated PNG artifact')
            return target.read_bytes()

        async def send(method, params, *, notification=False):
            nonlocal sequence
            sequence += 1
            message = {'method': method, 'params': params}
            if not notification:
                message['id'] = sequence
            process.stdin.write((json.dumps(message) + '\n').encode())
            await process.stdin.drain()
            return sequence

        async def read():
            line = await process.stdout.readline()
            if not line:
                raise ImageFailure('Codex app-server stopped before image completion')
            event = json.loads(line)
            meter.observe(event)
            if 'method' in event and 'id' in event:
                # No approvals or model-triggered extra client tools in this service.
                reply = {'id': event['id'], 'error': {'code': -32601, 'message': 'Unavailable in image service'}}
                process.stdin.write((json.dumps(reply) + '\n').encode())
                await process.stdin.drain()
            return event

        async def rpc(method, params):
            identity = await send(method, params)
            while True:
                event = await read()
                if event.get('id') == identity:
                    if 'error' in event:
                        raise ImageFailure('Codex image protocol rejected ' + method, status=503)
                    return event.get('result', {})
                pending.append(event)

        async def run():
            nonlocal thread_id
            await rpc('initialize', {'clientInfo': {'name': 'image-service', 'version': '1.0'},
                                     'capabilities': {'experimentalApi': True}})
            await send('initialized', {}, notification=True)
            result = await rpc('thread/start', {'model': data.model, 'cwd': workdir,
                'approvalPolicy': 'never', 'sandbox': 'workspace-write', 'ephemeral': True,
                'baseInstructions': INSTRUCTIONS, 'developerInstructions': '',
                'config': overrides})
            thread_id = result['thread']['id']
            prompt = data.prompt
            prompt += f'\nDetail preference: {data.quality}. '
            prompt += ('True transparent alpha, including empty margins.' if data.transparent else 'Opaque background.')
            if data.size:
                prompt += f' Canvas: {data.size[0]}x{data.size[1]} pixels.'
            if paths:
                prompt += '\nReference paths in attachment order: ' + json.dumps(paths)
            prompt += '\nCall image generation once. Return the generated image without postprocessing.'
            inputs = [{'type': 'text', 'text': prompt}]
            inputs += [{'type': 'localImage', 'path': path} for path in paths]
            turn_result = await rpc('turn/start', {'threadId': thread_id, 'input': inputs, 'effort': 'low'})
            turn_id = turn_result.get('turn', {}).get('id')
            finished = False
            budget_interrupted = False
            while not finished:
                event = pending.pop(0) if pending else await read()
                # The PNG is the response. Do not pay for another model request
                # merely to narrate success, copy files, or describe the image.
                if meter.completed_image and meter.usage is not None:
                    return generated_artifact(), meter.usage, meter.metrics()
                if meter.steps > max_steps or len(meter.image_ids) > 1 or len(meter.tool_ids) > 3:
                    raise ImageFailure('Image service exceeded model/tool budget')
                if meter.steps >= max_steps and not budget_interrupted and event.get('method') == 'thread/tokenUsage/updated':
                    # Stop before another model request. A completed image remains a
                    # valid result even if final agent prose is interrupted.
                    if not turn_id:
                        raise ImageFailure('Image service reached model budget')
                    await send('turn/interrupt', {'threadId': thread_id, 'turnId': turn_id})
                    budget_interrupted = True
                if event.get('method') == 'turn/completed':
                    turn = event.get('params', {}).get('turn', {})
                    if turn.get('status') != 'completed' and not (budget_interrupted and meter.completed_image):
                        raise ImageFailure('Codex image generation did not complete')
                    finished = True
                if event.get('method') == 'error' and not event.get('params', {}).get('willRetry'):
                    raise ImageFailure('Codex image generation failed')
            # A discovered artifact proves successful generation, but does not prove
            # there were no failed image calls. Leave the call count unknown.
            return generated_artifact(), meter.usage, meter.metrics()

        try:
            return await asyncio.wait_for(run(), timeout)
        except asyncio.TimeoutError as exc:
            if meter.completed_image:
                return generated_artifact(), meter.usage, meter.metrics()
            raise ImageFailure('Codex image generation timed out', status=504,
                               usage=meter.usage, metrics=meter.metrics()) from exc
        except ImageFailure as exc:
            if meter.completed_image:
                return generated_artifact(), meter.usage, meter.metrics()
            exc.usage, exc.metrics = meter.usage, meter.metrics()
            raise
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            await stderr_task


async def openai_image(data, references, timeout=600):
    key = os.getenv('OPENAI_API_KEY')
    model = os.getenv('OPENAI_IMAGE_MODEL') or data.model
    if not key or not model.startswith('gpt-image-'):
        raise ImageFailure('Direct image backend needs OPENAI_API_KEY and a GPT Image model', status=503)
    base = os.getenv('OPENAI_BASE_URL', 'https://api.openai.com/v1').rstrip('/')
    ratio = data.size[0] / data.size[1] if data.size else 1
    size = '1536x1024' if ratio > 1.2 else '1024x1536' if ratio < 0.8 else '1024x1024'
    body = {'model': model, 'prompt': data.prompt, 'n': 1, 'size': size,
            'quality': data.quality, 'output_format': 'png',
            'background': 'transparent' if data.transparent else 'opaque'}
    metrics = {'backend': 'openai', 'usage_scope': 'image_model', 'model_steps': 0,
               'image_tool_calls': 1, 'tool_calls': 1, 'other_tool_calls': 0,
               'image_model': model, 'generation_size': size}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            headers = {'Authorization': 'Bearer ' + key}
            if references:
                response = await client.post(base + '/images/edits', headers=headers,
                    data={k: str(v) for k, v in body.items()},
                    files=[('image[]', (f'reference_{i}.png', image, 'image/png'))
                           for i, image in enumerate(references)])
            else:
                response = await client.post(base + '/images/generations', headers=headers, json=body)
            if response.is_error:
                raise ImageFailure('Image API returned HTTP ' + str(response.status_code), metrics=metrics,
                                   status=502)
            try:
                payload = response.json()
            except ValueError as exc:
                raise ImageFailure('Image API returned invalid JSON', metrics=metrics) from exc
    except httpx.HTTPError as exc:
        # Never silently fall back to Codex or retry a possibly successful generation.
        raise ImageFailure('Image API connection failed; no automatic retry', status=502, metrics=metrics) from exc
    raw_usage = payload.get('usage')
    usage = None
    if isinstance(raw_usage, dict):
        usage = {k: raw_usage.get(k) for k in ('input_tokens', 'output_tokens')}
        usage['cached_input_tokens'] = raw_usage.get('input_tokens_details', {}).get('cached_tokens', 0)
        if all(type(v) is int and v >= 0 for v in usage.values()):
            usage['total_tokens'] = usage['input_tokens'] + usage['output_tokens']
        else:
            usage = None
    try:
        image = base64.b64decode(payload['data'][0]['b64_json'], validate=True)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ImageFailure('Image API response has no PNG', usage=usage, metrics=metrics) from exc
    return image, usage, metrics


_locks = weakref.WeakValueDictionary()


async def generate_one(data, references, executable):
    backend = os.getenv('CODEX_IMAGE_BACKEND', 'codex')
    if backend not in ('codex', 'openai'):
        raise ImageFailure('CODEX_IMAGE_BACKEND must be codex or openai', status=503)
    # A persistent, content-addressed response survives client disconnects/retries.
    recipe = {'request': data.model_dump(), 'backend': backend,
              'image_model': os.getenv('OPENAI_IMAGE_MODEL'),
              'api_base': os.getenv('OPENAI_BASE_URL'), 'version': 1}
    identity = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()
    directory = Path(os.getenv('CODEX_IMAGE_CACHE_DIR', str(Path(__file__).parent / '.image_cache')))
    directory.mkdir(parents=True, exist_ok=True)
    cache = directory / (identity + '.json')
    lock = _locks.setdefault(identity, asyncio.Lock())
    async with lock:
        if cache.is_file():
            payload = json.loads(cache.read_text())
            checked_png(base64.b64decode(payload['data'][0]['b64_json'], validate=True), data.size, data.transparent)
            return {**payload, 'usage': dict.fromkeys(('input_tokens', 'cached_input_tokens', 'output_tokens', 'total_tokens'), 0),
                    'metrics': {**payload['metrics'], 'model_steps': 0, 'image_tool_calls': 0,
                                'tool_calls': 0, 'elapsed_seconds': 0, 'cache_hit': True}}
        started = time.monotonic()
        image, usage, metrics = (await openai_image(data, references) if backend == 'openai'
                                 else await codex_image(data, references, executable()))
        try:
            image = checked_png(image, data.size, data.transparent)
        except ImageFailure as exc:
            exc.usage, exc.metrics = usage, metrics
            raise
        metrics.update(elapsed_seconds=round(time.monotonic() - started, 3), cache_hit=False)
        payload = {'success': True, 'output_format': 'png', 'usage': usage, 'metrics': metrics,
                   'data': [{'b64_json': base64.b64encode(image).decode('ascii')}]}
        with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream)
        temporary.replace(cache)
        return payload
