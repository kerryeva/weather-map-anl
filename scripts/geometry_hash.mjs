// Compare decoded tile paths and attributes across platforms without relying on gzip,
// feature order, or the starting vertex chosen for a closed ring.
import {createHash} from 'node:crypto';
import {createInterface} from 'node:readline';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {gunzipSync} from 'node:zlib';
import {VectorTile} from '@mapbox/vector-tile';
import {PbfReader} from 'pbf';

function polygonParts(paths) {
  const polygons=[];
  for (const path of paths) {
    const n=path.length-1;
    if(n<3 || !path[0].equals(path[n]))throw Error('invalid ring');
    let start=0,area=0;
    for(let i=0;i<n;i++){
      const a=path[i],b=path[i+1],first=path[start];
      area+=a.x*b.y-b.x*a.y;
      if(a.x<first.x || (a.x===first.x && a.y<first.y))start=i;
    }
    const ring=JSON.stringify(Array.from({length:n},(_,i)=>{
      const p=path[(i+start)%n];return [p.x,p.y];
    }));
    if(area>0)polygons.push({shell:ring,holes:[]});
    else if(area<0 && polygons.length)polygons.at(-1).holes.push(ring);
    else throw Error('invalid polygon orientation');
  }
  return polygons.map(p=>JSON.stringify([p.shell,p.holes.sort()])).sort();
}

function fingerprint(data){
  const tile=new VectorTile(new PbfReader(gunzipSync(data)));
  const hash=createHash('sha256');
  for(const name of Object.keys(tile.layers).sort()){
    const layer=tile.layers[name],features=[];
    for(let i=0;i<layer.length;i++){
      const f=layer.feature(i),paths=f.loadGeometry();
      const geometry=f.type===3 ? polygonParts(paths) : paths.map(path=>path.map(p=>[p.x,p.y]));
      features.push(JSON.stringify([f.id,f.type,Object.entries(f.properties).sort(),geometry]));
    }
    hash.update(JSON.stringify([name,layer.extent,features.sort()]));
  }
  return hash.digest('hex');
}

const reader=spawn(process.env.PYTHON||'python',['-c',`
import base64, sys
from pathlib import Path
from pmtiles.reader import MmapSource, all_tiles
for file in sorted(Path(sys.argv[1]).glob("*.pmtiles")):
    with file.open("rb") as f:
        for (z,x,y), blob in all_tiles(MmapSource(f)):
            print(file.stem, z, x, y, base64.b64encode(blob).decode("ascii"))
`,process.argv[2]],{stdio:['ignore','pipe','inherit']});
const done=once(reader,'close');
const products=new Map();
for await (const line of createInterface({input:reader.stdout})){
  const [key,z,x,y,b64]=line.split(' ');
  if(!products.has(key))products.set(key,[]);
  products.get(key).push([z,x,y,fingerprint(Buffer.from(b64,'base64'))]);
}
if((await done)[0]!==0 || products.size!==36)throw Error('incomplete geometry audit');
for(const [key,tiles] of products){
  const hash=createHash('sha256').update(JSON.stringify(tiles.sort())).digest('hex');
  console.log('Geometry',key,tiles.length,hash);
}
