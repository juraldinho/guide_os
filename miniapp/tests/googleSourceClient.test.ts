import {afterEach,beforeEach,expect,it,vi} from 'vitest';
import {ApiError,__testClearSession,__testSetSessionToken,createGoogleConnectionMockClient,createGoogleSourceCommand,
  createGoogleSourceHttpClient,createGoogleSourceMockClient,type GoogleLinkedSourcePage,type GoogleSourceReview} from '@/api/httpClient';
const snapshot={title:'Synthetic title',city:'City',notes:'Notes',startDate:'2027-02-01',endDate:'2027-02-03',
  startTime:null,endTime:null,allDay:true,timezone:'Asia/Tashkent',requiresManualCorrection:false,
  sourceInterval:{start:{date:'2027-02-01'},end:{date:'2027-02-04'}}};
const fixture=():GoogleSourceReview=>({id:'12',generation:3,version:'a'.repeat(64),state:'linked',sourceLabel:'Google Calendar',sourceRemoved:false,
  baselineKnown:true,baselineRevision:'sha256:baseline',currentRevision:'sha256:current',confirmationRevision:'sha256:baseline',sourceChanged:true,
  baseline:{...snapshot,title:'Before'},currentSource:structuredClone(snapshot),changes:[{field:'title',before:'Before',after:'Synthetic title'}],
  candidate:null,tourGroupId:'synthetic-group',linkedTourEligible:true,localTours:[{id:22,title:'Local title',company:'',city:'City',note:'Local note',
    start_date:'2027-02-01',end_date:'2027-02-03',start_time:null,end_time:null,status:'confirmed',payment_status:'paid',income:17,entry_type:'tour',source:'mini_app',tour_group_id:'synthetic-group'}],
  futureApplyFields:['title','city','notes','startDate','endDate','startTime','endTime']});
