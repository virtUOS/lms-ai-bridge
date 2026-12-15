# LMS AI Bridge

**Gets course material out of a learning management system and prepares it for
an AI system to index.** Stud.IP, Moodle and ILIAS.

Built at [virtUOS](https://www.virtuos.uni-osnabrueck.de/), Osnabrück
University, as part of the **LernKI** project (Stiftung Innovation in der
Hochschullehre). Status: **working prototype**, not production software.

## What problem this solves

An AI assistant that can answer questions about a course needs the course's
material. Getting it out is the unglamorous part, and it is different on every
platform: Stud.IP has a JSON-API, Moodle has web services, ILIAS has a SOAP
server in core. Meanwhile the material itself is PDFs, slide decks, spreadsheets,
structured Courseware pages and audio recordings.

This component does that job and hands over text with the metadata that only
extraction can know:

- **Where a passage came from** — "S. 12", "Folie 25", "0:00", a chapter title.
  A citation nobody can check is barely a citation.
- **Under what licence**, and whether the account was even allowed to download
  it. Copying course material into a vector store is where a data-protection
  review lands, and that metadata exists at extraction time and nowhere else.

**It deliberately does not** try to be a RAG engine. Retrieval, chunking and
embedding are included so the adapters could be tested end to end, and as a
fallback for an institution that has no store of its own — not as a
contribution. Two funded German teams (ByCS/ISB's `local_ai_content` and
OSKI.nrw's LMS-RAG) are building engines for Moodle, and the LernKI project has
its own; the point here is to feed whichever one an institution runs.

```
  Moodle        ILIAS        Stud.IP          ← thin adapters, one per platform
     └────────────┼────────────┘
                  ▼
          LMS AI Bridge                       ← extraction + preparation
                  │
     ┌────────────┼─────────────┐
     ▼            ▼             ▼
   chat      retrieval    transcription       ← pluggable providers:
                                                 whatever the institution runs
```

## Everything is a provider slot

No AI infrastructure is bundled. Chat, embeddings, transcription and reading
images are interfaces configured from the environment, so an institution uses what it
already operates:

| Capability | Contract | Example in use here |
|---|---|---|
| Chat | any OpenAI-compatible endpoint | a LiteLLM gateway |
| Retrieval | `RetrievalProvider` | `bge-m3` embeddings, or a lexical fallback |
| Transcription | `TranscriptionProvider` | WhisperX/MurmurAI, or plain Whisper |
| Reading scans and images | OpenAI-compatible chat with one image, `IMAGE_TEXT_MODEL` + `IMAGE_TEXT_MODE` (`ocr` or `vision`) | an OCR model, or any vision model on the gateway; off unless set |

Where nothing is configured, the fallbacks keep working — worse, and honestly
labelled. `GET /v1/capabilities` reports which is live, so an LMS adapter can
offer only what a deployment can actually do.

## Try it

    ./demo.sh          # offline: fixtures, no credentials, no network
    ./demo-ui.sh       # browser page against a live Stud.IP course (prompts for a password)
    ./demo-studip.sh   # against a live Stud.IP course (needs STUDIP_URL + credentials)
    ./demo-moodle.sh   # against a live Moodle course (needs MOODLE_URL + MOODLE_TOKEN)
    ./demo-ilias.sh    # against a live ILIAS course (needs ILIAS_URL, ILIAS_CLIENT, ILIAS_USER, ILIAS_PASSWORD)
    python3 -m bridge.mcp_server   # the same contract as an MCP server, for Claude Code/Desktop and other hosts

Python 3.11+, **standard library only** — nothing to install.

Poppler (`pdftotext`) is optional and strongly recommended: PDF text extraction
uses it when present and falls back to a markedly weaker built-in reader when
not. [EXTRACTION.md](EXTRACTION.md) has the measurements.

    apt install poppler-utils      # Debian/Ubuntu
    dnf install poppler-utils      # RHEL/Fedora
    brew install poppler           # macOS

## What works

Verified against a production Stud.IP instance:

- **Documents** — PDF (per page), `.pptx`/`.odp` (per slide, including speaker
  notes), `.xlsx`/`.ods` (per sheet), `.docx`/`.odt`
- **Courseware** — per chapter, with the chapter title as the locator. On some
  courses this is *all* the content: of six courses surveyed, four had
  Courseware and three of those had no files at all
- **Audio and video** — transcribed in the background so indexing never
  blocks; timestamps as locators, speaker labels where the ASR server provides
  them. All three adapters send recordings; files over 200 MB are skipped,
  because they travel inline in the JSON request
- **Moodle pages and books** — a page as one document, a book one per chapter
- **Governance metadata** — licence and download permission per file

Adapters: **Stud.IP** and **Moodle** both work against courses with content,
extracting file contents with page and slide locators; **ILIAS** likewise, over
the core SOAP interface (the RESTPlugin it first assumed does not exist for
ILIAS 10), verified end to end against a live ILIAS 10.11 on 2026-09-22.

## What does not work yet

- **Figures.** Scanned pages, PDF pages without a text layer and image files
  are read (see "File extraction"); diagrams and charts on pages that *have*
  text are not described. That is the next step in
  `docs/superpowers/specs/2026-11-20-image-text-design.md`. Stud.IP Courseware
  images stay out of reach: they need a web session.
- **Per-lecturer AI opt-in.** Everything reachable in a course is currently
  extracted. Only material a lecturer has explicitly released for AI should be —
  this is a precondition for real use and is the next piece of work.
- **Incremental updates.** A course is re-indexed wholesale. Stud.IP exposes an
  ETag per file, which would support syncing only what changed.
- **Legacy `.doc`/`.ppt`/`.xls`** — OLE compound files, refused with a message
  saying so.

## What it actually does, in three flows

The name is abstract, so concretely:

**1. Indexing — LMS to bridge.** An adapter pulls a course's material (files,
Courseware, recordings) and pushes the *text* to `/v1/index`. The bridge stores
chunks and, where an embedding model exists, their vectors. **That copy lives in
the bridge** — which is why `forget()` is in the contract and why licences are
recorded per file: it is a copy of someone's teaching material.

**2. Asking — LMS to bridge to LMS.** A student asks a question *in the LMS*.
The LMS calls `/v1/chat`. The bridge retrieves the relevant passages, calls the
institution's model, and returns **an answer plus citations**. The LMS renders
it. Nothing about the conversation is kept: no history, no user accounts, no
per-student state. **The answers belong to the LMS**, not to the bridge.

**3. Negotiating — before either.** The adapter asks `/v1/capabilities` what
this deployment can do, so one adapter serves an institution with a GPU cluster
and one with nothing.

So: **the index lives here, the answers go home.** The bridge never renders
anything to a student — Moodle's interface is Moodle's job.

Why a bridge rather than a plugin: without it, each of Moodle, ILIAS and Stud.IP
needs its own answer to *which model, where do embeddings come from, how do we
transcribe, who pays, what is the retention policy* — nine implementations
across three platforms, which is what the research found happening. With it: one
contract, three thin adapters, and every AI capability is a slot filled by
whatever the institution already runs.

## As an MCP server

    claude mcp add lms-ai-bridge -- python3 /path/to/lms-ai-bridge/bridge/mcp_server.py

`bridge/mcp_server.py` exposes the contract over MCP's stdio transport — stdlib
only, no SDK — as four tools: `list_indexed_courses(platform?)`,
`index_course(platform, course_id)`, `search_course(course_ref, query,
documents?)` and `forget_course`. Any MCP
host works: Claude Code, Claude Desktop, an IDE. It reads `.env` for the LMS
credentials and the embedding model, and shares the index file with the HTTP
server, so a course indexed by `demo-ilias.sh` is immediately searchable.

The same tools are also served **over HTTP** by the bridge itself, at
`POST /mcp` on the normal server (one JSON-RPC message per request, JSON in
return, `Authorization: Bearer $BRIDGE_TOKEN`). That is the transport
server-side hosts use — HAWKI registers an MCP server as a URL plus API key in
its `config/tools.php` and calls it exactly this way.

**Protocol versions.** Both transports speak MCP 2026-07-28 and the older
revisions (2025-11-25 back to 2024-11-05) side by side, as the spec's
"dual-era" server.
- A client that opens with `initialize` gets the older protocol, unchanged.
  LibreChat does this: its SDK 1.32 knows nothing newer.
- A request that names `2026-07-28` in its `_meta` is answered statelessly,
  and `server/discover` lists both eras. Over HTTP, its `MCP-Protocol-Version`,
  `Mcp-Method` and `Mcp-Name` headers must match the body, or the answer is a
  400 `HeaderMismatch`.

Checked on 2026-10-31 with real clients:
- the TypeScript SDK 1.32.1 stays on 2025-11-25;
- `@modelcontextprotocol/client` 2.4.0 in `auto` mode and HAWKI's
  `logiscape/mcp-sdk-php` 2.0.0 both switch to 2026-07-28 by themselves.

**Per-user tokens (optional, first step).** `/mcp` can also accept a user's
own OIDC access token, as LibreChat sends it with `Authorization: Bearer
{{LIBRECHAT_OPENID_ACCESS_TOKEN}}` (v0.8.8 refreshes it and retries on a 401).
The bridge checks each token at the configured issuer (`BRIDGE_OIDC_*` in
`.env.example`) and learns the username — by introspection, with an audience
check, when it has a client of its own there; otherwise through the userinfo
endpoint, which proves the token genuine but not that it was meant for the
bridge (a stopgap the server warns about, not what the MCP spec asks for). A user caller gets
only `list_indexed_courses` and `search_course`, and the REST routes refuse
them. The static `BRIDGE_TOKEN` keeps full access, unchanged. **Which courses a
user may search is not solved yet:** knowing who the user is does not open the
LMS as that user, and the per-user membership check is still to be built.
Until then `BRIDGE_USER_COURSES` is `none` (a user sees nothing), `allowlist`
(the operator names, per user, the courses they may search — a stand-in for
that check, fail-closed for everyone unlisted) or, for testing only, `all`.
The access log names the user behind each per-user call.

**`search_course` returns passages with citations and no answer.** The host's
model writes the answer and cites the `citation` field; the tool adds a
`confidence` flag (`ok`, `low`, `none`) so a loosely related result is not
mistaken for coverage. This keeps the bridge out of the generation business,
which is the whole argument of this prototype.

**Interactive views (MCP Apps, optional).** With `BRIDGE_MCP_APPS=true`,
`list_indexed_courses` and `search_course` carry a `ui://` view
(`bridge/apps/course_view.html`, one self-contained page) that a host
supporting MCP Apps renders next to the tool call:

- the course list as cards; a card opens the course's materials by folder, and
  a student can tick documents and ask about just those (the view sends the
  question with `ui/message`; `search_course` takes the documents' `doc_id`s);
- the sources of an answer as cards with the passage, its page, slide or
  timestamp, and a link into the LMS.

The materials lists reach the view as `structuredContent`, which hosts do not
pass to the model. Links go to the LMS's own pages, so the LMS decides who may
open a file; the view declares the LMS origins from `STUDIP_URL`, `ILIAS_URL`
and `MOODLE_URL` and opens nothing else. Off by default: hosts that never
asked for views see the tools exactly as before. Tried with LibreChat
v0.8.9-rc1 (`mcpSettings.apps: true`, `mcpAppSandbox.url` on a separate
origin), which asks the user to approve each message a view sends.

**Who this is for.** The MCP server runs *as the user*, with that user's own
LMS credentials — so it can only extract what they may see, and per-user
authorisation costs nothing. That makes it the right shape for individuals
and for other AI applications. It is **not** how course data reaches HAWKI:
HAWKI has its own store and resolves permissions through an admin-level LMS
connection, and pointing it at this server with admin credentials would put
that problem back on the bridge. See [HAWKI.md] in the research repository
(internal) for the division of labour.

## Seeing it work

    ./demo-ui.sh [course_id]

Indexes a course and opens a one-page demo surface showing what a terminal
cannot: citations as links back into Stud.IP, the capability handshake as a
status strip, and recordings transcribing in the background while questions are
already answerable.

**It is scaffolding, not a product.** The real front end is the LMS's. A chat
interface that grew nice enough would be exactly the mistake this prototype
argues against — see `bridge/demo_page.py`.

## The contract

Four endpoints. Everything else is one possible implementation of them.

| Endpoint | Purpose |
|---|---|
| `GET /v1/index/status` | Is a course indexed, and how many chunks — so an LMS can ask directly rather than infer it from an empty answer |
| `GET /v1/health` | Liveness and which providers are configured |
| `GET /v1/capabilities` | What this deployment can do — lets an adapter degrade instead of failing |
| `POST /v1/chat` | Ask; `course_ref` scopes the question to indexed material |
| `POST /v1/index` | Submit course content, per activity |
| `POST /v1/forget` | Delete a course's index |

Three decisions carry most of the weight:

- **`course_ref` is opaque** (`moodle:1234`, `studip:a1b2…`). The bridge scopes
  retrieval by it and never models courses, which avoids inventing a cross-LMS
  ontology.
- **The LMS pushes content; the bridge never reaches back into the LMS.** One
  trust direction, and per-activity opt-in becomes natural rather than bolted on.
- **`sources` is always present**, empty when retrieval is unavailable, so
  adapters need no special-casing.

A citation carries `title`, `locator` (`S. 12`), and — since 2026-09 —
`course_name` and `folder`, so an answer can say *this document, on this page,
in this folder, in this course* rather than naming a file alone. Both are
optional: an adapter that cannot determine them keeps working, and the reader
simply gets a shorter citation. Since 2026-09-23 a source also carries
`licence`: the terms-of-use id Stud.IP reports per file (`CC_BY`,
`UNDEF_LICENSE` for "none chosen"), empty where the LMS reports none — Moodle
and ILIAS do not. It is stored, not enforced: nothing is filtered on it yet.

## What is verified, and what is not

Verified against live instances on 2026-08-24:

| | Result |
|---|---|
| Bridge, end to end | **works** — index, grounded retrieval with citations, forget |
| Stud.IP adapter | **works** against `studip-test.uni-osnabrueck.de` (JSON-API, HTTP Basic, no admin rights needed) |
| Moodle adapter | **works** against `moodle-test-virtuos-openstack.uni-osnabrueck.de` (Moodle 5.1.3+): course description, module text and **file contents with page locators** — 36 documents and 97k characters from one course |
| ILIAS adapter | **works, 2026-09-22** against `lms-ai-bridge.test.hs-osnabrueck.de` (ILIAS 10.11, core SOAP, a read-only account): course description, syllabus and **file contents with page locators** — 37 documents from a seeded course, the scanned PDF refused with the OCR message. `./demo-ilias.sh 86` |

**Verified against a course with content, 2026-08-27.** The first three test
courses returned *zero* documents — not a bug: `core_course_get_contents`
exposes section summaries and module descriptions, and those courses had
neither. On a seeded course it returns the course description and one document
per module.

Two things worth knowing. `core_course_get_contents` does **not** return the
course-level summary, so the adapter fetches it separately — without that, the
one text field a lecturer reliably fills in produces no document at all. And
**the token must be appended to `fileurl` with `&`, not `?`**: that URL already
carries `?forcedownload=1`, and a second query string makes Moodle answer
**HTTP 200 with a JSON error body** saying the token is missing while one is
plainly being sent.

## File extraction

On a typical course the substance lives in the files, not the descriptions — so
the adapters download attachments and index their contents, **one document per
page or slide**. That is what fills `Source.locator`: a citation of
`Vorlesung 3.pdf` cannot be checked, `Vorlesung 3.pdf, S. 12` can.

| Format | Unit |
|---|---|
| PDF | per page |
| `.pptx`, `.odp` | per slide, including speaker notes |
| `.xlsx`, `.ods` | per sheet |
| `.docx`, `.odt` | whole document |
| Stud.IP Courseware | per chapter |

**Install `poppler-utils`.** PDF text comes from `pdftotext` when it is
installed and from a much weaker built-in reader when it is not — on real
documents the difference has been the whole file versus 12% of it. The built-in
reader exists so the demo runs with nothing installed, not because it is good
enough. An indexing run prints which one it used.

**Scans and images are read when a deployment chooses a model for it**
(`IMAGE_TEXT_MODEL`, `IMAGE_TEXT_MODE` in `.env.example`): scanned PDFs, PDF
pages with too little text that carry an image, and image files in course
folders. The adapters send them only when `/v1/capabilities` lists
`image_text`; the bridge reads them in the background like recordings, files
the text under the page it came from (`S. 12`), and remembers it so re-indexing
does not pay twice. Without a model, scanned PDFs are refused rather than
indexed as empty, so a course cannot silently lose a file. Legacy
`.doc`/`.ppt`/`.xls` are refused too. One unreadable file never fails an
indexing run.

> Details — measurements, per-platform download quirks, what Courseware
> deliberately does not index — are in **[EXTRACTION.md](EXTRACTION.md)**.

## An unexpected finding: Stud.IP is the easier platform

Contrary to what the platform research assumed, Stud.IP exposes far more
indexable text than Moodle:

- **Stud.IP** — `wiki-pages`, `courseware-units`, `file-refs`, `folders`, `news`,
  the full `forum-*` tree.
- **Moodle** — section summaries and module descriptions, via one call.

The Stud.IP JSON-API also turned out to carry more than content. See
The Stud.IP KI-Toolbox exposes **per-course AI rules
over REST** and runs an **OpenID Connect provider**. The rules being
machine-readable means a tool can honour a course's AI policy rather than
reimplement it — a governance primitive neither Moodle nor ILIAS has.

## Layout

```
DESIGN.md                     why it is shaped this way
EXTRACTION.md                 formats, locators, per-platform download quirks
bridge/
  contract.py                 the deliverable: types + provider interfaces
  server.py                   HTTP service (stdlib only)
  mcp_server.py               MCP tools, over stdio and at POST /mcp
  documents.py                a course's documents, and links back into the LMS
  apps/course_view.html       the MCP App view (BRIDGE_MCP_APPS)
  providers/
    openai_chat.py            any OpenAI-compatible endpoint, + offline echo
    builtin_retrieval.py      simple lexical retrieval, so the demo is honest
    external_stub.py          how ByCS / OSKI would plug in — deliberately unimplemented
adapters/
  moodle_adapter.py           Moodle web services → bridge
  studip_adapter.py           Stud.IP JSON-API → bridge
  studip_probe.py             what can this account see?
  studip_inspect.py           what is extractable from one course?
fixtures/demo-course.json     offline demo content
tests/                        contract and retrieval tests
```

## What this deliberately does not do

- **Not production-ready.** Shared-token auth at best, no rate limiting, no
  migrations, JSON-file storage.
- **No quotas or budgets.** Those belong in infrastructure — a gateway or
  `local_ai_manager`.
- **Not a better RAG engine.** The built-in retrieval is lexical, not vector, so
  the demo needs no embedding model or vector database. Real deployments should
  use one of the engines that already exist.
- **No data-protection work.** Indexing creates a *copy* of course material, so
  retention and deletion of that copy are live questions. `/v1/forget` exists
  because of that, but no DSFA has been done.

## Intended purpose

**What it is for.** Study support. The bridge gets a course's own material to an
AI assistant, so that students and teachers can ask questions about that course
and get answers that cite their source — which document, which page or slide.
Typical uses: explaining a concept from the lecture, revision, finding where a
topic is covered.

**What it is not for.** It is not intended, designed or tested for any use in
which its output feeds a decision about a person. In particular, not for:

- admitting students, or assigning them to institutions, programmes or courses;
- grading, or producing grade suggestions for exams and coursework;
- assessing what level of education someone should receive;
- monitoring students or detecting cheating during exams.

## Licence

[GPLv3](LICENSE). Chosen to match the ecosystem this is meant to work with —
Moodle itself and ByCS/ISB's `local_ai_content` are GPL — so that code can move
between them without a licence problem.

Copyright © 2026 [virtUOS](https://www.virtuos.uni-osnabrueck.de/), Osnabrück
University. Developed in the LernKI project, funded by the Stiftung Innovation
in der Hochschullehre.
