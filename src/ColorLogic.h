#pragma once

// Auto colour: the colour logic of the helper, with no FPP dependencies so it can be unit tested on any machine
// (test/test_color_logic.cpp). The reduce step is the one fpp-net2rf-auto uses, so both plugins pick the same
// colour from the same props.
//
//   1. reduce:  the props' channel data -> one colour (dominant, average or brightest), scaled to full brightness
//   2. smooth:  exponential smoothing towards that colour, so a busy effect gives the colour of the moment, not
//               of one frame
//   3. track:   remember when the props were last lit, so a short dark gap (a chase, a fade) keeps the colour

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <string>
#include <vector>

namespace ms {

struct RGB {
    uint8_t r = 0, g = 0, b = 0;
    bool operator==(const RGB& o) const { return r == o.r && g == o.g && b == o.b; }
    bool operator!=(const RGB& o) const { return !(*this == o); }
    int maxc() const { return std::max(r, std::max(g, b)); }
};

// "#RRGGBB", as the overlay text effect and the web page take it.
inline std::string toHex(RGB c) {
    char s[8];
    snprintf(s, sizeof(s), "#%02X%02X%02X", c.r, c.g, c.b);
    return s;
}

enum class Mode { Dominant, Average, Brightest };

inline Mode modeFromString(const std::string& s) {
    if (s == "average") return Mode::Average;
    if (s == "brightest") return Mode::Brightest;
    return Mode::Dominant;
}
inline const char* modeToString(Mode m) {
    switch (m) {
    case Mode::Average: return "average";
    case Mode::Brightest: return "brightest";
    default: return "dominant";
    }
}

// A run of channels in FPP's channel buffer: `nodes` nodes of `cpn` channels each. FPP channel data is always
// R,G,B[,W] order (the output driver applies the wire order), so a node's first three channels are its colour.
// A 4-channel node's W is added to each of R, G and B; a 1- or 2-channel node is grey.
struct Span {
    uint32_t start = 0;  // 0-based
    uint32_t nodes = 0;
    int cpn = 3;
};

inline RGB nodeAt(const uint8_t* ch, const Span& s, uint32_t n) {
    const uint8_t* p = ch + s.start + (size_t)n * s.cpn;
    if (s.cpn < 3) return RGB{ p[0], p[0], p[0] };
    RGB c{ p[0], p[1], p[2] };
    if (s.cpn >= 4 && p[3]) {
        c.r = (uint8_t)std::min(255, c.r + p[3]);
        c.g = (uint8_t)std::min(255, c.g + p[3]);
        c.b = (uint8_t)std::min(255, c.b + p[3]);
    }
    return c;
}

static const int LIT_LEVEL = 16;   // a node counts as lit when its brightest channel reaches this

// Scale so the brightest channel is 255: text shows the props' colour, not how bright they happen to be (the
// matrix model's own brightness still applies). Black stays black.
inline RGB fullLevel(RGB c) {
    int m = c.maxc();
    if (m < LIT_LEVEL || m == 255) return m < LIT_LEVEL ? RGB{} : c;
    return RGB{ (uint8_t)std::lround(c.r * 255.0 / m), (uint8_t)std::lround(c.g * 255.0 / m),
                (uint8_t)std::lround(c.b * 255.0 / m) };
}

// One colour from the spans, at full brightness. Black when nothing is lit. Only lit nodes count, so a chase on a
// dark prop gives the chase's colour, not a dim one.
inline RGB reduce(const uint8_t* ch, const std::vector<Span>& spans, Mode mode) {
    RGB out;
    if (mode == Mode::Brightest) {
        int best = -1;
        for (auto& s : spans)
            for (uint32_t n = 0; n < s.nodes; n++) {
                RGB c = nodeAt(ch, s, n);
                int v = (int)c.r + c.g + c.b;
                if (v > best) {
                    best = v;
                    out = c;
                }
            }
    } else if (mode == Mode::Average) {
        uint64_t sr = 0, sg = 0, sb = 0, cnt = 0;
        for (auto& s : spans)
            for (uint32_t n = 0; n < s.nodes; n++) {
                RGB c = nodeAt(ch, s, n);
                if (c.maxc() < LIT_LEVEL) continue;
                sr += c.r;
                sg += c.g;
                sb += c.b;
                cnt++;
            }
        if (cnt) out = RGB{ (uint8_t)(sr / cnt), (uint8_t)(sg / cnt), (uint8_t)(sb / cnt) };
    } else {
        // Dominant: a hue histogram of the lit nodes, 24 bins of 15 degrees plus one for white-ish nodes, each
        // node weighted by its brightness (and saturation for the hue bins). The winning bin and its two
        // neighbours are averaged, so a hue sitting on a bin edge is not split in half.
        const int HB = 24, WHITE = HB;
        double w[HB + 1] = {};
        auto binOf = [&](const RGB& c, double& weight) -> int {
            int mx = c.maxc(), mn = std::min(c.r, std::min(c.g, c.b));
            double sat = mx ? (double)(mx - mn) / mx : 0;
            if (sat < 0.25) {
                weight = mx;
                return WHITE;
            }
            double h;
            double d = mx - mn;
            if (mx == c.r) h = std::fmod((c.g - c.b) / d, 6.0);
            else if (mx == c.g) h = (c.b - c.r) / d + 2;
            else h = (c.r - c.g) / d + 4;
            h *= 60;
            if (h < 0) h += 360;
            weight = mx * sat;
            return std::min(HB - 1, (int)(h / (360.0 / HB)));
        };
        for (auto& s : spans)
            for (uint32_t n = 0; n < s.nodes; n++) {
                RGB c = nodeAt(ch, s, n);
                if (c.maxc() < LIT_LEVEL) continue;
                double wt;
                int b = binOf(c, wt);
                w[b] += wt;
            }
        int win = -1;
        double bestScore = 0;
        for (int b = 0; b <= HB; b++) {
            double score = (b == WHITE) ? w[b] : w[b] + w[(b + 1) % HB] + w[(b + HB - 1) % HB];
            if (score > bestScore) {
                bestScore = score;
                win = b;
            }
        }
        if (win >= 0) {
            uint64_t sr = 0, sg = 0, sb = 0, cnt = 0;
            for (auto& s : spans)
                for (uint32_t n = 0; n < s.nodes; n++) {
                    RGB c = nodeAt(ch, s, n);
                    if (c.maxc() < LIT_LEVEL) continue;
                    double wt;
                    int b = binOf(c, wt);
                    bool in = (win == WHITE) ? b == WHITE
                                             : (b != WHITE && (b == win || b == (win + 1) % HB || b == (win + HB - 1) % HB));
                    if (!in) continue;
                    sr += c.r;
                    sg += c.g;
                    sb += c.b;
                    cnt++;
                }
            if (cnt) out = RGB{ (uint8_t)(sr / cnt), (uint8_t)(sg / cnt), (uint8_t)(sb / cnt) };
        }
    }
    return fullLevel(out);
}

// Exponential smoothing with time constant tauMs (0 = none). Works in floats so slow fades still move.
struct Smoother {
    double v[3] = { 0, 0, 0 };
    bool primed = false;
    void reset() { primed = false; }
    RGB step(RGB target, double dtMs, double tauMs) {
        double t[3] = { (double)target.r, (double)target.g, (double)target.b };
        if (!primed || tauMs <= 0) {   // first lit frame, or smoothing off: jump straight there
            for (int i = 0; i < 3; i++) v[i] = t[i];
            primed = true;
            return target;
        }
        double a = dtMs > 0 ? 1.0 - std::exp(-dtMs / tauMs) : 0;
        for (int i = 0; i < 3; i++) v[i] += (t[i] - v[i]) * a;
        return value();
    }
    RGB value() const {
        auto q = [](double x) { return (uint8_t)std::clamp((int)std::lround(x), 0, 255); };
        return RGB{ q(v[0]), q(v[1]), q(v[2]) };
    }
};

// One panel's auto colour across frames. Dark frames don't pull the colour towards black: they're skipped, and the
// last colour is held, at full level, until the props light up again (hasColour()). The panel only counts as
// unlit once its props have been dark for HOLD_MS. After a longer dark spell (the next song) the smoothing starts
// afresh from the first lit frame, so the text jumps to the new song's colour instead of fading from the old one.
struct Tracker {
    static const long long HOLD_MS = 1500;     // a dark gap shorter than this keeps the colour
    static const long long RESTART_MS = 5000;  // dark for longer: the next lit frame starts the smoothing afresh

