export function el(tag,attrs={},...children){
  const node=document.createElement(tag);
  for(const [key,value] of Object.entries(attrs)){
    if(key.startsWith('on'))node.addEventListener(key.slice(2),value);
    else if(key==='class')node.className=value;
    else if(key==='checked'||key==='disabled')node[key]=value;
    else if(value!==null&&value!==undefined)node.setAttribute(key,String(value));
  }
  for(const child of children.flat())if(child!==null&&child!==undefined)node.append(child instanceof Node?child:document.createTextNode(String(child)));
  return node;
}
let toastTimer;
export function toast(message){const node=document.querySelector('#toast');node.textContent=message;node.hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>node.hidden=true,7000);}
export function button(label,action,style=''){return el('button',{class:style,onclick:async event=>{const target=event.currentTarget;target.disabled=true;try{await action();}catch(error){toast(error.message);}finally{target.disabled=false;}}},label);}
export function panel(title,...children){return el('section',{class:'panel'},title?el('h2',{},title):null,...children);}
export function pill(value,tone=''){return el('span',{class:'pill '+tone},value);}
export function time(value){return value?new Date(typeof value==='number'?value*1000:value).toLocaleString('zh-CN'):'未检测';}
export function short(value){return value?value.slice(0,10):'—';}
export function table(headers,rows){return el('div',{class:'table-wrap'},el('table',{},el('thead',{},el('tr',{},headers.map(h=>el('th',{},h)))),el('tbody',{},rows.length?rows.map(row=>el('tr',{},row.map(cell=>el('td',{},cell)))):el('tr',{},el('td',{colspan:headers.length},el('div',{class:'empty'},'暂无记录'))))));}
const labels={ok:'连通',failed:'失败',healthy:'健康',unhealthy:'失效',unknown:'未知',not_tested:'未检测',page_response:'首页响应',verification:'需要验证',login:'登录跳转',denied:'访问被拒',timeout:'超时',connection_error:'连接错误',candidate:'验证通过，待业务确认',account_restricted:'账号受限',unverified:'待验证',login_required:'需要登录',cooldown:'冷却中',recovering:'恢复中',succeeded:'已完成',running:'执行中',waiting:'等待处理',attention:'需要处理',cancelled:'已取消',recovered:'已恢复',interrupted:'已中断'};
export function status(value){return pill(labels[value]||value||'未知',['healthy','ok','succeeded','recovered'].includes(value)?'good':['failed','unhealthy','denied'].includes(value)?'bad':['waiting','attention','verification','login_required','cooldown'].includes(value)?'warn':'');}
