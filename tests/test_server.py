"""Kiểm tra API server với tiến trình Codex giả lập."""
import importlib.util
import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from httpx import ASGITransport, AsyncClient

import template_service


BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('api_test_server', BASE / 'server.py')
server = importlib.util.module_from_spec(spec)
with patch.dict(os.environ, {'CODEX_API_TOKEN': 'test-token'}):
    spec.loader.exec_module(server)


USAGE = {"input_tokens": 120, "cached_input_tokens": 80, "output_tokens": 30, "total_tokens": 150}


def events(text, usage=USAGE):
    return (json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
            + '\n' + json.dumps({"type": "turn.completed", "usage": usage})).encode()


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = AsyncClient(
            transport=ASGITransport(app=server.app), base_url="http://testserver")
        self.addAsyncCleanup(self.client.aclose)
        self.process = Mock(returncode=0)
        self.process.communicate = AsyncMock(return_value=(events('Xin chào'), b''))
        self.workdirs = []

        async def execute(*command, **kwargs):
            directory = Path(kwargs['cwd'])
            self.assertTrue(directory.is_dir())
            self.assertEqual(list(directory.iterdir()), [])
            self.workdirs.append(directory)
            return self.process

        execute_patch = patch.object(server.asyncio, 'create_subprocess_exec',
                                     side_effect=execute)
        self.execute = execute_patch.start()
        self.addCleanup(execute_patch.stop)
        executable_patch = patch.object(server, 'resolve_codex_executable',
                                        return_value='codex-test.exe')
        self.executable = executable_patch.start()
        self.addCleanup(executable_patch.stop)
        token_patch = patch.object(server, 'API_TOKEN', 'test-token')
        token_patch.start()
        self.addCleanup(token_patch.stop)

    async def post(self, payload):
        return await self.client.post('/analyze', json=payload,
                                headers={'X-API-Key': 'test-token'})

    async def test_prompt_runs_with_client_model_and_cleans_temporary_directory(self):
        prompt = 'Phân tích nội dung tiếng Việt'
        model = 'client-selected-model'
        response = await self.post({'prompt': prompt, 'model': model})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'result': 'Xin chào', 'usage': USAGE})
        command = self.execute.call_args.args
        self.assertEqual(command, (
            'codex-test.exe', '--search', 'exec', '--json', '--model', model,
            '--skip-git-repo-check', '--sandbox', 'read-only', '-'))
        self.assertEqual(self.execute.call_args.kwargs['stdin'],
                         server.asyncio.subprocess.PIPE)
        self.process.communicate.assert_awaited_once_with(input=prompt.encode('utf-8'))
        self.assertFalse(self.workdirs[0].exists())

    async def test_generate_endpoint_forwards_video_prompt_and_model_without_loading_map(self):
        with patch.object(server, 'load_template') as template:
            response = await self.client.post('/generate', json={
                'prompt': 'Generate deterministic rain configuration',
                'model': 'video-model',
            }, headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'result': 'Xin chào', 'usage': USAGE})
        self.assertIn('video-model', self.execute.call_args.args)
        self.process.communicate.assert_awaited_once_with(
            input=b'Generate deterministic rain configuration')
        template.assert_not_called()
        self.assertFalse(self.workdirs[0].exists())

    async def test_generate_endpoint_returns_generated_html_without_loading_map(self):
        prompt = 'Sinh HTML có nút tăng bộ đếm, nhúng CSS và JavaScript.'
        html = ('<!DOCTYPE html><html><body><button id="count">0</button>'
                '<script>document.querySelector("button").onclick = '
                'event => event.target.textContent++;</script></body></html>')
        self.process.communicate.return_value = (events(html), b'')
        with patch.object(server, 'load_template') as template:
            response = await self.client.post('/generate', json={
                'prompt': prompt, 'model': 'html-model',
            }, headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'result': html, 'usage': USAGE})
        self.assertIn('html-model', self.execute.call_args.args)
        self.process.communicate.assert_awaited_once_with(input=prompt.encode('utf-8'))
        template.assert_not_called()
        self.assertFalse(self.workdirs[0].exists())

    async def test_generate_endpoint_requires_authentication(self):
        for headers in ({}, {'X-API-Key': 'wrong'}):
            response = await self.client.post('/generate', json={
                'prompt': 'Generate HTML', 'model': 'html-model'}, headers=headers)
            self.assertEqual(response.status_code, 401)
        self.execute.assert_not_called()

    async def test_generate_endpoint_rejects_invalid_and_template_payloads(self):
        for payload in ({}, {'prompt': 'Generate HTML'},
                        {'model': 'html-model'},
                        {'prompt': '', 'model': 'html-model'},
                        {'prompt': 'Generate HTML', 'model': ''},
                        {'prompt': 'Generate HTML', 'model': 'bad model!'},
                        {'prompt': 'Generate HTML', 'model': 'html-model',
                         'template': 'mau_01'}):
            with self.subTest(payload=payload):
                response = await self.client.post('/generate', json=payload,
                    headers={'X-API-Key': 'test-token'})
                self.assertEqual(response.status_code, 422)
        self.execute.assert_not_called()

    async def test_generate_endpoint_reports_codex_failure_and_cleans_directory(self):
        self.process.returncode = 1
        self.process.communicate.return_value = (b'', b'private diagnostic')
        response = await self.client.post('/generate', json={
            'prompt': 'Generate HTML', 'model': 'html-model'},
            headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {'detail': 'Codex execution failed'})
        self.assertFalse(self.workdirs[0].exists())

    async def test_generate_endpoint_reports_unavailable_codex(self):
        self.execute.side_effect = FileNotFoundError('codex.cmd')
        response = await self.client.post('/generate', json={
            'prompt': 'Generate HTML', 'model': 'html-model'},
            headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 503)
        self.assertFalse(Path(self.execute.call_args.kwargs['cwd']).exists())

    async def test_old_generation_endpoints_are_removed(self):
        for endpoint in ('/generate-html', '/generate-video'):
            with self.subTest(endpoint=endpoint):
                response = await self.client.post(endpoint, json={
                    'prompt': 'Generate content', 'model': 'client-selected-model'},
                    headers={'X-API-Key': 'test-token'})
                self.assertEqual(response.status_code, 404)
        self.execute.assert_not_called()

    async def test_missing_usage_stays_unknown_instead_of_zero(self):
        self.process.communicate.return_value = (events('Done', None), b'')
        response = await self.post({'prompt': 'Hello', 'model': 'test'})
        self.assertEqual(response.json()['result'], 'Done')
        self.assertIsNone(response.json()['usage'])

    async def test_tool_logs_and_intermediate_messages_are_not_the_result(self):
        prefix = b'{"type":"item.completed","item":{"type":"agent_message","text":"Working"}}\n'
        self.process.communicate.return_value = (prefix + b'{"type":"item.completed","item":{"type":"command_execution","aggregated_output":"private log"}}\n' + events('<html>Done</html>'), b'')
        response = await self.post({'prompt': 'HTML', 'model': 'test'})
        self.assertEqual(response.json(), {'success': True, 'result': '<html>Done</html>', 'usage': USAGE})

    async def test_failure_preserves_measured_usage_without_leaking_diagnostics(self):
        self.process.returncode = 1
        self.process.communicate.return_value = (events('private message'), b'private error')
        response = await self.post({'prompt': 'Hello', 'model': 'test'})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {'detail': 'Codex execution failed', 'usage': USAGE})

    async def test_json_events_without_final_message_are_rejected(self):
        self.process.communicate.return_value = (json.dumps({'type': 'turn.completed', 'usage': USAGE}).encode(), b'')
        response = await self.post({'prompt': 'Hello', 'model': 'test'})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['usage'], USAGE)

    async def test_templates_list_and_fetch_mau_01_files_without_codex(self):
        response = await self.client.get('/templates', headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 200)
        catalog = response.json()['templates']
        self.assertEqual([item['id'] for item in catalog], ['mau_01', 'mau_02', 'mau_03'])
        self.assertEqual([item['navigation'] for item in catalog], ['pan_zoom', 'rotate_3d', 'rotate_3d'])
        self.assertTrue(all(item['description'] for item in catalog))
        response = await self.client.get('/templates/mau_01',
                                         headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 200)
        template = response.json()
        self.assertEqual(set(template), {'template', 'html', 'css', 'js'})
        self.assertEqual(template['template'], 'mau_01')
        for field, filename in (('html', 'index.html'),
                                ('css', 'style.css'), ('js', 'app.js')):
            self.assertEqual(template[field],
                             (BASE / 'templates' / 'mau_01' / filename)
                             .read_text(encoding='utf-8'))
        self.execute.assert_not_called()

    async def test_template_loader_uses_configured_directory(self):
        config = {
            'defaultTemplate': 'mau_01',
            'templates': {
                'mau_01': {
                    'name': 'Bản đồ mẫu 01',
                    'path': 'mau_01',
                },
            },
        }
        assets = {'html': '<main id="map"></main>',
                  'css': '#map { height: 100%; }',
                  'js': 'const map = true;'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'mau_01'
            folder.mkdir()
            (root / 'config.json').write_text(json.dumps(config), encoding='utf-8')
            for field, filename in (('html', 'index.html'),
                                    ('css', 'style.css'), ('js', 'app.js')):
                (folder / filename).write_text(assets[field], encoding='utf-8')

            with patch.object(template_service, 'TEMPLATE_DIR', root):
                self.assertEqual(server.load_template(), {
                    'template': 'mau_01', **assets,
                })
                response = await self.client.get(
                    '/templates/mau_01', headers={'X-API-Key': 'test-token'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'template': 'mau_01', **assets})
        self.execute.assert_not_called()

    async def test_templates_require_authentication(self):
        for headers in ({}, {'X-API-Key': 'incorrect-token'}):
            for path in ('/templates', '/templates/mau_01'):
                response = await self.client.get(path, headers=headers)
                self.assertEqual(response.status_code, 401)
        response = await self.client.get('/templates/khong_co',
                                         headers={'X-API-Key': 'test-token'})
        self.assertEqual(response.status_code, 404)
        self.execute.assert_not_called()

    async def test_large_prompt_is_sent_in_full_through_stdin(self):
        prompt = 'Dữ liệu tiếng Việt\n' * 10000
        self.assertGreater(len(prompt.encode('utf-8')), 131072)
        response = await self.post({'prompt': prompt, 'model': 'client-selected-model'})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(prompt, self.execute.call_args.args)
        self.process.communicate.assert_awaited_once_with(input=prompt.encode('utf-8'))

    async def test_missing_or_incorrect_token_does_not_start_codex(self):
        for headers in ({}, {'X-API-Key': 'incorrect-token'}):
            with self.subTest(headers=headers):
                response = await self.client.post('/analyze', json={
                    'prompt': 'Hello', 'model': 'client-selected-model'},
                                            headers=headers)
                self.assertEqual(response.status_code, 401)
        self.execute.assert_not_called()

    async def test_invalid_requests_do_not_start_codex(self):
        for payload in ({}, {'prompt': 'Hello'},
                        {'model': 'client-selected-model'},
                        {'prompt': '', 'model': 'client-selected-model'},
                        {'prompt': None, 'model': 'client-selected-model'},
                        {'prompt': 123, 'model': 'client-selected-model'},
                        {'prompt': 'Hello', 'model': ''},
                        {'prompt': 'Hello', 'model': None},
                        {'prompt': 'Hello', 'model': 123},
                        {'prompt': 'Hello', 'model': 'x" & whoami'},
                        {'prompt': 'Hello', 'model': 'client-selected-model',
                         'unexpected': {}}):
            with self.subTest(payload=payload):
                self.assertEqual((await self.post(payload)).status_code, 422)
        self.execute.assert_not_called()

    async def test_codex_failure_returns_generic_error_and_cleans_directory(self):
        self.process.returncode = 1
        self.process.communicate.return_value = (b'', b'private diagnostic output')
        response = await self.post({'prompt': 'Hello', 'model': 'client-selected-model'})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {'detail': 'Codex execution failed'})
        self.assertFalse(self.workdirs[0].exists())

    async def test_missing_codex_returns_service_error(self):
        self.executable.side_effect = server.HTTPException(
            503, 'Codex CLI not found; set CODEX_CLI_PATH or PATH')
        response = await self.post({'prompt': 'Hello', 'model': 'client-selected-model'})
        self.assertEqual(response.status_code, 503)
        self.execute.assert_not_called()
        self.assertEqual(response.json()['detail'],
                         'Codex CLI not found; set CODEX_CLI_PATH or PATH')

    async def test_codex_spawn_failure_returns_service_error(self):
        self.execute.side_effect = FileNotFoundError('codex.cmd')
        response = await self.post({'prompt': 'Hello', 'model': 'client-selected-model'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['detail'],
                         'Could not start Codex CLI; check CODEX_CLI_PATH or PATH')
        self.execute.assert_awaited_once()


class ImageGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = AsyncClient(transport=ASGITransport(app=server.app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)

    async def post(self, payload=None, key='test-token'):
        return await self.client.post('/generate-image', json=payload or {'prompt': 'Cat', 'model': 'client-model'},
                                      headers={'X-API-Key': key})

    async def test_auth_validation_and_no_unnecessary_backend_call(self):
        with patch.object(server, 'generate_one', new_callable=AsyncMock) as generate:
            self.assertEqual((await self.post(key='wrong')).status_code, 401)
            for payload in ({'prompt': ' ', 'model': 'client-model'},
                            {'prompt': 'Cat', 'model': 'client-model', 'size': [0, 10]},
                            {'prompt': 'Cat', 'model': 'client-model', 'quality': 'unknown'},
                            {'prompt': 'Cat', 'model': 'client-model', 'reference_images': ['bad']},
                            {'prompt': 'Cat', 'model': 'client-model', 'reference_images': ['bad'] * 6}):
                self.assertEqual((await self.post(payload)).status_code, 422)
            generate.assert_not_called()

    async def test_image_endpoint_delegates_files_to_python_backend(self):
        payload = {'success': True, 'data': [{'b64_json': 'PNG'}], 'usage': USAGE,
                   'metrics': {'model_steps': 2, 'image_tool_calls': 1}}
        with patch.object(server, 'generate_one', new_callable=AsyncMock, return_value=payload) as generate:
            response = await self.post({'prompt': 'Cat', 'model': 'client-model', 'size': [512, 512],
                                        'quality': 'high', 'transparent': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        data, references, _ = generate.call_args.args
        self.assertEqual(data.size, (512, 512))
        self.assertTrue(data.transparent)
        self.assertEqual(data.quality, 'high')
        self.assertEqual(references, [])

    async def test_image_failure_preserves_usage_and_metrics(self):
        metrics = {'model_steps': 3, 'image_tool_calls': 0}
        with patch.object(server, 'generate_one', new_callable=AsyncMock,
                          side_effect=server.ImageFailure('Image budget exhausted', usage=USAGE, metrics=metrics)):
            response = await self.post()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['usage'], USAGE)
        self.assertEqual(response.json()['metrics'], metrics)

    def test_cumulative_and_repeated_cli_usage_is_not_summed(self):
        self.assertEqual(server.parse_codex_events(events('one') + b'\n' + events('two'))[1], USAGE)


class CodexExecutableTests(unittest.TestCase):
    def test_windows_uses_npm_command(self):
        with patch.object(server.os, 'name', 'nt'), \
                patch.object(server.shutil, 'which',
                             side_effect=lambda name: {
                                 'codex.cmd': r'C:\\npm\\codex.cmd',
                             }.get(name)) as which, \
                patch.dict(server.os.environ, {'CODEX_CLI_PATH': ''}):
            self.assertEqual(server.resolve_codex_executable(),
                             r'C:\\npm\\codex.cmd')
        which.assert_called_once_with('codex.cmd')

    def test_windows_does_not_fall_back_to_exe(self):
        with patch.object(server.os, 'name', 'nt'), \
                patch.object(server.shutil, 'which',
                             side_effect=lambda name: {
                                 'codex.exe': r'C:\\extension\\codex.exe',
                             }.get(name)) as which, \
                patch.dict(server.os.environ, {'CODEX_CLI_PATH': ''}):
            with self.assertRaises(server.HTTPException) as error:
                server.resolve_codex_executable()
        self.assertEqual(error.exception.status_code, 503)
        which.assert_called_once_with('codex.cmd')

    def test_configured_path_takes_priority(self):
        with patch.dict(server.os.environ,
                        {'CODEX_CLI_PATH': r'C:\\custom\\codex.cmd'}), \
                patch.object(server.shutil, 'which') as which:
            self.assertEqual(server.resolve_codex_executable(),
                             r'C:\\custom\\codex.cmd')
        which.assert_not_called()


if __name__ == '__main__':
    unittest.main()
