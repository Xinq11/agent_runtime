const assert = require('node:assert/strict');
const test = require('node:test');
// Load the real client and reducer with the project's existing TypeScript dev dependency.
const fs = require('node:fs');
const ts = require('typescript');
require.extensions['.tsx'] = require.extensions['.ts'] = (mod, file) => {
  const {outputText} = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
    compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX},
  });
  mod._compile(outputText, file);
};
const {streamChatSSE, streamApprovalResumeSSE, recoverFromHistory} = require('../src/shared/api/client.ts');
const {applyStreamEventToItem} = require('../src/features/chat/sseReducer.ts');
const {buildEChartsOption} = require('../src/shared/components/chartOptions.ts');
const {tryParseChartSpec} = require('../src/shared/components/chartSpec.ts');
const {replyText} = require('../src/shared/assistantTurn.ts');
const {restoreChatHistory} = require('../src/features/chat/chatHistory.ts');
const {ChartBlock} = require('../src/shared/components/ChartBlock.tsx');
const {createElement} = require('react');
const {renderToString} = require('react-dom/server');

test('done replaces the streamed draft with the accepted final answer', () => {
  const turns = [{id: 'reply', content: '', draft: {step:1, text:'draft'}, activities: []}];
  for (const answer of ['reviewed', '']) {
    const [result] = applyStreamEventToItem(turns, 'reply', 'done', {answer});
    assert.equal(replyText(result), answer);
    assert.equal(result.draft, undefined);
  }
});

test('selecting two traces applies only the latest snapshot, even when it arrives first', async (t) => {
  const react = require('react');
  const {useChatSession} = require('../src/features/chat/useChatSession.ts');
  const applied = [];
  const useState = react.useState;
  t.mock.method(react, 'useState', initial => {
    const [value, setValue] = useState(initial);
    return [value, next => {
      if (next?.trace_id) applied.push(next.trace_id);
      setValue(next);
    }];
  });
  let session;
  function CaptureSession() { session = useChatSession(); return null; }
  renderToString(createElement(CaptureSession));
  const pending = new Map();
  t.mock.method(globalThis, 'fetch', url => new Promise(resolve => {
    const trace = new URL(url, 'http://local').searchParams.get('trace_id');
    assert.ok(trace && !pending.has(trace));
    pending.set(trace, () => resolve(Response.json({trace_id: trace})));
  }));
  const first = session.selectTrace('A');
  const second = session.selectTrace('B');
  session.selectTrace('B');
  pending.get('B')();
  await second;
  pending.get('A')();
  await first;
  assert.deepEqual(applied, ['B']);
});

test('uploads queued by one composer stay in its thread after navigation', async (t) => {
  const {useChatSession} = require('../src/features/chat/useChatSession.ts');
  const {File} = require('node:buffer');
  let session;
  function CaptureSession() {
    session = useChatSession();
    return null;
  }
  renderToString(createElement(CaptureSession));
  const {activeThreadId, uploadAttachment} = session;
  const urls = [];
  let finishFirst;
  const firstPending = new Promise(resolve => { finishFirst = resolve; });
  t.mock.method(globalThis, 'fetch', async (url, {body}) => {
    urls.push(url);
    if (url === '/api/v1/threads') {
      assert.equal(JSON.parse(body).thread_id, activeThreadId);
      return Response.json({thread_id: activeThreadId});
    }
    if (urls.length === 2) await firstPending;
    return Response.json({file: {logical_path: body.get('file').name}});
  });
  const batch = (async () => {
    for (const [index, name] of ['first.png', 'second.png'].entries()) {
      await uploadAttachment(new File([], name), index === 0);
    }
  })();
  session.newThread();
  finishFirst();
  await batch;
  assert.deepEqual(urls, ['/api/v1/threads', ...Array(2).fill(`/api/v1/threads/${activeThreadId}/files`)]);
});

test('chart cards render object titles and ignore malformed display labels', () => {
  const title = {text: 'Q3 费用'};
  for (const chart of [
    {type: 'bar', title, x: ['7月'], data: [52]},
    {type: 'pie', title, data: [{name: '住宿', value: 52}]},
    {title, series: [{type: 'bar', data: [52]}]},
    {echartsOption: {title, series: [{type: 'bar', data: [52]}]}},
  ]) {
    const spec = tryParseChartSpec(JSON.stringify({...chart, unit: {}, unitRight: []}));
    assert.equal(spec.title, title.text);
    assert.equal(spec.unit, undefined);
    assert.equal(spec.unitRight, undefined);
    assert.match(renderToString(createElement(ChartBlock, {spec})), /Q3 费用/);
  }
  const spec = tryParseChartSpec(JSON.stringify({type: 'bar', title: {text: {}}, x: ['7月'], data: [52]}));
  assert.equal(spec.series[0].name, '数值');
  assert.match(renderToString(createElement(ChartBlock, {spec})), /数据可视化图表/);
});

test('approval card reports consumption only when the server has recorded it', () => {
  const {ApprovalCard} = require('../src/features/chat/ApprovalCard.tsx');
  const render = (decision, consumed_at, status) => renderToString(createElement(ApprovalCard, {
    itemId: 'a', ticket: {decision, consumed_at, review_id: 'r', tool_name: 'submit', summary: {}}, status,
    onDecision: () => {},
  }));
  assert.match(render('approved', null), /已同意，票据未消费/);
  assert.match(render('approved', 123), /已同意并消费审批票据/);
  assert.match(render('rejected', null), /已拒绝执行/);
  assert.match(render('pending', null, 'unknown'), /审批结果待确认/);
});

