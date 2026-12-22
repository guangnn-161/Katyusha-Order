import test from "node:test";
import assert from "node:assert/strict";
import { defaultForm, draft, MemeticClient, combination } from "../src/features/memetic/model.ts";

const catalog = {
  region: "USA", delay: 1, universe: "TOP3000", catalog_revision: "r1",
  markets: [{region:"USA", delay:1, universes:["TOP3000"], neutralizations:["INDUSTRY"]}],
  datasets: [{id: "a", pyramid: 1.6}, {id: "b", pyramid: 1.6}],
  fields: [{dataset_id:"a", field_id:"price"}, {dataset_id:"b", field_id:"price"}],
};
const preview = {preview_id: "p1", digest:"d1", expires_at: 300};
const respond = value => new Response(JSON.stringify(value), {status: 200});

test("Legacy defaults produce one finite round and no optional phases", () => {
  const plan = draft(defaultForm, catalog);
  assert.deepEqual([plan.region,plan.universe,plan.delay,plan.neutralization], ["USA","TOP3000",1,"INDUSTRY"]);
  assert.deepEqual([plan.mode,plan.rounds,plan.combination_mode,plan.template_set],["finite",1,"legacy","legacy"]);
  assert.deepEqual([plan.probes,plan.probe_batch_size,plan.concurrency,plan.candidate_limit],[100,10,4,20]);
  assert.deepEqual([plan.search_seeds, plan.search_budget_per_seed, plan.search_max_workers],[1,20000,3]);
  assert.deepEqual([plan.mutations_enabled,plan.pruning_enabled,plan.mixed_datasets],[false,false,false]);
  assert.deepEqual(plan.windows,[5,10,22,44,88,176]);
  assert.equal(plan.catalog_revision, "r1");
  assert.deepEqual([plan.pyramid,plan.datasets,plan.field_scope],[null,[],[]]);
});

test("form preserves dataset order, field provenance and independent template choice", () => {
  const form = {...defaultForm, template_set:"dune", datasets:["b","a"], field_scope:[["b","price"]]};
  const newer = {...combination(form, "neworder"), mixed_datasets:true};
  assert.equal(newer.search_seeds, 3);
  assert.deepEqual(draft(newer, catalog).field_scope, [["b","price"]]);
  const legacy = draft(combination(newer, "legacy"), catalog);
  assert.deepEqual([legacy.datasets,legacy.mixed_datasets,legacy.template_set],[["b","a"],false,"dune"]);
  for (const patch of [{mixed_datasets:true},{field_scope:[["b","unknown"]]}, {datasets:["a"]},
    {windows:"5,5"}, {windows:"1,22"}, {windows:"22.5"}, {windows:"22,,44"}, {probes:101},
    {probe_batch_size:11}, {search_seeds:8,search_budget_per_seed:60000}, {search_max_workers:5},
    {region:"ZZZ"},{neutralization:"NONE"}]) {
    assert.throws(() => draft({...form,...patch},catalog));
  }
});

test("catalog ignores stale response and encodes the requested dataset order", async () => {
  let release;
  const first = new Promise(resolve => {release = resolve});
  const urls = [];
  const client = new MemeticClient(url => {urls.push(url); return urls.length === 1 ? first : respond(catalog)});
  const old = client.catalog({region:"GBR"});
  const newer = await client.catalog({region:"USA",delay:1,universe:"TOP3000",datasets:["b","a"]});
  release(respond({...catalog,region:"GBR"}));
  assert.equal(await old, null);
  assert.equal(newer.region, "USA");
  assert.equal(new URL(urls[1], "http://example.test").searchParams.get("datasets"), "b,a");
});

test("preview never starts, edited or expired previews cannot confirm", async () => {
  const calls = [];
  let now = 0;
  const client = new MemeticClient((url, options) => {
    calls.push([url, options]);
    return respond(preview);
  }, () => now);
  const form = draft(defaultForm,catalog);
  await client.preview(form);
  assert.equal(calls.length,1);
  assert.equal(calls[0][0],"/api/memetic/previews");
  assert.equal(calls[0][1].headers["X-Memetic-Request"],"1");
  assert.deepEqual(JSON.parse(calls[0][1].body), form);
  client.invalidate();
  await assert.rejects(client.confirm());
  const pending = client.preview(form);
  client.invalidate();
  assert.equal(await pending,null);
  await client.preview(form);
  now = 300;
  await assert.rejects(client.confirm());
  assert.equal(calls.length,3);
});

test("confirmation uses only the sealed preview and a single request ID", async () => {
  const calls = [];
  const client = new MemeticClient((url,options) => {
    calls.push([url,JSON.parse(options.body)]);
    return respond(url.endsWith("/runs") ? {run_id:"r1"} : preview);
  }, () => 1);
  await client.preview(draft(defaultForm,catalog));
  const accepted = client.confirm();
  await assert.rejects(client.confirm());
  assert.equal((await accepted).run_id,"r1");
  assert.equal(calls.length,2);
  const [url,body] = calls[1];
  assert.equal(url,"/api/memetic/runs");
  assert.deepEqual(Object.keys(body).sort(), ["digest","preview_id","request_id"]);
  assert.equal(body.digest,"d1");
  assert.equal(body.preview_id,"p1");
  assert.ok(body.request_id);
});

