const assert = require('node:assert/strict');
const test = require('node:test');
// Load the real client and reducer with the project's existing TypeScript dev dependency.
const fs = require('node:fs');
const ts = require('typescript');
require.extensions['.ts'] = (mod, file) => {
  const {outputText} = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
    compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020},
  });
  mod._compile(outputText, file);
};
const {streamChatSSE} = require('../src/shared/api/client.ts');
const {applyStreamEventToItem} = require('../src/features/chat/sseReducer.ts');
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
test('lost POST response retries the same key and follows JSON receipt',async()=>{
  const {calls} = await send([new TypeError('offline'),json({replayed:true,run_id:'run-1'}),stream(meta,token,done)]);
  assert.equal(calls[0][1].body,calls[1][1].body);
  assert.match(calls[2][0],/run-1\/events\?after_seq=0$/);
  const second = await send([stream(meta,token,done)]);
  assert.notEqual(JSON.parse(calls[0][1].body).request_id,JSON.parse(second.calls[0][1].body).request_id);
});
test('partial EOF reconnects at last seq and ignores duplicate tokens',async()=>{
  const {calls,events} = await send([stream(meta,token),stream(token,done)]);
  assert.match(calls[1][0],/after_seq=2$/);
  assert.deepEqual(events.map(e=>e[0]),['meta','token','done']);
});
test('expired event buffer uses the persisted answer from the original trace',async()=>{
  const {events}=await send([stream(meta,token),new Response(null,{status:410}),json({status:'completed',trace_id:'tr'}),json({messages:[
    {role:'assistant',content:'original',metadata:{trace_id:'tr'}},{role:'assistant',content:'other',metadata:{trace_id:'next'}}]})]);
  const items=events.reduce((items,[type,data])=>applyStreamEventToItem(items,'a',type,data),[{id:'a',content:''}]);
  assert.equal(items[0].content,'original');
});
test('truncated ring buffer recovers the matching pending approval',async()=>{
  const {events}=await send([stream([16,'token',{text:'gap'}]),json({status:'paused',trace_id:'tr'}),json({approvals:[
    {run_id:'other',decision:'pending',review_id:'old'},{run_id:'run-1',decision:'pending',review_id:'current'}]})]);
  assert.deepEqual(events.at(-1)[1].interrupts.map(x=>x.review_id),['current']);
});
test('terminal cancellation from original run is surfaced',async()=>{
  const {events}=await send([stream(meta),new Response(null,{status:410}),json({status:'cancelled',trace_id:'tr'})]);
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
