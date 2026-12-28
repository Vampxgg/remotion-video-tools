// Executed by the bundled ego-browser nodejs runtime, not by a browser website.
const name = cfg.space.name, op = cfg.operation, args = cfg.args;
const found = (await listTaskSpaces()).filter(t=>t.name===name);
const resume=op==='resume' && found.length===1 && found[0].ownership==='agentDelegatedToUser' && (found[0].id??found[0].spaceId)===cfg.space.id;
if(found.length && cfg.space.id!==undefined && (found[0].id??found[0].spaceId)!==cfg.space.id) throw Error('space mismatch');
if (found.length>1 || (found.length && found[0].ownership!=='agent' && !resume))
    throw Error('Space ownership changed; paused');
if (!found.length && (op!=='open' || cfg.space.id!==undefined))
    throw Error('Missing bound Space');
const task = resume ? await takeOverTaskSpace(name) : found.length ? await useTaskSpace(name) :
    await createTaskSpace(name);
const page=task.page('p1');
const tab=(await task.tabs()).find(t=>t.label==='p1');
if(!tab || tab.openedBy!=='agent' || !tab.targetId) throw Error('not managed');
if (cfg.space.id!==undefined && (task.spaceId!==cfg.space.id || tab.targetId!==cfg.space.target))
    throw Error('Space or page changed');
const emit = x=>console.log('BOSSv1:'+JSON.stringify(x));
if (op==='login') {
    if(!/^https:\/\/(www\.)?zhipin\.com\//.test(await page.url()))
        throw Error('Space or page changed');
    await task.handOff();
    emit({status:'handoff'});
} else if (op==='open') {
    emit({id:task.spaceId,target:tab.targetId,owner:task.ownership});
} else if (['home','check','resume'].includes(op)) {
    const boss=url=>/^https:\/\/(www\.)?zhipin\.com\//.test(url);
    if(op==='home') {
        const current=await page.url();
        if (!current.startsWith('chrome://new') && current!=='about:blank')
            throw Error('not an unused test page');
        await page.goto('https://www.zhipin.com/',{waitUntil:'domcontentloaded',timeout:18000});
    }
    let status='unknown';
    for(let i=0;i<10;i++){
        if(!boss(await page.url())){status='off_site';break}
        status=await page.evaluate(collectVisible,{mode:'status'});
        if(status!=='unknown')break;
        const login=await page.evaluate(()=>[...document.querySelectorAll('button,a')].some(el=>el.getClientRects().length && /^登录(\s*[/注册]+)?$/.test(el.innerText.trim())));
        if(login){status='login';break}
        await page.waitForFunction(()=>document.querySelector('.user-nav .nav-figure,.user-nav .user-info,.user-nav .user-name,.nav-figure img,.login-dialog,.captcha-box,.user-nav .btn-login')!==null,undefined,{timeout:700}).catch(()=>false);
    }
    // Only classify already displayed warnings. Do not navigate, log body text, or retry.
    let block_reason=null,signal_location=null;
    if(status==='blocked'){
        try {
            block_reason=await page.evaluate(collectVisible,{mode:'block_reason'});
            signal_location=await page.evaluate(collectVisible,{mode:'block_location'});
        } catch {
            block_reason='unknown_warning';
        }
    }
    if(status!=='ok') await task.handOff();
    emit({status,handedOff:status!=='ok',block_reason,signal_location});
} else if (op==='search' || op==='capture') {
    const out=await sampleJob(task,page,op,args,collectVisible);
    if(out.status==='login'||out.status==='blocked'||out.status==='off_site'||out.status==='unknown') await task.handOff();
    const fs=await import('node:fs/promises');
    await fs.writeFile(cfg.reply,JSON.stringify(out),{flag:'wx'});
    emit({stored:true});
} else throw Error('unsupported operation');
