import argparse
import json
from pathlib import Path

from .store import connect, replay, run

ROOT=Path(__file__).resolve().parents[1]

def fixture(db,subsystem,path):
    events=json.loads(Path(path).read_text(encoding='utf-8'))
    return [run(db,event.get('subsystem',subsystem),event) for event in events]

def main():
    parser=argparse.ArgumentParser(description='Offline east-west capacity and liability court')
    parser.add_argument('subsystem',choices=('capacity','contract','congestion','shared','demo','replay'))
    parser.add_argument('--db',required=True)
    parser.add_argument('--fixture')
    args=parser.parse_args()
    if args.subsystem=='replay':
        print(json.dumps(replay(args.db),ensure_ascii=False));return
    db=connect(args.db)
    if args.subsystem=='demo':
        output=[]
        for kind in ('normal','failure'):
            for sub in ('capacity','contract','congestion'):
                output.extend(fixture(db,sub,ROOT/'fixtures'/f'{sub}-{kind}.json'))
        db.close()
        print(json.dumps({'decisions':output,'replay':replay(args.db)},ensure_ascii=False))
    elif args.fixture:
        output=fixture(db,args.subsystem,args.fixture)
        db.close()
        print(json.dumps(output,ensure_ascii=False))
    else:
        parser.error('--fixture is required for a subsystem')

if __name__=='__main__':main()
