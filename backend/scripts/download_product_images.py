"""Mirror main_image links from the product catalog. Requires Python 3 and Pillow."""

import json
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import urlopen

from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
PRODUCTS = ROOT / "backend/constants/products"
IMAGES = ROOT / "images"
REPORT = IMAGES / "failed-downloads.md"


def image_location(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.startech.com.bd":
        raise ValueError("Unsupported image URL")
    segments = parts.path.removeprefix("/").split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError("Invalid image path")
    target = IMAGES.joinpath(*segments)
    if not target.resolve().is_relative_to(IMAGES.resolve()) or target == REPORT:
        raise ValueError("Invalid image destination")
    # Encode spaces for HTTP while retaining the original path on disk.
    remote = urlunsplit(parts._replace(path=quote(parts.path, safe="/%:@!$&'()*+,;=-._~"), fragment=""))
    return remote, target


def validate_image(source):
    with Image.open(source) as image:
        image.verify()
    if isinstance(source, BytesIO):
        source.seek(0)
    with Image.open(source) as image:
        image.load()


def atomic_write(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(data)
            temp.close()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def download(remote, target):
    if target.is_file():
        try:
            validate_image(target)
            return "existing", ""
        except (OSError, ValueError, SyntaxError):
            pass

    for attempt in range(4):
        delay = 2 ** attempt
        try:
            with urlopen(remote, timeout=25) as response:
                data = response.read()
                if response.headers.get_content_type() == "text/html":
                    return "failed", "Received HTML instead of an image"
            validate_image(BytesIO(data))
        except HTTPError as exc:
            reason = f"HTTP {exc.code} {exc.reason}"
            retry_after = exc.headers.get("Retry-After", "")
            exc.close()
            if exc.code not in (408, 425, 429, 500, 502, 503, 504):
                break
            if retry_after.isdigit():
                delay = max(delay, int(retry_after))
        except (URLError, OSError, HTTPException, ValueError, SyntaxError) as exc:
            reason = "Invalid image data" if isinstance(exc, Image.UnidentifiedImageError) else str(exc)
        else:
            atomic_write(target, data)
            return "downloaded", ""
        if attempt < 3:
            time.sleep(delay)
    return "failed", reason


def write_report(failures):
    lines = ["# Failed product image downloads", ""]
    if failures:
        lines += ["Source files are in `backend/constants/products/`.", "",
                  "| Source JSON | Product ID | Image URL | Intended local path | Reason |",
                  "| --- | --- | --- | --- | --- |"]
        for row in sorted(failures):
            cells = [str(cell).replace("|", r"\|").replace("\n", " ") for cell in row]
            lines.append("| " + " | ".join(cells) + " |")
    else:
        lines.append("No failed downloads.")
    atomic_write(REPORT, ("\n".join(lines) + "\n").encode())


def main():
    references = defaultdict(list)
    failures = []
    for catalog in sorted(PRODUCTS.glob("*.json")):
        for product in json.loads(catalog.read_text(encoding="utf-8")):
            source = catalog.name, product["id"]
            url = product.get("main_image")
            if isinstance(url, str) and url.strip():
                references[url].append(source)
            else:
                failures.append((*source, "—", "—", "Missing main_image"))

    jobs = {}
    destinations = Counter()
    for url, sources in references.items():
        try:
            remote, target = image_location(url)
        except ValueError as exc:
            failures.extend((*source, url, "—", str(exc)) for source in sources)
        else:
            jobs[url] = remote, target
            destinations[target] += 1

    counts = Counter()
    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = {}
        for url, (remote, target) in jobs.items():
            if destinations[target] > 1:
                failures.extend((*source, url, target.relative_to(ROOT), "Conflicting URLs for this path")
                                for source in references[url])
                continue
            pending[pool.submit(download, remote, target)] = url
        for completed, future in enumerate(as_completed(pending), 1):
            url = pending[future]
            status, reason = future.result()
            counts[status] += 1
            if reason:
                local = jobs[url][1].relative_to(ROOT)
                failures.extend((*source, url, local, reason) for source in references[url])
            if completed % 250 == 0:
                print(f"Checked {completed}/{len(pending)} unique URLs", flush=True)

    write_report(failures)
    print(f"{counts['downloaded']} downloaded, {counts['existing']} already verified, "
          f"{len(failures)} product rows in {REPORT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
