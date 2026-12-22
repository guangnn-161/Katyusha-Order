import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {layout, selectCell, draftOf} from '../src/features/evolve/mapModel.mjs'

test('empty workspace exposes both maps and explicit confirmation',()=>{
 const code=readFileSync(new URL('../src/features/evolve/EvolutionLab.tsx',import.meta.url),'utf8')
 assert.match(code,/TPE \+ MAP-Elites/)
 assert.match(code,/\/runs\/preview/)
 assert.equal(layout([]).cells.length,64)
})
test('sparse map, legacy, invalid, tie and keyboard selection',()=>{
 const a={cell:[6,5],score:1.1,trial_id:1,details:{expression:'x'}}
 const b={...a,cell:[0,0],trial_id:2,details:{expression:'y'}}
 const m=layout([a,b,{...a,score:1.4},{...a,score:1.4,trial_id:3},{item:{expression:'z'}},{...a,cell:[8,0]}])
 assert.equal(m.cells[46].score,1.4)
 assert.equal(m.cells[46].trial_id,1)
 assert.equal(m.legacy.length,1)
 assert.equal(m.cells.filter(Boolean).length,2)
 let selection=[]
 for(const i of [46,1,0])selection=selectCell(m.cells,selection,i)
 assert.deepEqual(draftOf(m.cells,selection,123).expressions,['x','y'])
 assert.equal(draftOf(m.cells,selection,123).parent_run_id,123)
})
test('full grid stays row-major in reverse input order',()=>{
 const rows=Array.from({length:64},(_,i)=>({cell:[i%8,Math.floor(i/8)],score:1,trial_id:i}))
 assert.ok(layout(rows.reverse()).cells.every((cell,i)=>cell.trial_id===i))
})

import {superKey, adaptiveRequest, restoreStudy} from '../src/features/super/adaptiveModel.mjs'

test('SuperAlpha modes and accounts never inherit the other job or activate a search',()=>{
 const src=readFileSync(new URL('../src/features/super/SuperAlpha.tsx',import.meta.url),'utf8')
 assert.match(src,/Simulate/)
 assert.match(src,/Adaptive Search · TPE \+ MAP-Elites/)
 assert.notEqual(superKey('a','job'),superKey('a','adaptive'))
 assert.notEqual(superKey('a','job'),superKey('b','job'))
 const study={optimizer_id:3,job_id:'a1'}
 assert.deepEqual(restoreStudy(study,[study]),study)
 assert.equal(restoreStudy({optimizer_id:3,job_id:'normal'},[study]),null)
 assert.equal(restoreStudy(study,[]),null)
 assert.equal(restoreStudy(null,[study]),null)
})
test('Super selection × combo map and strict adaptive settings',()=>{
 const draft={decays:'0, 10',truncations:'0.1',random_seed:'0',budget:'500',max_turnover:'0.7',max_corr:'0.7',test_period:'P0Y'}
 assert.deepEqual(adaptiveRequest(draft).decays,[0,10])
 for(const change of [{budget:'0'},{budget:'501'},{random_seed:''},{decays:'1,'},{truncations:'NaN'}])
   assert.equal(adaptiveRequest({...draft,...change}),null)
 const {cells}=layout([{cell:[2,5],score:1.1,details:{selection:'own',combo:'1'}}])
 assert.equal(cells[42].details.selection,'own')
 assert.equal(cells[42].details.combo,'1')
})
