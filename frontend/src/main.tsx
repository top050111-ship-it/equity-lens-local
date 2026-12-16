import React,{useEffect,useState,type FormEvent} from 'react';
import {createRoot} from 'react-dom/client';
import {ResearchConsole} from './components/research-console';
import {Connections} from './components/connections';
import {Project} from './components/project';
import {AppShell} from './components/app-shell';
import {Button} from './components/ui/button';
import {Input} from './components/ui/input';
import './styles.css';

import {ManualPortfolio} from "./components/manual-portfolio";

function WebSignIn({onSuccess}:{onSuccess:()=>void}) {
 const [password,setPassword]=useState(''),[error,setError]=useState(''),[busy,setBusy]=useState(false);
 async function signIn(event:FormEvent) {
  event.preventDefault();
  setBusy(true);
  setError('');
  try {
   const response=await fetch('/api/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password})});
   if(!response.ok) throw Error((await response.json()).error || '로그인에 실패했습니다.');
   onSuccess();
  } catch(err) {
   setError(err instanceof Error?err.message:'로그인에 실패했습니다.');
  } finally {setBusy(false);}
 }
 return <AppShell><section className="panel settings-panel max-w-lg">
  <h1>Equity Lens 로그인</h1><p>보유 내역을 보려면 웹 접속 비밀번호를 입력하세요.</p>
  <form className="mt-5 grid gap-3" onSubmit={signIn}>
   <label htmlFor="owner-password">웹 접속 비밀번호</label>
   <Input id="owner-password" type="password" autoComplete="current-password" maxLength={128} required value={password} onChange={event=>setPassword(event.target.value)}/>
   {error&&<p role="alert">{error}</p>}
   <Button disabled={busy}>{busy?'로그인 중…':'로그인'}</Button>
  </form>
 </section></AppShell>;
}

function App(){
 const [mode,setMode]=useState(import.meta.env.VITE_PUBLIC_DEMO_ONLY==='true'?'public':'loading');
 const [authenticated,setAuthenticated]=useState(false);
 useEffect(()=>{
  if(mode!=='loading')return;
  fetch('/api/config').then(response=>{if(!response.ok)throw Error();return response.json();})
   .then(config=>{setAuthenticated(config.authenticated===true);setMode(config.mode==='web'||config.mode==='local'?config.mode:'public');})
   .catch(()=>setMode('offline'));
 },[mode]);
 const path=location.pathname;
 if(path==='/demo'||(path==='/'&&mode!=='loading'&&mode!=='web'))return <ResearchConsole demo/>;
 if(path==='/project')return <Project/>;
 if(mode==='loading')return <AppShell><p role="status">연결 상태 확인 중…</p></AppShell>;
 const hosted=mode==='web';
 if(hosted&&!authenticated)return <WebSignIn onSuccess={()=>setAuthenticated(true)}/>;
 if(mode!=='local'&&!hosted)return <AppShell><section className="panel settings-panel"><h1>{mode==='public'?'공개 시연 전용':'Python 서버 연결 필요'}</h1><p>{mode==='public'?'개인 포트폴리오와 분석은 본인의 Equity Lens 앱에서 이용할 수 있습니다.':'backend 폴더에서 python server.py를 실행하고 새로고침하세요.'}</p><a href="/">시연 콘솔로 돌아가기 →</a></section></AppShell>;
 const user=hosted?'내 웹 포트폴리오':'내 컴퓨터 · 로컬 전용';
 if(path==='/dashboard'||(hosted&&path==='/'))return <ResearchConsole user={user} hosted={hosted}/>;
 if(path==='/portfolio/manual')return <ManualPortfolio hosted={hosted}/>;
 if(path==='/connect')return <Connections user={user} hosted={hosted}/>;
 return <AppShell><h1>페이지를 찾을 수 없습니다.</h1><a href="/">홈으로</a></AppShell>;
}
createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
