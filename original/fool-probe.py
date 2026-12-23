"""Draft 06. Python reference experiment, ASCII subset only. Run with Python 3."""
import ast
import re
import random

SOURCE = 'fn f(x:u32)->u32{return 1+x*2}'
def classify(c):
    if c in ' \t\r\n': return 0
    if 'a' <= c <= 'z' or 'A' <= c <= 'Z' or c == '_': return 1
    if '0' <= c <= '9': return 2
    if c in '(){}:+*': return 3
    return 4

def token(s,i):
    k=classify(s[i])
    if k==0 or (i and s[i-1:i+1]=='->'): return None
    if k in (1,2):
        if i and classify(s[i-1]) in (1,2): return None
        j=i+1
        while j<len(s) and classify(s[j]) in (1,2):
            if k==2 and classify(s[j])==1: k=4
            j+=1
        return k,i,j
    if s[i:i+2]=='->': return 3,i,i+2
    return k,i,i+1

def lex(s,order):
    # Sorting models placement by source position, independent of scheduling.
    return sorted((t for i in order if (t:=token(s,i))),key=lambda t:t[1])

def check(s):
    depth=0
    need=True
    for c in s:
        if need and c=='(': depth+=1
        elif need and c in 'xyz': need=False
        elif not need and c in '+*': need=True
        elif not need and c==')' and depth: depth-=1
        else: return False
    return not need and depth==0

def parent(s,i):
    # Smaller keys bind later. Rightmost equal operator is the parent.
    best=None
    for step in (-1,1):
        depth=0
        for j in range(i+step,len(s) if step==1 else -1,step):
            c=s[j]
            if c=='(': depth+=step
            elif c==')': depth-=step
            elif c in '+*':
                key=(depth,c=='*',-j)
                if key<(0,s[i]=='*',-i) or s[i] in 'xyz':
                    if best is None or key>best: best=key
                    break
    return None if best is None else -best[2]

def oracle(s):
    tree=ast.parse(s,mode='eval')
    edges={}
    def visit(n,p):
        if isinstance(n,ast.Name): edges[n.col_offset]=p
        else:
            j=next(j for j in range(n.left.end_col_offset,n.right.col_offset) if s[j] in '+*')
            edges[j]=p
            visit(n.left,j)
            visit(n.right,j)
    visit(tree.body,None)
    return edges

if __name__=='__main__':
    rng=random.Random(42)
    expected=[(1 if w[0].isalpha() else 2 if w.isdigit() else 3,m.start(),m.end())
              for m in re.finditer(r'[a-z]+[0-9]*|[0-9]+|->|[^\s]',SOURCE) for w in [m.group()]]
    for _ in range(100):
        order=list(range(len(SOURCE)))
        rng.shuffle(order)
        assert lex(SOURCE,order)==expected
    def expr(d):
        if not d or rng.random()<.25: return rng.choice('xyz')
        t=expr(d-1)+rng.choice('+*')+expr(d-1)
        return '('+t+')' if rng.random()<.5 else t
    for _ in range(3000):
        s=expr(6)
        assert check(s) and {i:parent(s,i) for i,c in enumerate(s) if c not in '()'}==oracle(s),s
    for s in ('','x+','()','x(y)','x**y','(x','x)','xy'):
        assert not check(s)
    for d in (16,256,4096):
        s='('*d+'x'+')'*d+'+y'
        assert check(s) and parent(s,d)==2*d+1
    print('PASS tokens',expected,'orders 100 expressions 3000 invalid 8 deep 3')

# E02. Each tree level can run independently across its indices.
def scan(s):
    n=1<<(len(s)-1).bit_length()
    a=[0]*(2*n)
    for i,c in enumerate(s):
        a[n+i]=(c=='(')-(c==')')
    for i in range(n-1,0,-1):
        a[i]=a[2*i]+a[2*i+1]
    a[1]=0
    for i in range(1,n):
        a[2*i],a[2*i+1]=a[i],a[i]+a[2*i]
    return a[n:]

def index_tree(keys):
    n=len(keys)
    t=[(n+2,0,0)]*n+keys
    for i in range(n-1,0,-1):
        t[i]=min(t[2*i],t[2*i+1])
    return t

