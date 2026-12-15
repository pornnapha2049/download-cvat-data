"""
Dataset Splitter module for YOLO datasets.
Splits images and labels into train/val/test partitions.
CRITICAL: Includes ALL images (both labeled images and unannotated background images).
Generates the Ultralytics data.yaml configuration file.
"""

import json
import random
import shutil
import typing
from pathlib import Path


class DatasetSplitter:
    """Splits dataset into train/val/test splits and generates data.yaml."""

    SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

    def split_dataset(
        self,
        images_dir: Path,
        labels_dir: Path,
        output_dataset_dir: Path,
        coco_json_path: typing.Optional[Path] = None,
        train_ratio: float = 0.70,
        val_ratio: float = 0.20,
        test_ratio: float = 0.10,
        class_names: typing.Optional[list[str]] = None,
        copy_files: bool = True,
        seed: int = 42,
        progress_callback: typing.Optional[typing.Callable[[int, int, str], None]] = None,
    ) -> dict:
        """
        Split dataset into train, val, and test splits.
        
        Args:
            images_dir: Directory containing input images.
            labels_dir: Directory containing YOLO .txt label files.
            output_dataset_dir: Destination folder for the split dataset.
            coco_json_path: Path to COCO JSON for extracting class names (if not directly passed).
            train_ratio: Ratio for training set (e.g. 0.70).
            val_ratio: Ratio for validation set (e.g. 0.20).
            test_ratio: Ratio for testing set (e.g. 0.10).
            class_names: Explicit list of class names in index order.
            copy_files: If True, copies files; if False, moves files.
            seed: Random seed for reproducible shuffling.
            progress_callback: Optional progress reporter.
            
        Returns:
            Dictionary with split counts and path to generated data.yaml.
        """
        # Normalize ratios
        total_ratio = train_ratio + val_ratio + test_ratio
        if total_ratio <= 0:
            train_ratio, val_ratio, test_ratio = 0.70, 0.20, 0.10
            total_ratio = 1.0

        r_train = train_ratio / total_ratio
        r_val = val_ratio / total_ratio
        r_test = test_ratio / total_ratio

        splits = ["train", "val", "test"]
        for s in splits:
            (output_dataset_dir / "images" / s).mkdir(parents=True, exist_ok=True)
            (output_dataset_dir / "labels" / s).mkdir(parents=True, exist_ok=True)

        # Collect ALL images, regardless of whether a label exists
        all_images = [
            p for p in images_dir.iterdir()
            if p.is_file() and p.suffix.lower() in self.SUPPORTED_EXTS
        ]

        if not all_images:
            raise FileNotFoundError(f"No valid images found in: {images_dir}")

        random.seed(seed)
        shuffled_images = list(all_images)
        random.shuffle(shuffled_images)

        n = len(shuffled_images)
        n_train = int(n * r_train)
        n_val = int(n * r_val)
        n_test = n - n_train - n_val

        # Ensure validation has at least 1 image if n >= 2 and val_ratio > 0
        if r_val > 0 and n_val == 0 and n >= 2:
            n_val = 1
            if n_train > 1:
                n_train -= 1
            elif n_test > 0:
                n_test -= 1

        split_assignment = {}
        for i, img_path in enumerate(shuffled_images):
            if i < n_train:
                s = "train"
            elif i < n_train + n_val:
                s = "val"
            else:
                s = "test"
            split_assignment[img_path] = s

        transfer_func = shutil.copy2 if copy_files else shutil.move
        labeled_count = 0
        background_count = 0

        for idx, (img_path, s) in enumerate(split_assignment.items()):
            if progress_callback and (idx % 25 == 0 or idx == n - 1):
                progress_callback(idx + 1, n, f"Splitting images into {s} ({idx+1}/{n})...")

            dest_img = output_dataset_dir / "images" / s / img_path.name
            transfer_func(str(img_path), str(dest_img))

            # Handle label
            src_lbl = labels_dir / f"{img_path.stem}.txt"
            dest_lbl = output_dataset_dir / "labels" / s / f"{img_path.stem}.txt"

            if src_lbl.exists() and src_lbl.stat().st_size > 0:
                transfer_func(str(src_lbl), str(dest_lbl))
                labeled_count += 1
            else:
                # Background image: create empty label file so YOLO handles negative samples cleanly
                dest_lbl.write_text("", encoding="utf-8")
                background_count += 1

        # Determine class names
        names = []
        if class_names:
            names = list(class_names)
        elif coco_json_path and coco_json_path.exists():
            try:
                with open(coco_json_path, "r", encoding="utf-8") as f:
                    coco_data = json.load(f)
                cats = sorted(coco_data.get("categories", []), key=lambda c: c["id"])
                names = [c["name"] for c in cats]
            except Exception:
                pass

        if not names:
            # Fallback default class names
            names = ["object"]

        # Generate data.yaml
        abs_root = output_dataset_dir.resolve().as_posix()
        yaml_lines = [
            f"path: '{abs_root}'",
            "train: images/train",
            "val: images/val",
        ]
        if n_test > 0:
            yaml_lines.append("test: images/test")
        else:
            # Point test to val if no test images
            yaml_lines.append("test: images/val")

        yaml_lines.append(f"nc: {len(names)}")
        names_formatted = ", ".join(f"'{name}'" for name in names)
        yaml_lines.append(f"names: [{names_formatted}]")

        data_yaml_path = output_dataset_dir / "data.yaml"
        data_yaml_path.write_text("\n".join(yaml_lines) + "\n", encoding="utf-8")

        return {
            "total_images": n,
            "train_count": n_train,
            "val_count": n_val,
            "test_count": n_test,
            "labeled_images": labeled_count,
            "background_images": background_count,
            "classes": names,
            "num_classes": len(names),
            "data_yaml_path": data_yaml_path,
            "dataset_dir": output_dataset_dir,
        }

    # ------------------------------------------------------------------------------------------
    def split_in_place(
        self,
        dataset_dir: Path,
        train_ratio: float = 0.70,
        val_ratio: float = 0.20,
        test_ratio: float = 0.10,
        class_names: typing.Optional[list[str]] = None,
        seed: int = 42,
        progress_callback: typing.Optional[typing.Callable[[int, int, str], None]] = None,
    ) -> dict:
        """
        Split the single data folder in place (files are moved, nothing is copied):
            images/*.jpg or images/<old split>/*.jpg  ->  images/{train,val,test}/
            labels/*.txt or labels/<old split>/*.txt  ->  labels/{train,val,test}/
        Re-running it re-shuffles everything with the new ratios. Images without a label get an
        empty label file (background). data.yaml is rewritten in the same folder.
        """
        from .layout import DatasetLayout, SPLITS

        lay = DatasetLayout(dataset_dir)
        locs = lay.image_locations()
        if not locs:
            raise FileNotFoundError(f"No images found in {lay.images}")

        # each image's current label (wherever it is now)
        current_label = {name: lay.label_for(p) for name, p in locs.items()}
        if not any(l.exists() for l in current_label.values()):
            raise FileNotFoundError(
                f"No YOLO labels found in {lay.labels}\nRun 'COCO to YOLO' before splitting.")

        total = train_ratio + val_ratio + test_ratio
        if total <= 0:
            train_ratio, val_ratio, test_ratio, total = 0.70, 0.20, 0.10, 1.0
        r_train, r_val = train_ratio / total, val_ratio / total

        names = sorted(locs)                 # stable order before shuffling -> reproducible
        rnd = random.Random(seed)
        rnd.shuffle(names)
        n = len(names)
        n_train = int(n * r_train)
        n_val = int(n * r_val)
        if r_val > 0 and n_val == 0 and n >= 2:
            n_val = 1
            if n_train > 1:
                n_train -= 1
        n_test = n - n_train - n_val

        for s in SPLITS:
            (lay.images / s).mkdir(parents=True, exist_ok=True)
            (lay.labels / s).mkdir(parents=True, exist_ok=True)

        labelled = background = 0
        for i, name in enumerate(names):
            s = "train" if i < n_train else ("val" if i < n_train + n_val else "test")
            if progress_callback and (i % 25 == 0 or i == n - 1):
                progress_callback(i + 1, n, f"Moving files into {s} ({i + 1}/{n})...")
            src_img = locs[name]
            dst_img = lay.images / s / name
            if src_img != dst_img:
                shutil.move(str(src_img), str(dst_img))

            src_lbl = current_label[name]
            dst_lbl = lay.labels / s / f"{Path(name).stem}.txt"
            if src_lbl.exists():
                if src_lbl != dst_lbl:
                    if dst_lbl.exists():
                        dst_lbl.unlink()
                    shutil.move(str(src_lbl), str(dst_lbl))
            else:
                dst_lbl.write_text("", encoding="utf-8")
            if dst_lbl.stat().st_size > 0:
                labelled += 1
            else:
                background += 1

        # labels whose image no longer exists (left over from older runs) would only confuse counts
        orphans = 0
        final = {lay.labels / ("train" if i < n_train else "val" if i < n_train + n_val else "test")
                 / f"{Path(nm).stem}.txt" for i, nm in enumerate(names)}
        for p in lay.label_files():
            if p not in final:
                p.unlink()
                orphans += 1
        lay.clear_caches()

        if not class_names:
            class_names = lay.class_names() or ["object"]
        yaml_path = lay.write_data_yaml(list(class_names), has_test=n_test > 0)

        return {
            "total_images": n,
            "train_count": n_train,
            "val_count": n_val,
            "test_count": n_test,
            "labeled_images": labelled,
            "background_images": background,
            "orphan_labels_removed": orphans,
            "classes": list(class_names),
            "num_classes": len(class_names),
            "data_yaml_path": yaml_path,
            "dataset_dir": Path(dataset_dir),
        }

    # ------------------------------------------------------------------------------------------
    def split_classification_in_place(
        self,
        dataset_dir: Path,
        train_ratio: float = 0.70,
        val_ratio: float = 0.20,
        test_ratio: float = 0.10,
        seed: int = 42,
        progress_callback: typing.Optional[typing.Callable[[int, int, str], None]] = None,
    ) -> dict:
        """
        Stratified per-class split of cropped classification images in place:
            classify/all/<class>/*.jpg or classify/<old split>/<class>/*.jpg
              -> classify/{train,val,test}/<class>/*.jpg
        Re-running re-shuffles every class with the new ratios.
        """
        from .layout import DatasetLayout, SPLITS

        lay = DatasetLayout(dataset_dir)
        by_class = lay.classify_images()
        total_images = sum(len(v) for v in by_class.values())
        if not total_images:
            raise FileNotFoundError(
                f"No cropped classification images found in {lay.classify_dir}\n"
                "Run 'COCO to YOLO' in Classification mode before splitting."
            )

        total = train_ratio + val_ratio + test_ratio
        if total <= 0:
            train_ratio, val_ratio, test_ratio, total = 0.70, 0.20, 0.10, 1.0
        r_train, r_val = train_ratio / total, val_ratio / total

        rnd = random.Random(seed)
        counts = {"train": 0, "val": 0, "test": 0}
        per_class: dict[str, dict[str, int]] = {}
        processed = 0

        # Ensure destination split root dirs exist for train/val (and test if needed)
        for cls_name in sorted(by_class):
            imgs = sorted(by_class[cls_name], key=lambda p: p.name)
            rnd.shuffle(imgs)
            n = len(imgs)
            n_train = int(n * r_train)
            n_val = int(n * r_val)
            if r_val > 0 and n_val == 0 and n >= 2:
                n_val = 1
                if n_train > 1:
                    n_train -= 1
            if n_train == 0 and n >= 1:
                n_train = 1
                if n_val > 1:
                    n_val -= 1
            n_test = max(0, n - n_train - n_val)

            per_class[cls_name] = {"train": n_train, "val": n_val, "test": n_test}
            for i, src_img in enumerate(imgs):
                s = "train" if i < n_train else ("val" if i < n_train + n_val else "test")
                counts[s] += 1
                processed += 1
                if progress_callback and (processed % 25 == 0 or processed == total_images):
                    progress_callback(processed, total_images, f"Splitting {cls_name} into {s} ({processed}/{total_images})...")
                dst_dir = lay.classify_dir / s / cls_name
                dst_dir.mkdir(parents=True, exist_ok=True)
                dst_img = dst_dir / src_img.name
                if src_img != dst_img:
                    if dst_img.exists():
                        dst_img.unlink()
                    shutil.move(str(src_img), str(dst_img))

        # Remove empty directories left behind (e.g. classify/all or empty test/ folders)
        for sub in ("all",) + SPLITS:
            base = lay.classify_dir / sub
            if not base.is_dir():
                continue
            for d in list(base.iterdir()):
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
            if not any(base.iterdir()):
                base.rmdir()

        return {
            "mode": "classify",
            "total_images": total_images,
            "train_count": counts["train"],
            "val_count": counts["val"],
            "test_count": counts["test"],
            "classes": sorted(by_class.keys()),
            "num_classes": len(by_class),
            "per_class": per_class,
            "classify_dir": lay.classify_dir,
            "dataset_dir": Path(dataset_dir),
        }