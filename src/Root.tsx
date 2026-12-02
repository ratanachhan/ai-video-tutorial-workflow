import React from 'react';
import {AbsoluteFill, Composition} from 'remotion';
import {Tutorial} from './editing/Tutorial';
import type {TutorialProps} from './editing/types';
const Foundation: React.FC = () => <AbsoluteFill style={{backgroundColor:'#121826',color:'white',alignItems:'center',justifyContent:'center',fontSize:48,fontFamily:'sans-serif'}}>Tutorial workflow foundation</AbsoluteFill>;
const empty: TutorialProps = {
  version: 0, width: 1920, height: 1080, fps: 30, duration_frames: 1, fixture: true,
  content_start: 0, content_frames: 0, source_size: [1920, 1080], source_audio: 'excluded',
  narration: [], silence: [], effects: [],
  branding: {background: '#121826', foreground: '#FFFFFF', accent: '#67E8F9',
    intro: null, outro: null, intro_frames: 0, outro_frames: 0, logo_sha256: null},
  captions: {language: 'en', position: 'bottom', band: .23, segments: []},
};

const PreparedTutorial: React.FC<TutorialProps> = (props) => props.version === 1
  ? <Tutorial {...props} /> : <AbsoluteFill style={{backgroundColor: '#121826', color: 'white',
    alignItems: 'center', justifyContent: 'center', fontSize: 36}}>Load a validated P5 composition.</AbsoluteFill>;

export const Root: React.FC = () => <>
  <Composition id="Foundation" component={Foundation} durationInFrames={90} fps={30} width={1920} height={1080}/>
  <Composition id="TutorialP5" component={PreparedTutorial} defaultProps={empty} durationInFrames={1}
    fps={30} width={1920} height={1080} calculateMetadata={({props}) => ({
      width: props.width, height: props.height, fps: props.fps, durationInFrames: props.duration_frames,
    })} />
</>;
