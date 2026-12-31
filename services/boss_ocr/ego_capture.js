// S2: only rendered cards, public links and the visible job panel.
async function sampleJob(task, page, op, args, extract, guard=async()=>{}) {
    const diagnostic={};
    const result=await collectJob(task,page,op,args,extract,diagnostic,guard);
    if(result.status==='blocked'){
        result.block_reason=diagnostic.reason||'visible_warning';
        result.signal_location=diagnostic.location||'resource_status';
        result.challenge_page=diagnostic.page;
    }
    return result;
}
async function collectJob(task,page,op,args,extract,diagnostic,guard) {
    const origin='https://www.zhipin.com';
    // Observer only. Do not return URLs, parameters, request data or response contents.
    const traffic=async p=>{
        const sample=await p.evaluate(()=>{
        const entries=performance.getEntriesByType('resource');
        const calls=entries.filter(e=>['fetch','xmlhttprequest'].includes(e.initiatorType) && /(^|\.)zhipin\.com$/.test(new URL(e.name).hostname));
        const codes=[401,403,429].filter(code=>calls.some(e=>e.responseStatus===code));
        return {epoch:performance.timeOrigin,count:calls.length,limited:codes.length>0,codes,saturated:entries.length>=250};
        });
        if(sample.limited)diagnostic.reason='http_'+sample.codes.join('_');
        return sample;
    };
    await guard();
    const viewport=p=>p.evaluate(()=>[innerWidth,innerHeight,devicePixelRatio,scrollX,scrollY]);
    const before=await traffic(page);
    if(before.limited)return {status:'blocked'};
    const measure=async p=>{
        const after=await traffic(p);
        const same=p===page && after.epoch===before.epoch;
        return {documents:same?0:1, fetch_xhr:Math.max(0,after.count-(same?before.count:0)), limited:after.limited, incomplete:after.saturated||same&&before.count>after.count};
    };
    const validJob=u=>/^https:\/\/www\.zhipin\.com\/job_detail\/[a-zA-Z0-9_~-]{1,100}\.html$/.test(u);
    const changed=async (p,ms)=>{
        if(!p.waitForFunction)return;
        const current=await p.evaluate(()=>document.body?.innerText.length);
        await p.waitForFunction(n=>document.body?.innerText.length!==n, current,{timeout:ms,polling:70}).catch(()=>false);
    };
    async function status(p) {
        await guard(false);
        if(!/^https:\/\/(www\.)?zhipin\.com\//.test(await p.url()))return 'off_site';
        const state=await p.evaluate(extract,{mode:'status'});
        if(state==='blocked'){
            diagnostic.page=p.label;
            diagnostic.reason=await p.evaluate(extract,{mode:'block_reason'});
            diagnostic.location=await p.evaluate(extract,{mode:'block_location'});
        }
        if(state==='ok' && (await traffic(p)).limited)return 'blocked';
        return state;
    }
    async function ready(p) {
        // Navigation can render results well before the account header.
        const deadline=Date.now()+7500;
        for(let i=0;i<32 && Date.now()<deadline;i++){
            const s=await status(p);
            if(s!=='unknown')return s;
            if(!p.waitForFunction)break;
            await p.waitForFunction(()=>[...document.querySelectorAll(
                '.user-nav .nav-figure,.user-nav .user-info,.user-nav .avatar,.login-dialog,.captcha-box,.user-nav .btn-login'
            )].some(e=>e.getClientRects().length),undefined,{timeout:350,polling:100}).catch(()=>false);
        }
        return 'unknown';
    }
    const initial=await ready(page);
    if(initial!=='ok')return {status:initial};
    const dest=new URL(args.url);
    if(dest.origin!==origin||dest.pathname!=='/web/geek/jobs'||dest.username||dest.password)throw Error('invalid search');
    const sameSearch=url=>{
        const u=new URL(url);
        if(u.origin!==dest.origin||u.pathname!==dest.pathname||u.hash!==dest.hash)return false;
        const params=target=>{
            const q=new URLSearchParams(target.search);
            if(q.getAll('page').length===1&&q.get('page')==='1')q.delete('page');
            q.sort();
            return q.toString();
        };
        return params(u)===params(dest);
    };
    if(op==='search'&&!args.advance){
        await guard();
        if(!sameSearch(await page.url()))await page.goto(dest.href,{waitUntil:'domcontentloaded',timeout:15000});
        const state=await ready(page);
        if(state!=='ok')return {status:state};
    }
    const actual=new URL(await page.url());
    if(actual.origin!==origin||actual.pathname!==dest.pathname)return {status:'scope',reason:'path'};
    for(const key of ["city","query","degree","experience","industry","salary","multiBusinessDistrict","scale","stage","jobType","page"]){
        if(actual.searchParams.has(key)&&!dest.searchParams.has(key))return {status:'scope',reason:'extra_parameter',field:key};
    }
    for(const [key,val] of dest.searchParams){
        if(key==='page'&&val==='1'&&!actual.searchParams.has('page')) continue;
        if(actual.searchParams.getAll(key).length!==1||actual.searchParams.get(key)!==val)return {status:'scope',reason:'parameter',field:key};
    }
    let scope,matched=false;
    for(let i=0;i<16;i++){
    const st=await status(page);
    if(st!=='ok') return {status:st};
    scope=await page.evaluate(({city,city_labels,word})=>{
        const visible=e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible';
        const edits=[...document.querySelectorAll('input')].filter(visible);
        const top=(document.querySelector('.filter-condition')||document.body).innerText.split('职位描述')[0].slice(0,1500);
        const cities=[...document.querySelectorAll('.city-label.active,.cur-city-label')].filter(visible).map(e=>e.innerText.trim());
        const fields=[...top.matchAll(/(学历要求|工作经验|公司行业|薪资待遇|工作区域|公司规模|融资阶段|求职类型)\s*[（(](\d+)[)）]/g)];
        const options=document.querySelectorAll('.filter-condition .select-list a[ka^="sel-industry-"]');
        const industries=options.length?[...options].filter(e=>e.classList.contains('active')).map(e=>e.textContent.trim().slice(0,48)).slice(0,4):null;
        const labels = city_labels?.includes(city) ? city_labels : [city, city+'市'];
        return {city:(cities.length?cities:top.split(/\s+/)).some(s=>labels.includes(s)),word:edits.some(e=>e.value===word),industries,
            filters:Object.fromEntries(fields.map(m=>[m[1],Number(m[2])]))};
    },args);
    const keys=new Set([...Object.keys(scope.filters),...Object.keys(args.filters)]);
    if(scope.city&&scope.word&&[...keys].every(k=>scope.filters[k]===args.filters[k])){matched=true; break}
    await changed(page,170);
    }
    if(!matched)return {status:'scope',reason:'rendered_filters',scope};
    if(args.checkOnly){
        if(args.job){
            const row=await page.evaluate(extract,{mode:'preview'});
            if(!row||row.url!==args.job||row.jd!==args.jd||row.clipped)return {status:'changed'};
        }
        return {status:await status(page)};
    }
    if(op==='search'){
        let last='', repeats=0;
        const prior=args.advance||[];
        const ids=cards=>[...new Set(cards.filter(c=>validJob(c.url)&&c.title).map(c=>c.url))];
        const extendsPrior=links=>prior.every((u,i)=>u===links[i]);
        const ended=()=>page.evaluate(()=>[...document.querySelectorAll('.job-list-container > *:not(.rec-job-list)')].some(e=>e.getClientRects().length && /^(没有更多(了|职位)?|没有更多职位了|已加载全部|已经到底了|到底了)[~～！!。]*$/.test(e.innerText.trim())));
        if(prior.length){
            const listed=await page.evaluate(extract,{mode:'list'});
            const current=ids(listed.cards);
            if(!extendsPrior(current))return {status:'reordered'};
            if(current.length===prior.length&&!await ended()){
                const state=await status(page);
                if(state!=='ok')return {status:state};
                await guard();
                const moved=await page.evaluate(url=>{
                    const links=[...document.querySelectorAll('.job-list-container .job-card-box a[href*="/job_detail/"]')].filter(e=>e.getClientRects().length);
                    const tail=links.at(-1);
                    if(!tail||tail.origin+tail.pathname!==url)return false;
                    tail.closest('.job-list-container').scrollIntoView({block:'end',behavior:'instant'});
                    return true;
                },prior.at(-1));
                if(!moved)return {status:'no_tail'};
            }
        }
        for(let i=0;i<40;i++){
            const s=await status(page);
            if(s!=='ok')return {status:s};
            const list=await page.evaluate(extract,{mode:'list'});
            const stamp=JSON.stringify([list.cards.map(c=>[c.url,c.title]),list.page,list.empty,list.more]);
            const links=ids(list.cards);
            if(prior.length && links.length && !extendsPrior(links))return {status:'reordered'};
            const hasJobs=links.length>0;
            const empty=list.empty&&!list.cards.length;
            repeats=stamp===last?repeats+1:0;
            const hole=list.cards.some(c=>!validJob(c.url)||!c.title);
            if(repeats>=(hole?2:1) && (hasJobs||empty)){
                if(hasJobs && list.empty)return {status:'unstable'};
                if(await page.url()!==actual.href)return {status:'scope'};
                if(await ended())list.more=false;
                if(prior.length && links.length<=prior.length && list.more!==false){
                    await changed(page,240);
                    continue;
                }
                const observed=await measure(page);
                return {status:observed.limited?'blocked':'ok',list,scope,observed};
            }
            last=stamp;
            await changed(page,240);
        }
        return {status:prior.length?'growth_unconfirmed':'unstable'};
    }
    if(!validJob(args.job))throw Error('bad job URL');
    const list=await page.evaluate(extract,{mode:'list'});
    const card=list.cards.find(c=>c.url===args.job);
    if(!card)return {status:'missing'};
    let p=page, priorBody=null;
    const bodyKey=s=>(s||'').normalize('NFKC').replace(/\s/g,'');
    const mode=args.detail?'detail':'preview';
    const good=async()=>{
        const a=await status(p);
        if(a!=='ok')return a;
        if(!args.detail && await page.url()!==actual.href)return 'scope';
        if(args.detail && (await p.url()).split(/[?#]/)[0]!==args.job)return 'mismatch';
        return 'ok';
    };
    if(args.confirmOnly){
        const r=await page.evaluate(extract,{mode:'preview'});
        return {status:r?.url===args.job && !r.clipped && r.jd===args.jd && r.title===card.title?'ok':'changed'};
    }
    if(args.detail){
        const st=await status(page);
        if(st!=='ok')return {status:st};
        await guard();
        p=await task.newPage();
        await guard();
        await p.goto(args.job,{waitUntil:'domcontentloaded',timeout:14000});
        const state=await ready(p);
        if(state!=='ok')return {status:state};
    }else{
        const current=await page.evaluate(extract,{mode});
        if(current?.url!==args.job){
            priorBody=bodyKey(current?.jd);
            await guard();
            const click=await page.evaluate(url=>{
                const a=[...document.querySelectorAll('a[href*="/job_detail/"]')].find(e=>e.getClientRects().length&&e.origin+e.pathname===url&&e.closest('.job-card-wrapper,.job-card-box,.job-list-item'));
                const node=a?.closest('.job-card-wrapper,.job-card-box,.job-list-item')?.querySelector('.job-info,.job-area');
                if(!node||node.closest('a,button'))return null;
                node.scrollIntoView({block:'center',behavior:'instant'});
                const r=node.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
                const target=document.elementFromPoint(x,y);
                return target&&node.contains(target)&&!target.closest('a,button,[role=button]')?{x,y}:null;
            },args.job);
            if(!click)return {status:'no_preview'};
            const st=await status(page);
            if(st!=='ok')return {status:st};
            // Click a verified non-interactive area of the job card, never a contact button.
            await guard();
            const clicked=await page.evaluate(({x,y,url})=>{
                const target=document.elementFromPoint(x,y);
                const box=target?.closest('.job-card-wrapper,.job-card-box,.job-list-item');
                if(!box||!target.closest('.job-info,.job-area')||target.closest('a,button,[role=button]'))return false;
                if(![...box.querySelectorAll('a[href*="/job_detail/"]')].some(a=>a.origin+a.pathname===url))return false;
                target.click();return true;
            },{...click,url:args.job});
            if(!clicked)return {status:'no_preview'};
        }
    }
    let row=null, previous='', reloaded=false;
    // After a card switch, the matching description may arrive well after the header.
    // Poll local page state only, without generating another navigation.
    const deadline=Date.now()+17000;
    let repeats=0;
    for(let i=0;i<64 && Date.now()<deadline;i++){
        const st=await good();
        if(st!=='ok')return {status:st};
        const r=await p.evaluate(extract,{mode});
        if(!args.detail && !r && !reloaded && i>=3){
            const retry=await p.evaluate(url=>{
                const box=document.querySelector('.job-detail-container');
                const button=box?.querySelector('.data-fresh-btn');
                const selected=document.querySelector('.job-card-wrap.active a[href*="/job_detail/"]');
                return !!(button?.getClientRects().length && button.innerText.trim()==='点击重新加载' &&
                    box.innerText.includes('数据加载失败') && selected && selected.origin+selected.pathname===url);
            },args.job);
            if(retry){
                const beforeReload=await good();
                if(beforeReload!=='ok')return {status:beforeReload};
                await guard();
                await p.click('.job-detail-container .data-fresh-btn',{timeout:4000});
                reloaded=true;
                previous='';
                i=0;
                continue;
            }
        }
        // A matching link and header can appear before the old JD has been replaced.
        if(r?.url===args.job && r.jd && bodyKey(r.jd)!==priorBody && r.title && JSON.stringify(r)===previous){row=r; break}
        repeats=JSON.stringify(r)===previous?repeats+1:0;
        previous=JSON.stringify(r);
        await changed(p,repeats>4?550:220);
    }
    if(reloaded&&!row)return {status:'load_failed',reloaded:true};
    if(!row||row.clipped||/(?:…|\.\.\.|展开全部|查看更多)$/.test(row.jd)){
        if(args.detail){await guard();await p.close();}
        return {status:args.detail?'incomplete':'no_preview'};
    }
    const headers=[];
    let titleClipped=false;
    for(const field of ['title','salary']){
        const state=await good();
        if(state!=='ok')return {status:state};
        await guard();
        const box=await p.evaluate(({mode,selector,value})=>{
            const root=mode==='detail'?document:document.querySelector('.job-detail-box,.job-detail-container,.job-info-right,.job-detail-panel');
            const el=[...(root?.querySelectorAll(selector)||[])].find(n=>n.getClientRects().length&&n.innerText.trim()===value);
            if(!el)return null;
            el.scrollIntoView({block:'center',behavior:'instant'});
            const r=el.getBoundingClientRect();
            if (r.x<1||r.y<1||r.right>=innerWidth-2||r.bottom>=innerHeight-2||!el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)))return null;
            return {layout:[innerWidth,innerHeight,devicePixelRatio,scrollX,scrollY],x:Math.floor(r.x+scrollX),y:Math.floor(r.y+scrollY),width:Math.ceil(r.width),height:Math.ceil(r.height),truncated:getComputedStyle(el).textOverflow==='ellipsis'&&el.scrollWidth>el.clientWidth+1};
        },{mode,selector:row.areas[field],value:row[field]});
        if(box){
            if(field==='title')titleClipped=box.truncated;
            delete box.truncated;
            await guard();
            const layout=box.layout;
            delete box.layout;
            if(JSON.stringify(layout)!==JSON.stringify(await viewport(p)))return {status:'changed'};
            await p.screenshot({path:args.base+'-'+field+'.png',clip:box,scale:'css'});
            if(JSON.stringify(layout)!==JSON.stringify(await viewport(p)))return {status:'changed'};
            headers.push(field);
        }
    }
    const frames=[];
    for(let i=0;i<30;i++){
        const st=await good();
        if(st!=='ok')return {status:st};
        const last=frames.at(-1);
        const offset=last?last.offset+last.height-64:0;
        await guard();
        const box=await p.evaluate(({mode,offset,selector})=>{
            const root=mode==='detail'?document:document.querySelector('.job-detail-box,.job-detail-container,.job-info-right,.job-detail-panel');
            const jd=[...(root?.querySelectorAll(selector)||[])].find(n=>n.getClientRects().length);
            if(!jd)return null;
            if(!jd.closest('.job-detail-container'))jd.scrollIntoView({block:'start',behavior:'instant'});
            // Narrow viewports may clip the right part of an otherwise valid JD.
            const bounds=jd.getBoundingClientRect();
            const right=document.documentElement.clientWidth;
            if(bounds.right>right-2||bounds.left<0)
                window.scrollBy({left:bounds.right-right+4,behavior:'instant'});
            let sc=jd.parentElement;
            while(sc && sc!==document.body && !(sc.scrollHeight>sc.clientHeight+2&&/auto|scroll/.test(getComputedStyle(sc).overflowY)))sc=sc.parentElement;
            const panel=sc&&sc!==document.body?sc:null;
            const top=panel?Math.max(0,panel.getBoundingClientRect().top):0;
            const header=root.querySelector('.job-detail-header');
            const safeTop=panel ? top+(header?.getBoundingClientRect().height||0)+16 : 165;
            const delta=jd.getBoundingClientRect().top+offset-safeTop;
            (panel||window).scrollBy({top:delta,behavior:'instant'});
            const r=jd.getBoundingClientRect();
            const end=panel?Math.min(innerHeight,panel.getBoundingClientRect().bottom):innerHeight;
            const x=Math.floor(r.x),y=Math.round(r.y+offset),width=Math.ceil(r.width);
            const height=Math.min(Math.round(r.height)-offset,Math.floor(end-y)-2);
            if(x<0||y<top-1||x+width>innerWidth||height<1)return null;
            for(const k of [.1,.5,.9]){
                if(!jd.contains(document.elementFromPoint(x+k*width,y+1))||!jd.contains(document.elementFromPoint(x+k*width,y+height-1)))return null;
            }
            return {layout:[innerWidth,innerHeight,devicePixelRatio,scrollX,scrollY],x:x+scrollX,y:y+scrollY,width,height,offset,total:Math.round(r.height)};
        },{mode,selector:row.areas.jd,offset});
        if(!box || box.total>30000 || (last && box.total!==last.total))break;
        const healthy=await good();
        if(healthy!=='ok')return {status:healthy};
        const before=await p.evaluate(extract,{mode});
        if(JSON.stringify(before)!==JSON.stringify(row))return {status:'changed'};
        const {x,y,width,height}=box;
        await guard();
        const layout=box.layout;
        delete box.layout;
        if(JSON.stringify(layout)!==JSON.stringify(await viewport(p)))return {status:'changed'};
        await p.screenshot({path:args.base+'-'+i+'.png',clip:{x,y,width,height},scale:'css'});
        if(JSON.stringify(layout)!==JSON.stringify(await viewport(p)))return {status:'changed'};
        frames.push(box);
        if(offset+height>=box.total || height<=64)break;
    }
    await guard();
    const final=await good();
    if(final!=='ok')return {status:final};
    const after=await p.evaluate(extract,{mode});
    const observed=await measure(p);
    if(observed.limited)return {status:'blocked'};
    if(args.detail){await guard();await p.close();}
    if(JSON.stringify(after)!==JSON.stringify(row))return {status:'changed'};
    const last=frames.at(-1);
    if(!last||last.offset+last.height!==last.total)return {status:'incomplete'};
    delete row.areas;
    return {status:'ok',mode,row,frames,card,headers,observed,titleClipped,reloaded};
}
