import assert from "node:assert/strict";
import { chromium } from "playwright-core";
import { startTerminalFixture } from "./terminalUi028.fixture.mjs";

const [dist, executablePath] = process.argv.slice(2);
const account = "fixture-account";
const twn = { instrument:"EQUITY", region:"TWN", delay:1, universe:"TOP500" };
const hkg = { ...twn, region:"HKG", universe:"TOP800" };
const legacy = [2,6,6,40,40,40].map((n,i) => ({
  label: (i<3?"HKG":"TWN") + " · " + n + " expr · #" + (i+1),
  expressions: Array.from({length:n}, (_,j) => "rank(legacy"+j+")")
}));
const writes = [], errors = [], outside = [];
let ready = false;
const fixture = await startTerminalFixture({
  port:0, preview:true, dist,
  extraRead({endpoint}) {
    if (endpoint === "/data/options") return { body:{records:[twn,hkg].map(o => ({
      ...o, universes:[o.universe], neutralizations:["INDUSTRY"]
    }))} };
    if (endpoint === "/simulate/jobs/mock") return {body:{
      status:ready?"done":"running", result:{batches:[{label:"saved TWN",cache_misses:1}]}
    }};
    if (endpoint === "/simulate/jobs/mock/receipts") return {body:{batches:[{
      parent:"mock-parent", status:"ERROR", observed:["mock-child"], children:[
        {ordinal:0,simulation:"mock-child",status:"CHILD_REJECTED",detail:"bad field",unresolved:0}
      ]
    }]}};
  },
  extraWrite({endpoint}) {
    if (endpoint === "/simulate/batch") return body => {writes.push(body); return {job_id:"mock"};};
  },
});
let browser;
try {
  browser = await chromium.launch({ ...(executablePath ? {executablePath} : {channel:"msedge"}),
    headless:true, args:["--disable-background-networking","--disable-sync","--no-first-run"] });
  const context = await browser.newContext({viewport:{width:1440,height:900}});
  await context.route("**/*", route => {
    if (new URL(route.request().url()).origin === fixture.url) return route.continue();
    outside.push(route.request().url()); return route.abort();
  });
  const prefix = "ace2:workspace:" + account + ":sim:";
  await context.addInitScript(({prefix,account,twn,legacy}) => {
    if (sessionStorage.getItem("seeded")) return;
    sessionStorage.setItem("seeded","1");
    localStorage.setItem("ace2-research:" + account, JSON.stringify({ctx:twn}));
    for (const [key,value] of Object.entries({expr:"rank(close)",queue:legacy,unis:["TOP3000"],"cache-policy":"cache_only"}))
      localStorage.setItem(prefix+key,JSON.stringify(value));
  }, {prefix,account,twn,legacy});
  const page = await context.newPage();
  page.on("pageerror", e => errors.push(e.message));
  page.setDefaultTimeout(7500);
  const button = name => page.getByRole("button",{name});
  const saved = () => page.evaluate(k => JSON.parse(localStorage.getItem(k)),prefix+"queue");
  await page.goto(fixture.url+"/simulate");
  await button(/Run Queue \(0\)/).waitFor();
  assert.equal(await button(/Run Queue \(0\)/).isEnabled(),false);
  assert.deepEqual(await saved(),legacy);
  await button(/Add Current/).click();
  await button(/Run Queue \(1\)/).waitFor();
  await page.addInitScript(({account,hkg})=>{
    const k="ace2-research:"+account;
    localStorage.setItem(k, JSON.stringify({...JSON.parse(localStorage.getItem(k)),ctx:hkg}));
  },{account,hkg});
  await page.reload();
  await button(/Market context, .*HKG/).waitFor();
  const editor=page.getByRole('textbox',{name:/Expressions \(One Per Line/});
  assert.equal(await editor.inputValue(),"");
  await editor.fill("rank(open)");
  await button(/Cache: Fresh/).click();
  await button(/Add Current/).click();
  await button(/Run Queue \(2\)/).click();
  await page.getByText(/tối đa 1 cấu hình mới/).waitFor();
  assert.equal(writes.length,0);
  await button("Xác nhận lệnh").click();
  await page.getByText("Biên nhận · mock").waitFor();
  assert.equal(writes.length,1);
  const [body] = writes;
  assert.equal(body.account,account);
  assert.ok(body.request_id);
  assert.equal(body.batches.length,2);
  assert.deepEqual(body.batches.map(b=>[b.settings.region,b.settings.universes[0],b.settings.cache_policy]),
                   [["TWN","TOP500","cache_only"],["HKG","TOP800","fresh"]]);
  ready = true;
  await page.reload();
  await page.getByText(/Thiếu cache · 1/).waitFor();
  assert.equal(await button(/Run Queue \(0\)/).isEnabled(),false);
  await page.getByText("Biên nhận · mock").click();
  await button(/Đọc biên nhận đã lưu/).click();
  await page.getByText(/mock-child/).waitFor();
  assert.deepEqual((await saved()).slice(0,6),legacy);
  assert.equal(writes.length,1);
  assert.deepEqual(errors,[]);
  assert.deepEqual(outside,[]);
  console.log("PASS legacy 6/6 unchanged, scoped TWN + HKG, cache pin, budget, one mock dispatch, reload, parent/child, no external requests");
} finally {
  await browser?.close();
  await fixture.close();
}
