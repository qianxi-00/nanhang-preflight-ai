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
    if fits(parts):
        return [parts]

    # Each new window must fit the two parts it inherits and at least one more.
    # Split only around boundaries that cannot make progress within budget.
    start = 0
    while start < max(1, len(parts) - 2):
        minimum = parts[start:start + 3]
        if fits(minimum):
            start += 1
            continue
        index = max(range(start, start + len(minimum)), key=lambda i: len(parts[i]['text']))
        part = parts[index]
        midpoint = len(part['text']) // 2
        if midpoint == 0:
            raise WindowBudgetError('Cannot fit contiguous transcript with two overlapping parts')
        offset = part['source_start'] + midpoint
        parts[index:index + 1] = [
            {**part, 'text': part['text'][:midpoint], 'source_end': offset},
            {**part, 'text': part['text'][midpoint:], 'source_start': offset},
        ]
        start = max(0, index - 2)

    windows = []
    start = 0
    while start < len(parts):
        end = min(start + 3, len(parts))
        # Expand geometrically, then find a fitting end within the last interval.
        probe = min(len(parts), start + 2 * (end - start))
        while probe > end and fits(parts[start:probe]):
            end, probe = probe, min(len(parts), start + 2 * (probe - start))
        while probe - end > 1:
            midpoint = (end + probe) // 2
            if fits(parts[start:midpoint]):
                end = midpoint
            else:
                probe = midpoint
        windows.append(parts[start:end])
        if end == len(parts):
            break
        start = end - 2
    return windows
