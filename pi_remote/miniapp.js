'use strict'

const $ = s => document.querySelector(s)
const html = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const shapes = {
  square:'M6 5h12q1 0 1 1v12q0 1-1 1H6q-1 0-1-1V6q0-1 1-1Z',
  desktop:'M4 4h16q2 0 2 2v10H2V6q0-2 2-2ZM12 16v4m-5 0h10',
  phone:'M7 2h10q2 0 2 2v16q0 2-2 2H7q-2 0-2-2V4q0-2 2-2ZM11 18.7h2',
  moon:'M21 13.1A9 9 0 1 1 10.9 3a7.5 7.5 0 0 0 10.1 10.1Z',
  sun:'M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1',
  reset:'M3 10a9 9 0 1 1 2.5 8M3 4v6h6',plus:'M12 5v14M5 12h14',close:'M6 6l12 12M6 18 18 6',
  right:'m9 6 6 6-6 6',back:'m14 5-7 7 7 7',down:'m6 9 6 6 6-6',up:'m6 15 6-6 6 6',check:'m4 12 5 5L20 6',
  folder:'M2 7V6q0-2 2-2h5l2.3 2.5H20q2 0 2 2V18q0 2-2 2H4q-2 0-2-2ZM2 10h20',
  open:'M2 18V6q0-2 2-2h5l2.5 2.5H19q2 0 2 2V10M2 18l2-6q.4-2 2.4-2h14q2.2 0 1.6 2.3l-1.6 6Q20 20 18.2 20H4q-2.2 0-2-2Z',
  server:'M5 3h14a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM5 14h14a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2ZM7 6.5h.1M7 17.5h.1',
  search:'M17.5 10.2a7.3 7.3 0 1 1-14.6 0 7.3 7.3 0 1 1 14.6 0ZM15.6 15.6 21 21',
  filter:'M3 7h5m4 0h9M3 17h10m4 0h4M12 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0ZM17 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z',
  order:'M4 6h10M4 11h7M4 16h4M18 5v14m-3-3 3 3 3-3',
  zap:'M14.3 2 3.5 13.3h7.2L9.6 22l11-11.7h-7.4L14.3 2Z',
  layers:'m12 3 10 5-10 5L2 8ZM2 12l10 5 10-5M2 16l10 5 10-5',
  box:'m3 7 9-5 9 5v10l-9 5-9-5ZM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5',
  doc:'M14 2H6q-2 0-2 2v16q0 2 2 2h12q2 0 2-2V8Zm0 0v6h6M8 12h8m-8 4h6',
  code:'m7 7-5 5 5 5M17 7l5 5-5 5M14 4l-4 16',
  chat:'M20 16a9.5 9.5 0 0 1-11.8 4L3 21.5l1.5-5.3A9.3 9.3 0 1 1 20 16ZM8 10h8m-8 4h5',
  send:'m3 10 18-7-7 18-3.5-7.5L3 10Zm7.5 3.5L21 3',
  dots:'M5 12h.1m6.9 0h.1m6.9 0h.1'
}
function icon(key) {
  const style = key==='dots' ? 'style="stroke-width:3.4"' : ''
  return `<svg class="ico" aria-hidden="true" viewBox="0 0 24 24"><path ${style} d="${shapes[key]}"/></svg>`
}
function iconButton(name, action, label, cls='',id='') {
  return `<button class="icon-button ${cls}" data-do="${action}" data-id="${id}" aria-label="${label}" title="${label}">${icon(name)}</button>`
}
const brand = `<svg width="39" height="39" viewBox="0 0 40 40" aria-hidden="true">
  <rect x="1" y="1" width="38" height="38" rx="12" fill="#198ff3"/>
  <path d="M8 17Q8 12 14 12H26Q32 12 32 18V24Q32 29 26 29H16L11 32V28Q8 27 8 23Z" fill="white"/>
  <g fill="none" stroke-linecap="round" stroke-linejoin="round"><path d="M20 9v5" stroke="white" stroke-width="2.4"/><path d="m14 17 3.5 3.5L14 24m7 0h5" stroke="#198ff3" stroke-width="2.6"/></g>
  <circle cx="20" cy="8" r="2" fill="white"/></svg>Pi Remote`
