"""Offline WeUI analysis view backed by the normalized archive SQLite file.

Only fixed, read-only queries are issued. The browser receives compact row
arrays in chunks and creates DOM nodes for one page at a time; no fetch, CDN,
external chart library or database runtime is needed when opened with file://.
"""
from __future__ import annotations

import html
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote, unquote, urlsplit

from page_assets import page


class ExportCancelled(Exception):
    """Matches the cooperative cancellation contract used by export jobs."""


TABLES = (
    ("records", "内容记录", """SELECT r.*,
        CASE WHEN r.timestamp_epoch>0 THEN datetime(r.timestamp_epoch,'unixepoch','+8 hours') END AS datetime_local,
        COALESCE(NULLIF(c.title,''),r.container_id,'') AS container_title,
        COALESCE(NULLIF(i.display_name,''),NULLIF(i.nickname,''),r.sender_id,'') AS sender_name
        FROM records r LEFT JOIN conversations c ON c.container_id=r.container_id
        LEFT JOIN identities i ON i.identity_id=r.sender_id
        ORDER BY r.timestamp_epoch DESC,r.sort_seq DESC"""),
    ("conversations", "会话", """SELECT c.*,
        CASE WHEN c.first_timestamp_epoch>0 THEN datetime(c.first_timestamp_epoch,'unixepoch','+8 hours') END AS first_datetime_local,
        CASE WHEN c.last_timestamp_epoch>0 THEN datetime(c.last_timestamp_epoch,'unixepoch','+8 hours') END AS last_datetime_local
        FROM conversations c"""),
    ("identities", "身份", "SELECT * FROM identities"),
    ("interactions", "评论与点赞", """SELECT x.*,
        CASE WHEN x.timestamp_epoch>0 THEN datetime(x.timestamp_epoch,'unixepoch','+8 hours') END AS datetime_local,
        COALESCE(NULLIF(i.display_name,''),NULLIF(i.nickname,''),x.actor_id,'') AS actor_name,
        COALESCE(NULLIF(j.display_name,''),x.reply_to_id,'') AS reply_to_name,
        COALESCE(NULLIF(c.title,''),r.container_id,'') AS container_title,r.container_id AS container_id
        FROM interactions x LEFT JOIN identities i ON i.identity_id=x.actor_id
        LEFT JOIN identities j ON j.identity_id=x.reply_to_id
        LEFT JOIN records r ON r.record_id=x.record_id
        LEFT JOIN conversations c ON c.container_id=r.container_id"""),
    ("media", "媒体", """SELECT m.*,
        CASE WHEN m.timestamp_epoch>0 THEN datetime(m.timestamp_epoch,'unixepoch','+8 hours') END AS datetime_local,
        COALESCE(NULLIF(c.title,''),m.container_id,'') AS container_title
        FROM media m LEFT JOIN conversations c ON c.container_id=m.container_id"""),
    ("group_members", "群成员", """SELECT g.*,
        COALESCE(NULLIF(i.display_name,''),g.group_id,'') AS group_name,
        COALESCE(NULLIF(j.display_name,''),NULLIF(j.nickname,''),g.member_id,'') AS member_name
        FROM group_members g LEFT JOIN identities i ON i.identity_id=g.group_id
        LEFT JOIN identities j ON j.identity_id=g.member_id"""),
    ("favorite_tags", "收藏标签", """SELECT t.*,r.title AS record_title,r.view_path
        FROM favorite_tags t LEFT JOIN records r ON r.record_id=t.record_id"""),
    ("labels", "身份标签", """SELECT l.*,COALESCE(NULLIF(i.display_name,''),l.identity_id,'') AS identity_name
        FROM labels l LEFT JOIN identities i ON i.identity_id=l.identity_id"""),
)
COUNT_QUERIES = {
    "records": "SELECT COUNT(*) FROM records",
    "conversations": "SELECT COUNT(*) FROM conversations",
    "identities": "SELECT COUNT(*) FROM identities",
    "interactions": "SELECT COUNT(*) FROM interactions",
    "media": "SELECT COUNT(*) FROM media",
    "group_members": "SELECT COUNT(*) FROM group_members",
    "favorite_tags": "SELECT COUNT(*) FROM favorite_tags",
    "labels": "SELECT COUNT(*) FROM labels",
}
OMIT_COLUMNS = frozenset({"raw", "raw_json", "raw_xml", "raw_payload", "payload_json", "extra_json", "metadata_json"})
LABELS = {
    "id": "编号", "record_id": "记录编号", "domain": "来源", "type": "类型", "record_type": "类型",
    "kind": "类型", "timestamp": "时间戳", "datetime": "时间", "time_iso": "时间", "time": "时间",
    "date": "日期", "month": "月份", "conversation_id": "会话编号", "conversation_name": "会话",
    "conversation_title": "会话", "subject_id": "对象编号", "subject_name": "对象", "subject": "对象",
    "sender_id": "发送者编号", "sender_name": "发送者", "sender": "发送者", "author": "作者",
    "author_name": "作者", "author_id": "作者编号", "text": "正文", "content": "正文", "title": "标题",
    "name": "名称", "display_name": "显示名称", "nickname": "昵称", "remark": "备注", "username": "微信标识",
    "identity_id": "身份编号", "account_id": "账号编号", "source_id": "来源编号", "source_path": "来源文件",
    "view_path": "阅读页", "local_path": "本地文件", "path": "本地文件", "file_path": "本地文件",
    "media_id": "媒体编号", "media_type": "媒体类型", "mime_type": "文件类型", "status": "状态",
    "size": "大小（字节）", "size_bytes": "大小（字节）", "filename": "文件名", "file_name": "文件名",
    "group_id": "群编号", "group_name": "群名称", "member_id": "成员编号", "member_name": "成员",
    "tag_id": "标签编号", "tag": "标签", "tag_name": "标签", "favorite_id": "收藏编号",
    "message_count": "消息数", "record_count": "记录数", "member_count": "成员数", "post_count": "动态数",
    "first_time": "最早时间", "last_time": "最近时间", "first_timestamp": "最早时间戳", "last_timestamp": "最近时间戳",
    "is_group": "群聊", "is_self": "本人", "direction": "方向", "url": "原始链接", "description": "说明",
    "container_id": "对象编号", "container_title": "对象", "timestamp_epoch": "时间戳（秒）", "datetime_utc": "UTC 时间",
    "datetime_local": "时间（+08:00）", "local_day": "本地日期", "local_month": "本地月份", "local_hour": "本地小时",
    "source_time": "来源时间", "sort_seq": "来源顺序", "base_type": "来源类型码", "summary": "摘要",
    "alias": "微信号", "avatar_path": "头像文件", "coverage": "覆盖说明", "declared_count": "来源声明数量",
    "first_timestamp_epoch": "最早时间戳（秒）", "last_timestamp_epoch": "最近时间戳（秒）",
    "first_datetime_local": "最早时间（+08:00）", "last_datetime_local": "最近时间（+08:00）",
    "interaction_id": "互动编号", "actor_id": "发起者编号", "actor_name": "发起者", "reply_to_id": "回复对象编号",
    "reply_to_name": "回复对象", "ordinal": "顺序", "bytes": "大小（字节）", "content_hash": "内容摘要值",
    "width": "宽度", "height": "高度", "reason": "状态说明", "membership_id": "成员记录编号", "role": "角色",
    "record_title": "记录标题", "label_id": "标签编号", "label": "标签", "identity_name": "身份",
    "parse_status": "正文状态", "parse_error": "正文说明",
}
PREFERRED_COLUMNS = {
    "records": ("datetime_local", "domain", "kind", "container_title", "sender_name", "content"),
    "conversations": ("title", "domain", "kind", "record_count", "declared_count", "first_datetime_local", "last_datetime_local"),
    "identities": ("display_name", "name", "nickname", "remark", "username", "kind", "is_self"),
    "interactions": ("datetime_local", "kind", "container_title", "actor_name", "reply_to_name", "content"),
    "media": ("filename", "domain", "kind", "status", "bytes", "container_title", "datetime_local", "reason"),
    "group_members": ("group_name", "member_name", "role"),
    "favorite_tags": ("tag", "record_title"),
    "labels": ("label", "identity_name"),
}

