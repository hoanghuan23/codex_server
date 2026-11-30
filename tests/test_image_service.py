import asyncio
import base64
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from PIL import Image

import codex_image_service as service


def png():
    image = Image.new('RGBA', (8, 8))
    image.paste((0, 255, 0, 255), (2, 2, 6, 6))
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    return stream.getvalue()


def snapshot(input_tokens, cached=0, output=10):
    return {'method': 'thread/tokenUsage/updated', 'params': {'threadId': 'test',
            'tokenUsage': {'total': {'inputTokens': input_tokens, 'cachedInputTokens': cached, 'outputTokens': output}}}}


class MeterTests(unittest.TestCase):
    def test_cumulative_snapshots_and_item_replays_are_deduplicated(self):
        meter = service.Meter()
        for event in (snapshot(100, 20), snapshot(100, 20), snapshot(220, 100), snapshot(220, 100)):
            meter.observe(event)
        for method in ('item/started', 'item/completed', 'item/completed'):
            meter.observe({'method': method, 'params': {'item': {
                'type': 'imageGeneration', 'id': 'one-image', 'status': 'completed'}}})
        self.assertEqual(meter.usage['input_tokens'], 220)
        self.assertEqual(meter.usage['cached_input_tokens'], 100)
        self.assertEqual(meter.usage['total_tokens'], 230)
        self.assertEqual(meter.metrics()['model_steps'], 2)
        self.assertEqual(meter.metrics()['image_tool_calls'], 1)