test('reloading an expired approval shows its cancellation reason and removes the action', () => {
  const [turn] = restoreChatHistory([
    {role: 'assistant', tool_calls: [{id: 'call', name: 'submit'}]},
    {role: 'tool', tool_call_id: 'call', content: '[cancelled] 审批已过期', metadata: {ok: false, cancelled: true}},
  ], {active_run: null, approvals: []});
  assert.equal(turn.approval, undefined);
  assert.equal(turn.activities[0].phase, 'error');
  assert.equal(turn.activities[0].detail, '审批已过期');
});

test('restoring and resuming an approval keeps each same-name call on one card', () => {
  const tool = 'submit_approval';
  const messages = [
    {role: 'user', content: '提交审批'},
    {role: 'assistant', tool_calls: ['first', 'second', 'queued'].map(id => ({id, name: tool}))},
    {role: 'tool', tool_call_id: 'first', content: 'APR-1', metadata: {ok: true}},
  ];
  const ticket = {run_id: 'r', decision: 'pending', review_id: 'a', tool_name: tool,
    summary: {tool_call_id: 'second', args: {amount: 52}}};
  const snap = {active_run: {status: 'paused', run_id: 'r', trace_id: 'tr'}, approvals: [ticket]};
  const items = restoreChatHistory(messages, snap);
  const turn = items.at(-1);
  assert.deepEqual(turn.activities.map(a => [a.toolCallId, a.phase]),
    [['first', 'done'], ['second', 'paused'], ['queued', 'waiting']]);
  assert.equal(turn.approval, ticket);
  const resumed = applyStreamEventToItem(items, turn.id, 'tool_status',
    {tool, tool_call_id: 'second', phase: 'done', ok: true}).at(-1);
  assert.deepEqual(resumed.activities.map(a => a.id), turn.activities.map(a => a.id));
  assert.equal(resumed.activities[1].phase, 'done');
  assert.equal(resumed.activities[2].phase, 'waiting');
  assert.doesNotMatch(renderChat([{...resumed,approval:undefined}],true),/生成中/);
  assert.deepEqual(resumed.activities[1].args, {amount: 52});

  // The state snapshot may have been read immediately before another client decided.
  const decided = restoreChatHistory([...messages,
    {role: 'tool', tool_call_id: 'second', metadata: {ok: false}, content: 'rejected'}], snap).at(-1);
  assert.equal(decided.approval, undefined);
  assert.deepEqual(decided.activities.map(a => a.phase), ['done', 'error']);
});

test('pie and funnel accept named slices in a series, at the root, or paired with labels', () => {
  const data = [{name:'住宿超标',value:46000},{name:'机票超标',value:24000},{name:'餐饮交通',value:12000}];
  for (const type of ['pie', 'funnel']) {
    for (const shape of [
      {series:[{name:'费用构成',data}]},
      {data: [], series:[{data}]},
      {data},
      {x:data.map(p=>p.name),series:[{data:data.map(p=>p.value)}]},
    ]) {
      assert.deepEqual(tryParseChartSpec(JSON.stringify({type,...shape})).data, data);
    }
  }
});
test('completed write activity keeps the exact file reference sent by the server', () => {
  const file = {path:'reports/q3.md',sha256:'a'.repeat(64)};
  const items = [{id:'a',role:'assistant',content:'',ts:0}];
  const [turn] = applyStreamEventToItem(items,'a','tool_status',{
    tool:'write',tool_call_id:'one',phase:'done',ok:true,written_file:file,
  });
  assert.deepEqual(turn.activities[0].writtenFile,file);
});
function json(data, status = 200) { return Response.json(data, {status}); }
function stream(...events) {
  const wire = events.map(([seq,type,payload]) => 'data: '+JSON.stringify({seq,type,run_id:'run-1',payload})+'\r\n\r\n').join('');
  return new Response(wire, {headers:{'content-type':'text/event-stream'}});
}
const meta = [1,'meta',{trace_id:'tr'}], token = [2,'token',{text:'你好'}], done = [3,'done',{answer:'你好'}];
async function send(responses) {
  const calls=[], events=[];
  global.fetch = async (url,init) => {
    calls.push([url,init]);
    if (!responses.length) throw new Error('unexpected fetch');
    const response=responses.shift();
    if (response instanceof Error) throw response;
    return response;
  };
  await streamChatSSE({threadId:'th',message:'hello',onEvent:(...ev)=>events.push(ev)});
  assert.equal(responses.length,0);
  return {calls,events};
}
test('lost POST response does not resubmit a turn', async () => {
  for (const interrupted of [new TypeError('offline'), stream()]) {
    const {calls, events} = await send([interrupted, json({requested_run_id:'run-1'}),
      json({status:'completed',trace_id:'original'}), json({messages:[
        {role:'assistant',content:'已完成',metadata:{trace_id:'original'}}]})]);
    const requestId = JSON.parse(calls[0][1].body).request_id;
    const query = new URL(calls[1][0], 'http://app').searchParams;
    assert.equal(query.get('thread_id'), 'th');
    assert.equal(query.get('request_id'), requestId);
    assert.equal(calls.filter(([,init]) => init?.method === 'POST').length, 1);
    assert.equal(events.at(-1)[1].answer, '已完成');
  }
});
test('successful turn uses a single POST', async () => {
  const {calls, events} = await send([stream(meta, token, done)]);
  assert.equal(calls.length, 1);
  assert.deepEqual(events.map(([type]) => type), ['meta', 'token', 'done']);
});
test('409 for a retained request recovers its saved message, while another active request stays a conflict', async () => {
  await assert.rejects(send([json({detail:'busy'}, 409)]), /busy/);
  const {calls,events} = await send([
    new Response('', {status:409, headers:{Location:'../runs/run-1'}}),
    json({requested_run_id:'run-1'}), json({status:'failed', trace_id:'tr', message_saved:true, error_detail:'model unavailable'}),
    json({messages:[]}),
  ]);
  assert.equal(calls.filter(([,init]) => init?.method === 'POST').length, 1);
  assert.equal(events[0][1].message_saved, true);
  assert.equal(events.at(-1)[0], 'error');
});
test('incomplete stream uses the persisted answer from the original trace',async()=>{
  const {events}=await send([stream(meta,token),json({status:'completed',trace_id:'tr'}),json({messages:[
    {role:'assistant',content:'original',metadata:{trace_id:'tr'}},{role:'assistant',content:'other',metadata:{trace_id:'next'}}]})]);
  const items=events.reduce((items,[type,data])=>applyStreamEventToItem(items,'a',type,data),[{id:'a',content:''}]);
  assert.equal(items[0].content,'original');
});
test('disconnected stream recovers the matching pending approval',async()=>{
  const {events}=await send([stream([16,'token',{text:'gap'}]),json({status:'paused',trace_id:'tr'}),json({approvals:[
    {run_id:'other',decision:'pending',review_id:'old'},{run_id:'run-1',decision:'pending',review_id:'current'}]})]);
  assert.deepEqual(events.at(-1)[1].interrupts.map(x=>x.review_id),['current']);
});
test('terminal cancellation from original run is surfaced',async()=>{
  const {events}=await send([stream(meta),json({status:'cancelled',trace_id:'tr'})]);
  assert.equal(events.at(-1)[0],'cancelled');
});

