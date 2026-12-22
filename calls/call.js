/* Provider-specific call embeds; the host controls calls but never joins. */
(() => {
'use strict';
  const {el,t,error,request}=window.PodcastUX;
let library=null,libraryURL='';
function loadSDK(url){
  if(libraryURL&&libraryURL!==url)return Promise.reject(new Error('ux.reload_after_recording'));
  if(!library){
    libraryURL=url;
    library=new Promise((resolve,reject)=>{
      const script=el('script');let done=false;
      const finish=e=>{if(done)return;done=true;clearTimeout(timer);script.onload=script.onerror=null;if(e){script.remove();reject(e);}else resolve(window.JitsiMeetExternalAPI);};
      const timer=setTimeout(()=>finish(new Error('ux.provider_unavailable')),15000);
      script.src=url;script.referrerPolicy='no-referrer';
      script.onload=()=>finish(typeof window.JitsiMeetExternalAPI==='function'?null:new Error('ux.provider_unavailable'));
      script.onerror=()=>finish(new Error('ux.embed_failed'));document.head.append(script);
    }).catch(e=>{library=null;throw e;});
  }
  return library;
}
function style(){if(document.getElementById('call-style'))return;const css=el('style',undefined,{id:'call-style'});css.textContent=`.call-panel{margin:0;padding:12px 16px;min-width:0;border:1px solid var(--border);border-radius:10px;background:var(--panel)}.call-panel[hidden]{display:none!important}.call-panel p{margin:0;font-size:13px;line-height:1.5;overflow-wrap:anywhere}.call-frame{width:100%;height:360px;margin-top:10px;min-width:0}.call-frame.prejoin{height:460px}.call-frame iframe{border:0;max-width:100%}.call-provider{color:var(--muted);font-size:12px!important}.mirotalk-controls{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}.mirotalk-controls[hidden],.mirotalk-controls button[hidden]{display:none!important}.call-frame.mirotalk-frame{height:clamp(420px,65vh,720px)}.call-toggle[hidden]{display:none!important}.call-toggle:focus-visible{outline:2px solid var(--brand);outline-offset:3px}.call-toggle:disabled,.call-toggle:disabled:hover{background:var(--panel2);border-color:var(--border);color:var(--muted);opacity:.4}@media(max-width:600px){.call-frame{height:360px}.call-frame.prejoin{height:480px}}`;document.head.append(css);}
class CallBase {
  constructor(o){this.o=o;this.room=o.room;this.snapshot=null;this.busy=false;this.disposed=false;style();}
  headers(){return this.o.token?{Authorization:'Bearer '+this.o.token,...(this.o.clientSecret?{'X-Guest-Client':this.o.clientSecret()}: {})}:{'X-Host-Client':this.o.clientId()};}
  path(action){return '/api/calls/'+action+'/'+encodeURIComponent(this.room);}
  request(action,method='GET',body){return request(this.path(action),{method,headers:this.headers(),body:body===undefined?undefined:JSON.stringify(body)});}
  begin(){this.poll();this.timer=setInterval(()=>this.poll(),3000);window.addEventListener('pagehide',()=>this.dispose());}
  dispose(){this.disposed=true;clearInterval(this.timer);}
}
class HostCall extends CallBase {
  constructor(o){super(o);this.button=el('button',t('call_off'),{type:'button',class:'meta-pill call-toggle','data-lock-control':'','aria-label':t('call_cycle'),hidden:''});this.button.disabled=true;document.getElementById('modeBtn').after(this.button);
    this.panel=el('section',undefined,{class:'call-panel','aria-label':t('live_call')});this.status=el('p',t('loading'),{role:'status','aria-live':'polite'});this.panel.append(this.status);document.querySelector('.wrap').append(this.panel);
    this.end=el('button',t('call_end_now'),{type:'button',class:'meta-pill',hidden:'','data-lock-control':''});
    this.panel.append(this.end);this.end.onclick=()=>this.cycle('off');
    this.button.onclick=()=>this.cycle();this.begin();
  }
  render(){
    const s=this.snapshot;if(!s)return;
    const c=s.call,m=c?.mode||'off';
    this.button.hidden=!s.deployment||s.deployment==='off';
    this.button.textContent=t('call_'+m);
    this.button.setAttribute('aria-label',t('call_cycle')+': '+t('call_'+m));
    const isActive=!!s.configured&&!!c&&m!=='off';
    this.button.classList.toggle('active',isActive);this.button.setAttribute('aria-pressed',String(isActive));
    this.end.hidden=!c;this.end.style.display=c?'':'none';this.end.disabled=!!this.changing||!this.o.canControl();
    this.button.disabled=this.end.disabled||!s.configured;
    this.panel.style.borderLeft=s.inactive?'4px solid #e5484d':'';
    let text=s.deployment==='off'?t('jitsi_off'):!s.configured?t('jitsi_unavailable'):
      c?t('call_'+m)+' · '+s.participants+' '+t(s.deployment==='mirotalk'?'mirotalk_open_guests':'connected_guests'):
      s.inactive?t('call_inactive'):t('call_off');
    if(s.auto_close)text+=' '+t('call_auto_countdown').replace('{seconds}',String(Math.max(0,Math.ceil(s.auto_close.deadline-Date.now()/1000))))+' '+t('call_auto_'+s.auto_close.reason);
    this.status.textContent=text;
  }
  async poll(){
    if(this.busy||this.changing||this.disposed)return;
    this.busy=true;const before=this.revision;
    try{const s=await this.request('state');if(this.revision===before){this.snapshot=s;this.render();}}
    catch(e){if(this.revision===before){this.status.textContent=error(e);if([401,403,404,410].includes(e.status))this.button.disabled=this.end.disabled=true;}}
    finally{this.busy=false;}
  }
  async cycle(target){
    if(this.changing||!this.snapshot||!this.o.canControl())return;
    this.revision=(this.revision||0)+1;this.changing=true;this.button.disabled=this.end.disabled=true;
    const call=this.snapshot.call,mode=call?.mode||'off',next=target||{off:'audio',audio:'video',video:'off'}[mode];
    this.status.textContent=t('saving');
    try{this.snapshot=await this.request('mode','PUT',{mode:next,expected_id:call?.id||null,expected_revision:call?.revision||0});}
    catch(e){PodcastUX.toast(error(e),'error');}
    finally{this.changing=false;this.render();this.poll();}
  }
}
class GuestCall extends CallBase {
  constructor(o){super(o);this.generation=0;this.state='left';this.retryAt=0;this.modeChain=Promise.resolve();this.panel=el('section',undefined,{class:'call-panel',hidden:'','aria-label':t('live_call')});this.status=el('p','',{role:'status','aria-live':'polite'});this.provider=el('p','',{class:'call-provider'});this.notice=el('p','',{role:'status','aria-live':'polite'});this.panel.append(this.status,this.provider,this.notice);o.parent.append(this.panel);this.begin();}
  async poll(){if(this.busy||this.disposed)return;this.busy=true;
    try{const s=await this.request('state');this.snapshot=s;if(s.upload_policy)this.o.budget.configure(s.upload_policy);Promise.resolve(this.o.onState?.(s)).catch(()=>{});
      this.notice.textContent=s.auto_close?t('call_auto_countdown').replace('{seconds}',String(Math.max(0,Math.ceil(s.auto_close.deadline-Date.now()/1000))))+' '+t('call_auto_'+s.auto_close.reason):'';
      const call=s.call,active=s.configured&&call?.state==='active'&&call.deadline>Date.now()/1000;
      if(!active){if(this.call)this.report('left');this.disconnect();this.call=null;this.panel.hidden=true;this.dismissed=null;return;}
      this.panel.hidden=false;this.provider.textContent=s.deployment==='public'?t('public_call_note')+' '+s.origin:s.deployment==='jaas'?t('jaas_call_note')+' '+t('separate_devices'):t('separate_devices');
      if(this.call?.id!==call.id){if(this.call)this.report('left');this.disconnect();this.call=call;this.dismissed=null;this.retryAt=0;}
      if(['joining','joined'].includes(this.state)&&Date.now()-(this.lastPresenceReport||0)>=15000)this.report(this.state);
      if(call.provider==='mirotalk'){await this.syncMiroTalk(s);return;}
      if(this.miroControls)this.miroControls.hidden=true;
      if(!this.api&&!this.joining&&this.dismissed!==call.id&&Date.now()>this.retryAt)await this.join();
      if(this.api&&this.appliedMode!==call.mode)await this.applyMode(call.mode);
    }catch(e){if([401,403,404,410].includes(e.status)){if(this.call)this.report('left');this.disconnect();this.call=null;this.panel.hidden=true;}else if(!this.panel.hidden)this.status.textContent=error(e);}
    finally{this.busy=false;}
  }
  async join(){const generation=++this.generation;this.joining=true;this.state='joining';this.status.textContent=t('prejoin_loading');
    try{const grant=await this.request('grant','POST',{name:this.o.name()});const API=await loadSDK(grant.sdk_url||grant.origin+'/external_api.js');if(generation!==this.generation||this.disposed)return;
      const fresh=await this.request('state');
      if(generation!==this.generation||this.disposed)return;
      if(fresh.call?.id!==grant.call.id||fresh.call.state!=='active'||fresh.call.revision!==grant.call.revision){
        if(this.call)this.report('left');this.disconnect();this.retryAt=0;return;
      }
      this.snapshot=fresh;this.call=grant.call;this.frame=el('div',undefined,{class:'call-frame prejoin'});this.panel.append(this.frame);
      const audio=grant.call.mode==='audio';const api=new API(grant.domain,{roomName:grant.room_name||grant.call.conference,parentNode:this.frame,width:'100%',height:'100%',...(grant.jwt?{jwt:grant.jwt}:{}),lang:window.OpenPodcastI18n.locale,
        userInfo:{displayName:grant.name},configOverwrite:{prejoinConfig:{enabled:true},startAudioOnly:audio,startWithVideoMuted:audio,disableDeepLinking:true,toolbarButtons:this.toolbar(grant.call.mode)}});
      this.api=api;this.appliedMode=grant.call.mode;this.o.budget.update(true);api.getIFrame().title=t('live_call');api.getIFrame().referrerPolicy='no-referrer';
      const current=()=>this.api===api&&generation===this.generation;
      api.addListener('videoConferenceJoined',()=>{if(!current())return;this.state='joined';this.frame.classList.remove('prejoin');this.status.textContent=t('call_connected');this.report('joined');this.applyMode(this.snapshot.call.mode,true);});
      const ended=()=>{if(!current())return;this.dismissed=this.call.id;this.report('left');this.disconnect();this.status.textContent=t('call_left');};
      api.addListener('videoConferenceLeft',ended);api.addListener('readyToClose',ended);
      api.addListener('videoMuteStatusChanged',e=>{if(current()&&!e.muted&&this.snapshot?.call?.mode==='audio')this.enforceAudio();});
      api.addListener('errorOccurred',()=>{if(current()){this.state='failed';this.report('failed');this.disconnect();this.retryAt=Date.now()+30000;this.status.textContent=t('provider_error');}});
      this.status.textContent=t('prejoin_ready');
    }catch(e){if(generation===this.generation){if(this.call)this.report('failed');this.disconnect();this.retryAt=Date.now()+30000;this.status.textContent=error(e);}}
    finally{this.joining=false;}
  }
  async syncMiroTalk(s){
    this.provider.textContent=t('mirotalk_call_note')+' '+s.origin+' '+t('separate_devices');
    if(!this.miroControls){
      this.miroControls=el('div',undefined,{class:'mirotalk-controls'});
      this.miroJoin=el('button',t('mirotalk_join'),{type:'button',class:'btn'});
      this.miroLeave=el('button',t('mirotalk_leave'),{type:'button',class:'btn'});
      this.miroJoin.onclick=()=>this.joinMiroTalk();
      this.miroLeave.onclick=()=>this.leaveMiroTalk();
      this.miroControls.append(this.miroJoin,this.miroLeave);this.panel.append(this.miroControls);
    }
    this.miroControls.hidden=false;
    if(this.miroFrame&&this.appliedMode!==s.call.mode){
      this.disconnect();this.status.textContent=t('mirotalk_reconnecting');
      await this.joinMiroTalk(false);
    }
    this.renderMiroControls();
    // Poll above sends a bounded heartbeat; this SFU has no verified join event.
    if(!this.miroFrame&&!this.joining&&!this.miroStatus){this.status.textContent=t(this.dismissed===s.call.id?'call_left':'mirotalk_ready');}
  }
  renderMiroControls(){
    if(!this.miroControls)return;
    this.miroJoin.hidden=!!this.miroFrame;this.miroJoin.disabled=this.joining||this.disposed;
    this.miroLeave.hidden=!this.miroFrame&&!this.joining;
  }
  leaveMiroTalk(){
    this.dismissed=this.call?.id;this.report('left');this.disconnect();this.joining=false;
    this.miroStatus=false;this.status.textContent=t('call_left');this.renderMiroControls();
  }
  async joinMiroTalk(){
    if(this.joining||this.disposed||this.miroFrame||this.snapshot?.call?.state!=='active')return;
    const generation=++this.generation,expected=this.snapshot.call;
    this.miroJoinGeneration=generation;this.joining=true;this.miroStatus=false;this.dismissed=null;this.status.textContent=t('mirotalk_loading');this.renderMiroControls();
    try{
      const grant=await this.request('grant','POST',{name:this.o.name(),start_video:expected.mode==='video'});
      if(generation!==this.generation||this.disposed)return;
      if(grant.call.provider!=='mirotalk'||grant.call.id!==expected.id||this.snapshot?.call?.id!==grant.call.id||this.snapshot.call.state!=='active')throw new Error('ux.call_changed');
      // Refuse a response for a different origin: CSP changes need a page reload.
      const target=new URL(grant.frame_url);
      if(target.origin!==this.snapshot.origin||target.protocol!=='https:'||target.username||target.password||target.pathname!=='/join')throw new Error('ux.embed_failed');
      this.call=grant.call;this.appliedMode=grant.call.mode;
      const audio=grant.call.mode==='audio';
      const frame=el('iframe',undefined,{title:t('live_call')+' · MiroTalk',referrerpolicy:'no-referrer',
        sandbox:'allow-scripts allow-same-origin allow-forms',
        allow:"microphone "+target.origin+"; camera "+(audio?"'none'":target.origin)+"; autoplay "+target.origin+"; fullscreen "+target.origin+"; display-capture 'none'; geolocation 'none'"});
      frame.style.cssText='width:100%;height:100%;border:0';
      this.frame=el('div',undefined,{class:'call-frame mirotalk-frame'});this.miroFrame=frame;
      const current=()=>generation===this.generation&&this.miroFrame===frame&&!this.disposed;
      const failed=()=>{if(!current())return;this.report('failed');this.disconnect();this.miroStatus=true;this.status.textContent=t('mirotalk_embed_failed');this.renderMiroControls();};
      this.miroLoadTimer=setTimeout(failed,20000);
      frame.onload=()=>{if(!current())return;clearTimeout(this.miroLoadTimer);this.status.textContent=t(audio?'mirotalk_audio_open':'mirotalk_video_open');};
      frame.onerror=failed;
      this.miroMessage=event=>{
        if(!current()||event.source!==frame.contentWindow||event.origin!==target.origin||event.data?.type!=='mirotalk:redirect')return;
        if(typeof event.data.id==='string')event.source.postMessage({type:'mirotalk:redirect-ack',id:event.data.id},target.origin);
        // Never allow the provider to navigate away from a running recording.
        this.leaveMiroTalk();
      };
      window.addEventListener('message',this.miroMessage);
      frame.src=target.href;this.frame.append(frame);this.panel.append(this.frame);
      this.o.budget.update(true);this.state='joining';this.report('joining');
    }catch(e){if(generation===this.generation){this.disconnect();this.miroStatus=true;this.status.textContent=error(e);}}
    finally{if(this.miroJoinGeneration===generation){this.miroJoinGeneration=null;this.joining=false;}this.renderMiroControls();}
  }
  toolbar(mode){return ['microphone',...(mode==='video'?['camera']:[]),'settings','tileview','hangup'];}
  async enforceAudio(){if(this.muting||!this.api)return;const api=this.api;this.muting=true;
    try{const muted=await api.isVideoMuted();if(this.api===api&&this.snapshot?.call?.mode==='audio'&&!muted)api.executeCommand('toggleVideo');}
    catch{this.status.textContent=t('mode_provider_limit');}finally{this.muting=false;}}
  applyMode(mode,force=false){this.modeChain=this.modeChain.catch(()=>{}).then(async()=>{const api=this.api;if(!api||!force&&this.appliedMode===mode)return;
      api.executeCommand('overwriteConfig',{toolbarButtons:this.toolbar(mode)});
      api.executeCommand('setAudioOnly',mode==='audio');
      if(mode==='audio')await this.enforceAudio();
      if(this.api!==api)return;this.appliedMode=mode;
      this.status.textContent=mode==='video'?t('video_available'):t('call_audio');
      // Never auto-enable a camera, never rebuild the iframe on a mode change.
    }).catch(e=>{if(!this.disposed)this.status.textContent=error(e);});return this.modeChain;}
  disconnect(){++this.generation;clearTimeout(this.miroLoadTimer);if(this.miroMessage)window.removeEventListener('message',this.miroMessage);this.miroMessage=null;if(this.miroFrame){this.miroFrame.onload=this.miroFrame.onerror=null;this.miroFrame.remove();}this.miroFrame=null;this.miroStatus=false;this.miroJoinGeneration=null;this.joining=false;const api=this.api;this.api=null;this.appliedMode=null;try{api?.executeCommand('hangup');}catch{}try{api?.dispose();}catch{}this.frame?.remove();this.frame=null;this.o.budget.update(false,'unknown');}
  dispose(){this.report('left');this.disconnect();super.dispose();}
}
// Event routes include room and call ID, unlike room-only state endpoints.
GuestCall.prototype.report=function(state){if(!this.call||!['joining','joined','left','failed'].includes(state))return;if(state==='joining')this.lastPresenceReport=Date.now();request('/api/calls/event/'+encodeURIComponent(this.room)+'/'+this.call.id,{method:'POST',headers:this.headers(),body:JSON.stringify({state})}).catch(()=>{});};
window.PodcastJitsi={mountHost:o=>new HostCall(o),mountGuest:o=>new GuestCall(o)};
})();
