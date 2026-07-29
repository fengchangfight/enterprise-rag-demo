"""Build a 1000-file real-world dataset for RAG experiments and place it into
Nextcloud's admin files (host bind-mounted dir, persistent).

Composition:
  - 350 PDF   RFC specifications (rfc-editor.org)
  - 100 PDF   arXiv papers (cs.CL, open access)
  - 250 MD    vscode-docs (MIT) + kubernetes/website (CC-BY-4.0)
  - 200 DOCX  RFC plain text converted with python-docx (real content)
  - 100 XLSX  vega-datasets CSVs converted with openpyxl

A manifest.csv with source/license per file is written next to the dataset.
"""
import csv
import json
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

NEXTCLOUD_FILES = r"C:\Users\Administrator\test\ragpipeline\infrastructure\data\nextcloud\data\admin\files"
DATASET_ROOT = os.path.join(NEXTCLOUD_FILES, "RAG-Dataset")
WORK = r"C:\Users\Administrator\test\testbench\dataset-work"
UA = {"User-Agent": "rag-dataset-builder/1.0 (local research; contact: admin@acmecorp.com)"}

MANIFEST = []  # (relpath, format, source, license)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def fetch(url, dest, retries=3, delay=0.0):
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return True
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            if delay:
                time.sleep(delay)
            return True
        except Exception as e:
            log(f"  fetch failed ({attempt+1}/{retries}) {url}: {e}")
            time.sleep(2 * (attempt + 1))
    return False


def git_clone_shallow(repo, dest):
    # Download a tarball of the default branch via codeload and extract.
    # (git clone of these repos pulls GBs of Git LFS objects — avoid.)
    if os.path.isdir(dest):
        return True
    os.environ.setdefault("GIT_LFS_SKIP_SMUDGE", "1")
    name = repo.rstrip("/").rsplit("/", 1)[-1]
    owner = repo.rstrip("/").split("/")[-2]
    url = f"https://codeload.github.com/{owner}/{name}/tar.gz/refs/heads/main"
    tgz = dest + ".tar.gz"
    log(f"downloading {url} ...")
    if not fetch(url, tgz, retries=2):
        # some repos still use "master"
        url = f"https://codeload.github.com/{owner}/{name}/tar.gz/refs/heads/master"
        if not fetch(url, tgz, retries=2):
            return False
    import tarfile
    tmp = dest + ".tmp"
    os.makedirs(tmp, exist_ok=True)
    log(f"extracting {name} tarball...")
    with tarfile.open(tgz, "r:gz") as t:
        t.extractall(tmp, filter="data")
    top = os.path.join(tmp, os.listdir(tmp)[0])
    os.rename(top, dest)
    shutil.rmtree(tmp, ignore_errors=True)
    os.remove(tgz)
    return True


def safe_remove(path, retries=5):
    """Remove a file, tolerating transient locks (indexer/AV on Windows)."""
    for i in range(retries):
        try:
            os.remove(path)
            return
        except OSError:
            time.sleep(0.5 * (i + 1))


# ---------------------------------------------------------------- RFC PDFs
def build_rfc_pdfs(count=350, start=9000):
    outdir = os.path.join(DATASET_ROOT, "pdf", "rfc")
    os.makedirs(outdir, exist_ok=True)
    got, n = 0, start
    log(f"RFC PDFs -> {outdir}")
    while got < count and n < start + 1200:
        num = f"{n:04d}"
        dest = os.path.join(outdir, f"rfc{num}.pdf")
        if fetch(f"https://www.rfc-editor.org/rfc/rfc{num}.pdf", dest):
            if os.path.getsize(dest) > 5000:  # skip tiny/error pages
                MANIFEST.append((f"pdf/rfc/rfc{num}.pdf", "pdf",
                                 f"https://www.rfc-editor.org/rfc/rfc{num}.pdf", "RFC (IETF Trust, free to redistribute)"))
                got += 1
                if got % 50 == 0:
                    log(f"  rfc pdf: {got}/{count}")
            else:
                safe_remove(dest)
        n += 1
    log(f"RFC PDFs done: {got}")