test('same-name tool calls keep their own cards when they finish out of order', () => {
  let items = [{id: 'a', content: ''}];
  const update = data => {
    items = applyStreamEventToItem(items, 'a', 'tool_status', {tool: 'bi_query', ...data});
    return items[0].activities.map(a => [a.args.city, a.phase, a.preview]);
  };
  update({phase: 'started', tool_call_id: 'sh', args: {city: '上海'}});
  update({phase: 'started', tool_call_id: 'bj', args: {city: '北京'}});
  const ids = items[0].activities.map(a => a.id);
  assert.deepEqual(update({phase: 'done', tool_call_id: 'bj', ok: true, preview: '北京结果'}), [
    ['上海', 'started', undefined], ['北京', 'done', '北京结果'],
  ]);
  assert.deepEqual(update({phase: 'done', tool_call_id: 'sh', ok: false, preview: '上海查询失败'}), [
    ['上海', 'error', '上海查询失败'], ['北京', 'done', '北京结果'],
  ]);
  assert.deepEqual(items[0].activities.map(a => a.id), ids);
});

test('legacy tool events without an ID only complete unkeyed cards', () => {
  const events = [
    {phase: 'started', tool_call_id: 'new'},
    {phase: 'started'},
    {phase: 'done', ok: true},
  ];
  const [item] = events.reduce((items, data) =>
    applyStreamEventToItem(items, 'a', 'tool_status', {tool: 'bi_query', ...data}),
    [{id: 'a', content: ''}]);
  assert.deepEqual(item.activities.map(a => a.phase), ['started', 'done']);
});

test('high-risk paused phase is preserved until approval resumes and subagent merges into one card', () => {
  let items = [{id: 'a', content: ''}];
  items = applyStreamEventToItem(items, 'a', 'tool_status', {
    tool: 'submit_approval', tool_call_id: 'tc_hr', phase: 'started', args: {amount: 82000},
  });
  items = applyStreamEventToItem(items, 'a', 'tool_status', {
    tool: 'submit_approval', tool_call_id: 'tc_hr', phase: 'paused', status: 'approval_required',
  });
  assert.equal(items[0].activities.length, 1);
  assert.equal(items[0].activities[0].phase, 'paused');

  // Subagent tool_status + subagent_status share one card via tool_call_id
  items = applyStreamEventToItem(items, 'a', 'tool_status', {
    tool: 'call_bi_analyst', tool_call_id: 'tc_sub_1', is_subagent: true, phase: 'started',
  });
  items = applyStreamEventToItem(items, 'a', 'subagent_status', {
    role: 'bi_analyst', tool_call_id: 'tc_sub_1', phase: 'started', goal: '核查华东数据',
  });
  items = applyStreamEventToItem(items, 'a', 'subagent_status', {
    role: 'bi_analyst', tool_call_id: 'tc_sub_1', phase: 'done', chars: 128,
  });
  items = applyStreamEventToItem(items, 'a', 'tool_status', {
    tool: 'call_bi_analyst', tool_call_id: 'tc_sub_1', is_subagent: true, phase: 'done', ok: true, preview: '汇总完毕',
  });
  const subCards = items[0].activities.filter(a => a.kind === 'subagent');
  assert.equal(subCards.length, 1);
  assert.equal(subCards[0].name, 'bi_analyst');
  assert.equal(subCards[0].phase, 'done');
  assert.equal(subCards[0].detail, '完成 (128 字)');
  assert.equal(subCards[0].preview, '汇总完毕');
});

test('error event sets a separate notice without wiping already-streamed tokens and approval SSE reconnects', async () => {
  let items = [{id: 'a', content: '已完成第一步核查。'}];
  items = applyStreamEventToItem(items, 'a', 'error', {error: '模型网络中断'});
  assert.equal(items[0].content, '已完成第一步核查。');
  assert.equal(items[0].error, '请求出错：模型网络中断');

  // Recover the durable terminal answer after an approval stream disconnects.
  const calls = [], events = [];
  const responses = [stream(meta, token), json({status:"completed", trace_id:"tr"}),
    json({messages:[{role:"assistant", content:"你好", metadata:{trace_id:"tr"}}]})];
  global.fetch = async (url, init) => {
    calls.push([url, init]);
    return responses.shift();
  };
  await streamApprovalResumeSSE({
    reviewId: 'rev-1', threadId: 'th', approved: true, onEvent: (...ev) => events.push(ev),
  });
  assert.match(calls[0][0], /\/approvals\/rev-1\/resume\/sse$/);
  assert.match(calls[1][0], /\/runs\/run-1$/);
  assert.deepEqual(events.map(e => e[0]), ['meta', 'token', 'meta', 'done']);
});

