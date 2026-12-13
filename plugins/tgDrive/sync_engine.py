"""
Incremental backup sync engine.

Order of operations (artifacts first, then bulk media, so a run interrupted
mid-upload has already pushed the small high-value files):

1. metadata export: Stash native exportObjects -> upload to
   /stash-metadata/export.zip (full metadata: scene associations, markers,
   ratings, fingerprints, plus image/gallery objects - exactly what
   importObjects restores)
2. database backup: Stash native backupDatabase -> upload to
   /stash-backup/database/stash-backup.zip
3. config backup: raw config.yml (path located via GraphQL) ->
   /stash-backup/config/config.yml
4. scene media, galleries, standalone images: incremental uploads honoring
   the configured archive or browse mode.

Mode-consistent treatment for every media type:
- archive mode publishes byte-exact Telegram documents mirroring the Stash
  library paths (Disaster Recovery restores them hash-verified). Galleries
  publish as native document media groups (one td cp multi-file invocation
  per gallery directory, chunked at 10 members per Telegram group by td).
- browse mode publishes native Telegram presentation: scenes as streamable
  videos, images as photos, galleries as native photo albums under
  /stash-browse (Telegram-recompressed, excluded from Disaster Recovery).

All Stash access is GraphQL. Telegram access is td (tg-drive).
"""
import os
import shutil
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional

from ledger import Ledger
import log
from settings import (
    REMOTE_CONFIG_BACKUP,
    REMOTE_DATABASE_BACKUP,
    REMOTE_METADATA_EXPORT,
)
from stash_client import StashClient, file_fingerprint
from sync_galleries import GalleryImageSync
from sync_naming import (
    _content_changed,
    _scene_is_curated,
    build_browse_display_name,
    build_browse_remote_path,
    build_gallery_browse_display_name,
    build_image_browse_remote_path,
    is_image_file,
    resolve_local_path,
    scene_presentation,
)
from td_client import TDClient, TDError, TDRateLimitedError

# Artifacts are one file per kind; a transient Telegram flood wait must not
# lose them for the whole run, so uploads retry a bounded number of times.
ARTIFACT_UPLOAD_ATTEMPTS = 3

# Media uploads get the same bounded flood-wait retry. Telegram often
# flood-waits fresh sessions for a few seconds per send; retrying with the
# server-provided wait succeeds where moving on would just record a failure.
MEDIA_UPLOAD_ATTEMPTS = 3

# Telegram media groups hold at most 10 members. The plugin chunks gallery
# albums itself so one failed invocation never strands a partially published
# larger set: td is all-or-nothing per invocation.
ALBUM_CHUNK_SIZE = 10

