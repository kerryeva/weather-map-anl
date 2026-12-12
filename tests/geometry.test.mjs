import test from 'node:test';
import assert from 'node:assert/strict';
import {bands} from '../src/fill.mjs';
import {lineContours} from '../src/lines.mjs';

const grid={nx:36,ny:19,lonMin:-180,latMin:-90,dx:10,dy:10};
const style={breaks:[85,90,95,100],colors:['a','b','c']};
const values=new Float32Array(grid.nx*grid.ny);
test('RH boundary values and inclusive 100%',()=>{
  for (const [rh,expected] of [[0,[]],[84.99,[]],[85,[85]],[90,[90]],[95,[95]],[100,[95]],[101,[]]]){
    const out=bands(values.fill(rh),grid,style);
    assert.deepEqual(out.features.map(f=>f.properties.value),expected);
  }
});
test('Invalid bands and isoline steps fail early',()=>{
  assert.throws(()=>bands(values,grid,{...style,breaks:[85,95,90,100]}));
  assert.throws(()=>lineContours(values,grid,0));
});
test('Equator is not shifted by half a grid cell',()=>{
  for(let i=0;i<values.length;i++) values[i]=Math.floor(i/grid.nx)*10-90;
  const lines=lineContours(values,grid,20).features.filter(f=>f.properties.value===0);
  assert.ok(lines.length);
  for(const f of lines) for(const xy of f.geometry.coordinates) assert.equal(xy[1],0);
});

import {readFileSync} from 'node:fs';
const {styles}=JSON.parse(readFileSync(new URL('../catalog/core.json',import.meta.url)));
test('Forecast cold colors use inclusive thresholds, without a lower cutoff',()=>{
  const cold=styles.temp.coldFill;
  const colors=['#d8cef5','#b19be8','#8768d6','#5b38b5'];
  const edges=[-68,-72,-76,-80];
  assert.deepEqual(cold.breaks,edges);
  assert.deepEqual(cold.colors,colors);
  for(const [t,i] of [[-67.999,-1],[-68,0],[-71.99,0],[-72,1],[-75.99,1],
                      [-76,2],[-79.99,2],[-80,3],[-95,3]]){
    const actual=bands(values.fill(t),grid,cold).features.map(f=>f.properties);
    assert.deepEqual(actual,i<0?[]:[{value:edges[i],color:colors[i]}]);
  }
  assert.throws(()=>bands(values,grid,{...cold,breaks:[-68,-72,-72,-80]}));
});

test('CAPE starts strictly above 500 and CIN retains the negative tail',()=>{
  const {styles:s}=JSON.parse(readFileSync(new URL('../catalog/special.json',import.meta.url)));
  for(const [cfg,v,color] of [[s.cape,500,null],[s.cape,500.1,'#c8e6b4'],
      [s.cape,2500,'#c82832'],[s.cape,5000,'#c82832'],[s.cin,0,null],
      [s.cin,-25,'#ffeac5'],[s.cin,-1000,'#843732']]){
    const actual=bands(values.fill(v),grid,cfg).features;
    assert.deepEqual(actual.map(f=>f.properties.color),color?[color]:[]);
  }
});
