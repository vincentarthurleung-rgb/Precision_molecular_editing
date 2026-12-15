'use strict';
let batchId='', page=1, v2Settings, jobData, refreshId=0;
const titles={
 new:['01　/　DISCOVERY','检索与筛选','通过论文清单或主题检索获取文献，核对正文与补充材料。'],
 extract:['02　/　EXTRACTION','提取流水线','预览放行文献的版式，再启动实验提取、结构交叉比对与原子映射。'],
 conflicts:['03　/　REVIEW','审核与裁决','先解决结构分歧，再逐条核对实验依据与编辑位点。'],
 export:['04　/　DATASET','数据集导出','按论文 DOI 和底物骨架分组，避免关联样本跨集合泄漏。'],
 library:['WORKSPACE　/　LIBRARY','文献库','管理正文与补充材料，查阅来源和身份核对状态。'],
 settings:['WORKSPACE　/　SETTINGS','工作空间设置','下载和提取分别配置。保存设置不会自动启动任务。']
};
const labels={
 not_started:'未开始',running:'运行中',failed:'执行失败',completed:'已完成',dry_run_ready:'预览就绪',
 queued:'排队中',parsing:'解析 PDF',layout:'版式切片',experiment_node:'抽取实验',protocol_node:'识别通法',
 structure_node:'视觉识别',ocsr:'OCSR 交叉比对',mapping:'原子映射与校验',compile:'重新编译',done:'已完成',
 cross_verified_exact:'双路一致',structure_conflict:'结构分歧',cross_verified_connectivity_only:'手性待定',
 human_resolved:'人工裁决',unresolved:'结构未解析',reviewed:'已通过',excluded:'已剔除',draft:'待审阅',
 human_excluded:'人工剔除',human_review_required:'尚未人审',non_core:'非核心实验',structure_not_confirmed:'结构未确认',
 mapping_unavailable:'映射不可用',uncertain_outcome:'正负标签不确定',missing_eligibility_or_doi:'缺少放行依据或 DOI',
 off_target_reaction_class:'非目标反应类别',
 unverified_experiment_source:'原文证据不足',skeletal_editing:'骨架编辑',halogenation:'卤化',oxidation:'氧化',
 amination_nitration:'胺化 / 硝化',ch_activation:'C–H 活化',macrocyclization:'大环化',unclassified:'未分类'
};
const textOf=k=>Object.hasOwn(labels,k)?labels[k]:k;
const pathFor=(id=batchId)=>'/api/v2/jobs/'+encodeURIComponent(id);
const send=(url,data,method='POST')=>api(url,{method,body:JSON.stringify(data)});
const hide=(id,flag)=>$(id).hidden=flag;
const nums=n=>Number(n||0).toLocaleString('zh-CN');
const stats=items=>'<div class="metrics">'+items.map(([key,value])=>'<div><span>'+esc(key)+'</span><b>'+nums(value)+'</b></div>').join('')+'</div>';
const pill=(label,ok)=>'<span class="status '+(ok?'good':'warn')+'">'+esc(label)+'</span>';
const overview=safely(async()=>{
 const d=await api('/api/overview');
 const items=[['下载中',d.running_downloads,'jobs'],['待确认',d.borderline_triage,'review'],['可提取',d.ready_for_v2_jobs,'extract'],['提取中',d.running_v2,'extract'],['分歧',d.structure_conflicts,'conflicts']];
 $('#overview').innerHTML=items.map(([label,count,view])=>'<button data-go="'+view+'">'+label+'<b class="'+(count?'lit':'')+'">'+nums(count)+'</b></button>').join('');
});
document.addEventListener('click',e=>{
 const b=e.target.closest('[data-tab],[data-go]');
 if(b){if(b.closest('#overview'))batchId='';if(b.dataset.tab==='jobs'&&typeof closeJobDetail==='function')closeJobDetail();switchView(b.dataset.tab||b.dataset.go)}
});
function switchView(view){
 currentView=view;const seq=++refreshId;
 const group=['jobs','review'].includes(view)?'new':view==='records'?'conflicts':view;
 const [section,title,desc]=titles[group];
 $('#section-label').textContent=section;$('#page-title').textContent=title;$('#page-sub').textContent=desc;
 document.querySelectorAll('.view').forEach(el=>el.classList.toggle('active',el.id==='view-'+view));
 document.querySelectorAll('.nav').forEach(el=>el.classList.toggle('active',el.dataset.view===group));
 document.querySelectorAll('[data-tab]').forEach(el=>el.classList.toggle('active',el.dataset.tab===view));
 hide('#discover-tabs',group!=='new');hide('#audit-tabs',group!=='conflicts');
 hide('#batch-bar',true);hide('#no-batch',true);
 window.scrollTo(0,0);overview();
 if(view==='jobs'){if(typeof closeJobDetail==='function'&&!activeJob)closeJobDetail();refreshJobs()}
 if(view==='review')refreshReview();
 if(view==='library')refreshLibrary();
 if(view==='settings'){safely(loadSettings)();safely(loadV2Settings)();safely(loadSystemVersion)()}
 if(['extract','conflicts','records','export'].includes(view)){
  $('#view-'+view).classList.remove('active');
  safely(loadBatches)(seq);
 }
}
async function loadBatches(seq){
 const list=await api('/api/v2/eligible-jobs');
 if(seq!==refreshId)return;
 const all=currentView==='conflicts';
 const select=$('#batch');select.replaceChildren();
 if(all)select.add(new Option('全部任务',''));
 for(const j of list)select.add(new Option(j.jid+'  ·  '+j.papers+' 篇  ·  '+textOf(j.status),j.jid));
 if(!list.some(j=>j.jid===batchId))batchId=all?'':list[0]?.jid||'';
 select.value=batchId;
 hide('#batch-bar',false);
 if(!all&&!batchId){hide('#no-batch',false);return}
 $('#view-'+currentView).classList.add('active');
 await loadBatch();
}
$('#batch-refresh').onclick=()=>switchView(currentView);
$('#batch').onchange=safely(async()=>{batchId=$('#batch').value;await loadBatch()});
async function loadBatch(){
 page=1;jobData=null;
 $('#do-export').disabled=true;
 if(currentView==='records')return records();
 if(currentView==='conflicts')return refreshConflicts();
 if(currentView==='export'){
  $('#results').replaceChildren();
  if(!v2Settings)v2Settings=await api('/api/v2/settings');
  $('#kg').checked=v2Settings.drug_edit_kg;$('#parquet').checked=v2Settings.parquet;
 }
 await showProgress();
}
function budget(u){
 return '提取模型'+(u.enabled?'已开启':'已关闭')+' · 剩余 '+nums(u.remaining_calls)+' / '+nums(u.max_calls)+' 次调用，剩余 '+nums(u.remaining_tokens)+' / '+nums(u.max_total_tokens)+' tokens';
}
async function showProgress(){
 const id=batchId,seq=refreshId;
 if(!id)return;
 const d=await api(pathFor(id));
 if(seq!==refreshId||id!==batchId)return;
 jobData=d;
 if(currentView==='export'){showExport();return}
 if(currentView!=='extract')return;
 const u=d.model_usage,w=d.layout_summary.windows,c=d.counts,running=d.status==='running';
 $('#budget-info').textContent=budget(u);
 const choice=$('#batch').selectedOptions[0];
 if(choice)choice.textContent=choice.textContent.replace(/ · [^·]+$/,' · '+textOf(d.status));
 $('#run-status').innerHTML=pill(textOf(d.status),['dry_run_ready','completed'].includes(d.status));
 $('#dry-run').disabled=running;$('#v2-run').disabled=running||!u.enabled;
 $('#v2-run').title=u.enabled?'':'请先在工作空间设置中启用提取模型';
 $('#recompile').disabled=running||(!c.total&&d.status!=='completed');
 const pct=d.status==='completed'?100:Math.round(100*(d.completed_nodes||0)/Math.max(1,d.total_nodes||0));
 $('#progress').innerHTML='<div class="spread"><span>'+esc(textOf(d.stage||d.status))+' · 模型节点 '+nums(d.completed_nodes)+' / '+nums(d.total_nodes)+'</span><small>已调用 '+nums(u.calls)+' 次 · 实报 '+nums(u.actual_tokens)+' · 预留 '+nums(u.reserved_tokens)+' tokens</small></div>'+
 '<progress max="100" value="'+pct+'"></progress>'+(d.error?'<div class="notice">'+esc(d.error)+'</div>':'')+
 (d.logs.length?'<details><summary>执行日志</summary>'+d.logs.map(x=>'<p>'+esc(new Date(x.time).toLocaleTimeString())+'　'+esc(textOf(x.stage))+'</p>').join('')+'</details>':'');
 $('#layout-summary').innerHTML=w?'<div class="card"><h2>版式预览</h2>'+stats([['论文',d.layout_summary.papers],['通法',w.general_procedures],['实验条目',w.scope_entries],['图表',w.figure_table_windows],['排除谱图页',w.spectral_appendix_excluded]])+'</div>':'';
 $('#reaction-stats').innerHTML=stats([['总反应',c.total],['交叉一致',c.cross_verified],['结构分歧',c.conflicts],['已映射',c.mapped],['正样本',c.positive],['负样本',c.negative]]);
 $('#diagnostics').innerHTML=Object.keys(d.unresolved_fields).length?'<h3>需核查</h3>'+bars(d.unresolved_fields):'';
}
async function runAction(mode){
 const id=batchId;
 if(!id||!jobData)return;
 if(mode==='run'&&!confirm(budget(jobData.model_usage)+'。\n将向已配置的模型发送局部原文及裁剪图，确认启动提取？'))return;
 const preview=mode==='dry-run';
 const buttons=['#dry-run','#v2-run','#recompile','#batch'].map($);
 buttons.forEach(el=>el.disabled=true);
 $('#run-status').textContent=preview?'正在解析版式…':'正在提交…';
 try{
  const result=await send(pathFor(id)+(preview?'/dry-run':'/run'),preview?{}:{mode});
  toast(preview?'预览完成，未调用模型':result.started?'任务已提交':'任务已在运行');
 }finally{
  buttons.forEach(el=>el.disabled=false);
  if(batchId===id&&currentView==='extract')await showProgress();
  overview();
 }
}
for(const [id,mode] of [['dry-run','dry-run'],['v2-run','run'],['recompile','export_only']])$('#'+id).onclick=safely(()=>runAction(mode));
setInterval(safely(async()=>{
 if(document.hidden)return;
 await overview();
 if(['extract','export'].includes(currentView)&&jobData?.status==='running')await showProgress();
}),3000);
overview();