def nearest(t,i,side,key,stats):
    n=len(t)//2
    p=n+i
    # Skip a whole sibling interval when its minimum rules out a match.
    while p>1:
        if p%2==side:
            stats[0]+=1
            if t[p^1]<key:
                p^=1
                while p<n:
                    p=2*p+side
                    stats[0]+=1
                    if t[p]>=key: p^=1
                return p-n
        p//=2
    return None

def indexed(s):
    d=scan(s)
    n=len(d)
    keys=[(n+1,0,0)]*n
    close=keys.copy()
    for i,c in enumerate(s):
        if c in '+*': keys[i]=(d[i],int(c=='*'),-i)
        if c==')': close[i]=(d[i]-1,0,0)
    t=index_tree(keys)
    u=index_tree(close)
    edges,pairs={},{}
    q,b=[0],[0]
    for i,c in enumerate(s):
        if c=='(':
            pairs[i]=nearest(u,i,0,(d[i]+1,0,0),b)
        elif c!=')':
            hits=[nearest(t,i,k,keys[i],q) for k in (0,1)]
            edges[i]=max((j for j in hits if j is not None),key=keys.__getitem__,default=None)
    return edges,pairs,q[0],b[0]

class Counted(str):
    def __getitem__(self,k):
        self.reads+=1
        return super().__getitem__(k)

def compare(s,baseline=False):
    edges,pairs,q,b=indexed(s)
    stack=[]
    for i,c in enumerate(s):
        if c=='(': stack.append(i)
        if c==')': assert pairs[stack.pop()]==i
    assert not stack
    if baseline:
        z=Counted(s)
        z.reads=0
        assert edges=={i:parent(z,i) for i in edges}
        print(len(s),z.reads,q,b)
    else:
        assert edges==oracle(s)

if __name__=='__main__':
    rng.seed(123)
    for _ in range(3000): compare(expr(6))
    for n in (32,128,512,1024):
        compare('x+('*n+'y'+')'*n,True)
    compare('x+'*1024+'y',True)
    compare('('*4096+'x'+')'*4096+'+y',True)
    print('PASS E02')

# E03. One shared preprocessing path, with configurable leaf blocks.
def parents(s,width):
    depth=scan(s)
    n=len(depth)
    limit=(n+2,0,0)
    keys=[limit]*n
    for i,c in enumerate(s):
        if c in '+*': keys[i]=(depth[i],int(c=='*'),-i)
        if c in 'xyz': keys[i]=(n+1,0,i)
    b=min(width,n)
    q=[0]
    if b<n:
        tree=index_tree([min(keys[i:i+b]) for i in range(0,n,b)])
        q[0]=n-1
    result={}
    for side in (0,1):
        for start in range(0,n,b):
            stack=[]
            interval=range(start,start+b)
            for i in (interval if side else reversed(interval)):
                if keys[i]==limit: continue
                while stack:
                    q[0]+=1
                    if keys[stack[-1]]<keys[i]: break
                    stack.pop()
                j=stack[-1] if stack else None
                if j is None and b<n:
                    hit=nearest(tree,start//b,side,keys[i],q)
                    if hit is not None:
                        span=range(hit*b,hit*b+b)
                        for k in (reversed(span) if side else span):
                            q[0]+=1
                            if keys[k]<keys[i]:
                                j=k
                                break
                old=result.get(i)
                if old is not None and j is not None: q[0]+=1
                if old is None or (j is not None and keys[j]>keys[old]):
                    result[i]=j
                stack.append(i)
    return result,q[0]

if __name__=='__main__':
    import time,tracemalloc,statistics,gc
    rng.seed(777)
    for _ in range(3000):
        s=expr(6)
        expected=oracle(s)
        for w in (1,8,1<<30):
            assert parents(s,w)[0]==expected
    print('PASS E03 3000 x 3')
    for name,s in [('flat','x+'*2048+'y'),('right','x+('*1024+'y'+')'*1024),
                   ('deep','('*2047+'x'+')'*2047+'+y')]:
        expected=indexed(s)[0]
        for w in (1,8,1<<30):
            gc.collect()
            tracemalloc.start()
            out,count=parents(s,w)
            peak=tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            assert out==expected
            times=[]
            for _ in range(7):
                start=time.perf_counter_ns()
                parents(s,w)
                times.append((time.perf_counter_ns()-start)/1e6)
            print(name,len(s),w,count,round(peak/1024),round(statistics.median(times),2))
