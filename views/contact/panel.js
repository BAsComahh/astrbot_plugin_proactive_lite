"use strict";
const $ = id => document.getElementById(id);
const esc = v => String(v ?? "").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const number = n => Number(n||0).toLocaleString("en-US");
const peerName = id => id ? "好友 · "+id.slice(-6).toUpperCase() : "系统";
let detailed=false, state, config, page="home", limit=60, busy=false, dirty=false, saving=false, loading=false;
function error(message="") {
  $("error").hidden=!message;
  $("error").textContent=message;
}
async function api(path, body) {
  const bridge=window.AstrBotPluginPage;
  if(!bridge) throw Error("请在 AstrBot 管理面板中打开此页");
  await bridge.ready();
  let value=await (body?bridge.apiPost("panel/"+path,body):bridge.apiGet("panel/"+path,{}));
  for(const reply of [value,value?.data]){
    if(reply?.status==="error"||reply?.error)throw Error(reply.message||reply.error||"插件请求失败");
  }
  if(value?.data?.status)value=value.data;
  return value?.data ?? value;
}
function fmt(t,mode="date"){
  if(!t) return "暂无";
  const parts=new Intl.DateTimeFormat("en-GB",{timeZone:state.zone,year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}).formatToParts(t*1000);
  const p=Object.fromEntries(parts.map(v=>[v.type,v.value]));
  if(mode==="day")return Date.UTC(+p.year,+p.month-1,+p.day)/86400000;
  if(mode==="fraction")return (+p.hour*3600 + +p.minute*60 + +p.second)/86400*100;
  const hm=p.hour+":"+p.minute;
  return mode==="time"?hm:mode==="full"?p.month+"-"+p.day+" "+hm+":"+p.second:p.month+"-"+p.day+" "+hm;
}
function choose(id,ids,all) {
  const el=$(id), old=el.value;
  el.replaceChildren();
  if(all)el.add(new Option("全部私聊",""));
  for(const peer of ids)el.add(new Option(peerName(peer),peer));
  if(ids.includes(old))el.value=old;
}
function render(){
  const s=state,o=s.options;
  const late=s.now-(s.checked||s.started)>90;
  const health=!s.valid?"配置无效，请检查设置":!s.alive?"后台已停止":s.failed?"检查异常":late?"检查延迟":!o.enabled?"总开关已关闭":o.dry_run?"仅预演":"运行中";
  $("health").innerHTML=`<span class="${health==="运行中"?"good":"warn"}">● ${health}</span><small>上次检查 ${s.checked?fmt(s.checked,"full"):"等待首次检查"} · ${esc(s.zone)}</small>`;
  $("stamp").textContent="更新于 "+fmt(s.now,"time")+" · 每 30 秒刷新";
  const ids=s.targets.map(x=>x.peer);
  choose("peer",ids,false);
  $("peer").hidden=ids.length<2;
  choose("who",[...new Set([...ids,...s.logs.map(e=>e.peer).filter(Boolean)])],true);
  overview();
  logs();
}
function bar(label,value,max){
  return `<div class="unit"><div class="row between">${label}<b>${value} / ${max}</b></div><progress aria-label="${label}" value="${value}" max="${max||1}"></progress></div>`;
}
function dayName(day){
  const offset=day-fmt(state.now,"day");
  return ["今日","明日"][offset]||new Date(day*86400000).toISOString().slice(5,10);
}
function timeline(r,o){
  const today=fmt(state.now,"day"),start=fmt(r.due,"day"),end=fmt(r.end,"day");
  const hours=Array.from({length:24},(_,i)=>`<i class="${(i-o.quiet_start+24)%24<(o.quiet_end-o.quiet_start+24)%24?"night":""}"></i>`).join("");
  const days=[today];
  if(start>today)days.push(start);
  if(end>days.at(-1)&&fmt(r.end,"fraction")>0)days.push(end);
  const tracks=days.map(day=>{
    const from=start===day?fmt(r.due,"fraction"):0,to=end===day?fmt(r.end,"fraction"):100;
    const slot=start<=day&&end>=day&&to>from;
    return `<div class="day"><small>${dayName(day)}</small><div class="track">${hours}
      ${slot?`<span class="slot" style="left:${from}%;width:${to-from}%"></span>`:""}
      ${day===today?`<span class="now" style="left:${fmt(state.now,"fraction")}%"></span>`:""}</div></div>`;
  }).join("");
  return `<div class="timeline">${tracks}
    <div class="axis"><span>00</span><span>06</span><span>12</span><span>18</span><span>24</span></div>
    <small><span class="good">当前 ${fmt(state.now,"time")}</span>${r.due?" · <span class='legend'>候选时段</span>":""}
    · ${o.quiet_start===o.quiet_end?"全天未设免打扰":`斜纹为免打扰 ${o.quiet_start}:00–${o.quiet_end}:00`}</small></div>`;
}
function events(items){
  return items.map(e=>`<div class="event"><time>${fmt(e.at,"full")}</time><b data-phase="${esc(e.phase)}">${esc(e.label)}</b><div>${e.topic?`<em>${esc(e.topic)}</em>`:""}${esc(e.detail)}</div><small>${esc(peerName(e.peer))}</small></div>`).join("")||"<p>没有符合条件的记录</p>";
}
function tokens(usage){
  if(!usage||usage.calls==null)return "—";
  if(!usage.reports||usage.tokens==null)return usage.calls?"未上报":"—";
  return number(usage.tokens);
}
function usageTable(u){
  const labels={draft:"起草",review:"复核",retry:"重试",legacy:"旧记录"};
  const rows=Object.entries(labels).map(([phase,label])=>{
    const v=u.phases?.[phase];
    return `<tr><td>${label}</td><td>${v?.calls??"—"}</td><td>${v?.reports??"—"}</td><td>${tokens(v)}</td></tr>`;
  }).join("");
  return `<div class="rule">
    <small>本私聊今日用量 · 已上报 ${u.reports??"—"} / ${u.calls??"—"} 次</small>
    <strong class="amount">${tokens(u)} <small>tokens</small></strong>
    ${u.phases?`<table aria-label="本私聊今日模型用量"><thead><tr><th>阶段</th><th>调用</th><th>上报</th><th>tokens</th></tr></thead><tbody>${rows}</tbody></table>`:"<small>暂无分阶段记录</small>"}
    <small>重试单独计入调用。tokens 只合计已上报的用量，未上报不等于 0。</small></div>`;
}
function overview(){
  const s=state,o=s.options,r=s.targets.find(x=>x.peer===$("peer").value);
  const today=s.usage.find(x=>x.day===s.today)||{};
  $("selected").hidden=!r;
  $("empty").hidden=!!r;
  if(!r){
    $("empty").innerHTML=`<h2>${s.valid?"还没有授权私聊":"设置需要修正"}</h2><p>${s.valid?"管理员在 QQ 官方或 OneBot v11（NapCat）的好友私聊中发送 /plite on 即可授权。":"请检查时区与数值范围，保存后重新查看。"}</p>`;
  }else{
    const u=r.usage;
    const start=fmt(r.due,"day"),end=fmt(r.end,"day");
    const next=r.due?`${dayName(start)}候选 · ${esc(r.kind)} ${fmt(r.due,"time")} – ${start===end?"":dayName(end)+" "}${fmt(r.end,"time")}`:esc(r.kind);
    $("schedule").innerHTML=`<small>${esc(peerName(r.peer))} · ${!o.enabled?"已暂停":o.dry_run?"预演":"实际派发"} · ${esc(s.zone)}</small>
    <h2>${esc(r.reason)}</h2>
    <div class="next">${next}</div>
    ${r.notes.length?`<div class="notes">${r.notes.map(esc).join("<br>")}</div>`:""}
    ${timeline(r,o)}
    <div class="rule">最近处理 · ${esc(r.last)}<small>收到消息 ${fmt(r.received)} · 连续未回 ${r.unanswered} / ${o.unanswered_pause_after}</small></div>
    <div class="delivery">上次派发 · ${fmt(r.last_send)}<small>${esc(r.delivery||"暂无派发记录")}</small></div>`;
    $("quota").innerHTML=`<h2>今日额度</h2>
    ${bar("主动联系",u.sends,o.daily_sends)}${bar("未发出",u.failures,o.daily_failures)}${bar("全部私聊 · 模型调用",today.calls||0,o.global_daily_calls)}
    ${usageTable(u)}
    <small class="rule">Laya ${o.laya_enabled?s.laya_ready?"环境就绪":"环境缺失":"关闭"} · 模型复核${o.review_enabled?"开启":"关闭"}<br>独立开场${o.openers_enabled?"至少安静 "+o.opener_idle_hours+" 小时，优先常聊时间":"已关闭"}</small>`;
  }
  actionState();
  $("overview").innerHTML=`<article><div class="row between"><h2>最近联系</h2><button class="link" id="all">全部日志 →</button></div>${cards(s.events.filter(e=>!r||e.peer===r.peer).slice(0,3),"overview")}</article>
  <article><h2>近七天 · 全部私聊</h2><small>每次联系只计一次。平台返回无法确认送达，结果未知时计入派发。</small>
  ${s.usage.length?`<table><thead><tr><th>日期</th><th>派发</th><th>未发出</th><th>调用</th><th>tokens</th></tr></thead><tbody>${s.usage.map(v=>`<tr><td>${esc(v.day.slice(5))}</td><td>${v.sends}</td><td>${v.failures}</td><td>${v.calls}</td><td>${tokens(v)}</td></tr>`).join("")}</tbody></table>`:"<p>暂无用量记录</p>"}</article>`;
  $("all").onclick=()=>{$("who").value=r?.peer||"";$("phase").value=$("outcome").value=$("query").value="";view(false);go("logs")};
}
// Keep replies outside the parts rebuilt by the status poll.
let action=null;
const dialog=$("confirmation");
function placeResult(panel){
  const owner=panel.dataset.peer;
  const removed=owner&&!state?.targets.some(r=>r.peer===owner);
  const parent=removed?$("previous"):$("results");
  if(panel.parentElement!==parent)parent.append(panel);
  panel.hidden=!removed&&owner!==$("peer").value;
}
function actionState(){
  const peer=$("peer").value;
  $("peer").disabled=!!action;
  $("inspect").disabled=!peer||!!action;
  $("prepare").disabled=!peer||!!action||dirty||saving;
  $("actionHint").textContent=dirty||saving?"有设置尚未保存，不能实发测试。检查输入使用已保存的设置。":
    "检查输入只读，不展示原文。实发测试只处理已到期的候选，会计费并占用额度。";
  placeResult($("inspection"));
  placeResult($("probeResult"));
  if(action?.kind==="prepare"&&(peer!==action.peer||dirty||saving||page!=="home")){
    action.invalid=true;
    if(dialog.open)dialog.close("cancel");
  }
}
function inspectResult(peer,data){
  const panel=$("inspection");
  panel.dataset.peer=peer;
  placeResult(panel);
  panel.innerHTML=`<strong>检查输入 · <code>${esc(peer)}</code></strong>
    <div>${esc(data.message)}</div>
    ${data.pairs!=null?`<div>对话 ${number(data.pairs)} 对 · ${number(data.chars)} 字符 · 估算 ${number(data.estimate)} tokens</div>
    <small>估算不含人格（${number(data.persona_chars)} 字符），未就绪时可能为 0。</small>
    <div>记忆 · ${esc(data.memory)}</div><div>流程 · ${esc(data.flow)}</div>`:""}`;
}
$("inspect").onclick=async()=>{
  const peer=$("peer").value;
  if(!peer||action)return;
  action={kind:"inspect",peer};
  inspectResult(peer,{message:"正在检查已保存的设置…"});
  actionState();
  try{
    const data=await api("inspect",{peer});
    if(!data?.message)throw Error("未收到检查结果");
    inspectResult(peer,data);
  }catch(e){inspectResult(peer,{message:"检查失败。"+e.message})}
  finally{action=null;actionState()}
};
function testResult(peer,message,warning=false){
  const panel=$("probeResult");
  panel.dataset.peer=peer;
  placeResult(panel);
  panel.classList.toggle("warn",warning);
  panel.textContent="实发测试 · "+peer+"　"+message;
}
function confirmTest(peer,message){
  $("confirmPeer").textContent="好友代号 · "+peer;
  $("serverMessage").textContent=message;
  dialog.returnValue="cancel";
  dialog.showModal();
  return new Promise(resolve=>{
    dialog.onclose=()=>resolve(dialog.returnValue==="probe");
  });
}
$("cancel").onclick=()=>dialog.close("cancel");
$("probe").onclick=()=>dialog.close("probe");
$("prepare").onclick=async()=>{
  const peer=$("peer").value;
  if(!peer||action||dirty||saving||page!=="home")return;
  action={kind:"prepare",peer};
  actionState();
  testResult(peer,"正在检查测试条件…");
  try{
    const prepared=await api("prepare",{peer});
    if(!prepared?.nonce||!prepared.message)throw Error("未收到有效的确认信息");
    if(action.invalid)return testResult(peer,"页面、好友或设置已变化，已取消。");
    const confirmed=await confirmTest(peer,prepared.message);
    if(!confirmed||action.invalid||peer!==$("peer").value||dirty||saving)
      return testResult(peer,"已取消，未安排测试。");
    action.kind="probe";
    testResult(peer,"正在请求安排测试…");
    const result=await api("probe",{peer,nonce:prepared.nonce});
    if(!result?.message)throw Error("未收到安排确认");
    testResult(peer,result.message+" 仅安排检查，实际派发结果以决策日志为准。");
    await refresh();
  }catch(e){
    testResult(peer,e.message+(action.kind==="probe"?" 请先查看决策日志。":""),true);
  }finally{action=null;actionState()}
};
function cards(items,parent="events"){
  const opened=new Set(Array.from($(parent).querySelectorAll("details[open]"),el=>el.dataset.id));
  const index=new Map(state.logs.map(x=>[x.id,x]));
  return items.map(row=>{
    const steps=row.steps.map(id=>index.get(id)),last=steps.at(-1);
    const tone=row.status==="已派发"?"good":["未发出","结果未知","写回异常"].includes(row.status)?"warn":"";
    const labels=[...new Set(steps.filter(s=>!["watch","result","done","laya"].includes(s.phase)).map(s=>s.label))];
    const summary=row.status==="已派发"?labels.join(" → "):last.detail;
    const started=steps.find(s=>["decide","draft","opening"].includes(s.phase))||steps[0];
    const lines=steps.map(s=>`<li><time>${fmt(s.at,"full").slice(6)}</time><b>${esc(s.label)}</b><span>${esc(s.detail)}</span></li>`).join("");
    return `<details class="life" data-id="${row.id}" ${opened.has(String(row.id))?"open":""}><summary>
      <time>${fmt(started.at)}</time><b>${esc(row.topic)}</b><span class="route">${esc(summary)}</span>
      <span class="status ${tone}">${esc(row.status)}</span></summary>
      <small>${esc(peerName(row.peer))} · ${fmt(steps[0].at,"full")} – ${fmt(last.at,"full").slice(fmt(steps[0].at).slice(0,5)===fmt(last.at).slice(0,5)?6:0)}</small>
      <ol>${lines}</ol></details>`;
  }).join("")||"<p>暂无符合条件的联系记录</p>";
}
function view(detail){
  detailed=detail;
  $("byEvent").setAttribute("aria-pressed",!detail);
  $("byStep").setAttribute("aria-pressed",detail);
  $("outcome").hidden=detail;
  $("phase").hidden=!detail;
  limit=60;logs();
}
$("byEvent").onclick=()=>view(false);
$("byStep").onclick=()=>view(true);
function logs(){
  if(!state)return;
  const peer=$("who").value,phase=$("phase").value,q=$("query").value.trim().toLowerCase(),outcome=$("outcome").value;
  const hits=new Set(state.logs.filter(e=>(e.label+e.topic+e.detail).toLowerCase().includes(q)).map(e=>e.id));
  const rows=detailed?
    state.logs.filter(e=>(!peer||!e.peer||peer===e.peer)&&(!phase||phase.split("|").includes(e.phase))&&hits.has(e.id)):
    state.events.filter(e=>(!peer||peer===e.peer)&&(!outcome||e.status===outcome)&&(e.steps.some(id=>hits.has(id))||e.status.includes(q)));
  $("lognote").textContent=state.zone+" · 最近 7 天 · "+rows.length+(detailed?" 条记录，最多保留 1,000 条":" 次联系计划，展开查看完整过程");
  $("events").innerHTML=(detailed?events:cards)(rows.slice(0,limit));$("more").hidden=rows.length<=limit;
}