$('.brand').innerHTML = brand
const agents = {codex:'Codex',claude:'Claude Code',pi:'Pi',agy:'Agy'}
const marks = {
  codex:`<path d="M9 28C-1 27-2 13 6 10c2-9 17-10 21 1 9 4 4 17-4 17Z" fill="#1b94f7"/>
  <path d="M9 25C2 22 4 14 9 13c1-7 13-8 15 1 7 3 4 11-2 11Z" fill="#123e78"/>
  <path d="m10 15 3 3-3 3m6 0h5" fill="none" stroke="white" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.2"/>`,
  claude: Array.from({length:13},(_,i)=>`<path d="M14 16 14.7 ${i%2?1:0}h2.7l.8 16Z" transform="rotate(${i*360/13} 16 16)" fill="#df714c"/>`).join(''),
  pi:`<path d="M4 12V5h24v7h-3v16h-6V11h-6v17H7V12Z" fill="currentColor"/><path d="M2 12h5v4H2z" fill="currentColor"/>`,
  agy:`<g stroke-width="5" stroke-linecap="round" fill="none">
    <path d="m3 25 6-6" stroke="#4788f7"/><path d="M8 20q3-4 5-11" stroke="#39bc88"/>
    <path d="M13 9q3-7 6 0" stroke="#ffbb16"/><path d="M19 9q3 11 10 16" stroke="#ea5547"/></g>`
}
function logo(a) { return `<span class="logo"><svg viewBox="0 0 32 32" aria-hidden="true">${marks[a]}</svg></span>` }
const art = {zap:'violet',phone:'blue',box:'orange',doc:'green',moon:'pink',layers:'violet',chat:'blue',code:'green'}
function tile(type) { return `<span class="tile ${art[type]}">${icon(type)}</span>` }
const newButton = `<button class="primary" data-do="new">${icon('plus')}新建对话</button>`
const two=n=>String(n).padStart(2,'0')
function dateTime(time) {
  const d=new Date(time)
  return `${d.getFullYear()}-${two(d.getMonth()+1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}`
}
function relative(time) {
  const elapsed=Math.floor((Date.now()-time)/60000)
  if(elapsed<=0) return '刚刚'
  if(elapsed<60) return elapsed+' 分钟前'
  if(elapsed<1440) return Math.floor(elapsed/60)+' 小时前'
  if(elapsed<2880) return '昨天'
  const d=new Date(time)
  return (d.getMonth()+1)+' 月 '+d.getDate()+' 日'
}
let page='', draft=null, returnFocus=null
function sheet(title,body,footer='',back=''){
  if($('#overlay').hidden) returnFocus=document.activeElement
  $('#main').inert=$('#sidebar').inert=$('#bar').inert=true
  $('#overlay').hidden=false
  $('#sheet').innerHTML=`<div class="line sheet-head">
    ${back?iconButton('back',back,'返回上一步','back'):''}<h2 id="sheet-title" class="grow">${title}</h2>
    ${iconButton('close','close','关闭')}</div>
    <div class="sheet-body">${body}</div>${footer?'<div class="sheet-foot">'+footer+'</div>':''}`
  backState()
  $('#sheet').focus({preventScroll:true})
}
function dismiss(){
  page=''
  $('#overlay').hidden=true
  $('#sheet').replaceChildren()
  $('#main').inert=$('#sidebar').inert=$('#bar').inert=false
  backState()
  returnFocus?.focus({preventScroll:true})
}
function option(action,id,label,sub='',selected=false,symbol='folder'){
  return `<button class="pick" data-do="${action}" data-id="${html(id)}" aria-current="${selected}">
    ${icon(symbol)}<span class="grow ellipsis"><strong class="ellipsis">${html(label)}</strong>
    ${sub?'<small class="ellipsis">'+html(sub)+'</small>':''}</span>${icon(selected?'check':'right')}</button>`
}

const web=window.Telegram?.WebApp
const statusNames={running:'进行中',waiting:'待回答',done:'已完成',stopped:'已停止',idle:'空闲',
  interrupted:'待核实',failed:'失败',unsent:'待核实',stopping:'停止中',compacting:'压缩中'}
