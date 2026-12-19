"""Cuts tests/fixtures/okx/venue.jsonl from the full recording: all frames but pongs and bbo-tbt, about 90 KB from
the start and 90 KB from the first unsubscribe acknowledgment (the resubscribe at 90 s).

  python3 make_venue_excerpt.py <okx/frames.jsonl> venue.jsonl 90000
"""
import json,sys
src,dst,limit=sys.argv[1],sys.argv[2],int(sys.argv[3])
lines=[l for l in open(src)]
keep=[]
for l in lines:
    t=json.loads(l)['text']
    if t=='pong' or '"bbo-tbt"' in t: continue
    keep.append((l,t))
out=[];size=0;i=0
# phase 1: from the start
for l,t in keep:
    if size+len(l)>limit: break
    out.append(l);size+=len(l);i+=1
# phase 2: from the first unsubscribe ack
j=next(k for k,(l,t) in enumerate(keep) if '"event":"unsubscribe"' in t)
size2=0
for l,t in keep[j:]:
    if size2+len(l)>limit: break
    out.append(l);size2+=len(l)
open(dst,'w').write(''.join(out));print(len(out),size+size2)
