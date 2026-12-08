"""OCR utilities for reading damage percentages from SSBU frames."""

import logging
import multiprocessing as mp
import re

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# Lazy load PaddleOCR to avoid slow import on startup
_ocr_instance = None

# Default number of OCR workers for parallel processing
DEFAULT_OCR_WORKERS = min(4, mp.cpu_count())


def get_ocr():
    """Get or create the PaddleOCR instance (lazy loading)."""
    global _ocr_instance
    if _ocr_instance is None:
        from paddleocr import PaddleOCR

        # Use English model with document preprocessor disabled
        # to avoid unwanted rotation of game UI elements
        _ocr_instance = PaddleOCR(
            lang="en",
            # The model version every test and benchmark result was measured with.
            ocr_version="PP-OCRv5",
            # oneDNN (Intel CPU acceleration, on by default) makes every OCR call
            # fail on Linux x86 with paddlepaddle 3.3: "ConvertPirAttribute2Runtime
            # Attribute not support". Apple Silicon never uses it, so this is a no-op there.
            enable_mkldnn=False,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )
    return _ocr_instance


# The recognition model the OCR pipeline above uses, loaded a second time to
# read a whole crop without text detection (read_whole_crop).
_RECOGNITION_MODEL = "en_PP-OCRv5_mobile_rec"
_recognizer_instance = None


def get_recognizer():
    """Get or create the recognition-only model (lazy loading)."""
    global _recognizer_instance
    if _recognizer_instance is None:
        from paddleocr import TextRecognition

        _recognizer_instance = TextRecognition(model_name=_RECOGNITION_MODEL, enable_mkldnn=False)
    return _recognizer_instance


def _init_ocr_worker():
    """Initialize OCR instance in worker process."""
    global _ocr_instance
    from paddleocr import PaddleOCR

    _ocr_instance = PaddleOCR(
        lang="en",
        # The model version every test and benchmark result was measured with.
        ocr_version="PP-OCRv5",
        # oneDNN (Intel CPU acceleration, on by default) makes every OCR call
        # fail on Linux x86 with paddlepaddle 3.3: "ConvertPirAttribute2Runtime
        # Attribute not support". Apple Silicon never uses it, so this is a no-op there.
        enable_mkldnn=False,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
    )


def _process_single_roi(args: tuple) -> tuple[int, float | None, float]:
    """Process a single ROI in a worker process.

    Args:
        args: Tuple of (index, roi_bytes, roi_shape, roi_dtype, confidence_threshold)

    Returns:
        Tuple of (index, damage_value, confidence)
    """
    idx, roi_bytes, roi_shape, roi_dtype, confidence_threshold = args

    # Reconstruct numpy array from bytes
    roi = np.frombuffer(roi_bytes, dtype=roi_dtype).reshape(roi_shape)

    damage, confidence = read_damage_percentage(roi, confidence_threshold)
    return idx, damage, confidence


def preprocess_damage_roi(roi: np.ndarray) -> np.ndarray:
    """Preprocess a damage percentage ROI for better OCR accuracy.

    The SSBU damage display has:
    - White/colored numbers on a dark background
    - A percentage symbol
    - Sometimes a decimal point for high damage

    Args:
        roi: BGR image of the damage percentage region

    Returns:
        Preprocessed grayscale image optimized for OCR
    """
    # Convert to grayscale
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)

    # Increase contrast using CLAHE
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)

    # Threshold to get white text
    # SSBU damage numbers are typically white/bright
    _, binary = cv2.threshold(enhanced, 180, 255, cv2.THRESH_BINARY)

    # Scale up for better OCR (PaddleOCR works better with larger text)
    scale_factor = 2
    scaled = cv2.resize(
        binary,
        None,
        fx=scale_factor,
        fy=scale_factor,
        interpolation=cv2.INTER_CUBIC,
    )

    # Add padding around the text
    padded = cv2.copyMakeBorder(  # type: ignore[call-overload]  # OpenCV stubs: resize output type
        scaled, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=0
    )

    return padded


# Letters OCR gives for a digit. Applied only to text that is mostly digits
# already, so a player tag is never turned into a number (ISSUE-001).
_LOOKALIKES = str.maketrans("OoSsIlZBG", "005511286")
# The whole text when OCR reads a lone digit as a letter: "O" for the 0 of 0.0%.
_LONE_LETTER_DIGITS = {"O": 0.0, "o": 0.0, "I": 1.0, "l": 1.0}


