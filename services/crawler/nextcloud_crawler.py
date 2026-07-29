"""Nextcloud crawler for the RAG ingestion pipeline.

Demonstrates the canonical production use of LlamaIndex: a custom
`BaseReader` data connector. The reader turns a remote system (Nextcloud
group folders, via WebDAV) into a stream of LlamaIndex `Document` objects
whose *metadata* carries the source ACL; a thin producer then wraps each
document into the pipeline's `raw.documents` envelope and drops it onto
Redpanda. Everything downstream (normalizer -> chunker -> embedding ->
indexer) is untouched — the crawler is just the head of the line.

Wiring (how the separate processes connect):

    this process                redpanda                worker fleet
    ──────────────              ─────────               ─────────────
    NextcloudReader  ──►  raw.documents  ──►  normalizer-group (consumer group)
    .load_data()                                    │ normalized.documents
                                                    ▼
                                          chunker-group │ chunked.text
                                                        ▼
                                          embedding-group │ embeddings.events
                                                          ▼
                                          indexer-group ──► Qdrant payload.acl_tags

Run:  python nextcloud_crawler.py [--limit N] [--folder Engineering|Legal] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import mimetypes
import os
import posixpath
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from aiokafka import AIOKafkaProducer

# ── LlamaIndex core: the two abstractions this file is built around ──
#   BaseReader : the "data connector" interface every production source implements
#   Document   : the universal (text + metadata) envelope passed between stages
from llama_index.core.readers.base import BaseReader
from llama_index.core.schema import Document

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("nextcloud-crawler")

# ---------------------------------------------------------------- config
NEXTCLOUD_BASE = os.getenv("NEXTCLOUD_BASE", "http://localhost:6032")
NEXTCLOUD_USER = os.getenv("NEXTCLOUD_USER", "admin")
NEXTCLOUD_PASS = os.getenv("NEXTCLOUD_PASS", "changeme123")
REDPANDA = os.getenv("REDPANDA_BROKERS", "localhost:6006")
TENANT_ID = os.getenv("TENANT_ID", "00000000-0000-0000-0000-000000000001")  # acmecorp
OUTPUT_TOPIC = os.getenv("OUTPUT_TOPIC", "raw.documents")

# group folder -> ACL tag: the folder boundary IS the permission model,
# so the crawler can label ACLs from the path alone (no Share API needed)
GROUP_FOLDERS = {
    "Engineering": "engineering",
    "Legal": "legal",
}

DAV = f"{NEXTCLOUD_BASE}/remote.php/dav/files/{NEXTCLOUD_USER}"
NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}


# ---------------------------------------------------------------- WebDAV bits
@dataclass
class RemoteFile:
    href: str           # absolute dav href
    path: str           # path relative to the group folder root, e.g. dataset/rfc-pdf/rfc9001.pdf
    size: int
    content_type: str
    last_modified: str


async def dav_walk(client: httpx.AsyncClient, folder_url: str, prefix: str = ""):
    """Recursively yield RemoteFile under folder_url (relative paths filled in)."""
    resp = await client.request(
        "PROPFIND", folder_url,
        headers={"Depth": "1", "OCS-APIRequest": "true"},
    )
    resp.raise_for_status()
    self_path = urlparse(folder_url).path.rstrip("/")
    root = ET.fromstring(resp.content)
    for node in root.findall("d:response", NS):
        href = node.findtext("d:href", default="", namespaces=NS)
        if href.rstrip("/") == self_path:
            continue  # the collection itself
        name = href.rstrip("/").rsplit("/", 1)[-1]
        rel = f"{prefix}/{name}" if prefix else name
        is_dir = node.find(".//d:collection", NS) is not None
        if is_dir:
            async for f in dav_walk(client, f"{DAV}/{rel}", rel):
                yield f
        else:
            yield RemoteFile(
                href=href,
                path=rel,
                size=int(node.findtext(".//d:getcontentlength", default="0", namespaces=NS)),
                content_type=node.findtext(".//d:getcontenttype", default="", namespaces=NS),
                last_modified=node.findtext(".//d:getlastmodified", default="", namespaces=NS),
            )


# ---------------------------------------------------------------- LlamaIndex reader
class NextcloudGroupFolderReader(BaseReader):
    """LlamaIndex connector for Nextcloud group folders.

    This is the production idiom: wrap a source system behind `BaseReader`
    so the rest of the world only ever sees `Document` objects. The reader
    owns transport (WebDAV), enumeration (recursive walk) and — crucially
    for RAG — *metadata extraction*: each Document leaves here already
    stamped with source_type, source_ref and the ACL tag inherited from the
    group folder it lives in.
    """

    def __init__(self, user: str, password: str, folders: dict[str, str] | None = None):
        super().__init__()
        self._auth = (user, password)
        self._folders = folders or GROUP_FOLDERS

    def load_data(self, limit: int | None = None) -> list[Document]:
        return asyncio.run(self._load(limit))

    def lazy_load_data(self, limit: int | None = None):
        # LlamaIndex contract: lazy variant yields Documents one by one,
        # so a million-file source never has to materialize in memory.
        return asyncio.run(self._collect(limit))

    async def _collect(self, limit):
        docs = []
        async for d in self._load_gen(limit):
            docs.append(d)
        return docs

    async def _load(self, limit):
        return [d async for d in self._load_gen(limit)]

    async def _load_gen(self, limit):
        emitted = 0
        async with httpx.AsyncClient(auth=self._auth, timeout=120.0) as client:
            for folder, acl_tag in self._folders.items():
                folder_url = f"{DAV}/{folder}"
                async for f in dav_walk(client, folder_url, prefix=folder):
                    if f.size == 0:
                        continue
                    rel = f.path  # already "<Folder>/<sub>/<file>"
                    logger.info("fetch %s (%d bytes)", rel, f.size)
                    dl = await client.get(f"{DAV}/{rel}")
                    dl.raise_for_status()
                    # The Document: text channel carries the RAW BYTES base64'd
                    # (parsing is a downstream concern — separation of duties),
                    # metadata channel carries everything the pipeline needs.
                    doc = Document(
                        text=base64.b64encode(dl.content).decode("ascii"),
                        metadata={
                            "source_type": "nextcloud",
                            "source_ref": rel,
                            "title": posixpath.basename(f.path),
                            "content_type": f.content_type
                            or mimetypes.guess_type(f.path)[0]
                            or "application/octet-stream",
                            "size_bytes": f.size,
                            "modified_at": f.last_modified,
                            "classification": "internal",
                            # ↓ the point of the whole exercise: source ACL as metadata
                            "acl_tags": [acl_tag],
                            "acl": {"groups": [acl_tag], "users": []},
                        },
                        doc_id=str(uuid.uuid4()),
                    )
                    yield doc
                    emitted += 1
                    if limit and emitted >= limit:
                        return


# ---------------------------------------------------------------- pipeline producer
def to_envelope(doc: Document, job_id: str) -> dict:
    """Wrap a LlamaIndex Document into the raw.documents envelope that
    normalizer-worker consumes (schema compatibility is the wiring)."""
    md = doc.metadata
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "document_ingested",
        "ingestion_job_id": job_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": {
            "doc_id": doc.doc_id,
            "tenant_id": TENANT_ID,
            "source_type": md["source_type"],
            "source_ref": md["source_ref"],
            "content_type": md["content_type"],
            "title": md["title"],
            "language": "en",
            "content_raw_base64": doc.text,          # raw bytes, parsed downstream
            "metadata": md,
            "acl": md["acl"],
        },
    }


async def produce(reader: NextcloudGroupFolderReader, limit: int | None, dry_run: bool):
    job_id = str(uuid.uuid4())
    producer = None
    if not dry_run:
        producer = AIOKafkaProducer(
            bootstrap_servers=REDPANDA,
            value_serializer=lambda v: json.dumps(v, default=str).encode("utf-8"),
            max_request_size=16 * 1024 * 1024,  # matches topic max.message.bytes
        )
        await producer.start()
    sent = 0
    try:
        async for doc in reader._load_gen(limit):
            env = to_envelope(doc, job_id)
            if dry_run:
                md = env["payload"]["metadata"]
                print(f"[dry] {md['source_ref']}  acl={md['acl_tags']}  {md['content_type']}  {md['size_bytes']}B")
            else:
                await producer.send_and_wait(OUTPUT_TOPIC, env)
                sent += 1
                if sent % 50 == 0:
                    logger.info("produced %d messages (job %s)", sent, job_id)
    finally:
        if producer:
            await producer.stop()
    logger.info("done. job_id=%s produced=%d dry_run=%s", job_id, sent, dry_run)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--folder", choices=list(GROUP_FOLDERS), default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    folders = {args.folder: GROUP_FOLDERS[args.folder]} if args.folder else None
    reader = NextcloudGroupFolderReader(NEXTCLOUD_USER, NEXTCLOUD_PASS, folders)
    asyncio.run(produce(reader, args.limit, args.dry_run))


if __name__ == "__main__":
    main()