test('custom echarts option forces richText tooltip rendering against HTML injection', () => {
  global.document = {
    documentElement: {},
  };
  global.getComputedStyle = () => ({getPropertyValue: () => ''});
  const opt = buildEChartsOption({
    type: 'echarts',
    echartsOption: {
      tooltip: {renderMode: 'html', formatter: '<img src=x onerror=alert(1)>'},
      series: [{type: 'bar', data: [1, 2]}],
    },
  });
  assert.equal(opt.tooltip.renderMode, 'richText');
});

test('missing pie slices preserve usable values without inventing amounts', () => {
  const parse = shape => tryParseChartSpec(JSON.stringify({type:'pie', ...shape}));
  const slice = {name:'住宿',value:10};
  assert.deepEqual(parse({data:[null,slice]}).data,[slice]);
  assert.deepEqual(parse({x:['住宿','机票'],series:[{data:[10,null]}]}).data,[slice]);
  assert.equal(parse({data:[null]}),null);
  assert.equal(parse({data:[{name:'住宿',value:'unknown'}]}),null);
});

test('stale attachment rejection is identifiable on the live stream and on reconnect', async () => {
  const error = {error_code:'attachment_version_unavailable',error:'请重新上传'};
  for (const responses of [
    [stream(meta,[2,'error',error])],
    [stream(meta),json({status:'failed',error_code:error.error_code,error_detail:error.error})],
  ]) {
    const {events}=await send(responses);
    assert.equal(events.at(-1)[0],'error');
    assert.equal(events.at(-1)[1].error_code,error.error_code);
  }
});

test('reloading a completed turn shows the same final answer as live SSE', () => {
  const messages = [
    {role: 'assistant', content: 'checking', tool_calls: [{id: 't', name: 'read'}]},
    {role: 'tool', tool_call_id: 't', content: 'ok'},
    {role: 'assistant', content: 'final'},
  ];
  const [live] = applyStreamEventToItem([{id: 'a', content: 'checking'}], 'a', 'done', {answer: 'final'});
  const [history] = restoreChatHistory(messages, {});
  assert.equal(history.content, live.content);
  assert.equal(history.activities.length, 1);
});

test('paused or interrupted history retains each step explanation within its own turn', () => {
  const messages = [
    {role:'assistant', content:'上一轮'},
    {role:'user', content:'生成报告'},
    {role:'assistant', content:'先查询。', tool_calls:[{id:'a', name:'read'}]},
    {role:'tool', tool_call_id:'a', content:'不可拼进回答'},
    {role:'assistant', content:'再核对。', tool_calls:[{id:'b', name:'check'}]},
    {role:'tool', tool_call_id:'b', content:'ok'},
    {role:'assistant', content:'', msg_id:9, tool_calls:[{id:'c', name:'submit'}]},
  ];
  const ticket = {run_id:'run', decision:'pending', review_id:'review', tool_name:'submit',
    summary:{tool_call_id:'c'}};
  const snap = {active_run:{status:'paused', run_id:'run'}, approvals:[ticket]};
  const paused = restoreChatHistory(messages, snap).at(-1);
  assert.equal(replyText(paused), '先查询。\n\n再核对。');
  assert.equal(paused.approval, ticket);
  assert.equal(paused.msgId, 9);
  const failed = restoreChatHistory([...messages,
    {role:'tool', tool_call_id:'c', content:'failed', metadata:{ok:false}}], {}).at(-1);
  assert.equal(replyText(failed), replyText(paused));
  assert.equal(failed.activities.at(-1).phase, 'error');
  assert.equal(replyText(restoreChatHistory(messages.slice(0, 5), {}).at(-1)), replyText(paused));
});

test('a blank final answer keeps tool-step text without displaying the discarded final draft', async () => {
  const messages = [
    {role:'assistant', content:'核对中', tool_calls:[{id:'a',name:'read'}], metadata:{trace_id:'tr'}},
    {role:'tool', tool_call_id:'a', content:'ok', metadata:{trace_id:'tr'}},
    {role:'assistant', content:'  ', metadata:{trace_id:'tr'}},
  ];
  const history = restoreChatHistory(messages, {}).at(-1);
  assert.equal(replyText(history),'核对中');
  let items = [{id:'reply', content:''}];
  items = applyStreamEventToItem(items,'reply','step_saved',{model_step:1,text:'核对中'});
  items = applyStreamEventToItem(items,'reply','tool_status',{phase:'started',tool:'read'});
  items = applyStreamEventToItem(items,'reply','token',{model_step:2,text:'草稿'});
  items = applyStreamEventToItem(items,'reply','done',{answer:messages.at(-1).content});
  assert.equal(items[0].content,history.content);
  assert.equal(replyText(items[0]),replyText(history));
  assert.equal(items[0].draft,undefined);
  const {events} = await send([stream(meta), json({status:'completed',trace_id:'tr'}), json({messages})]);
  assert.equal(replyText(events.at(-1)[1].turn),replyText(history));
});