const reply=(value:unknown,status=200)=>new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}});
const applied={status:'applied',entryId:'22',groupId:'synthetic-group'};
beforeEach(()=>__testSetSessionToken('synthetic-session'));
afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks();__testClearSession();sessionStorage.clear();});
it('encodes the full review path and session/generation without mutation',async()=>{
  const row=fixture();const fetch=vi.fn().mockResolvedValue(reply({data:row}));vi.stubGlobal('fetch',fetch);
  const result=await createGoogleSourceHttpClient().review('account/slash','12',3);
  expect(result).toEqual(row);expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe('/app/v1/google-calendar/accounts/account%2Fslash/sources/12/review?generation=3');
  expect(fetch.mock.calls[0][1].headers.get('Authorization')).toBe('Bearer synthetic-session');
  expect(fetch.mock.calls[0][1].cache).toBe('no-store');expect(fetch.mock.calls[0][1].body).toBeUndefined();
});
it('encodes source segments even on non-success lookups',async()=>{
  const fetch=vi.fn().mockResolvedValue(reply({error:{code:'validation_error'}},400));vi.stubGlobal('fetch',fetch);
  await expect(createGoogleSourceHttpClient().review('a','bad/id',3)).rejects.toBeInstanceOf(ApiError);
  expect(fetch.mock.calls[0][0]).toContain('/sources/bad%2Fid/review?generation=3');
});
it('freezes exact command and repeats the identical body/key only explicitly',async()=>{
  const fetch=vi.fn().mockRejectedValueOnce(new TypeError('network')).mockResolvedValueOnce(reply({data:applied}));vi.stubGlobal('fetch',fetch);
  const row=fixture();const groups=['title' as const];const command=createGoogleSourceCommand('a',row,groups);
  row.version='b'.repeat(64);groups.pop();expect(command.body.version).toBe('a'.repeat(64));
  expect(Object.isFrozen(command)&&Object.isFrozen(command.body)&&Object.isFrozen(command.body.groups)).toBe(true);
  const client=createGoogleSourceHttpClient();expect((await client.apply(command)).status).toBe('unknown');expect(fetch).toHaveBeenCalledTimes(1);
  expect(await client.apply(command)).toEqual(applied);expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[0][1].body).toBe(fetch.mock.calls[1][1].body);
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual(command.body);
  expect(fetch.mock.calls[0][1].headers.has('Idempotency-Key')).toBe(false);
});
it('creates fresh explicit commands for new evidence selection or acknowledgement',()=>{
  const row=fixture();const first=createGoogleSourceCommand('a',row,['title']);
  const second=createGoogleSourceCommand('a',row,['notes']);const ack=createGoogleSourceCommand('a',row,['title'],'c'.repeat(64));
  expect(new Set([first.body.commandKey,second.body.commandKey,ack.body.commandKey]).size).toBe(3);
  expect(ack.body.conflictToken).toBe('c'.repeat(64));
});
it('refuses changed input under an attempted key even after unknown outcome',async()=>{
  const fetch=vi.fn().mockRejectedValue(new TypeError());vi.stubGlobal('fetch',fetch);
  const client=createGoogleSourceHttpClient();const command=createGoogleSourceCommand('a',fixture(),['title']);await client.apply(command);
  expect(await client.apply({...command,body:{...command.body,version:'b'.repeat(64)}})).toMatchObject({status:'rejected',code:'command_key_reuse'});
  expect(fetch).toHaveBeenCalledTimes(1);
});
it.each([
  [409,'candidate_stale',{},null], [409,'review_required',{status:'review_required'},{status:'review_required'}],
  [422,'correction_required',{status:'correction_required'},{status:'correction_required'}],
  [409,'conflict_ack_required',{status:'conflict',date:'2027-02-01',conflictToken:'d'.repeat(64)},{status:'conflict',date:'2027-02-01',conflictToken:'d'.repeat(64)}],
  [409,'calendar_conflict',{status:'blocked',date:'2027-02-01',reason:'Выходной'},{status:'blocked',date:'2027-02-01',reason:'Выходной'}],
  [409,'recovery_required',{},null],[409,'reauthorization_required',{},null],[503,'integration_disabled',{},null],
  [401,'auth_required',{},null],
] as const)('preserves structured %s %s without retries',async(status,code,details,expected)=>{
  const fetch=vi.fn().mockResolvedValue(reply({error:{code,message:'private server text',details}},status));vi.stubGlobal('fetch',fetch);
  const result=await createGoogleSourceHttpClient().apply(createGoogleSourceCommand('a',fixture(),['title']));
  expect(result).toEqual({status:'rejected',code,httpStatus:status,details:expected});expect(fetch).toHaveBeenCalledTimes(1);
  expect(JSON.stringify(result)).not.toContain('private');
});
it.each(['server','malformed','empty','bad_success','bad_conflict','network'] as const)('treats %s as unknown without retry',async kind=>{
  const fetch=vi.fn().mockImplementation(async()=>{
    if(kind==='network')throw new TypeError('private');
    if(kind==='malformed')return new Response('not-json');
    if(kind==='server')return reply({error:{code:'internal_error',message:'private'}},500);
    if(kind==='bad_conflict')return reply({error:{code:'conflict_ack_required',details:{status:'conflict'}}},409);
    return reply({data:kind==='bad_success'?{status:'applied',entryId:22}:null});
  });vi.stubGlobal('fetch',fetch);
  const result=await createGoogleSourceHttpClient().apply(createGoogleSourceCommand('a',fixture(),['title']));
  expect(result.status).toBe('unknown');expect(JSON.stringify(result)).not.toContain('private');expect(fetch).toHaveBeenCalledTimes(1);
});
it.each(['unknown','removed','interval','multirow'] as const)('retains %s review evidence without inventing eligibility',async kind=>{
  const row=fixture();
  if(kind==='unknown'){row.baselineKnown=false;row.baseline=null;row.changes=null;}
  if(kind==='removed'){row.state='source_removed';row.sourceRemoved=true;row.currentSource=null;row.changes=null;}
  if(kind==='interval')row.currentSource!.requiresManualCorrection=true;
  if(kind==='multirow')row.localTours.push({...row.localTours[0],id:23});
  vi.stubGlobal('fetch',vi.fn().mockResolvedValue(reply({data:row})));
  expect(await createGoogleSourceHttpClient().review('a','12',3)).toEqual(row);
});
it.each(['version','snapshot','diff','local','generation'] as const)('rejects malformed review %s',async field=>{
  const row:Record<string,unknown>={...fixture()};
  if(field==='version')row.version='invalid';if(field==='snapshot')row.currentSource={title:'Incomplete'};
  if(field==='diff')row.changes=[{field:'income',before:1,after:2}];if(field==='local')row.localTours=[{}];if(field==='generation')row.generation=2;
  vi.stubGlobal('fetch',vi.fn().mockResolvedValue(reply({data:row})));
  await expect(createGoogleSourceHttpClient().review('a','12',3)).rejects.toMatchObject({code:'invalid_response'});
});
it('passes cancellation signals and treats cancelled mutation as unknown',async()=>{
  const controller=new AbortController();controller.abort();const fetch=vi.fn().mockImplementation(async(_url,init)=>{
    expect(init.signal.aborted).toBe(true);throw new DOMException('Aborted','AbortError');
  });vi.stubGlobal('fetch',fetch);
  const client=createGoogleSourceHttpClient();await expect(client.review('a','12',3,controller.signal)).rejects.toBeInstanceOf(DOMException);
  expect((await client.apply(createGoogleSourceCommand('a',fixture(),['title']),controller.signal)).status).toBe('unknown');
});
it('supports mock review and receipt replay without altering fixture or calendar state',async()=>{
  const row=fixture();const mock=createGoogleSourceMockClient([row],[{status:'applied',entryId:'22',groupId:'synthetic-group'}],'a');
  const result=await mock.review('a','12',3);result.currentSource!.title='Changed copy';expect(row.currentSource!.title).toBe('Synthetic title');
  const command=createGoogleSourceCommand('a',row,['title']);expect(await mock.apply(command)).toEqual(applied);expect(await mock.apply(command)).toEqual(applied);
  expect((await mock.apply({...command,body:{...command.body,groups:['notes']}})).status).toBe('rejected');
  await expect(mock.review('foreign','12',3)).rejects.toMatchObject({code:'candidate_stale'});
  await expect(mock.review('a','missing',3)).rejects.toMatchObject({code:'candidate_stale'});
});

