// fpp-matrixscroller auto colour helper: a small fppd plugin that works out, for each panel with Auto Color on, one
// colour from the props it follows, so the daemon (matrixscroller.py) can scroll the text in the show's colour.
//
// Every frame FPP loads or receives (modifySequenceData: before overlays, so the scroller's own text never feeds
// back), each auto panel's props are reduced to one colour (ColorLogic.h) and smoothed. A thread of its own:
//   - re-reads the plugin's config (config/plugin.fpp-matrixscroller.json) when it changes;
//   - looks the props' channel ranges up in FPP's models every few seconds (an xLights upload can move them);
//   - writes the colours to /dev/shm/fpp-matrixscroller-autocolor.json four times a second.
// The daemon reads that file when it starts a scroll. When the props go dark the last colour is held; only when
// the file is missing or stale (this plugin isn't built or loaded), or the props haven't been lit since fppd
// started, does the panel use its fixed colour.
//
// Live colour (on by default): while the scroller's text runs on the panel's matrix, after overlays
// (modifyChannelData) each lit pixel of the matrix is recoloured to the props' colour of that frame, so the
// colour changes during the scroll too. Only when the matrix is on this player (FPP Host is this player), shown
// opaque (overlay state Enabled) with a Text effect running, and only with a full-brightness colour over pixels
// that are already lit (ColorLogic.h recolour()): it can't dim or hide the text, or tint the sequence. While the
// props are dark the last colour is held.
//
// Nothing here talks to the network or adds routes. No props followed: no work per frame, and no file.

#include <fpp-pch.h>

#include <arpa/inet.h>
#include <ifaddrs.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdarg>
#include <cstdio>
#include <ctime>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "Plugin.h"
#include "common.h"
#include "log.h"
#include "settings.h"
#include "overlays/PixelOverlay.h"
#include "overlays/PixelOverlayModel.h"
#include "overlays/PixelOverlayEffects.h"

#include "ColorLogic.h"

using namespace ms;

static const int WRITE_EVERY_MS = 250;
static const int RESOLVE_EVERY_MS = 5000;
static const int MAX_SOURCES = 64;   // props per panel

static long long nowMs() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

// The daemon reads the same path (AUTO_COLOR_PATH in matrixscroller.py): tmpfs, so four writes a second don't wear
// the SD card.
static std::string statusPath() {
    struct stat st;
    if (stat("/dev/shm", &st) == 0 && S_ISDIR(st.st_mode)) return "/dev/shm/fpp-matrixscroller-autocolor.json";
    return "/tmp/fpp-matrixscroller-autocolor.json";
}

// The plugin's log, shared with the daemon (logs/plugin-fpp-matrixscroller.log). Opened for each line, so it follows
// FPP's rotation; only settings changes and errors are logged, never per frame.
static std::mutex logLock;
static void pluginLog(const char* fmt, ...) {
    char msg[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt, ap);
    va_end(ap);
    time_t t = time(nullptr);
    char when[32];
    strftime(when, sizeof(when), "%Y-%m-%d %H:%M:%S", localtime(&t));
    std::lock_guard<std::mutex> l(logLock);
    FILE* f = fopen(getFPPMediaDir("/logs/plugin-fpp-matrixscroller.log").c_str(), "a");
    if (!f) return;
    fprintf(f, "%s,000 [INFO] auto colour: %s\n", when, msg);
    fclose(f);
}

// True when FPP Host names this player, so the panel's matrix model is in this fppd's channel data.
static bool hostIsThisPlayer(std::string host) {
    std::transform(host.begin(), host.end(), host.begin(), ::tolower);
    if (host.empty() || host == "localhost" || host == "::1" || host.rfind("127.", 0) == 0) return true;
    char name[256] = {};
    if (gethostname(name, sizeof(name) - 1) == 0) {
        std::string n = name;
        std::transform(n.begin(), n.end(), n.begin(), ::tolower);
        if (host == n || host == n + ".local") return true;
    }
    bool mine = false;
    ifaddrs* ifs = nullptr;
    if (getifaddrs(&ifs) != 0) return false;
    for (ifaddrs* i = ifs; i && !mine; i = i->ifa_next) {
        if (!i->ifa_addr || i->ifa_addr->sa_family != AF_INET) continue;
        char buf[INET_ADDRSTRLEN];
        inet_ntop(AF_INET, &((sockaddr_in*)i->ifa_addr)->sin_addr, buf, sizeof(buf));
        mine = host == buf;
    }
    freeifaddrs(ifs);
    return mine;
}

