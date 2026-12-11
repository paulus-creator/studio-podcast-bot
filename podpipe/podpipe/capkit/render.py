# KINETIK caption renderer: data comes from capdata.py (CAPSPEC json); fonts via CAPFONT_SERIF / CAPFONT_SANS.
import sys, math, subprocess, functools, json, tempfile
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from capdata import *
import capdata as _cd
import os
_S=_cd._S
HERE=os.path.dirname(os.path.abspath(__file__)); FD=os.path.join(HERE,'fonts')
# render scale: 1920x1080 layout * S (2 -> UHD, 1 -> HD), from the episode resolution unless CAPSCALE is set
S=int(os.environ.get('CAPSCALE') or max(1,round(_S.get('size',[3840,2160])[1]/1080)))
FPSR=str(_S.get('fps_rational') or FPS)
_SER=os.environ.get('CAPFONT_SERIF') or FD+'/InstrumentSerif-Italic.ttf'
F={'iserif_i':_SER,'gel_i':_SER,
   'inter':os.environ.get('CAPFONT_SANS') or FD+'/InterTight-VariableFont_wght.ttf',
   'anton':os.environ.get('CAPFONT_DISPLAY') or FD+'/Anton-Regular.ttf'}
ACC=os.environ.get('CAPACCENT','E0457B').lstrip('#'); MAG=tuple(int(ACC[i:i+2],16) for i in (0,2,4))+(255,); WHITE=(255,255,255,255); CREAM=(246,240,232,255)
@functools.lru_cache(None)
def font(name,size,wght=None):
    f=ImageFont.truetype(F[name],int(size))
    if wght: 
        try: f.set_variation_by_axes([wght])
        except Exception: pass
    return f
def tw(f,txt,track=0):
    if track==0: return f.getlength(txt)
    return sum(f.getlength(c) for c in txt)+track*(len(txt)-1)
@functools.lru_cache(None)
def sprite(txt,name,size,wght=None,fill=WHITE,stroke=0,stroke_fill=WHITE,track=0,shadow=0.6,outline_only=False):
    size=size*S; stroke=stroke*S; track=track*S
    f=font(name,size,wght); asc,desc=f.getmetrics()
    w=int(tw(f,txt,track))+2*stroke; h=asc+desc+2*stroke
    pad=int(size*0.35)+stroke
    W2,H2=w+2*pad,h+2*pad
    txtl=Image.new('L',(W2,H2),0); d=ImageDraw.Draw(txtl)
    def draw(dr,col,sw=0,sf=None):
        if track==0: dr.text((pad+stroke,pad+stroke),txt,font=f,fill=col,stroke_width=sw,stroke_fill=sf)
        else:
            x=pad+stroke
            for c in txt: dr.text((x,pad+stroke),c,font=f,fill=col,stroke_width=sw,stroke_fill=sf); x+=f.getlength(c)+track
    draw(d,255,stroke,255)
    img=Image.new('RGBA',(W2,H2),(0,0,0,0))
    if shadow:
        sh=txtl.filter(ImageFilter.GaussianBlur(max(2,size*0.07)))
        sh=sh.point(lambda v:int(v*shadow))
        shi=Image.new('RGBA',(W2,H2),(0,0,0,255)); shi.putalpha(sh)
        img.alpha_composite(shi,(0,int(size*0.03)))
    layer=Image.new('RGBA',(W2,H2),(0,0,0,0)); dl=ImageDraw.Draw(layer)
    if outline_only:
        # stroke ring only: draw stroked text then punch out the fill
        draw(dl,stroke_fill,stroke,stroke_fill)
        hole=Image.new('L',(W2,H2),0); draw(ImageDraw.Draw(hole),255)
        a=layer.getchannel('A'); a=Image.composite(Image.new('L',(W2,H2),0),a,hole); layer.putalpha(a)
    else:
        draw(dl,fill,stroke,stroke_fill)
    img.alpha_composite(layer)
    return img,pad+stroke,pad+stroke
def ink_box(name,size,txt,wght=None):
    f=font(name,size,wght); return f.getbbox(txt)  # relative to text origin
