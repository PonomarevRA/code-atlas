import { projectColor } from '../colors.js';

/** Color captured projects exactly as the card maps, including neutral ownership. */
function palette(groups){
  return groups.map(group=>projectColor(group.label || group.id,
    {unassigned:group.id==='__unassigned__'}).rgb);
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

export {palette,pixel};
