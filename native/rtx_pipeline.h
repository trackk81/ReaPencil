#pragma once
#include <windows.h>
#include <bcrypt.h>
#include <d3d12.h>
#include <dxgi1_6.h>
#include <wrl/client.h>
#include <array>
#include <filesystem>
#include <fstream>
#include <future>
#include <string>
#include <vector>
#include "rtx_program.h"
#pragma comment(lib,"bcrypt.lib")

namespace reatoon_rtx {
namespace pipeline {
using Microsoft::WRL::ComPtr;
using Bytes = std::vector<uint8_t>;
using Hash = std::array<uint8_t,32>;
using Path = std::filesystem::path;
inline Hash digest(const void* data,size_t n) {
    Hash value{};
    if(n>ULONG_MAX || BCryptHash(BCRYPT_SHA256_ALG_HANDLE,nullptr,0,
          (PUCHAR)data,ULONG(n),value.data(),ULONG(value.size()))<0)
        throw std::runtime_error("PSO hash unavailable");
    return value;
}
struct Cache {
    Path dir;
    std::string prefix;
    static constexpr size_t limit=128ull*1024*1024;
    static std::string hex(const Hash& hash) {
        static constexpr char digits[]="0123456789abcdef";
        std::string result;
        for(auto x:hash){result+=digits[x>>4];result+=digits[x&15];}
        return result;
    }
    void init(IDXGIAdapter1* adapter, ID3DBlob* root) noexcept {
        dir.clear();
        try {
            wchar_t home[32768]{};
            DWORD n=GetEnvironmentVariableW(L"LOCALAPPDATA",home,DWORD(std::size(home)));
            if(!n || n>=std::size(home) || !adapter)return;
            DXGI_ADAPTER_DESC1 ad{};
            LARGE_INTEGER version{};
            if(FAILED(adapter->GetDesc1(&ad)) ||
               FAILED(adapter->CheckInterfaceSupport(__uuidof(IDXGIDevice),&version)))return;
            prefix=std::to_string(ad.VendorId)+"-"+std::to_string(ad.DeviceId)+"-"+
                std::to_string(ad.SubSysId)+"-"+std::to_string(ad.Revision)+"-"+
                std::to_string(version.QuadPart)+"-"+hex(digest(root->GetBufferPointer(),root->GetBufferSize()));
            auto folder=Path(home)/L"ReaPencil"/L"DX12"/L"v1";
            std::filesystem::create_directories(folder);
            dir=folder;
        } catch(...) { dir.clear(); }
    }
    Path file(const Bytes& dxil,const char* name) const noexcept {
        if(dir.empty())return {};
        try {
            auto key=prefix+hex(digest(dxil.data(),dxil.size()));
            return dir/(std::string(name)+"-"+hex(digest(key.data(),key.size()))+".pso");
        } catch(...) {return {};}
    }
    static Bytes read(const Path& path) noexcept {
        if(path.empty())return {};
        try {
            std::ifstream in(path,std::ios::binary|std::ios::ate);
            auto size=std::streamoff(in.tellg());
            if(size<=std::streamoff(sizeof(Hash))||size>std::streamoff(limit+sizeof(Hash)))return {};
            in.seekg(0);Hash stored{};
            Bytes blob(size_t(size)-sizeof(Hash));
            if(in.read((char*)stored.data(),sizeof(stored)) && in.read((char*)blob.data(),blob.size()) &&
                digest(blob.data(),blob.size())==stored)return blob;
        } catch(...) {}
        return {};
    }
    static bool store(const Path& path,ID3D12PipelineState* state) noexcept {
        if(path.empty())return false;
        Path tmp;
        try {
            ComPtr<ID3DBlob> blob;
            if(FAILED(state->GetCachedBlob(&blob))||!blob||!blob->GetBufferSize()||blob->GetBufferSize()>limit)return false;
            auto hash=digest(blob->GetBufferPointer(),blob->GetBufferSize());
            tmp=path;
            tmp+=L"."+std::to_wstring(GetCurrentProcessId())+L"."+std::to_wstring(GetCurrentThreadId())+L".tmp";
            std::ofstream out(tmp,std::ios::binary|std::ios::trunc);
            out.write((char*)hash.data(),sizeof(hash));
            out.write((char*)blob->GetBufferPointer(),blob->GetBufferSize());
            out.close();
            if(out && MoveFileExW(tmp.c_str(),path.c_str(),MOVEFILE_REPLACE_EXISTING))return true;
        } catch(...) {}
        if(!tmp.empty())DeleteFileW(tmp.c_str());
        return false;
    }
};
struct Result {
    ComPtr<ID3D12PipelineState> state;
    std::string status;
};
inline Result make(ID3D12Device* dev,ID3D12RootSignature* root,const Bytes& code,const Cache& cache,const char* name) {
    const auto path=cache.file(code,name);
    auto blob=Cache::read(path);
    Result result;
    D3D12_COMPUTE_PIPELINE_STATE_DESC desc{};
    desc.pRootSignature=root;
    desc.CS={code.data(),code.size()};
    if(!blob.empty()) {
        desc.CachedPSO={blob.data(),blob.size()};
        if(SUCCEEDED(dev->CreateComputePipelineState(&desc,IID_PPV_ARGS(&result.state)))) {
            result.status="disk-hit";return result;
        }
        desc.CachedPSO={};
        result.state.Reset();
    }
    if(SUCCEEDED(dev->CreateComputePipelineState(&desc,IID_PPV_ARGS(&result.state))))
        result.status=Cache::store(path,result.state.Get())?"stored":"uncached";
    return result;
}
} // namespace pipeline
} // namespace reatoon_rtx
