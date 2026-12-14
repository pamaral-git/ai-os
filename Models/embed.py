"""Embed all text files in a directory into a JSON index via a local

Usage:
    python embed_dir.py /path/to/dir [output.json]

Configuration via environment variables:
    EMBED_SERVER_URL   e.g. http://127.0.0.1:8000/v1/embeddings
    EMBED_MODEL        model name to send in the request body
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SERVER_URL = os.environ.get("EMBED_SERVER_URL", "http://127.0.0.1:8080/v1/embeddings")
MODEL = os.environ.get("EMBED_MODEL", "(emb)gemma")
ALLOWED_EXTS = {".txt", ".md", ".py", ".js", ".ts", ".json", ".html", ".csv", ".mp4", ".jpeg", ".png", ".mp3", ".wav", ".docx"}
CHUNK_CHARS = 3000
BATCH_SIZE = 16
MAX_FILE_BYTES = 5 * 1024 * 1024  # skip files larger than 5 MB
REQUEST_TIMEOUT = 120
MAX_RETRIES = 3

# Directories we never descend into.
SKIP_DIRS = {".git", ".gitignore" ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache"}


def embed_batch(texts: list[str]) -> list[list[float]]:
    """Send one batch of texts to the embeddings endpoint and return vectors
    ordered to match the input list."""
    payload = json.dumps(
        {"model": MODEL, "input": texts, "encoding_format": "float"}
    ).encode()

    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            SERVER_URL,
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                data = json.loads(resp.read())
            items = data["data"]
            vectors = [None] * len(texts)
            for item in items:
                vectors[item["index"]] = item["embedding"]
            if any(v is None for v in vectors):
                raise ValueError("server response is missing some embeddings")
            return vectors  # type: ignore[return-value]
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError, KeyError) as e:
            last_err = e
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
    raise RuntimeError(f"embedding request failed after {MAX_RETRIES} attempts: {last_err}")


def iter_text_files(root: Path, out_file: Path):
    """Yield candidate files under root, skipping hidden entries, junk dirs,
    disallowed extensions, oversized files, and the output file itself."""
    out_resolved = out_file.resolve()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS or part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() not in ALLOWED_EXTS:
            continue
        if path.resolve() == out_resolved:
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                print(f"  skipping (too large): {path.relative_to(root)}")
                continue
        except OSError:
            continue
        yield path


def index_directory(target_dir: str, out_file: str = "dir_index.json") -> int:
    root = Path(target_dir).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"error: {root} is not a directory")

    out_path = Path(out_file).expanduser().resolve()

    records: list[dict] = []
    prompts: list[str] = []

    for path in iter_text_files(root, out_path):
        rel_path = str(path.relative_to(root))
        try:
            text = path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError as e:
            print(f"  skipping (unreadable): {rel_path}: {e}")
            continue
        if not text:
            continue

        for start in range(0, len(text), CHUNK_CHARS):
            chunk = text[start : start + CHUNK_CHARS]
            records.append({"file": rel_path, "offset": start, "text": chunk})
            prompts.append(f"title: {path.name} | text: {chunk}")

    print(f"Indexing {len(records)} chunks from {root}")

    for i in range(0, len(prompts), BATCH_SIZE):
        batch = prompts[i : i + BATCH_SIZE]
        vectors = embed_batch(batch)
        for j, vec in enumerate(vectors):
            records[i + j]["embedding"] = vec
        print(f"  embedded {min(i + BATCH_SIZE, len(prompts))}/{len(prompts)} chunks")

    out_path.write_text(json.dumps(records), encoding="utf-8")
    print(f"Saved {len(records)} entries to {out_path}")
    return len(records)


def main() -> None:
    parser = argparse.ArgumentParser(description="Embed a directory of text files into a JSON index.")
    parser.add_argument("directory", help="directory to index")
    parser.add_argument("output", nargs="?", default="dir_index.json", help="output JSON file")
    args = parser.parse_args()
    index_directory(args.directory, args.output)


if __name__ == "__main__":
    main()
