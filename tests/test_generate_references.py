"""Actual image attachments for text/style generation; no Codex calls."""
import base64
import io
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
import unittest

from PIL import Image
from httpx import ASGITransport, AsyncClient
from test_server import server, events


class GenerateReferencesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = AsyncClient(transport=ASGITransport(app=server.app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        stream = io.BytesIO()
        Image.new('RGB', (8, 8), '#8b77c1').save(stream, format='PNG')
        self.raw = stream.getvalue()
        self.image = 'data:image/png;base64,' + base64.b64encode(self.raw).decode()

    async def test_generate_attaches_real_png_and_cleans_it_after_execution(self):
        process = Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(events('A violet line style'), b''))
        paths = []

        async def execute(*command, **kwargs):
            index = command.index('--image')
            path = Path(command[index + 1])
            self.assertEqual(path.read_bytes(), self.raw)
            self.assertEqual(path.parent, Path(kwargs['cwd']))
            paths.append(path)
            return process

        with patch.object(server.asyncio, 'create_subprocess_exec', side_effect=execute), \
                patch.object(server, 'resolve_codex_executable', return_value='codex-test'):
            response = await self.client.post('/generate', headers={'X-API-Key': 'test-token'},
                json={'prompt': 'Describe this style', 'model': 'test', 'reference_images': [self.image]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['result'], 'A violet line style')
        self.assertFalse(paths[0].exists())
        process.communicate.assert_awaited_once_with(input=b'Describe this style')

    async def test_invalid_images_and_unauthorized_calls_never_start_codex(self):
        with patch.object(server.asyncio, 'create_subprocess_exec') as execute:
            for refs in (['bad'], [self.image] * 6):
                response = await self.client.post('/generate', headers={'X-API-Key': 'test-token'},
                    json={'prompt': 'Style', 'model': 'test', 'reference_images': refs})
                self.assertEqual(response.status_code, 422)
            response = await self.client.post('/generate', json={
                'prompt': 'Style', 'model': 'test', 'reference_images': [self.image]})
            self.assertEqual(response.status_code, 401)
            execute.assert_not_called()
