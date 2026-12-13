"""
Gallery and image backup collaborator for the sync engine.

Owns everything after the shared image sweep: zip/folder archive galleries,
browse photo albums, and standalone images. Publishing primitives (single
media with retry, rate-limit helper, ledger cache) live on the sync engine
and are used through the engine reference.
"""
import os
import shutil
from typing import Any, Dict, List, Optional, Tuple

import log
from settings import REMOTE_BROWSE_GALLERIES
from stash_client import file_fingerprint
from sync_naming import (
    _album_chunks,
    _browse_extension,
    _content_changed,
    _mirror_remote_path,
    _primary_file,
    build_gallery_browse_display_name,
    build_image_browse_remote_path,
    is_image_file,
    resolve_local_path,
)
from td_client import TDError, TDRateLimitedError


class GalleryImageSync:
    def __init__(self, engine):
        self.engine = engine
        self.stash = engine.stash
        self.td = engine.td
        self.ledger = engine.ledger
        self.settings = engine.settings
        self.dry_run = engine.dry_run
        self.max_file_size_bytes = engine.max_file_size_bytes

    def _publish_single_media(self, *args, **kwargs):
        return self.engine._publish_single_media(*args, **kwargs)

    def _get_published(self, ledger_path):
        return self.engine._get_published(ledger_path)

    def _sweep_images(self) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]], int]:
        """
        One paged findImages pass classifying images by gallery membership.

        Returns (images_by_gallery, standalone_images, total). Gallery
        membership comes from the images side: every image lists its
        galleries, so no per-gallery image query is needed. The complete
        library is required: truncating a repeatable sorted query would
        permanently omit the tail and publish incomplete gallery albums.
        """
        by_gallery: Dict[str, List[Dict[str, Any]]] = {}
        standalone: List[Dict[str, Any]] = []
        total: Optional[int] = None
        processed = 0
        page = 1
        per_page = 100
        while True:
            data = self.stash.find_images(page=page, per_page=per_page)
            if total is None:
                total = data.get("count", 0)
                log.LogInfo(f"Found {total} total images in Stash library")
                if total == 0:
                    return by_gallery, standalone, 0
            images = data.get("images", [])
            if not images:
                break
            for image in images:
                processed += 1
                gallery_ids = [
                    str(g.get("id"))
                    for g in image.get("galleries") or []
                    if g.get("id") is not None
                ]
                if gallery_ids:
                    for gid in gallery_ids:
                        by_gallery.setdefault(gid, []).append(image)
                else:
                    standalone.append(image)
            if processed >= total:
                break
            page += 1
        log.LogInfo(
            f"Image sweep complete: {sum(len(v) for v in by_gallery.values())} gallery images "
            f"across {len(by_gallery)} galleries, {len(standalone)} standalone"
        )
        return by_gallery, standalone, total or 0


    def _record_skip(
        self,
        report: Dict[str, Any],
        ledger_path: str,
        kind: str,
        size: int,
        reason: str,
        file_id: Optional[int] = None,
    ) -> None:
        if not self.dry_run:
            self.ledger.record_skip(ledger_path, kind, size, reason, file_id)
        report["skipped_details"].append({"path": ledger_path, "size_bytes": size, "reason": reason})
        log.LogWarning(f"Skipping {ledger_path}: {reason}")


    def _publish_album_chunk(
        self,
        local_paths: List[str],
        remote_dir: str,
        items: List[Dict[str, Any]],
        kind: str,
        as_kind: Optional[str],
    ) -> bool:
        """
        Publish <=10 files as one native media group; True when published.

        All-or-nothing per invocation: td deletes unsent media and rolls its
        index rows back on failure, so a failed chunk can simply be retried
        next run. Member hashes are read back from the td index with ls
        (album responses carry message ids, not hashes).
        """
        try:
            res = self.engine._run_with_rate_limit_retry(
                3, f"album {remote_dir}",
                lambda: self.td.upload_album(local_paths, remote_dir, as_kind=as_kind),
            )
        except TDError as e:
            if not isinstance(e, TDRateLimitedError):
                log.LogError(f"td album upload failed for {remote_dir}: {e}")
            for item in items:
                self.ledger.record_failure(
                    item["ledger_path"], kind, item["size"], str(e), item.get("file_id")
                )
            return False

        id_by_base: Dict[str, Any] = {}
        for album in res.get("albums") or []:
            paths = album.get("paths") or []
            message_ids = album.get("message_ids") or []
            for path, msg in zip(paths, message_ids):
                id_by_base[path.rsplit("/", 1)[-1]] = msg
        hash_by_base: Dict[str, Any] = {}
        try:
            entries = self.td.list_dir(remote_dir)
            hash_by_base = {
                e.get("name", ""): e.get("hash")
                for e in entries
                if e.get("type") == "file"
            }
        except TDError as te:
            log.LogWarning(f"Could not read back member hashes for {remote_dir}: {te}")
        for item in items:
            base = os.path.basename(item["local_path"])
            self.engine._record_success(
                canonical_path=item["ledger_path"],
                kind=kind,
                size=item["size"],
                file_id=item.get("file_id"),
                blake3=hash_by_base.get(base) or None,
                message_id=id_by_base.get(base),
                remote_path=f"{remote_dir}{base}",
                fingerprint=item.get("fingerprint"),
            )
        return True


    def _image_item(
        self,
        report: Dict[str, Any],
        image: Dict[str, Any],
        mode: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Build the publishable unit for one image, or None with the reason
        recorded when it cannot be published in the current mode.
        """
        image_id = str(image.get("id") or "unknown")
        file = _primary_file(image, {})
        file_id = file.get("id")
        path = resolve_local_path(file.get("path") or "")
        size = file.get("size", 0) or 0
        width = file.get("width")
        height = file.get("height")
        title = image.get("title") or f"Image {image_id}"
        fingerprint = file_fingerprint(file)

        if mode == "archive":
            ledger_path = path or f"image:{image_id}"
            remote_path = _mirror_remote_path(path) if path else ""
            as_kind = "document"
        else:
            ledger_path = f"browse:image:{image_id}"
            remote_path = build_image_browse_remote_path(image, width, height)
            as_kind = "photo" if (path and is_image_file(path)) else "video"

        report["bytes_total"] += size

        if not path:
            reason = "image has no files in Stash"
        elif size > self.max_file_size_bytes:
            reason = (
                f"Oversized file ({size / (1024 ** 3):.2f} GB exceeds platform "
                f"limit {self.max_file_size_bytes / (1024 ** 3):.2f} GB)"
            )
        elif mode == "archive" and not os.path.exists(path):
            reason = f"image file not found on disk: {path}"
        else:
            reason = None

        if reason:
            if not self.dry_run:
                self.ledger.record_skip(ledger_path, f"image:{mode}", size, reason, file_id)
            report["skipped_details"].append({
                "image_id": image_id,
                "title": title,
                "path": path,
                "size_bytes": size,
                "reason": reason,
            })
            log.LogWarning(f"Skipping image {image_id}: {reason}")
            return None

        existing = self._get_published(ledger_path)
        if existing:
            # The publishable shape of an already-published item: callers
            # use "changed" to re-publish via single-path cp --replace.
            return {
                "already": True,
                "changed": _content_changed(file, existing),
                "size": size,
                "previously": True,
                "image_id": image_id,
                "ledger_path": ledger_path,
                "remote_path": remote_path,
                "local_path": path,
                "file_id": file_id,
                "as_kind": as_kind,
                "fingerprint": fingerprint,
            }

        if self.dry_run:
            log.LogInfo(
                f"[Dry Run] Would publish image {image_id}: {title} "
                f"({size / (1024 ** 2):.1f} MB)"
            )
            return {"already": True, "size": size}

        return {
            "image": image,
            "image_id": image_id,
            "ledger_path": ledger_path,
            "remote_path": remote_path,
            "local_path": path,
            "size": size,
            "file_id": file_id,
            "as_kind": as_kind,
            "fingerprint": fingerprint,
            "duration": file.get("duration") if as_kind == "video" else None,
            "width": width,
            "height": height,
        }


    def _backup_galleries(self, report: Dict[str, Any], sweep, temp_dir: str) -> None:
        by_gallery = sweep[0]
        mode = self.settings["media_upload_mode"]
        total: Optional[int] = None
        processed = 0
        page = 1
        per_page = 40
        while True:
            data = self.stash.find_galleries(page=page, per_page=per_page)
            if total is None:
                total = data.get("count", 0)
                report["galleries_total"] = total
                if total == 0:
                    log.LogInfo("Found 0 galleries in Stash library")
                    return
                log.LogInfo(f"Found {total} total galleries in Stash library")
            galleries = data.get("galleries", [])
            if not galleries:
                break
            for g in galleries:
                processed += 1
                try:
                    self._backup_one_gallery(report, g, by_gallery, mode, temp_dir)
                except Exception as e:  # one broken gallery must not abort the run
                    log.LogWarning(f"Gallery backup failed: {e}")
                    report["galleries_failed"] += 1
                    report["failed_details"].append({"gallery_id": g.get("id"), "error": str(e)})
                if total:
                    log.LogProgress(processed / total)
            if processed >= total:
                break
            page += 1


    def _backup_one_gallery(
        self,
        report: Dict[str, Any],
        gallery: Dict[str, Any],
        by_gallery: Dict[str, List[Dict[str, Any]]],
        mode: str,
        temp_dir: str,
    ) -> None:
        gid = str(gallery.get("id") or "unknown")
        title = gallery.get("title") or f"Gallery {gid}"
        members = by_gallery.get(gid, [])
        zip_files = gallery.get("files") or []
        published = skipped = failed = 0

        def account(outcomes: List[str]) -> None:
            nonlocal published, skipped, failed
            for status in outcomes:
                if status == "published":
                    published += 1
                elif status == "skipped":
                    skipped += 1
                else:
                    failed += 1

        if zip_files:
            # Zip-based gallery: the zip is the media unit. Archive mode
            # uploads it byte-exact at its library path (its member images
            # live inside); browse mode publishes the member images as a
            # native photo album instead (Telegram-recompressed anyway).
            if mode == "archive":
                for z in zip_files:
                    report["bytes_total"] += z.get("size", 0) or 0
                for z in zip_files:
                    published_status = self._publish_zip_gallery_item(report, gallery, z)
                    if published_status == "published":
                        report["bytes_published"] += z.get("size", 0) or 0
                    elif published_status == "skipped":
                        report["bytes_skipped"] += z.get("size", 0) or 0
                    account([published_status])
            else:
                account(self._publish_browse_gallery_images(report, gallery, members, temp_dir))
        else:
            if mode == "archive":
                account(self._publish_archive_gallery_images(report, gallery, members))
            else:
                account(self._publish_browse_gallery_images(report, gallery, members, temp_dir))

        if failed:
            report["galleries_failed"] += 1
        elif skipped:
            report["galleries_skipped"] += 1
        else:
            report["galleries_published"] += 1


    def _publish_zip_gallery_item(
        self,
        report: Dict[str, Any],
        gallery: Dict[str, Any],
        zip_file: Dict[str, Any],
    ) -> str:
        gid = str(gallery.get("id") or "unknown")
        path = resolve_local_path(zip_file.get("path") or "")
        size = zip_file.get("size", 0) or 0
        file_id = zip_file.get("id")
        ledger_path = path or f"missing:gallery:{gid}"
        remote_path = _mirror_remote_path(path) if path else ""

        if not path:
            reason = "gallery zip file has no path in Stash"
        elif size > self.max_file_size_bytes:
            reason = (
                f"Oversized gallery zip ({size / (1024 ** 3):.2f} GB exceeds platform "
                f"limit {self.max_file_size_bytes / (1024 ** 3):.2f} GB)"
            )
        elif not os.path.exists(path):
            reason = f"gallery zip not found on disk: {path}"
        else:
            reason = None

        if reason:
            if not self.dry_run:
                self.ledger.record_skip(ledger_path, "gallery:archive", size, reason, file_id)
            report["skipped_details"].append({
                "gallery_id": gid,
                "title": gallery.get("title") or f"Gallery {gid}",
                "path": path,
                "size_bytes": size,
                "reason": reason,
            })
            log.LogWarning(f"Skipping gallery {gid} zip: {reason}")
            return "skipped"

        existing = self._get_published(ledger_path)
        if existing:
            if _content_changed(zip_file, existing):
                report["galleries_updated"] += 1
                log.LogInfo(f"Gallery {gid} zip content changed; re-publishing at {remote_path}")
                ok = self._publish_single_media(
                    report,
                    local_path=path,
                    remote_path=remote_path,
                    ledger_path=ledger_path,
                    kind="gallery:archive",
                    size=size,
                    as_kind="document",
                    file_id=file_id,
                    label=f"gallery {gid} zip",
                    replace=True,
                    fingerprint=file_fingerprint(zip_file),
                )
                return "published" if ok else "failed"
            return "published"
        if self.dry_run:
            log.LogInfo(
                f"[Dry Run] Would publish gallery {gid} zip: "
                f"{gallery.get('title') or f'Gallery {gid}'} ({size / (1024 ** 2):.1f} MB)"
            )
            return "published"

        log.LogInfo(f"Uploading gallery {gid} zip as document: {gallery.get('title') or f'Gallery {gid}'}")
        ok = self._publish_single_media(
            report,
            local_path=path,
            remote_path=remote_path,
            ledger_path=ledger_path,
            kind="gallery:archive",
            size=size,
            as_kind="document",
            file_id=file_id,
            label=f"gallery {gid} zip",
            fingerprint=file_fingerprint(zip_file),
        )
        return "published" if ok else "failed"


    def _republish_album_member(
        self,
        report: Dict[str, Any],
        item: Dict[str, Any],
        kind: str,
        label: str,
    ) -> str:
        """
        Re-publish a changed album member scan-safely: remove the remote
        slot (td rm), then upload the new bytes at the freed path as a
        fresh single message.

        td albums cannot --replace, and an in-place single-file replace of
        an album member invalidates the whole media group at the next
        scan --full (probe: active:1 invalid:1 missing:2). Removing the
        member and re-uploading keeps the album index valid (probe: scan
        clean, every member downloadable), including when the changed
        member is the album's first (inventory-carrying) one.
        """
        try:
            self.td.remove(item["remote_path"])
        except TDError as e:
            log.LogError(f"{label}: could not remove stale member {item['remote_path']}: {e}")
            self.ledger.record_failure(
                item["ledger_path"], kind, item["size"], str(e), item.get("file_id")
            )
            return "failed"
        ok = self._publish_single_media(
            report,
            local_path=item["local_path"],
            remote_path=item["remote_path"],
            ledger_path=item["ledger_path"],
            kind=kind,
            size=item["size"],
            as_kind=item.get("as_kind"),
            file_id=item.get("file_id"),
            fingerprint=item.get("fingerprint"),
        )
        return "published" if ok else "failed"


    def _publish_archive_gallery_images(
        self,
        report: Dict[str, Any],
        gallery: Dict[str, Any],
        members: List[Dict[str, Any]],
    ) -> List[str]:
        """
        Archive mode for a folder-based gallery: byte-exact documents
        mirroring library paths, grouped into native document media groups
        per parent directory (td names members by their local basenames, so
        one directory per album keeps the mirror intact).
        """
        gid = str(gallery.get("id") or "unknown")
        if not members:
            report["skipped_details"].append({
                "gallery_id": gid,
                "title": gallery.get("title") or f"Gallery {gid}",
                "reason": "gallery has no images in Stash",
            })
            log.LogWarning(f"Skipping gallery {gid}: no images in Stash")
            return ["skipped"]

        # Directory groups keep archive member paths mirroring the library.
        dir_groups: Dict[str, List[Dict[str, Any]]] = {}
        outcomes: List[str] = []
        for image in sorted(members, key=lambda img: str(_primary_file(img, {}).get("path") or "")):
            item = self._image_item(report, image, "archive")
            if item is None:
                outcomes.append("skipped")
            elif item.get("already"):
                report["bytes_published"] += item["size"]
                if item.get("changed"):
                    # Changed member: td albums cannot --replace (in-place
                    # replace breaks the group at the next scan --full), so
                    # the member is removed and re-uploaded fresh at its
                    # freed slot.
                    report["images_updated"] += 1
                    log.LogInfo(
                        f"Gallery {gid} member {item['image_id']} content changed; "
                        f"re-publishing at {item['remote_path']}"
                    )
                    outcomes.append(
                        self._republish_album_member(
                            report, item, "image:archive",
                            f"gallery {gid} member {item['image_id']}",
                        )
                    )
                else:
                    outcomes.append("published")
            else:
                dir_groups.setdefault(os.path.dirname(item["local_path"]), []).append(item)

        for dir_path, items in dir_groups.items():
            for chunk in _album_chunks(items):
                if len(chunk) == 1:
                    item = chunk[0]
                    log.LogInfo(
                        f"Uploading gallery {gid} member as document: "
                        f"{os.path.basename(item['local_path'])}"
                    )
                    ok = self._publish_single_media(
                        report,
                        local_path=item["local_path"],
                        remote_path=item["remote_path"],
                        ledger_path=item["ledger_path"],
                        kind="image:archive",
                        size=item["size"],
                        as_kind="document",
                        file_id=item.get("file_id"),
                    )
                    outcomes.append("published" if ok else "failed")
                    if ok:
                        report["bytes_published"] += item["size"]
                else:
                    remote_dir = _mirror_remote_path(dir_path).rstrip("/") + "/"
                    log.LogInfo(
                        f"Uploading gallery {gid} album of {len(chunk)} documents to {remote_dir}"
                    )
                    ok = self._publish_album_chunk(
                        [i["local_path"] for i in chunk],
                        remote_dir,
                        chunk,
                        kind="image:archive",
                        as_kind=None,
                    )
                    outcomes.extend("published" if ok else "failed" for _ in chunk)
                    if ok:
                        report["bytes_published"] += sum(i["size"] for i in chunk)
        return outcomes


    def _publish_browse_gallery_images(
        self,
        report: Dict[str, Any],
        gallery: Dict[str, Any],
        members: List[Dict[str, Any]],
        temp_dir: str,
    ) -> List[str]:
        """
        Browse mode for any gallery: native photo albums under
        /stash-browse/gallery/<id>/, one human gallery caption rendered from
        the first member's display name. Non-image members cannot share a
        Telegram media group with photos, so they publish separately as
        documents (td mixing rule). Member bytes come from the library file
        when it exists on disk (folder galleries) and from Stash's image
        endpoint otherwise (images inside zip galleries).
        """
        gid = str(gallery.get("id") or "unknown")
        if not members:
            report["skipped_details"].append({
                "gallery_id": gid,
                "title": gallery.get("title") or f"Gallery {gid}",
                "reason": "gallery has no images in Stash",
            })
            log.LogWarning(f"Skipping gallery {gid}: no images in Stash")
            return ["skipped"]

        remote_dir = f"{REMOTE_BROWSE_GALLERIES}/{gid}/"
        gallery_stage_dir = os.path.join(temp_dir, f"gallery_{gid}")
        os.makedirs(gallery_stage_dir, exist_ok=True)
        outcomes: List[str] = []
        photo_items: List[Dict[str, Any]] = []

        for image in sorted(members, key=lambda img: str(_primary_file(img, {}).get("path") or "")):
            item = self._image_item(report, image, "browse")
            if item is None:
                outcomes.append("skipped")
                continue
            replace = False
            if item.get("already"):
                report["bytes_published"] += item["size"]
                if not item.get("changed"):
                    outcomes.append("published")
                    continue
                replace = True
                report["images_updated"] += 1
                log.LogInfo(
                    f"Gallery {gid} member {item['image_id']} content changed; "
                    f"re-publishing at {item['remote_path']}"
                )

            # Resolve a local source file: the library path when it exists on
            # disk (folder galleries), Stash's image endpoint otherwise
            # (members that only exist inside a zip gallery).
            source = item["local_path"] if os.path.exists(item["local_path"]) else None
            if not source:
                image_url = (image.get("paths") or {}).get("image")
                member_name = os.path.basename(item["local_path"] or "")
                stem, member_ext = os.path.splitext(member_name)
                if not stem or not member_ext:
                    member_name = f"image_{item['image_id']}{_browse_extension(item['local_path'], item['image_id'])}"
                staged_path = os.path.join(gallery_stage_dir, member_name)
                if not image_url or not self.stash.download_image(image_url, staged_path):
                    reason = "could not fetch image bytes from Stash"
                    self.ledger.record_skip(
                        item["ledger_path"], "image:browse", item["size"], reason, item.get("file_id")
                    )
                    report["skipped_details"].append({
                        "image_id": item["image_id"],
                        "title": gallery.get("title") or f"Gallery {gid}",
                        "path": item["local_path"],
                        "size_bytes": item["size"],
                        "reason": reason,
                    })
                    log.LogWarning(f"Skipping gallery image {item['image_id']}: {reason}")
                    outcomes.append("skipped")
                    continue
                source = staged_path

            if item["as_kind"] != "photo":
                # Mixing rule: documents never join a photo media group.
                log.LogInfo(
                    f"{'Re-publishing' if replace else 'Uploading'} gallery {gid} "
                    f"non-image member as document: {item['image_id']}"
                )
                ok = self._publish_single_media(
                    report,
                    local_path=source,
                    remote_path=item["remote_path"] if replace
                    else f"{REMOTE_BROWSE_GALLERIES}/{gid}/{os.path.basename(source)}",
                    ledger_path=item["ledger_path"],
                    kind="image:browse",
                    size=item["size"],
                    as_kind=None,
                    file_id=item.get("file_id"),
                    replace=replace,
                    fingerprint=item.get("fingerprint"),
                )
                outcomes.append("published" if ok else "failed")
                if ok:
                    report["bytes_published"] += item["size"]
                continue

            if replace:
                # A changed photo cannot enter a media group (no --replace on
                # albums), so it re-publishes at its display-name slot.
                ok = self._publish_single_media(
                    report,
                    local_path=source,
                    remote_path=item["remote_path"],
                    ledger_path=item["ledger_path"],
                    kind="image:browse",
                    size=item["size"],
                    as_kind="photo",
                    file_id=item.get("file_id"),
                    replace=True,
                    fingerprint=item.get("fingerprint"),
                )
                outcomes.append("published" if ok else "failed")
                continue

            photo_items.append({**item, "local_path": source})

        for chunk_index, chunk in enumerate(_album_chunks(photo_items)):
            # The single human caption renders from the first member's
            # display name: stage a copy NAMED as the gallery display name
            # for the first member of the first chunk (td derives the
            # caption and the remote slot from the member's basename).
            if chunk_index == 0:
                first = chunk[0]
                ext = _browse_extension(first["local_path"], first["image_id"])
                display_name = build_gallery_browse_display_name(gallery, ext)
                caption_copy = os.path.join(gallery_stage_dir, display_name)
                try:
                    try:
                        os.link(os.path.realpath(first["local_path"]), caption_copy)
                    except OSError:
                        shutil.copyfile(first["local_path"], caption_copy)
                    first["local_path"] = caption_copy
                except OSError as e:
                    log.LogWarning(f"Could not stage gallery caption member: {e}")

            log.LogInfo(f"Uploading gallery {gid} photo album ({len(chunk)} members) to {remote_dir}")
            ok = self._publish_album_chunk(
                [i["local_path"] for i in chunk],
                remote_dir,
                chunk,
                kind="image:browse",
                as_kind="photo",
            )
            outcomes.extend("published" if ok else "failed" for _ in chunk)
            if ok:
                report["bytes_published"] += sum(i["size"] for i in chunk)
        return outcomes


    def _backup_standalone_images(self, report: Dict[str, Any], sweep) -> None:
        standalone = sweep[1]
        mode = self.settings["media_upload_mode"]
        report["images_total"] = len(standalone)
        if not standalone:
            log.LogInfo("Found 0 standalone images in Stash library")
            return
        log.LogInfo(f"Found {len(standalone)} standalone images to back up")
        processed = 0
        for image in standalone:
            processed += 1
            item = self._image_item(report, image, mode)
            if item is None:
                report["images_skipped"] += 1
                continue
            if item.get("already") and not item.get("changed"):
                report["images_published"] += 1
                report["bytes_published"] += item["size"]
                continue
            if mode == "browse" and not os.path.exists(item["local_path"]):
                reason = f"image file not found on disk: {item['local_path']}"
                self.ledger.record_skip(
                    item["ledger_path"], f"image:{mode}", item["size"], reason, item.get("file_id")
                )
                report["skipped_details"].append({
                    "image_id": item["image_id"],
                    "path": item["local_path"],
                    "size_bytes": item["size"],
                    "reason": reason,
                })
                log.LogWarning(f"Skipping image {item['image_id']}: {reason}")
                report["images_skipped"] += 1
                continue
            replace = bool(item.get("changed"))
            if replace:
                report["images_updated"] += 1
            log.LogInfo(
                f"{'Re-publishing' if replace else 'Uploading'} image {item['image_id']} "
                f"as {mode}: {item['local_path']}"
            )
            ok = self._publish_single_media(
                report,
                local_path=item["local_path"],
                remote_path=item["remote_path"],
                ledger_path=item["ledger_path"],
                kind=f"image:{mode}",
                size=item["size"],
                as_kind=item["as_kind"],
                file_id=item.get("file_id"),
                duration=item.get("duration"),
                width=item.get("width"),
                height=item.get("height"),
                replace=replace,
                fingerprint=item.get("fingerprint"),
            )
            if ok:
                report["images_published"] += 1
                report["bytes_published"] += item["size"]
            else:
                report["images_failed"] += 1
                report["failed_details"].append({"image_id": item["image_id"], "error": "upload failed"})
            if len(standalone):
                log.LogProgress(processed / len(standalone))
