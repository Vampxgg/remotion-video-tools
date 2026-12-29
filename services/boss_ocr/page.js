({mode, index}) => {
 const visible=e=>!!e && !!e.getClientRects().length && getComputedStyle(e).visibility!=="hidden";
 const all=(e,s)=>[...e.querySelectorAll(s)].filter(visible);
 const one=(e,s)=>all(e,s)[0];
 const txt=(e,s)=>one(e,s)?.innerText.trim()||null;
 const tags=(e,s)=>[...new Set(all(e,s).map(t=>t.innerText.trim()).filter(Boolean))];
 const challenge='.verify-dialog,.captcha-box,.geetest_panel,iframe[src*="captcha"],iframe[src*="/verify/"]';
 const classifyWarning=()=>{
   if(one(document,challenge))return "verification_control";
   const body=document.body?.innerText||"";
   const pattern=/安全验证|完成验证|访问频繁|访问过于频繁|账号受限|账号异常|访问被限制|操作频繁|当前访问存在异常|拒绝访问/g;
   const matches=body.match(pattern)||[];
   if(!matches.length)return "none";
   // A JD paragraph can contain numerous <br> children. Count only matches inside
   // a unique, identified job body and keep all ambiguous or mixed cases on hold.
   const bodies=all(document,'.job-detail-body p.desc,.job-sec-text,.job-description');
   if(bodies.length!==1)return "page_or_dialog";
   const jd=bodies[0];
   if(jd.closest('dialog,[role="dialog"],[aria-modal="true"],.dialog,.modal')||
      one(jd,'iframe,button,input,dialog,[role="dialog"],[role="alert"],[aria-modal="true"],.dialog,.modal'))return "page_or_dialog";
   const text=jd.innerText||"";
   const local=text.match(pattern)||[];
   if(matches.length!==local.length||!matches.every((v,i)=>local[i]===v))return "page_or_dialog";
   return "job_description";
 };
 if(mode==="block_location")return classifyWarning();
 const status=()=>{
   const text=document.body?.innerText || "";
   const block=reason=>mode==="block_reason"?reason:"blocked";
   // A verification prompt must never downgrade an explicit denial or rate limit.
   if(/账号受限|账号异常|账号已被限制|账号被封禁|访问被限制|当前访问存在异常|拒绝访问/.test(text))return block("restriction_text");
   if(/访问频繁|访问过于频繁|操作频繁/.test(text))return block("frequency_text");
   if(one(document,challenge))return block("verification_element");
   if(location.pathname==="/web/passport/zp/verify.html")return block("verification_page");
   // Only exclude unambiguous work qualifications in the one identified JD.
   if(/安全验证|完成验证/.test(text)){
     const rest=text.replace(/具备车载网络安全验证经验/g,"");
     const jobOnly=classifyWarning()==="job_description" &&
       !/安全验证|完成验证(?!报告)|请[^。；\n]{0,12}完成验证/.test(rest) &&
       !one(document,'[aria-modal="true"],dialog[open],[role="dialog"],[role="alert"]');
     if(!jobOnly)return block("verification_text");
   }
   if(mode==="block_reason")return null;
   if(one(document,'.login-dialog,.sign-wrap-v2,.login-register,.login-box,.user-nav .btn-login,.nav-login .btn-login')||/请先登录|扫码登录|登录后查看完整/.test(text))return "login";
   return one(document,'.user-nav .nav-figure,.user-nav .user-info,.nav-figure img,.user-nav a[href*="resume"],.user-nav a[href*="/web/geek/chat"],.user-nav .user-name,.user-nav .avatar')?"ok":"unknown";
 };
 if(mode==="status"||mode==="block_reason")return status();
 const areas={
   title:".job-name,.job-title,.job-banner h1,.job-detail-info h1,h1",
   salary:".salary,.job-salary,.salary-text",
   company:".job-card-footer a[href*='/gongsi/'] .boss-name,.company-name,.boss-name .company,.company-info .name,.company-info h2",
   city:".job-header-info .tag-list li:first-child a,.company-location,.job-area,.text-city,.job-location,.job-area-wrapper,.area",
   conditions:".job-info .tag-list,.job-card-body .tag-list,.job-limit,.job-banner .text-experiences,.job-banner .text-degree,.job-detail-info .job-info",
   skills:".job-detail-body .job-label-list,.job-keyword-list,.job-skills,.job-tags,.job-card-footer .tag-list",
   jd:".job-detail-body p.desc,.job-sec-text,.job-description,.job-detail-body,.job-detail .text",
   industry:".company-industry",scale:".company-scale",stage:".company-stage",
   benefits:".job-welfare,.job-benefits,.tag-container-inner"
 };
 const row=e=>{
   const geo=(txt(e,areas.city)||"").split(/[·•]/).map(v=>v.trim());
   const cond=tags(e,".job-info .tag-list li,.job-card-body .tag-list li,.job-limit span,.job-header-info .tag-list li span,.text-experience,.text-experiences,.text-degree,.job-detail-info .job-info span,.job-labels span");
   const ct=tags(e,".company-info .tag-list li,.company-tag-list li,.sider-company p,.company-info .company-tags span");
   const dt=txt(e,'.job-publish-time,.publish-time')?.match(/(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})/);
   const companyLink=one(e,e===document?".sider-company a[href*='/gongsi/'],.company-info a[href*='/gongsi/']":".job-card-footer a[href*='/gongsi/']");
   return {company_url:companyLink?.pathname,title:txt(e,'.job-name')||txt(e,areas.title),company:(companyLink?.innerText.trim() || txt(e,e===document?".sider-company .company-info .name,.company-info h2,.sider-company .company-name":areas.company)),salary:txt(e,areas.salary),
    city:geo[0],district:geo[1],business:geo[2],
    degree:cond.find(v=>/学历|大专|本科|硕士|博士|中专|初中|高中|中技/.test(v)),
    experience:cond.find(v=>/经验|应届|在校|\d年/.test(v)),labels:cond,
    industry:txt(e,areas.industry)||ct.find(v=>!/(人(?:以上|以下)?$|融资|上市|轮|天使|阶段|公司基本信息)/.test(v)),
    scale:txt(e,areas.scale)||ct.find(v=>/人(?:以上|以下)?$/.test(v)),stage:txt(e,areas.stage)||ct.find(v=>/融资|上市|轮|天使/.test(v)),
    logo:one(e,'.job-card-footer a[href*="/gongsi/"] .boss-logo img,.company-logo img,.company-info img,.company-logo-box img')?.src?.split("?")[0],
    benefits:tags(e,'.job-benefits li,.job-welfare span,.tag-container-inner span,.job-welfare li'),
    skills:tags(e,'.job-detail-body .job-label-list li,.job-keyword-list li,.job-skills span,.job-tags .skill,.job-card-footer .tag-list li'),
    published:dt?dt[1]+"-"+dt[2].padStart(2,"0")+"-"+dt[3].padStart(2,"0"):null};
 };
 const preview=".job-detail-box,.job-detail-container,.job-info-right,.job-detail-panel";
 const card=".job-card-wrapper,.job-card-box,.job-list-item,.job-card,.job-primary,.job-item";
 if(mode==="list"){
   const cards=[],seen=new Set();
   // Keep holes in DOM order. Never append a synthetic tail card.
   const root=one(document,'.job-list-container')||document;
   const wrappers='.job-card-wrapper,.job-list-item,.job-card-box';
   for(const el of all(root,wrappers+',a[href*="/job_detail/"]')){
     if(el.closest(preview+",.job-recommend,.recommend-list,aside,footer"))continue;
     const parent=el.closest(".job-card-wrapper,.job-list-item")||el.closest(card)||el.closest("li")||el;
     if(root===document && parent===el && !el.matches(wrappers) && !el.matches('.job-name'))continue;
     if(seen.has(parent))continue;
     seen.add(parent);
     const a=parent.matches('a[href*="/job_detail/"]')?parent:one(parent,'a[href*="/job_detail/"]');
     cards.push({...row(parent),url:a?a.origin+a.pathname:null});
   }
   const next=one(document,'.options-pages .next,.ui-page .next,.page .next,.pagination .next,.page-next,.btn-next,[aria-label="下一页"],a[rel="next"]');
   const disabled=':disabled,.disabled,.is-disabled,[disabled],[aria-disabled="true"]';
   const empty=!!one(document,'.job-empty,.search-no-result,.job-list-empty,.search-empty')||/没有找到相关职位|暂无相关职位|没有符合条件的职位/.test(document.body.innerText);
   return {cards,empty,hasPreview:!!one(document,preview),
     more:next?!next.matches(disabled)&&!next.parentElement.matches(disabled):null,
     page:Number(txt(document,'.options-pages .selected,.ui-page .cur,.pagination [aria-current=page]'))||null};
 }
 const e=mode==="detail"?document:one(document,preview);
 if(!e)return null;
 if(one(e,'.job-detail-body p.desc')) areas.jd='.job-detail-body p.desc';
 const jd=one(e,areas.jd);
 if(!jd)return null;
 const link=one(e,'a[href*="/job_detail/"]');
 const bounds=jd.getBoundingClientRect();
 const clipped=jd.scrollHeight>jd.clientHeight+3 || (getComputedStyle(jd).webkitLineClamp!=="none" && jd.scrollHeight>bounds.height+1);
 return {...row(e),url:mode==="detail"?location.origin+location.pathname:link?link.origin+link.pathname:null,
   jd:jd.innerText.trim(),clipped,areas};
}
