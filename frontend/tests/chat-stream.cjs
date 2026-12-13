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
const {streamChatSSE, streamApprovalResumeSSE} = require('../src/shared/api/client.ts');
const {applyStreamEventToItem} = require('../src/features/chat/sseReducer.ts');
const {buildEChartsOption} = require('../src/shared/components/chartOptions.ts');
const {tryParseChartSpec} = require('../src/shared/components/chartSpec.ts');
const {restoreChatHistory} = require('../src/features/chat/chatHistory.ts');
const {ChartBlock} = require('../src/shared/components/ChartBlock.tsx');
const {createElement} = require('react');
const {renderToString} = require('react-dom/server');

test('done replaces the streamed draft with the accepted final answer', () => {
  const turns = [{id: 'reply', content: 'draft', activities: []}];
  for (const answer of ['reviewed', '']) {
    assert.equal(applyStreamEventToItem(turns, 'reply', 'done', {answer})[0].content, answer);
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
  assert.deepEqual(turn.activities.map(a => [a.toolCallId, a.phase]), [['first', 'done'], ['second', 'paused']]);
  assert.equal(turn.approval, ticket);
  const resumed = applyStreamEventToItem(items, turn.id, 'tool_status',
    {tool, tool_call_id: 'second', phase: 'done', ok: true}).at(-1);
  assert.deepEqual(resumed.activities.map(a => a.id), turn.activities.map(a => a.id));
  assert.equal(resumed.activities[1].phase, 'done');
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

test('error event appends notice without wiping already-streamed tokens and approval SSE reconnects', async () => {
  let items = [{id: 'a', content: '已完成第一步核查。'}];
  items = applyStreamEventToItem(items, 'a', 'error', {error: '模型网络中断'});
  assert.match(items[0].content, /^已完成第一步核查。/);
  assert.match(items[0].content, /请求出错：模型网络中断/);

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
