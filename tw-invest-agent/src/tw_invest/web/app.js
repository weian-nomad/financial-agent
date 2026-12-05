"use strict";
let state = null;
let accessToken = "";
let selectedAccount = "";
const byId = id => document.getElementById(id);
const money = value => value == null ? "—" : new Intl.NumberFormat("zh-TW", {maximumFractionDigits: 2}).format(Number(value));
const percent = value => value == null ? "—" : `${Number(value) >= 0 ? "+" : ""}${(Number(value)*100).toFixed(2)}%`;
const el = (tag, content, className) => {const e = document.createElement(tag); if(content != null)e.textContent = String(content);if(className)e.className=className;return e;};

function renderAccount() {
  const account = state.accounts.find(a=>a.account_id===selectedAccount) || state.accounts[0];
  if(!account) {
    byId("account-title").textContent="尚未建立帳戶";
    byId("valuation-time").textContent="建立帳本後，這裡會顯示實際紀錄。";
    for(const id of ["nav","cash","return","cost"])byId(id).textContent="—";
    byId("account-mode").textContent="尚無資金紀錄";
    byId("holdings").replaceChildren();
    byId("holdings-count").textContent="0 檔";
    byId("holdings-empty").hidden=false;
    byId("account-warning").textContent="";
    return;
  }
  selectedAccount=account.account_id;
  byId("account-title").textContent=account.account_id;
  byId("valuation-time").textContent=account.valuation_as_of ? `最近完整估值 ${account.valuation_as_of}${account.valuation_is_current?"":" · 部分價格待更新"}` : "尚未以市場價格完成估值";
  byId("nav").textContent=money(account.nav);
  byId("cash").textContent=money(account.cash);
  byId("return").textContent=percent(account.net_return);
  byId("return").className=account.net_return==null?"":Number(account.net_return)>=0?"positive":"negative";
  byId("account-warning").textContent=(account.return_warnings||[]).join("；");
  byId("cost").textContent=money(Number(account.total_fees||0)+Number(account.total_taxes||0)+Number(account.system_costs||0));
  byId("account-mode").textContent=account.mode==="manual_record" ? "外部成交手動記帳 · 非券商同步" : "模擬帳戶 · 非真實入金";
  byId("holdings").replaceChildren();
  for(const position of account.positions || []){
    const row=el("tr");
    for(const value of [position.symbol,money(position.quantity),money(position.market_price),money(position.market_value)])row.append(el("td",value));
    byId("holdings").append(row);
  }
  byId("holdings-count").textContent=`${(account.positions||[]).length} 檔`;
  byId("holdings-empty").hidden=!!(account.positions||[]).length;
}

function render() {
  byId("version").textContent=`v${state.version}`;
  const select=byId("account-select"); select.replaceChildren();
  for(const a of state.accounts){const o=el("option",a.account_id);o.value=a.account_id;select.append(o);}
  select.hidden=!state.accounts.length;
  if(state.accounts.some(a=>a.account_id===selectedAccount))select.value=selectedAccount;
  renderAccount();
  byId("comparisons").replaceChildren();
  if(state.accounts.length){
    for(const a of state.accounts){
      const row=el("div",null,"compare-row");const title=el("div",a.account_id);title.append(el("small",a.mode==="manual_record"?"手動成交紀錄":"模擬帳戶"));
      row.append(title,el("strong",percent(a.net_return),Number(a.net_return)>=0?"positive":"negative"));byId("comparisons").append(row);
    }
  } else byId("comparisons").append(el("p","建立多 agent、單 agent 與固定配置對照後，才開始比較實際紀錄。","empty"));
  byId("proposals").replaceChildren();
  for(const p of state.proposals){
    const article=el("article",null,"proposal");const top=el("div",null,"proposal-top");
    top.append(el("strong",p.account_id||"研究提案"),el("span",p.decision_at||p.created_at||"時間未提供"));article.append(top);
    const source=p.source_kind==="recorded_replay"?"已錄製輸出重播":p.source_kind==="model_inference"?"模型研究提案":"來源待核對";
    article.append(el("p",`${source} · 僅供檢視，尚未成交`));
    const proposal=p.proposal||{};
    const weights=(proposal.targets||[]).map(t=>`${t.symbol} ${(Number(t.weight)*100).toFixed(1)}%`).join(" ／ ");
    article.append(el("p",`${weights}${weights?" ／ ":""}現金 ${(Number(proposal.cash_weight||0)*100).toFixed(1)}%`));
    const details=el("details");details.append(el("summary","查看研究、反證與完整依據"),el("pre",JSON.stringify(p,null,2)));article.append(details);byId("proposals").append(article);
  }
  byId("proposals-empty").hidden=!!state.proposals.length;
  const notes=[state.scheduler_status,...state.warnings];
  byId("notice").textContent=state.accounts.length ? `已讀取 ${state.accounts.length} 個帳戶。${notes.join("；")}` : "目前是空白帳本。建立帳戶、接入行情後，這裡會顯示自己的紀錄。";
  byId("notice").className="notice";
}

async function refresh(){
  try{
    const headers=accessToken?{Authorization:`Bearer ${accessToken}`} : {};
    const response=await fetch("/api/state",{headers,cache:"no-store"});
    if(response.status===401){byId("access").hidden=false;throw new Error("請輸入私人存取碼以讀取帳戶。");}
    if(!response.ok)throw new Error("目前無法核對帳本，請稍後重試。");
    state=await response.json();byId("access").hidden=true;render();
  }catch(error){byId("notice").textContent=error.message;byId("notice").className="notice error";}
}
byId("refresh").addEventListener("click",refresh);
byId("connect").addEventListener("click",()=>{accessToken=byId("token").value;byId("token").value="";refresh();});
byId("token").addEventListener("keydown",e=>{if(e.key==="Enter")byId("connect").click();});
byId("account-select").addEventListener("change",e=>{selectedAccount=e.target.value;renderAccount();});
byId("export").addEventListener("click",()=>{if(!state)return;const link=el("a");const url=URL.createObjectURL(new Blob([JSON.stringify(state,null,2)],{type:"application/json"}));link.href=url;link.download="portfolio-records.json";link.click();URL.revokeObjectURL(url);});
refresh();
