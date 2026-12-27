// Compact queues are consumed with ExecuteIndirect. Keep dispatch
// arguments separate from the live UAV so each resource has one state.
cbuffer WaveCB : register(b1) {uint queueId,mode,bank,valid;};
RWStructuredBuffer<uint> queues : register(u15);
RWByteAddressBuffer args : register(u17);
[numthreads(1,1,1)]
void Schedule() {
    uint n=queues[queueId];
    uint groups=(n+63)/64;
    args.Store3(0,uint3(min(groups,65535u),max(1u,(groups+65534u)/65535u),1));
    if(queueId<2){
        queues[1-queueId]=0;
        [unroll] for(uint j=2;j<=6;j++)queues[j]=0;
    }
    if(queueId==3){
        queues[7]+=n;
        queues[6]=0; // Sky visibility probes finished before Volume.
    }
    if(queueId==5)queues[8]+=n;
    if(queueId==6)queues[9]+=n;
}