test('reconnecting to a pause or failure restores missed explanations for the matching trace', async () => {
  for (const status of ['paused','failed','cancelled']) {
    const responses = [stream(meta,token),json({status,trace_id:'tr',message_saved:true})];
    if (status === 'paused') responses.push(json({approvals:[{run_id:'run-1',decision:'pending'}]}));
    responses.push(json({messages:[
      {role:'assistant',content:'上一轮',metadata:{trace_id:'other'}},
      {role:'assistant',content:'你好，正在查询。',metadata:{trace_id:'tr'},tool_calls:[{id:'a'}]},
    ]}));
    const {events} = await send(responses);
    const [item] = events.reduce((items,[event,data]) => applyStreamEventToItem(items,'a',event,data),
      [{id:'a',content:''}]);
    assert.match(replyText(item),/^你好，正在查询。/);
    assert.doesNotMatch(replyText(item),/上一轮|你好你好/);
  }
});

test('an unavailable message history cannot hide a recovered ticket or erase streamed text', async () => {
  const {events} = await send([stream(meta,token),json({status:'paused',trace_id:'tr',message_saved:true}),
    json({approvals:[{run_id:'run-1',decision:'pending',review_id:'current'}]}),json({},503)]);
  const [item] = events.reduce((items,[event,data]) => applyStreamEventToItem(items,'a',event,data),
    [{id:'a',content:''}]);
  assert.equal(replyText(item),'你好');
  assert.equal(item.approval.review_id,'current');
});

test('skipped calls are distinct from failed tools live and on reload', () => {
  const [live] = applyStreamEventToItem([{id:'a'}], 'a', 'tool_status',
    {tool:'pay',tool_call_id:'p',phase:'skipped',ok:false,status:'previous_write_failed'});
  const [saved] = restoreChatHistory([
    {role:'assistant',tool_calls:[{id:'p',name:'pay'}]},
    {role:'tool',tool_call_id:'p',metadata:{ok:false,skipped:true}},
  ], {});
  for (const turn of [live,saved]) assert.equal(turn.activities[0].phase,'skipped');
});

function replay(events) {
  return events.reduce((items,[type,data]) => applyStreamEventToItem(items,'a',type,data),
    [{id:'a',role:'assistant',content:''}])[0];
}

test('blank tool step followed by a 500-character draft survives failure and cancellation', async () => {
  const messages = [], frames = [meta];
  for (const [i,text] of ['先查一下','\n','再核对一下'].entries()) {
    const model_step = i+1, id = 'tool-'+i;
    frames.push([frames.length+1,'token',{model_step,text}],
      [frames.length+2,'step_saved',{model_step,text}],
      [frames.length+3,'tool_status',{phase:'started',tool:'read',tool_call_id:id}]);
    messages.push({role:'assistant',content:text,metadata:{trace_id:'tr',model_step},tool_calls:[{id,name:'read'}]},
      {role:'tool',content:'ok',tool_call_id:id,metadata:{trace_id:'tr',ok:true}});
  }
  const draft = '稿'.repeat(500);
  frames.push([frames.length+1,'token',{model_step:4,text:draft}]);
  for (const status of ['failed','cancelled']) {
    const {events} = await send([stream(...frames),json({status,message_saved:true,trace_id:'tr'}),json({messages})]);
    const item = replay(events);
    assert.equal(replyText(item),'先查一下\n\n再核对一下\n\n'+draft);
    assert.equal(item.steps.length,3);
    assert.equal(item.draft.text,draft);
    assert.ok(item.error);
    assert.deepEqual(item.activities.map(a=>a.phase),['done','done','done']);
  }
});

test('a short final answer preserves the process and approval retries never enter the reply', () => {
  const events = [['step_saved',{model_step:1,text:'已核对明细'}],
    ['error',{error:'502'}],['error',{error:'502'}]];
  const failed = replay(events);
  assert.equal(failed.error,'请求出错：502');
  assert.equal(replyText(failed),'已核对明细');
  const success = replay([...events,['approval_required',{interrupts:[{review_id:'a'}]}],
    ['token',{model_step:2,text:'草稿'}],['done',{answer:'好的。'}]]);
  assert.equal(success.content,'好的。');
  assert.deepEqual(success.steps,[{step:1,text:'已核对明细'}]);
  assert.equal(success.error,undefined);
  assert.equal(success.draft,undefined);
  const {ChatCanvas} = require('../src/features/chat/ChatCanvas.tsx');
  const html = renderToString(createElement(ChatCanvas, {
    activeThreadId:'th', items:[{...success,approval:undefined}], loading:false, modelConfig:{},
  }));
  assert.match(html,/已核对明细/);
  assert.match(html,/好的。/);
  assert.doesNotMatch(html,/502|草稿/);
});

test('reconnection and reload restore the same file and approval cards without duplication', async () => {
  const file = {path:'a.csv',sha256:'a'.repeat(64)};
  const ticket = {decision:'pending',run_id:'run-1',review_id:'rev',tool_name:'approve',summary:{tool_call_id:'p'}};
  for (const status of ['completed','paused']) {
    const messages = [
      {role:'assistant',content:'报告',metadata:{trace_id:'tr',model_step:1},tool_calls:[{id:'w',name:'write'}]},
      {role:'tool',tool_call_id:'w',content:'ok',metadata:{trace_id:'tr',written_file:file,ok:true}},
      {role:'assistant',content:'好的。',metadata:{trace_id:'tr',model_step:2},
        tool_calls:status==='paused'?[{id:'p',name:'approve'}]:[]},
    ];
    const snap = {active_run:{status,run_id:'run-1'},approvals:[ticket]};
    const responses = [stream(meta,[2,'tool_status',{tool:'write',tool_call_id:'w',phase:'started'}]),
      json({status,trace_id:'tr',message_saved:true})];
    if (status==='paused') responses.push(json(snap));
    responses.push(json({messages}));
    const {events} = await send(responses);
    const recovered = replay(events), [reload] = restoreChatHistory(messages,snap);
    const cards = turn => turn.activities.map(a=>[a.toolCallId,a.phase,a.writtenFile]);
    assert.deepEqual(cards(recovered),cards(reload));
    assert.deepEqual(recovered.activities[0].writtenFile,file);
    assert.deepEqual(recovered.steps,reload.steps);
    assert.deepEqual(recovered.approval,reload.approval);
    if (status==='paused') assert.equal(recovered.activities[1].phase,'paused');
  }
});