struct PanelCfg {
    std::string id;
    std::vector<std::string> models;
    Mode mode = Mode::Dominant;
    double smoothingMs = 1000;
    bool live = true;           // recolour the text during the scroll
    std::string matrix;         // the panel's own model, the one the text is drawn on
    bool matrixHere = true;     // FPP Host is this player
};

struct PanelState {
    PanelCfg cfg;
    std::vector<Span> spans;
    std::vector<std::string> errors;   // props that couldn't be followed
    uint32_t nodes = 0;
    Tracker tracker;

    // Live colour. The model reference keeps it alive between lookups; its state is read every frame (an atomic
    // load), whether a Text effect runs on it every WRITE_EVERY_MS (that takes the effect's lock, so not per frame).
    std::shared_ptr<PixelOverlayModel> target;
    Span targetSpan;
    bool textRunning = false;
    std::string liveNote;              // why live colour can't run, "" when it can
    bool recolouring = false;          // recoloured the last frame
};

// Panels that are on and have Auto Color on with at least one prop.
static std::vector<PanelCfg> panelsFromConfig(const Json::Value& j) {
    std::vector<PanelCfg> out;
    if (!j.isObject() || !j["panels"].isArray()) return out;
    for (auto& p : j["panels"]) {
        if (!p.isObject() || !p.get("enabled", true).asBool()) continue;
        const Json::Value& ac = p["auto_color"];
        if (!ac.isObject() || !ac.get("enabled", false).asBool()) continue;
        PanelCfg c;
        c.id = p.get("id", "").asString();
        if (c.id.empty()) continue;
        c.mode = modeFromString(ac.get("mode", "dominant").asString());
        double s = ac.get("smoothing", 1.0).isNumeric() ? ac.get("smoothing", 1.0).asDouble() : 1.0;
        c.smoothingMs = std::clamp(s, 0.0, 30.0) * 1000.0;
        c.live = ac.get("live", true).asBool();
        c.matrix = p.get("model", "").asString();
        c.matrixHere = hostIsThisPlayer(j["global"].isObject() ? j["global"].get("fpp_host", "localhost").asString() : "localhost");
        if (ac["models"].isArray())
            for (auto& m : ac["models"])
                if (m.isString() && !m.asString().empty() && (int)c.models.size() < MAX_SOURCES) c.models.push_back(m.asString());
        if (!c.models.empty()) out.push_back(c);
    }
    return out;
}

class AutoColorPlugin : public FPPPlugins::Plugin, public FPPPlugins::ChannelDataPlugin {
public:
    AutoColorPlugin() :
        FPPPlugins::Plugin("fpp-matrixscroller") {
        configPath = FPP_DIR_CONFIG("/plugin.fpp-matrixscroller.json");
        outPath = statusPath();
        worker = std::thread([this]() { loop(); });
    }
    virtual ~AutoColorPlugin() { stop(); }

#ifdef FPP_PLUGIN_SUPPORTS_UNLOAD
    virtual std::function<bool()> shutdown() override {
        stop();
        return nullptr;
    }
#endif

    // Every frame, before overlays. Panels whose props are all unresolved cost nothing.
    virtual void modifySequenceData(int /*ms*/, uint8_t* seqData) override {
        if (!active.load(std::memory_order_relaxed)) return;
        long long now = nowMs();
        std::lock_guard<std::mutex> l(lock);
        frames++;
        for (auto& p : panels) {
            if (p.spans.empty()) continue;
            p.tracker.frame(reduce(seqData, p.spans, p.cfg.mode), now, p.cfg.smoothingMs);
        }
    }

    // Every frame, after overlays: live colour. Recolours only the panel's own matrix, only while it shows the
    // scroller's text opaque, with the props' colour or, while they're dark, the last one they showed.
    virtual void modifyChannelData(int /*ms*/, uint8_t* seqData) override {
        if (!active.load(std::memory_order_relaxed)) return;
        std::lock_guard<std::mutex> l(lock);
        for (auto& p : panels) {
            p.recolouring = false;
            if (!p.target || !p.textRunning || !p.tracker.hasColour()) continue;   // dark props: hold the last colour
            if (p.target->getState().getState() != PixelOverlayState::PixelState::Enabled) continue;
            p.recolouring = recolour(seqData, p.targetSpan, p.tracker.colour);
        }
    }

private:
    void stop() {
        {
            std::lock_guard<std::mutex> l(waitLock);
            if (stopping) return;
            stopping = true;
        }
        cv.notify_all();
        if (worker.joinable()) worker.join();
        unlink(outPath.c_str());
    }