# ---------- easing
def clamp(x,a=0,b=1): return max(a,min(b,x))
def eo_cubic(x): x=clamp(x); return 1-(1-x)**3
def eo_back(x,s=1.7): x=clamp(x); x-=1; return 1+(s+1)*x**3+s*x**2
def lerp(a,b,u): return a+(b-a)*u
# ---------- item = dict(spr=(img,ox,oy), x,y (text origin), t0, kind, ink=(x0,y0,x1,y1) abs)
def place(canvas, it, scale=1.0, alpha=1.0, dy=0, crop_frac=None, anchor=None, crop_from=None):
    img,ox,oy=it['spr']
    if crop_from is not None:
        if crop_from>=1: return None
        if crop_from>0:
            x0=int((it['ink'][0]-it['x'])*S+ox+(it['ink'][2]-it['ink'][0])*S*crop_from)
            m=Image.new('L',img.size,0); ImageDraw.Draw(m).rectangle((x0,0,img.width,img.height),fill=255)
            img=img.copy(); img.putalpha(Image.composite(img.getchannel('A'),Image.new('L',img.size,0),m))
    if alpha<=0.003: return None
    if crop_frac is not None:
        w=int((it['ink'][0]-it['x'])*S+ox+(it['ink'][2]-it['ink'][0])*S*clamp(crop_frac)) if crop_frac<1 else img.width; 
        if w<=0: return None
        m=Image.new('L',img.size,0); ImageDraw.Draw(m).rectangle((0,0,w,img.height),fill=255)
        img=img.copy(); img.putalpha(Image.composite(img.getchannel('A'),Image.new('L',img.size,0),m))
    if anchor: ax,ay=anchor
    else: ax,ay=(it['ink'][0]+it['ink'][2])/2,(it['ink'][1]+it['ink'][3])/2
    if scale>1 and 'allow' in it:   # never let a punch-in overshoot grow into the head zone or off-frame
        A=it['allow']; x0,y0,x1,y1=it['ink']
        lim=[]
        if x0<ax: lim.append((ax-A[0])/(ax-x0))
        if x1>ax: lim.append((A[2]-ax)/(x1-ax))
        if y0+dy<ay: lim.append((ay-A[1])/(ay-y0-dy))
        if y1+dy>ay: lim.append((A[3]-ay)/(y1+dy-ay))
        scale=max(1.0,min([scale]+lim))
    X=it['x']*S-ox; Y=(it['y']+dy)*S-oy
    if abs(scale-1)>0.002:
        nw,nh=max(1,int(img.width*scale)),max(1,int(img.height*scale))
        img=img.resize((nw,nh),Image.LANCZOS)
        X=ax*S+(X-ax*S)*scale; Y=ay*S+(Y-ay*S)*scale
    if alpha<0.999:
        a=img.getchannel('A').point(lambda v:int(v*alpha)); img=img.copy(); img.putalpha(a)
    canvas.alpha_composite(img,(int(round(X)),int(round(Y))))
    # return ink box in canvas coords (scaled)
    x0,y0,x1,y1=it['ink']; y0+=dy;y1+=dy
    if abs(scale-1)>0.002: x0=ax+(x0-ax)*scale;x1=ax+(x1-ax)*scale;y0=ay+(y0-ay)*scale;y1=ay+(y1-ay)*scale
    return (x0,y0,x1,y1)
def mk(txt,x,y,t0,name,size,wght=None,**kw):
    spr=sprite(txt,name,size,wght,**kw)
    b=ink_box(name,size,txt,wght)
    w=tw(font(name,size,wght),txt,kw.get('track',0))
    return dict(spr=spr,x=x,y=y,t0=t0,ink=(x+b[0],y+b[1],x+max(b[2],w),y+b[3]),txt=txt)
def U(s): return s.upper().replace('ß','SS')
def J(t): return t.replace('|','')
def emph_lines(words,maxc=11):
    """words: list of display tokens of one emphasis group -> list of line strings"""
    full=' '.join(J(w) for w in words)
    if len(full)<=maxc: return [full]
    out=[]
    for w in words:
        if '|' in w and len(J(w))>maxc:
            a,b=w.split('|'); out+= [a if a.endswith('-') else a+'-', b]
        else: out.append(J(w))
    return out
