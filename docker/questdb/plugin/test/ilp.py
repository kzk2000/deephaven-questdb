import socket, time, sys, random
# usage: ilp.py rows dup_fraction
rows=int(sys.argv[1]); dupf=float(sys.argv[2])
s=socket.create_connection(("localhost",9009))
sent=[]; buf=[]; t0=time.time(); n=0; dups=0
syms=["BTC-USD","ETH-USD","SOL-USD","AVAX-USD"]
for i in range(rows):
    if sent and random.random()<dupf:
        line=random.choice(sent); dups+=1      # exact re-send of an earlier row
    else:
        ts=time.time_ns()
        line=f"bench,sym={syms[i%4]} id={i}i,px={100+i%97}.5 {ts}\n"
        if len(sent)<50000: sent.append(line)
        else: sent[random.randrange(50000)]=line
    buf.append(line)
    if len(buf)>=2000:
        s.sendall("".join(buf).encode()); buf=[]
        time.sleep(0.0005)
if buf: s.sendall("".join(buf).encode())
s.close()
print(f"sent={rows} unique={rows-dups} exact_dups={dups} in {time.time()-t0:.1f}s")
