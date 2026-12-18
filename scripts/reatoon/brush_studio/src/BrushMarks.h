// Shared pressure/ink library for Brush Studio Sets, inlined before Maya compiles.
float bs_integral(float x, float duty) {
    float whole=floor(x);
    return whole*duty+min(x-whole,duty);
}
float bs_line(float x, float y, float angle, float size, float wobble, float salt) {
    float ca=cos(angle), sa=sin(angle);
    float s=ca*x+sa*y;
    float t=ca*y-sa*x;
    // Index strokes without differentiating a sawtooth across a cell boundary.
    float row=floor(t+.5);
    float r=cellnoise(row,salt);
    float bend=noise("uperlin",s*.29,row+salt);
    float chatter=noise("uperlin",s*1.57,row+salt+100.);
    float phase=t+wobble*((r-.5)*.28+(bend-.5)*.42+(chatter-.5)*.16);
    float pressure=noise("uperlin",s*.75+31.,row+salt);
    float grain=noise("uperlin",point(s*3.7,t*4.9,salt));
    float duty=clamp(size*(1.+wobble*(.42*(r-.5)+1.26*(pressure-.5)+.58*(grain-.5))),0.,.72);
    float width=max(.045,abs(Dx(t))+abs(Dy(t)));
    float integral=bs_integral(phase+.5*(duty+width),duty)-bs_integral(phase+.5*(duty-width),duty);
    float ink=clamp(integral/width,0.,1.);
    ink=mix(ink,size,smoothstep(.55,1.65,width));
    return ink*clamp(1.-wobble*(.72*smoothstep(.61,.87,pressure)+.16*(1.-grain)),0.,1.);
}

float bh_disc(float x, float y, float radius, float footprint)
{
    // Keep tiny printed dots energy conserving as the lattice falls below a pixel.
    float r = max(radius,0.);
    float w = max(.0001,.58*footprint);
    float spot = 1.-smoothstep(r-w,r+w,hypot(x-floor(x+.5),y-floor(y+.5)));
    spot *= min(1.,r*r/(w*w));
    return mix(spot,M_PI*r*r,smoothstep(.38,1.05,footprint));
}


float bs_stamp(int kind, float x, float y, float radius, float fw)
{
    float r=clamp(radius,0.,.49);
    if(r<.0001) return 0.;
    if(kind==0) return bh_disc(x,y,r,fw);
    float a=abs(x-floor(x+.5)), b=abs(y-floor(y+.5));
    float dist=max(a,b), avg=4.*r*r;
    float aa=max(.0002,.56*fw);
    if(kind==3) {
        dist=(a+b)*.78;
        avg=3.28*r*r;
    } else if(kind==5) {
        // Deliberate four-point star stamp, separate from the specular overlay.
        float tip=min(.48,1.38*r);
        dist=(a+b+10.*a*b)*r/tip;
        aa*=max(1.,(.86+5.*(a+b))*r/tip);
        avg=4.*((tip+.1)*log(1.+10.*tip)-tip)/10.;
    } else if(kind==6) {
        // Broken ink dashes, stagger alternate rows and taper both ends.
        float row=floor(y+.5);
        float s=x*.50+.5*mod(row,2.);
        float cell=floor(s+.5);
        float k=cellnoise(cell,row+81.);
        a=abs(s-cell+.12*(k-.5));
        b=abs(y-row+.16*(k-.5)+.105*(s-cell));
        float tip=1.-smoothstep(.16,.435,a);
        float line=r*tip*(.4+.25*k);
        float stroke=(1.-smoothstep(line-aa,line+aa,b))*smoothstep(0.,aa,line);
        return mix(stroke,.62*r,smoothstep(.45,1.,fw));
    }
    float ink=(1.-smoothstep(r-aa,r+aa,dist))*min(1.,r*r/(aa*aa));
    return mix(ink,avg,smoothstep(.38,1.05,fw));
}