# ======================================================================
# CONCEPT A  KINETIK: word-by-word, Instrument Serif Italic + Inter Tight Black caps (magenta)
def layout_A(p):
    z=zone(p['sh']); zx0,zy0,zx1,zy1=z; ZW=zx1-zx0
    NS=112; lines=[]; cur=[]; curw=0
    def flush():
        nonlocal cur,curw
        if cur: lines.append(cur); cur=[]; curw=0
    toks=p['toks']; i=0
    while i<len(toks):
        if toks[i][1]:
            grp=[]; 
            while i<len(toks) and toks[i][1]: grp.append(toks[i]); i+=1
            flush()
            for k,el in enumerate(emph_lines([g[0] for g in grp])):
                txt=U(el); size=min(250, int(190*ZW*0.98/tw(font('inter',190,900),txt)))
                lines.append([('E',txt,size,grp[min(k,len(grp)-1)][2])])
            continue
        t,_,ts=toks[i]; w=tw(font('iserif_i',NS),t+' ')
        if curw+w>ZW*0.98 and cur: flush()
        cur.append(('N',t,NS,ts)); curw+=w; i+=1
    flush()
    # vertical metrics
    items=[]; hs=[]
    for ln in lines:
        if ln[0][0]=='E': hs.append(ln[0][2]*0.80)
        else: hs.append(NS*0.95)
    total=sum(hs)+ (len(hs)-1)*14
    y=max(zy0, 470-total/2)
    for ln,h in zip(lines,hs):
        x=zx0
        for kind,t,size,ts in ln:
            if kind=='E':
                f=font('inter',size,900); asc=f.getmetrics()[0]; capH=ink_box('inter',size,t,900)
                it=mk(t,x,y-capH[1],ts,'inter',size,900,fill=MAG,track=-size*0.02); it['kind']='E'
            else:
                f=font('iserif_i',size); bb=ink_box('iserif_i',size,'Hx')
                it=mk(t,x,y+h-bb[3]+4,ts,'iserif_i',size,fill=CREAM); it['kind']='N'
                x+=tw(f,t+' ')
            items.append(it)
        y+=h+14
    return items
def anim_A(canvas,items,p,t):
    boxes=[]
    for it in items:
        u=(t-it['t0'])*FPS
        if u<0: continue
        if it['kind']=='E': sc=lerp(1.35,1.0,eo_back(u/6,2.2)); al=clamp(u/2)
        else: sc=lerp(0.85,1.0,eo_back(u/5)); al=clamp(u/3)
        dy=lerp(16,0,eo_cubic(u/5))
        out=exit_k(p,t); al*=out[0]; sc*=out[1]
        b=place(canvas,it,sc,al,dy)
        if b: boxes.append(b)
    return boxes
# ======================================================================
# CONCEPT B  STACK: Anton caps, justified stacked block; keyword magenta + underline (thumbnail DNA)
def layout_B(p):
    z=zone(p['sh']); zx0,zy0,zx1,zy1=z; BW=min(640,(zx1-zx0)*0.92)
    lines=[]; toks=p['toks']; i=0; cur=[]
    def flush():
        nonlocal cur
        if cur: lines.append(('N',U(' '.join(c[0] for c in cur)),cur[0][2])); cur=[]
    while i<len(toks):
        if toks[i][1]:
            flush(); grp=[]
            while i<len(toks) and toks[i][1]: grp.append(toks[i]); i+=1
            for k,el in enumerate(emph_lines([g[0] for g in grp])): lines.append(('E',U(el),grp[min(k,len(grp)-1)][2]))
            continue
        if cur and len(' '.join(c[0] for c in cur+[toks[i]]))>13: flush()
        cur.append(toks[i]); i+=1
    flush()
    specs=[]
    for kind,txt,ts in lines:
        w100=tw(font('anton',100),txt); size=100*BW/w100
        size=min(size, 260 if kind=='E' else 175); size=max(size,48)
        bb=ink_box('anton',int(size),txt); specs.append([kind,txt,ts,int(size),bb])
    gap=16; total=sum(s[4][3]-s[4][1] for s in specs)+gap*(len(specs)-1)+sum(22 for s in specs if s[0]=='E')
    maxH=zy1-zy0
    if total>maxH:
        k=maxH/total
        for s in specs: s[3]=int(s[3]*k); s[4]=ink_box('anton',s[3],s[1])
        total=sum(s[4][3]-s[4][1] for s in specs)+gap*(len(specs)-1)+sum(22 for s in specs if s[0]=='E')
    y=max(zy0,480-total/2); items=[]
    for kind,txt,ts,size,bb in specs:
        it=mk(txt,zx0,y-bb[1],ts,'anton',size,fill=MAG if kind=='E' else WHITE); it['kind']=kind
        items.append(it); y+=bb[3]-bb[1]
        if kind=='E':
            ul=Image.new('RGBA',(int(it['ink'][2]-it['ink'][0]),8),MAG)
            u=dict(spr=(ul,0,0),x=zx0,y=y+12,t0=ts+0.12,ink=(zx0,y+12,zx0+ul.width,y+20),kind='U'); items.append(u); y+=22
        y+=gap
    return items
