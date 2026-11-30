"""DeepSeek official SSE transport. No retries, redirects, key logging or local fallback."""
import json,os,urllib.request,urllib.error
PREFIX='deepseek-cloud:'
ENDPOINT='https://api.deepseek.com/chat/completions'
def is_cloud(model):return model.startswith(PREFIX)
def error_message(code):
 return {401:'DeepSeek密钥验证失败（401），请在本机重新配置密钥。',402:'DeepSeek账户余额不足（402），请自行检查余额。',429:'DeepSeek请求限流（429），本次未重试，请稍后再试。',400:'DeepSeek请求参数无效（400），本次未重试。',422:'DeepSeek请求参数无效（422），本次未重试。'}.get(code,f'DeepSeek服务请求失败（HTTP {code}），本次未重试。')
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
class CloudResponse:
 def __init__(self,response,allow_tools=False):self.response=response;self.allow_tools=allow_tools
 def __enter__(self):return self
 def __exit__(self,*args):self.response.close()
 def __iter__(self):
  finish=None;usage={};data=[];calls={}
  for raw in self.response:
   line=raw.decode('utf8').rstrip('\r\n')
   if line.startswith(':'):continue
   if line.startswith('data:'):data.append(line[5:].lstrip());continue
   if line or not data:continue
   payload='\n'.join(data);data=[]
   if payload=='[DONE]':
    if finish!='stop' and not (self.allow_tools and finish=='tool_calls' and calls):raise RuntimeError('DeepSeek回复未完整结束（截断、过滤或缺少结束标记），本次不保存。')
    yield (json.dumps({'done':True,'usage':usage,**({'tool_calls':list(calls.values())} if calls else {})})+'\n').encode();return
   try:event=json.loads(payload)
   except ValueError:raise RuntimeError('DeepSeek返回的流式数据无法读取，本次不保存。') from None
   if event.get('error'):raise RuntimeError('DeepSeek返回错误，本次不保存且未重试。')
   if isinstance(event.get('usage'),dict):usage={k:v for k,v in event['usage'].items() if k in ('prompt_tokens','completion_tokens','total_tokens','prompt_cache_hit_tokens','prompt_cache_miss_tokens') and isinstance(v,int) and v>=0}
   for choice in event.get('choices',[]):
    if choice.get('finish_reason'):finish=choice['finish_reason']
    content=choice.get('delta',{}).get('content')
    for part in choice.get('delta',{}).get('tool_calls',[]):
     if not self.allow_tools:raise RuntimeError('当前入口不支持工具调用。')
     index=part.get('index')
     if type(index)!=int or not 0<=index<16:raise RuntimeError('工具调用数据无效。')
     call=calls.setdefault(index,{'id':'','type':'function','function':{'name':'','arguments':''}})
     call['id']+=part.get('id','');call['function']['name']+=part.get('function',{}).get('name','');call['function']['arguments']+=part.get('function',{}).get('arguments','')
     if len(call['function']['arguments'])>4096:raise RuntimeError('工具参数过长。')
    if isinstance(content,str) and content:yield (json.dumps({'message':{'content':content}},ensure_ascii=False)+'\n').encode('utf8')
  raise RuntimeError('DeepSeek连接在完整结束前中断，本次不保存。')
def open_chat(messages,model,*,tools=None,tool_choice=None):
 key=os.environ.get('DEEPSEEK_API_KEY','').strip()
 if not key:raise RuntimeError('未配置DeepSeek密钥。请在本机运行 training/chat_cloud.cmd 隐藏输入，不要将密钥发到聊天。')
 try:limit=int(os.environ.get('ORVYTH_CLOUD_MAX_TOKENS','512'))
 except ValueError:raise RuntimeError('ORVYTH_CLOUD_MAX_TOKENS必须是16到2048的整数。') from None
 if not 16<=limit<=2048:raise RuntimeError('ORVYTH_CLOUD_MAX_TOKENS必须在16到2048之间。')
 payload={'model':model.removeprefix(PREFIX),'messages':messages,'stream':True,'stream_options':{'include_usage':True},'thinking':{'type':'disabled'},'max_tokens':limit}
 if tools is not None:payload.update(tools=tools,tool_choice=tool_choice or 'auto')
 request=urllib.request.Request(ENDPOINT,data=json.dumps(payload,ensure_ascii=False).encode('utf8'),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json','Accept':'text/event-stream'},method='POST')
 try:return CloudResponse(urllib.request.build_opener(NoRedirect()).open(request,timeout=90),allow_tools=tools is not None)
 except urllib.error.HTTPError as error:
  code=error.code;error.close();raise RuntimeError(error_message(code)) from None
 except (OSError,urllib.error.URLError):raise RuntimeError('DeepSeek连接失败或超时，本次未重试，也未切换本地模型。') from None
