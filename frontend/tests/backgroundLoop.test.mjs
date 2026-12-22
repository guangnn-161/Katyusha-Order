import test from 'node:test';
import assert from 'node:assert/strict';
import { backgroundDpr, startBackgroundLoop } from '../src/lib/backgroundLoop.js';

test('paused and disposed backgrounds schedule no work; resuming excludes idle time', () => {
  const windowMock = new EventTarget(), documentMock = new EventTarget();
  Object.assign(documentMock, { hidden: false, documentElement: { dataset: { animationQuality: 'balanced' } } });
  const pending = new Map(); let next = 1;
  const schedule = callback => { const id = next++; pending.set(id, callback); return id; };
  const original = Object.fromEntries(['window','document','requestAnimationFrame','cancelAnimationFrame','clearTimeout'].map(k=>[k,globalThis[k]]));
  Object.assign(windowMock,{setTimeout:schedule,devicePixelRatio:2});
  Object.assign(globalThis,{window:windowMock,document:documentMock,requestAnimationFrame:schedule,cancelAnimationFrame:id=>pending.delete(id),clearTimeout:id=>pending.delete(id)});
  try {
    const draws=[];
    const stop=startBackgroundLoop((elapsed,delta)=>draws.push([elapsed,delta]));
    const run=now=>{const [id,callback]=pending.entries().next().value;pending.delete(id);callback(now);};
    run(100);run(120);run(134);
    assert.equal(draws.length,2);
    documentMock.documentElement.dataset.backgroundPaused='true';
    windowMock.dispatchEvent(new Event('ace-background-state'));
    assert.equal(pending.size,0);
    documentMock.documentElement.dataset.backgroundPaused='false';
    windowMock.dispatchEvent(new Event('ace-background-state'));
    run(10000);
    assert.deepEqual(draws.at(-1),[34,0]);
    stop();
    windowMock.dispatchEvent(new Event('ace-background-state'));
    assert.equal(pending.size,0);
    documentMock.documentElement.dataset.animationQuality='saver';
    assert.equal(backgroundDpr(3840,2160),1/3);
  } finally { for(const [key,value] of Object.entries(original)) { if(value===undefined)delete globalThis[key];else globalThis[key]=value; } }
});
