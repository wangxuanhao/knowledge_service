const {test}=require('node:test');
const assert=require('node:assert/strict');
const fields=require('../../knowledge_service/web/scope-fields.js');

test('regulatory display labels translate stored codes without changing their values',()=>{
  assert.equal(fields.label('metadata.regulatory_issuer'),'发布机关');
  assert.equal(fields.displayValue('metadata.regulatory_type','standard'),'标准');
  assert.equal(fields.describeFilter({field:'metadata.regulatory_type',op:'in',value:['law','policy']}),
    '文件类型 属于集合 [法律法规、政策与规范性文件]');
});

test('library material selections are exact alternatives within each dimension',()=>{
  assert.deepEqual(fields.materialConditions({category:'regulatory',types:['law','standard'],issuers:['国家市场监督管理总局']}),[
    {field:'metadata.regulatory_type',op:'in',value:['law','standard']},
    {field:'metadata.regulatory_issuer',op:'in',value:['国家市场监督管理总局']},
  ]);
  assert.deepEqual(fields.materialConditions({category:'platform_rule',types:['law'],issuers:['机关']}),[]);
});

test('business metadata is discoverable without exposing ingestion plumbing',()=>{
  const facets=['metadata.region.city','metadata.title','metadata.batch_id',
    'metadata.readiness.semantic_ready','metadata.source_document_version_id',
    'metadata.applicability.platforms.values'].map(field=>({field}));
  assert.deepEqual(fields.visibleFacets(facets).map(f=>f.field),['metadata.region.city','metadata.title']);
  assert.equal(fields.visibleFacets(facets,{showSystem:true}).length,5);
});

test('hiding system fields preserves already selected restrictions',()=>{
  const facets=[{field:'metadata.batch_id'},{field:'metadata.region'}];
  assert.deepEqual(fields.visibleFacets(facets,{selected:['metadata.batch_id']}).map(f=>f.field),
    ['metadata.batch_id','metadata.region']);
  assert.equal(fields.label('metadata.region.city'),'region.city');
  assert.equal(fields.label('valid_from'),'生效时间');
});

test('advanced metadata summaries count nested conditions without treating groups as leaves',()=>{
  assert.equal(fields.countConditions(null),0);
  assert.equal(fields.countConditions({and:[{field:'metadata.region',op:'eq',value:'华东'},
    {or:[{field:'metadata.score',op:'gte',value:80},{not:{field:'metadata.blocked',op:'eq',value:true}}]}]}),3);
});

test('applied condition labels show readable values and preserve logical grouping',()=>{
  const time=require('../../knowledge_service/web/display-time.js');
  const format=filter=>fields.describeFilter(filter,{formatTime:time.format});
  assert.equal(format({field:'valid_until',op:'lte',value:'2026-11-26T08:30:00Z'}),
    '失效时间 小于等于 2026年11月26日 16:30:00');
  assert.equal(format({or:[{field:'kind',op:'eq',value:'entity'},{and:[
    {field:'metadata.region',op:'in',value:['华东','华北']},{field:'metadata.audit',op:'exists',value:false},
  ]}]}),'（记录种类 等于 实体 或 （region 属于集合 [华东、华北] 且 audit 不存在））');
  assert.equal(format({field:'metadata.count',op:'eq',value:0}),'count 等于 0');
  assert.equal(format({field:'metadata.code',op:'eq',value:''}),'code 等于 空字符串');
});

test('online retrieval exposes only fixed public fields and preserves supported AST identity',()=>{
  assert.equal(typeof fields.requireRetrievalScope,'function');
  assert.deepEqual(fields.retrievalFields().map(row=>row.v),['id','kind','type','source_id','valid_from','valid_until']);
  assert.match(fields.retrievalFields().find(row=>row.v==='source_id').l,/片段.*文档/);
  const request={retrieval_mode:'hybrid',filters:{or:[{field:'id',op:'eq',value:'a'},{field:'type',op:'in',value:['Merchant']}]}};
  const before=JSON.stringify(request);
  assert.equal(fields.requireRetrievalScope(request),request);
  assert.equal(JSON.stringify(request),before);
});

test('online metadata preserves whole AND/OR predicates and still rejects unsupported NOT',()=>{
  assert.equal(typeof fields.requireRetrievalScope,'function');
  for(const field of ['metadata.region.city','region.city','metadata.id','ontology_id','metadata.applicability.platforms.values']){
    for(const filters of [{field,op:'eq',value:'x'},
      {and:[{field:'id',op:'eq',value:'a'},{or:[{field:'type',op:'eq',value:'Merchant'},{field,op:'eq',value:'x'}]}]}]){
      const request={retrieval_mode:'keyword',filters},before=JSON.stringify(request);
      assert.equal(fields.requireRetrievalScope(request),request);
      assert.equal(JSON.stringify(request),before);
    }
  }
  assert.throws(()=>fields.requireRetrievalScope({filters:{not:{field:'id',op:'eq',value:'a'}}}),/NOT/);
  assert.throws(()=>fields.requireRetrievalScope({filters:{and:[{field:'id',op:'eq',value:'a'}],field:'id',op:'eq',value:'b'}}),/过滤器/);
});

test('PG metadata capabilities depend on actual use and keep historical keyword filters intact',()=>{
  assert.equal(typeof fields.usesPostgresFilters,'function');
  for(const page of ['sources','records'])assert.equal(fields.usesPostgresFilters({page}),true);
  assert.equal(fields.usesPostgresFilters({page:'search',purpose:'graph'}),true);
  assert.equal(fields.usesPostgresFilters({page:'qa',purpose:'graph'}),true);
  assert.equal(fields.usesPostgresFilters({page:'qa',retrievalMode:'keyword',knownAt:'2025-01-01'}),true);
  assert.equal(fields.usesPostgresFilters({page:'search',retrievalMode:'semantic',knownAt:'2025-01-01'}),false);
  const body={retrieval_mode:'keyword',known_at:'2025-01-01',filters:{not:{field:'metadata.region',op:'eq',value:'华东'}}};
  assert.throws(()=>fields.requireRetrievalScope(body),/NOT/);
  assert.throws(()=>fields.requireRetrievalScope({...body,retrieval_mode:'hybrid'}),/历史/);
});
