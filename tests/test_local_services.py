import asyncio
import unittest
from unittest.mock import AsyncMock,patch

from researchpilot.local_services import service_logs


class LocalServiceTests(unittest.TestCase):
    def test_logs_include_docker_stderr_and_redact_secret_lines(self):
        run=AsyncMock(return_value='ready\nAuthorization: private\nhealthy')
        with patch('researchpilot.local_services.docker_executable',return_value='docker'),patch('researchpilot.local_services.command',run):
            result=asyncio.run(service_logs('grobid'))
        self.assertEqual(result['lines'],['ready','[credential line redacted]','healthy'])
        self.assertTrue(run.call_args.kwargs['include_stderr'])

    def test_only_named_existing_service_logs_are_readable(self):
        with self.assertRaises(ValueError):asyncio.run(service_logs('other'))
