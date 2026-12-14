#!/usr/bin/env python3
"""
execution/scripts/store_source_file.py — store ONE source document in Neotoma,
signed as the documents-only agent identity ``filer``.

Usage:
    python3 execution/scripts/store_source_file.py <path> [--idempotency-key KEY]

It reads the file, picks the MIME type from the extension, and sends
``POST /store`` with ``file_content`` (base64) and ``mime_type``, signed as
``filer@ateles-swarm`` through ``lib.daemon_runtime.neotoma_signed.signed_request``.
What the signature may store is bounded server-side by filer's ``agent_grant``.

Accepted types are documents and images only (:data:`MIME_BY_EXTENSION`).
Active-content formats (HTML, SVG, scripts, archives, executables) are refused,
as is any file larger than :data:`MAX_BYTES`.

No fallback, by design. The request is signed as filer or it is not sent:
  - if filer has no usable key, it exits non-zero before sending anything;
  - if signing or transport fails, it exits non-zero with the failure's fixed
    code (never the underlying message, which can carry a header or a path);
  - bearer-bearing variables (any name containing BEARER, TOKEN or API_KEY) are
    withheld from this process's environment while the signer runs, because
    the signer hands its environment to the helper process; the signature is the
    request's only credential;
  - the subject is passed explicitly, so an ambient ``NEOTOMA_AAUTH_SUB`` cannot
    swap the identity.

Output: the source id and entity ids read back from the response, the byte count
and the SHA-256 of the file. It never prints file contents, the request body, the
response body or any credential.

Base URL: ``NEOTOMA_BASE_URL``, else the module default; https only.

Exit codes: 0 stored; 2 usage, unreadable, unsupported or oversized file;
3 cannot sign as filer (nothing sent, or signing/transport failed);
4 the server refused the request or its response did not confirm the store.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lib.daemon_runtime import neotoma_signed as ns  # noqa: E402

AGENT_NAME = "filer"
AGENT_SUB = f"{AGENT_NAME}{ns.SWARM_SUB_SUFFIX}"
MAX_BYTES = 25 * 1024 * 1024
REQUEST_TIMEOUT_S = 120

EXIT_USAGE = 2
EXIT_CANNOT_SIGN = 3
EXIT_REFUSED = 4

# Documents and images only. An explicit table, not ``mimetypes``, whose answers
# vary by platform and include active-content types.
MIME_BY_EXTENSION: dict[str, str] = {
    # documents
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".rtf": "application/rtf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    # images
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
}

# Removed from the environment before signing: the helper inherits it.
_CREDENTIAL_NAME = re.compile(r"BEARER|TOKEN|API_KEY", re.IGNORECASE)
# What an id printed from the response may look like; anything else is not printed.
_ID_SHAPE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class StoreError(Exception):
    def __init__(self, message: str, exit_code: int):
        super().__init__(message)
        self.exit_code = exit_code


def mime_type_for(path: Path) -> str:
    mime = MIME_BY_EXTENSION.get(path.suffix.lower())
    if mime is None:
        raise StoreError(
            f"unsupported file type {path.suffix or '(no extension)'!r}: "
            "only documents and images are accepted", EXIT_USAGE)
    return mime


def read_file(path: Path) -> bytes:
    if not path.is_file():
        raise StoreError("not a regular file", EXIT_USAGE)
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise StoreError(f"file is {size} bytes, over the {MAX_BYTES}-byte limit", EXIT_USAGE)
    if size == 0:
        raise StoreError("file is empty", EXIT_USAGE)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise StoreError(f"cannot read file ({type(exc).__name__})", EXIT_USAGE) from None
    if len(data) > MAX_BYTES:
        raise StoreError(f"file is over the {MAX_BYTES}-byte limit", EXIT_USAGE)
    return data


def base_url() -> str:
    url = (os.environ.get("NEOTOMA_BASE_URL") or ns.DEFAULT_NEOTOMA_BASE_URL).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise StoreError("NEOTOMA_BASE_URL must be an https URL", EXIT_USAGE)
    return url


@contextlib.contextmanager
def credentials_withheld(environ=os.environ):
    """Remove bearer-bearing variables for the duration; restore them after."""
    held = {name: environ.pop(name) for name in list(environ) if _CREDENTIAL_NAME.search(name)}
    try:
        yield
    finally:
        environ.update(held)


def _ids(values) -> list[str]:
    return [v for v in values if isinstance(v, str) and _ID_SHAPE.match(v)]


def read_back(data) -> tuple[str, list[str]]:
    """The source id and entity ids from a /store response.

    The source id is read from the top level or ``unstructured``; entity ids from
    ``entities`` lists at the top level, under ``structured`` or under
    ``unstructured.interpretation``. A response with no well-formed source id does
    not confirm the store.
    """
    if not isinstance(data, dict):
        raise StoreError("response is not a JSON object", EXIT_REFUSED)
    sections = [data]
    for key in ("unstructured", "structured"):
        if isinstance(data.get(key), dict):
            sections.append(data[key])
    unstructured = data.get("unstructured")
    if isinstance(unstructured, dict) and isinstance(unstructured.get("interpretation"), dict):
        sections.append(unstructured["interpretation"])
    if isinstance(data.get("interpretation"), dict):
        sections.append(data["interpretation"])

    source_ids = _ids(s.get("source_id") for s in sections)
    if not source_ids:
        raise StoreError("response carries no source id: store not confirmed", EXIT_REFUSED)
    entity_ids: list[str] = []
    for section in sections:
        entities = section.get("entities")
        if isinstance(entities, list):
            for entity in entities:
                if isinstance(entity, dict):
                    for eid in _ids([entity.get("entity_id")]):
                        if eid not in entity_ids:
                            entity_ids.append(eid)
    return source_ids[0], entity_ids


def store(path: Path, idempotency_key: str | None = None) -> dict:
    mime = mime_type_for(path)
    data = read_file(path)
    digest = hashlib.sha256(data).hexdigest()
    url = f"{base_url()}/store"
    key = idempotency_key or f"store-source-file-{digest}"

    # Fail before sending if filer cannot sign at all.
    if ns.agent_identity(AGENT_NAME, sub=AGENT_SUB) is None:
        raise StoreError(
            f"cannot sign as {AGENT_SUB}: no usable AAuth key for agent '{AGENT_NAME}' "
            "in the keys directory (ATELES_AAUTH_KEYS_DIR); nothing was sent and no "
            "other identity is used", EXIT_CANNOT_SIGN)

    body = {
        "file_content": base64.b64encode(data).decode("ascii"),
        "mime_type": mime,
        "idempotency_key": key,
    }
    try:
        with credentials_withheld():
            status, response = ns.signed_request(
                "POST", url, body, agent_name=AGENT_NAME, timeout=REQUEST_TIMEOUT_S,
                sub=AGENT_SUB)
    except ns.SignedRequestError as exc:
        sent = "a response was received" if exc.response_received else (
            "nothing was sent" if exc.response_received is False else "delivery is unknown")
        raise StoreError(
            f"signed request as {AGENT_SUB} failed ({exc.code}); {sent}; "
            "no other identity is used", EXIT_CANNOT_SIGN) from None
    except Exception as exc:  # the signer's own timeout or worker failure
        raise StoreError(
            f"signed request as {AGENT_SUB} failed ({type(exc).__name__}); "
            "delivery is unknown; no other identity is used", EXIT_CANNOT_SIGN) from None

    if not isinstance(status, int) or not 200 <= status < 300:
        raise StoreError(f"server refused the store (HTTP {status})", EXIT_REFUSED)
    source_id, entity_ids = read_back(response)
    return {
        "source_id": source_id,
        "entity_ids": entity_ids,
        "bytes": len(data),
        "sha256": digest,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("path", type=Path)
    parser.add_argument("--idempotency-key")
    args = parser.parse_args(argv)
    try:
        result = store(args.path, args.idempotency_key)
    except StoreError as exc:
        print(f"store_source_file: {exc}", file=sys.stderr)
        return exc.exit_code
    print(f"source_id: {result['source_id']}")
    print(f"entity_ids: {', '.join(result['entity_ids']) or '(none)'}")
    print(f"bytes: {result['bytes']}")
    print(f"sha256: {result['sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
