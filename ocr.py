"""Receipt image variants and local Tesseract OCR selection."""
import logging, math, re, subprocess, tempfile
from pathlib import Path
from PIL import Image, ImageFilter, ImageOps
import config as cfg

# OCR TUNING GUIDE: edit this module when you want to change how receipts are
# read. prepare_ocr_variants controls image cleanup/thresholding; run_ocr controls
# Tesseract page modes and candidate ranking. records.py owns field extraction,
# and drafts.py displays the extracted value alongside the receipt evidence.
# Prepare complementary image variants because thermal receipts often have faint,
# uneven print; a thresholded copy can clarify it, while grayscale preserves detail.
def prepare_ocr_variants(image_path: Path) -> list[Path]:
    with Image.open(image_path) as source:
        # Phone photos can store rotation in EXIF metadata instead of pixel order.
        image = ImageOps.exif_transpose(source).convert("RGB")
    image = ImageOps.grayscale(image)
    width, height = image.size
    # Enlarge small photos, but cap the resulting pixel count because tall receipts
    # can consume substantial memory even when their width is modest.
    scale = min(3.0, max(1.0, 1800 / max(width, 1)))
    max_pixels = 12_000_000
    if width * height * scale * scale > max_pixels:
        scale = min(scale, math.sqrt(max_pixels / (width * height)))
    if scale > 1:
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.LANCZOS)
    # Stretch faint thermal-print contrast and remove isolated speckles before OCR.
    image = ImageOps.autocontrast(image, cutoff=1).filter(ImageFilter.MedianFilter(size=3))
    # Keep a grayscale pass as well; hard thresholding can erase faint characters.
    threshold = image.point(lambda pixel: 255 if pixel >= 165 else 0)

    variants: list[Path] = []
    try:
        for variant in (image, threshold):
            handle = tempfile.NamedTemporaryFile(prefix="fuelscribe-ocr-", suffix=".png", delete=False)
            handle.close()
            variant_path = Path(handle.name)
            variants.append(variant_path)
            variant.save(variant_path, format="PNG")
    except Exception:
        # Clean up earlier variants if creating a later image fails.
        for variant_path in variants:
            try:
                variant_path.unlink(missing_ok=True)
            except OSError:
                cfg.LOG.warning("Temporary OCR image cleanup failed")
        raise
    return variants


# Run multiple Tesseract layouts against both image variants. Prefer output that
# includes receipt-specific markers; text length is only a tie-breaker, not proof.
def run_ocr(image_path: Path) -> str:
    variants = prepare_ocr_variants(image_path)
    candidates: list[str] = []
    try:
        for variant in variants:
            # PSM 6 treats the receipt as a text block; PSM 11 handles sparse layouts.
            for page_mode in ("6", "11"):
                result = subprocess.run(
                    [
                        "tesseract", str(variant), "stdout", "-l", cfg.OCR_LANGUAGE,
                        "--psm", page_mode, "-c", "preserve_interword_spaces=1",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode == 0 and result.stdout.strip():
                    candidates.append(result.stdout.strip())
    finally:
        for variant in variants:
            try:
                variant.unlink()
            except OSError:
                cfg.LOG.warning("Temporary OCR image cleanup failed")

    if not candidates:
        raise RuntimeError("Local OCR could not read the image")

    def score(text: str) -> tuple[int, int]:
        lowered = text.lower()
        # These markers correlate with the fields the receipt parser can extract.
        # They rank OCR passes only; the user still reviews every value and source.
        field_hits = sum((
            bool(re.search(r"\b(?:gal|gallons?)\b", lowered)),
            bool(re.search(r"\btotal\b", lowered)),
            bool(re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", text)),
            bool(re.search(r"\$\s*\d", text)),
        ))
        return field_hits, len(text)

    return max(candidates, key=score)

