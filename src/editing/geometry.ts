import type {Box, Effect, Span, TutorialProps} from './types';

export const contains = ([start, stop]: Span, frame: number) => start <= frame && frame < stop;
export const clamp = (value: number, low: number, high: number) => Math.min(high, Math.max(low, value));

export function fit(source: Span, viewport: Box): Box {
  const scale = Math.min(viewport.w / source[0], viewport.h / source[1]);
  const [w, h] = source.map(value => value * scale);
  return {x: viewport.x + (viewport.w - w) / 2, y: viewport.y + (viewport.h - h) / 2, w, h};
}

export function regions(props: Pick<TutorialProps, 'width' | 'height' | 'captions' | 'fixture'>) {
  const {width, height, captions} = props;
  const band = captions.segments.length ? Math.round(height * captions.band) : props.fixture ? Math.round(height * .10) : 0;
  return {
    safety: {x: 0, y: captions.position === 'top' ? band : 0, w: width, h: height - band},
    caption: {x: 0, y: captions.position === 'top' ? 0 : height - band, w: width, h: band},
  };
}

export function envelope(effect: Effect, frame: number) {
  if (!contains(effect.frames, frame)) return 0;
  if (effect.ease_frames === 0) return 1;
  const [start, stop] = effect.frames;
  const p = clamp(Math.min(frame - start, stop - 1 - frame) / effect.ease_frames, 0, 1);
  return p * p * (3 - 2 * p);
}

export function camera(base: Box, viewport: Box, zoom: Extract<Effect, {type: 'zoom'}> | undefined, frame: number): Box {
  if (!zoom) return base;
  const p = envelope(zoom, frame);
  const scale = 1 + (zoom.scale - 1) * p;
  const w = base.w * scale;
  const h = base.h * scale;
  const axis = (target: number, origin: number, extent: number, low: number, viewportSize: number) => {
    const center = low + viewportSize / 2;
    const proposed = origin + (center - origin - target * extent) * p;
    return extent <= viewportSize ? center - extent / 2 : clamp(proposed, low + viewportSize - extent, low);
  };
  return {x: axis(zoom.target.x + zoom.target.w / 2, base.x, w, viewport.x, viewport.w),
    y: axis(zoom.target.y + zoom.target.h / 2, base.y, h, viewport.y, viewport.h), w, h};
}

export function project(target: Box, cameraBox: Box): Box {
  return {x: cameraBox.x + target.x * cameraBox.w, y: cameraBox.y + target.y * cameraBox.h,
    w: target.w * cameraBox.w, h: target.h * cameraBox.h};
}

export function intersection(a: Box, b: Box): Box | null {
  const x = Math.max(a.x, b.x), y = Math.max(a.y, b.y);
  const w = Math.min(a.x + a.w, b.x + b.w) - x;
  const h = Math.min(a.y + a.h, b.y + b.h) - y;
  return w > 0 && h > 0 ? {x, y, w, h} : null;
}

export function wrapCaption(text: string, columns: number) {
  const graphemes = new Intl.Segmenter(undefined, {granularity: 'grapheme'});
  const words = new Intl.Segmenter(undefined, {granularity: 'word'});
  const chunks = Array.from(words.segment(text.trim().replace(/\s+/gu, ' ')), part => part.segment);
  const lines: string[] = [];
  let line = '', width = 0;
  for (const chunk of chunks) {
    const letters = Array.from(graphemes.segment(chunk), part => part.segment);
    if (width + letters.length > columns && line.trim()) {
      lines.push(line.trim());
      line = '';
      width = 0;
    }
    for (const letter of letters) {
      if (width === columns) {
        lines.push(line.trim());
        line = '';
        width = 0;
      }
      if (line || letter !== ' ') {
        line += letter;
        width += 1;
      }
    }
  }
  if (line.trim()) lines.push(line.trim());
  return lines;
}
