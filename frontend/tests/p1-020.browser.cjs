// Only use a new verify_020.py --offline --interactive --milestone m2 lab.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const fs=require("node:fs");
(async()=>{
  const url=process.argv[2];
  assert(/^http:\/\/127\.0\.0\.1:\d+\/memetic$/.test(url));
  const origin=new URL(url).origin;
  const browser=await chromium.launch({channel:"msedge",headless:true,
    args:["--disable-background-networking","--disable-sync","--no-first-run"]});
  const ctx=await browser.newContext({viewport:{width:1280,height:850}});
  const posts=[],errors=[];
  let fail=true, loading;
  const gate=new Promise(r=>loading=r);
  await ctx.route("**/*",async r=>{
    const req=r.request(), uri=new URL(req.url());
    if(uri.origin!==origin)return r.abort();
    if(req.method()==="POST")posts.push(uri.pathname);
    if(uri.pathname==="/api/memetic/catalog" && fail){
      fail=false;
      await gate;
      return r.fulfill({status:503,json:{message:"Danh mục tạm thời gián đoạn."}});
    }
    return r.continue();
  });
  ctx.on("weberror",e=>errors.push(e.error().name));
  let page=await ctx.newPage(), tabs=0;
  ctx.setDefaultTimeout(20000);
  const button=name=>page.getByRole("button",{name,exact:true});
  const seen=text=>page.getByText(text).first().waitFor();
  async function tabTo(target){
    await target.waitFor();
    for(let i=0;i<110;i++){
      if(await target.evaluate(e=>document.activeElement===e))return;
      tabs++;
      await page.keyboard.press("Tab");
    }
    throw Error("Cannot focus "+target);
  }
  async function press(target,key="Enter"){
    await tabTo(target);
    await page.keyboard.press(key);
  }
  async function number(label,n){
    await tabTo(page.getByRole("spinbutton",{name:label,exact:true}));
    await page.keyboard.press("Control+a");
    await page.keyboard.type(String(n));
  }
  try {
    await page.goto(url);
    assert.equal(await page.title(),"OFFLINE · Katyusha Regular");
    await seen("Đang dùng dữ liệu thử.");
    await press(button("Tải danh mục"));
    await seen("Đang tải…");
    loading();
    await seen("Danh mục tạm thời gián đoạn.");
    await page.reload();
    await press(page.getByRole("link",{name:"Results · Memetic"}));
    await seen("Không có kết quả trong phạm vi này.");
    await page.goto(url);
    await seen("Lập ca Regular");
    const start=Date.now();
    await press(button("Tải danh mục"));
    await press(page.getByRole("checkbox",{name:"Mutation",exact:true}),"Space");
    await press(page.getByRole("checkbox",{name:"Bỏ từng term"}),"Space");
    await press(button("Xem trước"));
    await seen("134 mô phỏng tối đa mỗi chu kỳ");
    const actual=await page.locator(".mo-metrics dd").allTextContents();
    assert.deepEqual(actual.slice(0,4),["100","20","10","4"]);
    const seconds=(Date.now()-start)/1000;
    assert(seconds<=300);
    assert.equal(posts.filter(s=>s.endsWith("/runs")).length,0);
    await page.screenshot({path:"p1-preview.png",fullPage:true});
    await page.reload();
    await press(button("Tải danh mục"));
    await number("Probe",10);
    await number("Lượt / seed",1000);
    await press(button("Xem trước"));
    await seen("30 mô phỏng tối đa mỗi chu kỳ");
    const accepted=page.waitForResponse(r=>r.url()===origin+"/api/memetic/runs"&&r.request().method()==="POST");
    await press(button("Xác nhận chạy offline"));
    const reply=await accepted;
    assert.equal(reply.status(),200);
    const run=await reply.json();
    assert(["READY","RUNNING"].includes(run.status));
    await page.close();
    const finish=Date.now()+180000;
    let row;
    do {
      await new Promise(r=>setTimeout(r,900));
      const res=await ctx.request.get(origin+"/api/memetic/runs/"+run.run_id);
      assert.equal(res.status(),200);
      row=await res.json();
      assert(Date.now()<finish);
    } while(["READY","RUNNING"].includes(row.status));
    assert.equal(row.status,"COMPLETED");
    assert.equal(row.completed,1);
    page=await ctx.newPage();
    await page.goto(url);
    await seen("Ca gần đây");
    assert.equal(await page.getByLabel("Ca gần đây").inputValue(),run.run_id);
    assert.equal(posts.filter(s=>s.endsWith("/runs")).length,1);
    assert.deepEqual(errors,[]);
    const report={offline:true,keyboard:true,tabs,seconds,estimate:134,components:actual.slice(0,4).map(Number),
      loading:true,empty:true,error_recovered:true,preview_starts:0,starts:1,tab_closed:true,
      reopened_same_run:true,completed:row.completed,browser_errors:errors.length};
    fs.writeFileSync("p1-browser.json",JSON.stringify(report,null,2)+"\n");
    console.log(report);
  }catch(e){
    if(!page.isClosed())console.error((await page.locator("body").innerText()).slice(-590));
    throw e;
  }finally{await browser.close()}
})().catch(e=>{console.error(e.message.slice(0,600));process.exitCode=1});
