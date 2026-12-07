import csv
import json
from pathlib import Path


def safe_cell(value):
    text = str(value if value is not None else "")
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r")) else text


def export_json(report, path):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)


def export_csv(report, path):
    with Path(path).open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["状态", "模组 GUID", "名称", "来源卡片", "引用位置", "属性", "槽位", "候选文件", "说明"])
        for r in report["results"]:
            writer.writerow([safe_cell(v) for v in [r["status_zh"], r["guid"], r.get("name", ""),
                            r["source_path"], r["label"] + "/" + r["source_key"], r.get("property"),
                            r.get("slot"), " | ".join(m["path"] for m in r["candidates"]), r["reason"]]])