TIME_LABELS = {"records": "记录时间", "conversations": "最近记录时间", "interactions": "互动时间", "media": "媒体记录时间"}
SENDER_LABELS = {"records": "发送者", "interactions": "互动者", "group_members": "成员"}


ANALYSIS_CSS = r"""
/* Hallmark · pre-emit critique: P4 H5 E4 S5 R5 V4 · WeUI in-place */
:root{--analysis-muted:var(--color-secondary);--analysis-action:var(--color-accent);--analysis-error:var(--color-danger)}
html,body{overflow-x:clip}html{overflow-wrap:anywhere}header.site .wrap,main{max-width:1200px}main{min-width:0;padding:20px 24px 40px}
[hidden]{display:none!important}header.site{position:static}.analysis-head{margin:0 0 20px}.analysis-head h2{font-size:22px;margin:0 0 4px;font-weight:600;min-width:0}
.analysis-head p{margin:3px 0;color:var(--analysis-muted);font-size:13px}.analysis-head .demo-mark{color:var(--analysis-action)}
.archive-overview{display:flex;align-items:center;gap:20px;margin-top:14px;padding-bottom:16px;border-bottom:1px solid var(--color-rule)}
.archive-totals{display:flex;flex-wrap:wrap;gap:12px 24px;margin:0}.archive-totals>div{display:flex;align-items:baseline;gap:8px}.archive-totals dt{font-size:13px;color:var(--analysis-muted)}.archive-totals dd{margin:0;font:600 20px/1.4 var(--font-numeric);font-variant-numeric:tabular-nums}.archive-totals small{margin-left:4px;font-family:var(--font-body);font-size:12px;font-weight:400;color:var(--analysis-muted)}
.panel{min-width:0;background:var(--color-panel);border:1px solid var(--color-rule);border-radius:8px;padding:16px}
.section-title{display:flex;align-items:center;gap:12px;justify-content:space-between;flex-wrap:wrap;margin:20px 0 10px}.section-title h2{font-size:17px;margin:0;font-weight:600;min-width:0}.section-title p{margin:4px 0 0;color:var(--analysis-muted);font-size:13px}.coverage{margin:0 0 10px;color:var(--analysis-muted);font-size:12px}
.filters{display:grid;grid-template-columns:minmax(160px,1fr) minmax(200px,2fr) minmax(120px,1fr);gap:12px}
.control{display:flex;flex-direction:column;gap:5px;min-width:0;font-size:13px;color:var(--analysis-muted)}.control input,.control select,button{font:inherit;color:var(--color-ink);background:var(--color-panel);border:1px solid var(--color-control-border);border-radius:var(--radius-control);min-height:38px;padding:7px 10px;min-width:0;max-width:100%}
.control input:disabled,.control select:disabled{border-color:var(--color-border)}
.control input,.control select{width:100%;font-size:14px}.control input[type=date]{min-width:0;width:100%}.control input:hover:not(:disabled),.control select:hover:not(:disabled){border-color:var(--color-secondary)}.control input:focus,.control select:focus{border-color:var(--color-focus)}button,summary{cursor:pointer}button,summary,.download-links a,.record-link{white-space:nowrap}button:hover:not(:disabled){background:var(--color-hover)}button:active:not(:disabled){background:var(--color-pressed)}button:disabled{color:var(--analysis-muted);cursor:default;background:var(--color-soft);border-color:var(--color-border)}button.primary{background:var(--analysis-action);color:var(--color-on-accent);border-color:var(--analysis-action);font-weight:500}button.primary:disabled{background:var(--color-soft);color:var(--analysis-muted);border-color:var(--color-border)}button.primary:hover:not(:disabled){background:var(--color-accent-hover);border-color:var(--color-accent-hover)}button.primary:active:not(:disabled){background:var(--color-accent-pressed);border-color:var(--color-accent-pressed)}:focus-visible{outline:2px solid var(--color-focus);outline-offset:3px}
.advanced-filters{margin-top:12px}.advanced-filters summary,.secondary-section>summary,.source-details>summary{color:var(--color-link);font-size:14px}.advanced-filters summary span{margin-left:6px;color:var(--analysis-muted);font-size:12px}.filter-dates{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin-top:12px;align-items:end}
.filter-summary{display:flex;align-items:center;flex-wrap:wrap;gap:8px}.filter-summary:has(.active-filters:not([hidden])){margin-top:12px}.active-filters{display:flex;flex-wrap:wrap;gap:6px;flex:1;min-width:0}.filter-chip{display:flex;align-items:center;gap:8px;min-height:30px;padding:4px 8px;font-size:12px;background:var(--color-active);border-color:var(--color-control-border);color:var(--color-selected-text);max-width:100%}.filter-chip span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}.filter-summary>button{font-size:12px;min-height:30px;padding:4px 8px;color:var(--color-link)}.filter-error{color:var(--analysis-error);background:var(--color-danger-soft);border-radius:var(--radius-control);padding:8px 10px;font-size:13px;margin:10px 0 0}.control input[aria-invalid=true]{border-color:var(--analysis-error)}
.secondary-section{margin-top:16px;padding:14px 0;border-top:1px solid var(--color-rule)}.secondary-section[open]>summary{margin-bottom:12px}.source-details{margin:4px 0 12px}.source-details ul{padding:10px 12px 10px 30px;border-radius:var(--radius-control);font-size:13px;color:var(--color-warning);background:var(--color-warning-soft)}.download-links{display:flex;gap:8px 16px;flex-wrap:wrap;margin-top:12px;font-size:13px}
.charts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:12px}.chart{min-width:0}.chart h3{font-size:14px;font-weight:600;margin:0 0 10px}.chart p{font-size:12px;color:var(--analysis-muted);margin:8px 0 0}.bars{list-style:none;padding:0;margin:0}.bar-row{display:grid;grid-template-columns:minmax(70px,1fr) minmax(40px,1.3fr) auto;align-items:center;gap:10px;min-height:25px;font-size:12px}.bar-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.bar-track{height:7px;background:var(--color-soft);border-radius:2px;overflow:hidden}.bar-fill{height:100%;background:var(--color-brand)}.bar-count{font-family:var(--font-numeric);font-variant-numeric:tabular-nums;color:var(--analysis-muted)}.chart-empty{padding:16px 0;text-align:center;color:var(--analysis-muted);font-size:13px}
.table-panel{padding:0;overflow:hidden}.table-scroll{overflow:auto;max-width:100%;width:100%;max-height:70vh;border-radius:8px 8px 0 0}.data-table{width:100%;border-collapse:collapse;font-size:13px;table-layout:fixed;min-width:1040px;font-variant-numeric:tabular-nums}.data-table th{position:sticky;top:0;z-index:1;background:var(--color-soft);color:var(--analysis-muted);font-weight:600;text-align:left}.data-table th,.data-table td{padding:11px 12px;border-bottom:1px solid var(--color-rule);vertical-align:top;overflow-wrap:anywhere}.data-table tbody tr:hover{background:var(--color-hover)}.data-table .text-column{width:300px}.data-table .time-column{width:156px}.data-table .action-column{width:108px}.cell-text{white-space:pre-wrap;overflow-wrap:anywhere;max-height:none}.cell-preview{white-space:pre-wrap;max-height:4.8em;overflow:hidden}.long-text summary{cursor:pointer;color:var(--color-link);font-size:12px;margin-top:4px}.long-text .cell-text{margin-top:8px}.row-fields{margin:0}.row-fields dt{font-size:12px;color:var(--analysis-muted);margin-top:8px}.row-fields dd{margin:2px 0;white-space:pre-wrap;overflow-wrap:anywhere;max-width:360px}.record-link{display:inline-block;font-size:12px}.table-empty{padding:24px 18px;text-align:center;color:var(--analysis-muted);font-size:14px}.table-empty p{margin:0 0 12px}.pagination{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;padding:12px 16px}.pagination .page-controls{display:flex;gap:8px;align-items:center;font-size:13px;font-variant-numeric:tabular-nums}.pagination button{min-height:34px;font-size:13px;padding:5px 10px}.pagination p{margin:0;color:var(--analysis-muted);font-size:13px}.footnote{font-size:12px;color:var(--analysis-muted);margin:10px 0 0}.noscript{padding:16px;background:var(--color-panel);color:var(--analysis-muted);font-size:14px}
@media(max-width:780px){main{padding:16px 12px 30px}.filters{grid-template-columns:repeat(2,minmax(0,1fr))}.query-control{grid-column:1/-1;grid-row:2}.filter-dates{grid-template-columns:repeat(2,minmax(0,1fr))}.archive-overview{gap:10px;align-items:flex-start;flex-direction:column}.archive-totals{gap:10px 20px}.section-title{align-items:flex-start;flex-direction:column}.result-title{flex-direction:row;align-items:center}}
@media(max-width:480px){.charts{grid-template-columns:1fr}.panel{padding:12px}.table-panel{padding:0}.pagination{padding:12px}.pagination .page-controls{width:100%;justify-content:space-between}.analysis-head h2{font-size:20px}.archive-totals{gap:10px}.archive-totals>div{gap:4px}.archive-totals dd{font-size:16px}.archive-totals small{display:none}.result-title{align-items:flex-start;flex-direction:column;gap:10px}.result-title button{font-size:13px}.bar-row{grid-template-columns:minmax(85px,1fr) minmax(70px,1.4fr) auto}}
"""