    Smoother smoother;
    RGB colour;               // smoothed, full level
    long long lastLitMs = -1; // -1: never lit
    long long lastFrameMs = -1;

    void frame(RGB raw, long long nowMs, double tauMs) {
        bool lit = raw.maxc() >= LIT_LEVEL;
        if (lit) {
            if (lastLitMs < 0 || nowMs - lastLitMs > RESTART_MS) smoother.reset();
            double dt = (lastFrameMs < 0) ? 0 : (double)(nowMs - lastFrameMs);
            colour = fullLevel(smoother.step(raw, dt, tauMs));
            lastLitMs = nowMs;
        }
        lastFrameMs = nowMs;
    }
    bool lit(long long nowMs) const { return lastLitMs >= 0 && nowMs - lastLitMs <= HOLD_MS; }
    // A colour to show: the props have been lit at least once since fppd started. Held through any dark spell.
    bool hasColour() const { return lastLitMs >= 0; }
};

// Live colour: recolours the scroller's text on the matrix (`s`, the panel's model) after FPP has drawn it. Each
// lit pixel takes colour `c` at its own level, so the text's shape and any anti-aliased edges stay as drawn, and
// a pixel's brightest channel is never lower than before: the text can't be dimmed or blacked out. A colour that
// isn't bright (anything but a full-level auto colour) is refused and the text is left as sent.
inline bool recolour(uint8_t* ch, const Span& s, RGB c) {
    if (s.cpn < 3 || c.maxc() < 255) return false;
    for (uint32_t n = 0; n < s.nodes; n++) {
        uint8_t* p = ch + s.start + (size_t)n * s.cpn;
        int m = std::max(p[0], std::max(p[1], p[2]));
        if (s.cpn >= 4) m = std::max<int>(m, p[3]);
        if (!m) continue;
        p[0] = (uint8_t)((c.r * m + 127) / 255);
        p[1] = (uint8_t)((c.g * m + 127) / 255);
        p[2] = (uint8_t)((c.b * m + 127) / 255);
        if (s.cpn >= 4) p[3] = 0;   // the colour now lives in R, G and B
    }
    return true;
}

// JSON string escaping for the status file (model names and error text).
inline std::string jsonEscape(const std::string& s) {
    std::string o;
    for (unsigned char c : s) {
        if (c == '"' || c == '\\') {
            o += '\\';
            o += (char)c;
        } else if (c < 0x20) {
            char b[8];
            snprintf(b, sizeof(b), "\\u%04x", c);
            o += b;
        } else {
            o += (char)c;
        }
    }
    return o;
}

} // namespace ms