def anim_B(canvas,items,p,t):
    boxes=[]
    for it in items:
        u=(t-it['t0'])*FPS
        if u<0: continue
        out=exit_k(p,t)
        if it['kind']=='U': b=place(canvas,it,1.0,out[0],crop_frac=eo_cubic(u/5))
        elif it['kind']=='E': b=place(canvas,it,lerp(1.22,1.0,eo_cubic(u/5))*out[1],clamp(u/2)*out[0])
        else: b=place(canvas,it,out[1],clamp(u/3)*out[0],dy=lerp(28,0,eo_cubic(u/4)))
        if b: boxes.append(b)
    return boxes
# ======================================================================
# CONCEPT C  EDITORIAL: serif italic (Instrument Serif) + light tracked grotesk (Inter Tight Light)
def layout_C(p):
    z=zone(p['sh']); zx0,zy0,zx1,zy1=z; ZW=(zx1-zx0)*0.95
    toks=p['toks']; groups=[]; i=0
    while i<len(toks):
        e=toks[i][1]; g=[]
        while i<len(toks) and toks[i][1]==e: g.append(toks[i]); i+=1
        groups.append((e,g))
    hasE=any(e for e,_ in groups)
    items=[]; specs=[]
    G2=[]
    for e,g in groups:
        if e:
            for k,el in enumerate(emph_lines([x[0] for x in g],13)): G2.append((e,[(el,True,g[min(k,len(g)-1)][2])]))
        else: G2.append((e,g))
    for e,g in G2:
        txt=' '.join(J(x[0]) for x in g)
        if e or not hasE:
            size=210 if e else 120
            size=int(min(size, size*ZW/tw(font('gel_i',size,500),txt)))
            specs.append(('S',txt,size,g[0][2]))
        else:
            specs.append(('K',U(txt),54,g[0][2]))
    ys=[]; y=0
    for k,txt,size,ts in specs:
        if k=='S': h=size*0.92
        else: h=54*1.0
        ys.append((y,h)); y+=h+(18 if k=='K' else 10)
    total=y; y0=max(zy0+30,470-total/2)
    # magenta rule above block
    rule=Image.new('RGBA',(90,5),MAG)
    items.append(dict(spr=(rule,0,0),x=zx0,y=y0-34,t0=p['s'],ink=(zx0,y0-34,zx0+90,y0-29),kind='R'))
    for (k,txt,size,ts),(yy,h) in zip(specs,ys):
        if k=='S':
            bb=ink_box('gel_i',size,'Hx',500)
            it=mk(txt,zx0,y0+yy-bb[1],ts,'gel_i',size,500,fill=CREAM)
        else:
            bb=ink_box('inter',size,'HX',300)
            it=mk(txt,zx0,y0+yy-bb[1],p['s'],'inter',size,300,fill=(255,255,255,235),track=size*0.16)
        it['kind']=k; items.append(it)
    return items
def anim_C(canvas,items,p,t):
    boxes=[]
    for it in items:
        u=(t-it['t0'])*FPS
        if u<0: continue
        out=exit_k(p,t,soft=True)
        if it['kind']=='R': b=place(canvas,it,1,out[0],crop_frac=eo_cubic(u/8))
        elif it['kind']=='S': b=place(canvas,it,1,clamp(u/5)*out[0],dy=lerp(22,0,eo_cubic(u/8)),crop_frac=eo_cubic(u/7)*1.05)
        else: b=place(canvas,it,1,clamp(u/6)*out[0],dy=lerp(12,0,eo_cubic(u/8)))
        if b: boxes.append(b)
    return boxes