# Pure functions shared by the view and the deterministic Node regression tests.
ANALYSIS_CORE_JS = r"""
const AnalysisCore=(()=>{
  const value=x=>x===null||x===undefined?'':String(x);
  const domainLabels={chat:'聊天',moments:'朋友圈',favorites:'收藏',contacts:'联系人',media:'媒体',full:'全部'};
  const typeLabels={text:'文本',image:'图片',images:'图片',video:'视频',videos:'视频',voice:'语音',audio:'音频',file:'文件',files:'文件',link:'链接',comment:'评论',like:'点赞',group:'群聊',single:'单聊',person:'联系人',contact:'联系人',user:'用户',official:'公众号',album:'相册',collection:'收藏集',unknown:'未知',saved:'已保存',exported:'已保存',missing:'未保存',placeholder:'占位',failed:'未完成',complete:'数量完整',partial:'内容不完整',missing_source:'缺少正文',demo:'演示',owner:'群主',member:'成员',ok:'正常',error:'解析失败',unsupported:'未支持'};
  function displayValue(column,x){const s=value(x);return column==='domain'?(domainLabels[s]||s):(['kind','status','coverage','parse_status','role'].includes(column)?typeLabels[s]||s:s);}
  function compareSequence(a,b){const x=value(a),y=value(b);if(/^-?\d+$/.test(x)&&/^-?\d+$/.test(y)){const left=BigInt(x),right=BigInt(y);return left<right?-1:left>right?1:0;}return x.localeCompare(y);}
  function dateParts(x){
    const s=value(x),m=s.match(/^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?))?/);
    if(m){const d=new Date(m[1]+'T00:00:00Z');if(!Number.isNaN(d.getTime())&&d.toISOString().slice(0,10)===m[1])return {day:m[1],month:m[1].slice(0,7),sort:m[1]+' '+(m[2]||'00:00:00')};}
    const n=typeof x==='number'?x:(/^\d{9,13}$/.test(s)?Number(s):0);
    if(n>0){const d=new Date(n>1e12?n:n*1000);if(!Number.isNaN(d.getTime())){const iso=d.toISOString();return {day:iso.slice(0,10),month:iso.slice(0,7),sort:iso};}}
    return {day:'',month:'',sort:''};
  }
  function filterRows(table,filters){
    const q=value(filters.query).trim().toLocaleLowerCase(),out=[],sortKeys=new Map();
    if(filters.start&&filters.end&&filters.start>filters.end)return out;
    for(const row of table.rows){
      if(filters.domain&&table.domain>=0&&value(row[table.domain])!==filters.domain)continue;
      if(filters.type&&table.type>=0&&value(row[table.type])!==filters.type)continue;
      const date=rowDate(table,row);
      if(filters.month&&date.month!==filters.month)continue;
      if(filters.start&&(!date.day||date.day<filters.start))continue;
      if(filters.end&&(!date.day||date.day>filters.end))continue;
      if(q){let matched=false;for(let i=0;i<table.columns.length;i++){if(value(row[i]).toLocaleLowerCase().includes(q)){matched=true;break;}}if(!matched)continue;}
      out.push(row);if(table.time>=0)sortKeys.set(row,date.sort);
    }
    if(table.time>=0)out.sort((a,b)=>{
      const x=sortKeys.get(a),y=sortKeys.get(b);
      if(!x)return y?1:0;if(!y)return -1;
      const order=filters.order==='oldest'?1:-1;if(x!==y)return (x<y?-1:1)*order;
      return table.sequence>=0?compareSequence(a[table.sequence],b[table.sequence])*order:0;
    });
    return out;
  }
  function rowDate(table,row){const parsed=table.time>=0?dateParts(row[table.time]):{day:'',month:'',sort:''};const local=table.day>=0?dateParts(row[table.day]):parsed;return {day:local.day,month:local.month,sort:parsed.sort};}
  function csvCell(x,column=''){let s=value(x);if(typeof x!=='number'&&(/^[\x00-\x20\uFEFF]*[=+\-@]/.test(s)||/^[\t\r\n]/.test(s)||((column.endsWith('_id')||column==='sort_seq')&&/^\p{Decimal_Number}+(?![\s\S])/u.test(s))||/^\p{Decimal_Number}{16,}(?![\s\S])/u.test(s)))s="'"+s;return '"'+s.replace(/"/g,'""')+'"';}
  function csvParts(table,rows){const parts=['\uFEFF'+table.columns.map(column=>csvCell(column)).join(',')+'\r\n'];for(let start=0;start<rows.length;start+=1000)parts.push(rows.slice(start,start+1000).map(row=>row.slice(0,table.columns.length).map((cell,index)=>csvCell(cell,table.columns[index])).join(',')).join('\r\n')+'\r\n');return parts;}
  function csvText(table,rows){return csvParts(table,rows).join('');}
  function aggregate(rows,index,{dates=false,limit=0,chronological=false}={}){
    const counts=new Map();if(index<0)return [];
    for(const row of rows){const key=dates?dateParts(row[index]).month:value(row[index]).trim();if(key)counts.set(key,(counts.get(key)||0)+1);}
    let pairs=[...counts.entries()];pairs.sort(chronological?(a,b)=>a[0].localeCompare(b[0]):(a,b)=>b[1]-a[1]||a[0].localeCompare(b[0]));
    if(limit&&pairs.length>limit)pairs=chronological?pairs.slice(-limit):pairs.slice(0,limit);return pairs;
  }
  return {value,dateParts,rowDate,filterRows,csvCell,csvParts,csvText,aggregate,domainLabels,typeLabels,displayValue};
})();
"""