const topics=[
  ["affection","想念与亲近","14–17 · 19–22"],
  ["daily","日常分享","10–12 · 14–18 · 19–21"],
  ["greeting","早晚问候","07–10 · 20–23"],
  ["meal","饭点关心","11–14 · 17–20"],
  ["playful","轻松互动","10–12 · 14–18 · 19–22"]
];
function slider([key,label,times]){
  const el=document.createElement("div");
  el.className="weight";
  const on=key+"_enabled",val=key+"_weight",range=config.schema[val].slider;
  el.innerHTML=`<input type="checkbox" role="switch" id="f-${on}" ${config.values[on]?"checked":""}>
    <label for="f-${on}">${label}<small>${times}</small></label>
    <input aria-label="${label}权重" type="range" id="f-${val}" min="${range.min}" max="${range.max}" step="${range.step}">
    <output id="v-${key}" for="f-${val}"></output>`;
  const s=el.querySelector("[type=range]");
  s.value=config.values[val];
  s.dataset.original=s.value;
  return el;
}
function topicState(){
  let count=0;
  for(const [key] of topics){
    const active=$("f-"+key+"_enabled").checked,s=$("f-"+key+"_weight");
    if(active)count++;
    s.disabled=!active;
    $("v-"+key).textContent=active?s.valueAsNumber.toFixed(1):"关";
    s.style.setProperty("--fill",100*(s.valueAsNumber-s.min)/(s.max-s.min)+"%");
  }
  $("topicCount").textContent=count+" / "+topics.length+" 类开启";
  $("topicSummary").textContent=!$("f-openers_enabled").checked?"独立开场总开关已关闭，仍可预先调整话题。":!count?"所有开场方向已关闭，只会跟进近期聊天。":"时段按插件时区计算。免打扰、等待时间和未回冷却仍然生效。";
}
const paceKeys=["daily_sends","cooldown_minutes","idle_minutes","share_delay_minutes"];
const presets=[
  ["佛系",[1,240,30,60]],
  ["自然",[3,120,15,35]],
  ["活跃",[5,60,10,20]],
  ["黏人",[8,30,5,10]]
];
let beforePreset=null;
function paceInputs(){return paceKeys.map(k=>$("f-"+k))}
function setPace(values){
  paceInputs().forEach((input,i)=>input.value=values[i]);
  changed();
}
function buildPace(){
  beforePreset=null;
  $("presets").innerHTML=presets.map(([name,[cap,cool,idle,share]])=>
    `<button type="button" title="冷却 ${cool} 分钟，跟进 ${idle} 分钟，普通分享 ${share} 分钟">
      <span class="beats" aria-hidden="true">${Array.from({length:8},(_,n)=>`<i class="${n<cap?"on":""}"></i>`).join("")}</span>
      ${name}<small>每天最多 ${cap} 次</small></button>`
  ).join("")+'<button type="button" id="custom">自定义<small>手动调整下方数值</small></button>';
  $("presets").onclick=e=>{
    const button=e.target.closest("button");
    if(!button)return;
    if(button.id==="custom"){
      paceInputs()[0].focus();
      paceInputs()[0].select();
      return;
    }
    if(button.getAttribute("aria-pressed")==="true")return;
    beforePreset=paceInputs().map(input=>input.value);
    setPace(presets[Array.from($("presets").children).indexOf(button)][1]);
  };
  const labels=["每日联系上限（次）","派发冷却（分钟）","跟进等待（分钟）","普通分享等待（分钟）"];
  $("paceFields").replaceChildren(...paceKeys.map((key,i)=>{
    const row=field(key),label=row.querySelector("label");
    label.textContent=labels[i];
    label.title=config.schema[key].hint;
    const diff=document.createElement("small");
    diff.id="diff-"+key;
    row.querySelector("input").setAttribute("aria-describedby",diff.id);
    row.append(diff);
    return row;
  }));
  $("rhythm").hidden=false;
}
$("undo").onclick=()=>{
  const values=beforePreset;
  beforePreset=null;
  if(values)setPace(values);
};
$("restore").onclick=()=>{
  beforePreset=null;
  setPace(paceKeys.map(k=>config.values[k]));
};
function duration(seconds){
  const h=Math.floor(seconds/3600),m=Math.floor(seconds/60)%60,s=seconds%60;
  return [h?h+" 小时":"",m?m+" 分钟":"",s?s+" 秒":""].filter(Boolean).join(" ");
}
function paceState(){
  const inputs=paceInputs(),values=inputs.map(i=>i.valueAsNumber);
  const match=presets.findIndex(([,v])=>v.every((n,i)=>values[i]===n));
  Array.from($("presets").children).forEach((button,i)=>
    button.setAttribute("aria-pressed",i===(match<0?presets.length:match)));
  const saved=paceKeys.map(key=>config.values[key]);
  paceKeys.forEach((key,i)=>{
    const diff=$("diff-"+key),edited=values[i]!==saved[i];
    diff.textContent="已保存 "+saved[i]+(edited?" → "+(inputs[i].value||"待填写"):"");
    diff.classList.toggle("edited",edited);
  });
  $("undo").disabled=!beforePreset;
  $("restore").disabled=values.every((n,i)=>n===saved[i]);
  const [cap,cool,idle,share]=values;
  const read=k=>$("f-"+k).valueAsNumber;
  const zero=[["联系",cap],["失败",read("daily_failures")],["模型调用",read("global_daily_calls")]]
    .filter(([,v])=>v===0).map(([name])=>name);
  const warnings=[];
  if(!$("f-enabled").checked)warnings.push("总开关已关闭，主动联系暂停。");
  if(zero.length)warnings.push(zero.join("、")+"上限为 0，主动联系暂停。");
  if(cap>saved[0])warnings.push(`保存后，每位好友的每日联系上限将从 ${saved[0]} 次提高到 ${cap} 次。`);
  $("paceWarning").textContent=warnings.join(" ");
  const keys=["opener_idle_hours","unanswered_slowdown_start","unanswered_max_interval_multiplier","unanswered_pause_after"];
  if([...inputs,...keys.map(k=>$("f-"+k))].some(i=>!i.validity.valid)){
    $("paceEffect").textContent="请先检查节奏、开场等待和未回冷却的数值。";
    $("paceBase").textContent=$("pacing").textContent="";
    return;
  }
  const [hours,start,max,pause]=keys.map(read);
  const base=Math.max(86400,cool*60,hours*3600);
  $("paceEffect").textContent=`跟进至少等 ${idle} 分钟，普通分享至少等 ${Math.max(idle,share)} 分钟。两次派发至少相隔 ${cool} 分钟，仍受免打扰和额度限制。`;
  const growth=max===1||start>=pause?"暂停前不再延长。":`从第 ${start} 次起每次增加基准的 35%，最多 ${max} 倍。`;
  $("paceBase").textContent=`连续未回时，冷却基准为 ${duration(base)}（取一天、开场等待和派发冷却中最长的时间）。${growth}`;
  // Match openers.pacing, including the ceiling to the next whole second.
  const counts=new Set([1,2,3,start,start+1,pause-1,pause]);
  $("pacing").innerHTML=Array.from(counts).filter(n=>n>0&&n<=pause).sort((a,b)=>a-b).map(n=>{
    const factor=Math.min(max,(100+35*Math.max(0,n+1-start))/100);
    const outcome=n===pause?"暂停，等新聊天":`×${factor} · ${duration(Math.ceil(Math.round(base*factor*1e6)/1e6))}`;
    return `<li>未回 ${n} 次<strong class="${n===pause?"warn":""}">${outcome}</strong></li>`;
  }).join("");
}
const groups=[
  ["运行与免打扰","enabled timezone quiet_start quiet_end"],
  ["跟进窗口与未回复冷却","followup_window_minutes topic_hours unanswered_slowdown_start unanswered_max_interval_multiplier unanswered_pause_after"],
  ["失败与模型调用额度","daily_failures global_daily_calls skip_is_normal"],
  ["人格、风格与记忆","custom_persona style_note echo_history memory_enabled"],
  ["模型与复核","provider_id laya_enabled laya_quiet_threshold review_enabled review_provider_id timeout_seconds"]
];
function field(key){
  const spec=config.schema[key],v=config.values[key],id="f-"+key;
  const row=document.createElement("div");
  row.className="field";
  row.innerHTML=`<label for="${id}">${esc(spec.description)}<small>${esc(spec.hint)}</small></label>`;
  if(key==="memory_enabled"){
    const note=document.createElement("small");
    note.textContent="默认关闭。授权键使用「运行概览 → 检查输入」显示的 12 位小写好友代号。请勿在此填写凭证。";
    row.firstChild.append(note);
  }
  const provider=spec._special==="select_provider";
  const input=document.createElement(provider?"select":spec.type==="text"?"textarea":"input");
  input.id=id;input.name=key;
  if(provider){
    input.add(new Option(key==="provider_id"?"跟随当前会话":"复用起草模型",""));
    for(const option of new Set([...config.providers,v].filter(Boolean)))input.add(new Option(option,option));
  }
  if(spec.type==="bool"){input.type="checkbox";input.checked=v}
  else{
    if(["int","float"].includes(spec.type)){
      input.type="number";input.required=true;
      const range={quiet_start:[0,23],quiet_end:[0,23],opener_idle_hours:[1,168],unanswered_slowdown_start:[1,10],unanswered_pause_after:[1,50],laya_quiet_threshold:[50,100],unanswered_max_interval_multiplier:[1,8]};
      const zero=["share_delay_minutes","daily_failures","daily_sends","global_daily_calls"].includes(key);
      const [lo,hi]=range[key]||[spec.slider?.min??(zero?0:1),spec.slider?.max??2147483647];
      input.min=lo;input.max=hi;input.step=spec.type==="float"?"any":"1";
    }
    if(key==="timezone")input.required=true;
    if(key==="style_note")input.maxLength=300;
    input.value=v??spec.default;
  }
  row.append(input);
  return row;
}
function changes(){
  const values={};
  for(const [k,original] of Object.entries(config.values)){
    const i=$("f-"+k);
    if(!i||i.type==="range"&&i.value===i.dataset.original)continue;
    const v=i.type==="checkbox"?i.checked:["number","range"].includes(i.type)?i.valueAsNumber:i.value;
    if(v!==original)values[k]=v;
  }
  return values;
}
function changed(){
  if(!config)return;
  topicState();
  paceState();
  const n=Object.keys(changes()).length;
  dirty=Boolean(n);
  actionState();
  $("save").disabled=!dirty||saving;
  $("saveNote").textContent=dirty?n+" 项未保存":"";
}
async function loadConfig(){
  if(saving||loading||dirty&&!confirm("放弃未保存的更改并重新读取？"))return;
  loading=true;
  $("settings").inert=true;
  $("reload").disabled=true;
  try{
    const data=await api("config");
    config=data;
    const parts=groups.map(([title,keys],n)=>{
      const part=document.createElement("details");
      part.open=n===0;
      const heading=document.createElement("summary");heading.textContent=title;
      part.append(heading,...keys.split(" ").filter(k=>config.schema[k]).map(field));
      return part;
    });
    $("fields").replaceChildren(...parts);
    $("openingControls").replaceChildren(field("openers_enabled"),field("opener_idle_hours"));
    $("weights").replaceChildren(...topics.map(slider));
    buildPace();
    initStudio();
    changed();error();
  }catch(e){error("读取设置失败。"+e.message)}
  finally{loading=false;$("settings").inert=false;$("reload").disabled=false}
}
$("settings").oninput=changed;
$("settings").addEventListener("invalid",e=>{
  const section=e.target.closest("section");
  if(section?.hidden)go(section.id);
  const d=e.target.closest("details");if(d)d.open=true;
},true);
$("settings").onsubmit=async e=>{
  e.preventDefault();
  if(!dirty||saving||loading)return;
  const values=changes();
  if(values.enabled===true&&!confirm("保存后可向已授权私聊实际派发消息，继续吗？"))return;
  saving=true;actionState();
  $("save").disabled=true;
  $("settings").inert=true;
  try{
    const data=await api("save",{values,revision:config.revision});
    if(!data?.revision)throw Error("未收到保存确认，请重新读取");
    Object.assign(config,data);
    beforePreset=null;
    for(const k of Object.keys(values))if(typeof data.values[k]==="string")$("f-"+k).value=data.values[k];
    for(const s of document.querySelectorAll("#weights input[type=range]"))s.dataset.original=s.value;
    if(page==="prompts")showPrompt();
    changed();$("saveNote").textContent="已保存，已安排复查";error();await refresh();
  }catch(e){error("保存失败。"+e.message)}
  finally{saving=false;actionState();$("save").disabled=!dirty;$("settings").inert=false}
};
function go(name){
  page=name;
  actionState();
  for(const b of document.querySelectorAll("nav button")){
    const active=b.dataset.page===name;
    b.setAttribute("aria-pressed",active);
    $(b.dataset.page).hidden=!active;
  }
  const editing=["config","topics","prompts"].includes(name);
  $("settings").hidden=!editing;
  $("setTitle").textContent=name==="prompts"?"提示词工作台":name==="topics"?"开场话题":"联系设置";
  if(editing&&!config)loadConfig();
  else if(name==="prompts")showPrompt();
  if(!editing)refresh();
  window.scrollTo(0,0);
}
async function refresh(){
  if(busy)return;
  busy=true;$("refresh").disabled=true;
  try{
    const data=await api("status");
    if(!data?.targets)throw Error("插件没有返回状态");
    state=data;render();$("statusError").hidden=true;
  }catch(e){
    $("statusError").textContent="无法更新状态，现有数据可能已过期。"+e.message;
    $("statusError").hidden=false;
  }
  finally{busy=false;$("refresh").disabled=false}
}
for(const b of document.querySelectorAll("nav button"))b.onclick=()=>go(b.dataset.page);
$("peer").onchange=overview;
$("refresh").onclick=refresh;
$("reload").onclick=loadConfig;
for(const key of ["phase","outcome","who","query"])$(key).oninput=()=>{limit=60;logs()};
$("more").onclick=()=>{limit+=60;logs()};
refresh();
setInterval(()=>{if(!document.hidden&&!["config","topics","prompts"].includes(page))refresh()},30000);
const stages=[
  ["续聊","从最近一轮接话","主提示和情境建议按条件组合。时间只作背景，允许直接结束。"],
  ["独立开场","无近期话题时","按时段和权重选择一个方向，不会读取近期对话或记忆。"],
  ["开场灵感","每次取一条","每个方向有四种切入点，每位好友每天稳定选一条。"],
  ["Laya","可选口吻建议","仅在启用本地判断并命中该类别时加入。保持安静时直接跳过。"],
  ["复核","可选第二次调用","复核仅在开关打开时运行，通用复核同时用于续聊和独立开场。"]
];
let promptKey="draft",studioValues={},previewSeq=0,previewTimer;
function initStudio(){
  if(!config.prompts)return;
  const input=$("f-prompt_overrides");
  input.value=config.values.prompt_overrides;
  studioValues=JSON.parse(input.value||"{}");
  if(page==="prompts")showPrompt();
}
function listPrompts(){
  const group=config.prompts[promptKey].group;
  const filter=$("promptFind").value.trim().toLowerCase();
  $("promptFlow").replaceChildren(...stages.map(([label,desc],n)=>{
    const b=document.createElement("button");
    b.type="button"; b.setAttribute("aria-pressed",String(group===label));
    const keys=Object.keys(config.prompts).filter(k=>config.prompts[k].group===label);
    const count=keys.filter(k=>studioValues[k]).length;
    b.innerHTML='<span>0'+(n+1)+'</span><strong>'+label+'</strong><small>'+desc+'</small>';
    if(count)b.querySelector("span").textContent+=" · "+count+" 项自定义";
    b.onclick=()=>{$("promptFind").value="";promptKey=keys[0];showPrompt()};
    return b;
  }));
  const buttons=[];
  for(const [key,s] of Object.entries(config.prompts)){
    if(filter?![s.group,s.title,s.default,studioValues[key]].join(" ").toLowerCase().includes(filter):s.group!==group)continue;
    const b=document.createElement("button");
    b.type="button";b.textContent=s.title;
    b.setAttribute("aria-pressed",String(key===promptKey));
    if(studioValues[key])b.className="custom";
    b.onclick=()=>{promptKey=key;showPrompt()};
    buttons.push(b);
  }
  $("promptList").replaceChildren(...(buttons.length?buttons:["没有匹配的提示词"]));
}
function showPrompt(){
  if(!config?.prompts)return;
  const spec=config.prompts[promptKey];
  $("promptTitle").textContent=spec.title;
  $("promptHint").textContent=stages.find(s=>s[0]===spec.group)[2];
  $("promptOriginal").textContent=spec.default;
  $("promptText").value=studioValues[promptKey]??spec.default;
  $("promptText").maxLength=spec.limit;
  $("defaultDetails").open=false;
  updateStudio();
}
function updateStudio(){
  const key=promptKey,spec=config.prompts[key],raw=$("f-prompt_overrides").value;
  const saved=JSON.parse(config.values.prompt_overrides||"{}");
  listPrompts();
  $("promptState").textContent=studioValues[key]!==saved[key]?"未保存":studioValues[key]?"已自定义":"使用内置";
  $("promptCount").textContent=$("promptText").value.length+" / "+spec.limit+" 字符";
  $("promptUndo").disabled=studioValues[key]===saved[key];
  $("promptReset").disabled=!studioValues[key];
  $("allDefaults").disabled=Object.keys(studioValues).length===0;
  clearTimeout(previewTimer);
  const seq=++previewSeq;
  $("promptTokens").textContent="组装中…";
  $("previewParts").replaceChildren();
  previewTimer=setTimeout(async()=>{
    try{
      const result=await api("preview",{key,raw,style:$("f-style_note").value});
      if(seq!==previewSeq)return;
      $("promptTokens").textContent="约 "+result.estimate+" / 3,000 tokens";
      const parts=[["系统提示",result.system],...Object.entries(result.parts)];
      for(const [title,value] of parts){
        const block=document.createElement("div"),label=document.createElement("b"),text=document.createElement("div");
        label.textContent=title;
        const content=typeof value==="string"?value:JSON.stringify(value,null,2);
        const selected=studioValues[key]||spec.default;
        const at=title==="系统提示"?content.indexOf(selected):-1;
        if(at>=0){
          const mark=document.createElement("mark");
          mark.textContent=selected;
          text.append(content.slice(0,at),mark,content.slice(at+selected.length));
          block.className="included";
        }else text.textContent=content;
        block.append(label,text);$("previewParts").append(block);
      }
    }catch(e){if(seq===previewSeq)$("promptTokens").textContent=e.message}
  },280);
}
function stagePrompt(value){
  const key=promptKey;
  if(!value?.trim()||value===config.prompts[key].default)delete studioValues[key];
  else studioValues[key]=value;
  $("f-prompt_overrides").value=Object.keys(studioValues).length?JSON.stringify(studioValues):"";
  changed();
}
$("promptText").oninput=e=>{stagePrompt(e.target.value);updateStudio()};
$("promptText").onblur=()=>{if(!$("promptText").value.trim())$("promptText").value=config.prompts[promptKey].default};
$("promptFind").oninput=listPrompts;
$("promptFind").onkeydown=e=>{if(e.key==="Enter")e.preventDefault()};
$("promptReset").onclick=()=>{stagePrompt(null);showPrompt()};
$("promptUndo").onclick=()=>{stagePrompt(JSON.parse(config.values.prompt_overrides||"{}")[promptKey]);showPrompt()};
$("allDefaults").onclick=()=>{
  if(!confirm("将所有提示词恢复到内置版本？保存后生效。人格和表达偏好保持不变。"))return;
  studioValues={};stagePrompt(null);showPrompt();
};
