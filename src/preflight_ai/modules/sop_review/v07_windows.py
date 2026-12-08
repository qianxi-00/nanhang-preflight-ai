from collections.abc import Callable


class WindowBudgetError(ValueError):
    code = 'MODEL_CONTEXT_LIMIT'
    retryable = False


def transcript_windows(segments: list[dict], fits: Callable[[list[dict]], bool]) -> list[list[dict]]:
    """Plan ordered, two-part-overlapping windows without dropping original characters.

    Each part keeps its original address and [source_start, source_end) character offsets.
    The boundary for an overlong segment can overlap two of its own parts.
    """
    parts = []
    for segment in segments:
        text = segment.get('text')
        if not isinstance(text, str) or not text.strip():
            raise ValueError('Invalid empty transcript segment')
        parts.append({**segment, 'source_start': 0, 'source_end': len(text)})
    if not parts:
        return []
    fit_cache: dict[tuple[tuple, ...], bool] = {}

    def cached_fits(window: list[dict]) -> bool:
        sig = tuple((p.get('phase'), p.get('seq'), p.get('source_start'), p.get('source_end')) for p in window)
        res = fit_cache.get(sig)
        if res is None:
            res = bool(fits(window))
            fit_cache[sig] = res
        return res

    if cached_fits(parts):
        return [parts]

    # Each new window must fit the two parts it inherits and at least one more.
    # Split only around boundaries that cannot make progress within budget.
    start = 0
    while start < max(1, len(parts) - 2):
        minimum = parts[start:start + 3]
        if cached_fits(minimum):
            start += 1
            continue
        index = max(range(start, start + len(minimum)), key=lambda i: len(parts[i]['text']))
        part = parts[index]
        text = part['text']
        midpoint = len(text) // 2
        if midpoint == 0:
            raise WindowBudgetError('Cannot fit contiguous transcript with two overlapping parts')
        # Add an overlap zone for long segments so quotes spanning the midpoint stay intact.
        overlap = min(64, midpoint // 4) if len(text) >= 64 else 0
        left_end = midpoint + overlap // 2
        right_start = midpoint - (overlap - overlap // 2)
        if left_end >= len(text) or right_start <= 0:
            left_end = midpoint
            right_start = midpoint
        parts[index:index + 1] = [
            {**part, 'text': text[:left_end], 'source_end': part['source_start'] + left_end},
            {**part, 'text': text[right_start:], 'source_start': part['source_start'] + right_start},
        ]
        start = max(0, index - 2)

    windows = []
    start = 0
    while start < len(parts):
        end = min(start + 3, len(parts))
        # Expand geometrically, then find a fitting end within the last interval.
        probe = min(len(parts), start + 2 * (end - start))
        while probe > end and cached_fits(parts[start:probe]):
            end, probe = probe, min(len(parts), start + 2 * (probe - start))
        while probe - end > 1:
            midpoint = (end + probe) // 2
            if cached_fits(parts[start:midpoint]):
                end = midpoint
            else:
                probe = midpoint
        windows.append(parts[start:end])
        if end == len(parts):
            break
        start = end - 2
    return windows
