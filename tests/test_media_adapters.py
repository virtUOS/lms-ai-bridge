"""Moodle and ILIAS send recordings to the bridge for transcription, as Stud.IP does.

The bridge has transcribed audio and video since 2026-08, but only the Stud.IP
adapter ever collected any: the Moodle and ILIAS adapters learned to download
files after transcription landed, and only for documents. A lecture recording
uploaded to a Moodle or ILIAS course was skipped as "no extractor for this
format".

Every platform is stubbed. What is pinned down: recordings land in `media`
with a reference back into the LMS; documents never do; an oversized file is
not sent; nothing is collected when the bridge cannot transcribe; and a course
of recordings alone still gets indexed.
"""
from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "adapters"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ilias_adapter  # noqa: E402
import moodle_adapter  # noqa: E402
import studip_adapter  # noqa: E402
from test_ilias_adapter import COURSE_XML, envelope, file_xml, tree_xml  # noqa: E402

AUDIO = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64


class TestMoodle(unittest.TestCase):
    def _sections(self, files):
        return [{"id": 1, "name": "Woche 1", "summary": "", "modules": [{
            "id": 22, "name": "Material", "modname": "resource", "description": "",
            "contents": [
                {"type": "file", "filename": name, "mimetype": mime, "filesize": size,
                 "fileurl": f"https://moodle.example/webservice/pluginfile.php/1/"
                            f"mod_resource/content/1/{name}?forcedownload=1"}
                for name, mime, size in files],
        }]}]

    def _fetch(self, files, media):
        downloads: list[str] = []

        def call(function, **params):
            if function == "core_course_get_contents":
                return self._sections(files)
            if function == "core_course_get_courses":
                return [{"id": 5, "fullname": "Generative KI", "summary": ""}]
            raise AssertionError(function)

        def download(url):
            downloads.append(url.split("/")[-1].split("?")[0])
            return AUDIO

        with mock.patch.object(moodle_adapter, "moodle_call", side_effect=call), \
             mock.patch.object(moodle_adapter, "moodle_download", download):
            moodle_adapter.fetch_course_documents(5, media=media)
        return downloads

    def test_a_recording_is_collected_with_its_place_in_the_course(self):
        media: list = []
        self._fetch([("vorlesung.m4a", "audio/mp4", 5_000_000)], media)
        self.assertEqual(len(media), 1)
        item = media[0]
        self.assertEqual(item["title"], "vorlesung.m4a")
        # The same reference as a document from this module, so the citation
        # links to the activity in Moodle.
        self.assertEqual(item["activity_ref"], "moodle:5:file:22:resource:vorlesung.m4a")
        self.assertEqual(item["folder"], "Woche 1")
        self.assertEqual(item["course_name"], "Generative KI")
        self.assertEqual(base64.b64decode(item["content_base64"]), AUDIO)

    def test_video_counts_too(self):
        media: list = []
        self._fetch([("sitzung3.mp4", "video/mp4", 50_000_000)], media)
        self.assertEqual([m["title"] for m in media], ["sitzung3.mp4"])

    def test_an_oversized_recording_is_not_even_downloaded(self):
        # Moodle reports the size up front, so the cap costs no bandwidth.
        media: list = []
        downloads = self._fetch([("ganzes-semester.mp4", "video/mp4", 900_000_000)], media)
        self.assertEqual(media, [])
        self.assertEqual(downloads, [])

    def test_without_a_media_list_recordings_are_not_downloaded(self):
        downloads = self._fetch([("vorlesung.m4a", "audio/mp4", 5_000_000)], None)
        self.assertEqual(downloads, [])


class TestIlias(unittest.TestCase):
    def _fetch(self, filename, blob, media):
        def call(operation, params, timeout=120):
            p = dict(params)
            if operation == "getCourseXML":
                return ilias_adapter.parse_soap_result(
                    operation, envelope(operation, "xml", COURSE_XML))
            if operation == "getTreeChilds":
                objs = ([("fold", 101, 43, "Aufzeichnungen", "")] if p["ref_id"] == "42"
                        else [("file", 103, 45, "Vorlesung", "")])
                return ilias_adapter.parse_soap_result(
                    operation, envelope(operation, "xml", tree_xml(objs)))
            if operation == "getFileXML":
                return ilias_adapter.parse_soap_result(
                    operation, envelope(operation, "xml", file_xml(filename, blob)))
            raise AssertionError(operation)

        with mock.patch.object(ilias_adapter, "soap_call", side_effect=call):
            return ilias_adapter.fetch_course_documents("42", sid="s", media=media)

    def test_a_recording_is_collected_with_its_place_in_the_course(self):
        media: list = []
        _, docs = self._fetch("vorlesung.m4a", AUDIO, media)
        self.assertEqual(len(media), 1)
        item = media[0]
        self.assertEqual(item["activity_ref"], "ilias:42:file:45:vorlesung.m4a")
        self.assertEqual(item["folder"], "Aufzeichnungen")
        self.assertEqual(item["course_name"], "Generative KI")
        self.assertEqual(base64.b64decode(item["content_base64"]), AUDIO)
        # A recording is not a document until it has been transcribed.
        self.assertFalse(any(":file:" in d["activity_ref"] for d in docs))

    def test_the_recording_is_titled_with_its_filename(self):
        # ILIAS titles usually drop the extension ("Vorlesung"), and the
        # transcriber guesses the format from the name it is given: without
        # ".m4a" the upload would go out as application/octet-stream.
        media: list = []
        self._fetch("vorlesung.m4a", AUDIO, media)
        self.assertEqual(media[0]["title"], "vorlesung.m4a")

    def test_an_oversized_recording_is_not_sent(self):
        # SOAP returns the bytes inline, so the cap can only apply after the
        # download; it still keeps the file out of the request to the bridge.
        media: list = []
        with mock.patch.object(ilias_adapter, "MEDIA_MAX_MB", 0.00001):
            self._fetch("vorlesung.m4a", AUDIO, media)
        self.assertEqual(media, [])

    def test_without_a_media_list_nothing_is_collected(self):
        _, docs = self._fetch("vorlesung.m4a", AUDIO, None)
        self.assertFalse(any(":file:" in d["activity_ref"] for d in docs))