# ---------------------------------------------------------------- arXiv PDFs
def build_arxiv_pdfs(count=100):
    outdir = os.path.join(DATASET_ROOT, "pdf", "arxiv")
    os.makedirs(outdir, exist_ok=True)
    log(f"arXiv PDFs -> {outdir}")
    api = ("https://export.arxiv.org/api/query?search_query=cat:cs.CL+OR+cat:cs.IR"
           f"&start=0&max_results={count}&sortBy=submittedDate&sortOrder=descending")
    req = urllib.request.Request(api, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        root = ET.fromstring(r.read())
    ns = {"a": "http://www.w3.org/2005/Atom"}
    got = 0
    for entry in root.findall("a:entry", ns):
        if got >= count:
            break
        arxiv_id = entry.find("a:id", ns).text.rsplit("/", 1)[-1]
        title = entry.find("a:title", ns).text.strip().replace("\n", " ")
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in title)[:60].strip("_")
        fname = f"{arxiv_id.replace('/', '_')}_{safe}.pdf"
        dest = os.path.join(outdir, fname)
        if fetch(f"https://arxiv.org/pdf/{arxiv_id}", dest, delay=3.0):
            if os.path.getsize(dest) > 20000:
                MANIFEST.append((f"pdf/arxiv/{fname}", "pdf",
                                 f"https://arxiv.org/abs/{arxiv_id}", "arXiv open access (author license)"))
                got += 1
                if got % 20 == 0:
                    log(f"  arxiv: {got}/{count}")
            else:
                safe_remove(dest)
    log(f"arXiv PDFs done: {got}")


# ---------------------------------------------------------------- Markdown
def build_markdown():
    repos = [
        # (repo, subdir, take, tag, license)
        ("https://github.com/microsoft/vscode-docs", "docs", 150, "vscode-docs",
         "MIT"),
        ("https://github.com/kubernetes/website", "content/en/docs", 100, "k8s-docs",
         "CC-BY-4.0"),
    ]
    for repo, sub, take, tag, lic in repos:
        dest_repo = os.path.join(WORK, tag)
        outdir = os.path.join(DATASET_ROOT, "markdown", tag)
        os.makedirs(outdir, exist_ok=True)
        if not git_clone_shallow(repo, dest_repo):
            continue
        base = os.path.join(dest_repo, sub)
        mds = []
        for root, _, files in os.walk(base):
            for f in files:
                if f.lower().endswith(".md"):
                    mds.append(os.path.join(root, f))
        random.Random(42).shuffle(mds)
        got = 0
        for src in mds:
            if got >= take:
                break
            if os.path.getsize(src) < 800:  # skip stubs
                continue
            rel = os.path.relpath(src, base).replace(os.sep, "_")
            dst = os.path.join(outdir, rel)
            if not os.path.exists(dst):
                shutil.copy2(src, dst)
            MANIFEST.append((f"markdown/{tag}/{rel}", "md", f"{repo}/tree/main/{sub}", lic))
            got += 1
        log(f"markdown {tag}: {got}")


# ---------------------------------------------------------------- DOCX
def build_docx(count=200, start=9400):
    from docx import Document
    outdir = os.path.join(DATASET_ROOT, "docx", "rfc")
    txtdir = os.path.join(WORK, "rfc-txt")
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(txtdir, exist_ok=True)
    got, n = 0, start
    log(f"RFC DOCX -> {outdir}")
    while got < count and n < start + 800:
        num = f"{n:04d}"
        txt = os.path.join(txtdir, f"rfc{num}.txt")
        if fetch(f"https://www.rfc-editor.org/rfc/rfc{num}.txt", txt):
            dest = os.path.join(outdir, f"rfc{num}.docx")
            if not os.path.exists(dest):
                try:
                    with open(txt, encoding="utf-8", errors="replace") as f:
                        lines = f.read().splitlines()
                    if sum(len(l) for l in lines) < 5000:
                        n += 1
                        continue
                    doc = Document()
                    doc.add_heading(f"RFC {n}", level=1)
                    for line in lines[:3000]:  # cap for conversion speed
                        doc.add_paragraph(line)
                    doc.save(dest)
                except Exception as e:
                    log(f"  docx convert failed rfc{num}: {e}")
                    n += 1
                    continue
            MANIFEST.append((f"docx/rfc/rfc{num}.docx", "docx",
                             f"https://www.rfc-editor.org/rfc/rfc{num}.txt", "RFC (IETF Trust) converted to DOCX"))
            got += 1
            if got % 50 == 0:
                log(f"  rfc docx: {got}/{count}")
        n += 1
    log(f"RFC DOCX done: {got}")


# ---------------------------------------------------------------- XLSX
XLSX_SOURCES = [
    # (repo, subdir-with-csvs, tag)
    ("https://github.com/vega/vega-datasets", "data", "vega"),
    ("https://github.com/plotly/datasets", ".", "plotly"),
    ("https://github.com/mwaskom/seaborn-data", ".", "seaborn"),
    ("https://github.com/datasets/covid-19", "data", "datasets-covid19"),
    ("https://github.com/datasets/gdp", "data", "datasets-gdp"),
    ("https://github.com/datasets/population", "data", "datasets-population"),
    ("https://github.com/datasets/exchange-rates", "data", "datasets-fx"),
    ("https://github.com/datasets/airport-codes", "data", "datasets-airports"),
    ("https://github.com/datasets/country-codes", "data", "datasets-countries"),
    ("https://github.com/datasets/oil-prices", "data", "datasets-oil"),
]