# ======================================================================
# CONCEPT D  PUNCH: Anton outline-to-fill karaoke, very big, side zone extended to frame edge
def layout_D(p):
    z=zone(p['sh']); zx0,zy0,zx1,zy1=z
    if SIDE[p['sh']]=='right': zx1=1870
    else: zx0=50
    ZW=zx1-zx0; toks=p['toks']
    lines=[];cur=[];i=0
    while i<len(toks):
        if toks[i][1]:
            if cur: lines.append(cur); cur=[]
            g=[]
            while i<len(toks) and toks[i][1]: g.append(toks[i]); i+=1
            lines.append(g); continue
        if cur and len(' '.join(c[0] for c in cur+[toks[i]]))>10: lines.append(cur); cur=[]
        cur.append(toks[i]); i+=1
    if cur: lines.append(cur)
    items=[]
    hx0,_,hx1,hy1=head_rect(p['sh'])
    for li,ln in enumerate(lines):
        txt=U(' '.join(J(c[0]) for c in ln)); emph=ln[0][1]
        if emph:   # giant keyword across the lower part of the frame, below the speaker's chin
            bx0,bx1=80,1840; by0,by1=hy1+30,1015
            size=int(min(100*(by1-by0)/ (ink_box('anton',100,'HÖ')[3]-ink_box('anton',100,'HÖ')[1]), 100*(bx1-bx0)/tw(font('anton',100),txt)))
            bb=ink_box('anton',size,txt); lw=tw(font('anton',size),txt)
            x=(bx0+bx1)/2-lw/2; y=by1-bb[3]
        else:
            size=int(min(190, 100*ZW*0.96/tw(font('anton',100),txt)))
            bb=ink_box('anton',size,txt); lw=tw(font('anton',size),txt)
            x=zx0 if SIDE[p['sh']]=='right' else zx1-lw
            y=420-(bb[3]-bb[1])/2-bb[1]
        lt0=ln[0][2] if li>0 else p['s']
        lt1=lines[li+1][0][2] if li+1<len(lines) else 1e9
        for t_,e,ts in ln:
            T=U(J(t_)); col=MAG if e else WHITE
            o=mk(T,x,y,lt0,'anton',size,stroke=3 if size<220 else 4,stroke_fill=WHITE,outline_only=True,shadow=0.6)
            f_=mk(T,x,y,max(ts,lt0),'anton',size,fill=col,shadow=0.35)
            for q in (o,f_): q['l0']=lt0; q['l1']=lt1
            o['kind']='O'; f_['kind']='F'; o['fill_t']=max(ts,lt0); items+=[o,f_]
            x+=tw(font('anton',size),T+' ')
    return items
def anim_D(canvas,items,p,t):
    boxes=[]
    for it in items:
        if not (it['l0']<=t<it['l1']): continue
        ul=(t-it['l0'])*FPS; out=exit_k(p,t)
        sc=lerp(1.14,1.0,eo_cubic(ul/5))*out[1]
        if it['kind']=='O':
            fr=clamp((t-it['fill_t'])*FPS/4.5) if t>=it['fill_t'] else 0
            b=place(canvas,it,sc,clamp(ul/2)*out[0],crop_from=eo_cubic(fr) if fr>0 else None)
        else:
            u=(t-it['t0'])*FPS
            if u<0: continue
            b=place(canvas,it,sc*lerp(1.06,1.0,eo_cubic(u/5)),out[0],crop_frac=eo_cubic(u/4.5))
        if b: boxes.append(b)
    return boxes
# ======================================================================
def exit_k(p,t,soft=False):
    """(alpha, scale) multiplier for phrase exit. Hard cut on picture cuts; fades only for the final out."""
    if p is PH[-1]:
        u=(p['end']-t)*FPS  # frames left
        n=6
        if u<n: return (clamp(u/n), lerp(0.94,1.0,clamp(u/n)))
    return (1.0,1.0)
CON={'A':(layout_A,anim_A),'B':(layout_B,anim_B),'C':(layout_C,anim_C),'D':(layout_D,anim_D)}
PH=build()
def frame(con,t,LAY):
    can=Image.new('RGBA',(W_*S,H_*S),(0,0,0,0)); boxes=[]; sh=shot_of(t)
    if t>=OUT_END: return can,[],sh
    for p,items in LAY:
        if p['s']<=t<p['end']: boxes+=CON[con][1](can,items,p,t)
    return can,boxes,sh
def allow_for(p,it):
    hx0,hy0,hx1,hy1=head_rect(p['sh'])
    if it['ink'][1]>hy1: return (40,hy1+6,1880,1045)
    return (hx1+8,30,1885,1050) if SIDE[p['sh']]=='right' else (35,30,hx0-8,1050)
