// 图布局在 Worker 中计算，浏览器主线程可以继续处理拖动、缩放与选择。
'use strict';
importScripts('full-graph.js?v=clear-graph-layout-20261126-1-zh1');

self.onmessage=event=>{
  const {id,ids}=event.data,positions=new Float32Array(ids.length*2);
  ids.forEach((value,i)=>positions.set(self.FullGraph.point(value),i*2));
  self.postMessage({id,positions},[positions.buffer]);
};
