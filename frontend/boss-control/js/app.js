import {api,post,authenticate} from './api.js';
import {state} from './state.js';
import {el,toast} from './components/ui.js';
import * as overview from './pages/overview.js';
import * as proxies from './pages/proxies.js';
import * as imports from './pages/imports.js';
import * as checks from './pages/checks.js';
import * as workers from './pages/workers.js';
import * as historyPage from './pages/history.js';
const pages={overview:['运行总览','◫',overview],proxies:['代理池','⇄',proxies],imports:['导入更新','↥',imports],checks:['检测任务','◎',checks],workers:['Worker 管理','▦',workers],history:['操作历史','◷',historyPage]};
let seq=0,polling,checking=false;
const ctx={render,navigate,refresh,toast,queue:async(path,body)=>{const r=await post(path,body);toast('已创建后台操作 '+r.operation_id.slice(0,10));await refresh();return r;}};
function navigate(page){state.page=pages[page]?page:'overview';history.replaceState(null,'','#'+state.page);render();void refresh();}
function render(){
 document.querySelector('#page-title').textContent=pages[state.page][0];
 document.querySelector('#navigation').replaceChildren(...Object.entries(pages).map(([key,[label,icon]])=>el('a',{href:'#'+key,class:state.page===key?'active':'',onclick:event=>{event.preventDefault();navigate(key);}},el('span',{},icon),label)));
 document.querySelector('#connection').textContent=state.overview.database?'PostgreSQL 已连接':'数据库未就绪';
 document.querySelector('#connection').className='pill '+(state.overview.database?'good':'warn');
 document.querySelector('#notice').replaceChildren(...(!state.overview.database?[el('div',{class:'notice'},state.overview.message||'数据库尚未连接。请检查项目 DB_* 配置并运行数据库迁移。')]:[]),...(state.overview.configuration_drift?[el('div',{class:'notice'},'发现运行配置被外部修改。请导入正确文件，在预览中确认接管后再应用。')]:[]));
 document.querySelector('#content').replaceChildren(pages[state.page][2].render(ctx));
}
async function refresh(){
  const token=++seq,page=state.page;
  try{
    if(page==='workers'){
      const w=await api('/workers');
      const proxies=state.proxies.revision===w.revision?state.proxies:await api('/proxies');
      if(token!==seq)return;
      state.overview={...state.overview,database:true,configuration_drift:w.configuration_drift};
      state.workers=w;state.proxies=proxies;
      if(w.runtime&&Date.now()/1000-w.runtime.time>15)state.workers.error='运行快照已过期';
    }else{
      const overview=await api('/overview');
      const results=overview.database?await Promise.all([api('/proxies'),api('/history'+(page==='history'?historyPage.query():'')),page==='checks'?api('/checks'):null]):null;
      if(token!==seq)return;
      state.overview=overview;
      if(results){
        [state.proxies,state.history]=results;
        if(results[2])state.checks=results[2].results;
        state.operation=state.history.operations.find(o=>o.id===overview.operation_id)||state.history.operations[0]||null;
      }
    }
    const editing=['INPUT','SELECT','TEXTAREA'].includes(document.activeElement?.tagName);
    if(page==='workers'||(page!=='imports'&&!editing))render();
  }catch(error){
    if(token!==seq)return;
    if(page==='workers'){
      state.workers={...state.workers,runtime:null,error:error.message};
      state.overview.database=false;render();
    }
    toast(error.message);
    if(error.status===401){clearInterval(polling);document.querySelector('#connection').textContent='会话已过期';}
  }
}
let ticks=0;
async function tick(){
  if(checking)return;
  checking=true;
  try{
    if(state.page==='workers'&&workers.pending().length){await workers.poll(ctx);render();}
    if(++ticks%3===0)await refresh();
  }catch(e){toast(e.message);}finally{checking=false;}
}
try{await authenticate();state.page=pages[location.hash.slice(1)]?location.hash.slice(1):'overview';await refresh();render();polling=setInterval(tick,1000);}
catch(error){document.querySelector('#content').replaceChildren(el('div',{class:'panel'},el('h2',{},'打开本机控制台'),el('p',{},error.message),el('p',{class:'muted'},'请运行 scripts/start_boss_control.ps1，启动器会打开经过认证的页面。')));}
