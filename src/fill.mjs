// Scalar bands. Trace common edges once before subtracting inner polygons.
import {contours} from 'd3-contour';
import polygonClipping from 'polygon-clipping';

export function bands(values, grid, {breaks, colors, descending=false, openEnd=false, exclusiveFirst=false}) {
  // Trace -T at increasing thresholds to include each cold edge in its colder band.
  const edges=breaks.map(t=>descending ? -t : t);
  if (colors.length !== edges.length - (openEnd ? 0 : 1) || !colors.length ||
      edges.some((v,i)=>!Number.isFinite(v) || (i>0 && v<=edges[i-1]))) {
    throw Error('色阶配置不正确');
  }
  const {nx,ny,lonMin,latMin,dx,dy}=grid;
  if(values.length!==nx*ny) throw Error('色阶网格尺寸错误');
  const field=descending ? Float64Array.from(values,v=>-v) : values;
  const width=nx+2, padded=new Float64Array(width*ny);
  for(let y=0;y<ny;y++){
    const at=y*width, src=y*nx;
    padded[at]=field[src+nx-1];
    padded.set(field.subarray(src,src+nx),at+1);
    padded[at+nx+1]=field[src];
  }
  // Closed upper endpoint, e.g. 100% is in the final color band.
  if(exclusiveFirst) edges[0]+=Math.max(1,Math.abs(edges[0]))*Number.EPSILON;
  if(!openEnd) edges[edges.length-1]+=Math.max(1,Math.abs(edges.at(-1)))*Number.EPSILON;
  const layers=contours().size([width,ny]).thresholds(edges)(padded);
  const limit=85.05112878, bottom=(-limit-latMin)/dy+.5, top=(limit-latMin)/dy+.5;
  const world=[[[1.5,bottom],[nx+1.5,bottom],[nx+1.5,top],[1.5,top],[1.5,bottom]]];
  const features=[];
  for(const [i,color] of colors.entries()){
    const outer=layers[i].coordinates, inner=layers[i+1]?.coordinates ?? [];
    if(!outer.length) continue;
    const region=inner.length ? polygonClipping.difference(outer,inner) : outer;
    if(!region.length) continue;
    const clipped=polygonClipping.intersection(region,world);
    if(!clipped.length) continue;
    const coordinates=clipped.map(p=>p.map(r=>r.map(([x,y])=>[
      Math.max(-180,Math.min(180,lonMin+(x-1.5)*dx)),
      Math.max(-limit,Math.min(limit,latMin+(y-.5)*dy))
    ])));
    features.push({type:'Feature',properties:{value:breaks[i],color},
                   geometry:{type:'MultiPolygon',coordinates}});
  }
  return {type:'FeatureCollection',features};
}