    void loop() {
        time_t cfgMtime = -1;
        off_t cfgSize = -1;
        long long lastResolve = 0;
        bool wrote = false;
        while (true) {
            {
                std::unique_lock<std::mutex> l(waitLock);
                cv.wait_for(l, std::chrono::milliseconds(WRITE_EVERY_MS), [this]() { return stopping; });
                if (stopping) return;
            }
            struct stat st;
            time_t mt = -1;
            off_t sz = -1;
            if (stat(configPath.c_str(), &st) == 0) {
                mt = st.st_mtime;
                sz = st.st_size;
            }
            bool changed = mt != cfgMtime || sz != cfgSize;
            if (changed) {
                cfgMtime = mt;
                cfgSize = sz;
                loadConfig();
            }
            long long now = nowMs();
            bool anyLive = false;   // live colour needs to know within a tick when the text starts or stops
            {
                std::lock_guard<std::mutex> l(lock);
                for (auto& p : panels) anyLive = anyLive || (p.cfg.live && p.cfg.matrixHere);
            }
            if (changed || anyLive || now - lastResolve >= RESOLVE_EVERY_MS) {
                lastResolve = now;
                resolve();
            }
            if (active.load()) {
                writeStatus();
                wrote = true;
            } else if (wrote) {
                unlink(outPath.c_str());
                wrote = false;
            }
        }
    }

    void loadConfig() {
        Json::Value j;
        std::vector<PanelCfg> want;
        if (FileExists(configPath) && LoadJsonFromFile(configPath, j)) want = panelsFromConfig(j);
        std::lock_guard<std::mutex> l(lock);
        std::vector<PanelState> next;
        for (auto& c : want) {
            PanelState s;
            for (auto& old : panels)   // a panel that keeps its props keeps its colour across a settings save
                if (old.cfg.id == c.id && old.cfg.models == c.models && old.cfg.mode == c.mode) {
                    s = old;
                    break;
                }
            s.cfg = c;
            next.push_back(std::move(s));
        }
        panels.swap(next);
        active = !panels.empty();
        std::string ids;
        for (auto& p : panels) ids += (ids.empty() ? "" : ", ") + p.cfg.id;
        if (ids != loggedIds) {
            pluginLog(ids.empty() ? "off (no panel follows any props)" : "following props for %s", ids.c_str());
            loggedIds = ids;
        }
    }

    // Looks every followed model up in FPP. Takes FPP's model lock, so never with ours held.
    void resolve() {
        std::vector<PanelCfg> want;
        {
            std::lock_guard<std::mutex> l(lock);
            for (auto& p : panels) want.push_back(p.cfg);
        }
        std::vector<std::vector<Span>> spans(want.size());
        std::vector<std::vector<std::string>> errors(want.size());
        for (size_t i = 0; i < want.size(); i++) {
            for (auto& name : want[i].models) {
                auto m = PixelOverlayManager::INSTANCE.getModelShared(name);
                if (!m) {
                    errors[i].push_back("model '" + name + "' not found");
                    continue;
                }
                Json::Value mj;
                m->toJson(mj);
                if (mj.get("Type", "Channel").asString() != "Channel") {
                    errors[i].push_back("model '" + name + "' is not a channel model");
                    continue;
                }
                Span sp;
                int start = m->getStartChannel(), count = m->getChannelCount();
                sp.cpn = std::clamp(mj.get("ChannelCountPerNode", 3).asInt(), 1, 4);
                sp.start = (uint32_t)std::max(0, start);
                sp.nodes = (uint32_t)std::max(0, count) / sp.cpn;
                if ((uint64_t)sp.start + (uint64_t)sp.nodes * sp.cpn > FPPD_MAX_CHANNELS) {
                    errors[i].push_back("model '" + name + "' is out of range");
                    continue;
                }
                if (sp.nodes) spans[i].push_back(sp);
            }
        }

        // Live colour: the panel's matrix, and whether the scroller's text is on it now.
        std::vector<std::shared_ptr<PixelOverlayModel>> targets(want.size());
        std::vector<Span> targetSpans(want.size());
        std::vector<bool> texts(want.size(), false);
        std::vector<std::string> notes(want.size());
        for (size_t i = 0; i < want.size(); i++) {
            const PanelCfg& c = want[i];
            if (!c.live) continue;
            if (!c.matrixHere) {
                notes[i] = "the matrix is on another player (FPP Host): the colour changes at each repeat";
                continue;
            }
            auto m = c.matrix.empty() ? nullptr : PixelOverlayManager::INSTANCE.getModelShared(c.matrix);
            if (!m) {
                notes[i] = c.matrix.empty() ? "the panel has no model" : "model '" + c.matrix + "' not found";
                continue;
            }
            Json::Value mj;
            m->toJson(mj);
            Span sp;
            sp.cpn = std::clamp(mj.get("ChannelCountPerNode", 3).asInt(), 1, 4);
            sp.start = (uint32_t)std::max(0, m->getStartChannel());
            sp.nodes = (uint32_t)std::max(0, m->getChannelCount()) / sp.cpn;
            if (mj.get("Type", "Channel").asString() != "Channel" || sp.cpn < 3 ||
                (uint64_t)sp.start + (uint64_t)sp.nodes * sp.cpn > FPPD_MAX_CHANNELS) {
                notes[i] = "model '" + c.matrix + "' isn't an RGB channel model";
                continue;
            }
            {
                std::unique_lock<std::recursive_mutex> el(m->getRunningEffectMutex());
                texts[i] = m->getRunningEffect() && m->getRunningEffect()->name() == "Text";
            }
            targets[i] = m;
            targetSpans[i] = sp;
        }

        std::lock_guard<std::mutex> l(lock);
        for (size_t i = 0; i < want.size() && i < panels.size(); i++) {
            PanelState& p = panels[i];
            if (p.cfg.id != want[i].id || p.cfg.models != want[i].models) continue;   // config changed meanwhile
            if (errors[i] != p.errors)
                for (auto& e : errors[i]) pluginLog("panel %s: %s", p.cfg.id.c_str(), e.c_str());
            p.spans = spans[i];
            p.errors = errors[i];
            p.target = targets[i];
            p.targetSpan = targetSpans[i];
            p.textRunning = texts[i];
            p.liveNote = notes[i];
            p.nodes = 0;
            for (auto& sp : p.spans) p.nodes += sp.nodes;
        }
    }

