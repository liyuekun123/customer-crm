#!/usr/bin/env python3
"""Per-image multimodal transcription to LOCAL staging, never to CRM.

Usage: python3 customer-crm/scripts/exhibition_card_vision_batch.py
              [--start 2056] [--limit 8] [--workers 2]

Writes individual JSON results, a resumable attempt log, and image previews.
All results remain unverified pending source attribution/deduplication.
"""
from __future__ import annotations

import argparse
import concurrent.futures as fut
import datetime as dt
import json
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "展会联系人"
REPORT = ROOT / "customer-crm/reports/exhibition_card_import_20261113"
PREVIEWS = REPORT / "vision_previews"
RESULTS = REPORT / "vision_json"
SCHEMA = ROOT / "customer-crm/scripts/exhibition_card_vision_schema.json"
CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
MODEL = "gpt-6.1-sol"
ISOLATED = Path("/tmp/lanjing_exhibition_vision_only")


def get_ocr():
    path = REPORT / "ocr_raw.jsonl"
    return {r["image"]:r for r in (json.loads(s) for s in path.read_text().splitlines())}


def prompt_for(name, data):
    entries=sorted(data.get("lines", []), key=lambda x:(-x["y"], x["x"]))
    hints="\n".join(f"({r['x']:.2f},{r['y']:.2f}) {r['text']}" for r in entries)
    return (
        f"只分析随附的历史展会照片 {name}；图片为同名 HEIC 的 JPG 转换预览。"
        "这项工作是数据誊录，不是寻客或销售。图片可能包含多个独立公司、多个联系人、中文手写记录，"
        "或者一页有几十家企业的表格，也可能只是产品参考表。"
        "请逐个视觉分区确认：每个公司的独立记录、每个对应联系人以及所有与该企业有关的原始备注。"
        "如果是企业清单，每家公司占单独 records 项，不能把多家合并；只含产品参考或无法对应公司的备注"
        "放到 unassigned_notes，不要伪造企业。可能包含已在以前照片出现的公司，仍保留其本照片记录供去重。"
        "有真实文字才抄录，照片/文字识别不清的字符绝不能按常识补写，疑点写在 issues。"
        "名片上的原始公司名和人名优先于OCR提示。不要把过去接触等同于澜晶现有客户关系。"
        "微信、WhatsApp 必须有直接标识，否则保持为空。公司网址未印出则空。"
        "company_notes 包括手写采购兴趣/型号/数量/背景/联系策略原文，能看清多少保留多少；"
        "不确定归属时放 unassigned_notes。position 描述在照片上相对位置，例如 upper-left、center-right、"
        "table row 7。不得访问网络、不得执行代码或写 CRM、不得发送任何内容。"
        "只返回符合JSON Schema的 JSON，image 字段必须为原始HEIC文件名。"
        "\n以下是 macOS Vision 自动识字的辅助信息，包含误字/漏字，请与图片交叉核对并按原图分组，"
        "不要直接把识别文本当作可靠原文：\n" + hints[:19000]
    )


def process(path, record, effort):
    start=time.monotonic()
    image_name=path.name
    out=RESULTS/(path.stem+".json")
    if out.exists():
        try:
            data=json.loads(out.read_text(encoding="utf-8"))
            if data.get("image")==image_name and isinstance(data.get("records"),list):
                return {"image":image_name,"status":"previously_completed","records":len(data["records"])}
        except Exception:
            pass
    preview=PREVIEWS/(path.stem+".jpg")
    if not preview.exists():
        convert=subprocess.run(
            ["sips","-s","format","jpeg","-s","formatOptions","83","-Z","2200",
             str(path),"--out",str(preview)],
            capture_output=True,text=True,timeout=120)
        if convert.returncode:
            return {"image":image_name,"status":"conversion_failed","error":convert.stderr[-300:]}
    cmd=[str(CODEX),"exec","--skip-git-repo-check","--ephemeral","-C",str(ISOLATED),
         "-s","read-only","-m",MODEL,
         "-c",'model_reasoning_effort="'+effort+'"',
         "--output-schema",str(SCHEMA),"-o",str(out),"-i",str(preview)]
    try:
        p=subprocess.run(cmd,input=prompt_for(image_name,record),text=True,
                         capture_output=True,timeout=500,cwd=ISOLATED)
        if p.returncode:
            return {"image":image_name,"status":"model_failed",
                    "error":re.sub(r"(?s).*(ERROR|Error|error)",r"\1",p.stderr[-500:])[-250:],
                    "elapsed_s":round(time.monotonic()-start,1)}
        data=json.loads(out.read_text(encoding="utf-8"))
        if data.get("image")!=image_name or not isinstance(data.get("records"),list):
            return {"image":image_name,"status":"invalid_result","elapsed_s":round(time.monotonic()-start,1)}
        tokens=re.search(r"tokens used\s*\n([\d,]+)",p.stderr)
        return {"image":image_name,"status":"vision_extracted","records":len(data["records"]),
                "unassigned_notes":len(data.get("unassigned_notes",[])),
                "tokens":int(tokens.group(1).replace(",","")) if tokens else None,
                "elapsed_s":round(time.monotonic()-start,1)}
    except Exception as exc:
        return {"image":image_name,"status":"process_error",
                "error":str(exc)[:300],"elapsed_s":round(time.monotonic()-start,1)}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--start",type=int,default=2056)
    p.add_argument("--limit",type=int,default=8)
    p.add_argument("--workers",type=int,default=2)
    p.add_argument("--effort",choices=("low","medium"),default="low")
    args=p.parse_args()
    PREVIEWS.mkdir(parents=True,exist_ok=True)
    RESULTS.mkdir(parents=True,exist_ok=True)
    ISOLATED.mkdir(parents=True,exist_ok=True)
    ocr=get_ocr()
    images=sorted([x for x in SOURCE.glob("*.HEIC")
                   if int(re.search(r"\d+",x.stem).group())>=args.start],
                  key=lambda x:int(re.search(r"\d+",x.stem).group()))[:args.limit]
    with fut.ThreadPoolExecutor(max_workers=min(max(args.workers,1),4)) as pool:
        jobs={pool.submit(process,x,ocr[x.name],args.effort):x for x in images}
        for job in fut.as_completed(jobs):
            result=job.result()
            result["logged_at"]=dt.datetime.now(dt.timezone.utc).isoformat()
            with (REPORT/"vision_attempts.jsonl").open("a",encoding="utf-8") as f:
                f.write(json.dumps(result,ensure_ascii=False)+"\n")
            print(json.dumps(result,ensure_ascii=False),flush=True)


if __name__=="__main__":
    main()
