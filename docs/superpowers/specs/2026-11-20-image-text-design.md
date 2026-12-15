# Reading text from scans and images — design

- **Written:** 2026-11-20 · **Status:** built
- **Context:** the bridge reads text layers only. Course material without one is
  invisible to the assistant today.

## Why

Three kinds of course material are lost today:

- **Scanned PDFs** raise "needs OCR, which this module does not do" and are
  skipped.
- **Pages without a text layer inside an otherwise normal PDF**, such as a
  screenshot slide, are dropped as too short, and nobody is told. The skip only
  speaks up when *every* page is empty.
- **Image files** in course folders are skipped as "no extractor for this format".

## Goals

- Read the text of those pages and files, for Stud.IP, Moodle and ILIAS.
- **Each deployment chooses** which model reads them and whether it is an OCR
  model (image in, text out) or a general vision model (needs an instruction).
  Through the same OpenAI-compatible gateway as chat, or a separate endpoint.
- **Off unless configured.** No fallback to the chat model: that would send
  course images to whatever provider chat uses, without anyone deciding.
- **Citations keep working.** Page 12 read from a scan cites "S. 12" in the same
  document as the PDF's text pages, so the `#page=12` link opens it.
- **Cost stays bounded:** only pages that need it, results remembered per file
  content and model, a cap per indexing run.

## Non-goals for this version

- **Describing figures and charts on pages that do have text.** Most slide
  decks have a picture on most pages (logos, photos), so this would send nearly
  every page, and a description is the model's interpretation, which must be
  labelled as such. It is the next step, below.
- Stud.IP Courseware images: they are `sendfile.php` URLs that need a web
  session the API credentials do not give.
- Opencast subtitles: no API route reaches them (checked 2026-11-20).
- The MCP `index_course` tool: it indexes text only and queues no transcription
  either. Scans go through `/v1/index`, as the adapters' `index` command uses.

## Anti-goals

- A scan that silently disappears. A failed page shows in `/v1/jobs`.
- An indexing run that waits for a GPU. Reading runs in the background, as
  transcription does.

## Approaches considered

1. **An OCR service's own `/v1/ocr`** (Mistral's OCR API shape): whole PDF in,
   Markdown per page out, text pages and scanned pages separated by the service.
   Least bridge code, but a second API shape beside the OpenAI-compatible ones,
   and it cannot use a vision model.
2. **OpenAI-compatible chat with one image per page — chosen.** An OCR model
   such as LightOnOCR is called this way (one `image_url`, no prompt,
   temperature 0.2), and a vision model answers the same call. One code path;
   the model name and the mode decide.
   The bridge renders pages with `pdftoppm`, which `poppler-utils` in the
   container already provides.
3. **Read synchronously inside the adapters.** Simplest wiring, but at several
   seconds per page it would block indexing for minutes. Rejected.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `IMAGE_TEXT_MODEL` | unset | Model that reads images. Unset: feature off |
| `IMAGE_TEXT_MODE` | — | `ocr` (image alone) or `vision` (image with a transcription instruction). Required when a model is set; the bridge cannot tell which kind a model is |
| `IMAGE_TEXT_BASE_URL`, `IMAGE_TEXT_API_KEY` | `OPENAI_BASE_URL`, `OPENAI_API_KEY` | For an OCR service that is not behind the gateway |
| `IMAGE_TEXT_MAX_PAGES` | 200 | Pages queued per `/v1/index` request; the rest is reported, not read |
| `IMAGE_TEXT_MAX_CONCURRENT` | 2 | Parallel model calls; a shared GPU is not ours to saturate |
| `IMAGE_TEXT_LONGEST_EDGE` | 2048 | Rendered page size in pixels (longest edge) |
| `IMAGE_TEXT_CACHE` | beside the index store | JSON file of results, keyed by file hash, page, model and mode |

## How it flows

1. **Adapter.** While extracting a PDF, it notes the pages whose text is too
   short to index (the existing 15-character floor). A scanned PDF counts as all
   pages. Image files (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.tif`, `.tiff`,
   `.bmp`) are collected too. Only when `/v1/capabilities` lists `image_text`
   does it send them, as a `scans` list in `/v1/index`: base64 content, title,
   `activity_ref`, licence, course name, folder and, for a PDF, the page numbers.
2. **Bridge.** Queues one job per file on the job runner, with its own
   concurrency limit next to transcription's. For PDF pages, it skips pages with
   no image on them (`pdfimages -list`), since those are dividers or blank.
3. **Job.** Render the page (`pdftoppm -scale-to`), send it to the model, keep
   the text, index it with `replace: false` and the page's locator. Results are
   cached, so re-indexing a course does not pay again.
4. **Status.** `/v1/jobs` counts these jobs. An answer given meanwhile says that
   files are still being read.

Modes:

- `ocr`: one `image_url`, no text, temperature 0.2, `max_tokens` 4096.
- `vision`: an instruction to transcribe the page exactly as Markdown (tables as
  tables), without summarising, translating or correcting, temperature 0.
  `<think>` blocks are stripped. A page with no text returns nothing.

## Next step: figures

A second setting, such as `IMAGE_DESCRIBE_MODEL`, for pages that have a text
layer *and* images. It needs a way to skip decoration, and its output must be
stored as an automatically generated description, separate from the page text,
so an answer never cites it as the lecturer's words.

## Verified after building (2026-11-20)

- The test suite runs with `ResourceWarning` as an error.
- A local bridge in `vision` mode indexed an ILIAS course whose `ocr_test.pdf`
  has no text layer: the page was queued, read, and filed as
  `ocr_test.pdf, S. 1`, and a question about its reference code was answered
  citing that page. Re-indexing finished the scan job without a model call.
- Several vision models, and an OCR model in `ocr` mode, read that page word
  for word. A clean page does not tell them apart; real scans would.
