export type Span = [number, number];
export type Box = {x: number; y: number; w: number; h: number};
type Target = {target: Box; evidence: {scene_id: string; observation_id: string; frame_id: string}};
type EffectBase = {id: string; frames: Span; layer: number; ease_frames: number; color?: string};
export type Effect = EffectBase & (
  | ({type: 'zoom'; scale: number} & Target)
  | ({type: 'step'; number: number} & Target)
  | ({type: 'callout'; label: string} & Target)
  | ({type: 'highlight'} & Target)
  | ({type: 'arrow'} & Target)
  | ({type: 'cursor'} & Target)
  | {type: 'transition'}
);
export type Caption = {id: string; frames: Span; text: string};
export type Card = {frames: number; title: string};
export type Bookend = {
  asset: 'intro.mp4' | 'outro.mp4';
  sha256: string;
  duration_frames: number;
  video_seconds: string;
  audio_seconds: string;
};
export type Branding = {
  background: string;
  foreground: string;
  accent: string;
  intro: Card | null;
  outro: Card | null;
  intro_frames: number;
  outro_frames: number;
  logo_sha256: string | null;
};
export type TutorialProps = {
  version: number;
  width: number;
  height: number;
  fps: number;
  duration_frames: number;
  fixture: boolean;
  source_size: Span;
  content_start: number;
  content_frames: number;
  source_audio: 'excluded';
  narration: {id: string; frames: Span; asset: string; spoken_narration: boolean | null}[];
  silence: Span[];
  effects: Effect[];
  branding: Branding;
  bookends?: Partial<Record<'intro' | 'outro', Bookend>>;
  captions: {language: string; position: 'top' | 'bottom'; band: number; segments: Caption[]};
};
