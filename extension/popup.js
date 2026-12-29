const status=document.getElementById('status');
document.getElementById('capture').onclick=async()=>{
 try{
  status.textContent='Lendo playlist da aba atual...';
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
  if(!tab||!/^https:\/\/(www\.|music\.)?youtube\.com\//.test(tab.url||''))throw Error('Abra uma aba do YouTube com o Mix.');
  const [result]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:()=>{
    const url=location.href, params=new URL(url).searchParams;
    if(!params.has('list'))throw Error('Este vídeo não está aberto em uma playlist.');
    const panel=document.querySelector('ytd-playlist-panel-renderer')||document.querySelector('ytmusic-player-queue');
    if(!panel)throw Error('Painel do Mix não encontrado. Aguarde a página carregar.');
    const rows=panel.querySelectorAll('ytd-playlist-panel-video-renderer,ytmusic-player-queue-item');
    const items=[],seen=new Set();
    for(const row of rows){
      const a=row.querySelector('a[href*="watch?v="]')||row.querySelector('a[href*="/watch?"]');
      const href=a?.href||'';
      let id='';try{id=new URL(href).searchParams.get('v')||''}catch(e){}
      if(!/^[A-Za-z0-9_-]{11}$/.test(id)||seen.has(id))continue;
      seen.add(id);
      const title=(row.querySelector('#video-title, .song-title, yt-formatted-string.title')?.textContent||a?.textContent||'Vídeo').trim();
      items.push({id,title});
    }
    return {url,title:document.querySelector('ytd-playlist-panel-renderer #title,ytmusic-player-queue #title')?.textContent?.trim()||document.title,items};
  }});
  if(!result?.result?.items?.length)throw Error('Nenhum vídeo carregado foi encontrado no painel.');
  status.textContent='Enviando '+result.result.items.length+' vídeos ao aplicativo...';
  const response=await fetch('http://127.0.0.1:8766/api/playlist/capture',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(result.result)});
  const data=await response.json();if(!response.ok)throw Error(data.error||'Falha ao enviar.');
  await chrome.tabs.create({url:'http://127.0.0.1:8766/?playlist_capture='+encodeURIComponent(data.token)});
  status.textContent='Capturados '+data.count+' vídeos. Confira a seleção no aplicativo.';
 }catch(err){status.textContent='Erro: '+err.message}
};