test('selecting a running thread fetches one state and history after the run pauses', async t => {
  const {useChatSession} = require('../src/features/chat/useChatSession.ts');
  let session;
  function Capture() { session = useChatSession(); return null; }
  renderToString(createElement(Capture));
  const calls = [];
  t.mock.method(globalThis, 'fetch', async url => {
    const path = url.split('?')[0];
    calls.push(path);
    if (path.endsWith('/runs/r')) return json({status:'paused',trace_id:'tr',message_saved:true});
    if (path.endsWith('/messages')) return json({messages:[]});
    return json({active_run:{run_id:'r',status:calls.length===1?'running':'paused'},approvals:[]});
  });
  await session.selectThread('th');
  assert.equal(calls.filter(path=>path.endsWith('/messages')).length,2);
  assert.equal(calls.filter(path=>path.endsWith('/state')).length,2);
  assert.equal(calls.length,5);
});

test('switching threads cancels in-flight approval recovery before loading messages', async t => {
  const ctrl = new AbortController();
  const events = [];
  t.mock.method(globalThis, 'fetch', async (url, {signal}) => {
    assert.equal(signal,ctrl.signal);
    if (url.endsWith('/runs/r')) return json({status:'paused',trace_id:'tr',message_saved:true});
    assert.match(url,/\/state\?/);
    ctrl.abort();
    throw new DOMException('cancelled','AbortError');
  });
  await recoverFromHistory('r','th',type=>events.push(type),ctrl.signal);
  assert.deepEqual(events,['meta']);
});

test('a transient failure reading completed history retries without another POST', async () => {
  const run = {status:'completed',trace_id:'tr'};
  const {events,calls} = await send([stream(meta),json(run),json({},503),json(run),
    json({messages:[{role:'assistant',content:'done',metadata:{trace_id:'tr'}}]})]);
  assert.equal(calls.filter(([,init])=>init?.method==='POST').length,1);
  assert.equal(events.at(-1)[1].answer,'done');
});

function renderChat(items, loading = false) {
  const {ChatCanvas} = require('../src/features/chat/ChatCanvas.tsx');
  return renderToString(createElement(ChatCanvas, {
    threadTitle:'会话', activeThreadId:'th', items, loading, modelConfig:{},
  }));
}

test('draft, accepted step and restored history retain the same interleaved order', async t => {
  const events = [
    ['meta',{trace_id:'tr'}],
    ['step_saved',{model_step:1,text:'检查一'}],
    ['tool_status',{phase:'started',tool:'check_one',tool_call_id:'one'}],
    ['tool_status',{phase:'done',tool:'check_one',tool_call_id:'one',ok:true}],
    ['token',{model_step:2,text:'检查二'}],
  ];
  const draft = renderChat([replay(events)], true);
  events.push(['step_saved',{model_step:2,text:'检查二'}]);
  assert.equal(renderChat([replay(events)],true),draft);
  assert.match(draft,/检查一.*check_one.*检查二/s);
  assert.doesNotMatch(draft,/生成中/);
  events.push(['tool_status',{phase:'done',tool:'check_two',tool_call_id:'two',ok:true}],
    ['done',{answer:'好的。'}]);
  const [saved] = restoreChatHistory([
    {role:'assistant',content:'检查一',tool_calls:[{id:'one',name:'check_one'}]},
    {role:'tool',tool_call_id:'one',content:'ok'},
    {role:'assistant',content:'检查二',tool_calls:[{id:'two',name:'check_two'}]},
    {role:'tool',tool_call_id:'two',content:'ok'},
    {role:'assistant',content:'好的。'},
  ],{});
  const live = replay(events);
  const expected = '检查一\n\n检查二\n\n好的。';
  for (const item of [live,saved]) {
    assert.match(renderChat([item]),/检查一.*check_one.*检查二.*check_two.*好的。/s);
    assert.equal(replyText(item),expected);
  }
  const react = require('react');
  const {useChatSession} = require('../src/features/chat/useChatSession.ts');
  const original = react.useState;
  t.mock.method(react,'useState',value=>original(Array.isArray(value) ? [live] : value));
  let session, excerpt;
  function Capture() { session = useChatSession(); return null; }
  renderToString(createElement(Capture));
  t.mock.method(globalThis,'fetch',async (url,opts)=>{
    excerpt = JSON.parse(opts.body).answer_excerpt;
    return json({ok:true});
  });
  await session.setFeedback(live.id,'up');
  assert.equal(excerpt,expected);
});

test('terminal events settle pending cards while preserving confirmed results and partial drafts', () => {
  for (const terminal of ['error','cancelled','connection_error','done']) {
    const item = replay([
      ['tool_status',{phase:'started',tool:'read',tool_call_id:'a'}],
      ['tool_status',{phase:'paused',tool:'submit',tool_call_id:'b'}],
      ['tool_status',{phase:'started',tool:'lookup',tool_call_id:'c'}],
      [terminal,{error:'offline',answer:'已结束',turn:{steps:[],content:'',activities:[
        {id:'read_a',toolCallId:'a',kind:'tool',phase:'done',ok:true,name:'read'},
      ]}}],
    ]);
    assert.deepEqual(item.activities.map(a=>a.phase),['done','unconfirmed','unconfirmed']);
    assert.doesNotMatch(renderChat([item]),/>running<|>paused</);
    assert.match(renderChat([item]),/结果未确认/);
  }
  const cancelled = replay([['tool_status',{phase:'done',status:'cancelled',tool:'write'}],['cancelled',{}]]);
  assert.equal(cancelled.activities[0].phase,'unconfirmed');
});

