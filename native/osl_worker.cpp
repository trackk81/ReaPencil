// Evaluate an isolated, compiled OSL graph with the user's local Arnold SDK.
// No Maya scene, scripts, plug-in path or render settings are imported here.
// One private working directory, one request, one float RGB response.
#include <ai.h>
#include <windows.h>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
void check(bool ok, const char* what) {
    if (!ok) throw std::runtime_error(what);
}
struct Input {
    std::ifstream f{"request.bin", std::ios::binary};
    template<class T> T read() {
        T v{};
        check(bool(f.read(reinterpret_cast<char*>(&v), sizeof v)), "Incomplete request");
        return v;
    }
    uint32_t count(uint32_t max) {
        auto n = read<uint32_t>();
        check(n <= max, "Request exceeds limit");
        return n;
    }
    std::string str() {
        std::string s(count(65536), '\0');
        check(bool(f.read(s.data(), s.size())), "Incomplete string");
        check(s.find('\0') == std::string::npos, "Invalid string");
        return s;
    }
    std::string param() {
        auto s = str();
        check(!s.empty() && s.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_") ==
              std::string::npos, "Invalid OSL parameter");
        return "param_" + s;
    }
};

struct Session {
    AtUniverse* u = nullptr;
    AtRenderSession* rs = nullptr;
    AtShaderGlobals* sg = nullptr;
    bool running = false;
    Session() {
        AiBegin(AI_SESSION_INTERACTIVE);
        AiMsgSetConsoleFlags(nullptr, AI_LOG_ERRORS | AI_LOG_WARNINGS);
        u = AiUniverse();
        rs = AiRenderSession(u, AI_SESSION_INTERACTIVE);
        AiMsgSetConsoleFlags(u, AI_LOG_ERRORS | AI_LOG_WARNINGS);
    }
    ~Session() {
        if (sg) AiShaderGlobalsDestroy(sg);
        if (running) AiRenderEnd(rs);
        if (rs) AiRenderSessionDestroy(rs);
        if (u) AiUniverseDestroy(u);
        AiEnd();
    }
    AtNode* node(const char* type, const std::string& name) {
        auto n = AiNode(u, AtString(type), AtString(name.c_str()));
        check(n != nullptr, "Arnold node unavailable");
        return n;
    }
};

void run() {
    Input in;
    check(in.read<uint32_t>() == 0x314f5052, "Invalid OSL request");
    const auto width = in.count(2048), height = in.count(2048);
    const auto numNodes = in.count(64);
    check(width && height && numNodes, "Empty graph");
    Session s;
    auto options = AiUniverseGetOptions(s.u);
    AiNodeSetPtr(options, AtString("camera"), s.node("persp_camera", "cam"));
    AiNodeSetInt(options, AtString("threads"), 2);
    const auto textureDir = in.str();
    if (!textureDir.empty())
        AiNodeSetStr(options, AtString("texture_searchpath"), AtString(textureDir.c_str()));
    std::vector<AtNode*> nodes;
    for (uint32_t i = 0; i < numNodes; ++i) {
        const auto name = std::string("rp_osl_") + std::to_string(i);
        auto shader = s.node("osl", name);
        AiNodeSetStr(shader, AtString("shadername"), AtString(("./" + name).c_str()));
        const auto numParams = in.count(512);
        for (uint32_t p = 0; p < numParams; ++p) {
            const auto param = in.param();
            const AtString id(param.c_str());
            const auto type = in.str();
            if (type == "link") {
                const auto index = in.count(i);
                check(index < i, "Invalid upstream shader");
                const auto output = in.param();
                check(AiNodeLinkOutput(nodes[index], output.c_str(), shader, param.c_str()),
                      "OSL input link failed");
            } else if (type == "float") AiNodeSetFlt(shader, id, in.read<float>());
            else if (type == "int") AiNodeSetInt(shader, id, in.read<int>());
            else if (type == "string") AiNodeSetStr(shader, id, AtString(in.str().c_str()));
            else {
                const float x = in.read<float>(), y = in.read<float>(), z = in.read<float>();
                if (type == "color") AiNodeSetRGB(shader, id, x, y, z);
                else if (type == "vector" || type == "point" || type == "normal")
                    AiNodeSetVec(shader, id, x, y, z);
                else throw std::runtime_error("Unsupported OSL attribute type");
            }
        }
        nodes.push_back(shader);
    }
    // A typed identity link selects the requested output of multi-output OSL nodes.
    // Every result stays linear, without a display transform, clamp or quantization.
    const auto nout = in.count(32);
    check(nout && uint64_t(nout) * width * height <= 16777216, "Too many output samples");
    std::vector<AtNode*> evaluators;
    for (uint32_t i = 0; i < nout; ++i) {
        const auto output = in.param();
        const auto suffix = std::to_string(i);
        auto rgb = s.node("multiply", "rgb" + suffix);
        AiNodeSetRGB(rgb, AtString("input2"), 1, 1, 1);
        check(AiNodeLinkOutput(nodes.back(), output.c_str(), rgb, "input1"), "OSL output unavailable");
        auto flat = s.node("flat", "flat" + suffix);
        check(AiNodeLink(rgb, "color", flat), "Output link failed");
        auto obj = s.node("sphere", "sample" + suffix);
        AiNodeSetPtr(obj, AtString("shader"), flat);
        evaluators.push_back(rgb);
    }

    check(AiRenderBegin(s.rs, AI_RENDER_MODE_FREE) == AI_SUCCESS, "Arnold context unavailable");
    s.running = true;
    s.sg = AiShaderGlobals();
    check(s.sg != nullptr, "No shading context");
    auto sg = s.sg;
    sg->sc = AI_CONTEXT_SURFACE;
    sg->Rt = AI_RAY_CAMERA;
    sg->Rd = AtVector(0, 0, -1);
    sg->N = sg->Nf = sg->Ng = sg->Ngf = sg->Ns = AtVector(0, 0, 1);
    sg->dudx = 1.0f / width;
    sg->dvdy = 1.0f / height;
    sg->dudy = sg->dvdx = 0;
    std::ofstream out("result.bin", std::ios::binary);
    std::vector<float> row(width * 3);
    for (uint32_t i = 0; i < nout; ++i) {
        sg->Op = AiNodeLookUpByName(s.u, AtString(("sample" + std::to_string(i)).c_str()));
        sg->shader = evaluators[i];
        for (uint32_t y = 0; y < height; ++y) {
            sg->y = int(y);
            sg->v = (y + 0.5f) / height;
            for (uint32_t x = 0; x < width; ++x) {
                sg->x = int(x);
                sg->u = (x + 0.5f) / width;
                AiShaderEvaluate(evaluators[i], sg);
                const auto c = sg->out.RGB();
                check(std::isfinite(c.r) && std::isfinite(c.g) && std::isfinite(c.b),
                      "Non-finite OSL output");
                row[3*x] = c.r; row[3*x+1] = c.g; row[3*x+2] = c.b;
            }
            check(bool(out.write(reinterpret_cast<const char*>(row.data()), row.size() * sizeof(float))),
                  "Could not write result");
        }
    }
    out.close();
    check(bool(out), "Output write failed");
}
}

int main() {
    SetErrorMode(SEM_NOGPFAULTERRORBOX | SEM_FAILCRITICALERRORS);
    try {
        run();
        return 0;
    } catch (const std::exception& e) {
        std::fprintf(stderr, "ReaPencil OSL: %s\n", e.what());
        return 1;
    }
}
