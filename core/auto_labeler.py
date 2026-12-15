"""
Auto-Labeler Engine for Pre-annotating Images using Local YOLO Models.
Generates standard COCO 1.0 JSON annotations and integrates with CVAT.
"""

import os
import json
import time
from pathlib import Path
from datetime import datetime
import typing
import cv2
import numpy as np
from PIL import Image
from ultralytics import YOLO, SAM

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

SAM_MODELS = [
    {
        "id": "sam2.1_l.pt",
        "name": "SAM 2.1 Large (sam2.1_l.pt) — Sharpest / คมที่สุด",
        "desc": "Highest boundary precision (~449 MB, auto-downloads to models/ if missing)",
    },
    {
        "id": "sam2.1_b.pt",
        "name": "SAM 2.1 Base (sam2.1_b.pt) — Balanced",
        "desc": "High precision with faster inference (~162 MB)",
    },
    {
        "id": "sam2.1_s.pt",
        "name": "SAM 2.1 Small (sam2.1_s.pt) — Fast",
        "desc": "Good precision, fast speed (~92 MB)",
    },
    {
        "id": "sam2.1_t.pt",
        "name": "SAM 2.1 Tiny (sam2.1_t.pt) — Fastest",
        "desc": "Lightweight & fastest (~78 MB)",
    },
    {
        "id": "sam_l.pt",
        "name": "SAM 1 Large ViT-L (sam_l.pt)",
        "desc": "Original SAM ViT-L (~1.25 GB)",
    },
]


def is_sam_weight(path: Path) -> bool:
    """Returns True if the weight filename belongs to a SAM / FastSAM / MobileSAM model."""
    stem = path.stem.lower()
    return (
        stem.startswith("sam")
        or stem.startswith("mobile_sam")
        or stem.startswith("fastsam")
    )


def scan_local_models(app_dir: Path) -> list[dict]:
    """
    Scans project directory for available YOLO .pt weights.
    Looks in root, models/ directory, and runs/ experiment directories.
    """
    found = []
    seen_paths = set()

    def add_weight(p: Path, category: str):
        p_resolved = p.resolve()
        if p_resolved in seen_paths or not p.is_file() or p.suffix.lower() != ".pt":
            return
        if is_sam_weight(p):
            return
        seen_paths.add(p_resolved)
        try:
            sz_mb = round(p.stat().st_size / (1024 * 1024), 1)
        except OSError:
            sz_mb = 0.0

        try:
            rel = str(p.relative_to(app_dir))
        except ValueError:
            rel = p.name

        found.append({
            "path": p_resolved,
            "name": p.name,
            "category": category,
            "display": f"{p.name} [{category}] ({sz_mb} MB)",
            "size_mb": sz_mb,
            "rel_path": rel,
        })

    # 1. Project root
    for item in app_dir.glob("*.pt"):
        add_weight(item, "Root")

    # 2. models/ directory
    models_dir = app_dir / "models"
    if models_dir.exists():
        for item in models_dir.glob("*.pt"):
            add_weight(item, "Models")

    # 3. runs/ weights
    runs_dir = app_dir / "runs"
    if runs_dir.exists():
        for item in runs_dir.rglob("*.pt"):
            add_weight(item, "Runs")

    return found


def inspect_model_metadata(model_path: Path) -> dict:
    """Loads a YOLO model and returns metadata including task type and class list."""
    try:
        model = YOLO(str(model_path))
        task = getattr(model, "task", "detect")
        names = getattr(model, "names", {})
        if isinstance(names, list):
            names = {i: n for i, n in enumerate(names)}
        elif not isinstance(names, dict):
            names = {}

        return {
            "status": "success",
            "task": task,
            "names": names,
            "num_classes": len(names),
            "classes_list": [names[k] for k in sorted(names.keys())],
        }
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
            "task": "unknown",
            "names": {},
            "num_classes": 0,
            "classes_list": [],
        }