const linkedItems: GoogleLinkedSourcePage['items'] = [
  {id:'9223372036854775806',title:'Изменённый тур',state:'changed',baselineKnown:true,hasDifferences:true,sourceRemoved:false},
  {id:'9223372036854775807',title:'Прежний тур',state:'unchanged',baselineKnown:true,hasDifferences:false,sourceRemoved:false},
  {id:'81',title:'Удалённый источник',state:'source_removed',baselineKnown:false,hasDifferences:null,sourceRemoved:true},
  {id:'82',title:'Нет исходной версии',state:'baseline_unknown',baselineKnown:false,hasDifferences:null,sourceRemoved:false},
  {id:'83',title:'Нет текущей версии',state:'source_unavailable',baselineKnown:true,hasDifferences:null,sourceRemoved:false},
];

it('makes one authenticated request per page and round-trips opaque cursors and selectors',async()=>{
  const cursor = 'opaque/+ =?🧭';
  const next = 'next+/=';
  const pages = [
    {generation:3,items:linkedItems.slice(0,2),nextCursor:cursor},
    {generation:3,items:linkedItems.slice(2,4),nextCursor:next},
    {generation:3,items:linkedItems.slice(4),nextCursor:null},
  ];
  const fetch = vi.fn();
  for (const page of pages) fetch.mockResolvedValueOnce(reply({data:page}));
  vi.stubGlobal('fetch',fetch);
  const client = createGoogleSourceHttpClient();
  const account = 'account/slash?# Т';
  const first = await client.listLinkedSources(account,3,{pageSize:2});
  expect(first).toEqual(pages[0]);
  expect(fetch).toHaveBeenCalledTimes(1);
  const base = '/app/v1/google-calendar/accounts/account%2Fslash%3F%23%20%D0%A2/sources?generation=3&pageSize=2';
  expect(fetch.mock.calls[0][0]).toBe(base);
  expect(fetch.mock.calls[0][1].headers.get('Authorization')).toBe('Bearer synthetic-session');
  expect(fetch.mock.calls[0][1]).toMatchObject({cache:'no-store'});
  expect(fetch.mock.calls[0][1].body).toBeUndefined();
  const second = await client.listLinkedSources(account,3,{pageSize:2,cursor:first.nextCursor!});
  expect(second).toEqual(pages[1]);
  expect(fetch.mock.calls[1][0]).toBe(base+'&cursor=opaque%2F%2B+%3D%3F%F0%9F%A7%AD');
  expect(await client.listLinkedSources(account,3,{pageSize:2,cursor:second.nextCursor!})).toEqual(pages[2]);
  expect(fetch).toHaveBeenCalledTimes(3);
});