def extract_damage_value(text: str) -> float | None:
    """The whole-number damage in one piece of OCR text, or None.

    The game always shows damage as N.N%, with the decimal digit and the % much
    smaller than the rest. OCR usually returns the large digits as their own
    piece of text ("118"), sometimes with the small part attached ("118.9%",
    "118:", and with the point lost "1189" or "1189%"). The decimal digit is
    read too unreliably to use, so only the whole number is returned.

    Args:
        text: One text box from OCR

    Returns:
        Damage as a whole number (float), or None if the text is not a damage
        number: mostly letters (a player tag), or only the small decimal part.
    """
    token = text.strip().replace(" ", "")
    if token in _LONE_LETTER_DIGITS:
        return _LONE_LETTER_DIGITS[token]

    letters = sum(c.isalpha() for c in token)
    digits = sum(c.isdigit() for c in token)
    if digits == 0 or letters > digits:
        return None

    token = token.translate(_LOOKALIKES).lstrip("-/|\\'")
    with_point = re.match(r"(\d{1,3})[.,:]", token)
    if with_point:
        return float(with_point.group(1))

    run = re.match(r"\d+", token)
    if not run:
        return None
    number = run.group(0)
    if token.endswith("%"):
        # "N...N%" with no point: the last digit is the decimal. A single digit
        # before the % is the decimal part alone, with the large digits missed.
        number = number[:-1]
    elif len(number) == 4:
        number = number[:3]  # "1189" is 118.9 with the point lost (ISSUE-002)
    if not 1 <= len(number) <= 3:
        return None
    return float(number)


def damage_from_text_boxes(
    texts: list[str],
    scores: list[float],
    confidence_threshold: float = 0.3,
) -> tuple[float | None, float]:
    """Damage from the text boxes OCR found in a damage region.

    Takes the first box, in OCR's reading order, that is a damage number. The
    large digits come first; the small decimal part and anything else follow.
    Each box is judged alone, with its own confidence: joining them let a
    confident tag carry a poor read of the digits past the threshold.

    Returns:
        Tuple of (damage_value, confidence of the box used). The value is None,
        with the highest confidence seen, when no box is a damage number.
    """
    best_score = 0.0
    for text, score in zip(texts, scores):
        score = float(score)
        best_score = max(best_score, score)
        if score < confidence_threshold:
            continue
        damage = extract_damage_value(text)
        if damage is not None:
            return damage, score
    return None, best_score


# The whole display read as one line: "0.0%", "-0.0%", "O.%", "17.0%", or "0%".
_FULL_DISPLAY = re.compile(r"^[-']?(\d{1,3})[.,]\d?%?$|^(0)%$")


def damage_from_whole_crop_text(text: str) -> float | None:
    """Damage from the damage region read as a single line of text, or None.

    Read this way the small decimal digit is glued to the large ones ("90.6%"
    comes back as "906"), so the text is used only when it shows where the
    whole number ends: it has the decimal point, or is "0%".
    """
    token = text.strip().replace(" ", "").translate(_LOOKALIKES)
    match = _FULL_DISPLAY.match(token)
    if not match:
        return None
    return float(match.group(1) or match.group(2))


def read_whole_crop(roi: np.ndarray, confidence_threshold: float = 0.3) -> tuple[float | None, float]:
    """Read a damage region without text detection.

    Text detection sometimes finds nothing in a region that shows a number,
    most often a plain "0.0%"; a missed 0% hides the reset after a stock loss.
    Recognition alone still reads those.
    """
    result = list(get_recognizer().predict(roi))[0]
    text, score = result["rec_text"], float(result["rec_score"])
    logger.debug(f"OCR detected: '{text}' (conf: {score:.2f}, no text boxes found)")
    if score < confidence_threshold:
        return None, score
    return damage_from_whole_crop_text(text), score


def read_damage_percentage(
    roi: np.ndarray,
    confidence_threshold: float = 0.3,
) -> tuple[float | None, float]:
    """Read damage percentage from an image region.

    Args:
        roi: BGR image of a player's damage number (P1_DAMAGE_ROI / P2_DAMAGE_ROI)
        confidence_threshold: Minimum OCR confidence to accept result

    Returns:
        Tuple of (damage_value, confidence). damage_value is a whole number, or
        None if OCR fails or finds no damage number.
    """
    if roi is None or roi.size == 0:
        return None, 0.0

    try:
        ocr = get_ocr()
        # Use predict() for newer PaddleOCR versions
        # Pass the original ROI directly - PaddleOCR handles preprocessing
        results = ocr.predict(roi)

        if not results or len(results) == 0:
            return None, 0.0

        # New API returns OCRResult objects with rec_texts and rec_scores
        result = results[0]

        # Handle new OCRResult format
        if hasattr(result, 'rec_texts'):
            texts = result.rec_texts
            scores = result.rec_scores
        elif hasattr(result, 'keys'):
            # Dict-like result
            texts = result.get('rec_texts', [])
            scores = result.get('rec_scores', [])
        else:
            # Try old format
            return _read_damage_old_format(results, confidence_threshold)

        if not texts:
            return read_whole_crop(roi, confidence_threshold)

        damage, confidence = damage_from_text_boxes(list(texts), list(scores), confidence_threshold)
        logger.debug(f"OCR detected: '{' '.join(texts)}' (conf: {confidence:.2f})")
        return damage, confidence

    except Exception as e:
        logger.warning(f"OCR error: {e}")
        return None, 0.0