ANALYSIS_UI_JS = r"""
(()=>{'use strict';
  const $=id=>document.getElementById(id),meta=JSON.parse($('analysis-meta').textContent),tables=meta.tables;
  for(const table of tables)table.rows=[];
  for(const script of document.querySelectorAll('script.analysis-data')){
    const part=JSON.parse(script.textContent),table=tables.find(t=>t.id===part.table);if(table)for(const row of part.rows)table.rows.push(row);script.remove();
  }
  const controls={view:$('view'),query:$('query'),domain:$('domain'),type:$('type'),month:$('month'),start:$('start'),end:$('end'),order:$('order')};
  let active=tables.find(t=>t.count>0)||tables[0],filtered=[],pageIndex=0,timer;
  const PAGE_SIZE=100;
  const {domainLabels,typeLabels}=AnalysisCore;
  const text=x=>AnalysisCore.value(x),number=x=>Number(x).toLocaleString('zh-CN');
  const cellLabel=AnalysisCore.displayValue;
  function option(parent,label,val){const node=document.createElement('option');node.textContent=label;node.value=val;parent.append(node);}
  function options(select,values,allLabel,labels){select.replaceChildren();option(select,allLabel,'');for(const item of values)option(select,labels?labels[item]||item:item,item);select.disabled=!values.length;}
  function values(table,index){return index<0?[]:[...new Set(table.rows.map(row=>text(row[index])).filter(Boolean))].sort((a,b)=>a.localeCompare(b,'zh-CN'));}
  function entityLabels(table,index,labelIndex){const labels={},owners=new Map();if(index<0||labelIndex<0)return labels;for(const row of table.rows){const id=text(row[index]),label=text(row[labelIndex]);if(id&&label){labels[id]=label;if(!owners.has(label))owners.set(label,new Set());owners.get(label).add(id);}}for(const id of Object.keys(labels))if(owners.get(labels[id]).size>1)labels[id]+=' · '+id.slice(-8);return labels;}
  function resetFilters(){for(const key of ['query','domain','type','month','start','end'])controls[key].value='';controls.order.value='newest';}
  function selectView(){
    active=tables.find(t=>t.id===controls.view.value)||active;resetFilters();
    $('advanced-filters').open=false;
    options(controls.domain,values(active,active.domain),'全部来源',domainLabels);
    options(controls.type,values(active,active.type),'全部类型',typeLabels);
    const months=active.time<0?[]:[...new Set(active.rows.map(row=>AnalysisCore.rowDate(active,row).month).filter(Boolean))].sort().reverse();
    options(controls.month,months,'全部月份');
    for(const key of ['start','end','order'])controls[key].disabled=active.time<0;
    for(const node of document.querySelectorAll('[data-time-control]'))node.hidden=active.time<0;
    $('type-control').hidden=active.type<0;
    $('advanced-filters').hidden=active.time<0&&active.type<0;
    $('time-note').hidden=active.time<0;
    $('time-note').textContent='按'+active.time_label+'筛选，包含开始日与结束日；未知时间不计入日期筛选。';
    active.subjectLabels=entityLabels(active,active.subject,active.subject_label);active.senderLabels=entityLabels(active,active.sender,active.sender_label);
    $('table-heading').textContent=active.label;let first='',last='',unknown=0;for(const row of active.rows){const day=AnalysisCore.rowDate(active,row).day;if(!day){unknown++;continue;}if(!first||day<first)first=day;if(!last||day>last)last=day;}
    $('coverage').textContent=first?active.time_label+'：'+first+' 至 '+last+'（+08:00）'+(unknown?' · '+number(unknown)+' 项时间未知':''):active.time<0?'此类内容没有时间信息。':'尚无有效的'+active.time_label+'。';pageIndex=0;update();
  }
  function readFilters(){return Object.fromEntries(Object.entries(controls).filter(([key])=>key!=='view').map(([key,node])=>[key,node.value]));}
  function renderFilters(filters){
    const labels={query:'关键词',domain:'来源',type:'类型',month:'月份',start:'开始',end:'结束',order:'排序'};
    const selected=Object.entries(filters).filter(([key,value])=>value&&(key!=='order'||value!=='newest'));
    const advanced=selected.filter(([key])=>!['query','domain'].includes(key)).length;
    $('advanced-count').textContent=advanced?'已用 '+advanced+' 项':'';
    const chips=$('active-filters');chips.replaceChildren();chips.hidden=!selected.length;$('reset').hidden=!selected.length;
    for(const [key,value] of selected){const button=document.createElement('button');button.type='button';button.className='filter-chip';
      const shown=key==='domain'?domainLabels[value]||value:key==='type'?typeLabels[value]||value:key==='order'?'最早在前':value;
      const label=labels[key]+'：'+shown;button.title='清除'+label;button.setAttribute('aria-label','清除'+label);
      const caption=document.createElement('span');caption.textContent=label;const close=document.createElement('span');close.textContent='×';close.setAttribute('aria-hidden','true');button.append(caption,close);
      button.addEventListener('click',()=>{clearTimeout(timer);controls[key].value=key==='order'?'newest':'';pageIndex=0;update();});chips.append(button);}
  }
  function update(){
    const filters=readFilters(),invalid=filters.start&&filters.end&&filters.start>filters.end;
    $('filter-error').hidden=!invalid;$('filter-error').textContent=invalid?'开始日期不能晚于结束日期。':'';
    for(const key of ['start','end'])controls[key].setAttribute('aria-invalid',invalid?'true':'false');
    renderFilters(filters);
    filtered=AnalysisCore.filterRows(active,filters);pageIndex=Math.min(pageIndex,Math.max(0,Math.ceil(filtered.length/PAGE_SIZE)-1));
    $('result-count').textContent='当前筛选 '+number(filtered.length)+' / '+number(active.rows.length)+' 项';
    $('csv').disabled=!filtered.length;$('csv').textContent='导出 CSV（'+number(filtered.length)+' 项）';
    renderCharts();renderTable();
  }
  function chart(id,pairs,empty,note,labelMap){const target=$(id);target.replaceChildren();if(!pairs.length){const p=document.createElement('p');p.className='chart-empty';p.textContent=empty;target.append(p);return;}
    const list=document.createElement('ul');list.className='bars';const max=Math.max(...pairs.map(p=>p[1]));
    for(const [key,count]of pairs){const li=document.createElement('li');li.className='bar-row';const label=document.createElement('span');label.className='bar-label';label.textContent=labelMap?labelMap[key]||key:key;label.title=label.textContent;const track=document.createElement('span');track.className='bar-track';track.setAttribute('aria-hidden','true');const fill=document.createElement('span');fill.className='bar-fill';fill.style.display='block';fill.style.width=(100*count/max)+'%';track.append(fill);const amount=document.createElement('span');amount.className='bar-count';amount.textContent=number(count);li.append(label,track,amount);list.append(li);}target.append(list);if(note){const p=document.createElement('p');p.textContent=note;target.append(p);}}
  function renderCharts(){
    $('chart-note').textContent='当前筛选共 '+number(filtered.length)+' 项；每行计为一项。';
    const available=[['chart-month',active.time],['chart-type',active.type],['chart-object',active.subject],['chart-sender',active.sender]];
    for(const [id,index] of available)$(id).closest('.chart').hidden=index<0;
    $('statistics-empty').hidden=available.some(([,index])=>index>=0);
    $('chart-sender-title').textContent=active.sender_label_text||'发送者';
    $('chart-month-title').textContent=active.id==='conversations'?'最近记录月份':'每月条数';
    const empty=filtered.length?'没有可统计的内容':'当前筛选没有可统计的内容';
    chart('chart-month',AnalysisCore.aggregate(filtered,active.month>=0?active.month:active.time,{dates:active.month<0,limit:12,chronological:true}),empty,'按'+active.time_label+'统计，显示最近 12 个有记录的月份。');
    chart('chart-type',AnalysisCore.aggregate(filtered,active.type,{limit:8}),empty,'数量最多的 8 类。',typeLabels);
    chart('chart-object',AnalysisCore.aggregate(filtered,active.subject,{limit:8}),empty,'数量最多的 8 个对象；同名对象分别计数。',active.subjectLabels);
    chart('chart-sender',AnalysisCore.aggregate(filtered,active.sender,{limit:8}),empty,'数量最多的 8 项；同名身份分别计数。',active.senderLabels);
  }
  function addText(parent,value){const s=text(value);if(s.length<=220){const p=document.createElement('div');p.className='cell-text';p.textContent=s||'—';parent.append(p);return;}
    const preview=document.createElement('div');preview.className='cell-preview';preview.textContent=s.slice(0,180)+'…';const details=document.createElement('details');details.className='long-text';const summary=document.createElement('summary');summary.textContent='展开全文（'+number(s.length)+' 字符）';const full=document.createElement('div');full.className='cell-text';full.textContent=s;details.append(summary,full);parent.append(preview,details);details.addEventListener('toggle',()=>{preview.hidden=details.open;});}
  function renderTable(){const head=$('table-head'),body=$('table-body');head.replaceChildren();body.replaceChildren();
    const header=document.createElement('tr');for(const index of active.visible){const th=document.createElement('th');th.scope='col';const column=active.columns[index];th.textContent=active.labels[index]||column;if(index===active.time)th.className='time-column';if(/^(text|content|title)$/.test(column))th.className='text-column';header.append(th);}
    const action=document.createElement('th');action.scope='col';action.className='action-column';action.textContent='查看';header.append(action);head.append(header);
    const start=pageIndex*PAGE_SIZE,rows=filtered.slice(start,start+PAGE_SIZE),extra=active.columns.map((_,i)=>i).filter(i=>!active.visible.includes(i));
    for(const row of rows){const tr=document.createElement('tr');for(const index of active.visible){const td=document.createElement('td');addText(td,cellLabel(active.columns[index],row[index]));tr.append(td);}const td=document.createElement('td'),href=row[active.columns.length];if(href){const a=document.createElement('a');a.className='record-link';a.textContent='阅读原记录';a.href=href;a.target='_blank';a.rel='noopener';td.append(a);}if(extra.length){const details=document.createElement('details');const summary=document.createElement('summary');summary.textContent='更多字段';details.append(summary);const fields=document.createElement('dl');fields.className='row-fields';for(const index of extra){if(row[index]===null||row[index]==='')continue;const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=active.labels[index]||active.columns[index];addText(dd,row[index]);fields.append(dt,dd);}details.append(fields);td.append(details);}if(!href&&!extra.length)td.textContent='—';tr.append(td);body.append(tr);}
    const invalid=!$('filter-error').hidden,hasFilters=Object.entries(readFilters()).some(([key,value])=>value&&(key!=='order'||value!=='newest'));
    $('table-empty').hidden=rows.length>0;$('empty-message').textContent=invalid?'日期范围有误，请修改起止日期或清除筛选。':active.rows.length?'没有找到匹配内容，可以清除筛选后再试。':'这份归档没有此类内容，请切换“查看内容”。';
    $('empty-reset').hidden=!active.rows.length||!hasFilters;
    $('page-info').textContent='第 '+(pageIndex+1)+' / '+Math.max(1,Math.ceil(filtered.length/PAGE_SIZE))+' 页';$('page-range').textContent=rows.length?'显示 '+number(start+1)+'–'+number(start+rows.length)+' 项，每页 100 项':'每页 100 项';$('previous').disabled=pageIndex===0;$('next').disabled=start+PAGE_SIZE>=filtered.length;
  }
  for(const table of tables)option(controls.view,table.label,table.id);controls.view.value=active.id;controls.view.addEventListener('change',selectView);
  controls.query.addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(()=>{pageIndex=0;update();},120);});for(const key of ['domain','type','month','start','end','order'])controls[key].addEventListener('change',()=>{clearTimeout(timer);pageIndex=0;update();});
  function clearFilters(){clearTimeout(timer);resetFilters();pageIndex=0;update();}
  $('reset').addEventListener('click',clearFilters);$('empty-reset').addEventListener('click',()=>{clearFilters();controls.query.focus();});$('previous').addEventListener('click',()=>{pageIndex=Math.max(0,pageIndex-1);renderTable();});$('next').addEventListener('click',()=>{pageIndex++;renderTable();});
  $('csv').addEventListener('click',()=>{clearTimeout(timer);update();if(!filtered.length)return;const blob=new Blob(AnalysisCore.csvParts(active,filtered),{type:'text/csv;charset=utf-8'}),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=active.id+'-当前筛选.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
  document.addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='f'){event.preventDefault();controls.query.focus();}});
  selectView();$('loading').hidden=true;
})();
"""


