#!/usr/bin/env python3
"""Bulk seed public test documents into Outline Engineering/Legal collections."""

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib.parse import quote

OUTLINE_BASE = "http://localhost:6030/api"
TOKEN = os.environ.get("OUTLINE_ADMIN_TOKEN")
if not TOKEN:
    raise SystemExit("Set OUTLINE_ADMIN_TOKEN env var to a workspace admin API key.")

ENGINEERING_COLL = "c7ed2bda-543c-4a28-8868-ab478a618802"
LEGAL_COLL = "c2e3b8f9-e4aa-4dd1-98f9-51440098f3c0"

GDPR_PATH = Path("C:/Users/Administrator/AppData/Local/Temp/gdpr_clean2.txt")


def make_session():
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    retries = HTTPAdapter(max_retries=5)
    s.mount("http://", retries)
    s.mount("https://", retries)
    return s


def existing_titles(session, coll_id):
    resp = session.post(
        f"{OUTLINE_BASE}/collections.documents",
        json={"id": coll_id},
        timeout=30,
    )
    resp.raise_for_status()
    return {d["title"] for d in resp.json().get("data", [])}


def create_doc(session, title, text, coll_id, publish=True):
    resp = session.post(
        f"{OUTLINE_BASE}/documents.create",
        json={"title": title, "text": text, "collectionId": coll_id, "publish": publish},
        timeout=60,
    )
    if resp.status_code != 200:
        return False, f"{title}: HTTP {resp.status_code} {resp.text[:200]}"
    data = resp.json()
    if not data.get("ok"):
        return False, f"{title}: api error {data}"
    return True, f"{title}: {data['data']['id']}"


def k8s_title_from_path(path):
    name = Path(path).stem
    name = name.replace("_", " ").replace("-", " ")
    return name.strip().title()


def github_session():
    s = requests.Session()
    s.headers.update({"User-Agent": "rag-seed-script/1.0"})
    retries = HTTPAdapter(max_retries=5)
    s.mount("https://", retries)
    return s


def seed_engineering(session, max_docs=200):
    print("Fetching Kubernetes/website concepts tree...")
    gh = github_session()
    tree_resp = gh.get(
        "https://api.github.com/repos/kubernetes/website/git/trees/main?recursive=1",
        timeout=120,
    )
    tree_resp.raise_for_status()
    tree = tree_resp.json()
    paths = [
        e["path"]
        for e in tree.get("tree", [])
        if e["path"].startswith("content/en/docs/concepts/")
        and e["path"].endswith(".md")
        and not e["path"].endswith("_index.md")
    ][:max_docs]
    print(f"Engineering candidates: {len(paths)}")

    existing = existing_titles(session, ENGINEERING_COLL)
    print(f"Existing Engineering docs: {len(existing)}")

    gh = github_session()

    def fetch_and_create(path):
        title = k8s_title_from_path(path)
        if title in existing:
            return True, f"{title}: skipped (already exists)"
        raw_url = f"https://raw.githubusercontent.com/kubernetes/website/main/{quote(path, safe='/')}?raw=true"
        try:
            r = gh.get(raw_url, timeout=60)
            r.raise_for_status()
            return create_doc(session, title, r.text, ENGINEERING_COLL)
        except Exception as e:
            return False, f"{title}: fetch failed {e}"

    ok = 0
    fail = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fetch_and_create, p): p for p in paths}
        for fut in as_completed(futs):
            success, msg = fut.result()
            print(msg)
            if success:
                ok += 1
            else:
                fail += 1
    print(f"Engineering done: created {ok}, failed {fail}")


def seed_legal(session):
    print(f"Parsing GDPR from {GDPR_PATH} ...")
    text = GDPR_PATH.read_text(encoding="utf-8")
    # Drop preamble before Article 1
    m = re.search(r"\n\s*Article\s+1\b", text)
    if m:
        text = text[m.start():]
    # Split by article headings
    parts = re.split(r"\n\s*(Article\s+\d+)\b", text)
    # parts: ['', 'Article 1', ' content', 'Article 2', ' content', ...]
    articles = []
    for i in range(1, len(parts) - 1, 2):
        heading = parts[i].strip()
        body = parts[i + 1].strip()
        articles.append((heading, f"{heading}\n\n{body}"))
    print(f"Legal GDPR articles: {len(articles)}")

    existing = existing_titles(session, LEGAL_COLL)
    print(f"Existing Legal docs: {len(existing)}")

    ok = 0
    fail = 0
    for heading, body in articles:
        title = f"GDPR {heading.title()}"
        if title in existing:
            print(f"{title}: skipped (already exists)")
            continue
        success, msg = create_doc(session, title, body, LEGAL_COLL)
        print(msg)
        if success:
            ok += 1
        else:
            fail += 1
        # Brief sleep to avoid hammering local API
        time.sleep(0.05)
    print(f"Legal GDPR done: created {ok}, failed {fail}")


def main():
    session = make_session()
    # Verify auth
    info = session.post(f"{OUTLINE_BASE}/auth.info", timeout=10)
    info.raise_for_status()
    print("Authenticated as:", info.json().get("data", {}).get("user", {}).get("name"))

    seed_engineering(session)
    seed_legal(session)
    print("Bulk seed complete.")


if __name__ == "__main__":
    main()
