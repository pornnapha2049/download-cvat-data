"""
Manual review ("captcha style") of cropped classification images.

The crops made by the COCO converter live in

    <data>/classify/{all,train,val,test}/<class>/<crop>.jpg

and the folder name IS the label. Reviewing therefore means moving files, and every decision is one of:

    ok        the crop really belongs to the class it sits in
    relabel   the crop belongs to another class      -> moved to <sub>/<new class>/
    reject    the crop is unusable (blur, wrong crop) -> moved to classify/_rejected/<class>/
              (kept aside, so it can be restored; the splitter / trainer ignore it)
    delete    the crop is not wanted at all            -> moved to classify/_deleted/<class>/ first, so Ctrl+Z
              still works; purge_deleted() then removes those files for good (the dialog asks first)

Progress is kept in <data>/classify/review.json so a review can be stopped and resumed. Every batch of
decisions can be undone. This module has no GUI code.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from core.layout import DatasetLayout, IMAGE_EXTS, SPLITS

REJECTED_DIR = "_rejected"
DELETED_DIR = "_deleted"
STATE_FILE = "review.json"

OK, RELABEL, REJECT, DELETE = "ok", "relabel", "reject", "delete"


class ClassifyReviewStore:
    def __init__(self, layout: DatasetLayout):
        self.lay = layout
        self.root = layout.classify_dir
        self.state_path = self.root / STATE_FILE
        self.items: dict[str, dict] = {}     # file name -> {"status", "orig", "cls", "ts"}
        self._undo: list[list[dict]] = []    # stack of batches (each a list of move records)
        self.load()

    # ---- persistence -------------------------------------------------------------------------
    def load(self):
        self.items = {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            items = data.get("items", {})
            if isinstance(items, dict):
                self.items = items
        except (OSError, ValueError):
            self.items = {}
        self._prune()

    def _prune(self):
        """Forget entries whose crop no longer exists (the folder was re-cropped or cleared)."""
        existing = {p.name for paths in self.crops_by_class().values() for p in paths}
        existing |= {p.name for paths in self.rejected_by_class().values() for p in paths}
        existing |= {p.name for paths in self.deleted_by_class().values() for p in paths}
        self.items = {k: v for k, v in self.items.items() if k in existing}

    def save(self):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"version": 1, "items": self.items}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)

    # ---- discovery ---------------------------------------------------------------------------
    def class_names(self) -> list[str]:
        """Every class a crop can be given: COCO categories plus any class folder that exists."""
        names = list(self.lay.class_names())
        for cls in self.crops_by_class():
            if cls not in names:
                names.append(cls)
        return names

    def crops_by_class(self) -> dict[str, list[Path]]:
        return self.lay.classify_images()

    def rejected_by_class(self) -> dict[str, list[Path]]:
        return self._staged_by_class(REJECTED_DIR)

    def deleted_by_class(self) -> dict[str, list[Path]]:
        """Crops marked 'delete' that are still on disk (waiting for purge_deleted)."""
        return self._staged_by_class(DELETED_DIR)

    def deleted_count(self) -> int:
        return sum(len(v) for v in self.deleted_by_class().values())

    def _staged_by_class(self, folder: str) -> dict[str, list[Path]]:
        out: dict[str, list[Path]] = {}
        base = self.root / folder
        if base.is_dir():
            for cls_dir in sorted(base.iterdir()):
                if cls_dir.is_dir():
                    imgs = [p for p in cls_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
                    if imgs:
                        out[cls_dir.name] = sorted(imgs)
        return out

    def is_reviewed(self, path: Path) -> bool:
        return Path(path).name in self.items

    def pending(self, cls: str | None = None) -> list[Path]:
        """Crops not reviewed yet (of one class, or of all classes), in a stable order."""
        out: list[Path] = []
        for name, paths in sorted(self.crops_by_class().items()):
            if cls and name != cls:
                continue
            out.extend(p for p in paths if p.name not in self.items)
        return out

    def stats(self) -> dict:
        """Totals plus per-class numbers for the progress display."""
        per: dict[str, dict] = {}
        for name, paths in self.crops_by_class().items():
            done = sum(1 for p in paths if p.name in self.items)
            per[name] = {"total": len(paths), "reviewed": done, "pending": len(paths) - done}
        total = sum(v["total"] for v in per.values())
        reviewed = sum(v["reviewed"] for v in per.values())
        counts = {OK: 0, RELABEL: 0, REJECT: 0, DELETE: 0}
        for v in self.items.values():
            if v.get("status") in counts:
                counts[v["status"]] += 1
        rejected = sum(len(v) for v in self.rejected_by_class().values())
        return {
            "total": total,                 # crops still in the dataset
            "reviewed": reviewed,           # of those, how many have a decision
            "pending": total - reviewed,
            "ok": counts[OK],
            "relabeled": counts[RELABEL],
            "rejected": rejected,
            "deleted": self.deleted_count(),   # marked for deletion, not purged yet
            "per_class": per,
        }

    # ---- decisions ---------------------------------------------------------------------------
    @staticmethod
    def _split_and_class(path: Path) -> tuple[str, str]:
        """('train'|'val'|'test'|'all'|'_rejected', '<class>') for classify/<sub>/<class>/<name>."""
        return path.parent.parent.name, path.parent.name

    def _move(self, src: Path, dst_dir: Path) -> Path:
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        n = 1
        while dst.exists():                      # never overwrite another crop
            dst = dst_dir / f"{src.stem}_{n}{src.suffix}"
            n += 1
        shutil.move(str(src), str(dst))
        return dst

    def apply(self, decisions: list[tuple]) -> list[Path]:
        """
        Apply one batch and remember it for undo. Each decision is
            (path, "ok") | (path, "relabel", new_class) | (path, "reject") | (path, "delete")
        Returns the new location of every crop, in the same order.
        """
        records: list[dict] = []
        new_paths: list[Path] = []
        now = time.time()
        for dec in decisions:
            path, kind = Path(dec[0]), dec[1]
            if not path.exists():
                new_paths.append(path)
                continue
            sub, cls = self._split_and_class(path)
            prev = self.items.get(path.name)
            orig = prev["orig"] if prev else cls
            dst = path
            if kind == RELABEL and dec[2] != cls:
                dst = self._move(path, self.root / sub / dec[2])
                status, now_cls = RELABEL, dec[2]
            elif kind == RELABEL:                # "relabel" to its own class is simply ok
                status, now_cls = OK, cls
            elif kind == REJECT:
                dst = self._move(path, self.root / REJECTED_DIR / cls)
                status, now_cls = REJECT, cls
            elif kind == DELETE:
                dst = self._move(path, self.root / DELETED_DIR / cls)
                status, now_cls = DELETE, cls
            else:
                status, now_cls = OK, cls
            records.append({"name": path.name, "src": str(path), "dst": str(dst), "prev": prev})
            self.items[path.name] = {"status": status, "orig": orig, "cls": now_cls, "ts": now}
            new_paths.append(dst)
        if records:
            self._undo.append(records)
            self.save()
        return new_paths

    def can_undo(self) -> bool:
        return bool(self._undo)

    def undo(self) -> list[Path]:
        """Revert the last batch. Returns the restored paths (they are pending again)."""
        if not self._undo:
            return []
        restored: list[Path] = []
        for rec in reversed(self._undo.pop()):
            src, dst = Path(rec["src"]), Path(rec["dst"])
            if dst != src and dst.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(src))
            if rec["prev"] is None:
                self.items.pop(rec["name"], None)
            else:
                self.items[rec["name"]] = rec["prev"]
            restored.append(src)
        restored.reverse()
        self.save()
        return restored

    def reset(self):
        """Forget all decisions (crops stay where they are now) so the review starts again."""
        self.items = {}
        self._undo = []
        self.save()

    def purge_deleted(self) -> int:
        """Permanently remove every crop marked 'delete'. Cannot be undone. Returns how many files went."""
        base = self.root / DELETED_DIR
        n = self.deleted_count()
        if base.exists():
            shutil.rmtree(base, ignore_errors=True)
        prefix = str(base)
        kept: list[list[dict]] = []
        for batch in self._undo:                 # undo can no longer bring these files back
            batch = [r for r in batch if not str(r["dst"]).startswith(prefix)]
            if batch:
                kept.append(batch)
        self._undo = kept
        self._prune()
        self.save()
        return n

    def restore_rejected(self) -> int:
        """Put every rejected crop back into its original class folder (split 'all')."""
        n = 0
        for cls, paths in self.rejected_by_class().items():
            for p in paths:
                self._move(p, self.root / "all" / cls)
                self.items.pop(p.name, None)
                n += 1
        self._undo = []
        self.save()
        return n
