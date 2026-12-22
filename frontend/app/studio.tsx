"use client";

import { useEffect, useId, useRef, useState } from "react";
import { Moon, Sun, Search, ArrowUpRight, Cpu, MemoryStick } from "lucide-react";

export function ThemeSwitch(){
  const [light,setLight] = useState(false);
  return <button className="glyph" title={light?"Use dark theme":"Use light theme"} onClick={()=>{
    document.documentElement.classList.toggle("day",!light); setLight(!light);
  }}>{light?<Moon/>:<Sun/>}</button>
}

export function Palette({items,choose}:{items:string[];choose:(item:string)=>void}){
  const dialog=useRef<HTMLDialogElement>(null);
  const [query,setQuery]=useState("");
  const results=items.filter(name=>name.toLowerCase().includes(query.trim().toLowerCase()));
  function open(){setQuery("");dialog.current?.showModal()}
  function pick(item:string){dialog.current?.close();choose(item)}
  useEffect(()=>{
    function key(event:KeyboardEvent){
      if((event.metaKey||event.ctrlKey)&&event.key.toLowerCase()==="k"){event.preventDefault();open()}
    }
    window.addEventListener("keydown",key);return ()=>window.removeEventListener("keydown",key)
  },[]);
  return <><button className="finder" aria-label="Search workspace" onClick={open}><Search/><span>Search workspace</span><kbd>Ctrl K</kbd></button>
    <dialog className="palette" aria-label="Command palette" ref={dialog} onClick={event=>{if(event.target===dialog.current)dialog.current.close()}}>
    <div><input autoFocus aria-label="Find a page or project" placeholder="Find a page or project…" value={query} onChange={e=>setQuery(e.target.value)}
      onKeyDown={e=>{if(e.key==="Enter"&&results[0])pick(results[0])}}/>
    {results.map(item=><button key={item} onClick={()=>pick(item)}>{item}<ArrowUpRight/></button>)}
    {!results.length&&<p>No matches. Try a project name.</p>}
    <button onClick={()=>dialog.current?.close()}>Close <kbd>Esc</kbd></button></div></dialog></>
}

export type Reading={cpu:number|null;memory:number|null;time:number};
export function Trend({points,field}:{points:Reading[];field:"cpu"|"memory"}){
  const id=useId().replaceAll(":","");
  const [pos,focus]=useState<number|null>(null);
  const data=points.filter(p=>typeof p[field]==="number");
  const cap=Math.max(100,...data.map(p=>p[field]!));
  const at=pos===null?data.length-1:Math.min(pos,data.length-1);
  const current=data[at];
  const x=(i:number)=>i*600/Math.max(1,data.length-1);
  const y=(i:number)=>142-data[i][field]!*136/cap;
  const line=data.map((_,i)=>x(i)+","+y(i)).join(" ");
  const clock=(t:number)=>new Date(t*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});
  return <section className={"trend panel "+field}><div className="row">
    {field==="cpu"?<Cpu/>:<MemoryStick/>}<h3>{field==="cpu"?"CPU":"Memory"} utilization</h3>
    <strong>{current?current[field]!.toFixed(1)+"%":"—"}</strong></div>
    {!current?<p className="no-samples">No readings for this period.</p>:<>
    <svg viewBox="0 0 600 150" preserveAspectRatio="none" role="slider" aria-label={field+" history"} tabIndex={0}
      aria-valuemin={0} aria-valuemax={data.length-1} aria-valuenow={at} aria-valuetext={clock(current.time)+" "+current[field]+"%"}
      onKeyDown={e=>{if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();focus(Math.min(data.length-1,Math.max(0,at+(e.key==="ArrowLeft"?-1:1))))}}}
      onPointerMove={e=>{const b=e.currentTarget.getBoundingClientRect();focus(Math.max(0,Math.round((e.clientX-b.left)/b.width*(data.length-1))))}}
      onPointerLeave={()=>focus(null)} onBlur={()=>focus(null)}>
      <defs><linearGradient id={id} x2="0" y2="1"><stop stopColor="currentColor" stopOpacity=".26"/><stop offset="1" stopColor="currentColor" stopOpacity=".01"/></linearGradient></defs>
      {[8,53,98,143].map(h=><path key={h} d={"M0 "+h+"h600"} stroke="var(--border)" strokeDasharray="4 5"/>)}
      {data.length>1&&<polygon points={"0,145 "+line+" 600,145"} fill={"url(#"+id+")"}/>}
      <polyline points={line} stroke="currentColor" strokeWidth="2" vectorEffect="non-scaling-stroke" fill="none"/>
      <path d={"M"+x(at)+" 0v150"} stroke="currentColor" opacity=".5"/><circle cx={x(at)} cy={y(at)} r="5" fill="currentColor"/>
    </svg><div className="axis"><span>{clock(data[0].time)}</span><b>{pos!==null?clock(current.time):"Latest"}</b><span>{clock(data[data.length-1].time)}</span></div></>}
  </section>
}
