#!/usr/bin/env python3
"""Backfill nextcloud_file_id into documents.metadata for existing nextcloud docs.

Uses batch PROPFIND per directory to avoid one HTTP request per file.
"""
import asyncio
import os
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote

import asyncpg
import httpx

POSTGRES_URL = os.getenv(
    "POSTGRES_URL",
    "postgresql://ragadmin:changeme_rag_2024@localhost:6000/ragpipeline",
)
NEXTCLOUD_BASE = os.getenv("NEXTCLOUD_BASE", "http://localhost:6032")
NEXTCLOUD_USER = os.getenv("NEXTCLOUD_USER", "admin")
NEXTCLOUD_PASS = os.getenv("NEXTCLOUD_PASS", "changeme123")

DAV = f"{NEXTCLOUD_BASE}/remote.php/webdav"
NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}

PROPFIND_BODY = '<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><oc:fileid/><d:getcontentlength/></d:prop></d:propfind>'


async def list_directory_file_ids(client: httpx.AsyncClient, rel_dir: str) -> dict[str, str]:
    """Return mapping {relative_file_path: file_id} for files under rel_dir."""
    encoded_dir = "/".join(quote(p, safe="") for p in rel_dir.split("/"))
    url = f"{DAV}/{encoded_dir}/"
    try:
        r = await client.request(
            "PROPFIND",
            url,
            headers={"Depth": "1", "Content-Type": "text/xml"},
            content=PROPFIND_BODY,
            timeout=60,
        )
        r.raise_for_status()
    except Exception as exc:
        print(f"WARN: PROPFIND {rel_dir} failed: {exc}")
        return {}

    root = ET.fromstring(r.content)
    result: dict[str, str] = {}
    dir_href_lower = f"/remote.php/webdav/{encoded_dir}/".lower()
    for node in root.findall("d:response", NS):
        href = node.findtext("d:href", default="", namespaces=NS)
        if not href:
            continue
        if href.lower() == dir_href_lower or href.rstrip("/").lower() == dir_href_lower.rstrip("/"):
            continue
        file_id = node.findtext(".//oc:fileid", default=None, namespaces=NS)
        if not file_id:
            continue
        # Decode href back to relative path, e.g. /remote.php/webdav/Engineering/.../file.pdf
        # -> Engineering/.../file.pdf
        prefix = "/remote.php/webdav/"
        if href.lower().startswith(prefix):
            rel = unquote(href[len(prefix):])
            result[rel] = file_id
    return result


async def main():
    pg = await asyncpg.create_pool(POSTGRES_URL, min_size=1, max_size=5)
    rows = await pg.fetch(
        "SELECT id, source_ref FROM documents WHERE source_type = 'nextcloud'"
    )
    print(f"Found {len(rows)} nextcloud docs")

    # Group files by directory
    by_dir: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        source_ref = row["source_ref"]
        if not source_ref:
            continue
        idx = source_ref.rfind("/")
        if idx <= 0:
            continue
        directory = source_ref[:idx]
        by_dir.setdefault(directory, []).append((row["id"], source_ref))

    async with httpx.AsyncClient(auth=(NEXTCLOUD_USER, NEXTCLOUD_PASS), timeout=120) as client:
        updated = 0
        for directory, files in by_dir.items():
            file_ids = await list_directory_file_ids(client, directory)
            for doc_id, source_ref in files:
                file_id = file_ids.get(source_ref)
                if file_id:
                    await pg.execute(
                        "UPDATE documents SET metadata = metadata || jsonb_build_object('nextcloud_file_id', $1::text) WHERE id = $2::uuid",
                        file_id,
                        str(doc_id),
                    )
                    updated += 1
                    print(f"Updated {source_ref} -> {file_id}")
                else:
                    print(f"MISS  {source_ref}")

    await pg.close()
    print(f"Done. Updated {updated}/{len(rows)} documents.")


if __name__ == "__main__":
    asyncio.run(main())
