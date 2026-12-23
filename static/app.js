"use strict";
const $=id=>document.getElementById(id);
let csrf=null, proposal=null;
const text=(tag,value,cls)=>{const n=document.createElement(tag);n.textContent=value;if(cls)n.className=cls;return n};
async function api(path,body){
  const opts={credentials:"same-origin",headers:{}};
  if(body!==undefined){opts.method="POST";opts.headers["Content-Type"]="application/json";if(csrf)opts.headers["X-CSRF-Token"]=csrf;opts.body=JSON.stringify(body);}
  const r=await fetch(path,opts);
  let data;try{data=await r.json()}catch{throw Error("Unexpected server response")}
  if(!r.ok){if(r.status===401&&path!=="/api/login")loggedOut();throw Error(typeof data.detail==="string"?data.detail:"Request rejected")}
  return data;
}
function loggedOut(){csrf=null;proposal=null;$("dashboard").hidden=true;$("login-panel").hidden=false;$("logout").hidden=true;$("results").hidden=true;$("history").replaceChildren()}
function showDashboard(){ $("login-panel").hidden=true;$("dashboard").hidden=false;$("logout").hidden=false; }
function notice(value){$("notice").textContent=value;$("notice").hidden=!value}
async function perform(button,fn){button.disabled=true;try{await fn()}catch(e){notice(e.message)}finally{button.disabled=false}}
async function launchCheckout(id){const data=await api("/api/checkout",{proposal_id:id});const target=new URL(data.approval_url);if(target.origin!=="https://www.sandbox.paypal.com")throw Error("Invalid sandbox redirect");window.location.assign(target.href);}
async function capture(id,token){const data=await api("/api/capture",{proposal_id:id,token});notice(data.status==="COMPLETED"?"Payment verified: "+data.capture_id:data.status);await refresh()}
function renderHistory(rows){
 const target=$("history");target.replaceChildren();
 if(!rows.length){const tr=document.createElement("tr"),td=text("td","No purchases yet");td.colSpan=5;tr.append(td);target.append(tr);return}
 for(const r of rows){
  const tr=document.createElement("tr");
  const item=text("td",r.item.name);const amount=text("td","$"+r.amount+" "+r.currency);
  const status=document.createElement("td");status.append(text("span",r.status,"status "+(r.status==="COMPLETED"?"complete":r.status.includes("REVIEW")?"review":"")));if(r.note)status.append(text("span",r.note,"detail"));
  const ids=document.createElement("td");ids.append(text("span",r.paypal_order?"Order: "+r.paypal_order:"Order: —","detail"),text("span",r.capture_id?"Capture: "+r.capture_id:"Capture: —","detail"));
  const actions=document.createElement("td");
  const add=(label,fn)=>{const b=text("button",label,"secondary");b.type="button";b.onclick=()=>perform(b,fn);actions.append(b)};
  if(r.can_retry_create)add(r.status==="PROPOSED"?"Checkout":"Retry same order",()=>launchCheckout(r.id));
  if(r.status==="AWAITING_APPROVAL"){
    if(r.approval_url)add("Continue in PayPal",()=>launchCheckout(r.id));
    if(r.paypal_order)add("Resume capture",()=>capture(r.id,r.paypal_order));
  }
  if(r.paypal_order)add("Reconcile",async()=>{const data=await api("/api/reconcile",{proposal_id:r.id});notice("Reconciliation: "+data.status);await refresh();});
  tr.append(item,amount,status,ids,actions);target.append(tr);
 }
}
async function refresh(){try{renderHistory(await api("/api/history"));$("history-status").textContent=""}catch(e){$("history-status").textContent=e.message}}
async function returnFlow(){
 const params=new URLSearchParams(window.location.search);
 if(params.has("proposal_id")&&params.has("token")){
   const id=params.get("proposal_id"),token=params.get("token");history.replaceState(null,"","/");
   try{await capture(id,token)}catch(e){notice(e.message+" Review history before trying again.");await refresh();}
 }else if(params.has("cancelled")){history.replaceState(null,"","/");notice("Checkout cancelled. No capture was requested.")}
}
$("login-form").onsubmit=async e=>{e.preventDefault();const b=e.submitter;b.disabled=true;try{const d=await api("/api/login",{password:$("password").value});csrf=d.csrf;$("password").value="";$("login-status").textContent="";showDashboard();await refresh();await returnFlow()}catch(err){$("login-status").textContent=err.message}finally{b.disabled=false}};
$("logout").onclick=()=>perform($("logout"),async()=>{await api("/api/logout",{});loggedOut()});
$("analysis-form").onsubmit=async e=>{e.preventDefault();await perform($("analyze"),async()=>{
 proposal=null;$("results").hidden=true;$("analysis-status").textContent="Evaluating options…";
 try{
  const data=await api("/api/analyze",{query:$("query").value,budget:$("budget").value});
  proposal=data.proposal_id;$("analysis-status").textContent=data.selected?"Analysis mode: "+data.mode:data.reason;
  if(!data.selected)return;
  $("reason").textContent=data.reason;$("warnings").textContent=data.warnings.join(" ");$("cards").replaceChildren();
  data.recommendations.forEach((p,i)=>{const card=text("article","","item"+(i?"":" selected"));card.append(text("span",i?"Alternative":"Recommended","pill"),text("h3",p.name),text("div","$"+p.price,"price"),text("p",p.description,"muted"),text("p",p.merchant+" · Synthetic trust: "+p.trust+"/100","muted"));$("cards").append(card)});
  $("results").hidden=false;await refresh();
 }catch(err){$("analysis-status").textContent=err.message;throw err}
})};
$("checkout").onclick=()=>perform($("checkout"),async()=>{if(proposal)await launchCheckout(proposal)});
$("refresh").onclick=()=>perform($("refresh"),refresh);
(async()=>{try{csrf=(await api("/api/session")).csrf;showDashboard();await refresh();await returnFlow()}catch{loggedOut()}})();
