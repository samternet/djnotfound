"""Makes 6 dance songs (drums, build, drop, break, drop, outro) in the folder given, for smoke.sh."""
import os
import subprocess
import sys

import numpy as np

sr=44100
def track(bpm,root,seed):
    r=np.random.default_rng(seed); b=60/bpm; n=int(b*sr); bars=80; tot=np.zeros(n*4*bars+sr)
    t=np.arange(n)/sr
    kick=np.sin(2*np.pi*(50*t+30*(1-np.exp(-t*30))/3))*np.exp(-t*9)*.9
    hat=r.normal(size=n//2)*np.exp(-np.arange(n//2)/sr*60)*.18; clap=r.normal(size=n)*np.exp(-t*25)*.25
    ch=[0,-4,3,-2]
    for bar in range(bars):
        f=root*2**(ch[bar//2%4]/12)
        drums=not(40<=bar<48); drop=16<=bar<40 or 48<=bar<64
        for k in range(4):
            i=(bar*4+k)*n
            if drums: tot[i:i+n]+=kick
            if drums and k%2: tot[i:i+n]+=clap
            tot[i+n//2:i+n//2+len(hat)]+=hat*(1 if drums else .4)
            if drop:
                tot[i+n//2:i+n]+=.35*np.sign(np.sin(2*np.pi*f*t[:n-n//2]))*np.exp(-t[:n-n//2]*4)
            if bar>=8 and bar<72:
                m=sum(np.sin(2*np.pi*f*4*x*t) for x in(1,1.1892,1.4983))*.07*(1.4 if drop else .8); tot[i:i+n]+=m*np.minimum(1,(n-np.arange(n))/400)
    return (np.clip(tot/1.6,-1,1)*30000).astype('<i2')
fm=["mp3","flac","opus","m4a"]
for k in range(6):
    x=track([122,124,125,126,123,128][k%6],[43.65,49,55,41.2][k%4],k)
    ext=fm[k%4]; d=f"{sys.argv[1]}/Artist {k%5}"; os.makedirs(d,exist_ok=True)
    subprocess.run(["ffmpeg","-y","-loglevel","error","-f","s16le","-ar","44100","-ac","1","-i","-","-ac","2","-metadata",f"title=Song {k}","-metadata",f"artist=Artist {k%5}","-metadata","genre="+("House" if k%3 else "Techno"),f"{d}/Song {k}.{ext}"],input=x.tobytes(),check=True)
