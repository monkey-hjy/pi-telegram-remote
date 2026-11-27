// Only the provider's explicitly public Responses summary channel. Never forward generic
// thinking_delta, reasoning_content, reasoning_text, opaque/encrypted items or signatures.
export class PublicSummary {
  private key = '';
  private text = '';
  private published = '';
  private last = 0;

  reset() { this.key = ''; this.text = ''; this.published = ''; this.last = 0; }

  accept(data: unknown, now = Date.now()): string | undefined {
    if (!data || typeof data !== 'object') return;
    const ev = data as Record<string, unknown>;
    const delta = ev.type === 'response.reasoning_summary_text.delta';
    let part: unknown;
    if (delta || ev.type === 'response.reasoning_summary_text.done') {
      part = delta ? ev.delta : ev.text;
    } else if (ev.type === 'response.reasoning_summary_part.done') {
      const p = ev.part as { type?: string; text?: unknown } | undefined;
      if (p?.type !== 'summary_text') return;
      part = p.text;
    } else if (ev.type === 'response.output_item.done') {
      const item = ev.item as { type?: string; summary?: unknown } | undefined;
      if (item?.type !== 'reasoning' || !Array.isArray(item.summary)) return;
      // Some compatible servers only deliver the completed summary. Never fall back to item.content.
      part = item.summary.filter(p => p?.type === 'summary_text' && typeof p.text === 'string').map(p => p.text).join(' ');
    } else return;
    if (typeof part !== 'string') return;
    const key = `${ev.item_id ?? ''}:${ev.summary_index ?? 0}`;
    if (key !== this.key) { this.reset(); this.key = key; }
    this.text = (delta ? this.text + part : part).slice(0, 4096);
    let display = this.text;
    if (delta) {
      if (now - this.last < 1250) return;
      // Only expose a completed sentence/line; don't leak half of a credential at a delta boundary.
      const boundary = /[\s\S]*[。！？\n]|[\s\S]*[.!?](?=\s)/.exec(display);
      if (!boundary) return;
      display = boundary[0];
    }
    if (!display.trim() || this.published === display) return;
    this.last = now; this.published = display;
    return display;
  }
}