class TestIndexCourse(unittest.TestCase):
    """The same rule on every platform: ask the bridge, then send recordings."""

    ADAPTERS = (moodle_adapter, ilias_adapter)

    def _index(self, adapter, offers: set[str], docs: list):
        sent: dict = {}
        asked: list = []

        def fetch(cid, scans=None, media=None, **kw):
            asked.append(media is not None)
            if media is not None:
                media.append({"title": "vorlesung.m4a", "content_base64": "AAAA"})
            return f"x:{cid}", list(docs)

        with mock.patch.object(adapter, "_bridge_offers", lambda cap: cap in offers), \
             mock.patch.object(adapter, "fetch_course_documents", fetch), \
             mock.patch.object(adapter, "bridge_post",
                               lambda path, payload: sent.update(payload) or {}):
            adapter.index_course("7")
        return sent, asked

    def test_recordings_are_sent_when_the_bridge_transcribes(self):
        for adapter in self.ADAPTERS:
            sent, _ = self._index(adapter, {"transcription"},
                                  [{"title": "T", "text": "Genug Text für ein Dokument."}])
            self.assertEqual([m["title"] for m in sent["media"]], ["vorlesung.m4a"],
                             adapter.__name__)

    def test_nothing_is_collected_when_it_cannot(self):
        for adapter in self.ADAPTERS:
            sent, asked = self._index(adapter, set(),
                                      [{"title": "T", "text": "Genug Text für ein Dokument."}])
            self.assertEqual(asked, [False], adapter.__name__)
            self.assertNotIn("media", sent, adapter.__name__)

    def test_a_course_of_recordings_alone_is_indexed(self):
        for adapter in self.ADAPTERS:
            sent, _ = self._index(adapter, {"transcription"}, [])
            self.assertEqual(sent["documents"], [], adapter.__name__)
            self.assertTrue(sent["media"], adapter.__name__)


class TestStudipCarriesThePlaceToo(unittest.TestCase):
    """Stud.IP's recordings now say which course and folder they came from,
    like its documents and scans, so a transcript's citation names them too."""

    FILES = {"data": [{"id": "a1", "attributes": {
        "name": "Vorlesung.mp3", "mime-type": "audio/mpeg", "filesize": 1_000_000},
        "relationships": {"folder": {"data": {"type": "folders", "id": "f1"}}}}]}

    def _patched(self):
        return (mock.patch.object(studip_adapter, "studip_get",
                                  lambda path: self.FILES if "file-refs" in path else {}),
                mock.patch.object(studip_adapter, "studip_download", lambda ref: AUDIO),
                mock.patch.object(studip_adapter, "_folder_names",
                                  lambda cid: {"f1": "Aufzeichnungen"}))

    def test_folder_and_course_name_travel_with_the_recording(self):
        a, b, c = self._patched()
        with a, b, c:
            media = studip_adapter.fetch_course_media("C", course_name="Statistik I")
        self.assertEqual(media[0]["folder"], "Aufzeichnungen")
        self.assertEqual(media[0]["course_name"], "Statistik I")

    def test_index_course_hands_the_course_name_on(self):
        seen: dict = {}

        def media(cid, **kw):
            seen.update(kw)
            return []

        with mock.patch.object(studip_adapter, "_bridge_offers", lambda cap: True), \
             mock.patch.object(studip_adapter, "fetch_course_documents",
                               lambda cid, **kw: ("studip:C", [{"text": "x",
                                                                "course_name": "Statistik I"}])), \
             mock.patch.object(studip_adapter, "fetch_course_media", media), \
             mock.patch.object(studip_adapter, "bridge_post", lambda path, payload: payload):
            studip_adapter.index_course("C")
        self.assertEqual(seen.get("course_name"), "Statistik I")


if __name__ == "__main__":
    unittest.main()
