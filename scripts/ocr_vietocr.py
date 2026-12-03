"""OCR keyframe, ghi shard `ocr.jsonl` để `ir import-caption-ocr` đọc.

VietOCR chỉ là **recognizer** (đọc một dòng chữ đã crop), nên script ghép:

    RapidOCR (DBNet detector, ONNX, CPU) -> crop từng vùng chữ -> recognizer

Ghi ra đúng format shard dùng chung cho mọi nguồn OCR:

    <output>/shards/<video_id>/ocr.jsonl
    <output>/shards/<video_id>/manifest.json

Mỗi dòng ocr.jsonl:

    {"kf_uid":1,"video_id":"L01_V001","generation":0,"shot_idx":0,"kf_idx":0,
     "ts_ms":2640,"ocr":"HTV\\n06:30:20","parsed":true}

Ví dụ:
    uv run --group ocr python scripts/ocr_vietocr.py --limit 2 --verbose
    uv run --group ocr python scripts/ocr_vietocr.py --workers 10 --every-n 2
    uv run --group ocr python scripts/ocr_vietocr.py --only-first-per-shot
    uv run --group ocr python scripts/ocr_vietocr.py --recognizer rapidocr

Ghi chú thực nghiệm (đo trên keyframe AIC2024 796x448):

- Phần lớn chữ trên sóng là **chữ trắng trên nền màu đậm**. VietOCR được train chủ yếu
  với chữ tối trên nền sáng nên đọc thẳng bị sai nặng (HTV -> HTMS, TINCHINH ->
  STINCHING). Đảo màu + upscale giúp rõ rệt: đo 183 box, invert thắng 140 box.
  Script chạy **cả hai biến thể** và lấy confidence cao hơn.
- Detector đọc logo/tên chương trình tốt hơn VietOCR trên nội dung này. Vì vậy
  `--recognizer rapidocr` (nhanh hơn ~3x) và `--recognizer both` đều có sẵn; nếu
  recognizer không tự tin, script fallback về text của detector.
- Chi phí đo được trên 1 process CPU: detect ~400-500 ms, recognize ~300-800 ms/keyframe.

Resume theo từng video; shard dở được cắt về dòng hợp lệ cuối.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ir.config import load_config  # noqa: E402
from ir.store.db import connect  # noqa: E402

logger = logging.getLogger("ocr_vietocr")

SHARD_VERSION = 1
MANIFEST_NAME = "manifest.json"


@dataclass(frozen=True)
class OcrSettings:
    output: Path
    recognizer: str = "vietocr"
    device: str = "cpu"
    model_name: str = "vgg_seq2seq"
    weights: str | None = None
    min_det_score: float = 0.4
    min_rec_score: float = 0.35
    min_box_height: int = 8
    max_lines: int = 40
    max_ocr_chars: int = 2000
    crop_pad: int = 4
    crop_height: int = 40
    only_first_per_shot: bool = False
    every_n: int = 1
    resume: bool = True
    save_crops: bool = False


@dataclass
class ShardResult:
    video_id: str
    keyframes: int = 0
    nonempty: int = 0
    empty: int = 0
    skipped: bool = False
    seconds: float = 0.0
    error: str | None = None
    samples: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Box:
    y0: float
    x0: float
    x1: float
    y1: float
    text: str
    score: float


def clean_ocr(text: str, max_chars: int = 2000) -> str:
    """Gộp khoảng trắng, bỏ dòng rỗng/trùng, cắt độ dài."""
    lines: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        key = line.casefold()
        if key in seen:
            continue
        seen.add(key)
        lines.append(line)
    return "\n".join(lines).strip()[:max_chars]


def _plan_hash(settings: OcrSettings, uids: list[int]) -> str:
    payload = "|".join(
        [
            "ocr-shard-v1",
            settings.recognizer,
            settings.model_name,
            str(settings.weights or ""),
            str(settings.min_det_score),
            str(settings.min_rec_score),
            str(settings.min_box_height),
            str(settings.max_lines),
            str(settings.max_ocr_chars),
            str(settings.crop_pad),
            str(settings.crop_height),
            ",".join(map(str, uids)),
        ]
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


# ---------------------------------------------------------------------------
# Engines: khởi tạo một lần trong mỗi process
# ---------------------------------------------------------------------------


class _Engines:
    def __init__(self) -> None:
        self._detector: Any = None
        self._vietocr: Any = None
        self._settings: OcrSettings | None = None

    def load(self, settings: OcrSettings) -> None:
        if self._settings == settings and self._detector is not None:
            return
        self._settings = settings

        from rapidocr_onnxruntime import RapidOCR

        self._detector = RapidOCR()

        if settings.recognizer in {"vietocr", "both"}:
            from vietocr.tool.config import Cfg
            from vietocr.tool.predictor import Predictor

            config = Cfg.load_config_from_name(settings.model_name)
            config["device"] = settings.device
            config["cnn"]["pretrained"] = False
            if settings.weights:
                config["weights"] = settings.weights
            self._vietocr = Predictor(config)

    def detect(self, image: np.ndarray) -> list[Box]:
        settings = self._settings
        assert settings is not None

        result, _ = self._detector(image)
        boxes: list[Box] = []
        for item in result or []:
            points, text, score = item[0], str(item[1]), float(item[2])
            if score < settings.min_det_score:
                continue
            arr = np.asarray(points, dtype=float)
            y0, y1 = float(arr[:, 1].min()), float(arr[:, 1].max())
            if y1 - y0 < settings.min_box_height:
                continue
            boxes.append(
                Box(
                    y0=y0,
                    y1=y1,
                    x0=float(arr[:, 0].min()),
                    x1=float(arr[:, 0].max()),
                    text=text,
                    score=score,
                )
            )

        boxes.sort(key=lambda box: (round(box.y0 / 12.0), box.x0))
        return boxes[: settings.max_lines]

    def _prepare(self, crop: Any, invert: bool) -> Any:
        from PIL import Image, ImageOps

        settings = self._settings
        assert settings is not None

        image = crop.convert("L")
        if invert:
            image = ImageOps.invert(image)
        image = image.convert("RGB")
        if image.height < settings.crop_height:
            scale = settings.crop_height / image.height
            image = image.resize(
                (max(1, int(image.width * scale)), settings.crop_height), Image.BICUBIC
            )
        fill = "black" if invert else "white"
        return ImageOps.expand(image, border=settings.crop_pad, fill=fill)

    def recognize(
        self, crops: list[Any], fallbacks: list[str], det_scores: list[float]
    ) -> list[str]:
        """Chọn kết quả tốt nhất giữa detector, VietOCR (raw/invert), RapidOCR rec.

        Text của detector cũng là một candidate: trên graphic (logo, tên chương
        trình) detector thường đúng hơn recognizer, và bị recognizer ghi đè nếu chỉ
        so sánh giữa các recognizer.
        """
        settings = self._settings
        assert settings is not None

        candidates: list[list[tuple[str, float]]] = [[] for _ in crops]
        for index, text in enumerate(fallbacks):
            candidates[index].append((text, det_scores[index]))

        if settings.recognizer in {"vietocr", "both"}:
            prepared = [self._prepare(crop, False) for crop in crops]
            prepared += [self._prepare(crop, True) for crop in crops]
            texts, probabilities = self._vietocr.predict_batch(prepared, return_prob=True)
            count = len(crops)
            for index in range(count):
                candidates[index].append((texts[index], float(probabilities[index])))
                candidates[index].append(
                    (texts[count + index], float(probabilities[count + index]))
                )

        if settings.recognizer in {"rapidocr", "both"}:
            images = [np.asarray(self._prepare(crop, True)) for crop in crops]
            results, _ = self._detector.text_rec(images)
            for index, (text, score) in enumerate(results):
                candidates[index].append((str(text), float(score)))

        output: list[str] = []
        for index in range(len(crops)):
            options = [
                (text.strip(), score) for text, score in candidates[index] if text.strip()
            ]
            if not options:
                output.append(fallbacks[index])
                continue
            text, score = max(options, key=lambda option: option[1])
            if score < settings.min_rec_score:
                text = text or fallbacks[index]
            output.append(text or fallbacks[index])
        return output

    def read(self, image: np.ndarray) -> tuple[list[Box], str]:
        from PIL import Image

        settings = self._settings
        assert settings is not None

        boxes = self.detect(image)
        if not boxes:
            return [], ""

        height, width = image.shape[:2]
        crops: list[Any] = []
        fallbacks: list[str] = []
        det_scores: list[float] = []
        for box in boxes:
            x0 = int(max(0, box.x0))
            y0 = int(max(0, box.y0))
            x1 = int(min(width - 1, box.x1)) + 1
            y1 = int(min(height - 1, box.y1)) + 1
            if x1 <= x0 or y1 <= y0:
                crops.append(None)
                fallbacks.append(box.text)
                det_scores.append(box.score)
                continue
            crops.append(Image.fromarray(image[y0:y1, x0:x1]))
            fallbacks.append(box.text)
            det_scores.append(box.score)

        valid = [index for index, crop in enumerate(crops) if crop is not None]
        recognized: dict[int, str] = {}
        if valid:
            results = self.recognize(
                [crops[index] for index in valid],
                [fallbacks[index] for index in valid],
                [det_scores[index] for index in valid],
            )
            for offset, index in enumerate(valid):
                recognized[index] = results[offset]

        lines = [recognized.get(index, fallbacks[index]) for index in range(len(boxes))]
        return boxes, clean_ocr("\n".join(lines), settings.max_ocr_chars)


_engines = _Engines()


# ---------------------------------------------------------------------------
# Per-video work
# ---------------------------------------------------------------------------


def select_rows(rows: list[dict[str, Any]], settings: OcrSettings) -> list[dict[str, Any]]:
    chosen = rows
    if settings.only_first_per_shot:
        seen: set[tuple[int, int]] = set()
        picked = []
        for row in chosen:
            key = (int(row["generation"]), int(row["shot_idx"]))
            if key in seen:
                continue
            seen.add(key)
            picked.append(row)
        chosen = picked
    if settings.every_n > 1:
        chosen = chosen[:: settings.every_n]
    return chosen


def _shard_dir(output: Path, video_id: str) -> Path:
    return output / "shards" / video_id


def _record(row: dict[str, Any], text: str, note: str | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "kf_uid": int(row["kf_uid"]),
        "video_id": str(row["video_id"]),
        "generation": int(row.get("generation", 0)),
        "shot_idx": int(row["shot_idx"]),
        "kf_idx": int(row["kf_idx"]),
        "ts_ms": int(row["ts_ms"]),
        "ocr": text,
        "parsed": True,
    }
    if note:
        record["note"] = note
    return record


def _resume_state(
    directory: Path, settings: OcrSettings, rows: list[dict[str, Any]]
) -> tuple[bool, int, dict[str, int]]:
    """(đã xong, số dòng hợp lệ, counts). Cắt shard dở về dòng hợp lệ cuối."""
    records_path = directory / "ocr.jsonl"
    plan_path = directory / "plan.json"
    counts = {"ocr_nonempty": 0, "ocr_empty": 0}
    if not (records_path.is_file() and plan_path.is_file()):
        return False, 0, counts

    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, 0, counts

    uids = [int(row["kf_uid"]) for row in rows]
    if plan.get("plan_hash") != _plan_hash(settings, uids):
        return False, 0, counts
    if int(plan.get("count", -1)) != len(uids):
        return False, 0, counts

    lines = records_path.read_text(encoding="utf-8").splitlines()
    valid: list[str] = []
    for index, line in enumerate(lines):
        if index >= len(uids):
            break
        try:
            record = json.loads(line)
        except ValueError:
            break
        if int(record.get("kf_uid", -1)) != uids[index]:
            break
        valid.append(line)
        if (record.get("ocr") or "").strip():
            counts["ocr_nonempty"] += 1
        else:
            counts["ocr_empty"] += 1

    if len(valid) != len(lines):
        records_path.write_text("\n".join(valid) + ("\n" if valid else ""), encoding="utf-8")
    return len(valid) == len(uids), len(valid), counts


def process_video(payload: dict[str, Any], settings: OcrSettings) -> ShardResult:
    from PIL import Image

    video_id = str(payload["video_id"])
    rows = select_rows(payload["rows"], settings)
    directory = _shard_dir(settings.output, video_id)
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / MANIFEST_NAME

    result = ShardResult(video_id=video_id, keyframes=len(rows))
    started = time.perf_counter()

    done = False
    rows_done = 0
    counts = {"ocr_nonempty": 0, "ocr_empty": 0}
    if settings.resume:
        done, rows_done, counts = _resume_state(directory, settings, rows)
    if done:
        result.skipped = True
        result.nonempty = counts["ocr_nonempty"]
        result.empty = counts["ocr_empty"]
        result.seconds = time.perf_counter() - started
        return result

    manifest_path.unlink(missing_ok=True)
    records_path = directory / "ocr.jsonl"
    if rows_done == 0:
        records_path.write_text("", encoding="utf-8")
        counts = {"ocr_nonempty": 0, "ocr_empty": 0}

    _write_json(
        directory / "plan.json",
        {
            "video_id": video_id,
            "kind": "ocr",
            "recognizer": settings.recognizer,
            "model": settings.model_name,
            "weights": settings.weights,
            "min_det_score": settings.min_det_score,
            "min_rec_score": settings.min_rec_score,
            "crop_pad": settings.crop_pad,
            "crop_height": settings.crop_height,
            "only_first_per_shot": settings.only_first_per_shot,
            "every_n": settings.every_n,
            "count": len(rows),
            "plan_hash": _plan_hash(settings, [int(row["kf_uid"]) for row in rows]),
        },
    )

    _engines.load(settings)
    keyframes_dir = Path(payload["keyframes_dir"])

    try:
        with records_path.open("a", encoding="utf-8") as handle:
            for row in rows[rows_done:]:
                image_path = keyframes_dir.parent / str(row["path"])
                try:
                    with Image.open(image_path) as image:
                        array = np.asarray(image.convert("RGB"))
                except OSError as exc:
                    logger.warning("%s: không đọc được %s (%s)", video_id, image_path, exc)
                    handle.write(
                        json.dumps(
                            _record(row, "", note=f"image_error: {exc}"), ensure_ascii=False
                        )
                        + "\n"
                    )
                    counts["ocr_empty"] += 1
                    continue

                boxes, text = _engines.read(array)
                if settings.save_crops and boxes:
                    crop_dir = directory / "crops" / str(int(row["kf_uid"]))
                    crop_dir.mkdir(parents=True, exist_ok=True)
                    height, width = array.shape[:2]
                    for index, box in enumerate(boxes):
                        x0, y0 = int(max(0, box.x0)), int(max(0, box.y0))
                        x1, y1 = int(min(width, box.x1)), int(min(height, box.y1))
                        if x1 > x0 and y1 > y0:
                            Image.fromarray(array[y0:y1, x0:x1]).save(
                                crop_dir / f"{index:02d}.png"
                            )

                handle.write(json.dumps(_record(row, text), ensure_ascii=False) + "\n")
                if text:
                    counts["ocr_nonempty"] += 1
                    if len(result.samples) < 5:
                        result.samples.append(
                            {
                                "kf_uid": int(row["kf_uid"]),
                                "ts_ms": int(row["ts_ms"]),
                                "ocr": text,
                            }
                        )
                else:
                    counts["ocr_empty"] += 1
            handle.flush()
    except Exception as exc:  # noqa: BLE001 - lỗi một video không dừng cả batch
        logger.exception("%s: lỗi OCR", video_id)
        result.error = f"{type(exc).__name__}: {exc}"
        result.nonempty = counts["ocr_nonempty"]
        result.empty = counts["ocr_empty"]
        result.seconds = time.perf_counter() - started
        return result

    result.nonempty = counts["ocr_nonempty"]
    result.empty = counts["ocr_empty"]
    result.seconds = time.perf_counter() - started

    _write_json(
        manifest_path,
        {
            "version": SHARD_VERSION,
            "kind": "ocr",
            "video_id": video_id,
            "created_at": datetime.now(UTC).isoformat(),
            "recognizer": settings.recognizer,
            "model": settings.model_name,
            "weights": settings.weights,
            "min_det_score": settings.min_det_score,
            "min_rec_score": settings.min_rec_score,
            "crop_pad": settings.crop_pad,
            "crop_height": settings.crop_height,
            "only_first_per_shot": settings.only_first_per_shot,
            "every_n": settings.every_n,
            "count": len(rows),
            "ocr_nonempty": counts["ocr_nonempty"],
            "ocr_empty": counts["ocr_empty"],
            "files": {"ocr": "ocr.jsonl"},
        },
    )
    return result


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------


def load_rows(cfg, videos: list[str] | None, offset: int, limit: int) -> list[dict[str, Any]]:
    columns = "kf_uid, video_id, generation, shot_idx, kf_idx, ts_ms, path"
    with closing(connect(cfg.db_path)) as conn:
        if videos:
            placeholders = ",".join("?" for _ in videos)
            rows = conn.execute(
                f"""SELECT {columns} FROM keyframes WHERE video_id IN ({placeholders})
                ORDER BY video_id, generation, shot_idx, kf_idx""",
                videos,
            ).fetchall()
            return [{key: row[key] for key in row.keys()} for row in rows]

        video_ids = [
            str(row["video_id"])
            for row in conn.execute("SELECT DISTINCT video_id FROM keyframes ORDER BY video_id")
        ]
        chosen = video_ids[offset : offset + limit] if limit > 0 else video_ids[offset:]
        if not chosen:
            return []
        placeholders = ",".join("?" for _ in chosen)
        rows = conn.execute(
            f"""SELECT {columns} FROM keyframes WHERE video_id IN ({placeholders})
            ORDER BY video_id, generation, shot_idx, kf_idx""",
            sorted(chosen),
        ).fetchall()
    return [{key: row[key] for key in row.keys()} for row in rows]


def _report(
    result: ShardResult,
    position: int,
    total: int,
    started: float,
    done_keyframes: int,
    planned: int,
) -> None:
    if result.error:
        logger.error("[%d/%d] %s: LỖI %s", position, total, result.video_id, result.error)
        return
    if result.skipped:
        logger.info(
            "[%d/%d] %s: bỏ qua (%d keyframe đã xong)",
            position,
            total,
            result.video_id,
            result.keyframes,
        )
        return

    elapsed = time.perf_counter() - started
    processed = done_keyframes + result.keyframes
    rate = processed / elapsed if elapsed else 0.0
    eta = (planned - processed) / rate / 60 if rate and planned > processed else 0.0
    logger.info(
        "[%d/%d] %s: %d keyframe (%d có chữ, %d rỗng) trong %.1fs | %.2f kf/s | ETA %.0f min",
        position,
        total,
        result.video_id,
        result.keyframes,
        result.nonempty,
        result.empty,
        result.seconds,
        rate,
        eta,
    )
    for sample in result.samples[:2]:
        logger.info(
            "    %s @ %dms: %s",
            sample["kf_uid"],
            sample["ts_ms"],
            sample["ocr"].splitlines()[0][:100],
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OCR keyframe (RapidOCR detect + recognizer) -> shard ocr.jsonl"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("state/ocr_vietocr"),
        help="Thư mục shard (mặc định: state/ocr_vietocr)",
    )
    parser.add_argument("--video", action="append", dest="videos", help="Chỉ OCR video này")
    parser.add_argument("--offset", type=int, default=0, help="Bỏ qua N video đầu")
    parser.add_argument("--limit", type=int, default=0, help="Chỉ OCR N video (0 = tất cả)")
    parser.add_argument("--every-n", type=int, default=1, help="Lấy mẫu mỗi N keyframe")
    parser.add_argument(
        "--only-first-per-shot", action="store_true", help="Chỉ OCR keyframe đầu mỗi shot"
    )
    parser.add_argument(
        "--workers", type=int, default=max(1, (os.cpu_count() or 4) // 2), help="Số process"
    )
    parser.add_argument(
        "--recognizer",
        default="vietocr",
        choices=["vietocr", "rapidocr", "both"],
        help="vietocr | rapidocr (nhanh hơn, tốt hơn cho graphic) | both",
    )
    parser.add_argument("--device", default="cpu", help="cpu hoặc cuda:0")
    parser.add_argument("--model", default="vgg_seq2seq", help="vgg_seq2seq | vgg_transformer")
    parser.add_argument("--weights", default=None, help="Đường dẫn weights .pth (tuỳ chọn)")
    parser.add_argument("--min-det-score", type=float, default=0.4)
    parser.add_argument("--min-rec-score", type=float, default=0.35)
    parser.add_argument("--crop-pad", type=int, default=4, help="Padding quanh crop")
    parser.add_argument("--crop-height", type=int, default=40, help="Chiều cao crop sau upscale")
    parser.add_argument("--max-lines", type=int, default=40, help="Số vùng chữ tối đa/keyframe")
    parser.add_argument("--save-crops", action="store_true", help="Lưu ảnh crop để soi")
    parser.add_argument("--no-resume", action="store_true", help="Không bỏ qua shard đã xong")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    needed = ["rapidocr_onnxruntime", "PIL"]
    if args.recognizer in {"vietocr", "both"}:
        needed += ["vietocr", "torch", "torchvision"]
    for module in needed:
        try:
            __import__(module)
        except ImportError:
            logger.error(
                "Thiếu %s. Cài: uv sync --group ocr (hoặc uv pip install vietocr "
                "rapidocr-onnxruntime torch torchvision)",
                module,
            )
            return 1

    cfg = load_config()
    if not cfg.keyframes_dir.is_dir():
        logger.error("Không thấy keyframes: %s", cfg.keyframes_dir)
        return 1

    rows = load_rows(cfg, args.videos, args.offset, args.limit)
    if not rows:
        logger.error("Không có keyframe nào khớp lựa chọn")
        return 1

    settings = OcrSettings(
        output=args.output,
        recognizer=args.recognizer,
        device=args.device,
        model_name=args.model,
        weights=args.weights,
        min_det_score=args.min_det_score,
        min_rec_score=args.min_rec_score,
        crop_pad=args.crop_pad,
        crop_height=args.crop_height,
        max_lines=args.max_lines,
        only_first_per_shot=args.only_first_per_shot,
        every_n=max(1, args.every_n),
        resume=not args.no_resume,
        save_crops=args.save_crops,
    )
    settings.output.mkdir(parents=True, exist_ok=True)

    by_video: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_video.setdefault(str(row["video_id"]), []).append(row)

    payloads = [
        {"video_id": video_id, "rows": items, "keyframes_dir": str(cfg.keyframes_dir)}
        for video_id, items in sorted(by_video.items())
    ]
    planned = sum(len(select_rows(item["rows"], settings)) for item in payloads)

    logger.info(
        "videos=%d keyframes=%d workers=%d recognizer=%s model=%s -> %s",
        len(payloads),
        planned,
        args.workers,
        settings.recognizer,
        settings.model_name,
        settings.output,
    )

    started = time.perf_counter()
    done_keyframes = 0
    failures: list[ShardResult] = []
    totals = {"ocr_nonempty": 0, "ocr_empty": 0, "skipped": 0}

    def consume(result: ShardResult, position: int) -> None:
        nonlocal done_keyframes
        _report(result, position, len(payloads), started, done_keyframes, planned)
        done_keyframes += result.keyframes
        totals["ocr_nonempty"] += result.nonempty
        totals["ocr_empty"] += result.empty
        totals["skipped"] += int(result.skipped)
        if result.error:
            failures.append(result)

    if args.workers <= 1:
        for position, payload in enumerate(payloads, start=1):
            consume(process_video(payload, settings), position)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(process_video, item, settings): item for item in payloads}
            for position, future in enumerate(as_completed(futures), start=1):
                payload = futures[future]
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("%s: worker lỗi", payload["video_id"])
                    result = ShardResult(
                        video_id=str(payload["video_id"]),
                        keyframes=len(select_rows(payload["rows"], settings)),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                consume(result, position)

    elapsed = time.perf_counter() - started
    ratio = totals["ocr_nonempty"] / done_keyframes if done_keyframes else 0.0
    logger.info(
        "xong: %d keyframe trong %.1fs (%.2f kf/s) | có chữ %d (%.1f%%) | rỗng %d | bỏ qua %d video",
        done_keyframes,
        elapsed,
        done_keyframes / elapsed if elapsed else 0.0,
        totals["ocr_nonempty"],
        ratio * 100,
        totals["ocr_empty"],
        totals["skipped"],
    )
    if failures:
        logger.warning("%d video lỗi:", len(failures))
        for item in failures:
            logger.warning("  %s: %s", item.video_id, item.error)
        return 1

    logger.info("Import vào SQLite: uv run ir import-caption-ocr %s", settings.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
