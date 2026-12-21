// Host tests for src/ColorLogic.h: make test
#include "ColorLogic.h"

#include <cstdio>

using namespace ms;

static int fails = 0;
#define CHECK(c)                                                    \
    do {                                                            \
        if (!(c)) {                                                 \
            printf("FAIL %s:%d  %s\n", __FILE__, __LINE__, #c);     \
            fails++;                                                \
        }                                                           \
    } while (0)

static void setNode(std::vector<uint8_t>& ch, uint32_t start, int n, RGB c) {
    ch[start + n * 3] = c.r;
    ch[start + n * 3 + 1] = c.g;
    ch[start + n * 3 + 2] = c.b;
}

static bool near(RGB a, RGB b, int tol = 2) {
    return std::abs(a.r - b.r) <= tol && std::abs(a.g - b.g) <= tol && std::abs(a.b - b.b) <= tol;
}

static void testHex() {
    CHECK(toHex(RGB{ 255, 128, 0 }) == "#FF8000");
    CHECK(toHex(RGB{}) == "#000000");
    CHECK(modeFromString("average") == Mode::Average);
    CHECK(modeFromString("brightest") == Mode::Brightest);
    CHECK(modeFromString("dominant") == Mode::Dominant);
    CHECK(modeFromString("nonsense") == Mode::Dominant);
    CHECK(std::string(modeToString(Mode::Average)) == "average");
}

static void testFullLevel() {
    CHECK(fullLevel(RGB{ 100, 50, 0 }) == (RGB{ 255, 128, 0 }));
    CHECK(fullLevel(RGB{ 255, 10, 10 }) == (RGB{ 255, 10, 10 }));
    CHECK(fullLevel(RGB{ 10, 5, 0 }) == RGB{});   // below the lit level: black, not noise blown up
}

static void testReduce() {
    std::vector<uint8_t> ch(300, 0);
    std::vector<Span> one{ Span{ 0, 100, 3 } };

    // nothing lit: black in every mode
    CHECK(reduce(ch.data(), one, Mode::Dominant) == RGB{});
    CHECK(reduce(ch.data(), one, Mode::Average) == RGB{});
    CHECK(reduce(ch.data(), one, Mode::Brightest) == RGB{});

    // a dim red chase on a dark prop: the chase's colour at full level, not a dim average over the whole prop
    for (int n = 0; n < 10; n++) setNode(ch, 0, n, RGB{ 80, 0, 0 });
    CHECK(reduce(ch.data(), one, Mode::Average) == (RGB{ 255, 0, 0 }));
    CHECK(reduce(ch.data(), one, Mode::Dominant) == (RGB{ 255, 0, 0 }));

    // 60 green, 30 red: dominant picks green, average mixes them
    for (int n = 0; n < 30; n++) setNode(ch, 0, n, RGB{ 200, 0, 0 });
    for (int n = 30; n < 90; n++) setNode(ch, 0, n, RGB{ 0, 200, 0 });
    CHECK(reduce(ch.data(), one, Mode::Dominant) == (RGB{ 0, 255, 0 }));
    RGB avg = reduce(ch.data(), one, Mode::Average);
    CHECK(avg.g == 255 && near(avg, RGB{ 128, 255, 0 }, 3));

    // brightest: the one white node
    setNode(ch, 0, 95, RGB{ 250, 250, 250 });
    CHECK(reduce(ch.data(), one, Mode::Brightest) == (RGB{ 255, 255, 255 }));

    // two spans add up; RGBW white is added to each channel; single-channel nodes are grey
    std::vector<uint8_t> c2(100, 0);
    c2[0] = 0; c2[1] = 0; c2[2] = 100; c2[3] = 100;   // RGBW node: blue + white -> (100,100,200)
    c2[50] = 120;                                     // single channel node
    std::vector<Span> two{ Span{ 0, 1, 4 }, Span{ 50, 1, 1 } };
    CHECK(reduce(c2.data(), two, Mode::Brightest) == (RGB{ 128, 128, 255 }));
}

static void testTracker() {
    Tracker t;
    CHECK(!t.lit(0));
    t.frame(RGB{ 255, 0, 0 }, 1000, 1000);
    CHECK(t.lit(1000));
    CHECK(t.colour == (RGB{ 255, 0, 0 }));   // first lit frame: no smoothing from black

    // dark frames don't pull it towards black, and a short gap keeps it lit
    for (long long ms = 1025; ms < 2000; ms += 25) t.frame(RGB{}, ms, 1000);
    CHECK(t.colour == (RGB{ 255, 0, 0 }));
    CHECK(t.lit(2000));
    CHECK(!t.lit(1000 + Tracker::HOLD_MS + 1));

    // a long dark spell: no longer lit, but the last colour is held at full level, never faded or lost
    for (long long ms = 2000; ms < 2000 + 3 * Tracker::RESTART_MS; ms += 25) t.frame(RGB{}, ms, 1000);
    CHECK(!t.lit(2000 + 3 * Tracker::RESTART_MS));
    CHECK(t.hasColour());
    CHECK(t.colour == (RGB{ 255, 0, 0 }));
    // and live colour still applies it: the text stays bright red through the dark
    std::vector<uint8_t> px{ 0, 0, 255 };
    CHECK(recolour(px.data(), Span{ 0, 1, 3 }, t.colour) && px[0] == 255 && px[2] == 0);
    t.frame(RGB{ 255, 0, 0 }, 2000 + 3 * Tracker::RESTART_MS, 1000);   // lit again: restart cleanly

    // smoothing towards blue: part way after 1 s with a 1 s time constant, then nearly there
    long long b0 = 2000 + 3 * Tracker::RESTART_MS + 25;
    for (long long ms = b0; ms <= b0 + 1000; ms += 25) t.frame(RGB{ 0, 0, 255 }, ms, 1000);
    CHECK(t.colour.b == 255 && t.colour.r > 60 && t.colour.r < 200);   // full level keeps it bright on the way
    for (long long ms = b0 + 1025; ms <= b0 + 6000; ms += 25) t.frame(RGB{ 0, 0, 255 }, ms, 1000);
    CHECK(near(t.colour, RGB{ 0, 0, 255 }, 3));

    // dark for longer than RESTART_MS (the next song): the next lit frame starts afresh
    t.frame(RGB{ 0, 255, 0 }, b0 + 6000 + Tracker::RESTART_MS + 100, 1000);
    CHECK(t.colour == (RGB{ 0, 255, 0 }));

    // smoothing off: follows each lit frame
    Tracker u;
    u.frame(RGB{ 255, 0, 0 }, 0, 0);
    u.frame(RGB{ 0, 255, 0 }, 25, 0);
    CHECK(u.colour == (RGB{ 0, 255, 0 }));
}

static void testRecolour() {
    // the matrix: a red text pixel, an anti-aliased edge at half level, and background
    std::vector<uint8_t> m{ 255, 0, 0, 128, 0, 0, 0, 0, 0 };
    Span s{ 0, 3, 3 };
    CHECK(recolour(m.data(), s, RGB{ 0, 255, 0 }));
    CHECK(m[0] == 0 && m[1] == 255 && m[2] == 0);   // text takes the colour at full level
    CHECK(m[3] == 0 && m[4] == 128 && m[5] == 0);   // the edge keeps its level
    CHECK(m[6] == 0 && m[7] == 0 && m[8] == 0);     // background stays dark

    // a mixed colour: the pixel's brightest channel stays where it was, so the text is never dimmer
    std::vector<uint8_t> w{ 200, 200, 200 };
    CHECK(recolour(w.data(), Span{ 0, 1, 3 }, RGB{ 255, 128, 0 }));
    CHECK(std::max(w[0], std::max(w[1], w[2])) == 200);

    // dark props (black) or a dim colour: refused, text left exactly as sent
    std::vector<uint8_t> t{ 255, 0, 0, 0, 0, 0 };
    std::vector<uint8_t> before = t;
    CHECK(!recolour(t.data(), Span{ 0, 2, 3 }, RGB{}));
    CHECK(!recolour(t.data(), Span{ 0, 2, 3 }, RGB{ 100, 20, 0 }));
    CHECK(t == before);

    // a dark-props tracker never yields a colour that recolour would write: never lit, nothing to apply
    Tracker dark;
    for (long long ms = 0; ms < 3000; ms += 25) dark.frame(RGB{}, ms, 1000);
    CHECK(!dark.lit(3000) && !dark.hasColour());
    CHECK(!recolour(t.data(), Span{ 0, 2, 3 }, dark.colour));
    CHECK(t == before);

    // RGBW matrix: white text becomes the colour, W cleared; single-channel models are left alone
    std::vector<uint8_t> q{ 0, 0, 0, 255 };
    CHECK(recolour(q.data(), Span{ 0, 1, 4 }, RGB{ 0, 0, 255 }));
    CHECK(q[2] == 255 && q[3] == 0);
    std::vector<uint8_t> g{ 255 };
    CHECK(!recolour(g.data(), Span{ 0, 1, 1 }, RGB{ 255, 0, 0 }) && g[0] == 255);
}

static void testEscape() {
    CHECK(jsonEscape("a\"b\\c") == "a\\\"b\\\\c");
    CHECK(jsonEscape(std::string("x\ny")) == "x\\u000ay");
}

int main() {
    testHex();
    testFullLevel();
    testReduce();
    testTracker();
    testRecolour();
    testEscape();
    if (fails) {
        printf("%d check(s) failed\n", fails);
        return 1;
    }
    printf("test_color_logic: all passed\n");
    return 0;
}