class AutoLabelEngine:
    """
    Performs batch inference on images using local YOLO models
    (with optional SAM 2.1 mask refinement) and creates standardized COCO 1.0 dataset JSON files.
    """

    def __init__(self):
        self.stop_requested: bool = False
        self._cached_model = None
        self._cached_model_path = None
        self._cached_sam_model = None
        self._cached_sam_path = None

    def stop(self):
        """Signals active inference loop to abort gracefully."""
        self.stop_requested = True

    def get_model(self, model_path: Path | str) -> YOLO:
        p_str = str(model_path)
        if self._cached_model is not None and self._cached_model_path == p_str:
            return self._cached_model
        model = YOLO(p_str)
        self._cached_model = model
        self._cached_model_path = p_str
        return model

    def get_sam_model(
        self,
        sam_model_path: str | Path = "sam2.1_l.pt",
        models_dir: typing.Optional[Path] = None,
    ) -> SAM:
        """Loads and caches a SAM model, downloading known Ultralytics weights to models_dir if needed."""
        raw_str = str(sam_model_path).strip()
        candidate = Path(raw_str)

        if candidate.is_file():
            resolved = str(candidate.resolve())
        elif models_dir is not None and not candidate.is_absolute() and len(candidate.parts) == 1:
            models_dir.mkdir(parents=True, exist_ok=True)
            resolved = str((models_dir / candidate.name).resolve())
        else:
            resolved = raw_str

        if self._cached_sam_model is not None and self._cached_sam_path == resolved:
            return self._cached_sam_model

        sam = SAM(resolved)
        self._cached_sam_model = sam
        self._cached_sam_path = resolved
        return sam

    @staticmethod
    def _extract_sam_masks_and_polygons(
        sam_res,
        img_w: int,
        img_h: int,
    ) -> dict[int, dict]:
        """
        Extracts pixel-accurate COCO polygons and areas from a SAM Results object.
        Returns a mapping: prompt_box_idx -> {"segmentation": [[...]], "area": float, "mask": np.ndarray}.
        """
        extracted: dict[int, dict] = {}
        if sam_res is None or sam_res.masks is None or len(sam_res.masks) == 0:
            return extracted

        masks_data = sam_res.masks.data.cpu().numpy()
        # SAM Predictor stores the original prompt index in boxes.cls
        prompt_indices = None
        if sam_res.boxes is not None and len(sam_res.boxes) == len(masks_data):
            prompt_indices = sam_res.boxes.cls.cpu().numpy().astype(int)

        for m_idx, mask_arr in enumerate(masks_data):
            box_idx = int(prompt_indices[m_idx]) if prompt_indices is not None else m_idx
            mask_u8 = (mask_arr > 0.5).astype(np.uint8)
            if mask_u8.shape[0] != img_h or mask_u8.shape[1] != img_w:
                mask_u8 = cv2.resize(mask_u8, (img_w, img_h), interpolation=cv2.INTER_NEAREST)

            contours, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            polygons = []
            best_poly = None
            best_area = 0.0

            for cnt in contours:
                if len(cnt) < 3:
                    continue
                cnt_area = float(cv2.contourArea(cnt))
                pts = cnt.reshape(-1, 2).astype(float)
                pts[:, 0] = np.clip(pts[:, 0], 0.0, float(img_w))
                pts[:, 1] = np.clip(pts[:, 1], 0.0, float(img_h))
                flat = [round(float(v), 2) for v in pts.flatten().tolist()]
                if cnt_area > best_area:
                    best_area = cnt_area
                    best_poly = flat
                if cnt_area >= 4.0:
                    polygons.append(flat)

            if not polygons and best_poly is not None:
                polygons = [best_poly]

            if polygons:
                mask_area = float(np.count_nonzero(mask_u8))
                extracted[box_idx] = {
                    "segmentation": polygons,
                    "area": mask_area if mask_area > 0 else best_area,
                    "mask": mask_u8,
                }

        return extracted

    @staticmethod
    def _overlay_sam_masks(
        base_bgr: np.ndarray,
        sam_extracted: dict[int, dict],
    ) -> np.ndarray:
        """Draws crisp semi-transparent SAM masks and contour outlines onto the preview image."""
        if not sam_extracted:
            return base_bgr

        overlay = base_bgr.copy()
        palette = [
            (72, 199, 142),
            (255, 168, 64),
            (114, 159, 255),
            (236, 112, 196),
            (86, 214, 214),
            (138, 226, 52),
        ]

        for idx, info in sam_extracted.items():
            mask_u8 = info.get("mask")
            if mask_u8 is None:
                continue
            color = palette[idx % len(palette)]
            mask_bool = mask_u8.astype(bool)
            overlay[mask_bool] = (
                overlay[mask_bool].astype(np.float32) * 0.55
                + np.array(color, dtype=np.float32) * 0.45
            ).astype(np.uint8)
            contours, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(overlay, contours, -1, color, 2, lineType=cv2.LINE_AA)

        return overlay

    def run_inference_and_export_coco(
        self,
        model_path: Path,
        image_paths: list[Path],
        output_json_path: Path,
        conf: float = 0.25,
        iou: float = 0.45,
        imgsz: int = 640,
        device: str = "auto",
        progress_callback: typing.Optional[typing.Callable[[int, int, str], None]] = None,
        preview_callback: typing.Optional[typing.Callable[[np.ndarray, dict], None]] = None,
        selected_classes: typing.Optional[list[str]] = None,
        use_sam: bool = False,
        sam_model_path: typing.Optional[str | Path] = None,
        sam_models_dir: typing.Optional[Path] = None,
        sam_imgsz: int = 1024,
    ) -> dict:
        """
        Runs inference on given image files, optionally refines masks with SAM,
        formats detections into COCO 1.0 JSON, and saves instances_default.json.
        """
        self.stop_requested = False
        t_start = time.time()

        if not image_paths:
            raise ValueError("No images provided for auto-labeling.")

        if progress_callback:
            progress_callback(1, 100, f"Loading model: {model_path.name}...")

        model = self.get_model(model_path)
        names = getattr(model, "names", {})
        if isinstance(names, list):
            names = {i: n for i, n in enumerate(names)}

        sam_model = None
        sam_label = str(sam_model_path or "sam2.1_l.pt")
        if use_sam:
            if progress_callback:
                progress_callback(2, 100, f"Loading SAM model: {Path(sam_label).name} (downloading if needed)...")
            sam_model = self.get_sam_model(sam_label, models_dir=sam_models_dir)

        # Build COCO categories
        # category_id = class_idx + 1 (1-indexed for standard COCO)
        categories = []
        name_to_cat_id = {}
        for cls_idx, cls_name in sorted(names.items(), key=lambda x: int(x[0])):
            cat_id = int(cls_idx) + 1
            name_to_cat_id[cls_name] = cat_id
            categories.append({
                "id": cat_id,
                "name": str(cls_name),
                "supercategory": "",
            })

        # Selected classes filter set
        allowed_classes = set(selected_classes) if selected_classes else None

        coco_images = []
        coco_annotations = []
        ann_id_counter = 1
        sam_refined_count = 0
        class_detection_counts: dict[str, int] = {cat["name"]: 0 for cat in categories}

        total_images = len(image_paths)

        # Prepare device parameter for Ultralytics
        dev_arg = None
        if device == "cpu":
            dev_arg = "cpu"
        elif device == "cuda" or device == "gpu":
            dev_arg = 0

        for idx, img_path in enumerate(image_paths):
            if self.stop_requested:
                raise InterruptedError("Auto-labeling inference cancelled by user.")

            img_id = idx + 1
            filename = img_path.name

            # Read image dimensions
            try:
                with Image.open(img_path) as im:
                    w, h = im.size
            except Exception:
                # Fallback to OpenCV if PIL fails
                cv_img = cv2.imread(str(img_path))
                if cv_img is None:
                    continue
                h, w = cv_img.shape[:2]

            coco_images.append({
                "id": img_id,
                "file_name": filename,
                "width": int(w),
                "height": int(h),
            })

            # Run YOLO prediction
            predict_kwargs = {
                "source": str(img_path),
                "conf": conf,
                "iou": iou,
                "imgsz": imgsz,
                "verbose": False,
            }
            if dev_arg is not None:
                predict_kwargs["device"] = dev_arg

            results = model.predict(**predict_kwargs)
            res = results[0]

            image_ann_count = 0
            has_masks = res.masks is not None and len(res.masks) > 0
            sam_extracted: dict[int, dict] = {}

            if res.boxes is not None and len(res.boxes) > 0:
                xyxy_arr = res.boxes.xyxy.cpu().numpy()
                confs_arr = res.boxes.conf.cpu().numpy()
                cls_arr = res.boxes.cls.cpu().numpy().astype(int)
                masks_xy = res.masks.xy if has_masks else None

                kept_detections = []
                for b_idx, (box, box_conf, cls_idx) in enumerate(zip(xyxy_arr, confs_arr, cls_arr)):
                    cls_name = names.get(cls_idx, str(cls_idx))
                    if allowed_classes is not None and cls_name not in allowed_classes:
                        continue
                    x1, y1, x2, y2 = box
                    x1 = max(0.0, min(float(x1), float(w)))
                    y1 = max(0.0, min(float(y1), float(h)))
                    x2 = max(0.0, min(float(x2), float(w)))
                    y2 = max(0.0, min(float(y2), float(h)))
                    if x2 <= x1 or y2 <= y1:
                        continue
                    kept_detections.append((b_idx, (x1, y1, x2, y2), float(box_conf), int(cls_idx), cls_name))

                # Run SAM refinement on all kept bounding boxes for this image
                if sam_model is not None and kept_detections:
                    bboxes_for_sam = [[d[1][0], d[1][1], d[1][2], d[1][3]] for d in kept_detections]
                    sam_kwargs = {
                        "source": str(img_path),
                        "bboxes": bboxes_for_sam,
                        "conf": 0.0,
                        "imgsz": sam_imgsz,
                        "verbose": False,
                    }
                    if dev_arg is not None:
                        sam_kwargs["device"] = dev_arg
                    sam_results = sam_model.predict(**sam_kwargs)
                    if sam_results:
                        sam_extracted = self._extract_sam_masks_and_polygons(sam_results[0], int(w), int(h))

                for k_idx, (orig_b_idx, (x1, y1, x2, y2), box_conf, cls_idx, cls_name) in enumerate(kept_detections):
                    cat_id = name_to_cat_id.get(cls_name, int(cls_idx) + 1)
                    bw = max(0.0, x2 - x1)
                    bh = max(0.0, y2 - y1)
                    area = float(bw * bh)

                    # 1. Prefer SAM refined polygon if available
                    segmentation = []
                    if k_idx in sam_extracted:
                        segmentation = sam_extracted[k_idx]["segmentation"]
                        area = sam_extracted[k_idx]["area"]
                        sam_refined_count += 1
                    # 2. Otherwise use YOLO segmentation polygon if available
                    elif has_masks and masks_xy and orig_b_idx < len(masks_xy):
                        poly = masks_xy[orig_b_idx]
                        if len(poly) >= 3:
                            segmentation = [poly.flatten().tolist()]

                    # 3. Default 4-point polygon if no segmentation mask
                    if not segmentation:
                        segmentation = [[
                            float(x1), float(y1),
                            float(x1 + bw), float(y1),
                            float(x1 + bw), float(y1 + bh),
                            float(x1), float(y1 + bh),
                        ]]

                    coco_annotations.append({
                        "id": ann_id_counter,
                        "image_id": img_id,
                        "category_id": cat_id,
                        "segmentation": segmentation,
                        "area": round(area, 2),
                        "bbox": [round(float(x1), 2), round(float(y1), 2), round(bw, 2), round(bh, 2)],
                        "iscrowd": 0,
                        "score": round(float(box_conf), 4),
                    })

                    ann_id_counter += 1
                    image_ann_count += 1
                    class_detection_counts[cls_name] = class_detection_counts.get(cls_name, 0) + 1

            # Live preview callback
            if preview_callback and (idx % max(1, total_images // 50) == 0 or idx == total_images - 1):
                try:
                    annotated_bgr = res.plot(line_width=2, labels=True, conf=True)
                    if sam_extracted:
                        annotated_bgr = self._overlay_sam_masks(annotated_bgr, sam_extracted)
                    stats = {
                        "image_index": idx + 1,
                        "total_images": total_images,
                        "image_name": filename,
                        "detections": image_ann_count,
                        "total_annotations": len(coco_annotations),
                        "sam_refined": len(sam_extracted),
                    }
                    preview_callback(annotated_bgr, stats)
                except Exception:
                    pass

            if progress_callback:
                sam_note = f" + {len(sam_extracted)} SAM masks" if sam_extracted else ""
                progress_callback(
                    idx + 1,
                    total_images,
                    f"Annotating image {idx + 1}/{total_images}: {filename} ({image_ann_count} objects{sam_note})"
                )

        # Assemble COCO 1.0 JSON structure
        sam_desc = f" + SAM ({Path(sam_label).name})" if use_sam else ""
        coco_dataset = {
            "info": {
                "description": f"Auto-labeled with {model_path.name}{sam_desc} via CVAT to YOLO Studio",
                "version": "1.0",
                "year": datetime.now().year,
                "date_created": datetime.now().isoformat(),
            },
            "licenses": [],
            "images": coco_images,
            "annotations": coco_annotations,
            "categories": categories,
        }

        # Write to output_json_path
        output_json_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_json_path, "w", encoding="utf-8") as f:
            json.dump(coco_dataset, f, ensure_ascii=False, indent=2)

        elapsed = round(time.time() - t_start, 2)

        return {
            "status": "success",
            "json_path": output_json_path,
            "total_images": len(coco_images),
            "total_annotations": len(coco_annotations),
            "sam_refined_count": sam_refined_count,
            "sam_model": Path(sam_label).name if use_sam else None,
            "categories": categories,
            "class_counts": {k: v for k, v in class_detection_counts.items() if v > 0},
            "elapsed_seconds": elapsed,
        }