it('omits optional parameters and accepts an empty terminal page',async()=>{
  const data = {generation:3,items:[],nextCursor:null};
  const fetch = vi.fn().mockResolvedValue(reply({data}));
  vi.stubGlobal('fetch',fetch);
  expect(await createGoogleSourceHttpClient().listLinkedSources('a',3)).toEqual(data);
  expect(fetch.mock.calls[0][0]).toBe('/app/v1/google-calendar/accounts/a/sources?generation=3');
});

it('rejects invalid inputs before requesting a page',async()=>{
  const fetch = vi.fn();
  vi.stubGlobal('fetch',fetch);
  const client = createGoogleSourceHttpClient();
  for (const generation of [0,-1,1.5,Number.NaN,Number.MAX_SAFE_INTEGER+1,'3' as never]) {
    await expect(client.listLinkedSources('a',generation)).rejects.toMatchObject({code:'validation_error',status:400});
  }
  for (const pageSize of [0,51,1.5,null,'2'] as const) {
    await expect(client.listLinkedSources('a',3,{pageSize:pageSize as number})).rejects.toMatchObject({code:'validation_error',status:400});
  }
  for (const cursor of ['','x'.repeat(2049),null,123]) {
    await expect(client.listLinkedSources('a',3,{cursor:cursor as string})).rejects.toMatchObject({code:'validation_error',status:400});
  }
  expect(fetch).not.toHaveBeenCalled();
});

it.each([
  {generation:4}, {items:null}, {nextCursor:42}, {nextCursor:''}, {nextCursor:'x'.repeat(2049)},
  {items:[],nextCursor:'cursor'}, {items:[...linkedItems]}, {unexpected:true},
  {items:[{...linkedItems[0],id:123}]}, {items:[{...linkedItems[0],id:''}]},
  {items:[{...linkedItems[0],title:null}]}, {items:[{...linkedItems[0],state:'unexpected'}]},
  {items:[{...linkedItems[1],baselineKnown:false}]}, {items:[{...linkedItems[2],sourceRemoved:false}]},
  {items:[{...linkedItems[3],hasDifferences:false}]}, {items:[{...linkedItems[4],baselineKnown:false}]},
  {items:[{...linkedItems[0],credentials:'unexpected'}]},
])('rejects malformed linked-source data (%#)',async patch=>{
  const data = {generation:3,items:[linkedItems[0]],nextCursor:null,...patch};
  vi.stubGlobal('fetch',vi.fn().mockResolvedValue(reply({data})));
  await expect(createGoogleSourceHttpClient().listLinkedSources('a',3,{pageSize:1}))
    .rejects.toMatchObject({code:'invalid_response',status:502});
});

