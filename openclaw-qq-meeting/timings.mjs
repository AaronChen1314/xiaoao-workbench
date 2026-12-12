import fs from 'node:fs/promises';
import path from 'node:path';
import {randomUUID} from 'node:crypto';

const PHASES = new Set(['runner_entered','workspace','runtime_plugins','before_agent_reply',
  'model_resolution','auth','context_engine','attempt_dispatch','context_assembled','turn_accepted',
  'process_spawned','tool_execution_started','assistant_output_started','model_call_started']);
const TYPES = ['run.execution_phase','model.call.started','model.call.completed','model.call.error',
  'tool.execution.started','tool.execution.completed','tool.execution.error',
  'message.received','message.dispatch.started','message.dispatch.completed',
  'message.delivery.started','message.delivery.completed','message.delivery.error'];
const MESSAGE_TYPES=new Set(TYPES.filter(type=>type.startsWith('message.')));
const milliseconds = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 86400000 ? Math.round(value) : null;

// Never retain raw events. Run IDs exist only as bounded in-memory lookup keys;
// the disk artifact uses unrelated random labels, with no session or identity.
export function createTimingBuffer({now=Date.now}={}) {
  const runs=new Map(),records=[];let revision=0;
  function prune() {
    const cutoff=now()-3600000;
    for(const [id,row] of runs)if(row.at<cutoff)runs.delete(id);
    for(let index=records.length-1;index>=0;index--)if(records[index].at<cutoff){records.splice(index,1);revision++;}
  }
  return {
    recordDirectRead(action,outcome,durationMs) {
      if(!['agenda','memo_list','weather_current'].includes(action) || !['ok','fallback','error'].includes(outcome)
        || typeof durationMs!=='number' || !Number.isFinite(durationMs) || durationMs<0 || durationMs>86400000)return;
      prune();records.push({at:now(),run:randomUUID(),type:'bridge.direct_read.completed',
        scope:'single_event',provenance:'bridge_instrumentation',elapsed_ms:null,
        action,outcome,duration_ms:Math.round(durationMs)});
      if(records.length>200)records.shift();revision++;
    },
    record(event,metadata) {
      if(!TYPES.includes(event?.type))return;
      const message=MESSAGE_TYPES.has(event.type);
      const singleEvent=message || (event.type.startsWith('tool.') && metadata?.trusted===true && event.runId==null);
      const observation=event.type==='run.execution_phase' && metadata?.trusted===false;
      if(message){
        if(metadata?.internal!==true || event.channel!=='qqbot')return;
      }else if(metadata?.trusted!==true && !observation)return;
      if(!singleEvent && (typeof event.runId!=='string' || !event.runId || event.runId.length>255))return;
      const phase=event.type==='run.execution_phase'?event.phase:null;
      if(event.type==='run.execution_phase' && !PHASES.has(phase))return;
      const observed=now();prune();
      const at=typeof event.ts==='number' && Number.isFinite(event.ts) && event.ts>=observed-3600000 && event.ts<=observed+1000 ? event.ts : observed;
      let run=singleEvent?null:runs.get(event.runId);
      if(!singleEvent && !run) {
        run={label:randomUUID(),at,starts:{}};runs.set(event.runId,run);
        while(runs.size>32)runs.delete(runs.keys().next().value);
      }
      const provenance=message?'internal':observation?'unverified_observation':'trusted';
      if(run)run.starts[provenance]??=at;
      const row={at,run:run?.label||randomUUID(),type:event.type,
        scope:singleEvent?'single_event':'run',provenance,
        elapsed_ms:run?milliseconds(at-run.starts[provenance]):null,observed_delay_ms:milliseconds(Math.max(0,observed-at))};
      if(phase)row.phase=phase;
      if(event.type.endsWith('.completed') || event.type.endsWith('.error'))row.duration_ms=milliseconds(event.durationMs);
      records.push(row);if(records.length>200)records.shift();revision++;
    },
    snapshot() {prune();return {version:2,updated_at:now(),revision,records:records.map(row=>({...row}))};}
  };
}

export function registerTimingDiagnostics(api,{env=process.env,subscribe,files=fs}={}) {
  const destination=env.QQ_SAFE_TIMING_FILE;
  if(!destination || api.registrationMode!=='full')return ()=>{};
  if(!path.isAbsolute(destination))throw new Error('QQ_SAFE_TIMING_FILE must be absolute');
  const buffer=createTimingBuffer();let unsubscribe,lastRevision=-1,writeWarning=false;
  async function flush() {
    const value=buffer.snapshot();if(value.revision===lastRevision)return;
    const temporary=destination+'.'+randomUUID()+'.tmp';
    try {
      await files.writeFile(temporary,JSON.stringify(value),{flag:'wx',mode:0o600});
      await files.rename(temporary,destination);lastRevision=value.revision;writeWarning=false;
    } finally {await files.unlink(temporary).catch(()=>{});}
  }
  api.registerService({id:'qq-safe-timings',apiVersion:2,
    async start({scheduler}) {
      try {
        const onEvent=subscribe || (await import('openclaw/plugin-sdk/diagnostic-runtime')).onInternalDiagnosticEvent;
        unsubscribe=onEvent((event,metadata)=>buffer.record(event,metadata),{include:TYPES,includeTrusted:TYPES});
        scheduler.schedule({id:'flush-safe-timings',delayMs:1000,everyMs:1000,
          run:async()=>{try{await flush();}catch{if(!writeWarning){writeWarning=true;api.logger.warn('qq_safe_timing_write_unavailable');}}}});
      } catch {unsubscribe?.();unsubscribe=undefined;api.logger.warn('qq_safe_timing_subscription_unavailable');}
    },
    async stop() {unsubscribe?.();unsubscribe=undefined;try{await flush();}catch{}}
  });
  // Independent of host log level. Fixed fields only; diagnostics never fail a read.
  return (action,outcome,durationMs)=>{try{buffer.recordDirectRead(action,outcome,durationMs);}catch{}};
}
