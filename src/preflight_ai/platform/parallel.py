from concurrent.futures import ThreadPoolExecutor


def ordered_parallel(items, work, limit=3):
    items = list(items)
    if len(items) <= 1:
        return [work(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(limit, len(items)), thread_name_prefix='sop-work') as pool:
        return list(pool.map(work, items))
