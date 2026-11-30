async function api(path, body) {
  const response=await fetch(path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const data=await response.json();if(!response.ok)throw Error(data.error||'读取失败');return data;
}
const $=s=>document.querySelector(s);
// Display only: source responses, rules and ledgers stay unchanged.
const numeric='[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?';
function num(value, signed=false){
  if(value===null||value===undefined||String(value).trim()===''||!Number.isFinite(Number(value)))return '待回填';
  const n=Number(value);return (signed&&n>=0?'+':'')+n.toFixed(2);
}
function unit(value,volume=false){
  const n=Number(value);if(!Number.isFinite(n))return '暂无';
  const base=Math.abs(n)>=1e8?1e8:1e4;
  return (n/base).toFixed(2)+(volume?(base===1e8?' 亿手':' 万手'):(base===1e8?' 亿元':' 万元'));
}
function readable(text){
  return String(text).replace(/ST=True/g,'排除 ST').replace(/暂无数据%/g,'待回填')
    .replace(new RegExp('('+numeric+')\\s*元','g'),(_,n)=>unit(n))
    .replace(new RegExp('('+numeric+')\\s*手','g'),(_,n)=>unit(n,true))
    .replace(new RegExp('('+numeric+')%','g'),(_,n)=>num(n)+'%')
    .replace(/[+-]?\d+(?:\.\d+)?[eE][+-]?\d+/g,n=>num(n));
}
function field(line,label){const m=line.match(new RegExp('(?:^|[|｜])\\s*'+label+'\\s*('+numeric+')'));return m?m[1]:null;}
function screenText(text){
  const rows=[];
  for(const line of text.split('\n')){
    const name=line.match(/^(\d{6})\s+(.+?)\s*[|｜]/);if(!name)continue;
    const group=line.split(/[|｜]/)[1].trim();
    // The archive-card section repeats a code with its actual trigger rule.
    const label=group.startsWith('超跌放量')?'超跌放量':group;
    const ratio=field(line,'量比');
    rows.push(`${name[1]} ${name[2]}｜${label}｜涨跌 ${num(field(line,'涨跌幅'))}%｜收盘 ${num(field(line,'收盘价'))}｜量比 ${ratio===null?'暂无':num(ratio)}｜成交额 ${field(line,'成交额')===null?'暂无':unit(field(line,'成交额'))}｜总市值 ${field(line,'总市值')===null?'暂无':unit(field(line,'总市值'))}`);
  }
  return '排除 ST、股价低于 2 元、成交额低于 5000 万；每组最多 10 只，按成交额排序。\n'+(rows.join('\n')||'暂无筛选数据');
}
function briefText(text,d){
  const lines=String(text).split('\n');
  const result=lines.filter(l=>/^(?:收盘简报|盘前简报|生成时间|沪深300|纳斯达克100|最强|成绩单|样本不足|记分牌截至|规则 .+ 触发)/.test(l));
  for(let i=0;i<result.length;i++){
    if(/^沪深300：|^纳斯达克100：/.test(result[i])){const m=result[i].match(/^([^：]+)：([+-]?[\d.]+)%/);if(m)result[i]=`${m[1]}：点位暂无，涨跌 ${num(m[2],true)}%`;}
    if(result[i].startsWith('成绩单：'))result[i]=result[i].replace('成绩单：累计信号数','记分牌：共').replace('；已满5日样本',' 条；5日样本').replace(/；5日胜率 无；5日平均涨跌幅 无/,'；样本不足');
  }
  if(d){const rows=d.scoreboard.rows;const day=d.scoreboard.as_of;const count=rows.filter(r=>r.date===day).length;
    result.push(`信号：${day||'暂无日期'} 共 ${count} 只`);
    const samples=rows.filter(r=>r.return_5!==''&&r.return_5!=null).length;
    // Use the source's saved scoreboard summary where present; never invent returns.
    if(!result.some(l=>l.startsWith('记分牌')))result.push(`记分牌：共 ${rows.length} 条，5日样本 ${samples} 条`+(samples?'':'；样本不足'));
  }
  return readable(result.join('\n')||'暂无简报');
}
async function load(){
  try{const d=await api('/api/stocks');
    $('#status').textContent=d.real_data?'':'本机样本测试';
    $('#indices .time').textContent='更新于 '+d.indices.queried_at+'，最多缓存 5 分钟';
    const panel=$('#indices .content');panel.replaceChildren();
    if(!d.indices.rows.length)panel.textContent='暂时取不到';
    for(const row of d.indices.rows){const p=document.createElement('p');p.className='quote';
      const up=Number(row.distance_up),down=Number(row.distance_down);
      p.textContent=`${row.name} ${num(row.pct,true)}%｜${up<0?'已超过 +2% 线 '+num(-up):'距 +2% 线 '+num(up)} 点｜${down<0?'已低于 -2% 线 '+num(-down):'距 -2% 线 '+num(down)} 点（源时间 ${row.data_time_raw} / ${row.timezone}）`;panel.append(p);}
    const count=d.screen.text.match(/来源列表\s*(\d+)\s*只/);
    $('#screen .time').textContent=`数据截至 ${d.screen.as_of||'暂无日期'} 收盘 · 全市场 ${count?count[1]:'数量暂无'} 只`;
    $('#screen .content').textContent=screenText(d.screen.text);
    $('#scoreboard .time').textContent='触发条件：跌幅≥5%、换手率≥5%、成交额≥1 亿';
    $('#scoreboard .content').textContent=d.scoreboard.rows.map(r=>`${r.date} ${r.code} ${r.name}｜${String(r.rules).startsWith('超跌放量')?'超跌放量':readable(r.rules)}｜收盘 ${num(r.close)} 元｜`+[1,3,5].map(n=>`${n}日 ${num(r['return_'+n])}${num(r['return_'+n])==='待回填'?'':'%'}`).join('｜')).join('\n')||'暂无规则触发';
    $('#brief .time').textContent='';$('#brief .content').textContent=briefText(d.brief.text,d);
  }catch(e){$('#status').textContent=e.message;}
}
$('#ask').addEventListener('submit', async e=>{e.preventDefault();try{$('#answer').textContent='正在核对证据…';$('#answer').textContent=readable((await api('/api/stocks/ask',{question:$('#question').value})).answer);}catch(e){$('#answer').textContent=e.message;}});
for(const kind of ['pre','close'])$('#'+kind).addEventListener('click', async()=>{try{$('#brief .content').textContent=briefText((await api('/api/stocks/brief',{kind})).text, null);}catch(e){$('#brief .content').textContent=e.message;}});
$('#ingest').addEventListener('click', async()=>{try{$('#ingest-result').textContent='新增 '+(await api('/api/stocks/ingest',{})).added+' 条通知';}catch(e){$('#ingest-result').textContent=e.message;}});
load();setInterval(load,300000);
if($('#recommend'))$('#recommend').addEventListener('submit', async e=>{e.preventDefault();try{await api('/api/stocks/recommend',Object.fromEntries(new FormData(e.target)));$('#recommend-result').textContent='已登记；刷新页面查看账本。';}catch(error){$('#recommend-result').textContent=error.message;}});
