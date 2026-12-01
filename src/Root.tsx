import React from 'react';
import {AbsoluteFill, Composition} from 'remotion';
const Foundation: React.FC = () => <AbsoluteFill style={{backgroundColor:'#121826',color:'white',alignItems:'center',justifyContent:'center',fontSize:48,fontFamily:'sans-serif'}}>Tutorial workflow foundation</AbsoluteFill>;
export const Root: React.FC = () => <Composition id="Foundation" component={Foundation} durationInFrames={90} fps={30} width={1920} height={1080}/>;