def layouts(con):
    L=[(p,CON[con][0](p)) for p in PH]
    for p,items in L:
        for it in items: it['allow']=allow_for(p,it)
    return L
def qc_boxes(boxes,sh,t,log):
    hx0,hy0,hx1,hy1=head_rect(sh)
    for b in boxes:
        if b[0]<hx1 and b[2]>hx0 and b[1]<hy1 and b[3]>hy0: log.append((round(t,2),'HEAD',sh,[int(v) for v in b]))
        if b[0]<30 or b[2]>1890 or b[1]<20 or b[3]>1060: log.append((round(t,2),'EDGE',sh,[int(v) for v in b]))
def render(con,t0,t1,outp,src='intro_hq.mp4',crf=18):
    LAY=layouts(con); log=[]
    n=int(round((t1-t0)*FPS))
    cmd=['ffmpeg','-v','error','-y','-ss',f'{t0:.3f}','-i',src,'-f','rawvideo','-pix_fmt','rgba','-s','1920x1080','-r',FPSR,'-i','-',
         '-filter_complex','[0:v][1:v]overlay=0:0:format=auto,format=yuv420p[v]','-map','[v]','-map','0:a','-t',f'{n/FPS:.3f}',
         '-c:v','libx264','-preset','medium','-crf',str(crf),'-profile:v','high','-c:a','aac','-b:a','192k','-movflags','+faststart',outp]
    pr=subprocess.Popen(cmd,stdin=subprocess.PIPE)
    for k in range(n):
        t=t0+k/FPS+1e-4; can,boxes,sh=frame(con,t,LAY); qc_boxes(boxes,sh,t,log)
        pr.stdin.write(can.tobytes())
    pr.stdin.close(); pr.wait()
    return log
def render_alpha(con,t0,t1,outp):
    LAY=layouts(con); log=[]; n=int(round((t1-t0)*FPS)); busy=[]
    cmd=['ffmpeg','-v','error','-y','-f','rawvideo','-pix_fmt','rgba','-s',f'{W_*S}x{H_*S}','-r',FPSR,'-i','-',
         '-c:v','prores_ks','-profile:v','4444','-pix_fmt','yuva444p10le','-alpha_bits','16','-vendor','apl0','-r',FPSR,'-timecode','00:00:00:00',outp]
    pr=subprocess.Popen(cmd,stdin=subprocess.PIPE)
    empty=Image.new('RGBA',(W_*S,H_*S),(0,0,0,0)).tobytes()
    for k in range(n):
        t=t0+k/FPS+1e-4; can,boxes,sh=frame(con,t,LAY); qc_boxes(boxes,sh,t,log)
        busy.append(1 if boxes else 0)
        pr.stdin.write(can.tobytes() if boxes else empty)
        if k%100==0: print('frame',k,'/',n,flush=True)
    pr.stdin.close(); pr.wait()
    print('QC issues',len(log)); [print(l) for l in log[:20]]
    last=max(i for i,b in enumerate(busy) if b)
    print('last frame with caption:',last,'of',n)
    if os.environ.get('CAPQC'):
        json.dump({'issues':log,'last_caption_frame':last,'frames':n,'busy_frames':sum(busy)},open(os.environ['CAPQC'],'w'))
def still(con,t,outp,src='intro_hq.mp4'):
    LAY=layouts(con)
    with tempfile.TemporaryDirectory() as td:
        bgp=os.path.join(td,'bg.png')
        subprocess.run(['ffmpeg','-v','error','-y','-ss',f'{t:.3f}','-i',src,'-frames:v','1',bgp],check=True)
        bg=Image.open(bgp).convert('RGBA'); bg.load()
    can,boxes,sh=frame(con,t+1e-4,LAY); log=[]; qc_boxes(boxes,sh,t,log)
    bg.alpha_composite(can); bg.convert('RGB').save(outp,quality=93); return log
if __name__=='__main__':
    con=sys.argv[1]; mode=sys.argv[2]
    if mode=='alpha': render_alpha(con,float(sys.argv[3]),float(sys.argv[4]),sys.argv[5])
    elif mode=='still': print(still(con,float(sys.argv[3]),sys.argv[4]))
    else: log=render(con,float(sys.argv[3]),float(sys.argv[4]),sys.argv[5]); print(len(log),'QC issues'); [print(l) for l in log[:30]]