def _check_cancel(cancel):
    if _cancelled(cancel):
        raise ExportCancelled("分析页生成已取消。")


def _cancelled(cancel):
    return cancel is not None and (cancel.is_set() if hasattr(cancel, "is_set") else cancel())


def _json(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def _local_link(root: Path, value) -> str:
    """Only link an existing file inside this exact product directory."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return ""
    try:
        parsed = urlsplit(value.replace("\\", "/"))
        if parsed.scheme or parsed.netloc or parsed.query or parsed.path.startswith("/"):
            return ""
        relative = unquote(parsed.path)
        if not relative or any(part in {"..", "."} for part in relative.split("/")):
            return ""
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return ""
        href = quote(candidate.relative_to(root).as_posix(), safe="/")
        if parsed.fragment:
            href += "#" + quote(unquote(parsed.fragment), safe="-._~")
        return href
    except (OSError, ValueError):
        return ""


def _column_index(columns, candidates):
    return next((columns.index(name) for name in candidates if name in columns), -1)


def _table_metadata(connection, name, label, query):
    cursor = connection.execute(query + " LIMIT 0")
    raw_columns = [column[0] for column in cursor.description]
    cursor.close()
    columns = [column for column in raw_columns if column not in OMIT_COLUMNS]
    visible = [columns.index(column) for column in PREFERRED_COLUMNS[name] if column in columns]
    if not visible:
        visible = list(range(min(len(columns), 6)))
    visible = visible[:8]
    return {
        "id": name, "label": label, "columns": columns,
        "labels": [LABELS.get(column, column) for column in columns],
        "visible": visible, "count": connection.execute(COUNT_QUERIES[name]).fetchone()[0],
        "time": _column_index(columns, ("datetime_local", "datetime_utc", "timestamp_epoch", "last_datetime_local", "last_timestamp_epoch")),
        "day": _column_index(columns, ("local_day",)), "month": _column_index(columns, ("local_month",)),
        "sequence": _column_index(columns, ("sort_seq", "ordinal")),
        "domain": _column_index(columns, ("domain",)),
        "type": _column_index(columns, ("record_type", "media_type", "type", "kind", "status", "is_group")),
        "subject": _column_index(columns, ("container_id", "group_id", "record_id")),
        "subject_label": _column_index(columns, ("container_title", "group_name", "record_title")),
        "sender": _column_index(columns, ("sender_id", "actor_id", "member_id")),
        "sender_label": _column_index(columns, ("sender_name", "actor_name", "member_name")),
        "time_label": TIME_LABELS.get(name, "时间"), "sender_label_text": SENDER_LABELS.get(name, "发送者"),
    }, raw_columns


def _warnings(dataset):
    values = dataset.get("source_warnings", dataset.get("warnings", []))
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    return [str(item.get("message", item)) if isinstance(item, dict) else str(item) for item in values]


def _body(root, dataset, tables, warnings, demo, data_directory):
    escape = html.escape
    counts = {table["id"]: table["count"] for table in tables}
    title = dataset.get("title") or dataset.get("account_title") or "本次归档"
    if not isinstance(title, str):
        title = "本次归档"
    coverage = dataset.get("coverage", {})
    source = dataset.get("source_note") or (coverage.get("note") if isinstance(coverage, dict) else "") or "统计仅反映这份归档中保存的可读取内容。"
    generated = dataset.get("generated_at", dataset.get("created_at", ""))
    demo_html = "<p class='demo-mark'>演示模式 · 全部为合成数据</p>" if demo or dataset.get("demo") else ""
    cards = "".join(f"<div><dt>{label}</dt><dd>{counts.get(name, 0):,}<small>{unit}</small></dd></div>"
                    for name, label, unit in (("records", "内容记录", "条"), ("identities", "身份", "项"), ("media", "媒体", "项")))
    warning_html = "".join(f"<li>{escape(message)}</li>" for message in warnings)
    source_html = f"<details class='source-details'><summary>来源说明{' · '+str(len(warnings))+' 条提示' if warnings else ''}</summary><p class='footnote'>{escape(str(source))}</p>"
    if generated:
        source_html += f"<p class='footnote'>生成时间：{escape(str(generated))}</p>"
    if warning_html:
        source_html += f"<ul>{warning_html}</ul>"
    source_html += "</details>"
    downloads = []
    files = [("data/archive.sqlite", "SQLite 数据库"), ("data/schema.json", "字段说明 JSON"), ("data/dataset.json", "数据集说明 JSON")]
    for table in tables:
        files += [(f"data/csv/{table['id']}.csv", table["label"] + " CSV"), (f"data/jsonl/{table['id']}.jsonl", table["label"] + " JSONL")]
    for path, label in files:
        local = _local_link(data_directory, path.removeprefix("data/"))
        href = "data/" + local if local else ""
        if href:
            downloads.append(f"<a href='{escape(href, quote=True)}' download>{escape(label)}</a>")
    downloads_html = "<details class='downloads secondary-section' id='downloads'><summary>完整数据与导出说明</summary><p class='footnote'>下方文件包含整份归档，不受当前筛选影响。SQLite、JSONL 保留原始文本和字段类型。</p><div class='download-links'>" + "".join(downloads) + "</div><p class='footnote'>筛选 CSV 包含全部匹配行，跨越所有分页；保留所有字段与可读名称。CSV 使用 UTF-8 BOM，公式文本、数字编号和长数字文本添加纯文本保护。精确比对请使用 SQLite 或 JSONL。</p></details>"
    body = f"""
<section class='analysis-head'><h2>{escape(title)}</h2>{demo_html}
<div class='archive-overview'><p>归档总计</p><dl class='archive-totals'>{cards}</dl></div></section>
<section aria-label='筛选归档内容'><div class='section-title'><h2>查找归档</h2></div>
<div class='panel'><div class='filters'>
<label class='control'>查看内容<select id='view'></select></label>
<label class='control query-control'>关键词<input id='query' type='search' placeholder='搜索正文、名称或编号' autocomplete='off'></label>
<label class='control'>来源<select id='domain'><option>全部来源</option></select></label></div>
<details id='advanced-filters' class='advanced-filters'><summary id='advanced-summary'>更多筛选 <span id='advanced-count'></span></summary>
<div class='filter-dates'><label class='control' id='type-control'>类型<select id='type'><option>全部类型</option></select></label>
<label class='control' data-time-control>月份<select id='month'><option>全部月份</option></select></label>
<label class='control' data-time-control>开始日期<input id='start' type='date' aria-describedby='filter-error'></label><label class='control' data-time-control>结束日期<input id='end' type='date' aria-describedby='filter-error'></label>
<label class='control' data-time-control>时间排序<select id='order'><option value='newest'>最新在前</option><option value='oldest'>最早在前</option></select></label></div>
<p id='time-note' class='footnote'></p></details>
<p id='filter-error' class='filter-error' role='alert' hidden></p><div class='filter-summary'><div id='active-filters' class='active-filters' aria-label='已启用的筛选条件' hidden></div><button id='reset' type='button' hidden>清除筛选</button></div>
</div></section>
<section id='results' aria-label='数据明细'><div class='section-title result-title'><div><h2 id='table-heading'>数据明细</h2><p id='result-count' aria-live='polite'></p></div><button id='csv' type='button' class='primary' title='导出全部匹配结果，包含所有分页'>导出 CSV</button></div><p id='coverage' class='coverage'></p><div class='panel table-panel'>
<div class='table-scroll' tabindex='0' role='region' aria-label='可滚动的数据表'><table class='data-table'><thead id='table-head'></thead><tbody id='table-body'></tbody></table></div><div id='table-empty' class='table-empty' hidden><p id='empty-message'></p><button id='empty-reset' type='button'>清除筛选</button></div>
<div class='pagination'><p id='page-range'></p><div class='page-controls'><button id='previous' type='button'>上一页</button><span id='page-info'></span><button id='next' type='button'>下一页</button></div></div></div></section>
<details id='statistics' class='secondary-section'><summary>内容分布</summary><p id='chart-note' class='footnote'></p><div class='charts'>
<div class='panel chart'><h3 id='chart-month-title'>每月条数</h3><div id='chart-month'></div></div><div class='panel chart'><h3>类型分布</h3><div id='chart-type'></div></div>
<div class='panel chart'><h3>对象分布</h3><div id='chart-object'></div></div><div class='panel chart'><h3 id='chart-sender-title'>发送者</h3><div id='chart-sender'></div></div></div><p id='statistics-empty' class='footnote' hidden>此类内容没有可汇总的时间、类型或对象。</p></details>
{downloads_html}{source_html}
<p id='loading' class='footnote' role='status'>正在准备本地数据…</p><noscript><p class='noscript'>启用浏览器 JavaScript 后可筛选和分页。也可展开“完整数据与导出说明”下载文件查看。</p></noscript>
"""
    return body


def _analysis_path(root, value, *, directory):
    """Validate an absolute local stage/output without following redirect links."""
    path = Path(value)
    if (not path.is_absolute() or ".." in path.parts or path == root
            or any(":" in part for part in path.parts[1:])
            or not path.is_relative_to(root) or path.resolve() != path):
        raise ValueError("分析数据和页面位置必须是当前归档内的安全绝对路径。")
    if directory:
        if not path.is_dir():
            raise ValueError("分析数据位置不是文件夹。")
    elif path.parent != root or path.suffix.lower() != ".html" or (path.exists() and not path.is_file()):
        raise ValueError("分析页面必须是归档根目录内的 HTML 文件。")
    return path


def build_analysis_page(product_root, dataset: dict, *, cancel=None, demo=False,
                        data_directory=None, output_path=None) -> dict:
    """Build an offline page from live or prepared data, without publishing data.

    Explicit paths are absolute paths inside the product. The output HTML stays
    in its root so links target the eventual ``data/`` and original records.
    """
    root = Path(product_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("归档位置不是文件夹。")
    data = _analysis_path(root, root / "data" if data_directory is None else data_directory, directory=True)
    output = _analysis_path(root, root / "analysis.html" if output_path is None else output_path, directory=False)
    database = data / "archive.sqlite"
    if database.resolve(strict=True) != database or not database.is_file():
        raise ValueError("归档分析数据库必须位于当前归档内。")
    if not isinstance(dataset, dict):
        raise TypeError("dataset 必须是字典。")
    _check_cancel(cancel)
    warnings = _warnings(dataset)
    temporary = None
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.set_progress_handler(lambda: int(_cancelled(cancel)), 10000)
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tables, source_columns = [], {}
        for name, label, query in TABLES:
            _check_cancel(cancel)
            if name in present:
                metadata, columns = _table_metadata(connection, name, label, query)
                tables.append(metadata)
                source_columns[name] = columns
        if not tables:
            raise ValueError("归档数据库没有可分析的数据表。")
        body = _body(root, dataset, tables, warnings, demo, data)
        home = _local_link(root, "index.html")
        extra = f"<a href='{html.escape(home, quote=True)}'>阅读归档</a>" if home else ""
        marker = "<!--ANALYSIS_DATA-->"
        document = page("归档分析", body, current="analysis", root=root, prefix="", nav=False,
                        header_extra=extra, extra_css=ANALYSIS_CSS, scripts=marker)
        before, after = document.split(marker, 1)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", prefix=".analysis-", suffix=".tmp", dir=root, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(before)
            stream.write("<script id='analysis-meta' type='application/json'>" + _json({"tables": tables}) + "</script>")
            for table in tables:
                _check_cancel(cancel)
                query = next(query for name, _, query in TABLES if name == table["id"])
                raw_columns = source_columns[table["id"]]
                selected = [raw_columns.index(column) for column in table["columns"]]
                links = [raw_columns.index(column) for column in ("view_path", "source_path", "local_path", "path", "file_path") if column in raw_columns]
                cursor = connection.execute(query)
                while rows := cursor.fetchmany(1000):
                    _check_cancel(cancel)
                    payload = []
                    for row in rows:
                        values = [f"[二进制 {len(row[index])} 字节]" if isinstance(row[index], bytes) else row[index] for index in selected]
                        link = next((href for index in links if (href := _local_link(root, row[index]))), "")
                        payload.append(values + [link])
                    stream.write("<script class='analysis-data' type='application/json'>" + _json({"table": table["id"], "rows": payload}) + "</script>")
            stream.write("<script>" + ANALYSIS_CORE_JS + ANALYSIS_UI_JS + "</script>" + after)
            stream.flush()
            os.fsync(stream.fileno())
        _check_cancel(cancel)
        os.replace(temporary, output)
        temporary = None
        return {"analysis_path": str(output), "html_path": str(output),
                "counts": {table["id"]: table["count"] for table in tables}, "warnings": warnings}
    except sqlite3.OperationalError:
        _check_cancel(cancel)
        raise
    finally:
        connection.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