test("M3 finite or unlimited cycles, never more than 15 rounds per cycle", () => {
  const plan = draft({...defaultForm, rounds:2, mode:"continuous"},catalog);
  assert.deepEqual([plan.mode,plan.rounds],["continuous",2]);
  for(const rounds of [0,2.5,16]) assert.throws(()=>draft({...defaultForm,rounds},catalog));
});

test("M3 reopen tab by id and issue distinct stop commands with revision",async()=>{
  const calls=[];
  const current={run_id:"R",control_revision:3,state:"RUNNING"};
  const api = new MemeticClient((url,opts)=>{
    calls.push([url,opts.body && JSON.parse(opts.body)]);
    return respond(url.endsWith("/runs")?{runs:[current]}:current);
  });
  const [run]=(await api.runs()).runs;
  for(const action of ["stop_new","stop_after_round"]) await api.command(run,action);
  assert.equal(calls[1][0],"/api/memetic/runs/R/commands");
  assert.deepEqual(calls.slice(1).map(c=>[c[1].action,c[1].control_revision]),[["stop_new",3],["stop_after_round",3]]);
  assert.notEqual(calls[1][1].command_id,calls[2][1].command_id);
  const reopened=new MemeticClient(()=>respond(current));
  assert.deepEqual(await reopened.run(run.run_id),current);
});

test("M3 ignore stale progress and expire preview on session loss",async()=>{
  let release;
  const delayed=new Promise(r=>{release=r});
  const replies=[delayed,respond({run_id:"b"}),respond(preview),new Response("{}",{status:401})];
  const api=new MemeticClient(()=>replies.shift(),()=>1);
  const old=api.run("a");
  assert.equal((await api.run("b")).run_id,"b");
  release(respond({run_id:"a"}));
  assert.equal(await old,null);
  await api.preview(draft(defaultForm,catalog));
  await assert.rejects(api.run("b"),/phiên/i);
  await assert.rejects(api.confirm(),/xem trước/i);
});

test("M4 opens an immutable draft without scheduling a simulation and detects market changes",async()=>{
  const {draftConflicts, selectionForMarket}=await import("../src/features/memetic/model.ts");
  for(const n of [3,4]){
    const src={draft_id:"d",owner:"a",target:"evolution",revision:1,expressions:["-rank(x)+rank(y)"],
      market:{region:"USA",delay:1,universe:"TOP3000"},settings:{decay:4,nanHandling:"ON"},
      fields:Array.from({length:n},(_,i)=>["a","field"+i]),datasets:["a"],conflicts:[]};
    const original=structuredClone(src);
    const calls=[];
    const api=new MemeticClient((url,opts)=>{calls.push([url,opts.method]);return respond(src)});
    const opened=await api.openDraft("d","a","evolution");
    assert.ok(draftConflicts(opened,src.market).length);
    assert.ok(draftConflicts({...opened,target:"simulation"},{...src.market,region:"GBR"}).length);
    assert.deepEqual(selectionForMarket({...defaultForm,datasets:["a"],field_scope:src.fields},"GBR",1).field_scope,[]);
    opened.expressions[0]="edited";
    assert.deepEqual(src,original);
    await assert.rejects(api.openDraft("d","b","evolution"));
    assert.ok(calls.every(([url,method])=>url.endsWith("/drafts/d") && !method));
  }
});

test("M5 Settings never sends on open and writes only after owner actions",async()=>{
  const {TelegramClient}=await import("../src/features/settings/telegram.ts");
  const calls=[];
  const api=new TelegramClient(async(url,opts)=>{
    calls.push([url,opts.method||"GET",JSON.parse(opts.body||"{}")]);
    return respond({available:true,linked:true,receiver_state:"LISTENING",masked_recipient:"••42",
      revision:3,notifications:false,last_delivery_state:"ACKED"});
  });
  const initial=await api.status();
  assert.equal(initial.masked_recipient,"••42");
  assert.deepEqual(calls,[["/api/memetic/telegram/status","GET",{}]]);
  for(const action of ["link","notifications","test","unlink"]) await api.command(initial,action,true);
  assert.deepEqual(calls.slice(1).map(c=>c[1]),["POST","PATCH","POST","POST"]);
  assert.equal(calls[2][2].enabled,true);
  assert.equal(calls.filter(c=>c[0].endsWith("/test")).length,1);
  assert.equal(new Set(calls.slice(1).map(c=>c[2].command_id)).size,4);
  assert.ok(calls.slice(1).every(c=>c[2].revision===3 && !("token" in c[2])));
});
