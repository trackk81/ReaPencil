#pragma once
#include "live_packet.h"
#include <map>
#include <d3d12.h>
#include <dxgi1_6.h>
#include <d3dcompiler.h>
#include <wrl/client.h>
namespace live {
using Microsoft::WRL::ComPtr;
inline void check(HRESULT hr){
    if(FAILED(hr))throw std::runtime_error("DX12 display error "+std::to_string(hr));
}
#include "live_ink.h"
#include "live_outline.h"
}