    // {"version":1,"frames":N,"panels":{"panel_1":{"color":"#RRGGBB","lit":true,"nodes":350,"mode":"dominant",
    //  "live":true,"live_note":"","errors":[...]}}}. live: the text was recoloured on the last frame. Written to a temporary file and renamed, so the daemon never reads half of one.
    void writeStatus() {
        std::string s;
        {
            std::lock_guard<std::mutex> l(lock);
            long long now = nowMs();
            s = "{\"version\":1,\"frames\":" + std::to_string(frames) + ",\"panels\":{";
            bool first = true;
            for (auto& p : panels) {
                bool lit = p.tracker.lit(now);   // color: the held colour, also while dark; "" until first lit
                s += std::string(first ? "" : ",") + "\"" + jsonEscape(p.cfg.id) + "\":{\"color\":\"" +
                     (p.tracker.hasColour() ? toHex(p.tracker.colour) : std::string()) + "\",\"lit\":" + (lit ? "true" : "false") +
                     ",\"nodes\":" + std::to_string(p.nodes) + ",\"mode\":\"" + modeToString(p.cfg.mode) +
                     "\",\"live\":" + (p.recolouring ? "true" : "false") + ",\"live_note\":\"" + jsonEscape(p.liveNote) +
                     "\",\"errors\":[";
                for (size_t e = 0; e < p.errors.size(); e++) s += (e ? ",\"" : "\"") + jsonEscape(p.errors[e]) + "\"";
                s += "]}";
                first = false;
            }
            s += "}}\n";
        }
        std::string tmp = outPath + ".tmp";
        FILE* f = fopen(tmp.c_str(), "w");
        if (!f) return;
        bool ok = fwrite(s.data(), 1, s.size(), f) == s.size();
        ok = (fclose(f) == 0) && ok;
        if (ok) rename(tmp.c_str(), outPath.c_str());
        else unlink(tmp.c_str());
    }

    std::string configPath, outPath;
    std::mutex lock;   // panels, frames
    std::vector<PanelState> panels;
    unsigned long long frames = 0;
    std::atomic<bool> active{ false };
    std::string loggedIds = "-";

    std::thread worker;
    std::mutex waitLock;   // stopping
    std::condition_variable cv;
    bool stopping = false;
};

// Safe to dlclose() on unload: the one thread is stopped and joined in shutdown(), and there are no commands,
// routes, timers or event-loop callbacks.
#ifdef FPP_PLUGIN_SUPPORTS_UNLOAD
FPP_PLUGIN_SUPPORTS_UNLOAD()
#endif

extern "C" {
FPPPlugins::Plugin* createPlugin() {
    return new AutoColorPlugin();
}
}