def build_xlsx(take=100):
    import openpyxl
    outdir = os.path.join(DATASET_ROOT, "xlsx")
    got = 0
    for repo, sub, tag in XLSX_SOURCES:
        if got >= take:
            break
        repodir = os.path.join(WORK, "csv-" + tag)
        if not git_clone_shallow(repo, repodir):
            continue
        datadir = os.path.join(repodir, sub)
        if not os.path.isdir(datadir):
            continue
        odir = os.path.join(outdir, tag)
        os.makedirs(odir, exist_ok=True)
        csvs = sorted(f for f in os.listdir(datadir) if f.lower().endswith((".csv", ".tsv")))
        for f in csvs:
            if got >= take:
                break
            src = os.path.join(datadir, f)
            if os.path.getsize(src) < 300:
                continue
            stem = os.path.splitext(f)[0]
            dest = os.path.join(odir, stem + ".xlsx")
            if not os.path.exists(dest):
                try:
                    wb = openpyxl.Workbook(write_only=True)
                    ws = wb.create_sheet("data")
                    dialect = "excel-tab" if f.lower().endswith(".tsv") else "excel"
                    with open(src, newline="", encoding="utf-8", errors="replace") as fh:
                        for i, row in enumerate(csv.reader(fh, dialect=dialect)):
                            if i > 20000:  # cap rows for size
                                break
                            ws.append(row)
                    wb.save(dest)
                except Exception as e:
                    log(f"  xlsx convert failed {f}: {e}")
                    continue
            MANIFEST.append((f"xlsx/{tag}/{stem}.xlsx", "xlsx",
                             f"{repo}/blob/main/{sub}/{f}" if sub != "." else f"{repo}/blob/main/{f}",
                             "open data, converted to XLSX"))
            got += 1
        log(f"  xlsx [{tag}]: cumulative {got}/{take}")
    log(f"XLSX done: {got}")


def rebuild_manifest():
    """Regenerate manifest.csv from what's actually on disk (idempotent)."""
    rows = []
    for root, _, files in os.walk(DATASET_ROOT):
        for f in sorted(files):
            if f == "manifest.csv":
                continue
            rel = os.path.relpath(os.path.join(root, f), DATASET_ROOT).replace(os.sep, "/")
            fmt = rel.split("/")[0]
            if rel.startswith("pdf/rfc/rfc"):
                num = f[3:7]
                src, lic = f"https://www.rfc-editor.org/rfc/rfc{num}.pdf", "RFC (IETF Trust)"
            elif rel.startswith("pdf/arxiv/"):
                aid = f.split("_")[0]
                src, lic = f"https://arxiv.org/abs/{aid}", "arXiv open access"
            elif rel.startswith("markdown/vscode-docs/"):
                src, lic = "https://github.com/microsoft/vscode-docs", "MIT"
            elif rel.startswith("markdown/k8s-docs/"):
                src, lic = "https://github.com/kubernetes/website", "CC-BY-4.0"
            elif rel.startswith("docx/rfc/rfc"):
                num = f[3:7]
                src, lic = f"https://www.rfc-editor.org/rfc/rfc{num}.txt", "RFC (IETF Trust), converted to DOCX"
            elif rel.startswith("xlsx/"):
                tag = rel.split("/")[1]
                src, lic = f"open dataset ({tag})", "open data, converted to XLSX"
            else:
                src, lic = "", ""
            rows.append((rel, fmt, src, lic))
    with open(os.path.join(DATASET_ROOT, "manifest.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "format", "source", "license"])
        w.writerows(rows)
    log(f"manifest rebuilt from disk: {len(rows)} entries")


def main():
    os.makedirs(DATASET_ROOT, exist_ok=True)
    os.makedirs(WORK, exist_ok=True)
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which == "manifest":
        rebuild_manifest()
        return
    if which in ("all", "md"):
        build_markdown()
    if which in ("all", "xlsx"):
        build_xlsx()
    if which in ("all", "rfc"):
        build_rfc_pdfs()
    if which in ("all", "docx"):
        build_docx()
    if which in ("all", "arxiv"):
        build_arxiv_pdfs()
    rebuild_manifest()


if __name__ == "__main__":
    main()
