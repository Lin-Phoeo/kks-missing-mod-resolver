import argparse
import json

from .exporting import export_csv, export_json
from .service import scan


def main():
    parser = argparse.ArgumentParser(description="KKS 中文缺失模组助手（只读检查）")
    parser.add_argument("cards", nargs="+", help="PNG 卡片或卡片目录")
    parser.add_argument("--mods", required=True, nargs="+", help="安装模组目录或 ZIPMOD 文件")
    parser.add_argument("--library", nargs="*", default=[], help="未安装的资料模组目录")
    parser.add_argument("--game", choices=["kk", "kks"], default="kks")
    parser.add_argument("--json", dest="json_path", help="另存 JSON；拒绝覆盖")
    parser.add_argument("--csv", dest="csv_path", help="另存中文 CSV；拒绝覆盖")
    args = parser.parse_args()
    try:
        report = scan(args.cards, args.mods, args.library, game=args.game)
        if args.json_path:
            export_json(report, args.json_path)
        if args.csv_path:
            export_csv(report, args.csv_path)
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"检查未完成：{exc}\n")


if __name__ == "__main__":
    main()
