/** Deterministic local pattern experiment, promoted from the validated CALC prototype. */
/**
 * Convert HSL to display RGB; lightness and hue originate from the active theme.
 */
function hsl(hue,saturation,lightness){
  const chroma=(1-Math.abs(2*lightness-1))*saturation,h=hue/60,second=chroma*(1-Math.abs(h%2-1)),offset=lightness-chroma/2;
  let rgb;
  if(h<1)rgb=[chroma,second,0];else if(h<2)rgb=[second,chroma,0];else if(h<3)rgb=[0,chroma,second];else if(h<4)rgb=[0,second,chroma];else if(h<5)rgb=[second,0,chroma];else rgb=[chroma,0,second];
  return rgb.map(value=>Math.round((value+offset)*255));
}
/**
 * Derive a hue from the host's primary series rather than a fixed brand palette.
 */
function hueOf(rgb){
  const r=rgb[0]/255,g=rgb[1]/255,b=rgb[2]/255,maximum=Math.max(r,g,b),minimum=Math.min(r,g,b),delta=maximum-minimum;
  if(delta<1e-8)return 0;let hue;
  if(maximum===r)hue=((g-b)/delta)%6;else if(maximum===g)hue=(b-r)/delta+2;else hue=(r-g)/delta+4;
  return (hue*60+360)%360;
}
/**
 * Calculate relative luminance for contrast against the actual host background.
 */
function luminance(rgb){const linear=rgb.map(channel=>{const value=channel/255;return value<=.04045?value/12.92:((value+.055)/1.055)**2.4;});return linear[0]*.2126+linear[1]*.7152+linear[2]*.0722;}
/**
 * Assign distinct hues by stable captured project ID; themes change brightness, not identity order.
 */
function palette(groups,background,accent){
  const order=groups.map((group,index)=>({id:group.id,index}));order.sort((a,b)=>a.id.localeCompare(b.id,'en'));
  const brightness=(background[0]*.2126+background[1]*.7152+background[2]*.0722)/255;
  const lightness=brightness>.5 ? .4 : .66,saturation=brightness>.5 ? .72 : .7,base=hueOf(accent),colors=new Array(groups.length),backgroundLuminance=luminance(background);
  for(let rank=0;rank<order.length;rank++){
    const hue=(base+rank*137.50776405)%360;let light=lightness,color=hsl(hue,saturation,light);
    for(let attempt=0;attempt<30;attempt++){
      const value=luminance(color),contrast=(Math.max(value,backgroundLuminance)+.05)/(Math.min(value,backgroundLuminance)+.05);if(contrast>=3.5)break;
      light=Math.max(.12,Math.min(.88,light+(brightness>.5?-.01:.01)));color=hsl(hue,saturation,light);
    }
    colors[order[rank].index]=color;
  }
  return colors;
}
/**
 * Mix the actual per-project pigment concentrations; potential modulates the visible pattern.
 */
function pixel(pigments,index,colors,potentialOffset){
  let total=0,weightSum=0,r=0,g=0,b=0;
  for(let project=0;project<pigments.length;project++){
    const concentration=pigments[project][index];if(concentration<=0)continue;
    const weight=Math.pow(concentration,1.12);total+=concentration;weightSum+=weight;
    r+=colors[project][0]*weight;g+=colors[project][1]*weight;b+=colors[project][2]*weight;
  }
  if(weightSum<1e-10)return [0,0,0,0];
  // Stronger pigment makes the field readable on the host surface while keeping paths visible.
  const pattern=.08+.92*Math.max(0,Math.tanh(potentialOffset*1.8)),opacity=Math.min(.5,(1-Math.exp(-total*6))*pattern);
  return [Math.round(r/weightSum),Math.round(g/weightSum),Math.round(b/weightSum),Math.round(opacity*255)];
}

export {hsl,hueOf,luminance,palette,pixel};
