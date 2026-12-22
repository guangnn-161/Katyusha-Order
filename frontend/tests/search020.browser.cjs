// Only for verify_020.py --phase p2 --offline --interactive.
const {chromium}=require("playwright")
const assert=require("node:assert/strict")
const fs=require("node:fs")
;(async()=>{
 const url=process.argv[2]
 assert(/^http:\/\/127\.0\.0\.1:\d+\/evolution$/.test(url))
 const origin=new URL(url).origin
 const browser=await chromium.launch({channel:"msedge",headless:true,args:["--disable-background-networking","--disable-sync","--no-first-run"]})
 const ctx=await browser.newContext({viewport:{width:1400,height:910}})
 const posts=[],errors=[]
 let show=false
 await ctx.route("**/*",async route=>{
   const req=route.request(), u=new URL(req.url())
   if(u.origin!==origin)return route.abort()
   if(req.method()==="POST"){
     posts.push(u.pathname)
     if(!["/api/data/options/sync","/api/evolution/preview"].includes(u.pathname))return route.abort()
   }
   if(u.pathname==="/api/evolution/runs"&&!show)return route.fulfill({json:{runs:[],owner:"fixture",live_enabled:false}})
   return route.continue()
 })
 ctx.on("weberror",e=>errors.push(e.error().name))
 const page=await ctx.newPage()
 page.setDefaultTimeout(12000)
 let tabs=0
 async function keyboard(target,key="Enter"){
   await target.waitFor()
   for(let i=0;i<130;i++){
     if(await target.evaluate(el=>document.activeElement===el)){await page.keyboard.press(key);return}
     await page.keyboard.press("Tab");tabs++
   }
   throw Error("Unreachable keyboard target")
 }
 try{
   await page.goto(url)
   assert.equal(await page.title(),"OFFLINE · Katyusha Regular")
   await page.getByText("TPE + MAP-Elites",{exact:true}).waitFor()
   assert.equal(await page.locator(".ev-grid button").count(),128)
   assert.equal(await page.locator(".ev-grid button:enabled").count(),0)
   show=true
   await page.reload()
   const map=page.locator(".ev-measured")
   await map.getByText("2/64",{exact:true}).waitFor()
   assert.deepEqual(await map.locator(".ev-grid button").evaluateAll(btn=>btn.flatMap((b,i)=>b.disabled?[]:[i])),[0,46])
   const start=Date.now()
   await keyboard(map.getByRole("button",{name:/Ô \(0,0\)/}))
   await keyboard(map.getByRole("button",{name:/Ô \(6,5\)/}),"Space")
   await keyboard(map.locator("summary"))
   await map.getByText(/1\.1 → .*1\.4/).waitFor()
   await page.screenshot({path:"m6-map.png",fullPage:true})
   await keyboard(map.getByRole("button",{name:"Tạo bản nháp (2)"}))
   const seconds=(Date.now()-start)/1000
   const editor=page.locator(".ev-form textarea")
   assert.equal(await editor.inputValue(),"fixture_a_000\nrank(fixture_a_002)")
   assert.equal(await page.getByLabel("NaN handling").inputValue(),"ON")
   assert(seconds<300)
   assert(!posts.some(p=>p.startsWith("/api/evolution")))
   await keyboard(page.getByRole("button",{name:"Xem trước · 0 sim"}))
   await page.getByText("Evolution preview ledger").waitFor()
   const occupied=await page.locator(".ev-map:not(.ev-measured) .ev-grid button:enabled").count()
   assert(occupied>0)
   await page.locator(".ev-lab").evaluate(el=>el.scrollTop=0)
   await page.screenshot({path:"m6-workspace.png"})
   await page.setViewportSize({width:390,height:844})
   await page.locator(".ev-measured").scrollIntoViewIfNeeded()
   await page.screenshot({path:"m6-mobile.png"})
   assert(await page.locator(".ev-lab").evaluate(el=>el.scrollWidth<=el.clientWidth+1))
   assert.equal(posts.filter(p=>p.startsWith("/api/evolution")).length,1)
   assert.deepEqual(errors,[])
   const data={offline:true,keyboard:true,seconds,tabs,emptyCells:128,selected:[0,46],replacement:[1.1,1.4],
       expressions:2,previewOccupied:occupied,previewRequests:1,liveStarts:0,errors}
   fs.writeFileSync("m6-web.json",JSON.stringify(data,null,2)+"\n")
   console.log(data)
 }catch(e){
   console.log((await page.locator("body").innerText()).slice(0,1250))
   throw e
 }finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1})
