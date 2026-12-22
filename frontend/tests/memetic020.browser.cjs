// Optional browser replay against verify_020.py --offline --milestone m4 --interactive only.
// Requires Playwright and Microsoft Edge. Run from an empty temporary directory.
const {chromium}=require("playwright");
const assert=require('node:assert/strict');
const fs=require('node:fs');
(async()=>{
const url=process.argv[2], origin=new URL(url).origin;
assert(url.startsWith('http://127.0.0.1:'));
const browser=await chromium.launch({channel:'msedge',headless:true,args:['--disable-background-networking','--disable-sync','--no-first-run']});
const context=await browser.newContext({viewport:{width:1340,height:940}});
await context.route("**/*",route=>new URL(route.request().url()).origin===origin?route.continue():route.abort());
let page=await context.newPage();
const errors=[];


const btn=(name)=>page.getByRole('button',{name,exact:true});
const seen=(t)=>page.getByText(t).first().waitFor({timeout:11000});
page.setDefaultTimeout(11000);
page.on('pageerror',e=>{errors.push(e.message);console.log("pageerror",e.message)});
const posts=[];page.on('request',r=>{if(r.method()==="POST")posts.push(new URL(r.url()).pathname)});
page.on("response",r=>{if(r.status()>=400)errors.push([r.status(),new URL(r.url()).pathname])});
const read=()=>page.locator('body').innerText();
const row=s=>page.locator('tr').filter({has:page.getByText(s,{exact:true})}).first();
const click=s=>btn(s).click();
async function assertWorkspaceWidth() {
  const dimensions = await page.locator(".shell-content > .mo-screen").evaluate(screen => {
    const shell = screen.parentElement;
    const style = getComputedStyle(shell);
    const available = shell.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
    return {actual: screen.getBoundingClientRect().width, expected: Math.min(1390, available),
      overflow: getComputedStyle(screen).overflowY};
  });
  assert.ok(Math.abs(dimensions.actual - dimensions.expected) <= 1, JSON.stringify(dimensions));
  assert.equal(dimensions.overflow,"auto");
}
try {
await page.goto(origin+"/data");
assert.equal(await page.title(),"OFFLINE · Katyusha Regular");
await row("fixture_a").getByRole("checkbox").check();
await row("fixture_a_000").getByRole("checkbox").check();
await row("fixture_a_007").getByRole("checkbox").check();
await click("Chỉ mở 2 field đã chọn");
await seen("2 field đã chọn");
await seen("Xem trước");
await assertWorkspaceWidth();
await click("Làm mới danh mục");
await page.getByRole("button",{name:"Làm mới danh mục"}).waitFor();
await page.waitForFunction(()=>Array.from(document.querySelectorAll("input[type=checkbox]:checked")).length>=3);

await page.getByRole('link',{name:'Results · Memetic'}).click();
await seen(/bản ghi ·/);
assert.match(await read(),/17 bản ghi · 16 Alpha ID · 1 ca/);
await assertWorkspaceWidth();
await page.getByLabel("Dataset bất kỳ nguồn").fill("fixture_b");
await page.getByLabel("Trạng thái").selectOption("corr_only");
await click("Áp dụng bộ lọc");
await seen(/2 bản ghi · 2 Alpha ID · 1 ca/);
await row("a0").getByRole("button").click();
await seen("Mở trong Simulation");
await seen("PnL đã lưu · 2 ngày");
await page.screenshot({path:"results-wide.png"});
await click("Mở trong Simulation");
await seen(/3 field ·/);
await seen(/Decay 3 · NaN ON/);
const original=await page.locator(".mo-screen code").first().textContent();
assert(original.includes("-ts_mean("));
await click("Nạp vào trình sửa");
const area=page.locator("textarea").first();
await area.waitFor();
assert.equal(await area.inputValue(),original);
await area.fill("changed-local-only");
await click("Đóng bản nháp");
assert(!await page.evaluate(()=>JSON.stringify(localStorage).includes("changed-local-only")));
await page.goBack();
await row("a0").getByRole("button").click();
await seen("Mở trong Simulation");
assert.equal(await page.locator(".rr-info >code").first().textContent(),original);
await row("a1").getByRole("button").click();
await seen("a1 ·");
assert.equal(await btn("Mở trong Evolution").count(),0);
assert.equal(await btn("Chọn term tốt cho Evolution").count(),0);
await row("a0").getByRole('link',{name:"old-a"}).click();
await seen("Ca gần đây");
assert(page.url().includes("run=old-a"));
await page.getByRole('link',{name:'Results · Memetic'}).click();
await seen(/17 bản ghi ·/);
await click("Xem trước recheck corr");
await seen("a0 · a1");
await page.screenshot({path:"recheck-wide.png"});
await click("Xác nhận recheck");
await seen("Recheck · DONE");
await seen(/Đủ corr 2/);
await click("Xem trước recheck corr");
await seen("0 Alpha ID đủ điều kiện");
await page.getByRole("link",{name:"Kho alpha chung",exact:true}).click();
await page.getByRole("heading",{name:"17 Alpha ID",exact:true}).waitFor();
await assertWorkspaceWidth();
assert.match(await row("a0").innerText(), /Memetic Neworder.*Simulation Regular/i);
const fileReady = page.waitForEvent("download");
await click("Tải JSON");
const exported = JSON.parse(fs.readFileSync(await (await fileReady).path(), "utf8"));
assert.equal(exported.items.length, 17);
assert.equal(exported.items.filter(r=>r.alpha_id==="a0").length, 1);
assert.equal(exported.items.find(r=>r.alpha_id==="fixture_native1").expression, "-rank(fixture_a_000)");
await page.getByRole("link",{name:"Memetic Regular",exact:true}).click();
await seen(/17 bản ghi ·/);
await click("Probe đời đầu");
await seen(/9 bản ghi · 9 Alpha ID · 1 ca/);
await row("probea0").getByRole("button").click();
await click("Chọn term tốt cho Evolution");
await seen("4 term probe từ kho Memetic");
for (const width of [320,390]) {
  await page.setViewportSize({width,height:830});
  await assertWorkspaceWidth();
}
await page.screenshot({path:"draft-mobile.png"});
await page.setViewportSize({width:1340,height:940});
await click("Nạp vào trình sửa");
const shortlist = await page.getByLabel("Công thức đầu vào").inputValue();
assert.deepEqual(shortlist.split("\n"), [
  "rank(ts_mean(fixture_a_000, 22))", "rank(ts_mean(fixture_a_001, 5))",
  "rank(ts_mean(fixture_a_002, 5))", "rank(ts_mean(fixture_a_003, 5))",
]);
assert.deepEqual(errors,[]);
assert.equal(posts.filter(x=>x.endsWith("/runs")||x.includes("/simulate")||x.includes("/submit")||x.includes("/evolution")).length,0);
console.log({posts,errors,edited_copy:true,verified:true,probe_seeds:4});
} catch(e){console.log((await page.locator("body").innerText()).slice(0,750));throw e}finally{await browser.close()}
})().catch(e=>{console.log(e.message);process.exitCode=1});