let querySeq=0,searchTimer;
const recordUrl=(rid,id=batchId)=>pathFor(id)+'/records/'+encodeURIComponent(rid);
const svgImg=(xml,alt)=>'<img alt="'+alt+'" src="data:image/svg+xml;charset=utf-8,'+encodeURIComponent(xml)+'">';
async function pair(el,r,id){
 const data=await api(recordUrl(r.reaction_id,id)+'/svg');
 if(el.isConnected&&batchId===id)el.innerHTML=svgImg(data.substrate_svg,'底物与编辑位点')+'<span>→</span>'+svgImg(data.product_svg,'产物');
}
function actionsFor(r){
 const reason=r.blocked_reason;
 return '<button data-review="approve" class="positive" '+(reason||r.review_status==='reviewed'?'disabled':'')+' title="'+esc(textOf(reason)||'确认通过，升格为严格档')+'">通过</button>'+
 '<button data-review="reject" class="negative" '+(r.review_status==='excluded'?'disabled':'')+'>剔除</button>'+
 (r.review_status==='draft'?'':'<button data-review="reset">重置</button>');
}
function bindReview(root,r,id,note){
 root.querySelectorAll('[data-review]').forEach(btn=>btn.onclick=safely(async()=>{
  const decision=btn.dataset.review;
  if(id!==batchId)return;
  root.querySelectorAll('[data-review]').forEach(b=>b.disabled=true);
  try{
   await send(recordUrl(r.reaction_id,id)+'/review',{decision,note:note?.value||'',annotation_sha256:r.annotation_sha256});
   $('#drawer').close();
   toast({approve:'已记录人工通过，可重新导出严格档',reject:'已从两档剔除，请重新导出',reset:'已重置人工审阅'}[decision]);
  }finally{
   if(note&&$('#drawer').open)$('#drawer').close();
   if(currentView==='records')await records();
  }
 }));
}
function detail(r,id){
 const box=$('#details'),fact=r.fact||{};
 box.innerHTML='<code>'+esc(r.reaction_id)+'</code><div class="pair"></div>'+
 '<p>珊瑚红表示底物编辑位点与反应中心键。</p><h3>实验依据</h3><b>'+esc(r.paper_doi)+'</b><blockquote>'+esc(fact.evidence_quote||'缺少引文')+'</blockquote>'+
 '<p>'+esc(r.conditions||'条件未报告')+'</p><p>'+esc(r.yield_literal||r.target_status)+' · '+esc(textOf(r.primary_class)||'未分类')+' · '+esc(r.sub_class)+'</p>'+
 '<p>'+r.provenance.map(p=>{
  const title=esc((p.role==='si'?'SI':'正文')+' 第 '+p.page+' 页 · 字符 '+p.start+'–'+p.end);
  return p.asset_id?'<a href="/api/files/'+encodeURIComponent(p.asset_id)+'?inline=true#page='+Number(p.page)+'" target="_blank" rel="noopener">'+title+' ↗</a>':title;
 }).join('<br>')+'</p>'+
 (r.blocked_reason?'<p class="notice">'+esc(textOf(r.blocked_reason))+'</p>':'')+
 '<details><summary>投料、结构、映射与完整证据</summary><pre>'+esc(JSON.stringify(r,null,2))+'</pre></details>'+
 '<label>审阅备注<textarea maxlength="1000" id="audit-note"></textarea></label><div class="actions">'+actionsFor(r)+'</div>';
 $('#audit-note').value=r.note||'';
 bindReview(box,r,id,$('#audit-note'));$('#drawer').showModal();safely(pair)(box.querySelector('.pair'),r,id);
}
$('#close-drawer').onclick=()=>$('#drawer').close();
async function records(){
 const id=batchId,seq=++querySeq;
 if(!id)return;
 const params=new URLSearchParams({filter:$('#rf').value,positive:$('#rp').value,q:$('#rq').value.trim(),page,page_size:10});
 const body=$('#reaction-table tbody');body.replaceChildren();
 const result=await api(pathFor(id)+'/records?'+params);
 if(seq!==querySeq||batchId!==id||currentView!=='records')return;
 if(!result.items.length&&page>1){page--;return records()}
 if(!result.items.length)body.innerHTML='<tr><td colspan="5" class="empty">没有匹配的反应。请检查筛选条件或先完成提取。</td></tr>';
 for(const r of result.items){
  const tr=document.createElement('tr');
  const tag=r.is_positive===true?'+ ':r.is_positive===false?'− ':'? ';
  tr.innerHTML='<td><button class="plain rid" title="'+esc(r.reaction_id)+'">'+esc(r.reaction_id.slice(0,13))+'…</button><small>'+esc(r.paper_doi)+'</small></td>'+
   '<td><button class="pair" aria-label="查看反应详情"></button></td><td>'+esc(textOf(r.primary_class)||'未分类')+'<small>'+esc(r.sub_class)+'</small><b>'+esc(tag+(r.yield_literal||r.target_status))+'</b></td>'+
   '<td>'+pill(textOf(r.structure_status),['human_resolved','cross_verified_exact'].includes(r.structure_status))+'<small>'+esc(textOf(r.review_status))+'</small></td><td><div class="row-actions">'+actionsFor(r)+'</div></td>';
  body.append(tr);
  tr.querySelectorAll('.pair,.rid').forEach(el=>el.onclick=()=>detail(r,id));
  bindReview(tr,r,id);
  safely(pair)(tr.querySelector('.pair'),r,id);
 }
 $('#r-total').textContent='共 '+result.total+' 条 · 第 '+page+' / '+Math.max(1,Math.ceil(result.total/10))+' 页';
 $('#prev').disabled=page===1;$('#next').disabled=page*10>=result.total;
}
$('#prev').onclick=safely(async()=>{page--;await records()});
$('#next').onclick=safely(async()=>{page++;await records()});
for(const id of ['rf','rp','rq'])$('#'+id).oninput=()=>{
 clearTimeout(searchTimer);page=1;searchTimer=setTimeout(safely(records),180);
};

