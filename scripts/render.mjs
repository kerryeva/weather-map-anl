import {readFile,writeFile} from 'node:fs/promises';
import {endianness} from 'node:os';
import {fileURLToPath} from 'node:url';
import {execFileSync} from 'node:child_process';
import {smoothField} from '../src/smoothing.mjs';
import {lineContours} from '../src/lines.mjs';
import {buildTiles} from '../src/tiles.mjs';
import {bands} from '../src/fill.mjs';

const {grid,style,field,folder,python,maxzoom}=JSON.parse(await readFile(process.argv[2],'utf8'));
const bytes=await readFile(field);
if(endianness()!=='LE'||bytes.length!==grid.nx*grid.ny*4) throw Error('无效的格点格式');
const values=new Float32Array(bytes.buffer,bytes.byteOffset,bytes.length/4);
if(!values.every(Number.isFinite)) throw Error('格点存在缺测');
// The line and polygon boundaries share exactly one smoothing pass.
const smooth=smoothField(values,grid,style.sigma ?? 2);
const geo=style.kind==='line'?lineContours(smooth,grid,style.interval):bands(smooth,grid,style);
if(style.kind==='line' && !geo.features.length) throw Error('等值线为空，检查间隔或单位');

let repairs=0;
async function clean(collection,name) {
  const path=folder+'/'+name+'.geojson';
  await writeFile(path,JSON.stringify(collection));
  const qa=JSON.parse(execFileSync(python,[fileURLToPath(new URL('./clean_source.py',import.meta.url)),path],{encoding:'utf8'}));
  if(qa.invalid_after || qa.collapsed_to_empty) throw Error(name+' 源几何校验失败');
  repairs+=qa.repairs.length;
  return JSON.parse(await readFile(path,'utf8'));
}

const cleaned=await clean(geo,'product');
const extraLayers={};
if(style.coldFill) {
  const cold=bands(smooth,grid,style.coldFill);
  if(cold.features.length) extraLayers.weather_fill=await clean(cold,'cold');
}
const tiles=await buildTiles(cleaned,folder,{maxzoom,python,extraLayers});
console.log(JSON.stringify({features:geo.features.length,sourceRepairs:repairs,
    layers:tiles.layers,tiles:tiles.tiles,nodePeakKiB:process.resourceUsage().maxRSS}));
