/* Browser-origin bridge for Claude's private duplex Voice Mode socket. */
(() => {
  "use strict";
  if (window.__camxposedClaudeVoice) return;
  const state={ws:null,stopped:false,keep:null,clock:null};
  const report=p=>{try{if(typeof window.camxposedClaudeReport==="function")Promise.resolve(window.camxposedClaudeReport(p)).catch(()=>{});}catch(_){}};
  const toB64=buffer=>{const a=new Uint8Array(buffer);let s="";for(let i=0;i<a.length;i+=32768)s+=String.fromCharCode(...a.subarray(i,Math.min(i+32768,a.length)));return btoa(s);};
  const fromB64=text=>{const s=atob(text),a=new Uint8Array(s.length);for(let i=0;i<s.length;i++)a[i]=s.charCodeAt(i);return a.buffer;};
  const control=o=>{if(state.ws&&state.ws.readyState===WebSocket.OPEN)state.ws.send(JSON.stringify(o));};
  async function createConversation(c){
    const r=await fetch("/api/organizations/"+encodeURIComponent(c.org)+"/chat_conversations",{method:"POST",credentials:"include",headers:{"content-type":"application/json"},body:JSON.stringify({uuid:crypto.randomUUID(),name:"",...(c.model?{model:c.model}:{})})});
    if(!r.ok)throw new Error("Claude conversation create HTTP "+r.status+" "+(await r.text().catch(()=>"")).slice(0,160));
    const b=await r.json();if(!b||!b.uuid)throw new Error("Claude conversation create returned no UUID");return b.uuid;
  }
  async function prime(c,id){
    if(!c.instructions)return;
    const ac=new AbortController(),timer=setTimeout(()=>ac.abort(),45000);
    try{
      const r=await fetch("/api/organizations/"+encodeURIComponent(c.org)+"/chat_conversations/"+encodeURIComponent(id)+"/completion",{
        method:"POST",credentials:"include",headers:{"content-type":"application/json",accept:"text/event-stream"},
        body:JSON.stringify({prompt:c.instructions,parent_message_uuid:"00000000-0000-4000-8000-000000000000",timezone:c.timezone||Intl.DateTimeFormat().resolvedOptions().timeZone,locale:"en-US",attachments:[],files:[],sync_sources:[],rendering_mode:"messages"}),signal:ac.signal});
      if(!r.ok)throw new Error("Claude voice prompt HTTP "+r.status);
      const reader=r.body&&r.body.getReader();if(reader){const decoder=new TextDecoder();for(;;){const x=await reader.read();if(x.done)break;const t=decoder.decode(x.value,{stream:true});if(t.includes("content_block_start")||t.includes("content_block_delta")){await reader.cancel().catch(()=>{});break;}}}
    }finally{clearTimeout(timer);}
  }
  async function start(c){
    state.stopped=false;report({type:"status",message:"Creating Claude voice conversation…"});
    const id=await createConversation(c);await prime(c,id);
    const q=new URLSearchParams({input_encoding:"linear16",input_sample_rate:"16000",input_channels:"1",output_format:"pcm_16000",language:c.language||"en",timezone:c.timezone||Intl.DateTimeFormat().resolvedOptions().timeZone,tts_speed:"1.00",server_interrupt_enabled:"true",client_aec:"true",client_platform:"web_claude_ai",entry_source:"voice_button",connect_reason:"initial",voice:c.voice||"buttery",model:c.model||"claude-haiku-4-5-20251001",thinking_mode:"off",thinking_explicit:"true"});
    const url="wss://claude.ai/api/ws/voice/organizations/"+encodeURIComponent(c.org)+"/chat_conversations/"+encodeURIComponent(id)+"?"+q.toString();
    const ws=new WebSocket(url);ws.binaryType="arraybuffer";state.ws=ws;
    await new Promise((resolve,reject)=>{
      let initialized=false,opened=false;
      const timeout=setTimeout(()=>{if(!initialized){reject(new Error("Claude Voice WebSocket handshake timed out"));try{ws.close();}catch(_){}}},30000);
      ws.onopen=()=>{opened=true;control({type:"tools_register",data:{tools:[]}});state.keep=setInterval(()=>control({type:"keep_alive"}),4000);let seq=0;state.clock=setInterval(()=>{seq++;control({type:"clock_sync_ping",seq,t1:Math.round(performance.now())});},2000);};
      ws.onmessage=e=>{
        if(state.stopped)return;
        if(typeof e.data!=="string"){report({type:"audio",data:toB64(e.data)});return;}
        let m;try{m=JSON.parse(e.data);}catch(_){return;}
        if(m.type==="clock_sync_pong")return;
        if(m.type==="session_server_initialized"&&!initialized){initialized=true;clearTimeout(timeout);resolve({conversationId:id});report({type:"ready",conversationId:id});}
        if(m.type==="server_interrupt")report({type:"interrupt"});
        report({type:"ws",message:m});
      };
      ws.onerror=()=>{if(!initialized){clearTimeout(timeout);reject(new Error("Claude Voice WebSocket failed; Cloudflare may have rejected the browser session"));}};
      ws.onclose=e=>{if(!initialized){clearTimeout(timeout);reject(new Error("Claude Voice socket closed before init (code "+e.code+")"));}else if(!state.stopped)report({type:"closed",code:e.code,reason:e.reason||"",wasOpen:opened});};
    });
    return {conversationId:id};
  }
  function sendPcm(b64){if(state.stopped||!state.ws||state.ws.readyState!==WebSocket.OPEN)return false;state.ws.send(fromB64(b64));return true;}
  function stop(){state.stopped=true;clearInterval(state.keep);clearInterval(state.clock);state.keep=state.clock=null;const w=state.ws;state.ws=null;if(w){w.onopen=w.onmessage=w.onerror=w.onclose=null;try{w.close(1000,"CamXposed shutdown");}catch(_){}}}
  window.__camxposedClaudeVoice={start,sendPcm,stop};
})();