class SyncEngine:
    def __init__(
        self,
        stash: StashClient,
        td: TDClient,
        ledger: Ledger,
        settings: Dict[str, Any],
        dry_run: bool = False,
    ):
        self.stash = stash
        self.td = td
        self.ledger = ledger
        self.settings = settings
        self.dry_run = dry_run
        self.max_file_size_bytes = int(settings["max_file_size_gb"] * 1024 * 1024 * 1024)
        self._published_cache: Dict[str, Dict[str, Any]] = {}

    # ----------------------------------------------------- retry & ledger cache

    def _run_with_rate_limit_retry(
        self,
        attempts: int,
        label: str,
        fn: Callable[[], Any],
    ) -> Any:
        """
        Run fn() with bounded Telegram flood-wait retries.

        Rate limits are transient by definition, so a flood wait retries
        after the server-provided delay; any other td error propagates
        immediately. The final rate-limit exception re-raises after a
        warning so callers can record the failure once.
        """
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except TDRateLimitedError as e:
                if attempt >= attempts:
                    log.LogWarning(
                        f"{label}: Telegram flood wait persisted after {attempts} attempts"
                    )
                    raise
                wait = min(e.retry_after_seconds, 60)
                log.LogWarning(
                    f"{label}: Telegram flood wait {e.retry_after_seconds}s, "
                    f"retrying in {wait}s (attempt {attempt}/{attempts})"
                )
                time.sleep(wait)

    def _get_published(self, ledger_path: str) -> Optional[Dict[str, Any]]:
        """Published ledger row from the per-run cache, or None."""
        row = self._published_cache.get(ledger_path)
        if row and row.get("status") == "published":
            return row
        return None

    def _record_success(self, canonical_path: str, kind: str, size: int, **kwargs) -> None:
        """Ledger record_success that keeps the per-run published cache current."""
        self.ledger.record_success(canonical_path=canonical_path, kind=kind, size=size, **kwargs)
        self._published_cache[canonical_path] = {
            "canonical_path": canonical_path,
            "kind": kind,
            "size": size,
            "status": "published",
            "fingerprint": kwargs.get("fingerprint"),
        }

    # ------------------------------------------------------------- artifacts

    def _artifact_slot(self, enabled: bool) -> Dict[str, Any]:
        status = "disabled" if not enabled else ("skipped" if self.dry_run else "pending")
        return {"status": status}

    def _upload_artifact(
        self,
        local_path: str,
        remote_path: str,
        kind: str,
        slot: Dict[str, Any],
    ) -> None:
        size = os.path.getsize(local_path)
        slot["size_bytes"] = size
        slot["remote_path"] = remote_path
        if size > self.max_file_size_bytes:
            reason = (
                f"Oversized artifact ({size / (1024 ** 3):.2f} GB exceeds platform "
                f"limit {self.max_file_size_bytes / (1024 ** 3):.2f} GB); not uploaded"
            )
            slot["status"] = "skipped"
            slot["reason"] = reason
            self.ledger.record_skip(remote_path, kind, size, reason)
            log.LogWarning(f"{kind}: {reason}")
            return
        try:
            self._run_with_rate_limit_retry(
                ARTIFACT_UPLOAD_ATTEMPTS,
                kind,
                lambda: self.td.upload_file(local_path=local_path, remote_path=remote_path, replace=True),
            )
        except TDError as e:
            slot["status"] = "failed"
            slot["error"] = str(e)
            self.ledger.record_failure(remote_path, kind, size, str(e))
            log.LogWarning(f"{kind}: upload failed: {e}")
            return
        slot["status"] = "ok"
        self._record_success(canonical_path=remote_path, kind=kind, size=size)
        log.LogInfo(f"{kind}: uploaded {remote_path} ({size} bytes)")

    def _run_artifact(
        self,
        temp_dir: str,
        kind: str,
        settings_key: str,
        remote_path: str,
        produce: Callable[[str], str],
    ) -> Dict[str, Any]:
        """Run one artifact backup: honor the settings gate, produce the local
        file, upload it, and record the outcome in the returned slot."""
        slot = self._artifact_slot(bool(self.settings[settings_key]))
        if slot["status"] != "pending":
            if slot["status"] == "skipped":
                log.LogInfo(f"[dry run] {kind}: would produce and upload to {remote_path}")
            return slot
        try:
            self._upload_artifact(produce(temp_dir), remote_path, kind, slot)
        except Exception as e:
            slot["status"] = "failed"
            slot["error"] = str(e)
            log.LogWarning(f"{kind} backup failed: {e}")
        return slot

    # artifact producers: turn a temp dir into a local file to upload

    def _produce_metadata_export(self, temp_dir: str) -> str:
        log.LogInfo("Exporting Stash metadata via GraphQL (exportObjects)...")
        url = self.stash.export_objects()
        if not url:
            raise RuntimeError("Stash returned no export download link (requires Stash >= 0.28)")
        local_zip = os.path.join(temp_dir, "stash-export.zip")
        # The download inherits the long export budget: on large libraries
        # the export itself takes minutes and the resulting zip is big.
        self.stash.download_file(url, local_zip, timeout=self.settings["export_timeout_seconds"])
        return local_zip

    def _produce_database_backup(self, temp_dir: str) -> str:
        if self.stash.supports_include_blobs():
            log.LogInfo("Backing up Stash database via GraphQL (backupDatabase, blobs included)...")
        else:
            log.LogInfo("Backing up Stash database via GraphQL (backupDatabase; Stash < 0.31 cannot include blobs)...")
        url = self.stash.backup_database(include_blobs=True)
        if not url:
            raise RuntimeError("Stash returned no backup download link (requires Stash >= 0.28)")
        local_zip = os.path.join(temp_dir, "stash-backup.zip")
        self.stash.download_file(url, local_zip, timeout=self.settings["export_timeout_seconds"])
        return local_zip

    def _produce_config_backup(self, temp_dir: str) -> str:
        log.LogInfo("Locating config.yml via GraphQL...")
        config_path = self.stash.get_config_file_path()
        if not config_path or not os.path.exists(config_path):
            raise RuntimeError(f"config.yml not found at {config_path}")
        # The raw config file is read once for upload: Stash exposes its
        # parsed config via GraphQL but not the file bytes.
        return config_path

    # ---------------------------------------------------------------- scenes

    def _backup_scenes(self, report: Dict[str, Any], batch_limit: Optional[int], temp_dir: str) -> None:
        page = 1
        per_page = 40
        processed_count = 0

        first_page = self.stash.find_scenes(page=1, per_page=per_page)
        total_scenes = first_page.get("count", 0)
        report["scenes_total"] = total_scenes
        if total_scenes == 0:
            log.LogInfo("Found 0 scenes in Stash library")
            return
        log.LogInfo(f"Found {total_scenes} total scenes in Stash library")

        while True:
            data = first_page if page == 1 else self.stash.find_scenes(page=page, per_page=per_page)
            scenes = data.get("scenes", [])
            if not scenes:
                break
            batch_exhausted = False

            for s in scenes:
                if batch_limit is not None and processed_count >= batch_limit:
                    log.LogInfo(f"Reached configured batch limit of {batch_limit} scenes")
                    batch_exhausted = True
                    break

                processed_count += 1
                scene_id = s.get("id")
                title = s.get("title") or f"Scene {scene_id}"
                files = s.get("files", [])

                if not files:
                    report["scenes_skipped"] += 1
                    report["skipped_details"].append({
                        "scene_id": scene_id,
                        "title": title,
                        "path": None,
                        "size_bytes": 0,
                        "reason": "scene has no files in Stash",
                    })
                    log.LogWarning(f"Skipping scene {scene_id}: no files in Stash")
                    continue

                main_file = files[0]
                file_id = main_file.get("id")
                local_path = resolve_local_path(main_file.get("path") or "")
                size = main_file.get("size", 0)
                duration = main_file.get("duration")
                width = main_file.get("width")
                height = main_file.get("height")
                upload_mode = self.settings["media_upload_mode"]
                # Modes deliberately use distinct records. Switching modes
                # must publish the other representation rather than being
                # skipped due to the archive representation's ledger entry.
                ledger_path = local_path if upload_mode == "archive" else f"browse:{local_path}"

                report["bytes_total"] += size

                # Check 0: curated-only scene selection excludes scenes
                # without a title, tags, or stash-box match.
                if (
                    self.settings.get("scene_selection", "all") == "curated"
                    and not _scene_is_curated(s)
                ):
                    reason = (
                        "Scene skipped by scene_selection=curated: "
                        "missing title, tags, or stash-box match"
                    )
                    self.ledger.record_skip(ledger_path, f"scene:{upload_mode}", size, reason, file_id)
                    report["scenes_skipped"] += 1
                    report["bytes_skipped"] += size
                    report["skipped_details"].append({
                        "scene_id": scene_id,
                        "title": title,
                        "path": local_path,
                        "size_bytes": size,
                        "reason": reason,
                    })
                    log.LogWarning(f"Skipping scene {scene_id}: {reason}")
                    continue

                # Check 1: Oversized scenes (> Telegram limit)
                if size > self.max_file_size_bytes:
                    limit_gb = self.max_file_size_bytes / (1024 ** 3)
                    size_gb = size / (1024 ** 3)
                    reason = f"Oversized file ({size_gb:.2f} GB exceeds platform limit {limit_gb:.2f} GB)"
                    self.ledger.record_skip(ledger_path, f"scene:{upload_mode}", size, reason, file_id)
                    report["scenes_skipped"] += 1
                    report["bytes_skipped"] += size
                    report["skipped_details"].append({
                        "scene_id": scene_id,
                        "title": title,
                        "path": local_path,
                        "size_bytes": size,
                        "reason": reason,
                    })
                    log.LogWarning(f"Skipping oversized scene {scene_id}: {reason}")
                    continue

                if upload_mode == "archive":
                    # Archive paths mirror the library for Disaster Recovery.
                    remote_path = local_path if local_path.startswith("/") else f"/{local_path}"
                else:
                    remote_path = build_browse_remote_path(s, local_path, duration, width, height)
                as_kind = scene_presentation(local_path, upload_mode)

                # Check 2: Already published in this mode
                existing = self._get_published(ledger_path)
                scene_replace = False
                if existing:
                    if _content_changed(main_file, existing):
                        # Changed bytes at the same path: re-publish with
                        # single-path cp --replace --confirm (td supersedes
                        # the old message and updates the manifest).
                        report["scenes_updated"] += 1
                        scene_replace = True
                        log.LogInfo(f"Scene {scene_id} content changed; re-publishing at {remote_path}")
                    else:
                        report["scenes_published"] += 1
                        report["bytes_published"] += size
                        continue

                # Dry run check
                if self.dry_run:
                    report["scenes_published"] += 1
                    report["bytes_published"] += size
                    log.LogInfo(f"[Dry Run] Would publish scene {scene_id}: {title} ({size / (1024**2):.1f} MB)")
                    continue

                # Prepare cover image
                thumb_path = None
                cover_rel = (s.get("paths") or {}).get("screenshot")
                if cover_rel:
                    t_dest = os.path.join(temp_dir, f"thumb_{scene_id}.jpg")
                    if self.stash.download_image(cover_rel, t_dest):
                        thumb_path = t_dest

                log.LogInfo(f"Uploading scene {scene_id} as {upload_mode}: {title}")
                published = self._publish_single_media(
                    report,
                    local_path=local_path,
                    remote_path=remote_path,
                    ledger_path=ledger_path,
                    kind=f"scene:{upload_mode}",
                    size=size,
                    as_kind=as_kind,
                    file_id=file_id,
                    duration=duration,
                    width=width,
                    height=height,
                    thumb_path=thumb_path,
                    label=f"scene {scene_id}",
                    replace=scene_replace,
                    fingerprint=file_fingerprint(main_file),
                )
                if published:
                    report["scenes_published"] += 1
                    report["bytes_published"] += size
                else:
                    row = self.ledger.get(ledger_path) or {}
                    report["scenes_failed"] += 1
                    report["failed_details"].append({
                        "scene_id": scene_id,
                        "error": row.get("reason") or "upload failed",
                    })

                if total_scenes > 0:
                    log.LogProgress(processed_count / total_scenes)

            if processed_count >= total_scenes:
                break

            if batch_exhausted:
                break

            page += 1

    # ------------------------------------------------------ galleries & images



    def _publish_single_media(
        self,
        report: Dict[str, Any],
        local_path: str,
        remote_path: str,
        ledger_path: str,
        kind: str,
        size: int,
        as_kind: Optional[str],
        file_id: Optional[int] = None,
        duration: Optional[float] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        thumb_path: Optional[str] = None,
        label: str = "",
        replace: bool = False,
        fingerprint: Optional[str] = None,
    ) -> bool:
        """
        Publish one file with bounded flood-wait retries; True when published.

        Records the outcome in the ledger either way. replace=True
        re-publishes changed content at the same remote path (td cp
        --replace --confirm) and is only used for non-album slots (scenes,
        zip documents, standalone images, browse display-name slots), where
        an in-place replace survives td scan --full. Album members cannot
        --replace; they go through _republish_album_member (rm + fresh cp),
        which keeps the album index valid across a full scan.
        """
        streaming = as_kind == "video"

        def attempt_upload():
            return self.td.upload_file(
                local_path=local_path,
                remote_path=remote_path,
                as_kind=as_kind,
                duration=duration if streaming else None,
                width=width if streaming else None,
                height=height if streaming else None,
                streaming=streaming,
                thumb_path=thumb_path if as_kind != "photo" else None,
                replace=replace,
            )

        try:
            res = self._run_with_rate_limit_retry(
                MEDIA_UPLOAD_ATTEMPTS, label or local_path, attempt_upload
            )
        except TDError as e:
            if not isinstance(e, TDRateLimitedError):
                log.LogError(f"td upload failed for {label or local_path}: {e}")
            self.ledger.record_failure(ledger_path, kind, size, str(e), file_id)
            return False
        self._record_success(
            canonical_path=ledger_path,
            kind=kind,
            size=size,
            file_id=file_id,
            blake3=res.get("hash"),
            message_id=res.get("message_id"),
            remote_path=remote_path,
            fingerprint=fingerprint,
        )
        return True


    # ------------------------------------------------------------- galleries







    # --------------------------------------------------- standalone images


    # ------------------------------------------------------------------- run

    def run_backup(self, batch_limit: Optional[int] = None) -> Dict[str, Any]:
        log.LogInfo("Starting Stash -> Telegram incremental backup run...")
        start_time = time.time()
        if batch_limit is None:
            batch_limit = self.settings["batch_size"] or None

        report: Dict[str, Any] = {
            "dry_run": self.dry_run,
            "artifacts": {},
            "scenes_total": 0,
            "scenes_published": 0,
            "scenes_skipped": 0,
            "scenes_failed": 0,
            "scenes_updated": 0,
            "galleries_total": 0,
            "galleries_published": 0,
            "galleries_skipped": 0,
            "galleries_failed": 0,
            "galleries_updated": 0,
            "images_total": 0,
            "images_published": 0,
            "images_skipped": 0,
            "images_failed": 0,
            "images_updated": 0,
            "bytes_total": 0,
            "bytes_published": 0,
            "bytes_skipped": 0,
            "skipped_details": [],
            "failed_details": [],
            "duration_seconds": 0,
        }

        self._published_cache = {
            row["canonical_path"]: row
            for row in self.ledger.all_items(status="published")
        }
        gallery_sync = GalleryImageSync(self)

        temp_dir = tempfile.mkdtemp(prefix="stash_tg_drive_")
        try:
            # 1-3. Small high-value artifacts first
            report["artifacts"]["metadata_export"] = self._run_artifact(
                temp_dir, "metadata", "backup_metadata", REMOTE_METADATA_EXPORT,
                self._produce_metadata_export,
            )
            report["artifacts"]["database_backup"] = self._run_artifact(
                temp_dir, "database", "backup_database", REMOTE_DATABASE_BACKUP,
                self._produce_database_backup,
            )
            report["artifacts"]["config_backup"] = self._run_artifact(
                temp_dir, "config", "backup_config", REMOTE_CONFIG_BACKUP,
                self._produce_config_backup,
            )

            # 4. Scene media
            if self.settings["backup_scenes"]:
                self._backup_scenes(report, batch_limit, temp_dir)
            else:
                log.LogInfo("Scene backup disabled in settings; skipping scene upload")

            # 5. Galleries and standalone images. The image sweep is shared:
            # one paged findImages pass classifies every image by gallery
            # membership before either consumer runs. batch_size limits
            # scenes; gallery membership must be complete on every run.
            if self.settings["backup_galleries"] or self.settings["backup_images"]:
                sweep = gallery_sync._sweep_images()
            else:
                sweep = None
                log.LogInfo("Gallery and image backup disabled in settings")
            if self.settings["backup_galleries"]:
                gallery_sync._backup_galleries(report, sweep, temp_dir)
            if self.settings["backup_images"]:
                gallery_sync._backup_standalone_images(report, sweep)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        report["duration_seconds"] = int(time.time() - start_time)

        # Media coverage across scenes, galleries and standalone images
        objects_total = (
            report["scenes_total"] + report["galleries_total"] + report["images_total"]
        )
        objects_published = (
            report["scenes_published"]
            + report["galleries_published"]
            + report["images_published"]
        )
        if objects_total > 0:
            report["coverage_objects_percent"] = round(
                (objects_published / objects_total) * 100, 2
            )
        else:
            report["coverage_objects_percent"] = 100.0

        if report["bytes_total"] > 0:
            report["coverage_bytes_percent"] = round(
                (report["bytes_published"] / report["bytes_total"]) * 100, 2
            )
        else:
            report["coverage_bytes_percent"] = 100.0

        log.LogInfo(
            f"Backup complete in {report['duration_seconds']}s: "
            f"scenes {report['scenes_published']}/{report['scenes_total']} published (+"
            f"{report['scenes_updated']} updated), "
            f"galleries {report['galleries_published']}/{report['galleries_total']} (+"
            f"{report['galleries_updated']} updated), "
            f"images {report['images_published']}/{report['images_total']} (+"
            f"{report['images_updated']} updated). "
            f"Object coverage: {report['coverage_objects_percent']}%, Byte coverage: {report['coverage_bytes_percent']}%. "
            f"Artifacts: metadata={report['artifacts']['metadata_export']['status']}, "
            f"database={report['artifacts']['database_backup']['status']}, "
            f"config={report['artifacts']['config_backup']['status']}"
        )

        return report