test('loading a running thread before the first assistant message shows the waiting indicator', () => {
  const snap = {active_run:{status:'running',run_id:'r',trace_id:'tr'}};
  for (const messages of [[],[{role:'user',content:'问题'}]]) {
    const items = restoreChatHistory(messages,snap);
    assert.match(renderChat(items,true),/生成中/);
    assert.equal(items.at(-1).traceId,'tr');
  }
  const items = restoreChatHistory([{role:'assistant',content:'核查中',metadata:{trace_id:'tr'},
    tool_calls:[{id:'a',name:'lookup'}]}],snap);
  assert.equal(items.length,1);
});

test('permanently invisible pending ticket stops after three polls, even on duplicate request recovery',async t=>{
  t.mock.method(globalThis,'setTimeout',fn=>{queueMicrotask(fn);return 0;});
  const calls = [];
  t.mock.method(globalThis,'fetch',async (url,opts)=>{
    calls.push(url);
    if (calls.length>9) throw new Error('unbounded polling');
    if (opts.method === 'POST') return new Response('',{status:409,headers:{Location:'../runs/r'}});
    if (url.includes('request_id=')) return json({requested_run_id:'r'});
    return url.endsWith('/runs/r') ? json({status:'paused',trace_id:'tr'}) : json({approvals:[]});
  });
  await assert.rejects(streamChatSSE({threadId:'th',message:'go',onEvent:()=>{}}), /未查到待处理/);
  assert.equal(calls.filter(url=>url.endsWith('/runs/r')).length,3);
  assert.equal(calls.filter(url=>url.endsWith('/chat/sse')).length,1);
});

test('send rejects unsaved requests and retains the request ID when acknowledgement is uncertain',async t=>{
  const {useChatSession} = require('../src/features/chat/useChatSession.ts');
  let session, response;
  function Capture(){session=useChatSession();return null;}
  renderToString(createElement(Capture));
  t.mock.method(globalThis,'setTimeout',fn=>{queueMicrotask(fn);return 0;});
  t.mock.method(globalThis,'fetch',async url=>{
    if (url.endsWith('/chat/sse')) {
      if (response instanceof Error) throw response;
      return response;
    }
    return json({});
  });
  for (response of [json({},409),json({},429),new TypeError('offline')]) {
    const settled=[];
    assert.equal(await session.sendMessage('保留草稿',{},s=>settled.push(s),'req'),'rejected');
    assert.deepEqual(settled,[]);
  }
  const settled=[];
  response=stream(meta,[2,'error',{error:'invalid'}]);
  assert.equal(await session.sendMessage('retry',{},s=>settled.push(s),'req'),'rejected');
  response=stream(meta,[2,'message_saved',{}],[3,'error',{error:'model'}]);
  assert.equal(await session.sendMessage('accepted',{},s=>settled.push(s),'req2'),undefined);
  assert.deepEqual(settled,['rejected','saved']);
});

test('the next model wait is visible after all tools finish, live and on reload', () => {
  const events = [
    ['step_saved',{model_step:1,text:'先核对\n\n'}],
    ['tool_status',{tool:'read',tool_call_id:'a',phase:'started'}],
    ['tool_status',{tool:'read',tool_call_id:'b',phase:'started'}],
    ['tool_status',{tool:'read',tool_call_id:'a',phase:'done',ok:true}],
  ];
  assert.doesNotMatch(renderChat([replay(events)],true),/生成中/);
  events.push(['tool_status',{tool:'read',tool_call_id:'b',phase:'done',ok:true}]);
  const [restored] = restoreChatHistory([
    {role:'assistant',content:'先核对\n\n',metadata:{trace_id:'tr',model_step:1},
      tool_calls:[{id:'a',name:'read'},{id:'b',name:'read'}]},
    {role:'tool',tool_call_id:'a',content:'ok'},
    {role:'tool',tool_call_id:'b',content:'ok'},
  ],{active_run:{status:'running',run_id:'run',trace_id:'tr'}});
  for (const turn of [restored,replay(events)]) {
    assert.match(renderChat([turn],true),/生成中/);
    assert.doesNotMatch(renderChat([turn],false),/生成中/);
  }
  events.push(['token',{model_step:2,text:'核对完成'}]);
  assert.doesNotMatch(renderChat([replay(events)],true),/生成中/);
  events.push(['step_saved',{model_step:2,text:'核对完成\n'}]);
  assert.doesNotMatch(renderChat([replay(events)],true),/生成中/);
  events.push(['done',{answer:'结论\n第二行\n'}]);
  assert.equal(replyText(replay(events)),'先核对\n\n核对完成\n\n结论\n第二行');
});