const color={running:'run',waiting:'ask',done:'done',failed:'fail',interrupted:'unknown',unsent:'unknown',stopping:'stopping',compacting:'run'}
const pill=state=>`<span class="pill ${color[state]||'stop'}">${statusNames[state]||'待核实'}</span>`
const active=t=>['running','waiting','stopping'].includes(t.status)
const drafts=new Map(),opened=new Set(),preferred={}
const visibleAgents=()=>Object.keys(agents).filter(a=>data.agents.includes(a))
const project=id=>data.projects.find(p=>p.id===id)
const listFor=(a,p)=>data.rows.filter(t=>t.agent===a&&t.project===p)
const choicesFor=a=>data.projects.filter(p=>p.configured||listFor(a,p.id).length)
const folder=p=>p.unavailable?'目录不可用':p.configured?'已配置目录 · '+p.folder:p.root+' / '+p.folder
const selectDefault=a=>data.rows.find(t=>t.agent===a)?.project||choicesFor(a)[0]?.id
let key='',seq=0,reading=0,sending=false,timer=0,noteTimer=0
let data,agent,projectId,thread=null,mode='queue',expanded=false,filter='',query='',scroll=0
let lastFeed='',lastActivity='',lastQuestions='',lastControls='',lastRows='',lastGuard='',modalGuard=''
function theme(){
  document.documentElement.classList.toggle('dark',web?.colorScheme==='dark')
  for(const [name,value] of Object.entries(web?.themeParams||{})){
    const css={bg_color:'--bg',secondary_bg_color:'--side',text_color:'--ink',button_color:'--blue'}[name]
    if(css&&/^#[0-9a-f]{6}$/i.test(value))document.documentElement.style.setProperty(css,value)
  }
}
function note(text,ms=3900){
  clearTimeout(noteTimer)
  $('#notice').textContent=text
  $('#notice').hidden=false
  noteTimer=setTimeout(()=>$('#notice').hidden=true,ms)
}
function backState(){
  if(web?.isVersionAtLeast('6.1'))web.BackButton[page||thread!==null?'show':'hide']()
}
function offline(text){
  $('#main').innerHTML=`<div class="blank">${tile('chat')}<h3>Pi Remote</h3><p>${html(text)}</p></div>`
  $('#tree').replaceChildren()
  $('#tools').replaceChildren()
  if(page)dismiss()
}
async function call(op,params={}){
  const controller=new AbortController()
  const timeout=setTimeout(()=>controller.abort(),op==='read'?13000:100000)
  try{
    const res=await fetch('/api',{method:'POST',headers:{'Content-Type':'application/json'},
      cache:'no-store',credentials:'omit',redirect:'error',signal:controller.signal,
      body:JSON.stringify({...params,key,op,seq:++seq})})
    if(res.status===401){
      key=''
      clearTimeout(timer)
      offline('验证失效，请关闭本页，从 Telegram 私聊菜单重新打开。')
      throw Error('请重新验证 Telegram 身份。')
    }
    const result=await res.json()
    if(!res.ok)throw Error(result.error||'请求未完成，请刷新。')
    return result
  }catch(e){
    if(e.name==='Error')throw e
    throw Error('连接未确认，请先核对原话题。不会自动重发。')
  }finally{clearTimeout(timeout)}
}
function pick(a,p){
  reading++
  schedule()
  agent=a
  projectId=p||selectDefault(a)
  preferred[a]=projectId
  opened.add(a)
  query=filter=''
  scroll=0
  expanded=false
  thread=null
  if(page)dismiss()
  renderHome()
}
function tree(){
  $('#tree').innerHTML=visibleAgents().map(a=>`<button class="agent" data-do="toggle" data-id="${a}" aria-expanded="${opened.has(a)}">
    ${logo(a)}<span class="grow">${agents[a]}</span>${icon(opened.has(a)?'up':'down')}</button>
    ${opened.has(a)?`<div class="projects">${choicesFor(a).map(p=>{
      const rows=listFor(a,p.id)
      const current=agent===a&&projectId===p.id
      return `<button class="project" data-do="pick" data-agent="${a}" data-id="${p.id}" aria-current="${current}">
       ${icon(current?'open':'folder')}<span class="ellipsis grow" title="${html(p.name)}">${html(p.name)}</span>
       ${rows.some(t=>t.status==='waiting')?'<span class="dot" aria-label="待回答"></span>':''}
       <span class="count">${rows.length}</span></button>`
    }).join('')}</div>`:''}`).join('')
}
function agentOptions(a,action){
  return visibleAgents().map(x=>`<button data-do="${action}" data-id="${x}" aria-pressed="${x===a}">${logo(x)}${agents[x]}</button>`).join('')
}
function renderHome(){
  backState()
  tree()
  const p=project(projectId)
  const order=`<span class="line order">${icon('order')}最近更新</span>`
  $('#main').innerHTML=`<section id="home">
    <div class="project-head wide">
      <span class="project-icon">${icon('open')}</span>
      <div class="grow"><h1 class="ellipsis">${html(p.name)}</h1>
        <div class="line path">${icon('server')}${html(folder(p))}</div></div>${newButton}
    </div>
    <div class="line mobile-head narrow"><div class="brand grow">${brand}</div>${newButton}${iconButton('reset','reload','刷新')}</div>
    <nav class="agent-tabs narrow" aria-label="切换 Agent">${agentOptions(agent,'agent')}</nav>
    <button class="mobile-project narrow" data-do="projects">${icon('open')}<strong class="ellipsis">${html(p.name)}</strong>${icon('down')}${order}</button>
    <div class="controls line">
      <label class="search grow">${icon('search')}<input type="search" id="query" placeholder="搜索项目内的对话" aria-label="搜索对话" value="${html(query)}">
      ${iconButton('close','clear','清空搜索')}</label>
      <label class="filter">${icon('filter')}<span></span>${icon('down')}<select aria-label="按状态筛选" id="filter">
      <option value="">全部状态</option>${Object.entries(statusNames).filter(([k])=>k!=='unsent').map(([k,v])=>`<option value="${k}">${v}</option>`).join('')}</select></label>
    </div>
    <header class="line list-head wide"><h2 class="line">项目对话 <span class="total"></span></h2>${order}</header>
    <div id="rows" aria-label="项目对话"></div>
  </section>`
  $('#filter').value=filter
  lastRows=''
  rows()
  $('#rows').scrollTop=scroll
}
function rows(){
  const q=query.trim().toLowerCase()
  const items=listFor(agent,projectId).filter(t=>
    (!filter||statusNames[t.status]===statusNames[filter])&&
    (!q||[t.title,t.phase,t.preview].join(' ').toLowerCase().includes(q)))
  $('.total').textContent=items.length
  $('.search button').hidden=!query
  $('.filter span').textContent=statusNames[filter]||'全部状态'
  $('.filter').classList.toggle('active',!!filter)
  const body=(expanded?items:items.slice(0,5)).map(t=>{
    const sub=[t.queued?'排队 '+t.queued+' 条':'',t.phase||t.preview||'查看对话'].filter(Boolean).join(' · ')
    const show=t.updated?relative(t.updated):'—'
    return `<button class="convo" data-do="detail" data-id="${t.thread}">
      ${tile(({running:'zap',waiting:'chat',failed:'box',done:'doc',stopped:'moon'})[t.status]||'chat')}
      <span class="subject"><strong class="ellipsis">${html(t.title)}</strong><small class="ellipsis">${html(sub)}</small></span>
      ${pill(t.status)}<time class="when" title="${t.updated?dateTime(t.updated):''}">${show}</time>${icon('right')}</button>`
  }).join('')+(items.length>5?`<button class="link more" data-do="more">${expanded?'收起，只看最近 5 条':'查看全部 '+items.length+' 条对话'}${icon(expanded?'up':'down')}</button>`:'')
  if(lastRows!==body||!body)$('#rows').innerHTML=body||`<div class="blank">${tile('chat')}<h3>${filter||query?'没有匹配的对话':'还没有对话'}</h3>
    ${filter||query?'<button class="link" data-do="all">清除筛选</button>':newButton}</div>`
  lastRows=body
}
function startCreate(){
  const p=project(projectId)
  draft={agent,id:p.unavailable?null:p.id,title:'',fresh:false}
  createForm()
}
function createForm(){
  page='new'
  const p=project(draft.id)
  const known=!draft.fresh
  const holder=data.rows.find(t=>t.project===draft.id&&t.held)
  const body=`<div class="field-title">选择 Agent</div>
    <div class="agent-choose">${agentOptions(draft.agent,'choose-agent')}</div>
    <div class="group"><div class="field-title">选择项目</div>
      <div class="segment">
        <button data-do="existing" aria-pressed="${known}">已有项目</button>
        <button data-do="browse" aria-pressed="${!known}">打开新项目</button>
      </div>
      <button class="pick outlined" data-do="${known?'existing':'browse'}">
        ${icon('open')}<span class="grow ellipsis"><strong class="ellipsis">${p?html(p.name):'选择项目'}</strong>
        <small class="ellipsis">${p?html(folder(p)):'仅已授权目录'}</small></span>${icon('right')}</button>
      ${holder?'<p class="note">项目已被占用。可先建话题，在原对话释放目录后再发送。</p>':''}
    </div>
    <div class="group"><label class="field-title" for="title">对话名称 <span>（选填）</span></label>
      <input id="title" class="input" maxlength="48" placeholder="默认使用引擎和创建时间" value="${html(draft.title)}"></div>
    <p class="note">将在 Telegram 私聊创建话题。发送第一条任务时才启动 Agent。</p>`
  sheet('新建对话',body,`<button class="primary" data-do="create" ${!p?'disabled':''}>创建对话</button>`)
}
function chooseProjects(kind){
  page=kind
  let list,body=''
  if(kind==='projects'){
    list=choicesFor(agent)
    body=list.map(p=>option('pick',p.id,p.name,listFor(agent,p.id).length+' 条对话',p.id===projectId)).join('')
    sheet(agents[agent]+' 的项目',body,`<button class="primary" data-do="new">${icon('plus')}新建对话</button>`)
    return
  }
  const browse=kind==='browse'
  list=data.projects.filter(p=>!p.unavailable&&(browse?!p.configured:p.configured||data.rows.some(t=>t.project===p.id)))
  if(browse)body='<p class="note">可打开已授权目录下一级的 Git 仓库和已登记工作树。</p>'
  body+=list.map(p=>option('choose-project',p.id,browse?p.folder:p.name,folder(p),draft.id===p.id)).join('')||'<div class="blank">暂无可打开的目录</div>'
  sheet(browse?'选择服务器文件夹':'选择已有项目',body,'','create-form')
}

function messageRow(t,m){
  const mine=m.who!=='agent'
  const label=mine?m.who==='steer'?'补充本轮':'我':agents[t.agent]
  return `<article class="message ${mine?'mine':''}">${mine?'':logo(t.agent)}
    <div class="copy"><div class="by">${label} · ${dateTime(m.at*1000)} ${html(m.receipt)}</div>
    <div class="bubble">${html(m.text)}</div></div></article>`
}
function plan(t){
  if(!t.plan.length)return ''
  return `<div class="line plan-title">任务计划 <small>${t.plan.filter(s=>s[0]==='✓').length} / ${t.plan.length}</small></div>
  <ol class="steps">${t.plan.map(([mark,name])=>`<li class="line ${mark==='✓'?'checked':mark==='●'?'current-step':''}">
    <span>${mark==='✓'?icon('check'):''}</span>${html(name)}</li>`).join('')}</ol>`
}
function activity(t){
  const busy=active(t)||t.status==='compacting'
  if(!busy&&!t.timeline.length)return ''
  return `<section class="progress">
   <div class="line phase">${pill(t.status)}<strong class="grow ellipsis">${html(t.phase||'上轮记录')}</strong>
   <time>${two(Math.floor(t.elapsed/60))}:${two(t.elapsed%60)}</time></div>
   ${plan(t)}${t.workers.slice(0,3).map(([name,state])=>`<div class="line child">${icon('layers')}子任务<span class="ellipsis">${html(name)} · ${html(state)}</span></div>`).join('')}
   ${t.supplement?`<div class="note">补充指令 · ${html(t.supplement)}</div>`:''}
   <button class="line trace" data-do="trace">${icon('order')}<span class="ellipsis grow">${html(t.timeline.at(-1)||t.context)}</span><b>执行记录</b>${icon('right')}</button>
   </section>${t.partial?`<div class="partial">${html(t.partial)}</div>`:''}`
}
function question(q){
  return `<section class="question" data-question="${q.id}" data-index="${q.index}">
    <div class="note">第 ${q.index+1} / ${q.total} 题 · ${q.multiple?'可多选':q.choices.length?'单选':'文字回答'}</div>
    <strong>${html(q.text)}</strong>
    <div class="answers">${q.choices.map((label,i)=>`<button class="link" data-do="choice" data-id="${i}" aria-pressed="${q.selected.includes(i)}">${html(label)}</button>`).join('')}</div>
    ${q.free?'<input class="input" placeholder="只回答这道问题" aria-label="填写回答" maxlength="4000">':''}
    <div class="line"><button class="link" data-do="cancel-question">取消问答</button>
    ${q.multiple||q.free?'<button class="primary" data-do="answer">提交回答</button>':''}</div>
    </section>`
}
function trace(){
  page='trace'
  const t=data.detail
  const list=[...t.workers.map(([name,state])=>name+' · '+state),...t.timeline]
  sheet('执行记录',plan(t)+`<ol class="events">${list.map(x=>`<li>${html(x)}</li>`).join('')}</ol>
    <p class="note">${html(t.context||'暂无更多用量数据')}</p>`)
}
function queued(t){
  const m=t.queue[0]
  if(!m)return ''
  return `<div class="line queued"><button data-do="queue" class="grow line"><b>排队 ${t.queue.length}/5</b>
    <span class="ellipsis">${html(m.text)}</span>${icon('up')}</button>
    ${t.canSteer?`<button class="link" data-do="promote" data-id="${m.id}">提前补充</button>`:''}
    ${iconButton('close','cancel','取消第一条排队消息','',m.id)}</div>`
}
function showQueue(){
  page='queue'
  const t=data.detail
  sheet('排队消息 · '+t.queue.length+'/5',t.queue.map((m,i)=>`<div class="pending"><span>${i+1}. ${html(m.text)}</span>
    <div class="line">${t.canSteer?`<button class="link" data-do="promote" data-id="${m.id}">提前补充到本轮</button>`:''}
    <button class="link danger" data-do="cancel" data-id="${m.id}">取消排队</button></div></div>`).join(''))
}
function editor(t){
  const owner=data.rows.find(x=>x.project===t.project&&x.held&&x.thread!==thread)
  if(owner)return `<div class="line notice">目录已被「${html(owner.title)}」占用<button data-do="detail" data-id="${owner.thread}" class="link">前往占用对话</button></div>`
  if(['stopping','compacting','interrupted','unsent'].includes(t.status))return `<div class="line notice">${html(t.phase||'请核对 Telegram 原话题后再继续。')}
    <button class="link" data-do="telegram">打开原话题</button></div>`
  const running=active(t)
  return `${queued(t)}${running?`<div class="line routes">
    <button data-do="route" data-id="queue" aria-pressed="${mode==='queue'}">${icon('layers')}排队发送</button>
    ${t.canSteer?`<button data-do="route" data-id="steer" aria-pressed="${mode==='steer'}">${icon('zap')}补充本轮</button>`:''}
    <button class="danger" data-do="stop">${icon('square')}停止</button></div>`:''}
    <div class="line"><textarea id="message" class="input grow" rows="1" maxlength="12000" aria-label="输入消息"
      placeholder="${!running?'输入消息…':mode==='steer'?'补充当前任务的要求…':'本轮结束后按顺序发送…'}">${html(drafts.get(thread)||'')}</textarea>
    <button class="primary" data-do="send" aria-label="发送">${icon('send')}</button></div>
    ${t.questions.length?'<div class="note">请在问题卡内作答，底部输入会作为下一个任务。</div>':''}`
}
function resize(){
  const el=$('#message')
  if(!el)return
  el.readOnly=sending
  el.style.height='auto'
  el.style.height=Math.min(120,el.scrollHeight)+'px'
  $('[data-do=send]').disabled=!el.value.trim()||sending
}
function detailView(){
  const t=data.detail
  if(!t||thread!==t.thread)return
  const fresh=$('#details')?.dataset.thread!==String(thread)
  if(fresh){
    lastFeed=lastActivity=lastQuestions=lastControls=lastGuard=''
    mode='queue'
    $('#main').innerHTML=`<section id="details" data-thread="${thread}"><header class="detail-head line">
      ${iconButton('back','home','返回列表')}<div class="grow"><h1 class="ellipsis"></h1><small class="ellipsis"></small></div>
      ${iconButton('reset','reload','刷新')}${iconButton('dots','options','更多操作')}</header>
      <div id="feed"><div id="past" class="note">这里显示服务本次启动后的近期消息。更早内容见 <button class="link" data-do="telegram">Telegram 原话题</button></div>
        <div id="messages"></div><div id="activity"></div><div id="question-area"></div></div>
      <div id="compose"></div></section>`
    backState()
  }
  const feed=$('#feed')
  const atEnd=fresh||feed.scrollHeight-feed.scrollTop-feed.clientHeight<55
  $('.detail-head h1').textContent=t.title
  $('.detail-head small').textContent=agents[t.agent]+' · '+project(t.project).name+' · '+statusNames[t.status]
  const rows=t.messages.map(m=>messageRow(t,m)).join('')
  if(rows!==lastFeed){$('#messages').innerHTML=rows;lastFeed=rows}
  const progress=activity(t)
  if(lastActivity!==progress){
    $('#activity').innerHTML=progress
    lastActivity=progress
  }
  const questions=t.questions.map(question).join('')
  if(lastQuestions!==questions){$('#question-area').innerHTML=questions;lastQuestions=questions}
  const expired=mode==='steer'&&(!t.canSteer||t.guard!==lastGuard)
  if(expired){
    mode='queue'
    if(drafts.get(thread))note('本轮已变化，补充内容已保留，请确认后再发。')
  }
  lastGuard=t.guard
  const holder=data.rows.find(x=>x.project===t.project&&x.held&&x.thread!==thread)
  const controls=JSON.stringify([mode,t.guard,t.queue,t.canSteer,t.status,holder?.thread])
  if(controls!==lastControls){
    const focus=document.activeElement===$('#message')
    $('#compose').innerHTML=editor(t)
    lastControls=controls
    resize()
    if(focus)$('#message')?.focus({preventScroll:true})
  }
  if(atEnd)feed.scrollTop=feed.scrollHeight
}
function options(){
  page='options'
  const t=data.detail
  sheet('对话操作',option('telegram','','打开 Telegram 原话题','查看历史消息和原生控制台',false,'send')+
    option('trace','','执行记录','计划、操作与用量',false,'order')+
    (t.ready&&!active(t)?option('release','','关闭会话并释放目录','保留话题。下次发送会新开上下文。',false,'close'):''))
}
function confirmAction(action){
  page=action
  const t=data.detail,stop=action==='stop'
  const label=stop?'停止本轮':'释放目录'
  modalGuard=t.guard
  sheet(label+'？',`<p class="warning">${html(t.title)}</p><p class="note">${stop?
    '会清空本话题的 '+t.queue.length+' 条排队消息，已经执行的操作无法撤销。':
    '关闭当前 Agent 会话，其他话题才可以使用这个目录。旧上下文不会自动接续。'}</p>`,
    `<button class="primary red" data-do="confirm" data-id="${action}">确认${label}</button>`)
}

function schedule(){
  clearTimeout(timer)
  if(key)timer=setTimeout(()=>{if(!document.hidden&&!page&&!sending)read();else schedule()},thread===null?5000:1750)
}
function connection(ok){
  document.body.classList.toggle('offline',!ok)
  $('#tools').innerHTML=`<span id="conn" class="${ok?'':'bad'}">${ok?'已连接':'连接中断'}</span>${iconButton('reset','reload','刷新')}`
}
async function read(op='read'){
  if(!key)return false
  const gen=++reading
  const target=thread
  clearTimeout(timer)
  try{
    const next=await call(op,{thread:target})
    if(!key||gen!==reading||target!==thread||sending)return false
    next.rows.sort((a,b)=>b.updated-a.updated||b.thread-a.thread)
    data=next
    connection(true)
    if(!agent||!project(projectId)){
      agent=data.rows[0]?.agent||data.default
      projectId=selectDefault(agent)
      opened.add(agent)
    }
    if(thread!==null&&!data.detail){thread=null;note('话题不可用，请回到 Telegram 核实。')}
    if(thread!==null){
      agent=data.detail.agent
      projectId=data.detail.project
      opened.add(agent)
      tree()
      detailView()
    }else if(!$('#home'))renderHome()
    else{tree();rows()}
    return true
  }catch(e){
    if(key&&gen===reading){
      connection(false)
      note(e.message,6000)
      if(!data)$('#main').innerHTML='<div class="blank"><h3>暂时无法同步</h3><button class="link" data-do="reload">重试</button></div>'
    }
    return false
  }finally{if(gen===reading)schedule()}
}
async function change(op,fields={}){
  if(sending||!key)return
  const current=thread
  const guard=data.detail?.guard
  if(op!=='create'&&(!guard||data.detail.thread!==thread))return
  sending=true
  reading++
  clearTimeout(timer)
  document.body.classList.add('sending')
  const label=$('[data-do="create"]')
  if(label)label.disabled=true
  resize()
  note('正在提交…',100000)
  try{
    const response=await call(op,{thread,guard,...fields})
    if(page)dismiss()
    if(['queue','steer','send'].includes(op)){
      drafts.delete(current)
      if($('#message'))$('#message').value=''
      mode='queue'
      lastControls=''
    }
    if(op==='create'){thread=response.thread;scroll=0;filter=query='';expanded=false}
    note(response.notice||'已提交')
  }catch(e){
    note(e.message,7000)
    if(page&&page!=='new')dismiss()
  }finally{
    sending=false
    if(label)label.disabled=false
    document.body.classList.remove('sending')
    resize()
    await read()
  }
}
async function submit(){
  const t=data.detail
  const text=$('#message')?.value.trim()
  if(!t||t.thread!==thread||!text||sending)return
  if(active(t)&&mode==='queue'&&t.queue.length>=5)return note('队列已满，请先取消一条。')
  await change(active(t)?mode:'send',{text})
}
function back(){
  if(sending)return
  if(page){
    if(['existing','browse'].includes(page))createForm()
    else dismiss()
  }else if(thread!==null){
    thread=null
    renderHome()
    read()
  }
}
async function handle(b){
  if(sending||!key)return
  const {do:action,id}=b.dataset
  const t=data?.detail
  switch(action){
    case 'home': case 'close':back();break
    case 'reload': if(await read())note('已刷新',1300);break
    case 'toggle':
      if(opened.has(id))opened.delete(id)
      else opened.add(id)
      tree()
      break
    case 'agent':pick(id,preferred[id]);break
    case 'pick':pick(b.dataset.agent||agent,id);break
    case 'projects':chooseProjects('projects');break
    case 'detail':
      if(page)dismiss()
      if($('#rows'))scroll=$('#rows').scrollTop
      thread=Number(id)
      $('#main').innerHTML=`<div class="blank"><p>正在加载对话…</p><button class="link" data-do="home">返回列表</button></div>`
      await read()
      break
    case 'clear': case 'all':
      query=$('#query').value=''
      if(action==='all')filter=$('#filter').value=''
      expanded=false
      rows()
      break
    case 'more':
      expanded=!expanded
      rows()
      $('#rows').scrollTop=expanded?$('.convo').offsetHeight*4:0
      break
    case 'new':startCreate();break
    case 'create-form':createForm();break
    case 'choose-agent':draft.agent=id;createForm();break
    case 'existing':chooseProjects('existing');break
    case 'browse':
      if(await read('scan')&&page==='new')chooseProjects('browse')
      break
    case 'choose-project':
      draft.id=id
      draft.fresh=page==='browse'
      createForm()
      break
    case 'create':await change('create',{agent:draft.agent,project:draft.id,title:draft.title});break
    case 'options':options();break
    case 'telegram':
      if(page)dismiss()
      if(t.link)web.openTelegramLink(t.link)
      else web.close()
      break
    case 'trace':trace();break
    case 'route':
      mode=id
      detailView()
      $('#message')?.focus({preventScroll:true})
      break
    case 'queue':showQueue();break
    case 'promote': case 'cancel':await change(action,{id});break
    case 'send':await submit();break
    case 'stop': case 'release':confirmAction(action);break
    case 'confirm':await change(id,{guard:modalGuard});break
    case 'choice':case 'answer':case 'cancel-question':{
      const card=b.closest('.question')
      const q=t.questions.find(x=>x.id===Number(card.dataset.question))
      if(!q)return
      if(action==='choice'&&q.multiple){
        b.setAttribute('aria-pressed',String(b.getAttribute('aria-pressed')!=='true'))
        return
      }
      const choices=action==='choice'?[Number(id)]:[...card.querySelectorAll('[aria-pressed=true]')].map(el=>Number(el.dataset.id))
      const text=action==='answer'?card.querySelector('input')?.value.trim()||'':''
      if(action==='answer'&&!choices.length&&!text)return note('请先选择或填写回答。')
      await change('answer',{id:q.id,index:Number(card.dataset.index),choices,text,cancel:action==='cancel-question'})
      break
    }
  }
}
document.addEventListener('click',event=>{
  if(event.target===$('#overlay')&&!sending){dismiss();return}
  const button=event.target.closest('button[data-do]')
  if(button&&!button.disabled)handle(button).catch(()=>note('操作未确认，请刷新后核实。'))
})
document.addEventListener('input',event=>{
  const el=event.target
  if(el.id==='query'){query=el.value;expanded=false;rows();$('#rows').scrollTop=0}
  if(el.id==='title')draft.title=el.value
  if(el.id==='message'){drafts.set(thread,el.value);resize()}
})
document.addEventListener('change',e=>{
  if(e.target.id==='filter'){filter=e.target.value;expanded=false;rows();$('#rows').scrollTop=0}
})
document.addEventListener('keydown',e=>{
  if(e.isComposing)return
  if(e.key==='Escape')back()
  if(e.key==='Enter'&&e.target.id==='message'&&!e.shiftKey&&!matchMedia('(pointer:coarse)').matches){
    e.preventDefault()
    submit()
  }
})
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden&&!sending&&!page)read()
})
async function boot(){
  if(!web?.initData){offline('请从 Telegram 机器人私聊中的「对话中心」菜单进入。');return}
  theme()
  web.onEvent('themeChanged',theme)
  if(web.isVersionAtLeast('6.1'))web.BackButton.onClick(back)
  web.ready()
  web.expand()
  $('#main').innerHTML='<div class="blank"><h3>正在同步你的项目…</h3></div>'
  try{
    key=(await call('auth',{init:web.initData})).key
    await read()
  }catch(e){offline(e.message)}
}
boot()
