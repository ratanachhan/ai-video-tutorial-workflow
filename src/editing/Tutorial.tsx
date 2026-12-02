import React from 'react';
import {AbsoluteFill, Audio, Img, OffthreadVideo, Sequence, staticFile, useCurrentFrame} from 'remotion';
import {camera, clamp, contains, envelope, fit, intersection, project, regions, wrapCaption} from './geometry';
import type {Box, Branding, Card, Caption, Effect, TutorialProps} from './types';

function rect({x, y, w, h}: Box): React.CSSProperties {
  return {position: 'absolute', left: x, top: y, width: w, height: h};
}

export function Annotation({effect, box, viewport, frame, accent}: {
  effect: Exclude<Effect, {type: 'zoom' | 'transition'}>;
  box: Box;
  viewport: Box;
  frame: number;
  accent: string;
}) {
  const visible = intersection(box, viewport);
  if (!visible) return null;
  const opacity = envelope(effect, frame);
  const color = effect.color ?? accent;
  const weight = clamp(viewport.h * .006, 2, 6);
  const x = visible.x + visible.w / 2, y = visible.y + visible.h / 2;
  if (effect.type === 'highlight') {
    return <div style={{...rect(visible), borderRadius: 4, outline: `${weight}px solid ${color}`,
      outlineOffset: -weight, boxShadow: 'inset 0 0 0 1px #0B1120', opacity}} />;
  }
  if (effect.type === 'cursor') {
    const size = weight * 7;
    return <div style={{...rect({x: x - size / 2, y: y - size / 2, w: size, h: size}),
      border: `${weight}px solid ${color}`, boxSizing: 'border-box', borderRadius: '50%', opacity}} />;
  }
  const fontSize = clamp(viewport.h * .033, 12, 36);
  const safe = fontSize * .5;
  const badgeWidth = effect.type === 'callout' ? Math.min(viewport.w * .5, fontSize * 12) : fontSize * 2.2;
  const badgeX = clamp(x - badgeWidth / 2, safe, viewport.w - safe - badgeWidth);
  // Use the side with more room and keep three wrapped lines within the annotation viewport.
  const badgeHeight = effect.type === 'callout' ? fontSize * 4.6 : fontSize * 2.2;
  const anchorY = (visible.y > viewport.h - visible.y - visible.h)
    ? visible.y - badgeHeight - safe : visible.y + visible.h + safe;
  const badgeY = clamp(anchorY, safe, viewport.h - safe - badgeHeight);
  if (effect.type === 'arrow') {
    const tailX = clamp(x + (x < viewport.w / 2 ? fontSize * 2.2 : -fontSize * 2.2),
      safe, viewport.w - safe);
    const tailY = clamp(y + (y < viewport.h / 2 ? fontSize * 2.2 : -fontSize * 2.2),
      safe, viewport.h - safe);
    const angle = Math.atan2(y - tailY, x - tailX);
    const head = fontSize * .65;
    const a = [x - head * Math.cos(angle - .52), y - head * Math.sin(angle - .52)];
    const b = [x - head * Math.cos(angle + .52), y - head * Math.sin(angle + .52)];
    return <svg width={viewport.w} height={viewport.h} style={{position: 'absolute', inset: 0, opacity}}>
      <path d={`M ${tailX} ${tailY} L ${x} ${y} M ${a.join(' ')} L ${x} ${y} L ${b.join(' ')}`}
        fill="none" stroke="#0B1120" strokeWidth={weight + 2} strokeLinecap="round" strokeLinejoin="round" />
      <path d={`M ${tailX} ${tailY} L ${x} ${y} M ${a.join(' ')} L ${x} ${y} L ${b.join(' ')}`}
        fill="none" stroke={color} strokeWidth={weight} strokeLinecap="round" strokeLinejoin="round" />
    </svg>;
  }
  return <div style={{...rect({x: badgeX, y: badgeY, w: badgeWidth, h: badgeHeight}), opacity,
    display: 'flex', alignItems: 'center', justifyContent: 'center', boxSizing: 'border-box',
    padding: safe / 2, fontSize, borderRadius: effect.type === 'step' ? '50%' : 6,
    background: '#0B1120', color: '#FFFFFF', border: `2px solid ${color}`, textAlign: 'center'}}>
    <div style={{overflowWrap: 'anywhere', fontSize: effect.type === 'callout' ? fontSize * .72 : fontSize}}>
      {effect.type === 'step' ? effect.number : effect.label}
    </div>
  </div>;
}

