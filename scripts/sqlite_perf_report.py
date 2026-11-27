"""Read bounded tails of existing local metrics logs, without opening a DB."""
import argparse
from pathlib import Path
import json

MARKER=b"[sqlite-performance] "
MAX_TAIL=2*1024*1024


def read_latest(path,limit):
    with path.open("rb") as f:
        f.seek(0,2)
        size=f.tell()
        f.seek(max(0,size-MAX_TAIL))
        data=f.read(MAX_TAIL)
    result=[]
    for line in data.splitlines():
        if not line.startswith(MARKER):continue
        try:r=json.loads(line[len(MARKER):])
        except (ValueError,UnicodeError):continue
        if not isinstance(r,dict) or not isinstance(r.get("scopes"),dict):continue
        result.append(r)
    return result[-limit:]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs",type=Path,nargs="+")
    parser.add_argument("--windows",type=int,default=5)
    args=parser.parse_args()
    if not 1<=args.windows<=60:parser.error("--windows must be 1..60")
    for path in args.logs:
        try:rows=read_latest(path,args.windows)
        except OSError:
            print(json.dumps({"log":path.name,"available":False}));continue
        print(json.dumps({"log":path.name,"windows":rows},ensure_ascii=False))

if __name__=="__main__":main()
