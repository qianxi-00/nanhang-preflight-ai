export async function readSse(body, onEvent) {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let pending = '';
  let name = '';
  let data = [];
  try {
    while (true) {
      const { value, done } = await reader.read();
      pending += decoder.decode(value, { stream: !done });
      let end;
      while ((end = pending.indexOf('\n')) !== -1) {
        const line = pending.slice(0, end).replace(/\r$/, '');
        pending = pending.slice(end + 1);
        if (line === '') {
          if (data.length) {
            let payload;
            try {
              payload = JSON.parse(data.join('\n'));
            } catch {
              throw new Error('SSE 帧的 data 不是有效 JSON。');
            }
            onEvent(name || 'message', payload);
            if (name === 'done') return;
          }
          name = '';
          data = [];
        } else if (line.startsWith(':')) {
          onEvent('heartbeat', line.slice(1).trimStart());
        } else {
          const colon = line.indexOf(':');
          const field = colon < 0 ? line : line.slice(0, colon);
          const content = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '');
          if (field === 'event') name = content;
          if (field === 'data') data.push(content);
        }
      }
      if (done) throw new Error('连接已中断，未收到完整的 done 帧。');
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function previewHref(source) {
  try {
    const url = new URL(source.preview_url);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
    if (source.format === 'pdf' && Number.isInteger(source.page) && source.page > 0) {
      url.hash = `page=${source.page}`;
    }
    return url.href;
  } catch {
    return null;
  }
}
