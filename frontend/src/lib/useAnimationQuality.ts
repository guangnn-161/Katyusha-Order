import { useEffect, useState } from "react";

export const ANIMATION_QUALITIES = [
  {id:"saver", label:"Low power · 15 fps"},
  {id:"balanced", label:"Balanced · 30 fps"},
  {id:"full", label:"Smooth · up to 60 fps"},
  {id:"off", label:"Off · static background"},
];
export function useAnimationQuality() {
  const [quality,setQualityState]=useState(()=>{
    try { const value=localStorage.getItem("ace2-animation-quality");return ANIMATION_QUALITIES.some(x=>x.id===value)?value!:"balanced"; }
    catch { return "balanced"; }
  });
  useEffect(()=>{
    const sync=(e:Event)=>setQualityState((e as CustomEvent<string>).detail);
    window.addEventListener("ace-animation-quality",sync);
    return()=>window.removeEventListener("ace-animation-quality",sync);
  },[]);
  const setQuality=(value:string)=>{
    if(!ANIMATION_QUALITIES.some(x=>x.id===value))return;
    try { localStorage.setItem("ace2-animation-quality",value); } catch { /* optional */ }
    document.documentElement.dataset.animationQuality=value;
    setQualityState(value);
    window.dispatchEvent(new CustomEvent("ace-animation-quality",{detail:value}));
  };
  return {quality,setQuality};
}
