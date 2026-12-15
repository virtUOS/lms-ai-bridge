"""The LMS AI Bridge — HTTP service.

Standard library only, so `python3 -m bridge.server` is the whole install.

Endpoints (see DESIGN.md for why these four):
    GET  /v1/health         liveness + which providers are configured
    GET  /v1/capabilities   what this deployment can do
    POST /v1/chat           ask, optionally scoped to a course
    POST /v1/index          submit course content for indexing
    POST /v1/forget         delete a course's index
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .auth import (CoursePolicy, IdentityProviderError, authenticate, issuers_from_env,
                   policy_from_env)
from .contract import (
    CONTRACT_VERSION,
    ChatRequest,
    ChatResponse,
    IndexRequest,
    namespace_of,
)
from .providers.builtin_retrieval import BuiltinRetrieval
from .demo_page import render as render_demo_page
from .jobs import JobRunner
from .mcp_server import (HEADER_MISMATCH, UNSUPPORTED_PROTOCOL_VERSION,
                         handle as mcp_handle, header_mismatch as mcp_header_mismatch,
                         request_version as mcp_request_version)
from .providers.embedding_retrieval import EmbeddingRetrieval
from .providers.image_text import ImageTextConfigError, make_image_text
from .providers.transcription import make_transcription
from .scans import (TEXT_FLOOR, TextCache, cache_key, can_render_pdf, image_mime,
                    pages_with_images, pdf_page_count, render_pdf_page)
from .providers.external_stub import ExternalHTTPRetrieval, NullRetrieval
from .providers.openai_chat import EchoChat, OpenAICompatibleChat

# Text-only requests are small; a request carrying media is not. An 18 MB audio
# file becomes ~25 MB of base64, so a limit sized for documents rejects it — and
# because the check happens before the body is read, the client sees a broken
# pipe mid-upload rather than a clean error. Both halves matter: the ceiling,
# and draining the body so the rejection is readable.
#
# This inline-upload shape is the prototype's weakest point. A production
# contract should take a URL the bridge fetches, or a multipart upload, rather
# than base64 inside JSON — see fetch_course_media in the Stud.IP adapter.
MAX_BODY = int(os.environ.get("BRIDGE_MAX_BODY_MB", "512")) * 1024 * 1024


def build_providers():
    """Wire providers from the environment.

    The bridge degrades rather than failing: with no gateway configured it
    serves offline echo chat, so an adapter can still be demonstrated.
    """
    chat = OpenAICompatibleChat()
    if not chat.configured:
        chat = EchoChat()

    # Default is "auto": use what the institution already has, fall back to what
    # always works. An embedding model gives markedly better retrieval — it is
    # the only thing that answers a question sharing no words with the material
    # — but requiring one would exclude institutions that have none. So the
    # better provider is used when configured, and the fallback keeps the
    # capability available everywhere. `/v1/capabilities` reports which is live.
    mode = os.environ.get("RETRIEVAL_PROVIDER", "auto").strip().lower()
    store = index_store_path()

    if mode == "none":
        retrieval = NullRetrieval()
    elif mode == "external":
        retrieval = ExternalHTTPRetrieval()
    elif mode == "builtin":
        retrieval = BuiltinRetrieval(store)
    else:
        embedding = EmbeddingRetrieval(store)
        if embedding.configured:
            retrieval = embedding
        else:
            if mode == "embeddings":
                # Asked for explicitly but unusable: say so rather than silently
                # serving worse retrieval than the operator thinks they have.
                print(
                    "  RETRIEVAL_PROVIDER=embeddings but EMBEDDING_MODEL is not "
                    "set — falling back to lexical retrieval",
                    file=sys.stderr,
                )
            retrieval = BuiltinRetrieval(store)
    return chat, retrieval



# Models do not reliably emit ASCII brackets: gpt-oss-120b answered one question
# citing 【1】 and 【2】 in fullwidth CJK brackets. Matching only "[1]" silently
# discarded every source of a well-grounded answer, which looked far worse than
# the problem it was meant to solve.
_CITATION = re.compile(r"[\[\uFF3B\u3010]\s*(\d+)\s*[\]\uFF3D\u3011]")


def index_store_path() -> Path:
    return Path(os.environ.get("RETRIEVAL_STORE", "")
                or Path(__file__).parent.parent / ".index.json")


def image_text_from_env(env, store: Path):
    """(reader, cache, startup line). Off when unset, and off with the reason
    when misconfigured: a typo in a setting must not take chat down with it."""
    try:
        reader = make_image_text(env)
    except ImageTextConfigError as e:
        return None, None, f"off — {e}"
    if reader is None:
        return None, None, "none (scans skipped)"
    cache = TextCache(env.get("IMAGE_TEXT_CACHE")
                      or Path(store).with_name("image-text-cache.json"))
    pdf = "" if can_render_pdf() else " — image files only: poppler-utils missing, PDF pages unread"
    return reader, cache, f"{reader.name}{pdf}"


def _keep_cited_sources(answer: str, sources: list) -> tuple[str, list]:
    """Return the answer and only the sources it cited, renumbered from 1.

    Two things happen here, both because the alternative confuses a reader:

    - **Uncited sources are dropped.** Retrieval legitimately returns pages that
      mention the topic without answering the question; listing them under a
      refusal makes a sound judgement look like a bug.
    - **The survivors are renumbered.** A model that cites only its fourth hit
      would otherwise produce an answer referring to [4] above a list whose only
      entry is [4], with no [1] to [3] anywhere. Renumbering keeps the answer
      and the source list consistent.
    """
    cited = [int(m) for m in _CITATION.findall(answer)]
    if not cited:
        return answer, []

    order = sorted({c for c in cited if 1 <= c <= len(sources)})
    if not order:
        return answer, []

    renumber = {old: new for new, old in enumerate(order, 1)}
    # Replace longest-first so [10] is not rewritten as [1]0.
    def _sub(m: "re.Match") -> str:
        n = int(m.group(1))
        return f"[{renumber[n]}]" if n in renumber else m.group(0)

    return _CITATION.sub(_sub, answer), [sources[i - 1] for i in order]


class Handler(BaseHTTPRequestHandler):
    server_version = f"lms-ai-bridge/{CONTRACT_VERSION}"
    chat_provider = None
    retrieval_provider = None
    transcription_provider = None
    # Reads scans and images (bridge/providers/image_text.py), and remembers
    # what it read so re-indexing does not pay twice (bridge/scans.py).
    image_text_provider = None
    image_text_cache = None
    jobs = None
    auth_token = ""
    # Per-user tokens (bridge/auth.py): which identity providers are trusted,
    # and which courses their users may search. Set in main().
    identity_issuers: list = []
    course_policy = CoursePolicy("none")
    # Interval between keepalive comments on the MCP GET stream. A class
    # attribute so tests can shorten it.
    mcp_keepalive_seconds = 15.0
    # Who the current request's token belongs to, for the access log: an
    # operator can see which user asked. Set by _caller(), cleared once logged.
    caller_label = ""

    # -- plumbing --

    def log_message(self, fmt, *args):  # quieter, and to stderr
        who = f" {self.caller_label}" if self.caller_label else ""
        self.caller_label = ""
        sys.stderr.write(f"  {self.address_string()}{who} {fmt % args}\n")

    def _send(self, code: int, payload: dict, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code: int, message: str, headers: dict | None = None) -> None:
        self._send(code, {"error": {"code": code, "message": message}}, headers)

    def _caller(self):
        """Who is calling (bridge/auth.py), or None once a refusal is sent.

        A refused token is a 401 with a Bearer challenge — the one answer on
        which LibreChat refreshes the user's token and retries. An identity
        provider that cannot answer is a 503: the user can fix nothing by
        signing in again, and the operator needs to see it in the log.
        """
        try:
            caller = authenticate(self.headers.get("Authorization", ""),
                                  self.auth_token, self.identity_issuers)
        except IdentityProviderError as e:
            sys.stderr.write(f"  identity provider: {e}\n")
            self._error(503, "identity provider unavailable; see server log")
            return None
        if caller is None:
            self._error(401, "missing or invalid bearer token",
                        {"WWW-Authenticate": 'Bearer realm="lms-ai-bridge"'})
        elif caller.kind == "user":
            self.caller_label = f"user={caller.username}"
        return caller

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            # Drain what the client is sending before refusing, so it gets the
            # error rather than a broken pipe halfway through a 25 MB upload.
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise ValueError(
                f"body is {length / 1_048_576:.0f} MB, over the "
                f"{MAX_BODY / 1_048_576:.0f} MB limit — raise "
                f"BRIDGE_MAX_BODY_MB, or send fewer files per request"
            )
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_OPTIONS(self):  # noqa: N802
        self._send(204, {})

    def do_DELETE(self):  # noqa: N802
        # MCP session termination. This server issues no session ids, so
        # there is nothing to end; acknowledge so a well-behaved client's
        # close() is quiet rather than logging a failure.
        if self.path.rstrip("/") == "/mcp":
            if self._caller() is None:
                return None
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        return self._error(404, f"no such endpoint: {self.path}")

    # -- routes --

    def do_GET(self):  # noqa: N802
        route = self.path.split("?", 1)[0].rstrip("/")

        # MCP streamable HTTP: a client MAY open a GET stream for
        # server-initiated messages. The spec lets a server decline with 405,
        # and this server has nothing to push — but declining breaks HAWKI.
        # Its MCP client (logiscape PHP SDK, HAWKI 2.5.2) opens this stream in
        # a forked copy of the PHP-FPM worker; on a 405 that child exits
        # normally and, as a fork of the worker, finishes the FastCGI request
        # it inherited — the browser's answer stream ends right after the
        # tool call, with no error logged anywhere (2026-09-22). A live
        # stream that stays open keeps the child blocked in curl until HAWKI
        # kills it at the end of the turn, which is what every other MCP
        # server it works with does.
        if route == "/mcp":
            if self._caller() is None:
                return None
            return self._mcp_stream()

        # A demo surface, not a product — see bridge/demo_page.py. Served from
        # the bridge so there is no build step and nothing extra to run.
        if route in ("/demo", "/demo/index.html"):
            return self._send_html(render_demo_page(os.environ.get("STUDIP_URL", "")))

        # What is still being transcribed for a course. The demo polls this to
        # show that questions are answerable while recordings are processing;
        # an LMS adapter could use it to show the same thing to a teacher.
        # What is indexed for a course. An LMS needs this to answer "has this
        # course been prepared yet?" without asking a question and inferring
        # from the silence — and inferring is what the demo did wrong: it
        # probed with a nonsense question, retrieved nothing (correctly), and
        # reported an indexed course as empty.
        if route == "/v1/index/status":
            from urllib.parse import parse_qs, urlparse       # noqa: PLC0415
            params = parse_qs(urlparse(self.path).query)
            course_ref = (params.get("course_ref") or [""])[0]
            provider = self.retrieval_provider
            counts = getattr(provider, "count", None)
            chunks = counts(course_ref) if callable(counts) else 0
            return self._send(200, {
                "course_ref": course_ref,
                "indexed": chunks > 0,
                "chunks": chunks,
                "provider": provider.name,
            })

        if route == "/v1/jobs":
            from urllib.parse import parse_qs, urlparse       # noqa: PLC0415
            params = parse_qs(urlparse(self.path).query)
            course_ref = (params.get("course_ref") or [""])[0]
            if self.jobs is None:
                return self._send(200, {"pending": 0, "done": 0, "failed": 0,
                                        "titles": [], "errors": []})
            return self._send(200, self.jobs.status(course_ref).to_dict())

        if self.path.rstrip("/") == "/v1/health":
            return self._send(
                200,
                {
                    "status": "ok",
                    "contract": CONTRACT_VERSION,
                    "providers": {
                        "chat": self.chat_provider.name,
                        "retrieval": self.retrieval_provider.name,
                    },
                },
            )
        if self.path.rstrip("/") == "/v1/capabilities":
            caps = ["chat"]
            if not isinstance(self.retrieval_provider, NullRetrieval):
                caps += ["retrieval", "index"]
            providers = {
                "chat": self.chat_provider.name,
                "retrieval": self.retrieval_provider.name,
            }
            # Advertised only where a provider is configured, so an adapter can
            # hide the feature rather than offer something that will not work.
            if self.transcription_provider is not None:
                caps.append("transcription")
                providers["transcription"] = self.transcription_provider.name
            if self.image_text_provider is not None:
                caps.append("image_text")
                providers["image_text"] = self.image_text_provider.name
            return self._send(
                200,
                {
                    "contract": CONTRACT_VERSION,
                    "capabilities": caps,
                    "providers": providers,
                },
            )
        return self._error(404, f"no such endpoint: {self.path}")

    def do_POST(self):  # noqa: N802
        caller = self._caller()
        if caller is None:
            return None

        route = self.path.rstrip("/")
        # A user's own token reaches the MCP tools, which filter by what that
        # user may see. The REST routes index, forget and answer for any course
        # and were built for the service caller; they stay that way.
        if caller.kind != "service" and route != "/mcp":
            return self._error(403, "per-user tokens are accepted on /mcp only")
        try:
            payload = self._read_json()
        except ValueError as e:
            return self._error(400, f"bad request body: {e}")
        except json.JSONDecodeError as e:
            return self._error(400, f"invalid JSON: {e}")

        try:
            if route == "/mcp":
                return self._mcp(payload, caller)
            if route == "/v1/chat":
                return self._chat(payload)
            if route == "/v1/index":
                return self._index(payload)
            if route == "/v1/forget":
                return self._forget(payload)
        except ValueError as e:
            return self._error(400, str(e))
        except NotImplementedError as e:
            return self._error(501, str(e))
        except RuntimeError as e:
            return self._error(502, str(e))
        except Exception:  # noqa: BLE001 — prototype: surface the trace
            traceback.print_exc()
            return self._error(500, "internal error; see server log")

        return self._error(404, f"no such endpoint: {self.path}")

    # -- handlers --

    def _chat(self, payload: dict):
        req = ChatRequest.from_dict(payload)
        question = req.messages[-1].content if req.messages else ""

        sources, passages = [], []
        if req.course_ref:
            sources = self.retrieval_provider.retrieve(req.course_ref, question)
            passages = self.retrieval_provider.passages(req.course_ref, question)

        context = list(zip(sources, passages)) if sources else None
        # `grounded` is true whenever a course was named — even if retrieval
        # found nothing, so the provider refuses instead of answering from
        # general knowledge. See SYSTEM_NO_CONTEXT in openai_chat.py.
        answer, usage = self.chat_provider.complete(
            req.messages, context, grounded=bool(req.course_ref)
        )

        # Return only the sources the answer actually cited.
        #
        # Retrieval legitimately returns pages that mention the topic without
        # answering the question — asked about experiences with E-Klausuren, a
        # course handout mentioning "OpenBooks-Klausuren" is a correct lexical
        # hit and a useless citation. The model says so and declines; listing
        # the four hits underneath makes a sound judgement look like a bug.
        #
        # Done here rather than in each adapter so every LMS gets it, and after
        # the model call because only the answer knows what it used.
        answer, sources = _keep_cited_sources(answer, sources)

        # An answer given while recordings are still being transcribed is
        # grounded in incomplete material. Say so in the answer itself — the
        # person asking is the one who needs to know.
        note = self.jobs.note(req.course_ref) if (self.jobs and req.course_ref) else ""
        if note:
            answer = f"{answer}\n\n{note}"

        resp = ChatResponse(
            answer=answer,
            sources=sources,
            usage=usage,
            provider={
                "chat": self.chat_provider.name,
                "retrieval": self.retrieval_provider.name,
                "lms": namespace_of(req.course_ref) if req.course_ref else "none",
            },
        )
        return self._send(200, resp.to_dict())

    def _index(self, payload: dict):
        scans = payload.get("scans") or []
        if not payload.get("documents") and (scans or payload.get("media")):
            # A course of scans or recordings alone has no text to index yet.
            # Re-index semantics still hold: the old index goes, the background
            # jobs fill the new one.
            course_ref = str(payload.get("course_ref") or "")
            if not course_ref:
                raise ValueError("course_ref is required")
            replace = bool(payload.get("replace", True))
            if replace:
                self.retrieval_provider.forget(course_ref)
            n_docs, chunks = 0, 0
        else:
            req = IndexRequest.from_dict(payload)
            course_ref, replace = req.course_ref, req.replace
            n_docs, chunks = len(req.documents), self.retrieval_provider.index(req)

        # Audio arrives as a separate list so the text path never waits on it:
        # `media` entries are queued, transcribed in the background, and indexed
        # when ready. See bridge/jobs.py for why this is not synchronous.
        queued = self._queue_media(course_ref, payload.get("media") or [])
        # Scans likewise: a page takes a model call of several seconds.
        files, pages, skipped = self._queue_scans(course_ref, scans)

        return self._send(
            200,
            {
                "course_ref": course_ref,
                "documents": n_docs,
                "chunks": chunks,
                "replaced": replace,
                "provider": self.retrieval_provider.name,
                "transcription_queued": queued,
                "image_text_queued": files,
                "image_text_pages": pages,
                "image_text_skipped": skipped,
            },
        )

    def _queue_scans(self, course_ref: str, scans: list) -> tuple[int, int, int]:
        """Queue scans for reading. Returns (files queued, pages queued, pages skipped).

        Pages over `IMAGE_TEXT_MAX_PAGES` are skipped and counted: the cap is
        what keeps one course from occupying a shared GPU, or a paid API, for
        an afternoon.
        """
        reader = self.image_text_provider
        if not scans or reader is None or self.jobs is None:
            return 0, 0, 0

        budget, files, queued, skipped = reader.max_pages, 0, 0, 0
        for item in scans:
            if not isinstance(item, dict) or not item.get("content_base64"):
                continue
            try:
                blob = base64.b64decode(item["content_base64"])
            except (ValueError, TypeError):
                continue
            meta = {k: str(item.get(k) or "") for k in
                    ("activity_ref", "title", "licence", "course_name", "folder")}
            meta["title"] = meta["title"] or "Scan"

            if blob.startswith(b"%PDF"):
                try:
                    if not can_render_pdf():
                        raise RuntimeError("poppler-utils is not installed, so PDF "
                                           "pages cannot be rendered for reading")
                    wanted = item.get("pages") or range(1, pdf_page_count(blob) + 1)
                    # A short page with no image is a divider or blank: nothing to read.
                    drawn = pages_with_images(blob)
                    pages = [int(p) for p in wanted if int(p) in drawn]
                except RuntimeError as e:
                    self._fail_job(course_ref, meta["title"], e)
                    continue
                take = pages[:max(budget, 0)]
                units = [(f"S. {p}", p) for p in take]
                skipped += len(pages) - len(take)
            else:
                if not image_mime(blob):
                    self._fail_job(course_ref, meta["title"],
                                   RuntimeError("not an image format the reader accepts"))
                    continue
                units = [("", 0)] if budget > 0 else []
                skipped += 0 if units else 1
            if not units:
                continue

            budget -= len(units)
            queued += len(units)
            files += 1
            self.jobs.submit(course_ref, meta["title"],
                             lambda blob=blob, units=units, meta=meta:
                                 self._read_scan(course_ref, blob, units, meta),
                             kind="scan")
        return files, queued, skipped

    def _fail_job(self, course_ref: str, title: str, error: Exception) -> None:
        """Record a scan that cannot be read, so it shows in /v1/jobs."""
        def work() -> None:
            raise error
        self.jobs.submit(course_ref, title, work, kind="scan")

    def _read_scan(self, course_ref: str, blob: bytes, units: list, meta: dict) -> None:
        """Read one file's pages, index what was read, then report failures."""
        reader, cache = self.image_text_provider, self.image_text_cache
        docs, errors = [], []
        for locator, page in units:
            key = cache_key(blob, page, reader.name)
            text = cache.get(key) if cache is not None else None
            if text is None:
                try:
                    if page:
                        text = reader.read(render_pdf_page(blob, page, reader.longest_edge),
                                           "image/png")
                    else:
                        text = reader.read(blob, image_mime(blob))
                except Exception as e:                       # noqa: BLE001
                    errors.append(f"{locator or 'Bild'}: {str(e)[:150]}")
                    continue
                if cache is not None:
                    cache.put(key, text)
            body = re.sub(r"\s+", " ", text).strip()
            if len(body) >= TEXT_FLOOR:
                docs.append({**meta, "locator": locator, "text": body})
        if docs:
            # `replace: False` — the course's text is already indexed and must
            # not be dropped when a scan's pages land.
            self.retrieval_provider.index(IndexRequest.from_dict(
                {"course_ref": course_ref, "documents": docs, "replace": False}))
        if errors:
            raise RuntimeError(f"{len(errors)} of {len(units)} pages not read; {errors[0]}")

    def _queue_media(self, course_ref: str, media: list) -> int:
        """Queue audio/video for background transcription. Returns how many."""
        if not media or self.transcription_provider is None or self.jobs is None:
            return 0

        queued = 0
        for item in media:
            if not isinstance(item, dict) or not item.get("content_base64"):
                continue
            # The same fields a scan keeps, so a transcript's citation names the
            # course and folder as well as the file and the time.
            meta = {k: str(item.get(k) or "") for k in
                    ("activity_ref", "title", "licence", "course_name", "folder")}
            meta["title"] = meta["title"] or "Aufnahme"
            title = meta["title"]
            try:
                blob = base64.b64decode(item["content_base64"])
            except (ValueError, TypeError):
                continue

            def work(blob=blob, meta=meta):
                units = self.transcription_provider.transcribe(blob, meta["title"])
                docs = [
                    {**meta, "locator": locator, "text": text}
                    for locator, text in units if text.strip()
                ]
                if docs:
                    # `replace: False` — the text material is already indexed
                    # and must not be dropped when a transcript lands.
                    self.retrieval_provider.index(IndexRequest.from_dict(
                        {"course_ref": course_ref, "documents": docs,
                         "replace": False}))

            self.jobs.submit(course_ref, title, work)
            queued += 1
        return queued

    def _mcp_stream(self) -> None:
        """Hold an empty SSE stream open until the client disconnects.

        Only comments are ever sent — this server has no server-initiated
        messages. The keepalive doubles as the disconnect detector: writing to
        a socket the peer has closed raises, and the thread ends. See
        `do_GET` for why this exists.
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            while True:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                time.sleep(self.mcp_keepalive_seconds)
        except OSError:
            pass  # client went away; that is the normal end of this stream
        self.close_connection = True
        return None

    def _mcp(self, payload: dict, caller):
        """The MCP server over HTTP: one JSON-RPC message per POST, JSON back.

        Same handler and same retrieval provider as the stdio server, so the
        two transports cannot drift. This is the shape HAWKI's MCP client
        speaks (a plain POST with `Authorization: Bearer`, JSON body in
        return), and the simplest form of MCP's streamable-HTTP transport. A
        notification gets 202 and no body, per the transport spec.

        The service caller sees everything, as before; a user caller sees what
        `course_policy` lets them (bridge/auth.py).
        """
        if not isinstance(payload, dict):
            return self._send(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": "invalid request"}})
        version = mcp_request_version(payload)
        if version is not None:
            problem = mcp_header_mismatch(payload, self.headers.get)
            if problem:
                return self._send(400, {"jsonrpc": "2.0", "id": payload.get("id"), "error": {
                    "code": HEADER_MISMATCH, "message": f"Header mismatch: {problem}"}})
        user = None if caller.kind == "service" else caller
        reply = mcp_handle(payload, self.retrieval_provider,
                           user=user, may_see=self.course_policy)
        if reply is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        # A modern request's errors carry HTTP status codes of their own, which
        # is how a client tells this server from a legacy one. Legacy requests
        # keep getting 200 for everything, as before.
        status = 200
        if version is not None and "error" in reply:
            status = {UNSUPPORTED_PROTOCOL_VERSION: 400, -32601: 404}.get(reply["error"]["code"], 200)
        return self._send(status, reply)

    def _forget(self, payload: dict):
        course_ref = str(payload.get("course_ref") or "")
        if not course_ref:
            raise ValueError("course_ref is required")
        removed = self.retrieval_provider.forget(course_ref)
        return self._send(200, {"course_ref": course_ref, "removed_chunks": removed})


def main() -> int:
    host = os.environ.get("BRIDGE_HOST", "127.0.0.1")
    port = int(os.environ.get("BRIDGE_PORT", "8080"))

    chat, retrieval = build_providers()
    Handler.chat_provider = chat
    Handler.retrieval_provider = retrieval
    Handler.transcription_provider = make_transcription()
    reader, cache, image_text_line = image_text_from_env(os.environ, index_store_path())
    Handler.image_text_provider, Handler.image_text_cache = reader, cache
    Handler.jobs = JobRunner(
        max_workers=int(os.environ.get("ASR_MAX_CONCURRENT", "2")),
        limits={"scan": reader.max_concurrent if reader else 1})
    Handler.auth_token = os.environ.get("BRIDGE_TOKEN", "")
    Handler.identity_issuers = issuers_from_env()
    Handler.course_policy = policy_from_env()

    print(f"LMS AI Bridge {CONTRACT_VERSION}")
    print(f"  chat provider      : {chat.name}")
    tp = Handler.transcription_provider
    print(f"  transcription      : {tp.name if tp else 'none (audio skipped)'}")
    print(f"  image text         : {image_text_line}")
    print(f"  retrieval provider : {retrieval.name}")
    if isinstance(chat, EchoChat):
        print("  NOTE: no OPENAI_BASE_URL configured — running in offline echo mode.")
    for issuer in Handler.identity_issuers:
        checked = (f"introspection, audience {issuer.audience}" if issuer.mode == "introspection"
                   else f"userinfo, clients {', '.join(issuer.allowed_clients)}")
        courses = Handler.course_policy.mode
        if courses == "allowlist":
            courses += f" ({len(Handler.course_policy.allowlist)} users)"
        print(f"  per-user tokens    : {issuer.issuer} ({checked}), courses: {courses}")
        if issuer.mode == "userinfo":
            print("  WARNING: userinfo mode accepts any genuine token from the allowed clients; "
                  "it cannot check that a token was issued for this bridge, which the MCP "
                  "authorisation spec requires. Set BRIDGE_OIDC_CLIENT_ID/SECRET (introspection) "
                  "once the identity provider has a client for the bridge.")
    if Handler.identity_issuers and Handler.course_policy.mode == "all":
        print("  NOTE: BRIDGE_USER_COURSES=all — every signed-in user can search every "
              "indexed course. For testing the login path only.")
    if not Handler.auth_token and not Handler.identity_issuers:
        print("  NOTE: BRIDGE_TOKEN unset — no authentication (prototype default).")
    print(f"  listening on http://{host}:{port}")
    print(f"  MCP over HTTP      : POST http://{host}:{port}/mcp  (stdio: python3 -m bridge.mcp_server)")
    print()

    try:
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
