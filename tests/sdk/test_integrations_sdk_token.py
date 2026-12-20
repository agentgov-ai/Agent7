"""SDK: optional integration token header, backward compatible."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent7/sdk"))

from ai_governance.sinks.http import HttpSink  # noqa: E402


class _Response:
    status = 200

    def close(self) -> None:
        pass


class SdkTokenTests(unittest.TestCase):
    def _captured_headers(self) -> dict[str, str]:
        captured: dict[str, str] = {}

        def opener(request, timeout):  # noqa: ANN001
            captured.update({k.lower(): v for k, v in request.header_items()})
            return _Response()

        HttpSink("http://agent7.local/evidence/events", opener=opener).emit({"event_id": "e1"})
        return captured

    def test_no_token_means_no_header(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT7_INTEGRATION_TOKEN", None)
            self.assertNotIn("x-agent7-token", self._captured_headers())

    def test_token_sent_as_header(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT7_INTEGRATION_TOKEN": "a7i_example_token"}):
            self.assertEqual(self._captured_headers()["x-agent7-token"], "a7i_example_token")