def has_damage_digits(roi: np.ndarray) -> bool | None:
    """Whether OCR finds any digit in a player's damage region.

    At the GAME! screen the losing player's damage number disappears,
    while the winner's stays on screen. This checks the raw OCR text for any
    digit, so the small decimal part alone still counts as a number on screen.

    Args:
        roi: BGR image of the damage region

    Returns:
        True if the text contains a digit, False if it does not (or no text was
        found), None if OCR itself failed.
    """
    if roi is None or roi.size == 0:
        return None
    try:
        results = get_ocr().predict(roi)
    except Exception as e:
        logger.warning(f"OCR error: {e}")
        return None
    if not results:
        return False
    result = results[0]
    if hasattr(result, "rec_texts"):
        texts = result.rec_texts
    elif hasattr(result, "keys"):
        texts = result.get("rec_texts", [])
    else:
        return None
    return any(ch.isdigit() for text in texts for ch in text)


def _read_damage_old_format(results, confidence_threshold: float) -> tuple[float | None, float]:
    """Handle old PaddleOCR result format for backward compatibility."""
    if not results or not results[0]:
        return None, 0.0

    texts: list[str] = []
    scores: list[float] = []
    for line in results[0]:
        if line and len(line) >= 2:
            text_info = line[1]
            if isinstance(text_info, tuple):
                text, confidence = text_info
            elif isinstance(text_info, dict):
                text = text_info.get("text", "")
                confidence = text_info.get("score", 0.0)
            else:
                text = str(text_info)
                confidence = 0.5
            texts.append(text)
            scores.append(confidence)

    return damage_from_text_boxes(texts, scores, confidence_threshold)


def read_damage_with_fallback(
    roi: np.ndarray,
    previous_value: float | None = None,
) -> float | None:
    """Read damage with fallback to previous value on OCR failure.

    This helps maintain continuity when OCR temporarily fails.

    Args:
        roi: BGR image containing the damage percentage
        previous_value: Previous damage reading (used as fallback)

    Returns:
        Damage value, falling back to previous_value if OCR fails
    """
    damage, confidence = read_damage_percentage(roi)

    if damage is not None:
        # Sanity check: damage shouldn't decrease by more than a small amount
        # (it can decrease slightly due to staling or OCR jitter)
        if previous_value is not None and damage < previous_value - 5:
            # This might be a stock loss (damage resets to 0)
            if damage < 10:
                return damage  # Likely a new stock
            else:
                logger.debug(
                    f"Suspicious damage decrease: {previous_value} -> {damage}"
                )
                return previous_value

        return damage

    return previous_value


def read_damage_batch_parallel(
    rois: list[np.ndarray],
    num_workers: int = DEFAULT_OCR_WORKERS,
    confidence_threshold: float = 0.3,
) -> list[tuple[float | None, float]]:
    """Read damage percentages from multiple ROIs in parallel.

    Uses multiprocessing to distribute OCR across multiple workers.
    Each worker initializes its own PaddleOCR instance once and reuses it.

    Args:
        rois: List of BGR images containing damage percentages
        num_workers: Number of parallel workers (default: min(4, cpu_count))
        confidence_threshold: Minimum OCR confidence to accept result

    Returns:
        List of (damage_value, confidence) tuples in same order as input
    """
    if not rois:
        return []

    # For small batches, sequential processing is faster (no pool overhead)
    if len(rois) < 4:
        return [read_damage_percentage(roi, confidence_threshold) for roi in rois]

    # Prepare data for workers - serialize numpy arrays
    work_items: list[tuple[int, bytes | None, tuple[int, ...] | None, np.dtype | None, float]] = []
    for idx, roi in enumerate(rois):
        if roi is None or roi.size == 0:
            work_items.append((idx, None, None, None, confidence_threshold))
        else:
            work_items.append((
                idx,
                roi.tobytes(),
                roi.shape,
                roi.dtype,
                confidence_threshold,
            ))

    # Use spawn context for macOS compatibility
    ctx = mp.get_context("spawn")

    results: list[tuple[float | None, float]] = [(None, 0.0)] * len(rois)

    try:
        with ctx.Pool(
            processes=num_workers,
            initializer=_init_ocr_worker,
        ) as pool:
            # Process in parallel
            for idx, damage, confidence in pool.imap_unordered(
                _process_single_roi,
                [item for item in work_items if item[1] is not None],
                chunksize=max(1, len(rois) // (num_workers * 2)),
            ):
                results[idx] = (damage, confidence)

        # Fill in None results for empty ROIs
        for idx, item in enumerate(work_items):
            if item[1] is None:
                results[idx] = (None, 0.0)

    except Exception as e:
        logger.warning(f"Parallel OCR failed, falling back to sequential: {e}")
        # Fallback to sequential processing
        return [read_damage_percentage(roi, confidence_threshold) for roi in rois]

    return results
