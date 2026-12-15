"""`/v1/index` with media: a transcript keeps the place its recording came from.

Scans have carried `course_name` and `folder` through to their indexed pages
since they were added; recordings dropped both, so a transcript's citation named
the file and the timestamp but not the folder it sits in. A fake transcriber
stands in for the ASR server.
"""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import server as bridge_server  # noqa: E402
from bridge.jobs import JobRunner  # noqa: E402
from bridge.providers.builtin_retrieval import BuiltinRetrieval  # noqa: E402
from bridge.providers.openai_chat import EchoChat  # noqa: E402


class FakeTranscriber:
    name = "fake"

    def transcribe(self, data: bytes, filename: str) -> list[tuple[str, str]]:
        return [("0:04", "Unser Merksatz lautet: Erst suchen, dann antworten.")]


class TestTranscriptKeepsItsPlace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.retrieval = BuiltinRetrieval(Path(self.tmp.name) / "index.json")
        H = bridge_server.Handler
        H.retrieval_provider = self.retrieval
        H.chat_provider = EchoChat()
        H.transcription_provider = FakeTranscriber()
        H.image_text_provider = None
        H.jobs = JobRunner(max_workers=1)
        H.auth_token = ""
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        H = bridge_server.Handler
        H.transcription_provider = None
        H.jobs = None
        self.tmp.cleanup()

    def test_folder_and_course_name_reach_the_transcript(self):
        payload = {
            "course_ref": "moodle:5",
            "documents": [{"activity_ref": "moodle:5:course", "title": "Kurs",
                           "text": "Ein Kurs über Sprachmodelle und ihre Grenzen.",
                           "course_name": "Generative KI"}],
            "media": [{"activity_ref": "moodle:5:file:45:resource:merksatz.m4a",
                       "title": "merksatz.m4a", "course_name": "Generative KI",
                       "folder": "Woche 1",
                       "content_base64": base64.b64encode(b"audio").decode()}],
        }
        req = urllib.request.Request(self.base + "/v1/index", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.loads(r.read())["transcription_queued"], 1)
        self.assertTrue(bridge_server.Handler.jobs.wait("moodle:5", timeout=10))

        hits = [s for s, _ in self.retrieval.search("moodle:5", "Merksatz suchen antworten", k=5)
                if s.title == "merksatz.m4a"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].locator, "0:04")
        self.assertEqual(hits[0].folder, "Woche 1")
        self.assertEqual(hits[0].course_name, "Generative KI")


if __name__ == "__main__":
    unittest.main()
