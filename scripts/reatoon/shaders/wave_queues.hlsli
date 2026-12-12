// Queues 0/1 alternate between path iterations. 2 feeds Light and Scatter,
// 3 integrates media, 4 shades surfaces, 5 walks SSS and 6 traces shadows.
// Header words 7..9 count volume, SSS and shadow work across the frame.
RWStructuredBuffer<uint> queues : register(u15);
uint queueBase(uint q) { return 10+q*gWidth*gHeight; }
void enqueue(uint q,uint id) {
    uint base=0;
    uint count=WaveActiveCountBits(true);
    if(WaveIsFirstLane()) InterlockedAdd(queues[q],count,base);
    queues[queueBase(q)+WaveReadLaneFirst(base)+WavePrefixCountBits(true)]=id;
}

// At most eight analytic samples (four doubled mesh lights, eight single
// lights, or top four plus two reservoirs with one doubled) and one sky.
// Slots are planar so adjacent pixels write adjacent addresses.
static const uint SHADOW_SLOTS=9;
struct ShadowWork {
    float3 direction;
    float distance;
    float3 diffuse;
    float density;
    float3 specular;
};
RWStructuredBuffer<ShadowWork> shadows : register(u18);
static uint shadowPixel=0;
static uint shadowCount=0;
uint shadowSlot(uint id,uint slot) {return id+slot*gWidth*gHeight;}
void emitShadow(float3 dir,float dist,float density,float3 d,float3 s) {
    uint slot=shadowSlot(shadowPixel,shadowCount++);
    ShadowWork w;
    w.direction=dir;
    w.distance=dist;
    w.diffuse=d;
    w.density=density;
    w.specular=s;
    shadows[slot]=w;
    if(density>0)enqueue(6,slot);
}
