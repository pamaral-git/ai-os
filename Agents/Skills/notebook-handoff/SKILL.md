---
name: notebook-handoff
description: handoff deep research output for Gemini Notebook further exploration
metadata:
  origin: github.com/pamaral-git
---


## The two deliverables, always together

1. **One self-contained HTML page** — the research output. Interactive, readable offline, no external dependencies. This is where the elaboration lives: verdict up top, evidence, timeline/structure, synthesis, open questions.
2. **One zip** — the source package for Gemini Notebook, structured exactly as below.

Never deliver one without the other unless the user explicitly asks for only one. Deliver both in the same message, with a short introduction: headline finding first, then what is in the zip. Keep the inline message brief; detail lives in the page.

## Research standard

- Prefer primary/official sources; use press and secondary sources to corroborate, and say which is which.
- Deduplicate sources. Exclude unreliable material (aggregator profiles, stale editions, claims contradicting primary sources) and record the exclusions in the README rather than silently dropping them.
- Flag what could not be found (e.g. a referenced report with no direct PDF) instead of faking completeness.
- Date everything. State when sources were checked.

## Zip structure

```text
<Topic>-Sources-Gemini-Notebook.zip
├── README.txt
├── urls-only.txt
├── sources-annotated.txt
├── <Topic>-Deep-Dive.html      (copy of the HTML deliverable)
└── files/
    └── <downloaded documents>  (PDFs and other file-worthy sources)
```

- **README.txt** — how to use the pack, in import order: (1) add the documents in `files/` as file sources first, highest value first, each with a one-line description and priority; (2) add URLs from `urls-only.txt` as URL sources; (3) `sources-annotated.txt` is the same list grouped and described; (4) anything linked rather than included, and why; (5) notes: what was not found, what was excluded and why.
- **sources-annotated.txt** — the same sources grouped by topic, each entry with date, one-line description, and a mark: `[FILE]` downloaded into `files/`, `[URL]` add as URL source, `[URL-login]` login/paywall risk (LinkedIn, Instagram, Facebook, PitchBook, FT) where import may be partial. File-worthy items also give their original download link and the filename used in `files/`.
- **Oversized media** (e.g. a presentation video over ~200 MB) stays linked in the txt files with a note, not included in the zip.
- Include the HTML deep dive inside the zip too, so the user can add it as a file source if he wants the synthesis inside the notebook.

## Quality checks before delivering

- Verify every URL in `urls-only.txt` also appears in `sources-annotated.txt`, and vice versa for `[URL]`/`[URL-login]` marks.
- Open the zip listing and confirm structure, filenames and that `files/` documents actually downloaded (non-trivial file sizes).
- Confirm the HTML opens standalone: no external fonts, scripts or images required.
- If a source is login-walled or paywalled, mark it `[URL-login]`; never present it as cleanly importable.

## Naming and placement

- HTML: `<Topic>-Deep-Dive.html`; zip: `<Topic>-Sources-Gemini-Notebook.zip`.
- Put both where the work belongs (the relevant goal's `files/` folder, or `workspace/your_files/` for standalone topics), and attach/link both in the delivery message.

