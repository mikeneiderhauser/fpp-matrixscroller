# The auto colour helper (src/AutoColorPlugin.cpp), built on the player against its FPP's headers by
# scripts/fpp_install.sh. The rest of the plugin is Python and PHP and needs no build.
SRCDIR ?= /opt/fpp/src
# -include: "make test" runs on any machine, without FPP
-include ${SRCDIR}/makefiles/common/setup.mk
-include $(SRCDIR)/makefiles/platform/*.mk

all: libfpp-matrixscroller.$(SHLIB_EXT)
debug: all

OBJECTS_fpp_matrixscroller_so += src/AutoColorPlugin.o
LIBS_fpp_matrixscroller_so += -L${SRCDIR} -lfpp -ljsoncpp
CXXFLAGS_src/AutoColorPlugin.o += -I${SRCDIR}

%.o: %.cpp src/ColorLogic.h Makefile
	$(CCACHE) $(CC) $(CFLAGS) $(CXXFLAGS) $(CXXFLAGS_$@) -c $< -o $@

libfpp-matrixscroller.$(SHLIB_EXT): $(OBJECTS_fpp_matrixscroller_so) ${SRCDIR}/libfpp.$(SHLIB_EXT)
	$(CCACHE) $(CC) -shared $(CFLAGS_$@) $(OBJECTS_fpp_matrixscroller_so) $(LIBS_fpp_matrixscroller_so) $(LDFLAGS) -o $@

# Host tests for the colour logic (no FPP needed): make test
test: test/test_color_logic.cpp src/ColorLogic.h
	g++ -std=c++17 -Wall -Wextra -Isrc test/test_color_logic.cpp -o test/test_color_logic && ./test/test_color_logic

clean:
	rm -f libfpp-matrixscroller.so $(OBJECTS_fpp_matrixscroller_so) test/test_color_logic

.PHONY: all debug test clean
