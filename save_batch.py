"""
rows/ 폴더의 row_*.json 파일을 합쳐 CSV로 저장.

사용법:
    python3 save_batch.py --rows-dir SESSION/rows --output SESSION/combined_judged.csv
    python3 save_batch.py --rows-dir SESSION/rows --output SESSION/combined_judged.csv --fields f1,f2,f3
    python3 save_batch.py --rows-dir SESSION/rows --output SESSION/combined_judged.csv --no-cleanup
"""
import sys, json, csv, os, glob, argparse, shutil


def main():
    parser = argparse.ArgumentParser(description="row_*.json → CSV 변환")
    parser.add_argument("--rows-dir",   required=True, help="row_*.json 파일들이 있는 폴더")
    parser.add_argument("--output",     required=True, help="출력 CSV 경로")
    parser.add_argument("--fields",     default="",    help="컬럼 순서 (쉼표 구분). 미지정 시 첫 row 기준")
    parser.add_argument("--no-cleanup", action="store_true", help="rows/ 폴더 삭제 안 함")
    args = parser.parse_args()

    row_files = sorted(glob.glob(os.path.join(args.rows_dir, "row_*.json")))
    if not row_files:
        print(f"⚠️  row_*.json 파일 없음: {args.rows_dir}")
        return

    rows = []
    for path in row_files:
        try:
            with open(path, encoding="utf-8") as f:
                rows.append(json.load(f))
        except Exception as e:
            print(f"⚠️  skip {os.path.basename(path)}: {e}")

    if not rows:
        print("⚠️  유효한 데이터 없음")
        return

    fieldnames = [f.strip() for f in args.fields.split(",")] if args.fields.strip() else list(rows[0].keys())

    def sort_key(r):
        v = r.get("sort", "")
        try:
            return (0, int(v))
        except (ValueError, TypeError):
            return (1, str(v))

    rows.sort(key=sort_key)

    with open(args.output, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    print(f"✅ {len(rows)}건 → {args.output}")

    if not args.no_cleanup:
        shutil.rmtree(args.rows_dir)
        print(f"🗑️  {args.rows_dir} 삭제 완료")


if __name__ == "__main__":
    main()