it.each([
  [400,'validation_error'],[401,'auth_required'],[403,'forbidden'],[409,'candidate_stale'],
  [409,'recovery_required'],[409,'reauthorization_required'],[409,'connection_unavailable'],
  [500,'internal_error'],[502,'provider_unavailable'],[503,'integration_disabled'],
] as const)('preserves structured listing failure %s %s without retries',async(status,code)=>{
  const fetch = vi.fn().mockResolvedValue(reply({error:{code,message:'private server text',details:{}}},status));
  vi.stubGlobal('fetch',fetch);
  const result = createGoogleSourceHttpClient().listLinkedSources('a',3,{cursor:'foreign-opaque-cursor'});
  await expect(result).rejects.toMatchObject({code,status});
  await expect(result).rejects.not.toThrow('private server text');
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('rejects mismatched errors, malformed JSON and non-API server failures safely',async()=>{
  const fetch = vi.fn()
    .mockResolvedValueOnce(reply({error:{code:'candidate_stale'}},400))
    .mockResolvedValueOnce(new Response('private malformed body'))
    .mockResolvedValueOnce(new Response('private server body',{status:504}));
  vi.stubGlobal('fetch',fetch);
  const client = createGoogleSourceHttpClient();
  for (const [code,status] of [['invalid_response',502],['invalid_response',502],['server_error',504]]) {
    const result = client.listLinkedSources('a',3);
    await expect(result).rejects.toMatchObject({code,status});
    await expect(result).rejects.not.toThrow('private');
  }
  expect(fetch).toHaveBeenCalledTimes(3);
});

it('cancels discovery before or during fetch',async()=>{
  const cancel = new AbortController();
  const fetch = vi.fn((_url, init: RequestInit) => {
    const signal = init.signal!;
    expect(signal.aborted).toBe(false);
    return new Promise((_resolve,reject)=>{
      signal.addEventListener('abort',()=>reject(new DOMException('Aborted','AbortError')),{once:true});
      cancel.abort();
    });
  });
  vi.stubGlobal('fetch',fetch);
  const client = createGoogleSourceHttpClient();
  await expect(client.listLinkedSources('a',3,{signal:cancel.signal})).rejects.toMatchObject({name:'AbortError'});
  await expect(client.listLinkedSources('a',3,{signal:cancel.signal})).rejects.toMatchObject({name:'AbortError'});
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('paginates the synthetic sources with selectors that open review and a coherent title apply',async()=>{
  const connection = createGoogleConnectionMockClient();
  const mock = createGoogleSourceMockClient(undefined,undefined,undefined,connection);
  const account = 'mock-google-account';
  await expect(mock.listLinkedSources(account,1)).rejects.toMatchObject({code:'candidate_stale'});
  await connection.start();
  const generation = (await connection.status()).connections[0].generation;
  const first = await mock.listLinkedSources(account,generation,{pageSize:2});
  expect(first.nextCursor).toBeTruthy();
  const cursor = first.nextCursor!;
  await expect(mock.listLinkedSources('foreign',generation,{pageSize:2,cursor})).rejects.toMatchObject({code:'candidate_stale'});
  await expect(mock.listLinkedSources(account,generation,{pageSize:1,cursor})).rejects.toMatchObject({code:'candidate_stale'});
  const second = await mock.listLinkedSources(account,generation,{pageSize:2,cursor});
  expect(second.nextCursor).toBeNull();
  const items = [...first.items,...second.items];
  expect(items.map(item=>item.state)).toEqual(['changed','unchanged','source_removed','baseline_unknown']);
  for (const item of items) {
    const review = await mock.review(account,item.id,generation);
    expect(review).toMatchObject({id:item.id,generation,baselineKnown:item.baselineKnown,sourceRemoved:item.sourceRemoved});
    expect(review.localTours[0].title).toBe(item.title);
  }

  const changed = await mock.review(account,items[0].id,generation);
  const removed = await mock.review(account,items[2].id,generation);
  const unknown = await mock.review(account,items[3].id,generation);
  await expect(mock.apply(createGoogleSourceCommand(account,removed,['title']))).resolves.toMatchObject({status:'rejected',code:'candidate_stale'});
  await expect(mock.apply(createGoogleSourceCommand(account,unknown,['title']))).resolves.toMatchObject({status:'rejected',code:'review_required'});
  await expect(mock.apply(createGoogleSourceCommand(account,changed,['notes']))).resolves.toMatchObject({status:'rejected',code:'validation_error'});
  const command = createGoogleSourceCommand(account,changed,['title']);
  const result = await mock.apply(command);
  expect(result).toEqual({status:'applied',entryId:String(changed.localTours[0].id),groupId:changed.tourGroupId});
  expect(await mock.apply(command)).toEqual(result);
  const refreshed = await mock.listLinkedSources(account,generation);
  expect(refreshed.items[0]).toMatchObject({id:changed.id,state:'unchanged',title:changed.currentSource!.title});
  expect(await mock.review(account,changed.id,generation)).toMatchObject({sourceChanged:false,changes:[]});

  await connection.select(account,generation,['mock-work']);
  const nextGeneration = (await connection.status()).connections[0].generation;
  await expect(mock.listLinkedSources(account,generation,{pageSize:2,cursor})).rejects.toMatchObject({code:'candidate_stale'});
  await expect(mock.listLinkedSources(account,nextGeneration,{pageSize:2,cursor})).rejects.toMatchObject({code:'candidate_stale'});
  expect((await mock.listLinkedSources(account,nextGeneration)).items).toHaveLength(4);
});

it('supports empty mock pages and keeps unscripted custom apply outcomes unknown',async()=>{
  expect(await createGoogleSourceMockClient([]).listLinkedSources('mock-google-account',1))
    .toEqual({generation:1,items:[],nextCursor:null});
  const row = fixture();
  const mock = createGoogleSourceMockClient([row],[],'a');
  const command = createGoogleSourceCommand('a',row,['title']);
  expect(await mock.apply(command)).toEqual({status:'unknown',code:'mock_outcome_missing'});
});
