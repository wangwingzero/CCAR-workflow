"""
Cloudflare R2 Upload Module

Uploads downloaded PDF files to R2 via a Cloudflare Worker proxy.
The Worker has an R2 binding and accepts PUT requests with bearer auth,
streaming the body directly to the R2 bucket. This bypasses the S3 TLS
issues encountered when connecting to R2 from GitHub Actions.

Required env vars:
  R2_WORKER_URL  - Worker endpoint (e.g. https://r2-upload.xxx.workers.dev)
  R2_WORKER_SECRET - Shared secret for X-Auth-Token header
  R2_DOMAIN - Custom domain for public URLs (e.g. flighttoolbox.hudawang.cn)
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import httpx
from loguru import logger


LEGACY_STATIC_HOST = "https://ccar.hudawang.cn/"
STATIC_HOST = "https://flighttoolbox.hudawang.cn/"


def normalize_public_url(url: str) -> str:
    """Normalize cached public URLs from the retired static host."""
    value = (url or "").strip()
    if value.startswith(LEGACY_STATIC_HOST):
        return STATIC_HOST + value[len(LEGACY_STATIC_HOST):]
    return value


def normalize_public_domain(domain: str) -> str:
    """Normalize retired public host values from CI secrets."""
    value = (domain or "").strip().rstrip("/")
    if value == "ccar.hudawang.cn":
        return "flighttoolbox.hudawang.cn"
    return value


class R2Uploader:
    """Cloudflare R2 file uploader via Worker proxy."""

    CONTENT_TYPES = {
        ".pdf": "application/pdf",
        ".doc": "application/msword",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
    }

    def __init__(self):
        self.worker_url = os.environ.get("R2_WORKER_URL", "").strip().rstrip("/")
        self._secret = os.environ.get("R2_WORKER_SECRET", "").strip()
        self.domain = normalize_public_domain(os.environ.get("R2_DOMAIN", ""))

        required = {
            "R2_WORKER_URL": self.worker_url,
            "R2_WORKER_SECRET": self._secret,
            "R2_DOMAIN": self.domain,
        }
        missing = [name for name, val in required.items() if not val]

        if missing:
            logger.warning(f"R2 upload disabled, missing env vars: {missing}")
            self.enabled = False
            return

        self.enabled = True
        self._client = httpx.Client(timeout=120, follow_redirects=True)
        logger.info(
            f"R2 uploader initialized (Worker proxy): "
            f"worker={self.worker_url}, domain={self.domain}"
        )

    def _get_content_type(self, file_path: str) -> str:
        ext = os.path.splitext(file_path)[1].lower()
        return self.CONTENT_TYPES.get(ext, "application/octet-stream")

    def _build_public_url(self, r2_key: str) -> str:
        encoded_key = quote(r2_key, safe="/")
        return f"https://{self.domain}/{encoded_key}"

    def upload_file(self, local_path: str, r2_key: str) -> Optional[str]:
        """Upload a single file to R2 via Worker proxy. Returns public URL or None."""
        if not self.enabled:
            return None
        try:
            content_type = self._get_content_type(local_path)
            encoded_key = quote(r2_key, safe="/")
            url = f"{self.worker_url}/{encoded_key}"

            with open(local_path, "rb") as f:
                resp = self._client.put(
                    url,
                    content=f,
                    headers={
                        "X-Auth-Token": self._secret,
                        "Content-Type": content_type,
                    },
                )

            if resp.status_code != 200:
                error_msg = resp.text[:500]
                raise RuntimeError(f"HTTP {resp.status_code}: {error_msg}")

            public_url = self._build_public_url(r2_key)
            logger.debug(f"Uploaded to R2: {r2_key}")
            return public_url
        except Exception as e:
            logger.warning(f"R2 upload failed for {r2_key}: {e}")
            return None

    def upload_downloads(
        self,
        download_index: dict,
        download_dir: str = "downloads",
        r2_index_path: str = "data/r2_uploads.json",
    ) -> dict[str, str]:
        """Batch upload PDFs from download_index to R2.

        Args:
            download_index: {caac_url: {relative_path, updated_at}}
            download_dir: base directory for local files
            r2_index_path: path to R2 upload tracking index

        Returns:
            {caac_url: r2_public_url} for all available files (cached + newly uploaded)
        """
        if not self.enabled:
            return {}

        r2_index = self._load_r2_index(r2_index_path)
        r2_url_map: dict[str, str] = {}
        uploaded = 0
        cached = 0
        skipped = 0
        failed = 0

        for caac_url, record in download_index.items():
            rel_path = str(record.get("relative_path", "")).strip()
            if not rel_path:
                continue

            if not rel_path.lower().endswith(".pdf"):
                skipped += 1
                continue

            cached_record = r2_index.get(rel_path)
            local_path = os.path.join(download_dir, rel_path)
            if not os.path.exists(local_path):
                # CI runners are fresh each run and downloads/ is not persisted;
                # reuse the committed R2 index to restore historical URLs.
                if cached_record and cached_record.get("r2_url"):
                    r2_url_map[caac_url] = normalize_public_url(cached_record["r2_url"])
                    cached += 1
                else:
                    skipped += 1
                continue

            # Check cache: skip upload if file size matches (and the cached
            # record actually carries a public URL).
            file_size = os.path.getsize(local_path)
            cached_url = normalize_public_url(cached_record.get("r2_url", "")) if cached_record else ""
            if cached_url and cached_record.get("file_size") == file_size:
                r2_url_map[caac_url] = cached_url
                cached += 1
                continue

            r2_url = self.upload_file(local_path, rel_path)
            if r2_url:
                r2_url_map[caac_url] = r2_url
                r2_index[rel_path] = {
                    "r2_url": r2_url,
                    "file_size": file_size,
                }
                uploaded += 1
            else:
                # Still use cached URL if upload fails
                if cached_url:
                    r2_url_map[caac_url] = cached_url
                    cached += 1
                else:
                    failed += 1

        logger.info(
            f"R2 batch: uploaded={uploaded}, cached={cached}, "
            f"skipped={skipped}, failed={failed}"
        )

        if uploaded > 0:
            self._save_r2_index(r2_index_path, r2_index)

        return r2_url_map

    @staticmethod
    def _load_r2_index(path: str) -> dict:
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("records", {})
        except Exception:
            return {}

    @staticmethod
    def _save_r2_index(path: str, records: dict) -> None:
        from datetime import datetime

        Path(path).parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "last_update": datetime.now().isoformat(),
            "records": records,
        }
        directory = os.path.dirname(path) or "."
        fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    def close(self):
        if hasattr(self, "_client") and self._client:
            self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
