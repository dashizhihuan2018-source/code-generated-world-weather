"""Copy verified public model assets into their category repositories."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time
from urllib.parse import quote, unquote, urlsplit
from urllib.request import urlopen

OWNER = "dashizhihuan2018-source"
PORTAL = "code-generated-world"
CATEGORIES = ("animals", "buildings", "people", "props", "roads", "trees", "vehicles", "water", "weather")
RAW = "https://raw.githubusercontent.com"
MAX_OBJECT = 100 * 1024**2
MAX_REPOSITORY = 5_000_000_000
PUSH_BATCH = 320 * 1024**2


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def repository(category):
    return f"{PORTAL}-{category}"


def sha256(path):
    with path.open("rb") as data:
        digest = hashlib.sha256()
        while chunk := data.read(1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()


def raw_ref(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "raw.githubusercontent.com" or parsed.query or parsed.fragment:
        return None
    parts = parsed.path.removeprefix("/").split("/", 3)
    if len(parts) != 4:
        return None
    owner, repo, revision, path = parts
    if owner != OWNER or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return None
    return repo, revision, unquote(path)


@lru_cache
def git_blobs(revision):
    tree = subprocess.check_output(["gh", "api", f"repos/{OWNER}/{PORTAL}/git/trees/{revision}?recursive=1"])
    result = json.loads(tree)
    if result["truncated"]:
        raise ValueError(f"Git 树不完整 {revision}")
    return {entry["path"]: entry["sha"] for entry in result["tree"] if entry["type"] == "blob"}


def records_for(rows, category, source):
    archives = {
        recipe["archive"]: recipe["sha256"]
        for row in rows for recipe in [row.get("generator")] if recipe
    }
    files = {}
    for row in rows:
        if row["category"] != category:
            continue
        fields = [(row["file"], row["hash"], row["bytes"])]
        fields.extend((level["file"], level["hash"], level["bytes"])
                      for level in (row.get("streetLOD") or {}).get("levels", []))
        for archive in {row.get("sourceArchive"), (row.get("generator") or {}).get("archive")} - {None}:
            stem = PurePosixPath(urlsplit(archive).path).stem
            prefix = re.search(r"-([0-9a-f]{12,64})$", stem)
            digest = archives.get(archive) or (prefix.group(1) if prefix else None)
            fields.append((archive, digest, None))
        for url, digest, size in fields:
            ref = raw_ref(url)
            if ref:
                repo, revision, path = ref
                if repo not in {PORTAL, repository(category)}:
                    raise ValueError(f"跨分类资源 {url}")
                if repo == repository(category):
                    continue
                download = url
            else:
                path = unquote(url)
                if not re.fullmatch(r"lod/[a-zA-Z0-9_./-]+", path):
                    raise ValueError(f"非公共模型路径 {url}")
                revision = source
                download = f"{RAW}/{OWNER}/{PORTAL}/{source}/{quote(path)}"
            name = PurePosixPath(path).name
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name) or ".." in PurePosixPath(path).parts:
                raise ValueError(f"非法资源文件名 {url}")
            if digest is None:
                digest = "git:" + git_blobs(revision)[path]
            elif not re.fullmatch(r"[0-9a-f]{12,64}", digest):
                raise ValueError(f"资源摘要不合法 {url}")
            target = f"assets/{digest.removeprefix('git:')[:20]}/{name}"
            if url in files and files[url][0] != target:
                raise ValueError(f"资源摘要不一致 {url}")
            files[url] = (target, download, digest, size)
    return files


def matches(path, digest):
    if digest.startswith("git:"):
        return git("hash-object", str(path)) == digest.removeprefix("git:")
    return sha256(path).startswith(digest)


def transfer(item):
    target, url, digest, size = item
    path = Path(target)
    if path.exists():
        if matches(path, digest) and (size is None or path.stat().st_size == size):
            return target, 0
        raise ValueError(f"已发布资源发生冲突 {target}")
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(4):
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent) as tmp, urlopen(url, timeout=60) as response:
                hasher = hashlib.sha256()
                count = 0
                while chunk := response.read(1024 * 1024):
                    count += len(chunk)
                    if count > MAX_OBJECT:
                        raise ValueError(f"资源超过 100 MiB {url}")
                    hasher.update(chunk)
                    tmp.write(chunk)
                tmp.flush()
                verified = (matches(Path(tmp.name), digest) if digest.startswith("git:")
                            else hasher.hexdigest().startswith(digest))
                if not verified or (size is not None and count != size):
                    raise OSError(f"下载校验失败 {url}")
                # Keep the verified data on the same filesystem as the Git checkout.
                os.link(tmp.name, path)
                return target, count
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def sync(category, source, existing_bytes):
    if not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("来源必须是完整提交 SHA")
    with urlopen(f"{RAW}/{OWNER}/{PORTAL}/{source}/catalog.json", timeout=45) as response:
        rows = json.load(response)
    if not any(row["category"] == category for row in rows):
        raise ValueError(f"目录缺少分类 {category}")
    files = records_for(rows, category, source)
    distinct = {item[0]: item for item in files.values()}
    total = existing_bytes
    staged = []
    size = 0

    def push(message):
        if not staged:
            return
        git("add", "--", *staged)
        git("commit", "-m", message)
        git("push", "origin", "HEAD:main")
        staged.clear()

    with ThreadPoolExecutor(max_workers=8) as pool:
        for target, count in pool.map(transfer, distinct.values()):
            if count == 0:
                continue
            total += count
            if total > MAX_REPOSITORY:
                raise ValueError(f"预计超过 5 GB，已停止发布 {category}")
            staged.append(target)
            size += count
            if size >= PUSH_BATCH or len(staged) >= 100:
                push(f"Sync {category} assets from {source[:12]}")
                size = 0
    index = Path(f"catalogs/{source}.json")
    index.parent.mkdir(exist_ok=True)
    index.write_text(json.dumps({url: item[0] for url, item in sorted(files.items())}, indent=2) + "\n")
    credits = Path(f"catalogs/{source}-credits.json")
    credit_fields = ("number", "id", "name", "author", "license", "licenseUrl", "url", "sources", "origin")
    entries = [{key: row[key] for key in credit_fields if key in row}
               for row in rows if row["category"] == category]
    credits.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for path in (index, credits):
        if git("status", "--porcelain", "--", str(path)):
            staged.append(str(path))
    push(f"Publish verified {category} index for {source[:12]}")


def rewrite(catalog, revisions, mappings):
    rows = json.loads(catalog.read_bytes())
    for row in rows:
        category = row["category"]
        prefix = f"{RAW}/{OWNER}/{repository(category)}/{revisions[category]}/"
        mapping = mappings[category]

        def url(old):
            return prefix + quote(mapping[old]) if old in mapping else old

        row["file"] = url(row["file"])
        for key in ("sourceArchive", "url"):
            if key in row:
                row[key] = url(row[key])
        if row.get("generator"):
            row["generator"]["archive"] = url(row["generator"]["archive"])
        for level in (row.get("streetLOD") or {}).get("levels", []):
            level["file"] = url(level["file"])
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("category", choices=CATEGORIES)
    parser.add_argument("source", help="Published portal catalog commit")
    parser.add_argument("--existing-bytes", type=int, required=True)
    args = parser.parse_args()
    sync(args.category, args.source, args.existing_bytes)


if __name__ == "__main__":
    main()