function bars(counts){
 const max=Math.max(1,...Object.values(counts));
 return Object.entries(counts).map(([k,n])=>'<div class="bar"><span>'+esc(textOf(k))+'</span><i><b style="width:'+Math.round(n*100/max)+'%"></b></i><strong>'+nums(n)+'</strong></div>').join('');
}
const tier=()=>$('input[name=tier]:checked').value;
function showExport(){
 const s=jobData?.exports[tier()],out=$('#results');
 $('#do-export').disabled=!jobData||jobData.status==='running'||!jobData.counts.total;
 if(!s){
  out.innerHTML='<div class="card empty">'+(jobData?.counts.total?'此档位还没有可下载的数据集。':'暂无反应，请先完成提取。')+'</div>';return;
 }
 const files={dataset_jsonl:'数据集 JSONL',dataset_parquet:'Parquet',summary_json:'统计 JSON',excluded_jsonl:'拦截记录',kg_zip:'DrugEdit-KG ZIP'};
 const groups={skeletal_editing:0,halogenation:0,oxidation:0,amination_nitration:0,ch_activation:0,macrocyclization:0,...s.classes};
 out.innerHTML='<div class="card"><h2>导出结果</h2>'+stats([['已导出',s.samples],['正样本',s.positive],['负样本',s.negative],['被拦截',s.excluded]])+
 '<div class="actions">'+s.artifacts.map(k=>'<a class="download" download href="'+pathFor()+'/download/'+tier()+'/'+encodeURIComponent(k)+'">↓ '+esc(files[k])+'</a>').join('')+'</div></div>'+
 '<div class="split"><div class="card"><h2>反应类别分布</h2>'+bars(groups)+'</div><div class="card"><h2>防泄漏划分</h2>'+
 bars({'训练集':s.splits.train,'验证集':s.splits.val,'测试集':s.splits.test})+'<p class="hint">按 DOI 和 Murcko 骨架成组分配，目标比例为 8∶1∶1。</p><h3>拦截原因</h3>'+(bars(s.excluded_reasons||{})||'无拦截')+'</div></div>';
}
document.querySelectorAll('[name=tier]').forEach(el=>el.onchange=showExport);
$('#do-export').onclick=safely(async()=>{
 const id=batchId,chosen=tier();$('#do-export').disabled=true;
 const allowed=[...document.querySelectorAll('.export-class:checked')].map(el=>el.value);
 try{
  await send(pathFor(id)+'/export',{tier:chosen,drug_edit_kg:$('#kg').checked,parquet:$('#parquet').checked,allowed_primary_classes:allowed});
  toast('数据集已导出');
 }finally{if(batchId===id&&currentView==='export')await showProgress()}
});
async function loadV2Settings(settings){
 const s=settings||await api('/api/v2/settings');v2Settings=s;
 if(Array.isArray(s.provider_presets)&&s.provider_presets.length)providerPresets=s.provider_presets;
 const m=s.model;
 for(const [id,value] of Object.entries({'v-provider':m.provider||'deepseek','v-api-base':m.api_base,'v-model':m.model,'v-endpoint':m.vision_endpoint,'v-vision':m.vision_model,
  'v-calls':m.max_calls,'v-tokens':m.max_total_tokens,device:s.device,checkpoint:s.molscribe_checkpoint,
  'ml-url':s.ml_service_url,'ml-port':s.ml_port}))$('#'+id).value=value??'';
 $('#v-enabled').checked=m.enabled;$('#v-kg').checked=s.drug_edit_kg;$('#v-parquet').checked=s.parquet;
 syncProviderUI($('#v-provider').value,'v-api-base','v-model','v-model-list',false);
 const tLabel=s.text_provider_label||presetOf($('#v-provider').value).label;
 const tEnv=presetOf($('#v-provider').value).env_key;
 const tOk=s.text_key_configured??s.deepseek_key_configured;
 const tPill=tOk?(tLabel+' 密钥 已就绪'):(tLabel+' 未就绪（.env: '+tEnv+'）');
 $('#ready').innerHTML=[[tPill,tOk],['视觉密钥'+(s.vision_key_configured?' 已就绪':' 未就绪'),s.vision_key_configured],['Poppler'+(s.poppler_ok?' 已就绪':' 未就绪'),s.poppler_ok],['ML'+(s.ml_ready?' 已就绪':' 未就绪'),s.ml_ready],['Parquet'+(s.parquet_ready?' 已就绪':' 未就绪'),s.parquet_ready]].map(([label,ok])=>pill(label,ok)).join('');
}
$('#v-provider').onchange=()=>syncProviderUI($('#v-provider').value,'v-api-base','v-model','v-model-list',true);
$('#save-v2').onclick=safely(async()=>{
 const value=id=>$('#'+id).value.trim()||null;
 const body={model:{enabled:$('#v-enabled').checked,provider:$('#v-provider').value,api_base:value('v-api-base'),model:value('v-model'),vision_endpoint:value('v-endpoint'),
  vision_model:value('v-vision'),max_calls:$('#v-calls').valueAsNumber,max_total_tokens:$('#v-tokens').valueAsNumber},
  device:value('device'),molscribe_checkpoint:value('checkpoint'),ml_service_url:value('ml-url'),ml_port:$('#ml-port').valueAsNumber,
  drug_edit_kg:$('#v-kg').checked,parquet:$('#v-parquet').checked};
 await loadV2Settings(await send('/api/v2/settings',body,'PUT'));
 toast('提取设置已保存，下一次启动时生效');
});
async function loadSystemVersion(){
 const v=await api('/api/system/version');
 const tag='v'+v.version+(v.short_sha?' ('+v.short_sha+')':'')+' · '+(v.install_mode==='git'?'Git 托管':'ZIP 解压');
 $('#app-version').textContent='版本 '+tag;
 $('#version-info').textContent='当前版本：'+tag+(v.desktop_mode?' · 独立桌面窗口模式':'')+(v.working_tree_clean?'':'（本地源码有未提交改动）');
}
$('#check-update').onclick=safely(async()=>{
 const btn=$('#check-update'),orig=btn.textContent;
 btn.disabled=true;btn.textContent='正在检查…';
 $('#apply-update').hidden=true;
 $('#update-result').innerHTML='<p class="hint">正在连接 GitHub 检查最新版本，可能需要 10–30 秒，请稍候…</p>';
 try{
  const r=await send('/api/system/check-update',{});
  await loadSystemVersion();
  $('#apply-update').hidden=!r.has_update||!r.can_auto_update;
  if(!r.has_update){$('#update-result').innerHTML='<p class="hint">当前已是最新版本（'+esc(r.remote_short_sha||r.short_sha||'')+'）。</p>';return}
  const list=(r.commits||[]).map(c=>'<li><code>'+esc(c)+'</code></li>').join('');
  $('#update-result').innerHTML=(r.block_reason?'<div class="notice">'+esc(r.block_reason)+'</div>':'')+'<p>发现新版本（落后 '+nums(r.behind_count)+' 个提交，最新 <code>'+esc(r.remote_short_sha)+'</code>），本地配置与数据将完整保留：</p><ul>'+list+'</ul>';
 }catch(err){
  $('#update-result').innerHTML='<div class="notice">'+esc(err.message||String(err))+'</div>';
  throw err;
 }finally{btn.disabled=false;btn.textContent=orig}
});
$('#apply-update').onclick=safely(async()=>{
 const btn=$('#apply-update'),orig=btn.textContent;
 btn.disabled=true;btn.textContent='正在更新…';
 $('#update-result').innerHTML='<p class="hint">正在拉取更新并校验依赖，请勿关闭窗口…</p>';
 try{
  const r=await send('/api/system/update',{});
  $('#update-result').innerHTML='<p>'+esc((r.log||[]).join('；'))+'</p>';
  if(!r.restart_required){await loadSystemVersion();toast('当前已是最新版本');return}
  toast('更新完成，正在重启工作台…');
  const rs=await send('/api/system/restart',{});
  if(!rs.restarting){$('#update-result').innerHTML+='<div class="notice">'+esc(rs.note||'请关闭并重新打开软件以生效')+'</div>';return}
  const prevBoot=rs.boot_id||'';
  $('#update-result').innerHTML+='<p class="hint">后端服务正在重启，待新实例就绪后将自动刷新页面…</p>';
  await new Promise(ok=>setTimeout(ok,1200));
  for(let i=0;i<50;i++){
   await new Promise(ok=>setTimeout(ok,500));
   try{
    const h=await fetch('/healthz',{cache:'no-store'});
    if(h.ok){
     const info=await h.json().catch(()=>({}));
     if(!prevBoot||(info.boot_id&&info.boot_id!==prevBoot)){location.reload();return}
    }
   }catch{}
  }
  toast('服务仍在重启中，请稍后手动刷新页面');
 }catch(err){
  $('#update-result').innerHTML='<div class="notice">'+esc(err.message||String(err))+'</div>';
  throw err;
 }finally{btn.disabled=false;btn.textContent=orig}
});
safely(loadSystemVersion)();
function applyTheme(theme){
 const next=theme==='dark'?'dark':'light';
 document.documentElement.dataset.theme=next;
 try{localStorage.setItem('pme_theme',next)}catch{}
 const btn=$('#theme-toggle');
 if(btn)btn.textContent=next==='dark'?'☀　浅色主题':'☾　深色主题';
}
applyTheme(document.documentElement.dataset.theme||'light');
$('#theme-toggle')?.addEventListener('click',()=>applyTheme(document.documentElement.dataset.theme==='dark'?'light':'dark'));