class BackendTests(unittest.IsolatedAsyncioTestCase):
    def data(self, **extra):
        values = {'model': 'client-model', 'prompt': 'One cat', 'size': (64, 64),
                  'quality': 'medium', 'transparent': True}
        values.update(extra)
        data = SimpleNamespace(**values)
        data.model_dump = lambda: values
        return data

    def process(self, extra_events):
        events = [{'id': 1, 'result': {}}, {'id': 3, 'result': {'thread': {'id': 'test-thread'}}},
                  {'id': 4, 'result': {}}] + extra_events
        process = Mock(returncode=None)
        process.stdin.drain = AsyncMock()
        process.stdout.readline = AsyncMock(side_effect=[(json.dumps(e) + '\n').encode() for e in events])
        process.stderr.read = AsyncMock(return_value=b'')
        process.wait = AsyncMock()
        return process

    async def test_narrow_codex_thread_preserves_quality_and_reference_order(self):
        image = base64.b64encode(png()).decode()
        process = self.process([snapshot(100), snapshot(100), {'method': 'item/completed', 'params': {
            'item': {'type': 'imageGeneration', 'id': 'image1', 'status': 'completed', 'result': image}}},
            snapshot(250, 100), {'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}}])
        with patch.object(service.asyncio, 'create_subprocess_exec', new_callable=AsyncMock, return_value=process) as execute:
            output, usage, metrics = await service.codex_image(self.data(), [png(), png()], 'codex-test')
        self.assertEqual(output, png())
        self.assertEqual(usage['input_tokens'], 100)
        self.assertEqual(metrics['model_steps'], 1)
        self.assertEqual(metrics['image_tool_calls'], 1)
        args = execute.call_args.args
        self.assertIn('features.shell_tool=false', args)
        self.assertIn('web_search="disabled"', args)
        messages = [json.loads(c.args[0]) for c in process.stdin.write.call_args_list]
        start = next(m for m in messages if m.get('method') == 'thread/start')['params']
        self.assertTrue(start['ephemeral'])
        self.assertLess(len(start['baseInstructions']), 1000)
        self.assertNotIn('$imagegen', start['baseInstructions'])
        turn = next(m for m in messages if m.get('method') == 'turn/start')['params']
        self.assertEqual(len([i for i in turn['input'] if i['type'] == 'localImage']), 2)
        self.assertNotIn('resume', json.dumps(messages))
        process.kill.assert_called_once()

    async def test_budget_failure_keeps_usage_and_kills_subprocess(self):
        process = self.process([snapshot(100), snapshot(200), snapshot(300), snapshot(400)])
        with patch.object(service.asyncio, 'create_subprocess_exec', new_callable=AsyncMock, return_value=process), \
                patch.dict(os.environ, {'IMAGE_MAX_MODEL_STEPS': '3'}):
            with self.assertRaises(service.ImageFailure) as caught:
                await service.codex_image(self.data(), [], 'codex-test')
        self.assertEqual(caught.exception.usage['input_tokens'], 300)
        process.kill.assert_called_once()

    async def test_completed_image_survives_final_agent_failure(self):
        image = base64.b64encode(png()).decode()
        process = self.process([snapshot(100), {'method': 'item/completed', 'params': {
            'item': {'type': 'imageGeneration', 'id': 'image1', 'status': 'completed', 'result': image}}},
            {'method': 'turn/completed', 'params': {'turn': {'status': 'failed'}}}])
        with patch.object(service.asyncio, 'create_subprocess_exec', new_callable=AsyncMock, return_value=process):
            output, usage, metrics = await service.codex_image(self.data(), [], 'codex-test')
        self.assertEqual(output, png())
        self.assertEqual(usage['input_tokens'], 100)
        self.assertEqual(metrics['image_tool_calls'], 1)

    async def test_finished_image_returns_before_final_prose_or_budget_step(self):
        image = base64.b64encode(png()).decode()
        process = self.process([snapshot(100), snapshot(200), {'method': 'item/completed', 'params': {
            'item': {'type': 'imageGeneration', 'id': 'image1', 'status': 'completed', 'result': image}}},
            snapshot(300), {'method': 'turn/completed', 'params': {'turn': {'status': 'interrupted'}}}])
        original = process.stdout.readline.side_effect
        events = list(original)
        events[2] = (json.dumps({'id': 4, 'result': {'turn': {'id': 'turn-1'}}}) + '\n').encode()
        process.stdout.readline.side_effect = events
        with patch.object(service.asyncio, 'create_subprocess_exec', new_callable=AsyncMock, return_value=process):
            output, usage, metrics = await service.codex_image(self.data(), [], 'codex-test')
        self.assertEqual(output, png())
        self.assertEqual(usage['input_tokens'], 200)
        self.assertEqual(metrics['model_steps'], 2)
        messages = [json.loads(c.args[0]) for c in process.stdin.write.call_args_list]
        self.assertEqual(sum(m.get('method') == 'turn/interrupt' for m in messages), 0)

    async def test_timeout_and_cancellation_kill_process(self):
        process = self.process([])
        process.stdout.readline = AsyncMock(side_effect=asyncio.TimeoutError)
        with patch.object(service.asyncio, 'create_subprocess_exec', new_callable=AsyncMock, return_value=process):
            with self.assertRaises(service.ImageFailure) as caught:
                await service.codex_image(self.data(), [], 'codex-test')
        self.assertEqual(caught.exception.status, 504)
        process.kill.assert_called_once()

    async def test_direct_api_has_no_intermediate_model_or_agent(self):
        response = httpx.Response(200, json={'usage': {'input_tokens': 100, 'output_tokens': 20},
            'data': [{'b64_json': base64.b64encode(png()).decode()}]})
        client = Mock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock()
        client.post = AsyncMock(return_value=response)
        with patch.object(service.httpx, 'AsyncClient', return_value=client), \
                patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only', 'OPENAI_IMAGE_MODEL': 'gpt-image-fixture'}):
            output, usage, metrics = await service.openai_image(self.data(), [png()] * 5)
        self.assertEqual(output, png())
        self.assertTrue(client.post.call_args.args[0].endswith('/images/edits'))
        self.assertEqual(len(client.post.call_args.kwargs['files']), 5)
        self.assertEqual(metrics['model_steps'], 0)
        self.assertEqual(metrics['image_tool_calls'], 1)
        self.assertEqual(usage['total_tokens'], 120)

    async def test_server_cache_survives_response_retry_without_new_image(self):
        data = self.data()
        usage = {'input_tokens': 100, 'cached_input_tokens': 10, 'output_tokens': 20, 'total_tokens': 120}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                'CODEX_IMAGE_CACHE_DIR': directory, 'CODEX_IMAGE_BACKEND': 'codex'}), \
                patch.object(service, 'codex_image', new_callable=AsyncMock,
                             return_value=(png(), usage, {'model_steps': 2, 'image_tool_calls': 1})) as generate:
            first, second = await asyncio.gather(service.generate_one(data, [], lambda: 'codex'),
                                                  service.generate_one(data, [], lambda: 'codex'))
            third = await service.generate_one(data, [], lambda: 'codex')
        self.assertEqual(generate.await_count, 1)
        self.assertTrue(second['metrics']['cache_hit'])
        self.assertEqual(third['usage']['total_tokens'], 0)
        self.assertEqual(third['metrics']['image_tool_calls'], 0)
        self.assertEqual(first['data'], third['data'])