test('after a failed resume a confirmed pending ticket restores only its own paused tool',async t=>{
  const react = require('react');
  const {useChatSession} = require('../src/features/chat/useChatSession.ts');
  const ticket = {review_id:'rev',tool_name:'submit',decision:'pending',run_id:'r',summary:{tool_call_id:'b'}};
  let items = [replay([
    ['tool_status',{tool:'submit',tool_call_id:'a',phase:'done',ok:true}],
    ['tool_status',{tool:'submit',tool_call_id:'b',phase:'paused'}],
    ['approval_required',{interrupts:[ticket]}],
  ])];
  let session;
  const original = react.useState;
  t.mock.method(react,'useState',initial=>{
    const state=original(initial);
    if (!Array.isArray(initial)) return state;
    return [items,update=>{if (typeof update==='function') items=update(items);}];
  });
  function Capture() { session=useChatSession(); return null; }
  renderToString(createElement(Capture));
  ticket.thread_id=session.activeThreadId;
  let snapshotAvailable=false;
  t.mock.method(globalThis,'fetch',async url=>{
    if (url.includes('/resume/sse')) return json({},502);
    if (url.includes('/runs/r')) return json({},404);
    if (url.includes('/state?')) return snapshotAvailable
      ? json({approvals:[ticket],active_run:{run_id:'r',status:'paused'}}) : json({},503);
    return json({});
  });
  const initial=items;
  await session.decideApproval('a',ticket,true);
  assert.equal(items[0].approvalStatus,'unknown');
  assert.equal(items[0].activities[1].phase,'unconfirmed');
  items=initial;
  snapshotAvailable=true;
  await session.decideApproval('a',ticket,true);
  assert.equal(items[0].approval.decision,'pending');
  assert.deepEqual(items[0].activities.map(card=>card.phase),['done','paused']);
  assert.doesNotMatch(renderChat(items,true),/生成中|结果未确认/);
});

test('reopening the active trace restores only missing receipts as waiting cards', () => {
  const run = {status:'running', run_id:'r', trace_id:'tr'};
  const messages = [
    {role:'user',content:'查资料'},
    {role:'assistant',content:'我派调研子 Agent 查一下。',metadata:{trace_id:'tr',model_step:1,subagent_calls:['a']},
     tool_calls:[{id:'a',name:'call_research'},{id:'b',name:'call_feishu_api'}]},
  ];
  const [,active] = restoreChatHistory(messages,{active_run:run});
  const calls = messages[1].tool_calls.map(c=>({...c,is_subagent:c.id==='a'}));
  const events = [['step_saved',{model_step:1,tool_calls:calls}]];
  const display = item => item.activities.map(a=>[a.toolCallId,a.kind,a.name]);
  const expected = [['a','subagent','research'],['b','tool','call_feishu_api']];
  assert.deepEqual(active.activities.map(a=>a.phase),['waiting','waiting']);
  assert.deepEqual(display(active),expected);
  assert.deepEqual(display(replay(events)),expected);
  for (const c of calls) events.push(['tool_status',{tool:c.name,tool_call_id:c.id,is_subagent:c.is_subagent,phase:'started'}]);
  assert.deepEqual(display(replay(events)),expected);
  const legacy = {...messages[1],metadata:{trace_id:'tr',model_step:1}};
  assert.deepEqual(display(restoreChatHistory([legacy],{active_run:run})[0]),[['a','tool','call_research'],expected[1]]);
  assert.match(renderChat([active],true),/等待回执/);
  assert.doesNotMatch(renderChat([active],true),/生成中/);
  for (const active_run of [null,{...run,trace_id:'other'}]) {
    assert.equal(restoreChatHistory(messages,{active_run})[1].activities.length,0);
  }
});

test('serial writes keep their distinct pending cards until the whole step completes', () => {
  const planned = [{id:'x',name:'write'},{id:'y',name:'write'}];
  const events = [
    ['step_saved',{model_step:3,text:'更新两份文件',tool_calls:planned}],
    ['tool_status',{tool:'write',tool_call_id:'x',phase:'started'}],
    ['tool_status',{tool:'write',tool_call_id:'x',phase:'done',ok:true}],
  ];
  const [restored] = restoreChatHistory([
    {role:'assistant',content:'更新两份文件',metadata:{trace_id:'tr',model_step:3},tool_calls:planned},
    {role:'tool',tool_call_id:'x',content:'ok',metadata:{ok:true}},
  ],{active_run:{status:'running',run_id:'r',trace_id:'tr'}});
  for (const item of [replay(events),restored]) {
    assert.deepEqual(item.activities.map(a=>[a.toolCallId,a.phase]),[['x','done'],['y','waiting']]);
    assert.doesNotMatch(renderChat([item],true),/生成中/);
    const [done]=applyStreamEventToItem([item],item.id,'tool_status',
      {tool:'write',tool_call_id:'y',phase:'done',ok:true});
    assert.equal(done.activities.length,2);
    assert.match(renderChat([done],true),/生成中/);
  }
  assert.deepEqual(replay([...events,['cancelled',{}]]).activities.map(a=>a.phase),['done','unconfirmed']);
});

test('a pending approval without a call ID only reconciles one unambiguous unkeyed card', () => {
  const {withPendingApproval}=require('../src/features/chat/sseReducer.ts');
  const ticket={review_id:'rev',tool_name:'publish',decision:'pending'};
  const paused=['tool_status',{tool:'publish',phase:'paused'}];
  const lost=[['tool_status',{tool:'publish',tool_call_id:'keyed',phase:'started'}],
    paused,['connection_error',{error:'offline'}]];
  const restored=withPendingApproval(replay(lost),ticket);
  assert.deepEqual(restored.activities.map(a=>a.phase),['unconfirmed','paused']);
  const turn=require('../src/shared/assistantTurn.ts').restoreAssistantTurn([],ticket);
  const recovered=replay([...lost,['approval_required',{interrupts:[ticket],turn}]]);
  assert.deepEqual(recovered.activities.map(a=>a.phase),['unconfirmed','paused']);
  const resumed=applyStreamEventToItem([restored],restored.id,'tool_status',
    {tool:'publish',phase:'started'})[0];
  assert.deepEqual(resumed.activities.map(a=>a.phase),['unconfirmed','started']);
  const ambiguous=replay([paused,['connection_error',{}],paused,['connection_error',{}]]);
  assert.deepEqual(withPendingApproval(ambiguous,ticket).activities.map(a=>a.phase),['unconfirmed','unconfirmed']);
});