export function CaptionBand({caption, box, brand, language}: {
  caption: Caption;
  box: Box;
  brand: Branding;
  language: string;
}) {
  const padding = Math.max(2, Math.floor(box.h * .08));
  let font = Math.max(1, Math.floor(box.h * .29));
  let lines: string[];
  // Budget one em per grapheme for CJK and emoji. Browsers still handle bidi and word-breaking.
  do {
    const columns = Math.max(1, Math.floor((box.w - 2 * padding) / (font * 1.15)));
    lines = wrapCaption(caption.text, columns);
    if (lines.length * font * 1.18 <= box.h - 2 * padding || font === 1) break;
    font -= 1;
  } while (true);
  return <div lang={language} dir="auto" style={{...rect(box), display: 'flex', flexDirection: 'column',
    alignItems: 'center', justifyContent: 'center', boxSizing: 'border-box', padding,
    overflow: 'hidden', textAlign: 'center', background: brand.background, color: brand.foreground,
    fontSize: font, lineHeight: 1.18, fontWeight: 600}}>
    {lines.map((line, index) => <div key={index} style={{maxWidth: '100%', overflowWrap: 'anywhere'}}>{line}</div>)}
  </div>;
}

export function TitleCard({card, brand, width, height, fixture}: {card: Card; brand: Branding; width: number; height: number; fixture: boolean}) {
  const fontSize = Math.min(width * .061, height * .096, Math.sqrt(width * height / Math.max(1, card.title.length)) * .72);
  return <AbsoluteFill style={{alignItems: 'center', justifyContent: 'center', gap: height * .035,
    padding: height * .09, boxSizing: 'border-box', textAlign: 'center', overflowWrap: 'anywhere',
    backgroundColor: brand.background, color: brand.foreground, fontWeight: 700, fontSize}}>
    {brand.logo_sha256 && <Img src={staticFile('logo.png')} style={{maxWidth: width * .34, maxHeight: height * .24,
      objectFit: 'contain'}} />}
    <div>{card.title}</div>
    {fixture && <span style={{fontSize: height * .046}}>Synthetic audio fixture</span>}
  </AbsoluteFill>;
}

const TutorialBody: React.FC<TutorialProps> = (props) => {
  const frame = useCurrentFrame();
  const {branding, captions, content_start, content_frames, width, height} = props;
  const local = frame - content_start;
  if (local < 0 && branding.bookends?.intro) return null;
  if (local >= content_frames && branding.bookends?.outro) return null;
  if (local < 0 && branding.intro) return <TitleCard card={branding.intro} brand={branding} width={width} height={height} fixture={props.fixture} />;
  if (local >= content_frames && branding.outro) return <TitleCard card={branding.outro} brand={branding} width={width} height={height} fixture={props.fixture} />;
  const areas = regions(props);
  const viewport = {...areas.safety, x: 0, y: 0};
  const base = fit(props.source_size, viewport);
  const active = props.effects.filter(effect => contains(effect.frames, local));
  const zoom = active.find(effect => effect.type === 'zoom');
  const view = camera(base, viewport, zoom, local);
  const caption = captions.segments.find(segment => contains(segment.frames, frame));
  return <AbsoluteFill style={{backgroundColor: branding.background, color: branding.foreground, fontFamily: 'sans-serif'}}>
    <div style={{...rect(areas.safety), overflow: 'hidden'}}>
      <Img src={staticFile(`frames/${local}.png`)} style={rect(view)} />
      {active.map(effect => {
        if (effect.type === 'zoom') return null;
        if (effect.type === 'transition') {
          const [start, stop] = effect.frames;
          const p = (local - start) / Math.max(1, stop - start - 1);
          return <AbsoluteFill key={effect.id} style={{backgroundColor: effect.color ?? branding.background,
            opacity: .17 * (start === 0 ? 1 - p : p)}} />;
        }
        return <Annotation key={effect.id} effect={effect} box={project(effect.target, view)}
          viewport={viewport} frame={local} accent={branding.accent} />;
      })}
    </div>
    {props.fixture && <div style={{...rect(areas.caption), display: 'grid', placeItems: 'center',
      fontSize: areas.caption.h * .6}}>Synthetic audio fixture</div>}
    {caption && <CaptionBand caption={caption} box={areas.caption} brand={branding} language={captions.language} />}
    {props.narration.map((row, index) => <Sequence key={row.id} layout="none" from={row.frames[0]}
      durationInFrames={row.frames[1] - row.frames[0]}>
      <Audio src={staticFile(`audio/${index}.wav`)} />
    </Sequence>)}
  </AbsoluteFill>;
};

// Original bookends are independent sequences, without demonstration captions or effects.
// Always mount both sequences so Remotion can collect their original audio tracks.
export const Tutorial: React.FC<TutorialProps> = (props) => {
  const intro = props.branding.bookends?.intro;
  const outro = props.branding.bookends?.outro;
  return <AbsoluteFill style={{backgroundColor: '#000'}}>
    <TutorialBody {...props} />
    {intro && <Sequence from={0} durationInFrames={intro.frames}>
      <OffthreadVideo src={staticFile(intro.asset)} volume={1} style={{width: '100%', height: '100%', objectFit: 'contain'}} />
    </Sequence>}
    {outro && <Sequence from={props.content_start + props.content_frames} durationInFrames={outro.frames}>
      <OffthreadVideo src={staticFile(outro.asset)} volume={1} style={{width: '100%', height: '100%', objectFit: 'contain'}} />
    </Sequence>}
  </AbsoluteFill>;
};
