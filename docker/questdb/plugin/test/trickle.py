import urllib.request, urllib.parse, time, sys
n=int(sys.argv[1]); rate=float(sys.argv[2])
for i in range(n):
    ts=time.time_ns()//1000
    q=f"insert into bench (ts,sym,id,px) values ({ts}::timestamp,'LAT',{10_000_000+i},1.0)"
    urllib.request.urlopen("http://localhost:9000/exec?query="+urllib.parse.quote(q), timeout=5).read()
    time.sleep(1.0/rate)
print("done")
